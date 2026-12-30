"""Every PostgreSQL URL the bundled Compose files and scripts hand a process says how it uses TLS, so an upgrade warns nobody:
the servers are on the private Compose network, and each URL there carries sslmode=disable (an explicit opt-out)."""

import re
from pathlib import Path

import pytest

from app.core.db import tls

DEPLOYMENT = Path(__file__).resolve().parents[5] / "deployment"
FILES = sorted([*DEPLOYMENT.glob("docker-compose/docker-compose*.yml"), *DEPLOYMENT.glob("docker-compose/scripts/*.sh"),
                *DEPLOYMENT.glob("e2e/*.yml"), *DEPLOYMENT.glob("e2e/*.sh")])
# a URL up to its end; a password may be a ${...} or $(...) expansion, which may hold spaces
URL = re.compile(r'postgres(?:ql)?(?:\+psycopg)?://(?:\$\{[^}]*\}|\$\([^)]*\)|[^\s"\'$])+')


def _urls() -> list[tuple[str, str]]:
    found = [(f"{f.relative_to(DEPLOYMENT)}:{n}", m.group(0)) for f in FILES
             for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1) for m in URL.finditer(line)]
    assert len(found) > 20, found  # the patterns still find the shipped URLs
    return found


@pytest.mark.parametrize(("where", "url"), _urls())
def test_a_shipped_url_never_warns(where: str, url: str) -> None:
    plain = re.sub(r"\$\{[^}]*\}|\$\([^)]*\)", "x", url)
    assert tls.state(plain, env={}) in ("local", "tls", "disabled"), f"{where}: set sslmode=disable in the URL on the private network"
