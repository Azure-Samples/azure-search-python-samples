import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import tiktoken

from function_app import app
from pipeline import (
    MAX_CHUNKS,
    Settings,
    collection,
    download_file,
    extract_markdown,
    ingest_file,
    permission_ids,
    read_file_info,
    semantic_chunks,
)
from sample import definitions

USER = "11111111-1111-4111-8111-111111111111"
GROUP = "22222222-2222-4222-8222-222222222222"
SITE = "https://example.sharepoint.com/sites/demo"


def settings():
    return Settings(
        tenant_id=USER,
        application_id=GROUP,
        site_url=SITE,
        file_path="/sites/demo/Shared Documents/Example.pdf",
        search_endpoint="https://example.search.windows.net",
        index_name="demo-index",
        extraction_endpoint="https://extract.services.ai.azure.com",
        model_endpoint="https://models.services.ai.azure.com",
        embedding_deployment="small-embedding",
    )


def grant(**identity):
    return {"roles": ["read"], "grantedToV2": identity}


def identity():
    credential = Mock()
    credential.get_token.return_value.token = "synthetic-token"
    return credential


class PermissionTests(unittest.TestCase):
    def test_native_groups_remain_separate_from_entra_groups(self):
        grants = [
            grant(user={"id": USER}, siteUser={"id": "17"}),
            grant(group={"id": GROUP}),
            grant(siteGroup={"id": "8"}),
            grant(sharePointGroup={"id": GROUP, "principalId": "9"}),
            grant(user={"id": USER}),
        ]
        users, groups = permission_ids(grants, SITE)
        self.assertEqual(users, [USER])
        self.assertEqual(groups, sorted([GROUP, f"spg:{SITE}:8", f"spg:{SITE}:9"]))

    def test_unsupported_grants_reject_the_entire_set(self):
        unsupported = [
            {**grant(user={"id": USER}), "link": {"scope": "anonymous"}},
            {**grant(user={"id": USER}), "expirationDateTime": "2027-01-01T00:00:00Z"},
            {**grant(user={"id": USER}), "inheritedFrom": {"id": "parent"}},
            {"roles": ["read"], "invitation": {"email": "example@example.test"}},
            grant(siteUser={"id": "17"}),
            grant(application={"id": GROUP}),
            grant(user={"id": "example@example.test"}),
            grant(sharePointGroup={"id": GROUP}),
            {"roles": ["custom"], "grantedToV2": {"user": {"id": USER}}},
        ]
        for invalid in unsupported:
            with self.subTest(grant=invalid), self.assertRaises((ValueError, KeyError)):
                permission_ids([grant(user={"id": USER}), invalid], SITE)
        with self.assertRaises(ValueError):
            permission_ids([], SITE)


class FunctionIdentityTests(unittest.TestCase):
    def test_timer_uses_configured_user_assigned_identity_for_federation(self):
        run = app.get_functions()[0].get_user_function()
        configuration = settings()
        with (
            patch.dict("os.environ", {"FUNCTION_MANAGED_IDENTITY_CLIENT_ID": USER}),
            patch("function_app.Settings.from_environment", return_value=configuration),
            patch("function_app.ManagedIdentityCredential") as managed,
            patch("function_app.ClientAssertionCredential") as federated,
            patch("function_app.ingest_file", return_value=1) as ingest,
        ):
            managed_identity = managed.return_value.__enter__.return_value
            managed_identity.get_token.return_value.token = "synthetic-assertion"
            run(None)
            managed.assert_called_once_with(client_id=USER)
            self.assertEqual(federated.call_args.kwargs["client_id"], configuration.application_id)
            self.assertEqual(federated.call_args.kwargs["func"](), "synthetic-assertion")
            managed_identity.get_token.assert_called_once_with("api://AzureADTokenExchange/.default")
            ingest.assert_called_once_with(configuration, managed_identity, federated.return_value.__enter__.return_value)


