"""Write pin and include entries in their stored form: ``owner/repo#<id>...``, with a pin's ``~ref`` qualified.

Run when an admin saves sync filters (the connector is stopped, so its data source is built on demand). Each entry's
repository is looked up by name, the typed ``#<id>`` is never trusted (an id that does not match the name is refused),
and a commit pin's containing ref is resolved under ``heads/`` and ``tags/`` of THIS repository: stored qualified, refused
when it is both or neither. A commit pin with no ref gets the repository's default branch, stored qualified.

A connector whose source is not GitHub's offers ``connector.entry_lookup`` (``nested``, ``get_repo(owner, name)`` and
``get_git_ref(owner, name, "heads/x")``, both answering like the GitHub data source: ``success``, ``data``, ``status_code``).
"""

from __future__ import annotations

from typing import Any

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.registry.code_repo_entries import (
    EntryError,
    PinEntry,
    canonical_include,
    canonical_pin,
    entry_texts,
    is_sha40,
    parse_include_entry,
    parse_pin_entry,
)
from app.connectors.core.registry.filters import SyncFilterKey


class CanonicalisationError(ValueError):
    """An entry names a repository, branch or tag that does not exist (or an id that does not match); the message names it."""


def _entry_list(values: dict[str, Any], key: SyncFilterKey) -> list[str]:
    entry = values.get(key.value)
    raw = entry.get("value") if isinstance(entry, dict) else None
    return entry_texts(raw)


def needs_canonicalisation(values: dict[str, Any], stored: dict[str, Any] | None = None) -> bool:
    """Whether the save adds or changes a pin or include entry (so its repository, id and ref must be looked up).

    An entry already stored was written by this code on an earlier save and is left alone. Any other entry is checked, even
    one that arrives with ``#<id>`` and a qualified ref: a client can type those, and a typed id is never trusted.
    """
    kept = set(_entry_list(stored or {}, SyncFilterKey.PINNED_REVISIONS) + _entry_list(stored or {}, SyncFilterKey.INCLUDE_PATHS))
    return any(text not in kept for text in _entry_list(values, SyncFilterKey.PINNED_REVISIONS) + _entry_list(values, SyncFilterKey.INCLUDE_PATHS))


def _refuse_duplicate_pins(pins: list[str], *, nested: bool = False) -> None:
    """One pin per repository, judged on the canonical list: two typed names can be one repository (a rename redirects)."""
    seen: dict[int, str] = {}
    for text in pins:
        try:
            entry = parse_pin_entry(text, nested=nested)
        except EntryError:
            continue
        if entry.repo_id is None:
            continue
        if entry.repo_id in seen:
            raise CanonicalisationError(
                f"{text!r}: repository {entry.full_name} (#{entry.repo_id}) already has the pin {seen[entry.repo_id]!r}; one pin per repository"
            )
        seen[entry.repo_id] = text


