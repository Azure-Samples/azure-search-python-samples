"""A deliberately limited, single-file push example, not a SharePoint connector."""

import hashlib
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

import httpx
import tiktoken
from azure.core.credentials import TokenCredential
from azure.search.documents import SearchClient

SEARCH_API_VERSION = "2026-10-01"
MAX_CHUNKS = 64
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_CHUNK_TOKENS = 500
GRAPH_NO_EXPIRATION = "0001-01-01T00:00:00Z"


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    application_id: str
    site_url: str
    file_path: str
    search_endpoint: str
    index_name: str
    extraction_endpoint: str
    model_endpoint: str
    embedding_deployment: str

    @classmethod
    def from_environment(cls, environment=None):
        environment = os.environ if environment is None else environment

        def required(name):
            value = (environment.get(name) or "").strip()
            if not value or "<" in value or ">" in value:
                raise ValueError(f"Configure {name} before running the sample.")
            return value

        def endpoint(name, suffix):
            value = required(name).rstrip("/")
            if not re.fullmatch(rf"https://[a-z0-9-]+\.{re.escape(suffix)}", value, re.I):
                raise ValueError(f"{name} must be an HTTPS resource endpoint at {suffix}.")
            return value

        prefix = required("RESOURCE_PREFIX")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", prefix) or len(prefix) > 40:
            raise ValueError("RESOURCE_PREFIX must use at most 40 lowercase letters, digits and single hyphens.")
        site = required("SHAREPOINT_SITE_URL").rstrip("/")
        parsed = urlsplit(site)
        if (
            parsed.scheme != "https"
            or not re.fullmatch(r"[a-z0-9-]+\.sharepoint\.com", parsed.netloc, re.I)
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("SHAREPOINT_SITE_URL must identify an HTTPS SharePoint site.")
        path = required("SHAREPOINT_FILE_PATH")
        if (
            not path.startswith(parsed.path + "/")
            or any(part in (".", "..") for part in path.split("/"))
            or not path.lower().endswith((".pdf", ".docx"))
            or "?" in path
            or "#" in path
        ):
            raise ValueError("Select one PDF or DOCX using its decoded server-relative path in the configured site.")
        return cls(
            tenant_id=str(UUID(required("AZURE_TENANT_ID"))),
            application_id=str(UUID(required("SHAREPOINT_APPLICATION_ID"))),
            site_url=site,
            file_path=path,
            search_endpoint=endpoint("AZURE_SEARCH_ENDPOINT", "search.windows.net"),
            index_name=f"{prefix}-index",
            extraction_endpoint=endpoint("AZURE_FOUNDRY_EXTRACTION_ENDPOINT", "services.ai.azure.com"),
            model_endpoint=endpoint("AZURE_FOUNDRY_ENDPOINT", "services.ai.azure.com"),
            embedding_deployment=required("AZURE_FOUNDRY_EMBEDDING_DEPLOYMENT"),
        )

    @property
    def document_key(self):
        return hashlib.sha256(f"{self.site_url}\n{self.file_path}".encode()).hexdigest()


def request(client, method, url, credential, scope, **kwargs):
    allow_redirect = kwargs.pop("allow_redirect", False)
    headers = {
        "Authorization": f"Bearer {credential.get_token(scope).token}",
        **kwargs.pop("headers", {}),
    }
    response = client.request(method, url, headers=headers, **kwargs)
    if not response.is_success and not (allow_redirect and response.status_code == 302):
        raise RuntimeError(f"Source or enrichment request failed with HTTP {response.status_code}. No response body logged.")
    return response


def collection(client, url, credential, scope):
    """Follow only same-origin collection links, without dropping permission pages."""
    origin = urlsplit(url)
    values = []
    while url:
        target = urlsplit(url)
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
            raise ValueError("A collection returned an unexpected continuation origin.")
        body = request(client, "GET", url, credential, scope).json()
        if not isinstance(body.get("value"), list):
            raise ValueError("Expected a complete API collection.")
        values.extend(body["value"])
        url = body.get("@odata.nextLink")
    return values


def permission_ids(permissions, site_url):
    """Map only explicit Graph principals; never infer a grant from content."""
    users, groups = set(), set()
    for permission in permissions:
        if (
            permission.get("link")
            or permission.get("invitation")
            or permission.get("expirationDateTime") not in (None, GRAPH_NO_EXPIRATION)
            or permission.get("inheritedFrom")
            or not permission.get("roles")
            or not set(permission["roles"]) <= {"read", "write", "owner"}
        ):
            raise ValueError("Use direct, nonexpiring file grants without sharing links, invitations or inheritance.")
        principal = permission.get("grantedToV2")
        if not isinstance(principal, dict):
            raise ValueError("An explicit grantedToV2 identity is required for every grant.")
        if principal.get("application") or principal.get("device"):
            raise ValueError("Application and device grants aren't supported by this demonstration.")
        if principal.get("user"):
            users.add(str(UUID(principal["user"]["id"])))
        elif principal.get("group"):
            groups.add(str(UUID(principal["group"]["id"])))
        elif principal.get("sharePointGroup") or principal.get("siteGroup"):
            native = principal.get("sharePointGroup") or principal["siteGroup"]
            principal_id = native.get("principalId") if principal.get("sharePointGroup") else native.get("id")
            if not isinstance(principal_id, str) or not re.fullmatch(r"[1-9][0-9]*", principal_id):
                raise ValueError("A native SharePoint group needs its numeric site principal ID, not its global ID.")
            groups.add(f"spg:{site_url}:{principal_id}")
        else:
            raise ValueError("Unresolved principal; don't use site-user IDs, email addresses or display names as Entra IDs.")
    if not users and not groups:
        raise ValueError("No supported explicit grants were returned; nothing will be published.")
    if max(len(users), len(groups)) > 1000:
        raise ValueError("The sample exceeds the permission-field value limit.")
    return sorted(users), sorted(groups)


def read_file_info(client, settings, credential):
    site = urlsplit(settings.site_url)
    graph_scope = "https://graph.microsoft.com/.default"
    graph = "https://graph.microsoft.com/v1.0"
    site_id = request(
        client, "GET", f"{graph}/sites/{site.netloc}" + (f":{quote(site.path, safe='/')}" if site.path else ""),
        credential, graph_scope, params={"$select": "id"},
    ).json()["id"]
    drive = request(
        client, "GET", f"{graph}/sites/{quote(site_id, safe=',')}/drive",
        credential, graph_scope, params={"$select": "id,webUrl"},
    ).json()
    library_path = unquote(urlsplit(drive["webUrl"]).path).rstrip("/") + "/"
    if not settings.file_path.startswith(library_path):
        raise ValueError("The selected file must be in the site's default document library.")
    relative = settings.file_path[len(library_path):]
    item = request(
        client, "GET", f"{graph}/drives/{quote(drive['id'], safe='')}/root:/{quote(relative, safe='/')}",
        credential, graph_scope,
        params={"$select": "id,name,size,webUrl,eTag,parentReference,file"},
    ).json()
    if "file" not in item or not 0 < item["size"] <= MAX_FILE_BYTES:
        raise ValueError("Select a nonempty file no larger than 5 MiB.")
    item_url = f"{graph}/drives/{quote(item['parentReference']['driveId'], safe='')}/items/{quote(item['id'], safe='')}"

    # Graph doesn't reliably return inheritedFrom for SharePoint. Check the file itself.
    path_literal = "'" + settings.file_path.replace("'", "''") + "'"
    unique = request(
        client, "GET",
        f"{settings.site_url}/_api/web/GetFileByServerRelativePath(decodedurl=@p)/ListItemAllFields",
        credential, f"https://{site.netloc}/.default",
        params={"@p": path_literal, "$select": "HasUniqueRoleAssignments"},
        headers={"Accept": "application/json;odata=nometadata"},
    ).json()
    if unique.get("HasUniqueRoleAssignments") is not True:
        raise ValueError("This sample requires unique file-level permissions; it doesn't traverse parent permissions.")
    permissions = collection(client, f"{item_url}/permissions", credential, graph_scope)
    grants = permission_ids(permissions, settings.site_url)
    return item, item_url, grants


def download_file(client, item_url, credential):
    response = request(
        client, "GET", f"{item_url}/content", credential,
        "https://graph.microsoft.com/.default", allow_redirect=True,
    )
    if response.status_code == 200:
        content = response.content
    else:
        location = response.headers["Location"]
        target = urlsplit(location)
        if (
            target.scheme != "https"
            or not target.hostname
            or not target.hostname.endswith(".sharepoint.com")
            or target.username
            or target.password
            or target.port not in (None, 443)
        ):
            raise ValueError("The file download redirected outside the supported SharePoint host.")
        # A Graph download URL is preauthenticated. Never forward the Graph bearer token.
        with client.stream("GET", location) as download:
            if download.status_code != 200:
                raise RuntimeError(f"File download failed with HTTP {download.status_code}.")
            parts, total = [], 0
            for part in download.iter_bytes():
                total += len(part)
                if total > MAX_FILE_BYTES:
                    raise ValueError("Downloaded file exceeds 5 MiB.")
                parts.append(part)
            content = b"".join(parts)
    if not content or len(content) > MAX_FILE_BYTES:
        raise ValueError("Downloaded file must be nonempty and no larger than 5 MiB.")
    return content


def extract_markdown(client, settings, credential, file_bytes):
    scope = "https://cognitiveservices.azure.com/.default"
    response = request(
        client, "POST",
        f"{settings.extraction_endpoint}/contentunderstanding/analyzers/prebuilt-layout:analyzeBinary?api-version=2025-11-01",
        credential, scope, content=file_bytes, headers={"Content-Type": "application/octet-stream"},
    )
    operation = response.headers["Operation-Location"]
    if urlsplit(operation).netloc != urlsplit(settings.extraction_endpoint).netloc or urlsplit(operation).scheme != "https":
        raise ValueError("Content Understanding returned an unexpected polling origin.")
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        result = request(client, "GET", operation, credential, scope).json()
        if result["status"].lower() == "succeeded":
            if result["result"].get("warnings"):
                raise RuntimeError("Content Understanding reported warnings; review the source before publishing.")
            markdown = "\n\n".join(c["markdown"] for c in result["result"]["contents"])
            if not markdown.strip():
                raise ValueError("Content Understanding returned no Markdown.")
            return markdown
        if result["status"].lower() in {"failed", "canceled"}:
            raise RuntimeError("Content Understanding analysis didn't succeed.")
        time.sleep(3)
    raise TimeoutError("Content Understanding didn't complete in eight minutes.")


def semantic_chunks(markdown):
    """Group complete Markdown paragraphs by heading and token budget."""
    encoding = tiktoken.get_encoding("cl100k_base")
    chunks, current = [], ""
    for block in re.split(r"\n\s*\n", markdown.strip()):
        if not block.strip():
            continue
        if len(encoding.encode(block, disallowed_special=())) > MAX_CHUNK_TOKENS:
            raise ValueError("A paragraph exceeds 500 tokens; use a smaller test document instead of truncating it.")
        combined = f"{current}\n\n{block}" if current else block
        if current and (
            re.match(r"^#{1,6}\s", block)
            or len(encoding.encode(combined, disallowed_special=())) > MAX_CHUNK_TOKENS
        ):
            chunks.append(current)
            current = block
        else:
            current = combined
    if current:
        chunks.append(current)
    if not chunks or len(chunks) > MAX_CHUNKS:
        raise ValueError("The demonstration requires between 1 and 64 chunks.")
    return chunks


def embed(client, settings, credential, chunks):
    result = request(
        client, "POST",
        f"{settings.model_endpoint}/openai/deployments/{quote(settings.embedding_deployment, safe='')}/embeddings?api-version=2024-10-21",
        credential, "https://cognitiveservices.azure.com/.default",
        json={"input": chunks, "dimensions": 1536},
    ).json()
    data = sorted(result["data"], key=lambda value: value["index"])
    if [v["index"] for v in data] != list(range(len(chunks))) or any(len(v["embedding"]) != 1536 for v in data):
        raise ValueError("Embedding response doesn't match the chunk count or configured dimensions.")
    return [v["embedding"] for v in data]


def check_writes(results, expected):
    if len(results) != expected or any(not result.succeeded for result in results):
        raise RuntimeError("A Search write failed. The batch wasn't treated as successful.")


def ingest_file(settings: Settings, identity: TokenCredential, sharepoint_identity: TokenCredential):
    with SearchClient(
        settings.search_endpoint, settings.index_name, identity, api_version=SEARCH_API_VERSION,
    ) as search, httpx.Client(timeout=60, follow_redirects=False) as client:
        # A fixed single-file key range lets a failed refresh remove all earlier chunks.
        keys = [{"id": f"{settings.document_key}-{i}"} for i in range(MAX_CHUNKS)]
        check_writes(search.delete_documents(documents=keys), len(keys))
        published = False
        try:
            item, item_url, (users, groups) = read_file_info(client, settings, sharepoint_identity)
            content = download_file(client, item_url, sharepoint_identity)
            markdown = extract_markdown(client, settings, identity, content)
            chunks = semantic_chunks(markdown)
            vectors = embed(client, settings, identity, chunks)
            latest, _, latest_grants = read_file_info(client, settings, sharepoint_identity)
            if latest["eTag"] != item["eTag"] or latest_grants != (users, groups):
                raise RuntimeError("The file or its grants changed during processing. Rerun after changes settle.")
            documents = [
                {
                    "id": f"{settings.document_key}-{i}",
                    "title": item["name"],
                    "content": chunk,
                    "content_vector": vectors[i],
                    "document_url": item["webUrl"],
                    "metadata_spo_item_path": settings.file_path,
                    "sharepoint_site_url": settings.site_url,
                    "user_ids": users,
                    "group_ids": groups,
                }
                for i, chunk in enumerate(chunks)
            ]
            check_writes(search.upload_documents(documents=documents), len(documents))
            published = True
            return len(documents)
        finally:
            if not published:
                check_writes(search.delete_documents(documents=keys), len(keys))
