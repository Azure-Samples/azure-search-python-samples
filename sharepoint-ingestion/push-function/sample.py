"""Create a dedicated demo index, query its knowledge base, or explicitly delete it."""

import argparse
import base64
import json
from uuid import UUID

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import AzureCliCredential
from azure.search.documents.indexes import SearchIndexClient, models
from azure.search.documents.knowledgebases import KnowledgeBaseRetrievalClient
from azure.search.documents.knowledgebases import models as retrieval
from dotenv import dotenv_values

from pipeline import SEARCH_API_VERSION, Settings


def definitions(settings, query_app_id, query_federated_id, chat_deployment):
    prefix = settings.index_name.removesuffix("-index")
    index = models.SearchIndex(
        name=settings.index_name,
        fields=[
            models.SearchField(name="id", type="Edm.String", key=True),
            models.SearchField(name="title", type="Edm.String", searchable=True, retrievable=True),
            models.SearchField(name="content", type="Edm.String", searchable=True, retrievable=True),
            models.SearchField(name="document_url", type="Edm.String", retrievable=True),
            models.SearchField(
                name="content_vector", type="Collection(Edm.Single)", searchable=True,
                retrievable=False, vector_search_dimensions=1536, vector_search_profile_name="text-profile",
            ),
            models.SearchField(name="metadata_spo_item_path", type="Edm.String", retrievable=False),
            models.SearchField(
                name="sharepoint_site_url", type="Edm.String", sharepoint_site_url=True,
                filterable=True, retrievable=False,
            ),
            models.SearchField(
                name="user_ids", type="Collection(Edm.String)", permission_filter="userIds",
                filterable=True, retrievable=False,
            ),
            models.SearchField(
                name="group_ids", type="Collection(Edm.String)", permission_filter="groupIds",
                filterable=True, retrievable=False,
            ),
        ],
        permission_filter_option="enabled",
        share_point_connector_app_registration=models.SharePointConnectorAppRegistration(
            application_id=query_app_id, federated_credential_id=query_federated_id,
            tenant_id=settings.tenant_id,
        ),
        semantic_search=models.SemanticSearch(
            default_configuration_name="text-semantic",
            configurations=[models.SemanticConfiguration(
                name="text-semantic",
                prioritized_fields=models.SemanticPrioritizedFields(
                    title_field=models.SemanticField(field_name="title"),
                    content_fields=[models.SemanticField(field_name="content")],
                ),
            )],
        ),
        vector_search=models.VectorSearch(
            algorithms=[models.HnswAlgorithmConfiguration(name="text-hnsw")],
            profiles=[models.VectorSearchProfile(
                name="text-profile", algorithm_configuration_name="text-hnsw", vectorizer_name="text-vectorizer",
            )],
            vectorizers=[models.AzureOpenAIVectorizer(
                vectorizer_name="text-vectorizer",
                parameters=models.AzureOpenAIVectorizerParameters(
                    resource_url=settings.model_endpoint,
                    deployment_name=settings.embedding_deployment, model_name="text-embedding-3-small",
                ),
            )],
        ),
    )
    source = models.SearchIndexKnowledgeSource(
        name=f"{prefix}-ks",
        description="Site-wide customer-managed document push example; prefer the built-in SharePoint connector.",
        search_index_parameters=models.SearchIndexKnowledgeSourceParameters(
            search_index_name=settings.index_name,
            semantic_configuration_name="text-semantic",
            source_data_fields=[
                models.SearchIndexFieldReference(name="title"),
                models.SearchIndexFieldReference(name="document_url"),
            ],
        ),
    )
    base = models.KnowledgeBase(
        name=f"{prefix}-kb",
        knowledge_sources=[models.KnowledgeSourceReference(name=source.name)],
        models=[models.KnowledgeBaseAzureOpenAIModel(
            azure_open_ai_parameters=models.AzureOpenAIVectorizerParameters(
                resource_url=settings.model_endpoint,
                deployment_name=chat_deployment, model_name="gpt-5.4-mini",
            ),
        )],
        retrieval_reasoning_effort=retrieval.KnowledgeRetrievalLowReasoningEffort(),
        output_mode="answerSynthesis",
        answer_instructions="Use only retrieved content. Cite the sources used. Say when evidence is insufficient.",
    )
    return index, source, base


