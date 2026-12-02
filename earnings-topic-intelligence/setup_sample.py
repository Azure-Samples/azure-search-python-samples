"""Create the search objects used by earnings_topic_intelligence.ipynb.

The setup downloads the public Microsoft earnings-call transcripts from the
Azure-Samples/azure-search-sample-data repository at a pinned commit, splits them
into 841 passages, embeds the passages with your Azure OpenAI
text-embedding-3-large deployment, and then creates:

* a content index of passages with a vectorizer and semantic configuration
* a topic index loaded with the bundled topic graph in ``topic-graph/``, which the
  Foundry IQ plugin built from these same passages and embeddings
* a topic graph profile that links the content index's vector field to the topic index
* one search index knowledge source and one knowledge base

Every object name starts with ``SAMPLE_PREFIX``. Setup creates objects that don't
exist and updates only objects whose description marks them as created by this
sample, so it never overwrites an index, knowledge source, or knowledge base that
belongs to something else. Transcripts and embeddings are cached in ``.cache`` so
reruns don't repeat downloads or model calls.

Run it from the notebook, or from a terminal with ``python setup_sample.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import tiktoken
from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.search.documents import SearchClient
from azure.search.documents.indexes import SearchIndexClient
from azure.search.documents.indexes.models import (
    AzureOpenAIVectorizer,
    AzureOpenAIVectorizerParameters,
    ExhaustiveKnnAlgorithmConfiguration,
    ExhaustiveKnnParameters,
    GraphFieldMappings,
    GraphProfile,
    HnswAlgorithmConfiguration,
    HnswParameters,
    KnowledgeBase,
    KnowledgeBaseAzureOpenAIModel,
    KnowledgeBaseRetrieveDefaults,
    KnowledgeSourceReference,
    SearchField,
    SearchFieldDataType,
    SearchIndex,
    SearchIndexFieldReference,
    SearchIndexKnowledgeSource,
    SearchIndexKnowledgeSourceParameters,
    SemanticConfiguration,
    SemanticField,
    SemanticPrioritizedFields,
    SemanticSearch,
    VectorSearch,
    VectorSearchAlgorithmMetric,
    VectorSearchProfile,
    VectorSearchTopicGraphProfile,
)
from azure.search.documents.knowledgebases.models import KnowledgeRetrievalMinimalReasoningEffort
from azure.search.documents.models import BalancedVectorQueryTopicGraph
from dotenv import load_dotenv
from openai import AzureOpenAI

SAMPLE_DIR = Path(__file__).resolve().parent
CACHE_DIR = SAMPLE_DIR / ".cache"
CORPUS_DIR = CACHE_DIR / "corpus"
TOPIC_DOCUMENTS = SAMPLE_DIR / "topic-graph" / "earnings-topics.documents.jsonl"

DATA_COMMIT = "902329750c49e376a164b5f382c85ea01761f2b6"
DATA_PATH = "Azure-Samples/azure-search-sample-data"
SOURCE_URL = f"https://github.com/{DATA_PATH}/blob/{DATA_COMMIT}/microsoft-earnings-calls/corpus/{{file_name}}"
DOWNLOAD_URL = f"https://raw.githubusercontent.com/{DATA_PATH}/{DATA_COMMIT}/microsoft-earnings-calls/corpus/{{file_name}}"
# FY14 Q4 through FY26 Q4: the 49 transcripts in the dataset.
TRANSCRIPTS = ["FY14Q4.txt"] + [f"FY{year}Q{quarter}.txt" for year in range(15, 27) for quarter in range(1, 5)]
OWNER_MARKER = "Created by the azure-search-python-samples earnings-topic-intelligence sample."

VECTOR_FIELD = "contentVector"
SEMANTIC_CONFIGURATION = "earnings-semantic"
TOPIC_PROFILE = "earnings-topics"

# The bundled topic graph was built from exactly these passages and embeddings.
# Its leaf-topic centroids live in text-embedding-3-large's 3,072-dimension space,
# so the passages must be chunked and embedded the same way.
EMBEDDING_MODEL = "text-embedding-3-large"
EMBEDDING_DIMENSIONS = 3072
CHUNK_TOKENS = 800
CHUNK_OVERLAP_TOKENS = 120
EXPECTED_PASSAGES = 841
OPENAI_API_VERSION = "2024-10-21"
UPLOAD_BATCH_SIZE = 50

ANSWER_INSTRUCTIONS = (
    "Answer from the retrieved earnings-call passages only. Cite every claim with its "
    "[ref_id:N] reference. Distinguish forward-looking guidance from reported results, "
    "and say when the passages don't cover part of the question."
)


@dataclass(frozen=True)
class Settings:
    search_endpoint: str
    aoai_endpoint: str
    embedding_model: str
    embedding_deployment: str
    gpt_model: str
    gpt_deployment: str
    prefix: str

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(SAMPLE_DIR / ".env")
        required = [
            "SEARCH_ENDPOINT",
            "AOAI_ENDPOINT",
            "AOAI_EMBEDDING_MODEL",
            "AOAI_EMBEDDING_DEPLOYMENT",
            "AOAI_GPT_MODEL",
            "AOAI_GPT_DEPLOYMENT",
        ]
        missing = [name for name in required if not os.environ.get(name)]
        if missing:
            raise RuntimeError(
                f"Set {', '.join(missing)} in .env or the environment. See sample.env."
            )
        if os.environ["AOAI_EMBEDDING_MODEL"] != EMBEDDING_MODEL:
            raise RuntimeError(
                f"AOAI_EMBEDDING_MODEL must be {EMBEDDING_MODEL}: the bundled topic graph's "
                "centroids were computed with that model."
            )
        prefix = os.environ.get("SAMPLE_PREFIX", "earnings-topics").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}[a-z0-9]", prefix):
            raise RuntimeError(
                "SAMPLE_PREFIX must use lowercase letters, digits, and dashes, "
                "and start and end with a letter or digit."
            )
        return cls(
            search_endpoint=os.environ["SEARCH_ENDPOINT"].rstrip("/"),
            aoai_endpoint=os.environ["AOAI_ENDPOINT"].rstrip("/"),
            embedding_model=os.environ["AOAI_EMBEDDING_MODEL"],
            embedding_deployment=os.environ["AOAI_EMBEDDING_DEPLOYMENT"],
            gpt_model=os.environ["AOAI_GPT_MODEL"],
            gpt_deployment=os.environ["AOAI_GPT_DEPLOYMENT"],
            prefix=prefix,
        )

    @property
    def content_index(self) -> str:
        return f"{self.prefix}-passages"

    @property
    def topic_index(self) -> str:
        return f"{self.prefix}-topics"

    @property
    def knowledge_source(self) -> str:
        return f"{self.prefix}-ks"

    @property
    def knowledge_base(self) -> str:
        return f"{self.prefix}-kb"


# ---------------------------------------------------------------------------
# Passages
# ---------------------------------------------------------------------------


def download_corpus(corpus_dir: Path = CORPUS_DIR) -> Path:
    """Download the transcripts from GitHub at the pinned commit, skipping cached files."""
    corpus_dir.mkdir(parents=True, exist_ok=True)
    missing = [name for name in TRANSCRIPTS if not (corpus_dir / name).exists()]
    if missing:
        print(f"Downloading {len(missing)} transcripts from {DATA_PATH}@{DATA_COMMIT[:7]}")
    for name in missing:
        with urllib.request.urlopen(DOWNLOAD_URL.format(file_name=name), timeout=60) as response:
            data = response.read()
        temp = corpus_dir / f"{name}.tmp"
        temp.write_bytes(data)
        temp.replace(corpus_dir / name)
    return corpus_dir


def _chunks(text: str, encoding) -> list[str]:
    """Split text into windows of up to 800 tokens that overlap by 120 tokens.

    A window ends at a paragraph or sentence boundary when one falls in its last
    100 tokens. This is the chunking the bundled topic graph was built from.
    """
    tokens = encoding.encode(text, disallowed_special=())
    pieces = []
    start = 0
    while start < len(tokens):
        end = min(start + CHUNK_TOKENS, len(tokens))
        if end < len(tokens):
            tail = encoding.decode(tokens[max(start, end - 100) : end])
            boundary = max(tail.rfind("\n\n"), tail.rfind(". "))
            if boundary >= 0:
                suffix = len(encoding.encode(tail[boundary + 2 :], disallowed_special=()))
                end = max(start + CHUNK_TOKENS // 2, end - suffix)
        content = encoding.decode(tokens[start:end]).strip()
        while len(encoding.encode(content, disallowed_special=())) > CHUNK_TOKENS:
            end -= 1
            content = encoding.decode(tokens[start:end]).strip()
        if content:
            pieces.append(content)
        if end == len(tokens):
            break
        start = end - CHUNK_OVERLAP_TOKENS
    return pieces


def load_passages(corpus_dir: Path | None = None) -> list[dict]:
    """Split each transcript into the 841 passages that the bundled topic graph describes."""
    corpus_dir = corpus_dir or download_corpus()
    encoding = tiktoken.get_encoding("cl100k_base")
    passages = []
    for path in sorted(corpus_dir.glob("FY*Q*.txt")):
        match = re.fullmatch(r"FY(\d{2})Q([1-4])", path.stem)
        if not match:
            continue
        year, quarter = match.groups()
        for number, content in enumerate(_chunks(path.read_text(encoding="utf-8"), encoding)):
            passages.append(
                {
                    "id": f"{path.stem}-{number:04d}",
                    "title": f"Microsoft FY{year} Q{quarter} earnings call",
                    "content": content,
                    "fiscalYear": 2000 + int(year),
                    "fiscalQuarter": path.stem,
                    "sourceUrl": SOURCE_URL.format(file_name=path.name),
                }
            )
    if len(passages) != EXPECTED_PASSAGES:
        raise RuntimeError(
            f"Expected {EXPECTED_PASSAGES} passages but found {len(passages)}. "
            f"Delete {corpus_dir} and rerun to download the transcripts again."
        )
    return passages


# ---------------------------------------------------------------------------
# Model calls with a local cache
# ---------------------------------------------------------------------------


def _sha256(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _slug(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9.-]+", "-", value)


def openai_client(settings: Settings, credential) -> AzureOpenAI:
    token_provider = get_bearer_token_provider(
        credential, "https://cognitiveservices.azure.com/.default"
    )
    return AzureOpenAI(
        azure_endpoint=settings.aoai_endpoint,
        azure_ad_token_provider=token_provider,
        api_version=OPENAI_API_VERSION,
    )


def embed_passages(settings: Settings, client: AzureOpenAI, passages: list[dict]) -> list[list[float]]:
    """Return one embedding per passage, reusing cached vectors for the same model and text."""
    CACHE_DIR.mkdir(exist_ok=True)
    cache_path = CACHE_DIR / f"embeddings-{_slug(settings.embedding_model)}-{_slug(settings.embedding_deployment)}.jsonl"
    cache: dict[str, list[float]] = {}
    if cache_path.exists():
        with cache_path.open(encoding="utf-8") as file:
            for line in file:
                record = json.loads(line)
                cache[record["key"]] = record["vector"]

    def key(passage: dict) -> str:
        return _sha256(settings.embedding_model, settings.embedding_deployment, passage["content"])

    missing = [passage for passage in passages if key(passage) not in cache]
    if missing:
        print(f"Embedding {len(missing)} passages with {settings.embedding_deployment}...")
    with cache_path.open("a", encoding="utf-8") as file:
        for start in range(0, len(missing), 16):
            batch = missing[start : start + 16]
            response = client.embeddings.create(
                model=settings.embedding_deployment,
                input=[passage["content"] for passage in batch],
            )
            for passage, item in zip(batch, response.data):
                cache[key(passage)] = item.embedding
                file.write(json.dumps({"key": key(passage), "vector": item.embedding}) + "\n")

    vectors = [cache[key(passage)] for passage in passages]
    if any(len(vector) != EMBEDDING_DIMENSIONS for vector in vectors):
        raise RuntimeError(
            f"{settings.embedding_deployment} must return {EMBEDDING_DIMENSIONS}-dimension "
            f"{EMBEDDING_MODEL} embeddings. Check the deployment, delete {cache_path}, and rerun."
        )
    return vectors


def load_topic_documents(path: Path = TOPIC_DOCUMENTS) -> list[dict]:
    """Read the bundled topic graph that the Foundry IQ plugin built for these passages."""
    with path.open(encoding="utf-8") as file:
        rows = [json.loads(line) for line in file if line.strip()]
    for row in rows:
        row.pop("@search.action", None)
    return rows


# ---------------------------------------------------------------------------
# Index definitions
# ---------------------------------------------------------------------------


def _string(name: str, **options) -> SearchField:
    return SearchField(name=name, type=SearchFieldDataType.STRING, **options)


def content_index_definition(settings: Settings, dimensions: int) -> SearchIndex:
    return SearchIndex(
        name=settings.content_index,
        description=OWNER_MARKER,
        fields=[
            _string("id", key=True, filterable=True, sortable=True),
            _string("title", searchable=True),
            _string("content", searchable=True),
            SearchField(name="fiscalYear", type=SearchFieldDataType.INT32, filterable=True, facetable=True, sortable=True),
            _string("fiscalQuarter", filterable=True, facetable=True, sortable=True),
            _string("sourceUrl"),
            SearchField(
                name=VECTOR_FIELD,
                type=SearchFieldDataType.Collection(SearchFieldDataType.SINGLE),
                searchable=True,
                retrievable=True,
                stored=True,
                vector_search_dimensions=dimensions,
                vector_search_profile_name="content-vector-profile",
            ),
        ],
        vector_search=VectorSearch(
            algorithms=[
                HnswAlgorithmConfiguration(
                    name="content-hnsw", parameters=HnswParameters(metric=VectorSearchAlgorithmMetric.COSINE)
                )
            ],
            vectorizers=[
                AzureOpenAIVectorizer(
                    vectorizer_name="content-vectorizer",
                    parameters=AzureOpenAIVectorizerParameters(
                        resource_url=settings.aoai_endpoint,
                        deployment_name=settings.embedding_deployment,
                        model_name=settings.embedding_model,
                    ),
                )
            ],
            profiles=[
                VectorSearchProfile(
                    name="content-vector-profile",
                    algorithm_configuration_name="content-hnsw",
                    vectorizer_name="content-vectorizer",
                )
            ],
        ),
        semantic_search=SemanticSearch(
            configurations=[
                SemanticConfiguration(
                    name=SEMANTIC_CONFIGURATION,
                    prioritized_fields=SemanticPrioritizedFields(
                        title_field=SemanticField(field_name="title"),
                        content_fields=[SemanticField(field_name="content")],
                    ),
                )
            ]
        ),
    )


def topic_index_definition(settings: Settings, dimensions: int) -> SearchIndex:
    filter_sort = {"filterable": True, "facetable": True, "sortable": True}
    filter_facet = {"filterable": True, "facetable": True}
    return SearchIndex(
        name=settings.topic_index,
        description=OWNER_MARKER,
        fields=[
            _string("id", key=True, filterable=True, sortable=True),
            _string("graph_name", **filter_sort),
            _string("subject", searchable=True, **filter_sort),
            _string("subject_id", **filter_sort),
            _string("subject_type", **filter_facet),
            _string("subject_id_display_name"),
            _string("predicate", searchable=True, **filter_facet),
            _string("object", searchable=True, **filter_sort),
            _string("object_id", **filter_sort),
            _string("object_type", **filter_facet),
            _string("object_id_display_name"),
            _string("object_string", searchable=True, **filter_facet),
            SearchField(name="object_double", type=SearchFieldDataType.DOUBLE, **filter_sort),
            SearchField(name="object_bool", type=SearchFieldDataType.BOOLEAN, filterable=True),
            SearchField(name="object_datetime", type=SearchFieldDataType.DATE_TIME_OFFSET, filterable=True),
            SearchField(name="edge_confidence", type=SearchFieldDataType.DOUBLE),
            SearchField(name="s_confidence", type=SearchFieldDataType.DOUBLE),
            SearchField(name="p_confidence", type=SearchFieldDataType.DOUBLE),
            SearchField(name="o_confidence", type=SearchFieldDataType.DOUBLE),
            _string("chunk_id"),
            _string("parent_id"),
            SearchField(
                name="object_vector",
                type=SearchFieldDataType.Collection(SearchFieldDataType.SINGLE),
                searchable=True,
                retrievable=True,
                stored=True,
                vector_search_dimensions=dimensions,
                vector_search_profile_name="topic-vector-profile",
            ),
        ],
        vector_search=VectorSearch(
            algorithms=[
                ExhaustiveKnnAlgorithmConfiguration(
                    name="topic-exhaustive-knn",
                    parameters=ExhaustiveKnnParameters(metric=VectorSearchAlgorithmMetric.COSINE),
                )
            ],
            profiles=[VectorSearchProfile(name="topic-vector-profile", algorithm_configuration_name="topic-exhaustive-knn")],
        ),
        graph_profile=GraphProfile(
            kind="edgeList",
            fields=GraphFieldMappings(
                assertion_id_field="id",
                fact_id_field="id",
                subject_field="subject",
                predicate_field="predicate",
                object_field="object",
                object_string_field="object_string",
                object_double_field="object_double",
                object_bool_field="object_bool",
                object_date_time_field="object_datetime",
                subject_type_field="subject_type",
                subject_id_field="subject_id",
                object_type_field="object_type",
                object_id_field="object_id",
                confidence_field="edge_confidence",
                subject_confidence_field="s_confidence",
                predicate_confidence_field="p_confidence",
                object_confidence_field="o_confidence",
                source_chunk_id_field="chunk_id",
                source_parent_id_field="parent_id",
                graph_name_field="graph_name",
                subject_id_display_name_field="subject_id_display_name",
                object_id_display_name_field="object_id_display_name",
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Service operations
# ---------------------------------------------------------------------------


def _check_owner(kind: str, name: str, description: str | None) -> None:
    if description != OWNER_MARKER:
        raise RuntimeError(
            f"{kind} '{name}' already exists and wasn't created by this sample. "
            "Set SAMPLE_PREFIX to an unused value and rerun."
        )


def _vector_dimensions(index: SearchIndex, field_name: str) -> int | None:
    field = next((f for f in index.fields if f.name == field_name), None)
    return None if field is None else field.vector_search_dimensions


def ensure_index(index_client: SearchIndexClient, definition: SearchIndex, vector_field: str) -> SearchIndex:
    """Create the index, or reuse a compatible index this sample created earlier."""
    try:
        existing = index_client.get_index(definition.name)
    except ResourceNotFoundError:
        print(f"Creating index {definition.name}")
        return index_client.create_index(definition)
    _check_owner("Index", definition.name, existing.description)
    expected = _vector_dimensions(definition, vector_field)
    if _vector_dimensions(existing, vector_field) != expected:
        raise RuntimeError(
            f"Index '{definition.name}' has a different vector size than {expected}. "
            "Use a new SAMPLE_PREFIX or delete the sample's indexes and rerun."
        )
    print(f"Reusing index {definition.name}")
    return existing


def upload(client: SearchClient, documents: list[dict]) -> None:
    for start in range(0, len(documents), UPLOAD_BATCH_SIZE):
        results = client.merge_or_upload_documents(documents[start : start + UPLOAD_BATCH_SIZE])
        failed = [result for result in results if not result.succeeded]
        if failed:
            raise RuntimeError(f"{len(failed)} documents failed to upload: {failed[0].error_message}")


def remove_stale(client: SearchClient, keep_ids: set[str]) -> None:
    stale = [{"id": doc["id"]} for doc in client.search(search_text="*", select=["id"], top=100000) if doc["id"] not in keep_ids]
    if stale:
        client.delete_documents(stale)


def wait_for_count(client: SearchClient, expected: int, timeout_seconds: int = 180) -> None:
    deadline = time.monotonic() + timeout_seconds
    while (count := client.get_document_count()) != expected:
        if time.monotonic() > deadline:
            raise TimeoutError(f"Index has {count} documents after {timeout_seconds}s; expected {expected}.")
        time.sleep(5)


def link_topic_index(index_client: SearchIndexClient, settings: Settings) -> None:
    """Attach the topic graph profile in a separate update, after both indexes exist."""
    index = index_client.get_index(settings.content_index)
    field = next(f for f in index.fields if f.name == VECTOR_FIELD)
    if field.topic_graph_profile == TOPIC_PROFILE:
        return
    index.vector_search.topic_graph_profiles = [
        VectorSearchTopicGraphProfile(name=TOPIC_PROFILE, index_name=settings.topic_index, default_kind="none")
    ]
    field.topic_graph_profile = TOPIC_PROFILE
    index_client.create_or_update_index(index, match_condition=MatchConditions.IfNotModified)
    print(f"Linked {settings.content_index}.{VECTOR_FIELD} to topic index {settings.topic_index}")


def ensure_knowledge_objects(index_client: SearchIndexClient, settings: Settings) -> None:
    """Create or update the sample's knowledge source and knowledge base."""
    for kind, getter, name in [
        ("Knowledge source", index_client.get_knowledge_source, settings.knowledge_source),
        ("Knowledge base", index_client.get_knowledge_base, settings.knowledge_base),
    ]:
        try:
            _check_owner(kind, name, getter(name).description)
        except ResourceNotFoundError:
            pass

    fields = lambda *names: [SearchIndexFieldReference(name=name) for name in names]  # noqa: E731
    index_client.create_or_update_knowledge_source(
        SearchIndexKnowledgeSource(
            name=settings.knowledge_source,
            description=OWNER_MARKER,
            results_processing="none",
            search_index_parameters=SearchIndexKnowledgeSourceParameters(
                search_index_name=settings.content_index,
                semantic_configuration_name=SEMANTIC_CONFIGURATION,
                search_fields=fields("title", "content", VECTOR_FIELD),
                source_data_fields=fields("id", "title", "fiscalQuarter", "sourceUrl"),
                topic_graph=BalancedVectorQueryTopicGraph(),
            ),
        )
    )
    index_client.create_or_update_knowledge_base(
        KnowledgeBase(
            name=settings.knowledge_base,
            description=OWNER_MARKER,
            knowledge_sources=[KnowledgeSourceReference(name=settings.knowledge_source)],
            models=[
                KnowledgeBaseAzureOpenAIModel(
                    azure_open_ai_parameters=AzureOpenAIVectorizerParameters(
                        resource_url=settings.aoai_endpoint,
                        deployment_name=settings.gpt_deployment,
                        model_name=settings.gpt_model,
                    )
                )
            ],
            retrieval_reasoning_effort=KnowledgeRetrievalMinimalReasoningEffort(),
            output_mode="answerSynthesis",
            answer_instructions=ANSWER_INSTRUCTIONS,
            retrieve_defaults=KnowledgeBaseRetrieveDefaults(
                max_runtime_in_seconds=60, max_output_documents=8, max_output_size_in_tokens=6000
            ),
        )
    )
    print(f"Ready: knowledge source {settings.knowledge_source}, knowledge base {settings.knowledge_base}")


