"""Count the outbound network attempts a fresh Python process makes while it runs some statements.

``outbound_attempts_on_fresh_import(tmp_path, statements, **env)`` starts a new interpreter with the price-map and offline
switches cleared, patches ``socket.connect`` and ``getaddrinfo`` to record (and refuse) any non-loopback target, runs each
statement with ``exec`` and returns ``"<count> [(kind, host), ...]"`` (``"0 []"`` when nothing tried to leave the host).
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

_OUTBOUND_COUNTER_DRIVER = textwrap.dedent(
    """
    import ipaddress, socket, sys

    attempts = []
    def _is_local(host):
        try:
            return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
        except ValueError:
            return str(host).rstrip(".").lower() in ("localhost", "localhost.localdomain")

    _connect, _getaddrinfo = socket.socket.connect, socket.getaddrinfo
    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address[0]):
            attempts.append(("connect", str(address[0])))
            raise ConnectionRefusedError("outbound attempt counted by the test")
        return _connect(self, address)
    def getaddrinfo(host, *args, **kwargs):
        if host is not None and not _is_local(host):
            attempts.append(("resolve", str(host)))
            raise socket.gaierror(socket.EAI_NONAME, "outbound attempt counted by the test")
        return _getaddrinfo(host, *args, **kwargs)
    socket.socket.connect, socket.getaddrinfo = connect, getaddrinfo

    for statement in sys.argv[1:]:
        exec(statement)
    print(len(attempts), attempts)
    """
)


def outbound_attempts_on_fresh_import(tmp_path: Path, statements: list[str], **env_overrides: str) -> str:
    backend_python = Path(__file__).resolve().parents[2]
    # A proxy from the caller's shell would make HTTP clients dial the proxy instead of the real host; a test that wants one passes it.
    dropped = {"LITELLM_LOCAL_MODEL_COST_MAP", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"}
    dropped |= {f"{scheme}_proxy" for scheme in ("http", "https", "all", "no")} | {f"{scheme}_PROXY" for scheme in ("HTTP", "HTTPS", "ALL", "NO")}
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env.update(
        HOME=str(tmp_path), TMPDIR=str(tmp_path),
        PYTHONPATH=os.pathsep.join(filter(None, [str(backend_python), os.environ.get("PYTHONPATH", "")])),
        **env_overrides,
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", _OUTBOUND_COUNTER_DRIVER, *statements], env=env, cwd=backend_python,
        capture_output=True, text=True, check=True, timeout=180,
    ).stdout.strip().splitlines()[-1]  # log lines may precede the driver's result