async def canonicalise_entries(values: dict[str, Any], connector: Any, stored: dict[str, Any] | None = None) -> None:  # noqa: ANN401 - the connector (runtime, data_source)
    """Rewrite the pin and include lists of ``values`` in place; entries already ``stored`` are kept as they are.

    Raises ``CanonicalisationError`` naming the first bad entry."""
    kept = set(_entry_list(stored or {}, SyncFilterKey.PINNED_REVISIONS) + _entry_list(stored or {}, SyncFilterKey.INCLUDE_PATHS))
    repos: dict[str, Any] = {}
    lookup = getattr(connector, "entry_lookup", None)
    if not isinstance(getattr(lookup, "nested", None), bool):
        lookup = None  # no lookup of its own (or a test double): GitHub's data source answers
    nested = bool(lookup is not None and lookup.nested)

    async def get_repo(owner: str, name: str) -> Any:  # noqa: ANN401
        if lookup is not None:
            return await lookup.get_repo(owner, name)
        return await connector.runtime.ds_call(connector.data_source.get_repo, owner, name)

    async def get_ref(owner: str, name: str, path: str) -> Any:  # noqa: ANN401
        if lookup is not None:
            return await lookup.get_git_ref(owner, name, path)
        return await connector.runtime.ds_call(connector.data_source.get_git_ref, owner, name, path)

    async def repo_of(owner: str, name: str, typed_id: int | None, text: str) -> Any:  # noqa: ANN401
        key = f"{owner}/{name}".casefold()
        if key not in repos:
            res = await get_repo(owner, name)
            if not res.success or not res.data:
                status = getattr(res, "status_code", None)
                if status != HttpStatusCode.NOT_FOUND.value:
                    # Only a 404 says the repository is not there; a rate limit or a server error says nothing.
                    raise CanonicalisationError(f"{text!r}: could not look up repository {owner}/{name} (status {status}); try again")
                raise CanonicalisationError(f"{text!r}: repository {owner}/{name} was not found or is not readable with this connection")
            repos[key] = res.data
        repo = repos[key]
        if typed_id is not None and int(repo.id) != typed_id:
            raise CanonicalisationError(f"{text!r}: #{typed_id} is not the id of {owner}/{name} (it is #{repo.id}); remove the `#id`, it is added for you")
        return repo

    async def ref_exists(owner: str, name: str, path: str, text: str) -> bool:
        """Whether ``refs/<path>`` exists. Only a 404 is absence: a rate limit or a server error says nothing, and is never read as "no such ref"."""
        res = await get_ref(owner, name, path)
        if res.success and res.data:
            return True
        status = getattr(res, "status_code", None)
        if status == HttpStatusCode.NOT_FOUND.value:
            return False
        raise CanonicalisationError(f"{text!r}: could not look up refs/{path} in {owner}/{name} (status {status}); try again")

    async def qualified(repo: Any, typed: str, text: str) -> str:  # noqa: ANN401
        owner, name = repo.owner.login, repo.name
        if typed.startswith("refs/"):
            if not await ref_exists(owner, name, typed[len("refs/"):], text):
                raise CanonicalisationError(f"{text!r}: {typed} does not exist in {owner}/{name}")
            return typed
        # Both lookups are made before either answer is used: one failed read must not decide the other's ambiguity check.
        in_heads = await ref_exists(owner, name, f"heads/{typed}", text)
        in_tags = await ref_exists(owner, name, f"tags/{typed}", text)
        if in_heads and in_tags:
            raise CanonicalisationError(f"{text!r}: {typed!r} is both a branch and a tag; write refs/heads/{typed} or refs/tags/{typed}")
        if not in_heads and not in_tags:
            raise CanonicalisationError(f"{text!r}: {typed!r} is not a branch or tag of {owner}/{name}")
        return f"refs/{'heads' if in_heads else 'tags'}/{typed}"

    new_pins: list[str] = []
    for text in _entry_list(values, SyncFilterKey.PINNED_REVISIONS):
        if text in kept:
            new_pins.append(text)
            continue
        try:
            pin = parse_pin_entry(text, nested=nested)
        except EntryError as why:
            raise CanonicalisationError(str(why)) from why
        repo = await repo_of(pin.owner, pin.name, pin.repo_id, text)
        ref = pin.ref
        if is_sha40(pin.revision):
            if ref is None:
                if not repo.default_branch:
                    raise CanonicalisationError(f"{text!r}: {repo.full_name} has no default branch; add `~<branch>`")
                # Stored with no ref: the default branch is read at run time, so renaming it (master to main) does not break a commit that is
                # still on it. The proof is kept per resolved ref, so a rename costs one new compare.
            else:
                ref = await qualified(repo, ref, text)
        new_pins.append(canonical_pin(PinEntry(repo.owner.login, repo.name, int(repo.id), pin.revision, ref)))
    _refuse_duplicate_pins(new_pins, nested=nested)
    new_includes: list[str] = []
    for text in _entry_list(values, SyncFilterKey.INCLUDE_PATHS):
        if text in kept:
            new_includes.append(text)
            continue
        try:
            inc = parse_include_entry(text, nested=nested)
        except EntryError as why:
            raise CanonicalisationError(str(why)) from why
        repo = await repo_of(inc.owner, inc.name, inc.repo_id, text)
        new_includes.append(canonical_include(type(inc)(repo.owner.login, repo.name, int(repo.id), inc.spec)))
    for key, rewritten in ((SyncFilterKey.PINNED_REVISIONS, new_pins), (SyncFilterKey.INCLUDE_PATHS, new_includes)):
        if key.value in values and isinstance(values[key.value], dict):
            values[key.value] = {**values[key.value], "value": rewritten}