class SourceTests(unittest.TestCase):
    def test_default_library_path_and_unique_acl_check(self):
        paths = []
        unique = True

        def respond(request):
            paths.append(request.url.path)
            path = request.url.path
            if request.url.host == "example.sharepoint.com":
                return httpx.Response(200, json={"HasUniqueRoleAssignments": unique})
            if path.endswith("/permissions"):
                return httpx.Response(200, json={"value": [grant(siteGroup={"id": "8"})]})
            if "/root:/" in path:
                self.assertTrue(path.endswith("/root:/Example.pdf"))
                return httpx.Response(200, json={
                    "id": "file", "name": "Example.pdf", "size": 20, "file": {},
                    "webUrl": f"{SITE}/Shared%20Documents/Example.pdf", "eTag": "one",
                    "parentReference": {"driveId": "drive"},
                })
            if path.endswith("/drive"):
                return httpx.Response(200, json={"id": "drive", "webUrl": f"{SITE}/Shared%20Documents"})
            return httpx.Response(200, json={"id": "site-id"})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            item, _, grants = read_file_info(client, settings(), identity())
            self.assertEqual(item["id"], "file")
            self.assertEqual(grants, ([], [f"spg:{SITE}:8"]))
            unique = False
            with self.assertRaisesRegex(ValueError, "unique file-level"):
                read_file_info(client, settings(), identity())

    def test_all_permission_pages_and_cross_origin_rejection(self):
        def respond(request):
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json={"value": [grant(group={"id": GROUP})]})
            return httpx.Response(200, json={
                "value": [grant(user={"id": USER})],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/permissions?page=2",
            })

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            result = collection(client, "https://graph.microsoft.com/v1.0/permissions", identity(), "scope")
            self.assertEqual(permission_ids(result, SITE), ([USER], [GROUP]))
        with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
            200, json={"value": [], "@odata.nextLink": "https://outside.example/permissions"},
        ))) as client:
            with self.assertRaisesRegex(ValueError, "continuation origin"):
                collection(client, "https://graph.microsoft.com/v1.0/permissions", identity(), "scope")

    def test_download_redirect_never_receives_the_graph_token(self):
        def respond(request):
            if request.url.host == "graph.microsoft.com":
                self.assertEqual(request.headers["Authorization"], "Bearer synthetic-token")
                return httpx.Response(302, headers={"Location": f"{SITE}/download?temporary=value"})
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, content=b"%PDF-example")

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(
                download_file(client, "https://graph.microsoft.com/v1.0/drives/d/items/i", identity()),
                b"%PDF-example",
            )
        with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
            302, headers={"Location": "https://outside.example/file"},
        ))) as client:
            with self.assertRaisesRegex(ValueError, "download redirected"):
                download_file(client, "https://graph.microsoft.com/v1.0/drives/d/items/i", identity())


class EnrichmentTests(unittest.TestCase):
    def test_semantic_boundaries_and_token_budget(self):
        markdown = "# First\n\n" + "A short paragraph. " * 120 + "\n\n# Second\n\nUnicode: cafe and a table."
        chunks = semantic_chunks(markdown)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(chunks[-1].startswith("# Second"))
        self.assertEqual("\n\n".join(chunks), markdown)
        encoding = tiktoken.get_encoding("cl100k_base")
        self.assertTrue(all(len(encoding.encode(c)) <= 500 for c in chunks))
        with self.assertRaisesRegex(ValueError, "paragraph exceeds"):
            semantic_chunks("word " * 600)

    def test_content_understanding_binary_and_polling(self):
        calls = []

        def respond(request):
            calls.append(request)
            if request.method == "POST":
                self.assertEqual(request.content, b"example document")
                return httpx.Response(202, headers={
                    "Operation-Location": "https://extract.services.ai.azure.com/contentunderstanding/analyzerResults/id",
                })
            return httpx.Response(200, json={
                "status": "Succeeded", "result": {"contents": [{"markdown": "# Heading\n\nParagraph."}]},
            })

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(extract_markdown(client, settings(), identity(), b"example document"), "# Heading\n\nParagraph.")
        self.assertEqual(len(calls), 2)


