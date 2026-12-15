"""Endpoint tests for GET /v1/metadata/version with a mocked MetadataService."""

from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_swedeb.api.dependencies import get_metadata_service
from api_swedeb.api.v1.endpoints import metadata_router
from api_swedeb.schemas.metadata_schema import DataVersionInfo


def test_get_version_returns_data_version_info():
    info = DataVersionInfo(
        corpus_version="v1.7.0",
        metadata_version="v1.3.0",
        records_repository_url="https://example.org/records",
        persons_repository_url="https://example.org/persons",
    )
    service = MagicMock()
    service.get_data_version_info.return_value = info
    app = FastAPI()
    app.include_router(metadata_router.router)
    app.dependency_overrides[get_metadata_service] = lambda: service

    response = TestClient(app).get("/v1/metadata/version")

    assert response.status_code == 200
    assert response.json() == info.model_dump()
