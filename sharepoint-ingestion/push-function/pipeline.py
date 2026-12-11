"""A small site-wide document push example, not a production SharePoint connector."""

import hashlib
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

import httpx
import tiktoken
from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError
from azure.search.documents import SearchClient

SEARCH_API_VERSION = "2026-10-01"
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_CHUNK_TOKENS = 500
BATCH_SIZE = 64
PERMISSIONS_REFRESH_SECONDS = 12 * 60 * 60
GRAPH_NO_EXPIRATION = "0001-01-01T00:00:00Z"
GRAPH_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
# Document/text/image formats; audio and video require different analyzers.
DOCUMENT_EXTENSIONS = {
    ".pdf", ".tiff", ".jpg", ".jpeg", ".jpe", ".png", ".bmp", ".heif", ".heic",
    ".docx", ".xlsx", ".pptx", ".docm", ".xlsm", ".pptm", ".doc", ".xls", ".ppt",
    ".odt", ".ods", ".odp", ".epub", ".txt", ".html", ".md", ".rtf", ".xml",
    ".json", ".csv", ".tsv", ".kml", ".eml", ".msg",
}


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    application_id: str
    site_url: str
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
        return cls(
            tenant_id=str(UUID(required("AZURE_TENANT_ID"))),
            application_id=str(UUID(required("SHAREPOINT_APPLICATION_ID"))),
            site_url=site,
            search_endpoint=endpoint("AZURE_SEARCH_ENDPOINT", "search.windows.net"),
            index_name=f"{prefix}-index",
            extraction_endpoint=endpoint("AZURE_FOUNDRY_EXTRACTION_ENDPOINT", "services.ai.azure.com"),
            model_endpoint=endpoint("AZURE_FOUNDRY_ENDPOINT", "services.ai.azure.com"),
            embedding_deployment=required("AZURE_FOUNDRY_EMBEDDING_DEPLOYMENT"),
        )


class SkippedFile(Exception):
    """A file that can't be published as-is; retrying won't help until the source changes."""


@dataclass(frozen=True)
class SourceFile:
    item_url: str
    path: str
    etag: str

    @property
    def document_key(self):
        return hashlib.sha256(self.item_url.encode()).hexdigest()


