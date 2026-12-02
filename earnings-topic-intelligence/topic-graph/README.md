# Bundled topic graph

`earnings-topics.documents.jsonl` holds the 174 topic index documents that [`setup_sample.py`](../setup_sample.py) uploads to `<prefix>-topics`. The `topic-graph-build` workflow of the [Foundry IQ plugin](https://github.com/microsoft/GitHub-Copilot-for-Azure/tree/main/plugins/foundry-iq-skills) (preview) built them, and the file is the plugin's release output, unchanged.

The graph describes the 841 passages that `setup_sample.py` creates from the 49 transcripts:

| Content | Count |
|---------|-------|
| Top-level topics (`HasRootTopic`) | 11 |
| Subtopics (`HasSubTopic`) | 14 |
| Leaf topics with a centroid (`HasCentroidVector`) | 23 |
| Topic properties: `title`, `description`, `level`, `proportion`, `parentProportion` | 25 of each |

Each row is one edge of an edge-list graph, in the fields of the topic index's graph profile. Centroid rows carry a 3,072-dimension `text-embedding-3-large` vector in `object_vector`. Topic titles and descriptions were written by a chat model and don't quote the transcripts.

## Build options

| Option | Value |
|--------|-------|
| Plugin TopicGraph version | 1.0.10 |
| Source fields | key `id`, text `content`, title `title`, source `sourceUrl`, vector `contentVector` |
| Embedding model | `text-embedding-3-large`, 3,072 dimensions |
| Build mode | Fresh |
| Seed | 1234 |
| Sampling percentage | 4 |
| Vector sampling k | 10 |
| Probe policy | random |
| Maximum clusters per split (`kMax`) | 50 |
| Maximum leaf size | 100 passages |

To build your own topic graph, see [Rebuild the topic graph with the Foundry IQ plugin](../README.md#rebuild-the-topic-graph-with-the-foundry-iq-plugin).

## License

The topic graph is derived from the [Microsoft earnings calls dataset](https://github.com/Azure-Samples/azure-search-sample-data/tree/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls), which is licensed under the [Community Data License Agreement - Permissive - Version 2.0](https://github.com/Azure-Samples/azure-search-sample-data/blob/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls/LICENSE).
