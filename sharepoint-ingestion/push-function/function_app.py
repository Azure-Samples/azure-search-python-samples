import json
import logging
import os
import re
from uuid import UUID

import azure.functions as func
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.identity import ClientAssertionCredential, ManagedIdentityCredential
from azure.storage.blob import BlobServiceClient

from pipeline import Settings, sync_site

# HTTPX request logs and HTTP Core debug logs can expose preauthenticated URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

app = func.FunctionApp()


@app.timer_trigger(
    schedule="%SHAREPOINT_INGESTION_SCHEDULE%",
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True,
)
def copy_site_documents(timer: func.TimerRequest) -> None:
    settings = Settings.from_environment()
    storage_account = os.getenv("AzureWebJobsStorage__accountName", "")
    if not re.fullmatch(r"[a-z0-9]{3,24}", storage_account):
        raise ValueError("Set AzureWebJobsStorage__accountName to the identity-based host storage account.")
    try:
        identity_client_id = str(UUID(os.getenv("FUNCTION_MANAGED_IDENTITY_CLIENT_ID", "").strip()))
    except ValueError as exc:
        raise ValueError("Set FUNCTION_MANAGED_IDENTITY_CLIENT_ID to the user-assigned identity's client ID.") from exc
    with ManagedIdentityCredential(client_id=identity_client_id) as identity:
        with ClientAssertionCredential(
            tenant_id=settings.tenant_id,
            client_id=settings.application_id,
            func=lambda: identity.get_token("api://AzureADTokenExchange/.default").token,
        ) as sharepoint_identity, BlobServiceClient(
            account_url=f"https://{storage_account}.blob.core.windows.net", credential=identity,
        ) as storage:
            container = storage.get_container_client(f"{settings.index_name.removesuffix('-index')}-state")
            try:
                container.create_container()
            except ResourceExistsError:
                logging.debug("Using the existing sample checkpoint container.")
            blob = container.get_blob_client("checkpoint.json")
            try:
                checkpoint = json.loads(blob.download_blob().readall())
            except ResourceNotFoundError:
                logging.info("No checkpoint found; the first check will refresh the site.")
                checkpoint = {}
            if not isinstance(checkpoint, dict):
                raise ValueError("The sample checkpoint must be a JSON object.")
            checkpoint = sync_site(settings, identity, sharepoint_identity, checkpoint)
            blob.upload_blob(json.dumps(checkpoint), overwrite=True)
    logging.info("Site check completed; checkpoint saved.")
