# Customized SharePoint ingestion with Azure AI Search

Use the [customized SharePoint index notebook](customized_sharepoint_index.ipynb)
when the [SharePoint (indexed) knowledge source API](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-sharepoint-indexed)
doesn't offer enough control over the index schema, chunking, or enrichment. If
the managed API meets your needs, use it instead. It generates and maintains
the ingestion objects for you.

This example creates and maintains its own index, SharePoint data source,
skillset, and indexer. The skillset uses Content Understanding for semantic
chunking and an embedding skill to vectorize the chunks. The index vectorizes
text queries and preserves both user and group permissions on every chunk.
A `searchIndex` knowledge source connects that existing index to a knowledge
base; it doesn't manage ingestion.

The notebook shows how to return custom field values with each citation from
the knowledge base retrieve API. File extension, last modified time, and
original file size come from built-in library metadata, so you can run the
sample without adding columns to SharePoint. The notebook explains how to map
your own fields, including columns you've configured in SharePoint.

## Run the sample

1. Follow the notebook's prerequisites for Search RBAC, SharePoint app
   permissions and federation, and the managed identity roles on each Foundry
   resource. Use a small test library with DOCX or PDF files.
1. In this directory, create a Python 3.10 or later environment and configure
   the sample:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python -m pip install -r requirements.txt
   Copy-Item sample.env .env
   ```

1. Fill in `.env`, choose an unused `RESOURCE_PREFIX`, and set `QUERY` to a
   question answered by documents your test user can access.
1. Run `az login --tenant <tenant-id>` as a user. Select the virtual environment
   as the notebook kernel and run the notebook in order.
1. Verify that retrieve returns a cited answer and displays the three custom
   values from `references[*].source_data`. When finished, use the cleanup cell
   to remove the six Search objects created by the notebook. Don't commit
   `.env` or executed outputs.

## Reference

- [Choose a SharePoint extraction pipeline](https://learn.microsoft.com/azure/search/search-how-to-use-content-understanding-sharepoint#choose-an-extraction-pipeline)
- [Preserve SharePoint permissions on chunked documents](https://learn.microsoft.com/azure/search/search-indexer-sharepoint-access-control-lists#3-configure-index-projections-in-your-skillset-if-applicable)
- [Create a search index knowledge source](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-search-index)
- [Call the knowledge base retrieve API](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-retrieve?pivots=python)
