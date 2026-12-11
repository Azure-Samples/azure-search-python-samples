# Fallback: push a SharePoint site's documents with their permissions

> **Additional-path sample, not the recommended SharePoint connector.**
> Prefer the [SharePoint (indexed) knowledge source](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-sharepoint-indexed).
> If you only need more enrichment or schema control, use the built-in
> [SharePoint indexer with your own skillset](https://learn.microsoft.com/azure/search/search-how-to-use-content-understanding-sharepoint).
> Use this sample only when a built-in ingestion option isn't suitable and you
> intend to own the source connection, permission extraction, processing, and
> refresh logic. **It isn't a production indexing application or a complete
> implementation of SharePoint authorization.**

## What this example demonstrates

A Python timer-triggered Azure Function checks Graph delta every 15 minutes.
On the first check, on detected changes, or when the 12-hour permissions refresh
is due, it enumerates **all document libraries and their subfolders in one
configured site**, following paginated Graph responses.
For each supported document, it reads the file's effective permissions,
including inherited grants, calls Content Understanding, groups Markdown along
paragraph and heading boundaries, creates embeddings, and uploads chunks and
permission fields through the Search push API. A `searchIndex` knowledge source
connects that index to a knowledge base. The local query command calls retrieve
with a delegated user token and displays the cited answer.

There is **no data source, indexer, or skillset** in this path. The Function owns
processing; Search owns query-time evaluation of the indexed grants.

This example supports:

- The document, text, and image inputs listed under
  [Content Understanding input file limits](https://learn.microsoft.com/azure/ai-services/content-understanding/service-limits#input-file-limits),
  using `prebuilt-layout` and GA API `2025-11-01`. The filename extensions are
  listed below. Each file must be nonempty and no larger than 200 MiB. CU's
  page, character, image-dimension, and input-content restrictions still apply.
- Direct and inherited, nonexpiring user/group grants returned by the
  [Graph file-permissions API](https://learn.microsoft.com/graph/api/driveitem-list-permissions).
  You don't need to break permission inheritance on the documents.
- Microsoft Entra user and group object IDs and native SharePoint site groups.
  Native groups remain group grants; the Function doesn't enumerate their members.
- A small layout-aware semantic chunker: Markdown paragraphs grouped by
  headings and a 500-token budget. Oversized blocks are split without discarding
  text. Embedding and Search writes use batches of up to 64 chunks; there is no
  fixed file-count or chunk-count cutoff. This is customer code, **not the
  built-in Content Understanding skill's semantic-chunking implementation**.

| Input category | Filename extensions |
|---|---|
| PDF and images | `.pdf`, `.tiff`, `.jpg`, `.jpeg`, `.jpe`, `.png`, `.bmp`, `.heif`, `.heic` |
| Office and other document formats | `.docx`, `.xlsx`, `.pptx`, `.docm`, `.xlsm`, `.pptm`, `.doc`, `.xls`, `.ppt`, `.odt`, `.ods`, `.odp`, `.epub` |
| Text, structured text, and email | `.txt`, `.html`, `.md`, `.rtf`, `.xml`, `.json`, `.csv`, `.tsv`, `.kml`, `.eml`, `.msg` |

Unsupported extensions, remote shortcuts, and packages such as OneNote notebooks
are reported and skipped. Audio and video require different CU analyzers and
aren't document inputs for this sample. An image is processed for document text
and layout, not for generated image descriptions.

There is no subsite traversal, list-item or ASPX ingestion, permission-ancestor
crawl, group expansion, guest-account validation, sharing-link support,
custom-role evaluation, image verbalization, or sensitivity-label enforcement.
Use controlled test data without those features. This example doesn't promise
all users with SharePoint access will receive results.

**Every refresh deletes and rebuilds the dedicated index's content.** A delta
check with no changes and no due permissions refresh doesn't rebuild it.
Retrieval can return empty or partial results during a refresh. Processing is
sequential, with no durable work queue or per-document progress checkpoint; use a small test site and review the
[refresh limitations](#refresh-semantics-and-intentional-omissions) before running.

### Automatic change checks

The timer calls `sync_site`, which consumes each document library's
[Graph delta feed](https://learn.microsoft.com/graph/api/driveitem-delta). It
follows every `@odata.nextLink`, including after empty pages, and saves only the
final `@odata.deltaLink` for the next check. A new or removed library, or any
delta item (including a deletion), triggers a full site refresh. Expired
cursors (`410 Gone`) trigger a fresh delta enumeration and full refresh.

**This is change detection, not per-document incremental indexing.** If one
file changes, the sample refreshes the site, keeping the example small. A
successful no-change check avoids CU, embedding, and Search write calls.

The Function saves its checkpoint in a private `<prefix>-state` Blob container
in the identity-based host-storage account. It creates that container if
needed. It uses the attached managed identity, not a storage connection string.
The checkpoint contains opaque delta URLs; keep it private and don't log or
share it. New cursors are saved only after processing succeeds; skipped files
don't count as failures. Failed refreshes
leave the saved checkpoint unchanged so the next check retries.

Delta isn't a complete authorization-change or revocation mechanism. The
Function also requests a full permissions/content refresh on the next timer
check after 12 hours have elapsed since the last successful refresh. Directory
membership and all SharePoint policy changes aren't promised by drive delta.
The refresh interval isn't an authorization freshness guarantee.

### Why customer-owned infrastructure can matter

A customer might need source requests to leave infrastructure with
customer-controlled network egress, such as an approved fixed outbound IP.
Built-in indexers execute in Microsoft-managed infrastructure, not on a
customer-enrolled device. A customer-operated pipeline can place **its source
requests** in an environment approved by the customer's administrators.

**Push doesn't bypass Conditional Access or change SharePoint policy.** Confirm
that the specific workload identity, IP restrictions, and policies allow the
selected calls. An Azure Function's managed identity isn't a compliant user
device and doesn't satisfy a device requirement simply because the customer
owns the Function app. Configuring fixed egress is outside this sample.

Also, native SharePoint-group authorization can require **Search-to-SharePoint
calls at query time**, using the index's connector app registration. Moving
ingestion into a Function doesn't move that resolution into the Function. If a
policy blocks those calls, this design isn't an end-to-end solution for that
policy. Review the [SharePoint connector limitations](https://learn.microsoft.com/azure/search/search-how-to-index-sharepoint-online#limitations-and-considerations)
and [group-resolution configuration](https://learn.microsoft.com/azure/search/search-indexer-sharepoint-access-control-lists#configure-sharepoint-groups-support)
with your identity and network administrators.

### Logic Apps alternative

If workflow orchestration or an existing SharePoint connection is a better fit,
consider [Azure Logic Apps and its SharePoint connector](https://learn.microsoft.com/connectors/sharepointonline/).
You can orchestrate a small custom permission-and-push step rather than write
a new connector. Review the connector's authentication, operation support, and
policy constraints first; it doesn't automatically supply a complete Search ACL
payload or make a connection secretless. The authorization responsibilities below
remain the same.

## Permission contract

Each chunk carries the same source grants. The schema follows the
[push permission-field contract](https://learn.microsoft.com/azure/search/search-index-access-control-lists-and-rbac-push-api)
and the [SharePoint group configuration](https://learn.microsoft.com/azure/search/search-indexer-sharepoint-access-control-lists#configure-sharepoint-groups-support):

| Index field | Source and purpose |
|---|---|
| `user_ids` | `Collection(Edm.String)` annotated `permissionFilter: userIds`. Values are Microsoft Entra user object IDs from Graph `grantedToV2.user.id`. |
| `group_ids` | `Collection(Edm.String)` annotated `permissionFilter: groupIds`. Values are Microsoft Entra group object IDs or native `spg:<site-url>:<site-principal-id>` values. The native principal ID is numeric and local to the originating site, not a global Graph group GUID. |
| `sharepoint_site_url` | The originating site, annotated `sharepointSiteUrl: true`, for native site-group resolution. This example uses one site. |
| `metadata_spo_item_path` | Each document's decoded server-relative file path, kept nonretrievable as source context. This custom path doesn't implement built-in connector permission synchronization. |

`permissionFilterOption` is enabled. Permission fields aren't retrievable and
aren't sent to Content Understanding, the embedding deployment, or the chat model.
The [Graph identity-set reference](https://learn.microsoft.com/graph/api/resources/sharepointidentityset)
distinguishes Entra `user`/`group` IDs from `siteUser`, `siteGroup`, and
`sharePointGroup` identifiers. The sample never treats a numeric site-user ID or
an email address as an Entra object ID.

The Function calls `/drives/{drive-id}/items/{item-id}/permissions` for each
file. Graph documents this collection as the file's **effective sharing
permissions**, including grants inherited from ancestors. The sample uses those
returned grants rather than copying folder ACLs onto descendants or walking
parent role assignments. It doesn't require `inheritedFrom`, because
[SharePoint drive permissions don't reliably expose that property](https://learn.microsoft.com/graph/api/resources/permission).

The reader app must be able to read the complete permissions collection, not
just grants applying to itself. For each file, the sample rejects links,
invitations, grants with an expiration date, and unsupported or unresolved
principals rather than publishing an incomplete set of grants. Graph's
`0001-01-01T00:00:00Z` sentinel means no expiration.

### Skipped versus failed files

A file the sample can't publish as-is is **skipped**: it isn't indexed, and the
log names its path, its document key, and the reason, for example:

```text
Skipped /sites/contoso/Shared Documents/plan.docx (document 3f2a...): sharing link grant.
```

Skip reasons are an unsupported file type, a sharing link, an invitation, an
expiring grant, an unsupported role, an application or device grant, an
unresolved principal, a native SharePoint group without a numeric site
principal ID, no supported grants, more than 1,000 users or groups, an empty
or oversized file, no extractable text, or Content Understanding warnings.
Retrying won't help until someone changes the file or its permissions, so
skipped files don't block the refresh. The `Site refresh` summary counts skipped
files by reason. To include a skipped file, change its SharePoint permissions
(for example, remove the sharing link) or the file; the next refresh picks it up.

Other errors, such as throttling, transport, Content Understanding, embedding,
or Search write errors, or a file or its grants changing during processing,
are **failures**. They might be transient, so the Function finishes the
remaining files, then fails the invocation without saving the checkpoint, and
the next check retries the full refresh.

The three objects created by `sample.py setup` are an index, a search index
knowledge source, and a knowledge base. The Function isn't creating an
`indexedSharePoint` knowledge source. Similar chunk fields don't make a custom
pipeline equivalent to the built-in connector.

## Prerequisites and identities

Use the global Azure cloud and a single tenant for this example. You need:

- A Basic-or-higher Search service in an [agentic retrieval-supported region](https://learn.microsoft.com/azure/search/search-region-support),
  with Entra data-plane authentication and a system-assigned managed identity.
- A model-hosting Foundry resource with deployments of `text-embedding-3-small`
  and supported knowledge base model `gpt-5.4-mini`.
- A Foundry resource in a [Content Understanding-supported region](https://learn.microsoft.com/azure/ai-services/content-understanding/language-region-support)
  providing the `prebuilt-layout` analyzer. It can be the model resource if both
  capabilities are available there.
- A **dedicated** Python 3.12 Azure Function app with a user-assigned managed
  identity, identity-based host **and deployment** storage, and outbound
  connectivity to Entra, Graph, SharePoint downloads, Foundry, and Search. For example,
  use Flex Consumption with managed-identity deployment storage. This sample
  doesn't provision Azure infrastructure. Follow
  [Create a Python Function app](https://learn.microsoft.com/azure/azure-functions/create-first-function-vs-code-python)
  and [identity-based host storage configuration](https://learn.microsoft.com/azure/azure-functions/functions-identity-based-connections-tutorial).
- A hosting plan that supports `functionTimeout: "-1"`, such as Flex Consumption.
  The sample removes the former ten-minute limit so a site isn't silently
  reduced to the first few files. This isn't durable execution: scale-in,
  platform updates, or restarts can still interrupt a run. See
  [Function timeout behavior](https://learn.microsoft.com/azure/azure-functions/functions-scale#function-app-time-out-duration).
- Python 3.10+ and Azure CLI locally for setup and querying. Use Functions Core
  Tools v4 for publishing. Don't try to run the Function's managed identity on
  your workstation or substitute a client secret.

### Roles and application permissions

Ask an authorized administrator to make the assignments. The sample doesn't
grant roles or create app registrations.

| Identity | Permission | Scope/purpose |
|---|---|---|
| Local setup user | **Search Service Contributor** | Search service: create and delete the three demo Search objects. |
| Local query user | **Search Index Data Reader** | [Demo knowledge base](https://learn.microsoft.com/azure/search/search-security-rbac#grant-access-to-a-single-knowledge-base) or Search service: authorize retrieve calls. An index-scoped assignment alone isn't enough. The user still needs a matching file grant. |
| Function managed identity | **Search Index Data Contributor** | Demo index: enumerate existing chunk keys with elevated read for full-refresh cleanup, then delete and upload chunks. This identity doesn't need Search schema-management permissions and isn't the delegated query user. |
| Function managed identity | **Cognitive Services Content Understanding Reader** | Extraction Foundry resource: submit analysis and read results, without analyzer write access. See [Content Understanding roles](https://learn.microsoft.com/azure/ai-services/content-understanding/concepts/secure-communications#managed-identities). |
| Function managed identity | **Cognitive Services OpenAI User** | Model Foundry resource: call embeddings. |
| Function managed identity | **Storage Blob Data Owner** | Host-storage account: minimum for this timer-only app's identity-based `AzureWebJobsStorage` connection; also covers the private sample checkpoint container. Assign **Storage Table Data Contributor** for host diagnostic events, as described in the [Functions connection requirements](https://learn.microsoft.com/azure/azure-functions/functions-identity-based-connections-tutorial). Other triggers or bindings can require additional roles. |
| SharePoint reader app | Microsoft Graph **application** `Files.Read.All`, `Sites.FullControl.All`, with admin consent | Enumerate the site's document libraries and read files and effective permissions, including native groups. This test configuration follows the [ACL permission matrix](https://learn.microsoft.com/azure/search/search-indexer-sharepoint-access-control-lists#permissions-by-acl-scenario). The reader uses Graph and preauthenticated downloads, not SharePoint REST permission traversal. Use a disposable test site and review the broad scopes. The code only reads. |
| Search managed identity | **Cognitive Services OpenAI User** and **Cognitive Services User** | Model Foundry resource: query-time vectorization and [knowledge base model access](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-create-knowledge-base#configure-access). |
| Search group-resolver app | SharePoint **application** `Sites.FullControl.All` and `User.Read.All`, with admin consent | Native SharePoint-group lookup at query time, as documented in the [ACL permission matrix](https://learn.microsoft.com/azure/search/search-indexer-sharepoint-access-control-lists#permissions-by-acl-scenario). |

The reader permissions are a simple test configuration, not a claim of the
least privilege possible for every tenant. For a scoped deployment, have your
administrator evaluate `Sites.Selected` and the required explicit site grants.
Don't assume admin consent grants site access under `Sites.Selected`.

Configure two [application-to-managed-identity trust relationships](https://learn.microsoft.com/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity):

1. The **reader app** trusts the **user-assigned managed identity** attached to
   the Function app. Use the identity's **principal (object) ID** as the
   federation subject and its **client ID** as
   `FUNCTION_MANAGED_IDENTITY_CLIENT_ID`. Set the reader app's client ID as
   `SHAREPOINT_APPLICATION_ID`. The Function exchanges its managed-identity
   assertion for this app's Graph access token. It uses its
   user-assigned identity directly for Search, extraction, and embeddings.
1. The **group-resolver app** trusts the **Search** managed identity. Set its
   client ID as `SHAREPOINT_QUERY_APPLICATION_ID` and the Search managed
   identity's **application/client ID** as
   `SHAREPOINT_QUERY_FEDERATED_APPLICATION_ID`. Don't substitute the principal ID
   or the federated credential record ID. These values populate
   `sharePointConnectorAppRegistration` on the index.

No client secret, certificate, Search key, model key, or public HTTP ingestion
endpoint is used. Managed identity authenticates the timer-triggered Function;
it has no HTTP trigger to protect with a function key. The Function suppresses
HTTPX request and HTTP Core debug logs to keep preauthenticated download URLs
and delta cursors out of those logs.

## Run end to end

### 1. Configure and create the Search objects

In this directory:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item sample.env .env
```

Replace **every** placeholder in `.env`, including `QUERY`. Set
`SHAREPOINT_SITE_URL` to the canonical site URL without a trailing slash.
There is no individual file-path setting: the Function enumerates all libraries
and subfolders in that site, including system libraries returned by Graph.
Subsites aren't followed. Use an unused `RESOURCE_PREFIX`; don't reuse an
existing application's index. Start with a small test site containing supported
documents and controlled user/group grants.

```powershell
az login --tenant <tenant-id>
.\.venv\Scripts\python sample.py setup
```

Expected: a new `<prefix>-index`, `<prefix>-ks`, and `<prefix>-kb`. Creation
rejects existing names. The index initially has no documents. Grant the Function
identity **Search Index Data Contributor** on the new index.

### 2. Configure and publish the Function

In the Function app's environment variables, set these values from `.env`:

```text
AZURE_TENANT_ID
RESOURCE_PREFIX
FUNCTION_MANAGED_IDENTITY_CLIENT_ID
SHAREPOINT_INGESTION_SCHEDULE
SHAREPOINT_APPLICATION_ID
SHAREPOINT_SITE_URL
AZURE_SEARCH_ENDPOINT
AZURE_FOUNDRY_EXTRACTION_ENDPOINT
AZURE_FOUNDRY_ENDPOINT
AZURE_FOUNDRY_EMBEDDING_DEPLOYMENT
```

Set `FUNCTIONS_WORKER_RUNTIME=python` where required by your hosting plan.
Configure host storage with
`AzureWebJobsStorage__accountName=<host-storage-account>`,
`AzureWebJobsStorage__credential=managedidentity`, and
`AzureWebJobsStorage__clientId=<function-user-assigned-managed-identity-client-id>`.
Assign the host-storage roles to that identity.
Don't leave an `AzureWebJobsStorage` connection string that overrides the identity
settings. For hosting plans that configure deployment storage separately, follow
that plan's identity-based deployment-storage guidance too. For
[Flex Consumption deployment settings](https://learn.microsoft.com/azure/azure-functions/flex-consumption-how-to#configure-deployment-settings),
select user-assigned managed identity authentication and the same identity, not the default
deployment-storage connection string. The identity needs **Storage Blob Data
Contributor** on a separate deployment-storage account; the host account's
**Storage Blob Data Owner** already covers blob access if you use the same
account. Configuring host storage alone doesn't configure deployment storage.

The Function doesn't load `.env`; `.funcignore` excludes it from publishing.
Publish only to the dedicated sample app:

```powershell
func azure functionapp publish <function-app-name>
```

The timer checks every 15 minutes by default and doesn't run automatically at
startup. To verify the deployed app without a master key or a long wait,
temporarily set `SHAREPOINT_INGESTION_SCHEDULE` to `0 */2 * * * *` (every two
minutes) only for a small test site. In the Azure portal, open
`copy_site_documents` and use **Monitor**
to check for a successful invocation and
`Site check completed; checkpoint saved.` The first check should also log
`Site refresh: N files, M chunks, ...`. Compare the
processed count and per-file logs with the supported documents in your site's
libraries, including nested folders. Check the `Site refresh` summary and the
`Skipped N files: <reason>` lines for skipped or failed files. A second check without source changes should log
`No content changes detected; the periodic permissions refresh isn't due.`
Restore the 15-minute schedule after the test and
ensure a normal refresh finishes before the next scheduled run. If enumeration
or any file fails, don't treat the partial index as a complete refresh.

For an end-to-end change check, add, update, and then delete a controlled
document in the test site, waiting for a successful check between operations.
Confirm that the cited content changes accordingly and that deleted content
is no longer returned after indexing visibility catches up. Test permission
changes separately; a no-change delta result doesn't prove unchanged access.

The first tokenizer use may download its public vocabulary file. Outbound
network rules must permit it. The vocabulary contains no customer document data.

### 3. Query using the user's token

Wait briefly for indexing visibility, then sign in locally as an allowed user:

```powershell
az login --tenant <tenant-id>
.\.venv\Scripts\python sample.py query
```

Expected: an answer with reference markers and source metadata pointing to
accessible SharePoint files from the site. The operation credential authorizes Search access;
`x-ms-query-source-authorization` supplies the delegated end-user identity for
permission evaluation. The CLI inspects token claims only to reject an accidental
app login; Search validates the token. Never print or save tokens.

Set `QUERY` to a question the file can answer. For a short test file, include
its file name or a distinctive phrase so retrieval can find the right chunk.

Test direct file grants and inherited folder, library, or site grants using
controlled documents. Exercise user, Entra group, and native SharePoint group
grants independently. For the native-group test, confirm that the user is a
direct member of a granted SharePoint group and has no separate matching user
or Entra group grant on the file. Seeing the native group IDs in the index
confirms ingestion, not that Search resolved the membership. Then repeat a
question that returned a citation, using an account with the Search query role
but no matching file grant. The file shouldn't be cited or used in the answer.
Other authorized documents may still be returned; use a question whose answer
appears only in the denied document. If no cited answer remains, the command
raises `No cited answer`.

### 4. Stop and clean up

Stop the dedicated Function app before deleting the Search objects, to prevent
the timer from trying to write again:

```powershell
az functionapp stop --resource-group <function-resource-group> --name <function-app-name>
.\.venv\Scripts\python sample.py cleanup --yes
```

Cleanup deletes only the three named Search objects. Review your prefix first.
Delete the dedicated Function app and storage account through their documented
Azure lifecycle operations when finished, and ask your administrator to remove
the test app permissions, trust relationships, and role assignments. The sample
doesn't delete SharePoint documents or Foundry deployments.
The CLI also doesn't remove the `<prefix>-state` container. After stopping the
Function, delete that sample container separately if you retain the host-storage
account. Don't delete the host's own containers. Before recreating the demo index
or changing the analyzer/model/chunking configuration, remove the sample's
`checkpoint.json` blob so the next check performs a full refresh.

## Refresh semantics and intentional omissions

The target index is dedicated to **this one site**. Keep the site and prefix
unchanged during a run. To switch sites, stop the Function and clean up the
old index first.

At the start of each triggered refresh, the Function enumerates and deletes all existing
chunk keys in the dedicated index. It then walks the site's document libraries
and subfolders and processes supported files sequentially. This full rebuild
removes content from earlier runs for files that were deleted, moved out of the
site, or are no longer supported. It isn't an incremental sync.

Chunk keys include a hash of the Graph drive/item address, so identically named
files in different libraries or folders don't overwrite each other. Each
chunk carries that file's own effective grants. A failed upload triggers an
attempt to delete all chunks from that file, including uncertain or partial
writes. Per-document write failures are errors; they aren't treated as success.
Other supported files are still attempted. Skipped files don't fail the
invocation; any [failed file](#skipped-versus-failed-files) causes the overall
invocation to fail after logging a summary.

This is deliberately simple and **temporarily removes all searchable content**
at the start of each refresh. Enumeration failure or an interrupted refresh leaves an
empty or partial index. An interrupted or failed cleanup needs operator review.
Index changes are eventually visible, not an instantaneous authorization
transaction.

The Function checks the file tag against enumeration and rereads the supported
grants before upload, rejecting a file if they changed. This isn't atomic with
upload, doesn't monitor every SharePoint policy, and doesn't provide a
revocation guarantee. An ancestor change after its child's last check can still
race with upload. Permission changes can remain visible until the next
successful refresh and index update. The 12-hour permissions refresh isn't a security freshness SLA.

There is a delta checkpoint but no per-document work checkpoint. An interrupted
refresh doesn't save its pending delta cursors; the next check retries the full rebuild.
Large sites, large individual documents, throttling, and long-running analysis
need a separately designed ingestion pipeline; don't add production orchestration
to this demonstration or rely on its unbounded timeout as a completion guarantee.

There is no production deployment template, durable queue, retry orchestration,
per-document incremental reconciliation engine, or general-purpose SharePoint permissions
implementation here. If you need those capabilities, use the supported built-in
ingestion paths where possible or design and validate your own pipeline.

## Public references

This sample was written from public API contracts. It contains no internal
repository code or internal connector implementation.

- [Microsoft Graph drive item permissions](https://learn.microsoft.com/graph/api/driveitem-list-permissions)
- [List a site's document libraries](https://learn.microsoft.com/graph/api/drive-list)
- [List folder contents and follow pages](https://learn.microsoft.com/graph/api/driveitem-list-children)
- [Track document-library changes with Graph delta](https://learn.microsoft.com/graph/api/driveitem-delta)
- [Content Understanding input limits](https://learn.microsoft.com/azure/ai-services/content-understanding/service-limits#input-file-limits)
- [Download drive item content and redirects](https://learn.microsoft.com/graph/api/driveitem-get-content)
- [Content Understanding Analyze Binary API](https://learn.microsoft.com/rest/api/contentunderstanding/content-analyzers/analyze-binary?view=rest-contentunderstanding-2025-11-01)
- [Search permission push API](https://learn.microsoft.com/azure/search/search-index-access-control-lists-and-rbac-push-api)
- [SharePoint native group configuration](https://learn.microsoft.com/azure/search/search-indexer-sharepoint-access-control-lists#configure-sharepoint-groups-support)
- [Search index knowledge sources](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-search-index)
- [Knowledge base retrieve and query-time authorization](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-retrieve#query-time-authorization)
