# pyright: ignore-file

"""The azure_blob_sim suite's containers, in the connectors-simulator's Azure Blob account.

The test writes with azure-storage-blob and the account key; the connector gets a connection string whose
``BlobEndpoint`` is the simulator. The account must start with no containers of its own
(deployment/docker-compose/integration/docker-compose.integration.azure-blob-sim.yml)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from azure.core.exceptions import ResourceNotFoundError  # type: ignore[import-not-found]
from azure.storage.blob import (  # type: ignore[import-not-found]
    AccountSasPermissions,
    BlobServiceClient,
    ResourceTypes,
    generate_account_sas,
)
from connectors.object_storage_sim.world import Sim, Source

CONNECTOR_URL = os.getenv("AZURE_BLOB_SIM_CONNECTOR_URL", "http://azureblob-sim").rstrip("/")


class AzureBlobSource(Source):
    label = "azblob"
    connector_type = "Azure Blob"
    container_filter = "containers"
    auth_type = "CONNECTION_STRING"

    def __init__(self, sim: Sim) -> None:
        super().__init__(sim)
        config = sim.call("GET", "/_sim/azureblob/config")
        self.account, self.key = config["account"], config["key"]
        self.client = BlobServiceClient(account_url=f"{sim.base_url}/{self.account}", credential=self.key)

    def connection(self, sas: str | None = None) -> dict[str, Any]:
        endpoint = f"BlobEndpoint={CONNECTOR_URL}/{self.account};"
        secret = f"SharedAccessSignature={sas}" if sas else f"AccountName={self.account};AccountKey={self.key};"
        return {"azureBlobConnectionString": endpoint + secret}

    def auth(self) -> dict[str, Any]:
        return self.connection()

    def sas(self, *, lifetime_sec: int = 3600, read: bool = True) -> str:
        return generate_account_sas(
            account_name=self.account, account_key=self.key,
            resource_types=ResourceTypes(service=True, container=True, object=True),
            permission=AccountSasPermissions(read=read, list=True),
            expiry=datetime.now(UTC) + timedelta(seconds=lifetime_sec),
        )

    def create(self, container: str) -> None:
        self.client.create_container(container)

    def put(self, container: str, key: str, data: bytes) -> None:
        self.client.get_blob_client(container, key).upload_blob(data, overwrite=True)

    def delete(self, container: str, key: str) -> None:
        self.client.get_blob_client(container, key).delete_blob(delete_snapshots="include")

    def rename(self, container: str, old: str, new: str, to: str | None = None) -> None:
        # Blob storage has no rename: the bytes are written under the new name and the old blob deleted.
        self.put(to or container, new, self.client.get_blob_client(container, old).download_blob().readall())
        self.delete(container, old)

    def drop(self, container: str) -> None:
        try:
            self.client.delete_container(container)
        except ResourceNotFoundError:
            pass

    def listing(self) -> dict[str, dict[str, Any]]:
        got = self.sim.call("GET", "/_sim/azureblob/expected")
        return {
            c["name"]: {"listable": True, "files": [i["name"] for i in c["items"]], "folders": c["folder_paths"]}
            for c in got["containers"] if c["name"].startswith(f"its-{self.run}-")
        }

    def fault_path(self, container: str) -> str:
        return f"^/{self.account}/{container}(/.*)?$"
