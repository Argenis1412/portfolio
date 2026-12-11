"""Regression tests for Step 1 audit hardening (A1, A2, A4, A5, M1, M11)."""

import base64
import json
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from fastapi.testclient import TestClient

from app.controllers.dependencies import get_job_queue, get_send_contact_use_case
from app.main import app
from app.settings import settings
from app.worker import StreamWorker


def test_inline_fallback_false_return_returns_503(client):
    mock_uc = AsyncMock()
    mock_uc.execute.return_value = False
    app.dependency_overrides[get_send_contact_use_case] = lambda: mock_uc
    app.dependency_overrides[get_job_queue] = lambda: None
    try:
        resp = client.post(
            "/api/v1/contact",
            json={
                "name": "Test User",
                "email": "false-return@example.com",
                "message": "Valid message for false return test.",
            },
        )
        assert resp.status_code == 503
    finally:
        app.dependency_overrides.pop(get_send_contact_use_case, None)
        app.dependency_overrides.pop(get_job_queue, None)


def test_honeypot_max_length_rejected_with_422(client):
    resp = client.post(
        "/api/v1/contact",
        json={
            "name": "Test User",
            "email": "hp@example.com",
            "message": "Valid message.",
            "website": "a" * 201,
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INPUT_VALIDATION_ERROR"


def test_oversized_post_body_rejected_with_413(client):
    oversized_payload = json.dumps(
        {
            "name": "Test User",
            "email": "big@example.com",
            "message": "x" * 20000,
        }
    )
    resp = client.post(
        "/api/v1/contact",
        content=oversized_payload,
        headers={
            "Content-Type": "application/json",
            "Origin": "https://argenisbackend.com",
        },
    )
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert "X-Request-ID" in resp.headers


def test_unhandled_500_includes_cors_and_security_headers():
    @app.get("/_test_unhandled_500")
    async def _boom():
        raise RuntimeError("boom")

    with TestClient(app, raise_server_exceptions=False) as test_client:
        resp = test_client.get(
            "/_test_unhandled_500",
            headers={"Origin": "https://argenisbackend.com"},
        )
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "UNEXPECTED_ERROR"
    assert (
        resp.headers.get("access-control-allow-origin") == "https://argenisbackend.com"
    )
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert "x-request-id" in resp.headers


def test_metrics_non_ascii_basic_auth_returns_401_not_500(client):
    token = base64.b64encode("usuário:sênha".encode("utf-8")).decode("ascii")
    with (
        patch.object(
            type(settings),
            "is_production",
            new_callable=PropertyMock,
            return_value=True,
        ),
        patch.object(settings, "metrics_basic_auth_username", "admin"),
        patch.object(settings, "metrics_basic_auth_password", "secret"),
    ):
        resp = client.get(
            "/metrics",
            headers={"Authorization": f"Basic {token}"},
        )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_worker_masks_email_in_processing_log():
    worker = StreamWorker("redis://localhost")
    uc_mock = AsyncMock()
    uc_mock.execute.return_value = True
    payload = {
        "job_name": "send_contact_email",
        "payload": {
            "name": "Alice",
            "email": "alice@example.com",
            "message": "Hello",
        },
        "meta": {"retry_count": 0},
    }
    with (
        patch("app.worker.get_send_contact_use_case", return_value=uc_mock),
        patch("app.worker.logger") as mock_logger,
    ):
        await worker.process_job(
            "1-0",
            {"job_name": "send_contact_email", "payload": json.dumps(payload)},
        )
    mock_logger.info.assert_called_once()
    _, kwargs = mock_logger.info.call_args
    assert kwargs["sender"] != "alice@example.com"
    assert "example.com" in kwargs["sender"]
