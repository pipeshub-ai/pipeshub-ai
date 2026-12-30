#!/usr/bin/env python3
"""The checks and lists release-publish.yml builds a release from (deployment/docker-compose/RELEASE.md).

    python3 -I scripts/release_artifacts.py preflight        # may this run publish? (environment variables below)
    python3 -I scripts/release_artifacts.py chart-check --version 1.2.3 --out DIR [--unreleased] [--published REGISTRY]
    python3 -I scripts/release_artifacts.py bundle-check --version 1.2.3
    python3 -I scripts/release_artifacts.py release-notes --version 1.2.3 --promote true --notes FILE
    python3 -I scripts/release_artifacts.py bundle-images --version 1.2.3
    python3 -I scripts/release_artifacts.py image-labels --version 1.2.3 --labels '{"...": "..."}'

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CHART = Path("deployment/helm/pipeshub-ai")
VENDOR = Path("deployment/helm/vendor")
CHART_FILES = Path("contracts/supply-chain/chart-files.txt")
# A copy of this repository may list chart files of its own here (as scripts/supply_chain.py does for its contracts).
EXTRA_CHART_FILES = Path("contracts/supply-chain/extra/chart-files.txt")
COMPOSE = Path("deployment/docker-compose")
# The reviewed digest of each third-party image the offline bundle holds. A Compose file, so Dependabot moves it.
BUNDLE_LOCK = Path("deployment/release-bundle/docker-compose.yml")
# The images a release itself publishes; before promotion they are not there under the release's tags.
RELEASED = ("pipeshubai/pipeshub-ai", "pipeshubai/pipeshub-sandbox", "pipeshubai/pipeshub-migrate")


# --- preflight -------------------------------------------------------------------------------------------------


THIS_REPOSITORY = "pipeshub-ai/pipeshub-ai"


def has_required_reviewer(environment: object) -> bool:
    if not isinstance(environment, dict):
        return False
    return any(isinstance(rule, dict) and rule.get("type") == "required_reviewers" and rule.get("reviewers")
               for rule in environment.get("protection_rules") or [])


# Both, under FNM_PATHNAME: `*` stops at a slash, and a tag such as v1/x also starts with what install.sh trusts.
TAG_PATTERNS = ("refs/tags/v*", "refs/tags/v*/**/*")


def protects_release_tags(rulesets: object) -> bool:
    """Whether an active tag ruleset restricts who may create and move every v* tag. Who is allowed to (the bypass
    list) is shown only to administrators, so it cannot be checked here."""
    for ruleset in rulesets if isinstance(rulesets, list) else []:
        if not isinstance(ruleset, dict) or ruleset.get("target") != "tag" or ruleset.get("enforcement") != "active":
            continue
        names = (ruleset.get("conditions") or {}).get("ref_name") or {}
        include = names.get("include") or []
        covered = "~ALL" in include or all(pattern in include for pattern in TAG_PATTERNS)
        rules = {rule.get("type") for rule in ruleset.get("rules") or [] if isinstance(rule, dict)}
        if covered and not names.get("exclude") and {"creation", "update"} <= rules:
            return True
    return False


def chart_version_problems(version: str, repo: Path = REPO) -> list[str]:
    """The chart in the tagged tree names the release: its `version` and `appVersion` are the PipesHub version. A pre-release
    may find the final version there (`package_chart` writes its own), so one preparation serves every candidate and the release."""
    text = (repo / CHART / "Chart.yaml").read_text(encoding="utf-8")
    wrong = []
    for key in ("version", "appVersion"):
        found = re.search(rf"""^{key}:[ \t]*["']?([^"'\s#]*)""", text, re.M)
        if not found or found[1] not in (version, version.split("-", 1)[0]):
            wrong.append(f"{key} is '{found[1] if found else ''}'")
    if not wrong:
        return []
    return [f"{CHART}/Chart.yaml does not match this release ({version}): {', '.join(wrong)}. Run the release-prepare "
            "workflow on the branch you tag, merge its pull request and tag that commit "
            "(deployment/docker-compose/RELEASE.md)."]


def limited_to_releases(refs: object, branches: bool = True) -> bool:
    """Whether the refs an environment accepts are v* tags, with at most main and release/ branches beside them (`branches`)."""
    policies = refs.get("branch_policies") if isinstance(refs, dict) else None
    if not isinstance(policies, list) or refs.get("total_count") != len(policies):
        return False
    named = {(p.get("type"), str(p.get("name"))) for p in policies if isinstance(p, dict)}
    return ("tag", "v*") in named and all(
        name.startswith("v") if kind == "tag" else branches and kind == "branch" and (name == "main" or name.startswith("release/"))
        for kind, name in named)


def publishing_problems(environment: object, refs: object, build_refs: object, token_outside: bool) -> list[str]:
    """Why this run may not have the Docker Hub push token; empty when only a v* tag or a reviewer gives it to a job."""
    problems = []
    if not (has_required_reviewer(environment) and limited_to_releases(refs)):
        problems.append("The environment 'dockerhub-publish' does not exist, cannot be read, has no required reviewer, "
                        "or accepts other refs than releases use. Create it with a maintainer as required reviewer, "
                        "limited to the tags v* and the branches main and release/* (docs/agent-harness-v2/RELEASE-CHECKLIST.md).")
    if not limited_to_releases(build_refs, branches=False):
        problems.append("The environment 'release-build' does not exist, cannot be read, or accepts other refs than v* tags. "
                        "It has no reviewer, so the tag is what protects its Docker Hub token. Create it limited to the "
                        "tags v* (docs/agent-harness-v2/RELEASE-CHECKLIST.md).")
    if token_outside:
        problems.append("DOCKERHUB_TOKEN is set as a repository or organization secret. Keep it only in "
                        "the environments 'release-build', 'dockerhub-publish' and 'release-signing' and delete that copy "
                        "(docs/agent-harness-v2/RELEASE-CHECKLIST.md).")
    return problems


def preflight(version: str, promote: bool, ref_type: str, ref_name: str, signing: str,
              environment: object, rulesets: object, repository: str = "") -> list[str]:
    """Why this run may not go ahead; empty when it may. A stable release that publishes moves :latest, so it must be
    signed; any run that signs must wait for a person."""
    stable = promote and "-" not in version
    signs = ref_type == "tag" and signing in ("keyless", "key")
    problems = []
    if stable or signs:
        if ref_type != "tag" or ref_name != f"v{version}":
            problems.append(f"Releases are signed only from their own tag. Push v{version}, or run this workflow with "
                            f"'Use workflow from' set to the tag v{version}.")
    if stable:
        if signing not in ("keyless", "key"):
            problems.append("Release signing is not configured: set the repository variable RELEASE_SIGNING to "
                            "keyless or key (docs/agent-harness-v2/RELEASE-CHECKLIST.md). A stable release is never "
                            "published unsigned.")
    if (signs or (stable and signing in ("keyless", "key"))) and not has_required_reviewer(environment):
        problems.append("The environment 'release-signing' does not exist, cannot be read, or has no required "
                        "reviewer. Create it with a maintainer as required reviewer before releasing "
                        "(docs/agent-harness-v2/RELEASE-CHECKLIST.md).")
    if ref_type == "tag" and not protects_release_tags(rulesets):
        problems.append("Nothing is built or signed: no active tag ruleset that restricts creating and updating v* tags "
                        f"({', '.join(TAG_PATTERNS)}) can be read. Without one, anyone who can push a tag can build "
                        "and sign as this workflow. Create it first (docs/agent-harness-v2/RELEASE-CHECKLIST.md).")
    # An unknown repository is treated as this one.
    if signing == "key" and (signs or stable) and repository in ("", THIS_REPOSITORY):
        problems.append(f"Releases of {THIS_REPOSITORY} are signed keyless: set RELEASE_SIGNING to keyless. Installers "
                        "already released verify that way and would refuse a release signed with a key. Switching needs "
                        "one release signed both ways, whose installer knows both.")
    return problems


def _json_values(path: str) -> list[object] | None:
    """The JSON documents written one after another in `path`; None when it cannot be read."""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
        values = []
        while text:
            value, end = json.JSONDecoder().raw_decode(text)
            values.append(value)
            text = text[end:].lstrip()
        return values
    except (OSError, ValueError):
        return None


def _preflight_command() -> int:
    env = os.environ
    environment = (_json_values(env.get("ENVIRONMENT_JSON", "")) or [None])[0]
    problems = preflight(env["VERSION"], env.get("PROMOTE") == "true", env.get("REF_TYPE", ""), env.get("REF_NAME", ""),
                         env.get("SIGNING", ""), environment, _json_values(env.get("TAG_RULESETS_JSON", "")),
                         env.get("GITHUB_REPOSITORY", ""))
    publishing = (_json_values(env.get("PUBLISH_ENVIRONMENT_JSON", "")) or [None])[0]
    refs = (_json_values(env.get("PUBLISH_REFS_JSON", "")) or [None])[0]
    build_refs = (_json_values(env.get("BUILD_REFS_JSON", "")) or [None])[0]
    problems += publishing_problems(publishing, refs, build_refs, env.get("HUB_TOKEN_OUTSIDE") != "false")
    if env.get("REF_TYPE") == "tag":
        problems += chart_version_problems(env["VERSION"])
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


# --- the built image -------------------------------------------------------------------------------------------

VERSION_LABEL = "org.opencontainers.image.version"
CAPABILITIES_LABEL = "ai.pipeshub.capabilities"
_CHART_CAPABILITIES = re.compile(r'^image:\n(?:(?:[ #].*)?\n)*?  capabilities:[ \t]*"([^"]*)"', re.M)


# What `auto` stands for, in the helper that reads it: every name it adds to the list, a release's own included.
_AUTO_START = re.compile(r'\{\{-? *if has "auto" \$caps *-?\}\}')
_STATEMENT = re.compile(r"\{\{-?\s*(.*?)\s*-?\}\}", re.S)
# The statements that block may hold. Any other one stops the release: a name it adds would go unchecked.
_AUTO_ADDS = re.compile(r'\$caps = (?:concat \$caps \(list((?: "[a-z0-9-]+")+)\)|append \$caps( "[a-z0-9-]+"))')
_AUTO_CONDITION = re.compile(r'if include "[\w.-]+" \.root|end')


def _auto_capabilities(repo: Path) -> set[str]:
    found = _AUTO_START.search((repo / CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8"))
    names: set[str] = set()
    depth = 1       # inside the block, up to its own `end`; an `if` within it has one too
    for statement in _STATEMENT.findall(found.string, found.end()) if found else []:
        depth += statement.startswith("if ") - (statement == "end")
        if not depth:
            break
        if _AUTO_ADDS.fullmatch(statement):
            names |= set(re.findall(r'"([^"]+)"', statement))
        elif not _AUTO_CONDITION.fullmatch(statement):
            raise SystemExit(f"::error::release_artifacts.py cannot read what image.capabilities=auto adds in _helpers.tpl: {statement}")
    if not names:
        raise SystemExit("::error::the chart's _helpers.tpl does not say what image.capabilities=auto stands for")
    return names


def chart_capabilities(repo: Path = REPO) -> set[str]:
    """What the chart's default `image.capabilities` says the release it runs can do."""
    found = _CHART_CAPABILITIES.search((repo / CHART / "values.yaml").read_text(encoding="utf-8"))
    names = {name.strip() for name in found[1].split(",") if name.strip()} if found else set()
    if not names:
        raise SystemExit("::error::the chart's values.yaml has no default image.capabilities to check the image against")
    return names - {"auto"} | _auto_capabilities(repo) if "auto" in names else names


def image_label_problems(labels: object, version: str, repo: Path = REPO) -> list[str]:
    labels = labels if isinstance(labels, dict) else {}
    problems = []
    if labels.get(VERSION_LABEL) != version:
        problems.append(f"The image's {VERSION_LABEL} label is '{labels.get(VERSION_LABEL) or ''}', not '{version}'.")
    has = {name.strip() for name in (labels.get(CAPABILITIES_LABEL) or "").split(",")}
    missing = sorted(chart_capabilities(repo) - has)
    if missing:
        problems.append(f"The image's {CAPABILITIES_LABEL} label lacks what the chart's default image.capabilities "
                        f"promises: {', '.join(missing)}.")
    return problems


# --- Helm chart ------------------------------------------------------------------------------------------------


def chart_members(package: Path) -> dict[str, bytes]:
    with tarfile.open(package) as tar:
        out = {}
        for member in tar.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise SystemExit(f"{package.name}: {member.name} is not a regular file")
            out[member.name.split("/", 1)[1]] = tar.extractfile(member).read()
        return out


def unexpected_chart_files(names: list[str], repo: Path = REPO) -> list[str]:
    """Packaged files the chart is not meant to hold: everything of its own is listed in CHART_FILES, and everything
    under charts/ comes from a vendored chart."""
    listed = {line for rel in (CHART_FILES, EXTRA_CHART_FILES) if (repo / rel).is_file()
              for line in (repo / rel).read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")}

    def vendored(name: str) -> bool:
        parts = name.split("/", 1)
        return parts[0] == "charts" and len(parts) == 2 and (repo / VENDOR / parts[1]).is_file()

    return sorted(n for n in names if n not in listed and not vendored(n))


def unlisted_message(extra: list[str]) -> str:
    lines = "\n".join(extra)
    return (f"The chart holds files that are not in {CHART_FILES}. If they belong in the chart, add these lines to "
            f"that file in the same pull request:\n{lines}")


def package_chart(version: str, out: Path, repo: Path = REPO) -> Path:
    chart = repo / CHART
    subprocess.run(["helm", "dependency", "build", "--skip-refresh", str(chart)], check=True, stdout=sys.stderr)
    subprocess.run(["helm", "package", str(chart), "--version", version, "--app-version", version, "-d", str(out)],
                   check=True, stdout=sys.stderr)
    package = out / f"pipeshub-ai-{version}.tgz"
    extra = unexpected_chart_files(list(chart_members(package)), repo)
    if extra:
        package.unlink()
        raise SystemExit(f"::error::{unlisted_message(extra)}")
    return package


# What a default install must be given to render, and the Docker daemon sidecar its default sandbox mode needs.
RENDER_VALUES = (
    "secretKey=" + "0" * 64, "qdrant.apiKey=render", "redis.auth.password=render", "mongodb.auth.rootPassword=render",
    "neo4j.auth.password=render", "persistence.accessModes={ReadWriteMany}", "sandbox.dind.enabled=true",
)
_IMAGE_LINE = re.compile(r"""(?:^\s*(?:-\s+)?|[{,]\s*)image:[ \t]*["']?([^\s"'#,{}]+)""", re.M)
# The code sandbox image reaches the app as an environment variable, not as a container image.
_SANDBOX_ENV = re.compile(r"""name:\s*["']?SANDBOX_DOCKER_IMAGE["']?\s*\n\s*value:\s*["']?([^\s"'#]+)""")


def chart_images(package: Path) -> list[str]:
    command = ["helm", "template", "release", str(package)]
    for value in RENDER_VALUES:
        command += ["--set", value]
    rendered = subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout
    images = sorted(set(_IMAGE_LINE.findall(rendered)) | set(_SANDBOX_ENV.findall(rendered)))
    if not images:
        raise SystemExit("::error::the rendered chart names no image")
    return images


def unreadable_images(images: list[str]) -> list[str]:
    """Images whose manifest cannot be read without signing in, as the people installing them must."""
    with tempfile.TemporaryDirectory() as anonymous:
        env = {**os.environ, "DOCKER_CONFIG": anonymous}
        return [image for image in images
                if subprocess.run(["crane", "manifest", image], env=env, capture_output=True).returncode]


def released_by_this_run(image: str, version: str) -> bool:
    repository, _, tag = image.partition(":")
    return repository in RELEASED and tag in (version, f"{version}-slim")


def require_readable(images: list[str], what: str) -> None:
    missing = unreadable_images(images)
    if missing:
        raise SystemExit(f"::error::{what} names images that cannot be read from their registry without signing in: "
                         f"{', '.join(missing)}.")


class UnclearRegistry(Exception):
    """The registry did not say whether the chart version exists."""


CHART_LAYER = "application/vnd.cncf.helm.chart.content.v1.tar+gzip"


def chart_is_published(package: Path, version: str, registry: str, work: Path) -> str | None:
    """The digest under which `registry` already holds this chart version, or None. Other content under it stops.
    The content is read by that digest, so what is compared is what gets signed."""
    reference = f"{registry}/pipeshub-ai:{version}"
    found = subprocess.run(["crane", "digest", reference], capture_output=True, text=True)
    if found.returncode:
        last = (found.stderr.strip().splitlines() or ["no error output"])[-1]
        if "MANIFEST_UNKNOWN" in last or "NAME_UNKNOWN" in last:
            return None
        raise UnclearRegistry(f"could not tell whether {reference} exists: {last}")
    digest = found.stdout.strip()
    work.mkdir(parents=True, exist_ok=True)
    published = work / package.name
    try:
        manifest = subprocess.run(["crane", "manifest", f"{registry}/pipeshub-ai@{digest}"], capture_output=True,
                                  check=True).stdout
        (layer,) = [each["digest"] for each in json.loads(manifest)["layers"] if each["mediaType"] == CHART_LAYER]
        with published.open("wb") as out:
            subprocess.run(["crane", "blob", f"{registry}/pipeshub-ai@{layer}"], stdout=out, check=True)
    except (subprocess.CalledProcessError, ValueError, KeyError) as error:
        raise UnclearRegistry(f"{reference} exists but could not be read to compare its content") from error
    if chart_members(published) != chart_members(package):
        raise SystemExit(f"::error::Chart {version} is already published with other content. A published version is "
                         "never replaced: release the next version.")
    return digest


def chart_check(version: str, out: Path, registry: str | None, unreleased: bool) -> tuple[Path, str | None]:
    package = package_chart(version, out)
    images = chart_images(package)
    if unreleased:
        images = [image for image in images if not released_by_this_run(image, version)]
    require_readable(images, "The chart")
    if not registry:
        return package, None
    try:
        return package, chart_is_published(package, version, registry, out / "published")
    except UnclearRegistry as unclear:
        help_text = (f"{unclear}. Check {registry}/pipeshub-ai in the organisation's packages: it must not hold {version} "
                     "with other content, and it must let this repository's workflows write. GHCR can answer DENIED "
                     "for a package that does not exist yet; then push any placeholder version once by hand and give "
                     "this repository write access to the package (deployment/docker-compose/RELEASE.md).")
        if not unreleased:
            raise SystemExit(f"::error::Nothing was pushed: {help_text}") from unclear
        print(f"::warning::The publish step will stop unless this is resolved: {help_text}")
        return package, None


# --- release notes ---------------------------------------------------------------------------------------------

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


_NOT_TEXT = re.compile(
    r"<!--.*?(?:-->|\Z)"                 # comments, an unclosed one included
    r"|<[^>\n]*>"                        # HTML tags
    r"|^[ \t]*\[[^\]\n]*\]:.*$"            # link reference definitions, the other way to write a comment
    r"|[\u200b-\u200f\u2060\ufeff]",      # zero-width characters
    re.S | re.M)
_PLACEHOLDERS = {"todo", "tbd", "tba", "fixme", "xxx", "wip", "pending", "fill", "fillin"}


def _says_something(line: str) -> bool:
    line = re.sub(r"^\s*(?:[-*+>]|\d+[.)])?\s*(?:\[[ xX]?\])?", "", line)
    words = [word for word in re.findall(r"[^\W_]+", line) if word.lower() not in _PLACEHOLDERS]
    return sum(map(len, words)) >= 3


def has_deployment_changes(notes: str) -> bool:
    """A "Deployment changes" heading with text written under it ("None" counts, a placeholder does not)."""
    level = 0
    fenced = False
    for line in _NOT_TEXT.sub("", notes).splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        heading = None if fenced else _HEADING.match(line)
        if heading and level and len(heading[1]) <= level:
            level = 0
        if heading and heading[2].rstrip().rstrip("#").rstrip().strip(" *:").lower() == "deployment changes":
            level = len(heading[1])
        elif level and not heading and _says_something(line):
            return True
    return False


def _release_notes_command(version: str, promote: bool, notes: Path) -> int:
    body = notes.read_text(encoding="utf-8") if notes.is_file() else ""
    if has_deployment_changes(body):
        return 0
    message = (f"The GitHub release v{version} has no 'Deployment changes' section, or it is empty, or the release does "
               "not exist. Publish the release with that section ('None' is a valid entry) before releasing "
               "(deployment/docker-compose/RELEASE.md).")
    stable = promote and "-" not in version
    print(f"::{'error' if stable else 'warning'}::{message}")
    return 1 if stable else 0


# --- offline bundle --------------------------------------------------------------------------------------------


def default_profiles(repo: Path = REPO) -> str:
    """The profiles of a default install, as env.template ships them."""
    for line in (repo / COMPOSE / "env.template").read_text(encoding="utf-8").splitlines():
        if line.startswith("COMPOSE_PROFILES="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("env.template sets no COMPOSE_PROFILES")


def bundle_images(version: str, repo: Path = REPO) -> list[str]:
    """Every image `docker compose up` needs for a default install of this version."""
    directory = repo / COMPOSE
    # Only what is set here and in env.template: a variable of the runner must not rename an image.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG") if key in os.environ}
    env.update(COMPOSE_PROFILES=default_profiles(repo), IMAGE_TAG=version)
    out = subprocess.run(
        ["docker", "compose", "--env-file", str(directory / "env.template"), "-f",
         str(directory / "docker-compose.yml"), "config", "--images"],
        check=True, capture_output=True, text=True, env=env).stdout
    images = sorted(set(out.split()))
    if not images:
        raise SystemExit("docker compose lists no images")
    return images


def bundle_sources(version: str, repo: Path = REPO) -> list[tuple[str, str]]:
    """(name the default stack uses, what to pull for it). A third-party image is pulled by the digest reviewed in
    BUNDLE_LOCK, never by whatever its tag names on the day; the release's own images are pinned by the caller."""
    lock = (repo / BUNDLE_LOCK).read_text(encoding="utf-8")
    locked = dict(re.findall(r"^\s*image:[ \t]*([^\s@#]+)@(sha256:[0-9a-f]{64})[ \t]*$", lock, re.M))
    sources, missing = [], []
    for image in bundle_images(version, repo):
        if released_by_this_run(image, version):
            sources.append((image, image))
        elif image in locked:
            sources.append((image, f"{image.rpartition(':')[0]}@{locked[image]}"))
        else:
            missing.append(image)
    if missing:
        raise SystemExit(f"::error::{BUNDLE_LOCK} has no digest for: {', '.join(missing)}. Add "
                         "`image: <name>:<tag>@sha256:<index digest>` for each, as the Compose file names it.")
    return sources


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("preflight")
    chart = sub.add_parser("chart-check")
    chart.add_argument("--version", required=True)
    chart.add_argument("--out", type=Path, required=True)
    chart.add_argument("--published", help="OCI registry the chart is published to")
    chart.add_argument("--unreleased", action="store_true", help="this release's own images are not published yet")
    bundled = sub.add_parser("bundle-check")
    bundled.add_argument("--version", required=True)
    notes = sub.add_parser("release-notes")
    notes.add_argument("--version", required=True)
    notes.add_argument("--promote", required=True)
    notes.add_argument("--notes", type=Path, required=True)
    images = sub.add_parser("bundle-images")
    images.add_argument("--version", required=True)
    labelled = sub.add_parser("image-labels")
    labelled.add_argument("--version", required=True)
    labelled.add_argument("--labels", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "image-labels":
        problems = image_label_problems(json.loads(args.labels), args.version)
        for problem in problems:
            print(f"::error::{problem}")
        return 1 if problems else 0
    if args.cmd == "preflight":
        return _preflight_command()
    if args.cmd == "chart-check":
        package, published = chart_check(args.version, args.out, args.published, args.unreleased)
        print(f"package={package}\npublished={'true' if published else 'false'}\ndigest={published or ''}")
        return 0
    if args.cmd == "bundle-check":
        require_readable([source for image, source in bundle_sources(args.version)
                          if not released_by_this_run(image, args.version)], "The offline bundle")
        return 0
    if args.cmd == "release-notes":
        return _release_notes_command(args.version, args.promote == "true", args.notes)
    print("\n".join(f"{image} {source}" for image, source in bundle_sources(args.version)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
