"""Shared fixtures for the response-validation suite."""

from __future__ import annotations

import os
from typing import Optional

import pytest

from helper.clients.config_client import ConfigClient
from helper.ai_models_setup import list_configured_embedding_models, setup_test_embedding_model
from pipeshub_client import PipeshubClient


def _smtp_env() -> Optional[dict]:
    """Build an SMTP config from env, or None if not configured.

    CI provides SMTP_HOST/PORT/USERNAME/PASSWORD as secrets. Locally, point
    these at Mailpit (SMTP_HOST=mailpit SMTP_PORT=1025, no credentials).
    """
    host = os.getenv("SMTP_HOST")
    port = os.getenv("SMTP_PORT")
    if not host or not port:
        return None
    username = os.getenv("SMTP_USERNAME", "")
    return {
        "host": host,
        "port": int(port),
        "username": username,
        "password": os.getenv("SMTP_PASSWORD", ""),
        "fromEmail": os.getenv("SMTP_FROM_EMAIL") or username or "no-reply@example.com",
        # Mailpit has no STARTTLS and no login; a server with a login must offer it.
        "allowUnencrypted": not username,
    }


@pytest.fixture(scope="session")
def smtp_configured(config_client: ConfigClient) -> None:
    """Configure backend SMTP from the SMTP_* env for SMTP-gated routes.

    Any response-validation test that hits a route behind smtpConfigCheck
    (bulk invite, OTP login, forgot-password) can depend on this. Skips the
    dependent test(s) when SMTP_HOST/SMTP_PORT are unset, so local runs without
    a mail server stay green.
    """
    smtp = _smtp_env()
    if smtp is None:
        pytest.skip("SMTP_HOST/SMTP_PORT not set — skipping SMTP-dependent test")
    resp = config_client.create_smtp_config(**smtp)
    assert resp.status_code in (200, 201), (
        f"Failed to configure SMTP: {resp.status_code} {resp.text}"
    )


@pytest.fixture(scope="session")
def embedding_model_configured(pipeshub_client: PipeshubClient) -> None:
    """Make sure the org has an embedding model, which an invitation needs.

    An invitation reads only the embedding model, so this seeds no LLM and needs
    no LLM credentials. The one already active is used as it is; one is seeded
    only when the org has none.
    """
    if list_configured_embedding_models(pipeshub_client):
        return
    setup_test_embedding_model(pipeshub_client)
