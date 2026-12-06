"""The published-Hub smoke test installs from a temporary folder holding the compose file and the installer; every file the
compose file names by a relative path must be in that folder too, or `docker compose up` stops before it starts a container
(``opening seccomp profile (./seccomp/qdrant-io-uring.json) failed``)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
COMPOSE = ROOT / "deployment/docker-compose/docker-compose.yml"
SMOKE = ROOT / "deployment/docker-compose/tests/published_hub_smoke.sh"


def test_the_smoke_folder_holds_every_relative_file_the_compose_file_names() -> None:
    relative = set(re.findall(r"seccomp=\./([\w./-]+)", COMPOSE.read_text()))
    assert relative, "the compose file names a seccomp profile: this test has something to check"
    script = SMOKE.read_text()
    for path in relative:
        folder = path.split("/")[0]
        assert re.search(rf'cp -r? ?[^\n]*{folder}[^\n]*"\$WORK/{folder}"|cp -R[^\n]*{folder}', script), (
            f"published_hub_smoke.sh does not copy ./{folder}/ next to its compose file ({path} is named there)")
        assert (COMPOSE.parent / path).is_file(), path
