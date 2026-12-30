import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.utils.store_tls import env_flag, store_ssl_context


@dataclass
class QdrantConfig:
    host: str
    port: int
    api_key: str = ""
    prefer_grpc: bool = True
    https: bool = False
    timeout: int = 300
    grpc_port: int = 6334

    @property
    def qdrant_config(self) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "api_key": self.api_key,
            "prefer_grpc": self.prefer_grpc,
            "https": self.https,
            "timeout": self.timeout,
            "grpc_port": self.grpc_port,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "QdrantConfig":
        return cls(
            host=data.get("host", "localhost"),
            # Accept both `port` (canonical) and legacy spellings
            port=int(data.get("port", 6333)),
            # Accept both `api_key` (canonical) and `apiKey` (Node.js style)
            api_key=data.get("api_key") or data.get("apiKey") or "",
            prefer_grpc=bool(data.get("prefer_grpc", True)),
            https=bool(data.get("https", False)),
            timeout=int(data.get("timeout", 300)),
            # `grpcPort` is the key the config service and the Node API store
            grpc_port=int(data.get("grpc_port") or data.get("grpcPort") or 6334),
        )


def qdrant_tls_options(env: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """Client options for QDRANT_TLS_ENABLED / QDRANT_TLS_CA_PATH: REST over HTTPS and gRPC over TLS, each verifying the
    server's certificate and name against the CA (the system store when the path is empty), nothing below TLS 1.2.

    Read once at start, so a missing or unreadable CA stops the service instead of failing every request.
    """
    if not env_flag(env, "QDRANT_TLS_ENABLED", default=False):
        return {}
    ca_path = (env.get("QDRANT_TLS_CA_PATH") or "").strip() or None
    return {
        "https": True,
        "verify": store_ssl_context(ca_path),
        # The gRPC channel takes its trust roots as bytes, not from the context above; grpc's own floor is TLS 1.2.
        "grpc_options": {"root_certificates": Path(ca_path).read_bytes()} if ca_path else {},
        # The client's start-up version check is a bare request that trusts only the system store: under a private CA
        # it fails and logs a misleading warning. The service reads the server's version itself.
        "check_compatibility": False,
    }
