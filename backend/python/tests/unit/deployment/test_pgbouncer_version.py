"""The PostgreSQL image builds a PgBouncer with the 1.26.2 security fixes (login bypasses, a packet forwarded to another
pool's server in transaction mode) and the 1.26.0 one (SET search_path reaching other clients)."""

import pathlib
import re

DOCKERFILE = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "docker-compose" / "postgres" / "Dockerfile"
MINIMUM = (1, 26, 2)


def test_the_image_pins_a_pgbouncer_with_the_fixes() -> None:
    text = DOCKERFILE.read_text()
    version = re.search(r"^ARG PGBOUNCER_VERSION=(\d+)\.(\d+)\.(\d+)$", text, re.M)
    assert version, "ARG PGBOUNCER_VERSION=<x.y.z> not found"
    assert tuple(map(int, version.groups())) >= MINIMUM
    assert re.search(r"^ARG PGBOUNCER_SHA256=[0-9a-f]{64}$", text, re.M), "the tarball must stay checked by SHA-256"
