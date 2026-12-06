# pyright: ignore-file

"""The azure_files_sim suite's shares, in the connectors-simulator's Azure Files account.

The test writes with azure-storage-file-share over the simulator's published plain-http port. The connector insists on
an https endpoint at a public address, so it gets the TLS front of
deployment/docker-compose/integration/docker-compose.integration.azure-files-sim.yml."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError  # type: ignore[import-not-found]
from azure.storage.fileshare import (  # type: ignore[import-not-found]
    AccountSasPermissions,
    ResourceTypes,
    ShareServiceClient,
    generate_account_sas,
)
from connectors.object_storage_sim.world import Sim, Source

CONNECTOR_URL = os.getenv("AZURE_FILES_SIM_CONNECTOR_URL", "https://azurefiles-sim.test").rstrip("/")


class AzureFilesSource(Source):
    label = "azfiles"
    connector_type = "Azure Files"
    container_filter = "shares"
    auth_type = "CONNECTION_STRING"
    real_directories = True

    def __init__(self, sim: Sim) -> None:
        super().__init__(sim)
        config = sim.call("GET", "/_sim/azurefiles/config")
        self.account, self.key = config["account"], config["key"]
        self.client = ShareServiceClient(account_url=f"{sim.base_url}/{self.account}", credential=self.key,
                                         allow_trailing_dot=True)

    def connection(self, sas: str | None = None) -> dict[str, Any]:
        endpoint = f"FileEndpoint={CONNECTOR_URL}/{self.account};"
        secret = (f"SharedAccessSignature={sas}" if sas
                  else f"DefaultEndpointsProtocol=https;AccountName={self.account};AccountKey={self.key};")
        return {"connectionString": endpoint + secret}

    def auth(self) -> dict[str, Any]:
        return self.connection()

    def sas(self, *, lifetime_sec: int = 3600, read: bool = True) -> str:
        return generate_account_sas(
            account_name=self.account, account_key=self.key,
            resource_types=ResourceTypes(service=True, container=True, object=True),
            permission=AccountSasPermissions(read=read, list=True),
            expiry=datetime.now(UTC) + timedelta(seconds=lifetime_sec),
        )

    def share(self, share: str) -> Any:
        return self.client.get_share_client(share)

    def create(self, container: str) -> None:
        self.client.create_share(container)

    def make_dirs(self, share: str, path: str) -> None:
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            try:
                self.share(share).get_directory_client("/".join(parts[:i])).create_directory()
            except ResourceExistsError:
                pass

    def file(self, share: str, key: str) -> Any:
        return self.share(share).get_file_client(key)

    def put(self, container: str, key: str, data: bytes) -> None:
        if "/" in key:
            self.make_dirs(container, key.rsplit("/", 1)[0])
        self.file(container, key).upload_file(data)

    def delete(self, container: str, key: str) -> None:
        self.file(container, key).delete_file()

    def rename(self, container: str, old: str, new: str, to: str | None = None) -> None:
        target = to or container
        if "/" in new:
            self.make_dirs(target, new.rsplit("/", 1)[0])
        if target == container:
            self.file(container, old).rename_file(new)
            return
        # FileREST renames within one share only.
        self.put(target, new, self.file(container, old).download_file().readall())
        self.delete(container, old)

    def drop(self, container: str) -> None:
        try:
            self.client.delete_share(container)
        except ResourceNotFoundError:
            pass

    def listing(self) -> dict[str, dict[str, Any]]:
        got = self.sim.call("GET", "/_sim/azurefiles/expected")
        out = {}
        for share in got["shares"]:
            if not share["name"].startswith(f"its-{self.run}-"):
                continue
            items = [(i["kind"], i["path"].strip("/")) for i in share["items"] if i["path"].strip("/")]
            out[share["name"]] = {"listable": True,
                                  "files": [p for kind, p in items if kind == "file"],
                                  "folders": [p for kind, p in items if kind == "directory"]}
        return out

    def fault_path(self, container: str) -> str:
        return f"^/{self.account}/{container}(/.*)?$"