def query_base(settings, credential, source_name, base_name, question):
    token = credential.get_token("https://search.azure.com/.default").token
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if not claims.get("scp") or claims.get("tid") != settings.tenant_id:
        raise ValueError("Sign in as a user in the configured tenant for the retrieval test.")
    request = retrieval.KnowledgeBaseRetrievalRequest(
        messages=[retrieval.KnowledgeBaseMessage(
            role="user", content=[retrieval.KnowledgeBaseMessageTextContent(text=question)],
        )],
        include_activity=True,
        knowledge_source_params=[retrieval.SearchIndexKnowledgeSourceParams(
            knowledge_source_name=source_name,
            include_references=True, include_reference_source_data=True,
            always_query_source=True, fail_on_error=True,
        )],
    )
    with KnowledgeBaseRetrievalClient(
        settings.search_endpoint, credential, knowledge_base_name=base_name, api_version=SEARCH_API_VERSION,
    ) as client:
        result = client.retrieve(request, query_source_authorization=token)
    for activity in result.activity or []:
        if activity.error:
            raise RuntimeError(f"Retrieval activity failed: {activity.error}")
        if activity.warning:
            print(f"Retrieval warning: {activity.warning}")
    answer = "\n".join(
        part.text for message in result.response or [] for part in message.content
        if isinstance(part, retrieval.KnowledgeBaseMessageTextContent) and part.text
    )
    if not answer or not result.references:
        raise RuntimeError("No cited answer. Check ingestion, permissions, policy access and the question.")
    print(answer)
    for reference in result.references:
        print(json.dumps({"reference": reference.id, "source_data": reference.source_data}, default=str))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("setup", "query", "cleanup"))
    parser.add_argument("--yes", action="store_true", help="Confirm deletion of this prefix's three Search objects.")
    args = parser.parse_args()
    values = dotenv_values(".env", encoding="utf-8-sig")

    def value(name):
        entry = (values.get(name) or "").strip()
        if not entry or "<" in entry or ">" in entry or entry == "REPLACE_WITH_YOUR_QUERY":
            raise ValueError(f"Replace {name} in .env.")
        return entry

    settings = Settings.from_environment(values)
    index, source, base = definitions(
        settings,
        str(UUID(value("SHAREPOINT_QUERY_APPLICATION_ID"))),
        str(UUID(value("SHAREPOINT_QUERY_FEDERATED_APPLICATION_ID"))),
        value("AZURE_FOUNDRY_CHAT_DEPLOYMENT"),
    )
    with AzureCliCredential(tenant_id=settings.tenant_id) as credential:
        with SearchIndexClient(
            settings.search_endpoint, credential, api_version=SEARCH_API_VERSION,
        ) as client:
            if args.action == "setup":
                created = []
                try:
                    for resource, create, delete in (
                        (index, client.create_index, client.delete_index),
                        (source, client.create_knowledge_source, client.delete_knowledge_source),
                        (base, client.create_knowledge_base, client.delete_knowledge_base),
                    ):
                        create(resource)
                        created.append((resource.name, delete))
                        print(f"Created {resource.name}.")
                except Exception:
                    for name, delete in reversed(created):
                        delete(name)
                        print(f"Removed {name} after setup failed.")
                    raise
            elif args.action == "query":
                query_base(settings, credential, source.name, base.name, value("QUERY"))
            else:
                if not args.yes:
                    parser.error("Use cleanup --yes only for the dedicated demo prefix you created.")
                for name, delete in (
                    (base.name, client.delete_knowledge_base),
                    (source.name, client.delete_knowledge_source),
                    (index.name, client.delete_index),
                ):
                    try:
                        delete(name)
                        print(f"Deleted {name}.")
                    except ResourceNotFoundError:
                        print(f"{name} is already absent.")


if __name__ == "__main__":
    main()
