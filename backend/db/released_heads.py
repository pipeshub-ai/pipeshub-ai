"""Record the tree's migration heads as a release's in ``released_heads.json`` (README.md, Released heads).

    python -m db.released_heads v1.2.0          # from backend/, on the commit to be tagged
    python -m db.released_heads --check         # exit 1 when the file's epochs are not the tree's heads
    python -m db.released_heads --check-release # exit 1 when they are not the heads of the release the file names and of the newest release tag
"""
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from db import epoch_lint, locations

FILE = locations.DB_DIR / "released_heads.json"
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")


def tree_epochs() -> dict[str, int]:
    heads, _ = epoch_lint.expected_heads(locations.version_locations())
    return {branch: epoch for branch, (epoch, _) in sorted(heads.items())}


def write(release: str, path: Path = FILE) -> None:
    path.write_text(json.dumps({"release": release, "epochs": tree_epochs()}, indent=2) + "\n")


def check(path: Path = FILE) -> str:
    """The mismatch, or "" when the file's epochs are the tree's heads. Epochs only: a pre-release or a hotfix tag ships
    the heads of the release the file names."""
    recorded, now = json.loads(path.read_text())["epochs"], tree_epochs()
    return "" if recorded == now else f"{path.name} records {recorded}, the tree's heads are {now}"


def tag_order(tag: str) -> tuple:
    """Semver precedence of a ``v<major>.<minor>.<patch>[-<pre>]`` tag: a pre-release sorts below its release, numeric identifiers numerically
    and below alphanumeric ones."""
    m = _TAG.fullmatch(tag)
    pre = m.group(4)
    ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")) if pre else ()
    return (*map(int, m.groups()[:3]), not pre, ids)


def _git(db_dir: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(db_dir), *args], check=True, capture_output=True).stdout


def tag_epochs(tag: str, db_dir: Path = locations.DB_DIR) -> dict[str, int]:
    """The heads the tree of ``tag`` ships: its copies of this tree's version locations, read from git (the tag's commit must be fetched)."""
    top = Path(_git(db_dir, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    dirs = [str(Path(d).resolve().relative_to(top)) for d in locations.version_locations(db_dir / "versions")]
    present = [d for d in _git(top, "ls-tree", "-d", "--name-only", tag, "--", *dirs).decode().split("\n") if d]   # a branch the tag lacks has no head there
    with tempfile.TemporaryDirectory() as tmp:
        for d in present:   # the heads read only each branch's top-level revision files; a tree entry name holds no '/'
            (out := Path(tmp, d)).mkdir(parents=True)
            for name in _git(top, "ls-tree", "--name-only", f"{tag}:{d}").decode().split("\n"):
                if name.endswith(".py"):
                    (out / name).write_bytes(_git(top, "show", f"{tag}:{d}/{name}"))
        heads, _ = epoch_lint.expected_heads([Path(tmp, d) for d in present])
    return {branch: epoch for branch, (epoch, _) in sorted(heads.items())}


def check_release(db_dir: Path = locations.DB_DIR) -> str:
    """The mismatch, or "" when the file's epochs are the heads of the release it names and of the newest release tag in this clone. A file
    written for a release newer than every tag passes: it is not tagged yet, and the release workflow's ``--check`` holds the tagged tree."""
    data = json.loads((db_dir / FILE.name).read_text())
    named = data["release"]
    if not _TAG.fullmatch(named):
        return f"{FILE.name} names {named!r}, not a release tag"
    tags = [t for t in _git(db_dir, "tag", "--list", "v*").decode().split() if _TAG.fullmatch(t)]
    if not tags:
        return "no release tag in this clone: fetch the newest and the one the file names (git fetch --depth=1 origin tag <tag>)"
    newest = max(tags, key=tag_order)
    if named not in tags:
        if tag_order(named) > tag_order(newest):
            return ""
        return f"{FILE.name} names {named}, which is not a tag in this clone and is older than the newest release {newest}"
    for tag in dict.fromkeys((named, newest)):
        if (heads := tag_epochs(tag, db_dir)) != data["epochs"]:
            return f"{FILE.name} records {data['epochs']}, release {tag} ships {heads}"
    return ""


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(check() or 0)  # a message exits 1
    if sys.argv[1:] == ["--check-release"]:
        sys.exit(check_release() or 0)
    if len(sys.argv) != 2 or not sys.argv[1].startswith("v"):
        sys.exit("usage: python -m db.released_heads <tag, e.g. v1.2.0> | --check | --check-release")
    write(sys.argv[1])
