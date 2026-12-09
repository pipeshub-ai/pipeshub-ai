"""Loads the Acme Corp fixture: ``acme-corp.yaml`` plus ``acme-corp.d/*.yaml``,
and with ``volume=True`` also ``acme-corp.volume.d/*.yaml``.

The main file keeps the golden questions and every original record; the
extension files add people, organisations, groups, containers, threads and
records, merged in file-name order across both directories. A duplicate id or
a reference to something the fixture does not have fails loading, naming the
item, so a typo never becomes a record synced without its author.

The default is the small company a first install parses and embeds in
minutes. The volume slices (about 650 more records) are the knowledge-graph
test company, loaded only when asked for: every record costs a parse and an
embedding before search sees anything.

Imports nothing from the app beyond ``systems``: the knowledge-base harness
runs it as a plain script.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

try:
    from app.connectors.sources.demo.systems import (
        PERSON_FIELDS,
        SYSTEMS,
        holds_many,
        shape_of,
    )
except ImportError:  # run as a script by the harness, with this folder on the path
    from systems import PERSON_FIELDS, SYSTEMS, holds_many, shape_of  # type: ignore[no-redef]

FIXTURE_PATH = Path(__file__).parent / "fixture" / "acme-corp.yaml"
MERGED_LISTS = ("people", "organizations", "groups", "containers", "threads", "records")
_PERSON_KINDS = frozenset({"member", "external"})


# Emails of the sign-in personas of the default company, the ones the first-run script creates.
# The full test company adds sign-in personas of its own, which nothing creates.
FIRST_RUN_PERSONAS = "first_run_personas"


class FixtureError(ValueError):
    """The fixture is inconsistent; the message names the file or item."""


def extension_dirs(path: Path = FIXTURE_PATH, *, volume: bool = False) -> list[Path]:
    """The directories merged into *path*: its ``.d`` and, for the volume, its ``.volume.d``."""
    dirs = [path.with_suffix(".d")]
    if volume:
        dirs.append(path.with_suffix(".volume.d"))
    return dirs


def load_fixture(path: Path = FIXTURE_PATH, *, volume: bool = False) -> dict[str, Any]:
    """The main fixture with its extension directories merged in, validated."""
    fx = _read(path)
    for name in MERGED_LISTS:
        fx[name] = list(_section(fx, name, path.name))
    directories = extension_dirs(path, volume=volume)
    for directory in directories:
        # An absent directory reads as an empty one, and a company that silently lost its
        # extensions would sync fewer records and then delete what it had stored.
        if not directory.is_dir():
            raise FixtureError(f"{directory.name}: the extension directory is missing")
    extensions = [f for d in directories for f in d.glob("*.yaml")]
    names = [f.name for f in extensions]
    clashes = sorted({n for n in names if names.count(n) > 1})
    if clashes:
        # The merge order is the file name, so two files of one name have no order.
        raise FixtureError(f"{', '.join(clashes)}: one file name in two extension directories")
    volume_dir = path.with_suffix(".volume.d")
    loaded = [(extension, _read(extension)) for extension in sorted(extensions, key=lambda f: f.name)]
    # Who the first-run script creates is decided by the default company's files alone, whatever their order.
    default_people = [p for p in fx["people"] if p.get("login")]
    for extension, data in loaded:
        if extension.parent != volume_dir:
            default_people += [p for p in _section(data, "people", extension.name) if p.get("login")]
        _merge(fx, data, extension.name)
    fx[FIRST_RUN_PERSONAS] = [p["email"] for p in default_people]
    _add_group_members(fx)
    validate_fixture(fx)
    return fx


def _read(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise FixtureError(f"{path.name}: expected a mapping at the top level")
    return data


def _merge(fx: dict[str, Any], extra: Mapping[str, Any], source: str) -> None:
    unknown = sorted(set(extra) - set(MERGED_LISTS))
    if unknown:
        raise FixtureError(f"{source}: only {', '.join(MERGED_LISTS)} merge; found {', '.join(unknown)}")
    for name in MERGED_LISTS:
        fx[name].extend(_section(extra, name, source))


def _section(data: Mapping[str, Any], name: str, source: str) -> list[Any]:
    value = data.get(name)
    if value is None:
        return []
    if not isinstance(value, list):
        raise FixtureError(f"{source}: {name} must be a list, not {type(value).__name__}")
    return value


def restricted_group(item: Mapping[str, Any], container: Mapping[str, Any]) -> str | None:
    """The group a record (or a thread's messages) alone is readable by, or ``None`` when it
    is readable by whoever reads its container.

    The connector gives such a record no inherited access from the container, so the record's
    own group is its whole audience. Every reader of this rule (the sync, the loader's checks
    and the tests) asks here, so they cannot disagree about who inherits."""
    group = item.get("group")
    return group if group and group != container["group"] else None


def _add_group_members(fx: dict[str, Any]) -> None:
    """A group's ``members`` join it as if each listed the group themselves.

    The main file's people are frozen, so an extension's group names the
    existing people who belong to it here."""
    people = {p["id"]: p for p in fx["people"]}
    for group in fx["groups"]:
        for pid in group.get("members", []):
            if pid not in people:
                raise FixtureError(f"group {group['id']}: members names unknown {pid!r}")
            person = people[pid]
            if group["id"] not in person.get("groups", []):
                person["groups"] = [*person.get("groups", []), group["id"]]


def _instant(value: object) -> datetime:
    """A ``created`` value as an aware instant: YAML reads an unquoted one as a datetime, a quoted one as text."""
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def split_threads(fx: Mapping[str, Any]) -> tuple[list[dict], dict[str, list[dict]]]:
    """Records that stand alone, and each thread's messages oldest first.

    A thread is one record downstream, the way the Slack connector groups a
    burst of messages."""
    threads = {t["id"] for t in fx.get("threads", [])}
    singles: list[dict] = []
    by_thread: dict[str, list[dict]] = defaultdict(list)
    for rec in fx["records"]:
        if rec.get("thread") in threads:
            by_thread[rec["thread"]].append(rec)
        else:
            singles.append(rec)
    for messages in by_thread.values():
        messages.sort(key=lambda m: _instant(m["created"]))
    return singles, dict(by_thread)


def record_web_url(item: Mapping[str, Any], container: Mapping[str, Any]) -> str | None:
    """The address a record (or thread) carries: its own ``web_url``, else one
    under its container's, unique per record.

    Saved citations carry no external id, so a caller maps a citation back
    to its fixture record by this address."""
    if item.get("web_url"):
        return item["web_url"]
    base = container.get("web_url")
    return f"{base.rstrip('/')}/{item['id']}" if base else None


def validate_fixture(fx: Mapping[str, Any]) -> None:
    _check_unique(fx)
    ids = {name: {item["id"] for item in fx.get(name, [])} for name in MERGED_LISTS}
    orgs = {o["id"]: o for o in fx.get("organizations", [])}
    containers = {c["id"]: c for c in fx.get("containers", [])}
    for person in fx.get("people", []):
        _check_person(person, ids, orgs)
    for container in fx.get("containers", []):
        _check_container(container, ids, orgs)
    for thread in fx.get("threads", []):
        _check_required(f"thread {thread['id']}", "container", thread.get("container"), ids["containers"])
    for rec in fx.get("records", []):
        _check_record(rec, ids, containers)
    _check_threads(fx, containers)
    _check_links(fx)
    _check_restricted_parents(fx, containers)


def check_relation_types(fx: Mapping[str, Any], known: Collection[str]) -> None:
    """Fail on a relation type the graph has no name for, before a sync writes anything.

    The caller passes the names: this module imports nothing from the app."""
    for rec in fx.get("records", []):
        for rel in rec.get("relations", []):
            if rel.get("type") not in known:
                raise FixtureError(f"record {rec['id']}: unknown relation type {rel.get('type')!r}")


def _check_threads(fx: Mapping[str, Any], containers: Mapping[str, Mapping]) -> None:
    """A thread is synced as one record in its own channel with one permission, so each of its
    messages must be in that channel and readable by the same group."""
    threads = {t["id"]: t for t in fx.get("threads", [])}
    groups: dict[str, set[str]] = defaultdict(set)
    for rec in fx.get("records", []):
        tid = rec.get("thread")
        if tid not in threads:
            continue
        channel = threads[tid]["container"]
        if rec["container"] != channel:
            raise FixtureError(f"record {rec['id']}: thread {tid} is in {channel}, not {rec['container']}")
        groups[tid].add(rec.get("group") or containers[channel]["group"])
    for tid, readers in groups.items():
        if len(readers) > 1:
            raise FixtureError(f"thread {tid}: its messages are readable by different groups {sorted(readers)}")


def _check_restricted_parents(fx: Mapping[str, Any], containers: Mapping[str, Mapping]) -> None:
    """A record restricted to its own group takes nothing from its container, but a record filed
    under it inherits the parent's readers. A child that is not itself restricted would be
    readable by the parent's group as well as its container's, so it has to say who reads it."""
    singles, by_thread = split_threads(fx)
    threads = {t["id"]: t for t in fx.get("threads", [])}
    restricted = {r["id"] for r in singles if restricted_group(r, containers[r["container"]])}
    restricted |= {
        tid for tid, msgs in by_thread.items() if restricted_group(msgs[0], containers[threads[tid]["container"]])
    }
    for rec in fx.get("records", []):
        if rec.get("parent") in restricted and not restricted_group(rec, containers[rec["container"]]):
            raise FixtureError(
                f"record {rec['id']}: its parent {rec['parent']} is restricted to its own group, "
                "so it needs a group of its own that differs from its container's"
            )


def _check_links(fx: Mapping[str, Any]) -> None:
    """Relations and parents point at what a sync stores: a record outside a thread, or a thread."""
    singles, by_thread = split_threads(fx)
    stored = {r["id"] for r in singles} | set(by_thread)
    for rec in fx.get("records", []):
        owner = f"record {rec['id']}"
        targets = [("relations", rel.get("to")) for rel in rec.get("relations", [])]
        if rec.get("parent") is not None:
            targets.append(("parent", rec["parent"]))
        for field, target in targets:
            if target not in stored:
                raise FixtureError(f"{owner}: {field} names {target!r}, which a sync does not store")


def _check_required(owner: str, field: str, value: Any, known: set[str]) -> None:  # noqa: ANN401
    if value is None:
        raise FixtureError(f"{owner}: {field} is required")
    _check_refs(owner, field, [value], known)


def _check_unique(fx: Mapping[str, Any]) -> None:
    for name in MERGED_LISTS:
        _first_duplicate(name, (item["id"] for item in fx.get(name, [])))
    # A thread is stored under its own id, next to the records.
    _first_duplicate("records", (item["id"] for name in ("records", "threads") for item in fx.get(name, [])))


def _first_duplicate(name: str, values: Iterable[str]) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise FixtureError(f"duplicate {name} id {value!r}")
        seen.add(value)


def _check_refs(owner: str, field: str, values: Iterable[Any], known: set[str]) -> None:
    for value in values:
        if value is not None and value not in known:
            raise FixtureError(f"{owner}: {field} names unknown {value!r}")


def _check_person(person: Mapping, ids: Mapping[str, set[str]], orgs: Mapping[str, Mapping]) -> None:
    owner = f"person {person['id']}"
    _check_refs(owner, "groups", person.get("groups", []), ids["groups"])
    kind = person.get("kind", "member")
    if kind not in _PERSON_KINDS:
        raise FixtureError(f"{owner}: kind must be one of {sorted(_PERSON_KINDS)}, not {kind!r}")
    if kind == "member":
        if person.get("company"):
            raise FixtureError(f"{owner}: company is for external people only")
        return
    company = person.get("company")
    _check_refs(owner, "company", [company], ids["organizations"])
    if not company:
        raise FixtureError(f"{owner}: an external person needs a company")
    domain = orgs[company].get("domain")
    if domain and not str(person.get("email", "")).lower().endswith("@" + domain.lower()):
        raise FixtureError(f"{owner}: an external person's address must be on {domain}")


def _check_container(container: Mapping, ids: Mapping[str, set[str]], orgs: Mapping[str, Mapping]) -> None:
    owner = f"container {container['id']}"
    spec = SYSTEMS.get(container.get("system"))
    if spec is None:
        raise FixtureError(f"{owner}: unknown system {container.get('system')!r}")
    if container.get("kind") not in spec.kinds:
        raise FixtureError(f"{owner}: a {container['system']} container is a {'/'.join(sorted(spec.kinds))}")
    _check_required(owner, "group", container.get("group"), ids["groups"])
    _check_refs(owner, "owner", [container.get("owner")], ids["people"])
    _check_refs(owner, "organization", [container.get("organization")], ids["organizations"])
    if container["system"] == "SALESFORCE" and not orgs.get(container.get("organization"), {}).get("crm"):
        raise FixtureError(f"{owner}: a Salesforce account names an organization with crm: true")


def _check_record(rec: Mapping, ids: Mapping[str, set[str]], containers: Mapping[str, Mapping]) -> None:
    owner = f"record {rec['id']}"
    _check_required(owner, "container", rec.get("container"), ids["containers"])
    _check_refs(owner, "group", [rec.get("group")], ids["groups"])
    _check_refs(owner, "thread", [rec.get("thread")], ids["threads"])
    _check_refs(owner, "parent", [rec.get("parent")], ids["records"] | ids["threads"])
    _check_refs(owner, "mentions_orgs", rec.get("mentions_orgs", []), ids["organizations"])
    named = sorted(PERSON_FIELDS & set(rec))
    for field in named:
        value = rec[field]
        if isinstance(value, list) != holds_many(field):
            shape = "a list of person ids" if holds_many(field) else "one person id"
            raise FixtureError(f"{owner}: {field} holds {shape}, not {value!r}")
        _check_refs(owner, field, value if isinstance(value, list) else [value], ids["people"])
    system = containers[rec["container"]]["system"]
    shape = shape_of(system, rec.get("type", ""))
    if shape is None:
        raise FixtureError(f"{owner}: the {system} connector emits no {rec.get('type')} records")
    extra = sorted(set(named) - shape.fields)
    if extra:
        raise FixtureError(
            f"{owner}: the {system} connector names no {', '.join(extra)} on a {rec['type']}"
        )
