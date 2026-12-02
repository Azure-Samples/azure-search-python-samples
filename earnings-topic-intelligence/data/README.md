# Earnings-call data

The files in this folder are an unmodified copy of the [Microsoft earnings calls dataset](https://github.com/Azure-Samples/azure-search-sample-data/tree/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls) in [Azure-Samples/azure-search-sample-data](https://github.com/Azure-Samples/azure-search-sample-data), at commit `902329750c49e376a164b5f382c85ea01761f2b6`.

| Path | Contents |
| --- | --- |
| `corpus/` | 49 UTF-8 plain-text Microsoft earnings-call transcripts, one per fiscal quarter, `FY14Q4.txt` through `FY26Q4.txt`. These are fiscal quarters, not calendar quarters. |
| `LICENSE` | Community Data License Agreement - Permissive - Version 2.0 (CDLA-Permissive-2.0). |

The sample doesn't change these files. `setup_sample.py` splits them into passages when it runs, and each passage's `sourceUrl` links to its transcript at the pinned commit.

## Sources

The 41 FY14 Q4 through FY24 Q4 transcripts come from [`data/MSFT Input Text.zip`](https://github.com/microsoft/graphrag-benchmarking-datasets/blob/bc187ace7ccc2c942155f1160a892a3ccb257179/data/MSFT%20Input%20Text.zip) in the [Microsoft GraphRAG benchmarking datasets](https://github.com/microsoft/graphrag-benchmarking-datasets) repository, at commit `bc187ace7ccc2c942155f1160a892a3ccb257179`. The eight FY25 Q1 through FY26 Q4 transcripts come from [Microsoft Investor Relations](https://www.microsoft.com/en-us/investor/events/default). For per-transcript source links and the text normalization procedure, see the [dataset README](https://github.com/Azure-Samples/azure-search-sample-data/blob/902329750c49e376a164b5f382c85ea01761f2b6/microsoft-earnings-calls/README.md).

## License

The complete dataset is released under the [Community Data License Agreement - Permissive - Version 2.0](LICENSE). Keep the license with the data when you share it. The license for this folder's data differs from the MIT license that covers the sample code in this repository.
