"""The app image carries the Docling PDF models: the Dockerfile's build stage, its copy into the runtime stage and the
files the build context must keep. A Dockerfile that drops any of them ships an image whose first PDF parse downloads
about 530 MB, or fails with no route out."""
from __future__ import annotations

import os
import re
import subprocess
from typing import TYPE_CHECKING

import pytest

from tests.cohesion.support import REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path

DOCKERFILES = sorted(p for p in REPO_ROOT.glob("Dockerfile*") if re.search(r"^FROM .* AS runtime\s*$", p.read_text(), re.M))
DEFAULT_DIR = "/opt/pipeshub/docling-models"
# BuildKit stamps the parents of a COPY --link destination with the copy time, so the layer is copied from a root that
# holds /opt and /opt/pipeshub with fixed mtimes (a digest that changes every cold build is not deduplicated).
STAGING_ROOT = "/out"


def problems(text: str) -> list[str]:
    found: list[str] = []
    if not re.search(r"^FROM --platform=\$BUILDPLATFORM \S+ AS docling-models\s*$", text, re.M):
        found.append("no `FROM --platform=$BUILDPLATFORM ... AS docling-models` stage")
    if not re.search(r"RUN --mount=type=secret,id=HF_TOKEN\b[^\n]*\\?\n(?:[^\n]*\n){0,6}?[^\n]*docling_models\.py bake ", text):
        found.append("no `RUN --mount=type=secret,id=HF_TOKEN` running `docling_models.py bake`")
    if re.search(r"^\s*(ARG|ENV)\s+HF_TOKEN\b", text, re.M):
        found.append("HF_TOKEN is an ARG or ENV")
    copy = re.search(r"^COPY (?P<flags>[^\n]*?)--from=docling-models (?P<src>\S+) (?P<dst>\S+)\s*$", text, re.M)
    if copy is None:
        found.append("the runtime stage does not COPY --from=docling-models")
    else:
        if "--link" not in copy["flags"]:
            found.append("the COPY from docling-models lacks --link")
        if (copy["src"], copy["dst"]) != (STAGING_ROOT + "/opt", "/opt"):
            found.append(f"the COPY moves {copy['src']} to {copy['dst']}, not {STAGING_ROOT}/opt to /opt")
    if f"docling_models.py bake {STAGING_ROOT}{DEFAULT_DIR}" not in text:
        found.append(f"the bake does not write to {STAGING_ROOT}{DEFAULT_DIR}")
    if not re.search(r"touch -d @0 [^\n]*" + re.escape(STAGING_ROOT) + r"/opt/pipeshub [^\n]*" + re.escape(STAGING_ROOT) + r"/opt\s*$", text, re.M):
        found.append("the parent directories of the models are not set to a fixed mtime")
    if re.search(r"^\s*ENV\b[^\n]*\bHF_HUB_OFFLINE\b", text, re.M):
        found.append("ENV HF_HUB_OFFLINE is set in the image")
    if not re.search(r"^ARG BUNDLE_DOCLING_MODELS=1\s*$", text, re.M):
        found.append("BUNDLE_DOCLING_MODELS does not default to 1")
    return found


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_the_node_modules_are_installed_for_the_images_architecture(dockerfile) -> None:
    """The backend is compiled on the builder's architecture; its native modules must be the image's."""
    stage = re.search(r"^FROM \S+ \S+ AS nodejs-backend$(.*?)^FROM ", dockerfile.read_text(), re.M | re.S)
    last = [line for line in stage[1].splitlines() if "npm ci" in line][-1]
    assert "--omit=dev --ignore-scripts" in last
    cpu = re.search(r'--cpu="(\$\(.*\))"', last)[1]
    assert [subprocess.check_output(["sh", "-c", f"echo {cpu}"], env={**os.environ, "TARGETARCH": a}, text=True).strip() for a in ("amd64", "arm64")] == ["x64", "arm64"]


def test_there_is_a_dockerfile_to_check() -> None:
    assert DOCKERFILES, "no Dockerfile with a stage named runtime"


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_dockerfiles_bake_docling_models(dockerfile) -> None:
    assert problems(dockerfile.read_text()) == []


