"""The Cloud Storage emulator lane of the gcs suite.

With ``GCS_SIM_URL`` set (connectors/gcs_sim.env), the suite syncs from the Cloud Storage simulator (gcs-sim) of
deployment/docker-compose/integration/docker-compose.integration.gcs-sim.yml instead of the real bucket, and needs no Google
credential. Unset, nothing here is used and the suite runs against Cloud Storage as before.
"""

from __future__ import annotations

import functools
import json
import os
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ENV_SIM_URL = "GCS_SIM_URL"
ENV_SIM_CONNECTOR_URL = "GCS_SIM_CONNECTOR_URL"
# The simulator's compose service name: pipeshub-ai reaches it there, through STORAGE_EMULATOR_HOST.
DEFAULT_CONNECTOR_URL = "http://gcs-sim"
PROJECT_ID = "pipeshub-gcs-sim"


def sim_url() -> str:
    """Where the test process reaches the emulator; empty when this run uses the real Cloud Storage."""
    return os.getenv(ENV_SIM_URL, "").strip().rstrip("/")


def sim_mode() -> bool:
    return bool(sim_url())


def connector_url() -> str:
    """Where pipeshub-ai reaches the simulator, inside the compose network."""
    return (os.getenv(ENV_SIM_CONNECTOR_URL, "").strip() or DEFAULT_CONNECTOR_URL).rstrip("/")


@functools.lru_cache(maxsize=1)
def service_account_json() -> str:
    """A service-account key file shaped like Google's, with a key made for this run only.

    The connector signs in with it exactly as with a real key: google-auth posts a JWT signed with this key to its
    token_uri, gcs-sim's /token, which checks the grant but not the signature of this per-run key; download URLs are signed with it locally. It is
    made here rather than committed because secret scanners flag any private key in the tree, and this one is worth
    nothing once the run ends.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return json.dumps({
        "type": "service_account",
        "project_id": PROJECT_ID,
        "private_key_id": uuid.uuid4().hex,
        "private_key": pem,
        "client_email": f"pipeshub-gcs-it@{PROJECT_ID}.iam.gserviceaccount.com",
        "client_id": str(uuid.uuid4().int)[:21],
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": f"{connector_url()}/token",
        "universe_domain": "googleapis.com",
    })