class PushTests(unittest.TestCase):
    def run_pipeline(self, failure=None):
        configuration = settings()
        grants = ([USER], [GROUP, f"spg:{SITE}:8"])
        item = {"name": "Example.pdf", "eTag": "one", "webUrl": f"{SITE}/Example.pdf"}
        search = Mock()
        successful_delete = [SimpleNamespace(succeeded=True) for _ in range(MAX_CHUNKS)]
        search.delete_documents.return_value = successful_delete
        search.upload_documents.return_value = [
            SimpleNamespace(succeeded=True), SimpleNamespace(succeeded=failure != "partial"),
        ]
        if failure == "incomplete":
            search.upload_documents.return_value = []
        if failure == "network":
            search.upload_documents.side_effect = httpx.ReadTimeout("synthetic transport failure")
        snapshots = [(item, "https://graph.microsoft.com/v1.0/items/file", grants)] * 2
        if failure == "changed":
            snapshots[1] = ({**item, "eTag": "two"}, "url", grants)
        if failure == "permissions":
            snapshots[1] = (item, "url", ([USER], [GROUP]))
        with ExitStack() as stack:
            stack.enter_context(patch("pipeline.SearchClient")).return_value.__enter__.return_value = search
            read = stack.enter_context(patch("pipeline.read_file_info", side_effect=snapshots))
            download = stack.enter_context(patch("pipeline.download_file", return_value=b"file bytes"))
            extract = stack.enter_context(patch(
                "pipeline.extract_markdown", return_value="# Heading\n\nExample.\n\n# Second\n\nAnother paragraph.",
            ))
            embedding = stack.enter_context(patch("pipeline.embed", return_value=[[0.1] * 1536, [0.2] * 1536]))
            if failure:
                with self.assertRaises((RuntimeError, httpx.ReadTimeout)):
                    ingest_file(configuration, identity(), identity())
            else:
                self.assertEqual(ingest_file(configuration, identity(), identity()), 2)
        return configuration, search, read, download, extract, embedding

    def test_every_pushed_chunk_preserves_grants_without_model_exposure(self):
        configuration, search, read, _, extract, embedding = self.run_pipeline()
        documents = search.upload_documents.call_args.kwargs["documents"]
        self.assertEqual(len(documents), 2)
        for document in documents:
            self.assertEqual(document["user_ids"], [USER])
            self.assertEqual(document["group_ids"], [GROUP, f"spg:{SITE}:8"])
            self.assertEqual(document["sharepoint_site_url"], SITE)
            self.assertEqual(document["metadata_spo_item_path"], configuration.file_path)
            self.assertEqual(document["document_url"], f"{SITE}/Example.pdf")
        self.assertEqual(documents[0]["content_vector"], [0.1] * 1536)
        self.assertEqual(documents[1]["content_vector"], [0.2] * 1536)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(extract.call_args.args[-1], b"file bytes")
        self.assertEqual(embedding.call_args.args[-1], ["# Heading\n\nExample.", "# Second\n\nAnother paragraph."])
        self.assertEqual(search.delete_documents.call_count, 1)

    def test_changed_source_partial_upload_and_uncertain_upload_are_not_success(self):
        for failure in ("changed", "permissions", "partial", "incomplete", "network"):
            with self.subTest(failure=failure):
                _, search, *_ = self.run_pipeline(failure)
                self.assertEqual(search.delete_documents.call_count, 2)
                if failure in ("changed", "permissions"):
                    search.upload_documents.assert_not_called()

    def test_setup_wires_native_resolution_and_never_returns_acl_fields(self):
        index, source, base = definitions(settings(), GROUP, USER, "reasoning-mini")
        payload = index.as_dict()
        fields = {field["name"]: field for field in payload["fields"]}
        self.assertEqual(payload["permissionFilterOption"], "enabled")
        self.assertEqual(payload["sharePointConnectorAppRegistration"]["applicationId"], GROUP)
        self.assertEqual(payload["sharePointConnectorAppRegistration"]["federatedCredentialId"], USER)
        self.assertTrue(fields["sharepoint_site_url"]["sharepointSiteUrl"])
        for name, kind in (("user_ids", "userIds"), ("group_ids", "groupIds")):
            self.assertEqual(fields[name]["permissionFilter"], kind)
            self.assertFalse(fields[name]["retrievable"])
        self.assertEqual(source.as_dict()["kind"], "searchIndex")
        self.assertEqual(
            {f["name"] for f in source.as_dict()["searchIndexParameters"]["sourceDataFields"]},
            {"title", "document_url"},
        )
        self.assertEqual(base.as_dict()["knowledgeSources"], [{"name": source.name}])


if __name__ == "__main__":
    unittest.main()