def build_sample(settings: Settings | None = None, credential=None) -> Settings:
    """Run every setup step. Safe to rerun with the same settings."""
    settings = settings or Settings.from_env()
    credential = credential or DefaultAzureCredential()

    passages = load_passages()
    print(f"Loaded {len(passages)} passages from {len(TRANSCRIPTS)} transcripts")

    aoai = openai_client(settings, credential)
    vectors = embed_passages(settings, aoai, passages)

    index_client = SearchIndexClient(settings.search_endpoint, credential)
    dimensions = EMBEDDING_DIMENSIONS

    ensure_index(index_client, topic_index_definition(settings, dimensions), "object_vector")
    topic_rows = load_topic_documents()
    topic_client = SearchClient(settings.search_endpoint, settings.topic_index, credential)
    upload(topic_client, topic_rows)
    remove_stale(topic_client, {row["id"] for row in topic_rows})
    wait_for_count(topic_client, len(topic_rows))
    print(f"Uploaded {len(topic_rows)} topic graph rows from {TOPIC_DOCUMENTS.name} to {settings.topic_index}")

    ensure_index(index_client, content_index_definition(settings, dimensions), VECTOR_FIELD)
    documents = [dict(passage, **{VECTOR_FIELD: vector}) for passage, vector in zip(passages, vectors)]
    content_client = SearchClient(settings.search_endpoint, settings.content_index, credential)
    upload(content_client, documents)
    remove_stale(content_client, {doc["id"] for doc in documents})
    wait_for_count(content_client, len(documents))
    print(f"Uploaded {len(documents)} passages to {settings.content_index}")

    link_topic_index(index_client, settings)
    ensure_knowledge_objects(index_client, settings)
    return settings


if __name__ == "__main__":
    build_sample()
