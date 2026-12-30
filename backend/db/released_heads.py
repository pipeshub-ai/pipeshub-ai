"""Record the tree's migration heads as a release's in ``released_heads.json`` (README.md, Released heads).

    python -m db.released_heads v1.2.0          # from backend/, on the commit to be tagged
    python -m db.released_heads --check         # exit 1 when the file's epochs are not the tree's heads
    python -m db.released_heads --check-release # exit 1 when they are not the heads of the release the file names and of the newest release tag,
                                                # or ``edited`` is not the revisions changed since the named release
    python -m db.released_heads --newest-tag    # the newest release tag of the names on stdin
    python -m db.released_heads --from-tag v1.3.1  # on main after a release cut elsewhere (a hotfix): record that tag's heads
"""
import ast
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

from db import epoch_lint, locations

FILE = locations.DB_DIR / "released_heads.json"
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")
_REVISION_FILE = re.compile(r"\d{4}_[^/]*\.(?:py|sql)")


def tree_epochs(db_dir: Path = locations.DB_DIR) -> dict[str, int]:
    heads, _ = epoch_lint.expected_heads(locations.version_locations(db_dir / "versions"))
    return {branch: epoch for branch, (epoch, _) in sorted(heads.items())}


def write(release: str, db_dir: Path = locations.DB_DIR, path: Path | None = None) -> None:
    """``edited`` is what changed since the release's newest candidate, if one is tagged in this clone: the release ships those revisions
    as they are now, but installs of the candidate ran the old ones. Without a candidate it is empty."""
    candidate = newest_tag(_git(db_dir, "tag", "--list", f"{release}-*").decode().split())
    edited = tag_release(candidate, db_dir)[1] if candidate else ()
    (path or db_dir / FILE.name).write_text(json.dumps({"release": release, "epochs": tree_epochs(db_dir), "edited": sorted(edited)}, indent=2) + "\n")


def write_from_tag(tag: str, db_dir: Path = locations.DB_DIR) -> None:
    """Record a release tagged on another branch (a hotfix) in this checkout's file, from the tag's own tree: its heads, and as
    ``edited`` the revisions it shipped that this checkout has changed. ``write`` would record this tree's heads instead."""
    heads, edited = tag_release(tag, db_dir)
    (db_dir / FILE.name).write_text(json.dumps({"release": tag, "epochs": heads, "edited": sorted(edited)}, indent=2) + "\n")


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


def newest_tag(names: list[str]) -> str | None:
    return max((t for t in names if _TAG.fullmatch(t)), key=tag_order, default=None)


def _git(db_dir: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(db_dir), *args], check=True, capture_output=True).stdout


def _ls(top: Path, *args: str) -> list[str]:
    return [n for n in _git(top, "ls-tree", "--name-only", *args).decode().split("\n") if n]


def _tag_locations(top: Path, tag: str, db: PurePosixPath) -> list[str]:
    """The version locations of ``tag``'s own tree, relative to ``top``, as ``locations.version_locations`` finds them in a checkout of it:
    the directories under ``versions/`` and the ``EXTRA_MIGRATION_LOCATIONS`` of its ``app/edition.py``, read as a literal (never run)."""
    backend = db.parent
    core = [f"{db}/versions/{n}" for n in _ls(top, "-d", f"{tag}:{db}/versions") if not n.startswith("__")]
    edition = f"{backend}/python/app/edition.py"
    if not _ls(top, tag, "--", edition):
        return core
    values = [n.value for n in ast.parse(_git(top, "show", f"{tag}:{edition}")).body
              if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None
              and "EXTRA_MIGRATION_LOCATIONS" in [t.id for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)]]
    try:
        extra = ast.literal_eval(values[-1]) if values else []
    except ValueError:
        raise ValueError(f"{tag}:{edition}: EXTRA_MIGRATION_LOCATIONS must be a literal list to read its migration locations") from None
    dirs = [f"{backend}/{loc.removeprefix('backend/')}" for loc in extra]
    return core + (_ls(top, "-d", tag, "--", *dirs) if dirs else [])