def test_the_check_refuses_a_dockerfile_without_link_or_copy() -> None:
    text = DOCKERFILES[0].read_text()
    assert problems(text) == []
    no_link = text.replace("COPY --link --from=docling-models", "COPY --from=docling-models")
    direct_copy = text.replace("COPY --link --from=docling-models /out/opt /opt", "COPY --link --from=docling-models /out/opt/pipeshub/docling-models /opt/pipeshub/docling-models")
    assert "not /out/opt to /opt" in " ".join(problems(direct_copy))
    assert "fixed mtime" in " ".join(problems(re.sub(r"touch -d @0 [^\n]*\n", "\n", text, count=1)))
    assert "lacks --link" in " ".join(problems(no_link))
    no_copy = re.sub(r"^COPY --link --from=docling-models[^\n]*\n", "", text, flags=re.M)
    assert "does not COPY" in " ".join(problems(no_copy))
    assert problems(text + "\nENV HF_HUB_OFFLINE=1\n") == ["ENV HF_HUB_OFFLINE is set in the image"]
    assert problems(text.replace("ARG BUNDLE_DOCLING_MODELS=1", "ARG BUNDLE_DOCLING_MODELS=0"))
    assert problems(text.replace("--mount=type=secret,id=HF_TOKEN,required=false", ""))
    assert problems("ARG HF_TOKEN\n" + text)


def test_dockerignore_keeps_the_licence_texts() -> None:
    lines = (REPO_ROOT / ".dockerignore").read_text().splitlines()
    excludes = [i for i, line in enumerate(lines) if re.fullmatch(r"\*\*/LICENSE\*|LICENSE\*", line.strip())]
    keep = [i for i, line in enumerate(lines) if line.strip() == "!deployment/docling-models/LICENSES/**"]
    assert excludes and keep and keep[-1] > excludes[-1]


def test_the_licence_texts_are_committed_and_pinned() -> None:
    import hashlib

    from app.modules.parsers.pdf.docling_models import LICENCE_TEXTS

    for name, digest in LICENCE_TEXTS.items():
        path = REPO_ROOT / "deployment" / "docling-models" / "LICENSES" / name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, name


def test_arm64_smoke_runs_when_the_parser_that_reads_the_models_changes() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "arm64-smoke.yml").read_text()
    paths = workflow.split("paths:", 1)[1].split("schedule:", 1)[0]
    for path in (
        "backend/python/app/modules/parsers/pdf/docling_models.py",
        "backend/python/app/modules/parsers/pdf/docling_processor.py",
        "scripts/check_image_docling_models.py",
        "deployment/docling-models/**",
        ".dockerignore",
    ):
        assert f"'{path}'" in paths, path


def _docker_runs(script: str) -> list[str]:
    runs, current = [], None
    for line in script.splitlines():
        if current is None and re.search(r"\bdocker run\b", line):
            current = ""
        if current is not None:
            current += line + "\n"
            if not line.rstrip().endswith("\\"):
                runs.append(current)
                current = None
    return runs


def test_the_image_script_names_and_caps_every_container_and_cleans_up_detached_ones() -> None:
    script = (REPO_ROOT / "deployment" / "docker-compose" / "tests" / "docling_offline_first_parse.sh").read_text()
    runs = _docker_runs(script)
    assert len(runs) >= 10
    cleanup = script.split("cleanup() {", 1)[1].split("\n}", 1)[0]
    for run in runs:
        first = run.splitlines()[0]
        assert " --name " in run, first
        assert " --memory " in run, first
        name = re.search(r'--name "(\$P-[a-z]+)"', run)
        assert name, first
        if re.search(r" -d ", run):
            # a detached container keeps its exit code and OOM flag for the checks, so the cleanup trap removes it
            assert " --rm " not in run, first
            assert name.group(1) in cleanup, first
        else:
            assert " --rm " in run, first


def test_the_image_script_reads_the_service_state_while_waiting_and_after_the_parse() -> None:
    script = (REPO_ROOT / "deployment" / "docker-compose" / "tests" / "docling_offline_first_parse.sh").read_text()
    wait = script.split("service_parse() {", 1)[1].split("\n}", 1)[0]
    case = script.split("case_no_hub_requests() {", 1)[1].split("\n}", 1)[0]
    assert 'container_failure "$P-svc"' in wait and 'container_failure "$P-svc"' in case


