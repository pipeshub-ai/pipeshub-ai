"""Resolve Compose's Qdrant seccomp profile (Docker's format) into the OCI runtime-spec format, one file per architecture.

A Kubernetes ``Localhost`` profile is handed to the container runtime as is, and containerd reads it as an OCI
``LinuxSeccomp``. Docker's format has fields the OCI one does not (``archMap``, ``includes``, ``excludes``): containerd
drops them, so every entry gated on a capability or an architecture would become an unconditional allow. This applies
those conditions the way Docker does when it starts a container (moby/profiles ``setupSeccomp``) for the capabilities
the chart's Qdrant container can hold at most (the runtime's default set; under ``hardened`` it drops them all, and a
call a capability gates is then refused by the kernel), and writes what is left.

    python3 deployment/helm/tests/seccomp_oci.py          # rewrite the chart's profiles
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "deployment" / "docker-compose" / "seccomp" / "qdrant-io-uring.json"
TARGET_DIR = REPO / "deployment" / "helm" / "pipeshub-ai" / "seccomp"

# The Go architecture names Docker's profile conditions on, and the seccomp architecture each runs as.
ARCHES = {"amd64": "SCMP_ARCH_X86_64", "arm64": "SCMP_ARCH_AARCH64"}
# The runtime's default capability set (Docker's, which containerd and CRI-O share).
DEFAULT_CAPS = frozenset({
    "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FSETID", "CAP_FOWNER", "CAP_MKNOD", "CAP_NET_RAW", "CAP_SETGID",
    "CAP_SETUID", "CAP_SETFCAP", "CAP_SETPCAP", "CAP_NET_BIND_SERVICE", "CAP_SYS_CHROOT", "CAP_KILL", "CAP_AUDIT_WRITE",
})


def _applies(rule: dict, arch: str, caps: frozenset[str]) -> bool:
    includes, excludes = rule.get("includes") or {}, rule.get("excludes") or {}
    if arch in (excludes.get("arches") or []) or caps & set(excludes.get("caps") or []):
        return False
    if includes.get("arches") and arch not in includes["arches"]:
        return False
    # minKernel is left to the runtime: a call the node's kernel lacks is not one Qdrant can make.
    return set(includes.get("caps") or []) <= caps


def resolve(profile: dict, arch: str, caps: frozenset[str] = DEFAULT_CAPS) -> dict:
    """``profile`` (Docker's format) as the OCI ``LinuxSeccomp`` Docker would apply on ``arch`` with ``caps``."""
    native = ARCHES[arch]
    entry = next(a for a in profile["archMap"] if a["architecture"] == native)
    out: dict = {"defaultAction": profile["defaultAction"]}
    if "defaultErrnoRet" in profile:
        out["defaultErrnoRet"] = profile["defaultErrnoRet"]
    out["architectures"] = [native, *entry.get("subArchitectures", [])]
    out["syscalls"] = [
        {key: rule[key] for key in ("names", "action", "errnoRet", "args") if rule.get(key) not in (None, [])}
        for rule in profile["syscalls"]
        if _applies(rule, arch, caps)
    ]
    return out


def target(arch: str) -> Path:
    return TARGET_DIR / f"qdrant-io-uring-{arch}.json"


def render(arch: str) -> str:
    return json.dumps(resolve(json.loads(SOURCE.read_text()), arch), indent=2) + "\n"


if __name__ == "__main__":
    TARGET_DIR.mkdir(exist_ok=True)
    for name in ARCHES:
        target(name).write_text(render(name))
        print(f"wrote {target(name).relative_to(REPO)}", file=sys.stderr)