def tag_release(tag: str, db_dir: Path = locations.DB_DIR) -> tuple[dict[str, int], set[str]]:
    """What the tree of ``tag`` ships, read from git (the tag's commit must be fetched): each branch's head, and the revisions whose ``.py``
    or ``.sql`` in this checkout differs from the tag's copy or is gone (a branch directory's name is its branch, ``NNNN_`` its epoch)."""
    top = Path(_git(db_dir, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    dirs = _tag_locations(top, tag, PurePosixPath(db_dir.resolve().relative_to(top).as_posix()))
    edited = set()
    with tempfile.TemporaryDirectory() as tmp:
        for d in dirs:   # the heads read only each branch's top-level revision files; a tree entry name holds no '/'
            (out := Path(tmp, d)).mkdir(parents=True)
            shipped = [name for name in _ls(top, f"{tag}:{d}") if _REVISION_FILE.fullmatch(name)]
            for name in shipped:
                (out / name).write_bytes(blob := _git(top, "show", f"{tag}:{d}/{name}"))
                if not (mine := top / d / name).is_file() or mine.read_bytes() != blob:
                    edited.add(f"{PurePosixPath(d).name}_{name[:4]}")
            epochs = {name[:4] for name in shipped}   # a file added beside a shipped revision (its .sql) edits it; a new epoch is a new revision
            mine = [p.name for p in (top / d).iterdir() if _REVISION_FILE.fullmatch(p.name)] if (top / d).is_dir() else []
            edited |= {f"{PurePosixPath(d).name}_{name[:4]}" for name in set(mine) - set(shipped) if name[:4] in epochs}
        heads, _ = epoch_lint.expected_heads([Path(tmp, d) for d in dirs])
    return {branch: epoch for branch, (epoch, _) in sorted(heads.items())}, edited


def _listed_at(tag: str, release: str, db_dir: Path) -> set[str]:
    """The ``edited`` of ``tag``'s own copy of the file, if it names ``release``: changed since an earlier candidate, and shipped so by ``tag``."""
    if not _ls(db_dir, tag, "--", FILE.name):
        return set()
    data = json.loads(_git(db_dir, "show", f"{tag}:./{FILE.name}"))
    return set(data.get("edited", ())) if data["release"] == release else set()


def check_release(db_dir: Path = locations.DB_DIR) -> str:
    """The mismatch, or "" when the file's epochs are the heads of the release it names and of the newest release tag in this clone, and
    ``edited`` lists the revisions the named release shipped that differ from its copy (the lints read those again), and no other but what it
    listed when that release was tagged. A file written for a release newer than every tag passes, once ``edited`` agrees with that release's
    newest candidate, if one is tagged: it is not tagged yet, and the release workflow's ``--check`` holds the tagged tree."""
    data = json.loads((db_dir / FILE.name).read_text())
    named = data["release"]
    if not _TAG.fullmatch(named):
        return f"{FILE.name} names {named!r}, not a release tag"
    listed = set(data["edited"])
    tags = _git(db_dir, "tag", "--list", "v*").decode().split()
    if not (newest := newest_tag(tags)):
        return "no release tag in this clone: fetch the newest and the one the file names (git fetch --depth=1 origin tag <tag>)"
    if named not in tags:
        if tag_order(named) > tag_order(newest):
            # Prepared once for the release: what its newest candidate shipped is held to the same rule.
            if newest.split("-", 1)[0] == named and not (edited := tag_release(newest, db_dir)[1]) <= listed <= edited | _listed_at(newest, named, db_dir):
                return (f"{FILE.name} lists {sorted(data['edited'])} as edited; the revisions {newest} shipped that differ from its copy are "
                        f"{sorted(edited)} (if the change is meant: python -m db.released_heads {named})")
            return ""
        return f"{FILE.name} names {named}, which is not a tag in this clone and is older than the newest release {newest}"
    for tag in dict.fromkeys((named, newest)):
        heads, edited = tag_release(tag, db_dir)
        if heads != data["epochs"]:
            return (f"{FILE.name} records {data['epochs']}, release {tag} ships {heads}"
                    + (f" (a release cut on another branch: python -m db.released_heads --from-tag {tag})" if tag != named else ""))
        if tag == named and not edited <= listed <= edited | _listed_at(named, named, db_dir):
            return (f"{FILE.name} lists {sorted(data['edited'])} as edited since {named}; the revisions {named} shipped that differ from its "
                    f"copy are {sorted(edited)}")
    return ""


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(check() or 0)  # a message exits 1
    if sys.argv[1:] == ["--check-release"]:
        sys.exit(check_release() or 0)
    if sys.argv[1:] == ["--newest-tag"]:
        sys.stdout.write((newest_tag(sys.stdin.read().split()) or "") + "\n")
        sys.exit(0)
    if len(sys.argv) == 3 and sys.argv[1] == "--from-tag" and _TAG.fullmatch(sys.argv[2]):
        write_from_tag(sys.argv[2])
        sys.exit(0)
    if len(sys.argv) != 2 or not sys.argv[1].startswith("v"):
        sys.exit("usage: python -m db.released_heads <tag, e.g. v1.2.0> | --from-tag <tag> | --check | --check-release | --newest-tag")
    write(sys.argv[1])
