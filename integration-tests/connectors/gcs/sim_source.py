# pyright: ignore-file

"""The gcs_sim suite's containers: buckets in a project of the test's own in the connectors-simulator's Cloud Storage.

The test uploads with google-cloud-storage as an admin service account of that project; the connector signs in as a
sync account that lists the project's buckets and reads the ones it is granted. The connector has no endpoint setting:
the stack sets ``STORAGE_EMULATOR_HOST`` to the simulator
(deployment/docker-compose/integration/docker-compose.integration.gcs-sim.yml)."""

from __future__ import annotations

import json
import os
from typing import Any

from connectors.object_storage_sim.world import Sim, Source
from google.cloud import storage as gcs_storage  # type: ignore[import-not-found]
from google.oauth2 import service_account  # type: ignore[import-not-found]

# Where the connector reaches the simulator: the key file's token_uri.
CONNECTOR_URL = os.getenv("GCS_SIM_CONNECTOR_URL", "http://gcs-sim").rstrip("/")
VIEWER = "roles/storage.objectViewer"


class GcsSource(Source):
    label = "gcs"
    connector_type = "GCS"
    container_filter = "buckets"
    auth_type = "ACCESS_KEY"

    def __init__(self, sim: Sim) -> None:
        super().__init__(sim)
        self.project = f"its-{self.run}"
        self.admin_account = f"admin@{self.project}.iam.gserviceaccount.com"
        self.sync_account = f"sync@{self.project}.iam.gserviceaccount.com"
        self._client: gcs_storage.Client | None = None

    def ops(self, *ops: dict[str, Any]) -> None:
        self.sim.call("POST", "/_sim/gcs/ops", list(ops))

    def add_account(self, email: str, role: str) -> None:
        self.ops({"op": "put_service_account", "email": email, "project": self.project, "roles": [role]})

    def key_file(self, email: str, base_url: str) -> dict[str, Any]:
        got = self.sim.call("GET", "/_sim/gcs/keys", email=email, token_uri=f"{base_url}/token")
        return got["service_accounts"][0]["key_file"]

    def setup(self) -> None:
        self.add_account(self.admin_account, "roles/storage.admin")
        self.add_account(self.sync_account, "roles/storage.bucketViewer")
        creds = service_account.Credentials.from_service_account_info(
            self.key_file(self.admin_account, self.sim.base_url))
        self._client = gcs_storage.Client(project=self.project, credentials=creds,
                                          client_options={"api_endpoint": self.sim.base_url})

    def auth(self, account: str | None = None) -> dict[str, Any]:
        return {"serviceAccountJson": json.dumps(self.key_file(account or self.sync_account, CONNECTOR_URL))}

    def grant(self, container: str, account: str | None = None, role: str = VIEWER) -> None:
        self.ops({"op": "add_binding", "bucket": container, "role": role,
                  "member": f"serviceAccount:{account or self.sync_account}"})

    def revoke(self, container: str, account: str | None = None, role: str = VIEWER) -> None:
        self.ops({"op": "remove_binding", "bucket": container, "role": role,
                  "member": f"serviceAccount:{account or self.sync_account}"})

    def create(self, container: str, *, grant: bool = True, **settings: Any) -> None:
        self.ops({"op": "put_bucket", "bucket": container, "project": self.project, **settings})
        if grant:
            self.grant(container)

    def put(self, container: str, key: str, data: bytes) -> None:
        self._client.bucket(container).blob(key).upload_from_string(data)

    def delete(self, container: str, key: str) -> None:
        self._client.bucket(container).blob(key).delete()

    def rename(self, container: str, old: str, new: str, to: str | None = None) -> None:
        bucket = self._client.bucket(container)
        bucket.copy_blob(bucket.blob(old), self._client.bucket(to or container), new)
        bucket.blob(old).delete()

    def drop(self, container: str) -> None:
        if any(b.name == container for b in self._client.list_buckets()):
            self.ops({"op": "delete_bucket", "bucket": container})

    def listing(self) -> dict[str, dict[str, Any]]:
        got = self.sim.call("GET", "/_sim/gcs/expected", account=self.sync_account, detail="true")
        return {
            b["name"]: {
                "listable": b.get("listable", False),
                "files": [n for n in b.get("names") or [] if not n.endswith("/")],
                "folders": b.get("folder_paths") or [],
            }
            for b in got["buckets"] if b["name"].startswith(f"its-{self.run}-")
        }

    def fault_path(self, container: str) -> str:
        return f"^/storage/v1/b/{container}(/.*)?$"
