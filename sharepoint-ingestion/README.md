# SharePoint ingestion examples

These notebooks use your own SharePoint sites, content, and permissions. Each
example has its own dependencies and placeholder configuration so that future
examples can be run independently.

| Example | Description |
|---------|-------------|
| [Indexed SharePoint knowledge source](indexed-sharepoint/indexed_sharepoint.ipynb) | Create a secretless indexed SharePoint knowledge source with standard extraction and both `userIds` and `groupIds`, verify managed ingestion, and query its knowledge base using the retrieve SDK and a direct MCP client. |

## Run the indexed SharePoint example

1. Complete the notebook's prerequisites, including application consent,
   federated identity trust, Cognitive Services User on the extraction resource,
   and both Cognitive Services User and Cognitive Services OpenAI User on the
   model resource (which can be the same resource).
   The notebook links to the official setup instructions.
1. Open a terminal in `indexed-sharepoint` and create an isolated Python 3.10+
   environment:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python -m pip install -r requirements.txt
   Copy-Item sample.env .env
   ```

1. Replace every placeholder in `.env`, including `QUERY`. Choose a question
   answered by documents in your site's default library that your test user can
   access. For example, use "What is the difference between the incident
   severities?" only if your documents describe incident severities.
1. Run `az login --tenant <tenant-id>` as a **user**, not a service principal.
1. Select the virtual environment as the Jupyter kernel and run the notebook
   from its own folder, in order. Review the optional cleanup cell before
   enabling it.

The sample pins `azure-search-documents==12.1.0` and uses the GA Search API
`2026-10-01`. It uses `text-embedding-3-small` for embeddings and `gpt-5.4-mini`
for knowledge-base planning and answer synthesis. Supply your actual deployment
names separately. `AZURE_FOUNDRY_EXTRACTION_ENDPOINT` selects the Foundry resource
for Content Understanding in a supported region. It can match
`AZURE_FOUNDRY_ENDPOINT`, which hosts your models, or use a separate resource.
Assign each role on the resource it authorizes, as shown in the notebook.
Standard extraction uses Content Understanding; image
verbalization is disabled, so ingestion doesn't need an additional chat model.

The notebook creates billable Search ingestion resources and uses your Foundry
resource for extraction, embeddings, and model-backed retrieval. It doesn't
create Azure services, deploy models, grant roles, change application permissions,
or modify SharePoint content. Existing Search objects are never overwritten.
Use unused knowledge-source and knowledge-base names.

Don't commit `.env`, tokens, executed notebook outputs, or your source documents.
The cleanup cell removes the new knowledge base and source (including the source's
generated indexer, data source, skillset, and index), not your SharePoint documents
or Azure services.

## Official documentation

- [Create an indexed SharePoint knowledge source](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-sharepoint-indexed?pivots=python)
- [SharePoint indexer setup and secretless authentication](https://learn.microsoft.com/azure/search/search-how-to-index-sharepoint-online)
- [SharePoint ACL permissions and limitations](https://learn.microsoft.com/azure/search/search-indexer-sharepoint-access-control-lists)
- [Create a knowledge base and supported models](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-create-knowledge-base)
- [Retrieve action and MCP endpoint](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-retrieve?pivots=python)
- [Azure SDK 12.1.0 indexed-source example](https://github.com/Azure/azure-sdk-for-python/blob/azure-search-documents_12.1.0/sdk/search/azure-search-documents/samples/sample_knowledge_source_indexed.py)

The notebook adapts the indexed-source and message-based retrieval patterns from
`Azure/azure-sdk-for-python@azure-search-documents_12.1.0:sdk/search/azure-search-documents/samples/sample_knowledge_source_indexed.py`
and
`Azure/azure-sdk-for-python@azure-search-documents_12.1.0:sdk/search/azure-search-documents/samples/sample_agentic_retrieval.py`.
