"""Create the search objects used by earnings_intelligence_topics.ipynb.

The setup downloads the public Microsoft earnings-call transcripts from the
Azure-Samples/azure-search-sample-data repository at a pinned commit, splits them
into passages, embeds the passages with your Azure
OpenAI embedding deployment, builds a two-level topic hierarchy with k-means,
names each topic with your chat deployment, and then creates:

* a content index of passages with a vectorizer and semantic configuration
* a topic index that stores the topic hierarchy as an edge-list graph
* a topic graph profile that links the content index's vector field to the topic index
* one search index knowledge source and one knowledge base

Every object name starts with ``SAMPLE_PREFIX``. Setup creates objects that don't
exist and updates only objects whose description marks them as created by this
sample, so it never overwrites an index, knowledge source, or knowledge base that
belongs to something else. Transcripts, embeddings, and topic labels are cached in
``.cache`` so reruns don't repeat downloads or model calls.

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

import numpy as np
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
from sklearn.cluster import KMeans

SAMPLE_DIR = Path(__file__).resolve().parent
CACHE_DIR = SAMPLE_DIR / ".cache"
CORPUS_DIR = CACHE_DIR / "corpus"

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
GRAPH_NAME = "earnings-topics"
GRAPH_ID = "topicgraph:earnings"

CHUNK_WORDS = 500
CHUNK_OVERLAP_WORDS = 50
ROOT_TOPICS = 8
MAX_SUBTOPICS = 4
MIN_PASSAGES_PER_SUBTOPIC = 40
LABEL_EXCERPTS = 6
RANDOM_SEED = 7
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


def load_passages(corpus_dir: Path | None = None) -> list[dict]:
    """Split each transcript into overlapping word windows.

    Each passage is an exact substring of its transcript, so the source text is
    never rewritten.
    """
    corpus_dir = corpus_dir or download_corpus()
    passages = []
    step = CHUNK_WORDS - CHUNK_OVERLAP_WORDS
    for path in sorted(corpus_dir.glob("FY*Q*.txt")):
        match = re.fullmatch(r"FY(\d{2})Q([1-4])", path.stem)
        if not match:
            continue
        year, quarter = match.groups()
        text = path.read_text(encoding="utf-8")
        words = [word.span() for word in re.finditer(r"\S+", text)]
        for number, start in enumerate(range(0, len(words), step)):
            end = min(start + CHUNK_WORDS, len(words))
            passages.append(
                {
                    "id": f"{path.stem}-{number:03d}",
                    "title": f"Microsoft FY{year} Q{quarter} earnings call",
                    "content": text[words[start][0] : words[end - 1][1]],
                    "fiscalYear": 2000 + int(year),
                    "fiscalQuarter": path.stem,
                    "sourceUrl": SOURCE_URL.format(file_name=path.name),
                }
            )
            if end == len(words):
                break
    if not passages:
        raise RuntimeError(f"No transcripts found in {corpus_dir}.")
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


def embed_passages(settings: Settings, client: AzureOpenAI, passages: list[dict]) -> np.ndarray:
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

    vectors = np.array([cache[key(passage)] for passage in passages], dtype=np.float32)
    if vectors.ndim != 2:
        raise RuntimeError(f"Cached embeddings in {cache_path} have mixed dimensions. Delete the file and rerun.")
    return vectors


def _normalize(vectors: np.ndarray) -> np.ndarray:
    return vectors / np.linalg.norm(vectors, axis=-1, keepdims=True)


# ---------------------------------------------------------------------------
# Topic hierarchy
# ---------------------------------------------------------------------------


def build_topics(vectors: np.ndarray) -> list[dict]:
    """Cluster passages into root topics, then split large roots into subtopics.

    Returns topics in ID order. Each topic has ``id``, ``level``, ``parent``,
    ``members`` (passage positions), ``proportion``, and ``centroid``. Leaf topics
    (subtopics, and root topics without subtopics) partition all passages.
    """
    unit = _normalize(vectors)
    count = len(unit)

    def cluster(rows: np.ndarray, k: int) -> list[np.ndarray]:
        labels = KMeans(n_clusters=k, random_state=RANDOM_SEED, n_init=10).fit_predict(unit[rows])
        groups = [rows[labels == label] for label in range(k)]
        return sorted(groups, key=lambda group: (-len(group), int(group.min())))

    def topic(topic_id: int, level: int, parent: int | None, members: np.ndarray) -> dict:
        return {
            "id": f"topic:{topic_id}",
            "level": level,
            "parent": None if parent is None else f"topic:{parent}",
            "members": members.tolist(),
            "proportion": len(members) / count,
            "centroid": _normalize(unit[members].mean(axis=0)).tolist(),
        }

    roots = cluster(np.arange(count), ROOT_TOPICS)
    topics = [topic(number, 0, None, members) for number, members in enumerate(roots)]
    next_id = len(topics)
    for parent_number, members in enumerate(roots):
        k = min(MAX_SUBTOPICS, len(members) // MIN_PASSAGES_PER_SUBTOPIC)
        if k < 2:
            continue
        for child in cluster(members, k):
            topics.append(topic(next_id, 1, parent_number, child))
            next_id += 1

    parents = {t["parent"] for t in topics if t["parent"]}
    for t in topics:
        t["is_leaf"] = t["id"] not in parents
    return topics


def label_topics(settings: Settings, client: AzureOpenAI, topics: list[dict], passages: list[dict], vectors: np.ndarray) -> None:
    """Ask the chat deployment for a title and description of each topic, using cached labels when available."""
    CACHE_DIR.mkdir(exist_ok=True)
    cache_path = CACHE_DIR / f"topic-labels-{_slug(settings.gpt_deployment)}.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    unit = _normalize(vectors)

    new_labels = 0
    for t in topics:
        members = np.array(t["members"])
        closest = members[np.argsort(-(unit[members] @ np.array(t["centroid"])))[:LABEL_EXCERPTS]]
        excerpts = "\n\n".join(
            f"[{passages[i]['fiscalQuarter']}] {passages[i]['content'][:800]}" for i in closest
        )
        key = _sha256(settings.gpt_model, excerpts)
        if key not in cache:
            response = client.chat.completions.create(
                model=settings.gpt_deployment,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "topic_label",
                        "strict": True,
                        "schema": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "description": {"type": "string"},
                            },
                            "required": ["title", "description"],
                            "additionalProperties": False,
                        },
                    },
                },
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You name clusters of passages from Microsoft quarterly earnings calls. "
                            "Return JSON with 'title' (at most six words) and 'description' "
                            "(one sentence, at most 30 words). Use only the excerpts provided."
                        ),
                    },
                    {"role": "user", "content": f"Excerpts closest to the cluster center:\n\n{excerpts}"},
                ],
            )
            label = json.loads(response.choices[0].message.content)
            cache[key] = {"title": str(label["title"]).strip(), "description": str(label["description"]).strip()}
            new_labels += 1
        t.update(cache[key])

    if new_labels:
        cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        print(f"Labeled {new_labels} topics with {settings.gpt_deployment}.")


def graph_documents(topics: list[dict]) -> list[dict]:
    """Convert topics to edge-list rows: hierarchy edges, topic properties, and leaf centroids."""
    titles = {t["id"]: t["title"] for t in topics}
    rows = []

    def edge(subject_id, subject_type, subject_name, predicate, **values) -> None:
        object_id = values.get("object_id", "")
        row = {
                "id": _sha256(GRAPH_NAME, subject_id, predicate, object_id),
                "graph_name": GRAPH_NAME,
                "subject": subject_name,
                "subject_id": subject_id,
                "subject_type": subject_type,
                "subject_id_display_name": subject_name,
                "predicate": predicate,
                "object": values.get("object", ""),
                "object_id": object_id,
                "object_type": values.get("object_type", ""),
                "object_id_display_name": values.get("object_id_display_name", ""),
                "object_string": values.get("object_string"),
                "object_double": values.get("object_double"),
                "edge_confidence": 1.0,
                "s_confidence": 1.0,
                "p_confidence": 1.0,
                "o_confidence": 1.0,
                "chunk_id": "",
                "parent_id": "",
                "object_vector": values.get("object_vector"),
            }
        # Omit empty optional values; vector fields can't be null.
        rows.append({key: value for key, value in row.items() if value is not None})

    def link(subject_id, subject_type, subject_name, predicate, object_id, object_type, object_name) -> None:
        edge(
            subject_id, subject_type, subject_name, predicate,
            object=object_name, object_id=object_id, object_type=object_type,
            object_id_display_name=object_name,
        )

    for t in topics:
        if t["level"] == 0:
            link(GRAPH_ID, "TopicGraph", GRAPH_NAME, "HasRootTopic", t["id"], "Topic", t["title"])
        else:
            link(t["parent"], "Topic", titles[t["parent"]], "HasSubTopic", t["id"], "Topic", t["title"])

        for name in ("title", "description"):
            edge(t["id"], "Topic", t["title"], f"prop:{name}",
                 object=t[name], object_string=t[name], object_type="xsd:string")
        edge(t["id"], "Topic", t["title"], "prop:level",
             object=str(t["level"]), object_double=float(t["level"]), object_type="xsd:integer")
        edge(t["id"], "Topic", t["title"], "prop:proportion",
             object=f"{t['proportion']:.6f}", object_double=t["proportion"], object_type="xsd:double")

        if t["is_leaf"]:
            vector_id = t["id"].replace("topic:", "vector:")
            edge(t["id"], "Topic", t["title"], "HasCentroidVector",
                 object=vector_id, object_id=vector_id, object_type="Vector",
                 object_id_display_name=vector_id, object_vector=t["centroid"])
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
    topics = build_topics(vectors)
    label_topics(settings, aoai, topics, passages, vectors)
    print(
        f"Built {sum(t['level'] == 0 for t in topics)} topics and {sum(t['level'] == 1 for t in topics)} subtopics "
        f"({sum(t['is_leaf'] for t in topics)} leaf topics with centroids)"
    )

    index_client = SearchIndexClient(settings.search_endpoint, credential)
    dimensions = vectors.shape[1]

    ensure_index(index_client, topic_index_definition(settings, dimensions), "object_vector")
    topic_rows = graph_documents(topics)
    topic_client = SearchClient(settings.search_endpoint, settings.topic_index, credential)
    upload(topic_client, topic_rows)
    remove_stale(topic_client, {row["id"] for row in topic_rows})
    wait_for_count(topic_client, len(topic_rows))
    print(f"Uploaded {len(topic_rows)} topic graph rows to {settings.topic_index}")

    ensure_index(index_client, content_index_definition(settings, dimensions), VECTOR_FIELD)
    documents = [dict(passage, **{VECTOR_FIELD: vector.tolist()}) for passage, vector in zip(passages, vectors)]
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
