"""Main module for the Cloud Function ingestor."""

import logging
import os

import functions_framework
import vertexai
from cloudevents.http import CloudEvent
from google.cloud import secretmanager

# Deployed, the zip of src/ingestor/ loads this file as the top-level module ``main``,
# so ``retry`` is a sibling; under pytest it is ``ingestor.main`` with ``ingestor.retry``.
try:
    from .retry import call_when_free
except ImportError:  # pragma: no cover - the deployed layout
    from retry import call_when_free  # type: ignore[import-untyped,no-redef]
from vertexai.preview import rag

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
location = os.environ.get("GOOGLE_CLOUD_LOCATION", "")
secret_id = os.environ.get("GCP_SECRET_ID", "")


class ImportFailedError(RuntimeError):
    """RAG Engine finished the import but reports the file as failed.

    Raised so Eventarc retries the event: the Gemini parser fails now and then with a transient
    ``internal error`` that passes on a second try, and without the retry the paper is never
    imported. The reason is not in the response; it is in the import operation's
    ``genericMetadata.partialFailures``.
    """


def get_corpus_id() -> str:
    """Retrieve the RAG Corpus ID from Secret Manager."""
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
    response = client.access_secret_version(request={"name": name})
    return response.payload.data.decode("UTF-8").strip()


@functions_framework.cloud_event
def process_file(cloud_event: CloudEvent) -> None:
    """Event-driven function to ingest new PDFs into Vertex AI RAG."""
    data = cloud_event.data

    bucket = data.get("bucket")
    name = data.get("name")

    if not name or not bucket:
        logger.error("Invalid event data. Missing bucket or name.")
        return

    if not name.lower().endswith(".pdf"):
        logger.info(f"Ignoring non-PDF file: {name}")
        return

    logger.info(f"Processing file: gs://{bucket}/{name}")

    try:
        corpus_id = get_corpus_id()
    except Exception as e:
        logger.error(f"Failed to get corpus ID: {e}")
        raise e

    logger.info(f"Using corpus ID: {corpus_id}")

    # Initialize in the environment's configured location
    vertexai.init(project=project_id, location=location)

    gcs_source = [f"gs://{bucket}/{name}"]

    # Define parsing and chunking configuration
    transformation_config = rag.TransformationConfig(
        chunking_config=rag.ChunkingConfig(
            chunk_size=512,
            chunk_overlap=50,
        )
    )

    logger.info(f"Importing {gcs_source} into RAG Corpus {corpus_id}...")

    # Full resource path on the eu endpoint, with the project number:
    # projects/<number>/locations/eu/publishers/google/models/<model>. No default, because a
    # short model name lets RAG Engine pick where the PDF is parsed.
    gemini_model_name = os.environ.get("GEMINI_MODEL_NAME")
    if not gemini_model_name:
        raise ValueError("GEMINI_MODEL_NAME is not set")

    try:
        response = call_when_free(
            lambda: rag.import_files(
                corpus_name=corpus_id,
                paths=gcs_source,
                transformation_config=transformation_config,
                llm_parser=rag.LlmParserConfig(model_name=gemini_model_name),
                timeout=500,
            )
        )
    except Exception as e:
        logger.error(f"Failed to import file to RAG: {e}")
        # Explicitly raise so Eventarc/PubSub knows to retry this event
        raise e

    imported = response.imported_rag_files_count
    skipped = response.skipped_rag_files_count
    failed = response.failed_rag_files_count
    logger.info(f"Import completed: imported {imported}, skipped {skipped}, failed {failed}")
    if failed:
        # A file that is already in the corpus comes back as skipped on the retry, which is success.
        raise ImportFailedError(f"RAG Engine could not import {gcs_source[0]}; Eventarc retries the event")
