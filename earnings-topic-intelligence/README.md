---
page_type: sample
languages:
  - python
name: "Earnings intelligence with topic graphs in Azure AI Search"
description: |
  Load a topic graph of Microsoft earnings-call transcripts, navigate it with graph queries, and use topic graph sampling to broaden vector search and knowledge base answers in Azure AI Search.
products:
  - azure
  - azure-cognitive-search
urlFragment: python-earnings-topic-intelligence
---

# Earnings intelligence with topic graphs in Azure AI Search

![MIT license badge](https://img.shields.io/badge/license-MIT-green.svg)

This sample explores 49 Microsoft earnings-call transcripts with topic graphs in Azure AI Search (preview). The notebook shows two ways to use a topic graph:

- **Navigate.** Walk a topic hierarchy with GQL graph queries, then follow a subtopic's centroid back to the original passages.
- **Broaden.** Ask one broad question and compare vector search and knowledge base answers with topic graph sampling set to `none`, `diverse`, and `balanced`.

The sample uses the public [Microsoft earnings calls dataset](https://github.com/Azure-Samples/azure-search-sample-data/tree/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls) in place: [`setup_sample.py`](setup_sample.py) downloads the transcripts from GitHub at a pinned commit and builds everything else in your own Azure resources. The topic graph itself ships with the sample in [`topic-graph/`](topic-graph/); the [Foundry IQ plugin](#rebuild-the-topic-graph-with-the-foundry-iq-plugin) built it from the same passages.

> Topic graph retrieval is in public preview and is subject to the [Supplemental Terms of Use for Microsoft Azure Previews](https://azure.microsoft.com/support/legal/preview-supplemental-terms/).

## What's in this sample

| File | Description |
|------|-------------|
| `earnings_topic_intelligence.ipynb` | Jupyter notebook that runs the setup, navigates the topic graph, and compares topic graph sampling settings. |
| `setup_sample.py` | Downloads, chunks, and embeds the transcripts, loads the bundled topic graph, and creates the indexes, knowledge source, and knowledge base. The notebook calls it; you can also run it directly. |
| `topic-graph/` | The topic graph that the Foundry IQ plugin built for these passages, as topic index documents. See [its README](topic-graph/README.md). |
| `requirements.txt` | Python package dependencies, including the `azure-search-documents` preview package. |
| `sample.env` | Environment variable template for configuration. |
| `diagrams/` | SVG figures that the notebook embeds. They show values from the bundled topic graph; Step 4 counts in your run can differ. |

## What the setup creates

`setup_sample.py` performs these steps:

1. Downloads the 49 transcripts (`FY14Q4.txt` through `FY26Q4.txt`) from the dataset's `corpus/` folder at commit `902329750c49e376a164b5f382c85ea01761f2b6`.
2. Splits each transcript into passages of up to 800 tokens, with a 120-token overlap, for 841 passages.
3. Embeds the passages with your Azure OpenAI `text-embedding-3-large` deployment.
4. Creates the topic index and uploads the bundled topic graph as edges: 11 topics, 14 subtopics, their properties, and one centroid vector for each of the 23 leaf topics.
5. Creates the content index, uploads the passages and their vectors, and links the content index's `contentVector` field to the topic index with a topic graph profile.
6. Creates a knowledge source with `balanced` topic graph sampling as its default, and a knowledge base that writes cited answers with your chat deployment.

The objects use the `SAMPLE_PREFIX` value (default `earnings-topics`):

| Object | Name |
|--------|------|
| Content index | `<prefix>-passages` |
| Topic index | `<prefix>-topics` |
| Knowledge source | `<prefix>-ks` |
| Knowledge base | `<prefix>-kb` |

The bundled topic graph's centroids are in the embedding space of `text-embedding-3-large` at 3,072 dimensions, so setup requires that model. It also checks that the transcripts split into exactly the 841 passages the topic graph describes.

Setup is safe to rerun. Transcripts and embeddings are cached in `.cache/`, so later runs don't download the data or embed the passages again. Setup reuses the indexes it created, refreshes their documents, updates its knowledge source and knowledge base, and stops instead of overwriting an existing index, knowledge source, or knowledge base with the same name that it didn't create. To create a separate copy, set a different `SAMPLE_PREFIX`.

## Prerequisites

- An [Azure AI Search service](https://learn.microsoft.com/azure/search/search-create-service-portal) on the Basic tier or higher, in a region that supports agentic retrieval and semantic ranker, with these settings:
  - [Role-based access control](https://learn.microsoft.com/azure/search/search-security-enable-roles) enabled.
  - A [system-assigned managed identity](https://learn.microsoft.com/azure/search/search-how-to-managed-identities). The vectorizer and the knowledge base use it to call Azure OpenAI.
  - [Semantic ranker](https://learn.microsoft.com/azure/search/semantic-how-to-enable-disable) enabled.
- An Azure OpenAI resource, or a Microsoft Foundry resource with an Azure OpenAI endpoint, with two deployments:
  - A `text-embedding-3-large` embedding model, with its default 3,072 dimensions.
  - A chat model that [knowledge bases support](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-create-knowledge-base), such as `gpt-5-mini`.
- Python 3.10 or later, and internet access to download the transcripts from GitHub.
- The [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli), to sign in for keyless authentication.

### Role assignments

The sample uses Microsoft Entra ID authentication and no API keys.

| Identity | Role | Scope | Used for |
|----------|------|-------|----------|
| You | Search Service Contributor | Search service | Create indexes, the knowledge source, and the knowledge base. |
| You | Search Index Data Contributor | Search service | Upload documents and run queries. |
| You | Cognitive Services OpenAI User | Azure OpenAI resource | Embed passages during setup. |
| Search service managed identity | Cognitive Services OpenAI User | Azure OpenAI resource | Vectorize text queries and generate knowledge base answers. |

## Run the sample

1. Sign in to Azure:

   ```bash
   az login
   ```

1. Create a virtual environment and install the packages:

   ```bash
   python -m venv .venv
   # Windows: .venv\Scripts\activate
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

1. Copy `sample.env` to `.env` and set your endpoints and deployment names.

1. Open `earnings_topic_intelligence.ipynb`, select the `.venv` kernel, and run all cells. The first cell runs the setup. The first run embeds 841 passages and usually takes a few minutes.

   To run the setup by itself, run `python setup_sample.py`.

## Clean up

The sample leaves its objects in place so that you can rerun the notebook. To remove them, delete the knowledge base, the knowledge source, the content index, and the topic index, in that order. Use the Azure portal or the `delete_knowledge_base`, `delete_knowledge_source`, and `delete_index` methods of `SearchIndexClient`. Delete `.cache/` to remove the downloaded transcripts and the local embedding cache.

## Rebuild the topic graph with the Foundry IQ plugin

The bundled topic graph was built by the `topic-graph-build` workflow of the [Foundry IQ plugin](https://github.com/microsoft/GitHub-Copilot-for-Azure/tree/main/plugins/foundry-iq-skills) (preview) for GitHub Copilot CLI. The plugin samples the stored passage vectors, splits them into a hierarchy whose leaf topics hold at most 100 passages, records each topic's proportion and each leaf topic's centroid, and asks a chat model to write each topic's title and description. To build your own topic graph for these passages:

1. Run the setup once, so that the content index `<prefix>-passages` exists with stored, retrievable vectors.
1. In Copilot CLI, install the plugin:

   ```text
   /plugin marketplace add microsoft/azure-skills
   /plugin install foundry-iq-skills@azure-skills
   ```

1. Ask Copilot to check readiness, then plan a build, for example: *"Check whether this machine is ready to build a Topic Graph."* and *"Inspect the source index `<prefix>-passages` and plan a Topic Graph build; show me the approval card."* Give it these source fields: key `id`, text `content`, title `title`, source `sourceUrl`, vector `contentVector`, and embedding model `text-embedding-3-large`. The plugin asks you to choose the chat deployment that names the topics.
1. Approve the card, then ask Copilot to apply the plan and verify the new generation. The plugin writes a new topic index in your search service, and `verify` reports the build's output folder.
1. To use your build in this notebook, copy the release file `topicGraph/releases/<release-id>.documents.jsonl` from that output folder over `topic-graph/earnings-topics.documents.jsonl`, and rerun the setup. To use the plugin's own topic index instead, ask Copilot to turn on topic retrieval for it; the plugin then links `contentVector` and your knowledge source to that index after a separate approval.

A rebuild produces different topics and titles, so your Step 1-3 output changes. [`topic-graph/README.md`](topic-graph/README.md) lists the options used for the bundled build.

## Documentation

- [Diversify vector query results with a topic graph](https://learn.microsoft.com/azure/search/vector-search-how-to-topic-graph)
- [Configure topic graph retrieval for a knowledge source](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-topic-graph)
- [Agentic retrieval in Azure AI Search](https://learn.microsoft.com/azure/search/agentic-retrieval-overview)

## Data license

The sample code is licensed under the MIT license. The sample doesn't include the earnings-call transcripts; it downloads them from [Azure-Samples/azure-search-sample-data](https://github.com/Azure-Samples/azure-search-sample-data/tree/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls). That dataset is licensed under the [Community Data License Agreement - Permissive - Version 2.0](https://github.com/Azure-Samples/azure-search-sample-data/blob/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls/LICENSE). See the [dataset README](https://github.com/Azure-Samples/azure-search-sample-data/blob/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls/README.md) for sources and attribution.

The bundled topic graph in `topic-graph/` is derived from that dataset. It contains no transcript text: only topic titles and descriptions, which a chat model wrote, topic proportions, and centroid vectors.
