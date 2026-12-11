import logging
import os
from uuid import UUID

import azure.functions as func
from azure.identity import ClientAssertionCredential, ManagedIdentityCredential

from pipeline import Settings, ingest_file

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
def copy_selected_file(timer: func.TimerRequest) -> None:
    settings = Settings.from_environment()
    try:
        identity_client_id = str(UUID(os.getenv("FUNCTION_MANAGED_IDENTITY_CLIENT_ID", "").strip()))
    except ValueError as exc:
        raise ValueError("Set FUNCTION_MANAGED_IDENTITY_CLIENT_ID to the user-assigned identity's client ID.") from exc
    with ManagedIdentityCredential(client_id=identity_client_id) as identity:
        with ClientAssertionCredential(
            tenant_id=settings.tenant_id,
            client_id=settings.application_id,
            func=lambda: identity.get_token("api://AzureADTokenExchange/.default").token,
        ) as sharepoint_identity:
            count = ingest_file(settings, identity, sharepoint_identity)
    logging.info("Single-file demonstration completed; uploaded %d chunks.", count)