def request(client, method, url, credential, scope, **kwargs):
    allow_redirect = kwargs.pop("allow_redirect", False)
    allow_gone = kwargs.pop("allow_gone", False)
    headers = {
        "Authorization": f"Bearer {credential.get_token(scope).token}",
        **kwargs.pop("headers", {}),
    }
    try:
        response = client.request(method, url, headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Source or enrichment transport failed ({type(exc).__name__}); no URL logged.") from None
    if not response.is_success and not (
        (allow_redirect and response.status_code == 302) or (allow_gone and response.status_code == 410)
    ):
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
    """Map direct and inherited effective grants returned for the file itself.

    Any grant this sample can't map exactly makes the whole file unpublishable
    (fail closed): dropping one grant would hide the file from someone, and
    guessing a principal could expose it to the wrong person.
    """
    users, groups = set(), set()
    for permission in permissions:
        if permission.get("link") is not None:
            raise SkippedFile("sharing link grant")
        if permission.get("invitation") is not None:
            raise SkippedFile("invitation grant")
        if permission.get("expirationDateTime") not in (None, GRAPH_NO_EXPIRATION):
            raise SkippedFile("expiring grant")
        if not permission.get("roles") or not set(permission["roles"]) <= {"read", "write", "owner"}:
            raise SkippedFile("unsupported grant role")
        principal = permission.get("grantedToV2")
        if not isinstance(principal, dict):
            raise SkippedFile("grant without grantedToV2 identity")
        if principal.get("application") or principal.get("device"):
            raise SkippedFile("application or device grant")
        try:
            if principal.get("user"):
                users.add(str(UUID(principal["user"]["id"])))
            elif principal.get("group"):
                groups.add(str(UUID(principal["group"]["id"])))
            elif principal.get("sharePointGroup") or principal.get("siteGroup"):
                native = principal.get("sharePointGroup") or principal["siteGroup"]
                principal_id = native.get("principalId") if principal.get("sharePointGroup") else native.get("id")
                if not isinstance(principal_id, str) or not re.fullmatch(r"[1-9][0-9]*", principal_id):
                    raise SkippedFile("SharePoint group without numeric site principal ID")
                groups.add(f"spg:{site_url}:{principal_id}")
            else:
                # Never substitute site-user IDs, email addresses or display names for Entra IDs.
                raise SkippedFile("unresolved principal (for example, a site user without an Entra ID)")
        except (KeyError, TypeError, ValueError):
            raise SkippedFile("principal without a valid Entra object ID") from None
    if not users and not groups:
        raise SkippedFile("no supported grants")
    if max(len(users), len(groups)) > 1000:
        raise SkippedFile("more than 1,000 users or groups")
    return sorted(users), sorted(groups)


def site_drives(client, settings, credential):
    site = urlsplit(settings.site_url)
    site_address = f"{site.netloc}:{quote(site.path, safe='/')}" if site.path else site.netloc
    site_id = request(
        client, "GET", f"{GRAPH_URL}/sites/{site_address}",
        credential, GRAPH_SCOPE, params={"$select": "id"},
    ).json()["id"]
    drives = collection(
        client, f"{GRAPH_URL}/sites/{quote(site_id, safe=',')}/drives?$select=id,webUrl,driveType,system",
        credential, GRAPH_SCOPE,
    )
    for drive in drives:
        library = urlsplit(drive["webUrl"])
        if (
            drive["driveType"] != "documentLibrary"
            or library.scheme != "https"
            or library.netloc != site.netloc
            or not unquote(library.path).startswith(unquote(site.path) + "/")
        ):
            raise ValueError("A library is outside the configured SharePoint site.")
    return drives


def drive_delta(client, drive_id, credential, previous_link=None):
    """Consume every delta page; keep only the final cursor and change signal."""
    initial_url = f"{GRAPH_URL}/drives/{quote(drive_id, safe='')}/root/delta"
    url = previous_link or initial_url
    changed = previous_link is None
    while True:
        if (urlsplit(url).scheme, urlsplit(url).netloc) != ("https", "graph.microsoft.com"):
            raise ValueError("A delta cursor or continuation has an unexpected origin.")
        response = request(client, "GET", url, credential, GRAPH_SCOPE, allow_gone=True)
        if response.status_code == 410:
            if previous_link is None:
                raise RuntimeError("Graph couldn't establish a fresh delta cursor.")
            logging.warning("A delta cursor expired; re-enumerating the library and forcing a site refresh.")
            return drive_delta(client, drive_id, credential)
        body = response.json()
        if not isinstance(body.get("value"), list):
            raise ValueError("Expected a complete Graph delta page.")
        changed = changed or bool(body["value"])
        next_link, delta_link = body.get("@odata.nextLink"), body.get("@odata.deltaLink")
        if next_link and not delta_link:
            url = next_link
        elif delta_link and not next_link:
            if (urlsplit(delta_link).scheme, urlsplit(delta_link).netloc) != ("https", "graph.microsoft.com"):
                raise ValueError("The final delta cursor has an unexpected origin.")
            return delta_link, changed
        else:
            raise ValueError("A delta page must have either a continuation or a final cursor.")


def sync_site(settings, identity, sharepoint_identity, checkpoint):
    scope = {
        "tenant": settings.tenant_id, "site": settings.site_url,
        "search": settings.search_endpoint, "index": settings.index_name,
    }
    if checkpoint and (
        checkpoint.get("scope") != scope
        or not isinstance(checkpoint.get("delta_links"), dict)
        or any(not isinstance(link, str) or not link for link in checkpoint.get("delta_links", {}).values())
        or not isinstance(checkpoint.get("last_full_refresh"), (int, float))
    ):
        raise ValueError("The checkpoint is invalid or belongs to a different site/index. Review it before resetting.")
    previous_links = checkpoint["delta_links"] if checkpoint else {}
    links = {}
    changed = False
    with httpx.Client(timeout=60, follow_redirects=False) as client:
        for drive in site_drives(client, settings, sharepoint_identity):
            link, drive_changed = drive_delta(client, drive["id"], sharepoint_identity, previous_links.get(drive["id"]))
            links[drive["id"]] = link
            changed = changed or drive_changed
    changed = changed or links.keys() != previous_links.keys()
    last_refresh = checkpoint["last_full_refresh"] if checkpoint else 0
    if changed or not checkpoint or time.time() - last_refresh >= PERMISSIONS_REFRESH_SECONDS:
        ingest_site(settings, identity, sharepoint_identity)
        last_refresh = time.time()
    else:
        logging.info("No content changes detected; the periodic permissions refresh isn't due.")
    # Cursors precede ingestion so changes during a refresh are checked next time.
    return {"scope": scope, "delta_links": links, "last_full_refresh": last_refresh}


def site_files(client, settings, credential):
    """Enumerate every library and nested folder, following all Graph pages."""
    for drive in site_drives(client, settings, credential):
        library = urlsplit(drive["webUrl"])
        drive_url = f"{GRAPH_URL}/drives/{quote(drive['id'], safe='')}"
        folders = [(f"{drive_url}/root/children", unquote(library.path).rstrip("/"))]
        while folders:
            children_url, parent_path = folders.pop()
            items = collection(
                client, f"{children_url}?$select=id,name,eTag,file,folder,remoteItem,package",
                credential, GRAPH_SCOPE,
            )
            for item in items:
                item_url = f"{drive_url}/items/{quote(item['id'], safe='')}"
                path = f"{parent_path}/{item['name']}"
                if item.get("remoteItem") is not None or item.get("package") is not None:
                    logging.warning("Skipping a remote item or package; these aren't followed by this sample.")
                elif item.get("folder") is not None:
                    folders.append((f"{item_url}/children", path))
                elif item.get("file") is not None:
                    yield SourceFile(item_url, path, item["eTag"])
                else:
                    logging.warning("Skipping a non-file item in a document library.")


def read_file_info(client, settings, credential, source):
    item = request(
        client, "GET", source.item_url, credential, GRAPH_SCOPE,
        params={"$select": "id,name,size,webUrl,eTag,file"},
    ).json()
    if "file" not in item or not 0 < item["size"] <= MAX_FILE_BYTES:
        raise SkippedFile("empty or larger than 200 MiB")
    if item["eTag"] != source.etag:
        raise RuntimeError("The file changed after enumeration. Rerun after changes settle.")
    permissions = collection(client, f"{source.item_url}/permissions", credential, GRAPH_SCOPE)
    grants = permission_ids(permissions, settings.site_url)
    return item, grants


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
                    raise ValueError("Downloaded file exceeds 200 MiB.")
                parts.append(part)
            content = b"".join(parts)
    if not content or len(content) > MAX_FILE_BYTES:
        raise ValueError("Downloaded file must be nonempty and no larger than 200 MiB.")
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
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        result = request(client, "GET", operation, credential, scope).json()
        if result["status"].lower() == "succeeded":
            if result["result"].get("warnings"):
                raise SkippedFile("Content Understanding reported warnings; review the source file")
            markdown = "\n\n".join(c["markdown"] for c in result["result"]["contents"])
            if not markdown.strip():
                raise SkippedFile("no extractable text")
            return markdown
        if result["status"].lower() in {"failed", "canceled"}:
            raise RuntimeError("Content Understanding analysis didn't succeed.")
        time.sleep(3)
    raise TimeoutError("Content Understanding didn't complete in 30 minutes.")


def semantic_chunks(markdown):
    """Group paragraphs by heading; split oversized blocks without losing text."""
    encoding = tiktoken.get_encoding("cl100k_base")
    chunks, current = [], ""
    for block in re.split(r"\n\s*\n", markdown.strip()):
        if not block.strip():
            continue
        if len(encoding.encode(block, disallowed_special=())) > MAX_CHUNK_TOKENS:
            if current:
                chunks.append(current)
                current = ""
            while block:
                end = min(len(block), MAX_CHUNK_TOKENS)
                while len(encoding.encode(block[:end], disallowed_special=())) > MAX_CHUNK_TOKENS:
                    end //= 2
                chunks.append(block[:end])
                block = block[end:]
            continue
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
    if not chunks:
        raise SkippedFile("no extractable text")
    return chunks


def embed(client, settings, credential, chunks):
    vectors = []
    for start in range(0, len(chunks), BATCH_SIZE):
        vectors.extend(embed_batch(client, settings, credential, chunks[start:start + BATCH_SIZE]))
    return vectors


def embed_batch(client, settings, credential, chunks):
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


def write_batches(operation, documents):
    for start in range(0, len(documents), BATCH_SIZE):
        batch = documents[start:start + BATCH_SIZE]
        check_writes(operation(documents=batch), len(batch))


def ingest_file(settings, search, client, identity, sharepoint_identity, source):
    keys = []
    published = False
    try:
        item, (users, groups) = read_file_info(client, settings, sharepoint_identity, source)
        content = download_file(client, source.item_url, sharepoint_identity)
        markdown = extract_markdown(client, settings, identity, content)
        chunks = semantic_chunks(markdown)
        vectors = embed(client, settings, identity, chunks)
        _, latest_grants = read_file_info(client, settings, sharepoint_identity, source)
        if latest_grants != (users, groups):
            raise RuntimeError("The file's grants changed during processing. Rerun after changes settle.")
        documents = [
            {
                "id": f"{source.document_key}-{i}",
                "title": item["name"],
                "content": chunk,
                "content_vector": vectors[i],
                "document_url": item["webUrl"],
                "metadata_spo_item_path": source.path,
                "sharepoint_site_url": settings.site_url,
                "user_ids": users,
                "group_ids": groups,
            }
            for i, chunk in enumerate(chunks)
        ]
        keys = [{"id": document["id"]} for document in documents]
        write_batches(search.upload_documents, documents)
        published = True
        return len(documents)
    finally:
        if not published:
            write_batches(search.delete_documents, keys)


def ingest_site(settings: Settings, identity: TokenCredential, sharepoint_identity: TokenCredential):
    with SearchClient(
        settings.search_endpoint, settings.index_name, identity, api_version=SEARCH_API_VERSION,
    ) as search, httpx.Client(timeout=60, follow_redirects=False) as client:
        # Full refresh is intentionally simple: this index must belong only to this site.
        old_keys = [
            {"id": document["id"]}
            for document in search.search(search_text="*", select=["id"], enable_elevated_read=True)
        ]
        write_batches(search.delete_documents, old_keys)
        files = chunks = failed = 0
        skipped = Counter()
        for source in site_files(client, settings, sharepoint_identity):
            if os.path.splitext(source.path)[1].lower() not in DOCUMENT_EXTENSIONS:
                skipped["unsupported file type"] += 1
                logging.info("Skipped %s (document %s): unsupported file type.", source.path, source.document_key)
                continue
            try:
                count = ingest_file(settings, search, client, identity, sharepoint_identity, source)
            except SkippedFile as exc:
                # Permanent for this file version: skip it so the rest of the site still syncs.
                skipped[str(exc)] += 1
                logging.warning("Skipped %s (document %s): %s.", source.path, source.document_key, exc)
            except (ValueError, RuntimeError, TimeoutError, httpx.HTTPError, AzureError) as exc:
                failed += 1
                # HTTP exceptions can include a preauthenticated URL; don't log their text.
                reason = type(exc).__name__ if isinstance(exc, (httpx.HTTPError, AzureError)) else str(exc)
                logging.error("Document %s failed: %s", source.document_key, reason)
            else:
                files += 1
                chunks += count
                logging.info("Document %s uploaded %d chunks.", source.document_key, count)
        logging.info(
            "Site refresh: %d files, %d chunks, %d skipped files, %d failed files.",
            files, chunks, sum(skipped.values()), failed,
        )
        for reason, count in sorted(skipped.items()):
            logging.info("Skipped %d files: %s.", count, reason)
        if failed:
            # Failures may be transient, so keep the checkpoint unsaved and retry next time.
            raise RuntimeError(f"Site refresh incomplete: {failed} files failed; review document keys in the logs.")
        return files, chunks