def _fake_docker(tmp_path: Path, state: str) -> dict[str, str]:
    shim = tmp_path / "docker"
    shim.write_text(f"#!/bin/sh\n{state}\n")
    shim.chmod(0o755)
    return {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}


@pytest.mark.parametrize(
    ("state", "reported", "text"),
    [
        ("echo false 137 true", True, "OOM killed"),
        ("echo false 139 false", True, "exited with code 139"),
        ("echo false 0 false", False, ""),
        ("echo true 0 false", False, ""),
        ("exit 1", True, "is gone"),
    ],
)
def test_a_dead_service_is_reported_with_its_exit_code_and_oom_flag(tmp_path: Path, state: str, reported: bool, text: str) -> None:
    helper = REPO_ROOT / "deployment" / "docker-compose" / "tests" / "docling_container_state.sh"
    done = subprocess.run(
        ["bash", "-c", f'. "{helper}"; container_failure svc'],
        env=_fake_docker(tmp_path, state), capture_output=True, text=True, check=False,
    )
    assert (done.returncode == 0) is reported, done
    assert text in done.stdout


def test_the_log_line_is_described_as_written_on_the_first_pdf() -> None:
    text = (REPO_ROOT / "deployment" / "docker-compose" / "ADVANCED_DEPLOYMENT.md").read_text()
    line = next(ln for ln in text.splitlines() if "docling.models.source" in ln)
    assert "startup" not in line.lower() and "first PDF" in line


def _run_script_with_fake_docker(
    tmp_path: Path, script_dir: Path, case: str, *, redis_answers: bool = True
) -> subprocess.CompletedProcess[str]:
    """Runs a case of the image script with a `docker` that has a dead service: health checks fail, `inspect` says
    exited 137 and OOM killed, everything else succeeds. The wait loop must stop at once, not after 240 s."""
    shim = tmp_path / "docker"
    shim.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        '  *"docker inspect"*|inspect*) echo "false 137 true";;\n'
        '  *urllib.request*) exit 1;;\n'
        f'  exec*) {"echo PONG" if redis_answers else "exit 1"};;\n'
        "esac\nexit 0\n"
    )
    shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TMPDIR": str(tmp_path)}
    return subprocess.run(
        ["bash", str(script_dir / "docling_offline_first_parse.sh"), "fake-image", case],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )


def test_redis_that_dies_before_it_answers_fails_the_case_at_once_with_its_state(tmp_path: Path) -> None:
    """The wait for Redis ends when the container is gone or has exited (here OOM killed), not after the case's timeout."""
    done = _run_script_with_fake_docker(
        tmp_path, REPO_ROOT / "deployment" / "docker-compose" / "tests", "no_hub_requests", redis_answers=False
    )
    assert done.returncode == 1, done
    assert "redis did not become ready" in done.stderr and "OOM killed (exit code 137)" in done.stderr, done.stderr


def test_a_service_that_dies_while_the_script_waits_fails_the_case_with_its_oom_state(tmp_path: Path) -> None:
    done = _run_script_with_fake_docker(tmp_path, REPO_ROOT / "deployment" / "docker-compose" / "tests", "no_hub_requests")
    assert done.returncode == 1, done
    assert "OOM killed (exit code 137)" in done.stderr, done.stderr


def test_the_image_script_stops_when_the_container_state_helper_is_not_loaded(tmp_path: Path) -> None:
    src = REPO_ROOT / "deployment" / "docker-compose" / "tests"
    copy = tmp_path / "tests"
    copy.mkdir()
    for f in ("docling_offline_first_parse.sh",):
        text = (src / f).read_text().replace('. "$HERE/docling_container_state.sh"\n', "")
        (copy / f).write_text(text)
    done = _run_script_with_fake_docker(tmp_path, copy, "no_hub_requests")
    assert done.returncode == 2 and "did not load" in done.stderr, done


def test_the_container_state_helper_is_a_shell_file() -> None:
    helper = (REPO_ROOT / "deployment" / "docker-compose" / "tests" / "docling_container_state.sh").read_text()
    assert helper.startswith("#!/usr/bin/env bash")
    script = (REPO_ROOT / "deployment" / "docker-compose" / "tests" / "docling_offline_first_parse.sh").read_text()
    assert " && log " not in script and "|| { log" not in script


def test_the_fixture_pdfs_are_binary_for_git_so_a_diff_of_them_decodes() -> None:
    """The fixtures hold no NUL byte near their start, so without the attribute git diffs them as text and the edition
    guard fails decoding the diff."""
    fixtures = sorted((REPO_ROOT / "backend" / "python" / "tests" / "fixtures" / "docling_baked").glob("*.pdf"))
    assert len(fixtures) >= 5
    done = subprocess.run(
        ["git", "check-attr", "binary", "--", *(str(p.relative_to(REPO_ROOT)) for p in fixtures)],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    )
    assert [line.rsplit(": ", 1)[1] for line in done.stdout.splitlines()] == ["set"] * len(fixtures), done.stdout


def test_the_docs_separate_checking_a_directory_from_filling_the_cache() -> None:
    advanced = (REPO_ROOT / "deployment" / "docker-compose" / "ADVANCED_DEPLOYMENT.md").read_text()
    assert "downloads nothing" in advanced and "with no\n  subcommand" in advanced
    guide = (REPO_ROOT / "docs" / "agent-harness-v2" / "guides" / "air-gapped-install.md").read_text()
    fill = guide[guide.index("run --rm --no-deps -w /app/python"):]
    fill = fill[: fill.index("docling_models") + len("docling_models")]
    assert "-e PIPESHUB_DOCLING_MODELS_DIR=off" in fill, fill


def test_the_air_gap_guide_shows_how_to_pass_the_setting_to_the_service_and_what_a_rejected_directory_needs() -> None:
    guide = (REPO_ROOT / "docs" / "agent-harness-v2" / "guides" / "air-gapped-install.md").read_text()
    flat = " ".join(guide.split())
    assert "docker-compose.override.yml" in guide and "- PIPESHUB_DOCLING_MODELS_DIR=off" in guide
    assert "fails `verify DIR`" in flat and "reason=verify_failed" in flat
    assert "stops with an error when `DOCLING_ARTIFACTS_PATH` is set" in flat


def test_the_hub_fallback_case_needs_an_http_error_and_the_differential_checks_both_revisions() -> None:
    script = (REPO_ROOT / "deployment" / "docker-compose" / "tests" / "docling_offline_first_parse.sh").read_text()
    assert '[[ "$code" =~ ^[45][0-9][0-9]$ ]]' in script  # an empty answer (the service died) is not a pass
    assert 'could not read the image\'s pin' in script and "could not read the Hub's heron main" in script
    assert "the fill cached heron revision" in script  # the cache holds the image's pin, or the legs differ in weights


def test_the_image_check_runs_where_the_app_is_bytecode_only(tmp_path: Path) -> None:
    # An image can ship the app as .pyc with the .py removed; the check still has to import docling_models there.
    import py_compile
    import shutil
    import sys

    python = tmp_path / "backend" / "python"
    for package in ("app", "app/modules"):
        (python / package).mkdir(parents=True, exist_ok=True)
        (python / package / "__init__.py").write_text("")
    pdf = python / "app" / "modules" / "parsers" / "pdf"
    pdf.mkdir(parents=True)
    shutil.copy(REPO_ROOT / "backend/python/app/modules/parsers/pdf/docling_models.py", pdf / "docling_models.py")
    for source in list(python.rglob("*.py")):
        py_compile.compile(str(source), cfile=str(source) + "c", doraise=True)
        source.unlink()
    (tmp_path / "scripts").mkdir()
    script = shutil.copy(REPO_ROOT / "scripts/check_image_docling_models.py", tmp_path / "scripts")
    models = tmp_path / "models"
    models.mkdir()

    # -S: no site-packages, so the repository's own editable install cannot supply the module.
    run = subprocess.run([sys.executable, "-S", "-I", str(script), str(models)], capture_output=True, text=True,
                         cwd="/", timeout=60, check=False)

    assert "ModuleNotFoundError" not in run.stderr, run.stderr
    assert run.returncode == 1 and run.stderr.strip(), (run.returncode, run.stderr)
