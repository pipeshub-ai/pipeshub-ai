"""The domain-pack contract: how a domain layer extends the record foundation
without changing it. See ``docs/domain-packs.md``.

Pack authors import from ``app.modules.record_index.pack_api`` only; that
module's ``__all__`` is the public surface the stability promise covers.
``PackRegistry``, ``load_packs`` and ``pack_registry`` here are the core's side
of the contract.

A pack contributes:

1. **Attributes** for the catalog (``DomainPack.attributes``), scoped ``*``
   when they apply across sources (``pack_attribute`` builds one);
2. **Kinds**: what counts as one of the pack's kinds of thing in each source of
   an org (``DomainPack.kinds``);
3. **Relationship resolvers**: named relations the pack computes over a
   read-only ``GraphView`` that shows only what the asker may read;
4. optionally, **aliases**: other names for core fields (``field_aliases``) and
   record types (``record_type_aliases``). The core's own names always win, and
   an alias two packs claim is used by neither, so neither an upgrade that adds a
   core alias nor a second pack installed later can take a pack down.

The contract is versioned (``DOMAIN_PACK_CONTRACT_VERSION``, major.minor): a
minor version only adds, a major version may break. Which majors load is the
fixed table ``SUPPORTED_CONTRACT_MAJORS``, changed only by a release and never by
a date: an installation that does not upgrade never loses a pack.
"""

from __future__ import annotations

import importlib
import logging
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, override, runtime_checkable

from app.models.entities import RecordType
from app.modules.attributes import keys
from app.modules.attributes.contracts import (
    MajorStatus,
    check_contract,
    is_deprecated,
    major_of,
    version_of,
)
from app.modules.attributes.core_keys import CORE_KEYS, is_core_key
from app.modules.record_index.catalog import (
    ANY_SOURCE,
    AttributeDefinition,
    AttributeType,
    Visibility,
    attribute_key,
)
from app.modules.retrieval import record_fields
from app.utils.error_class import error_text
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

logger = logging.getLogger(__name__)

#: Major.minor. A minor bump only adds optional members; a major bump may break packs written for an older major.
#: 1.1 adds: the definition's keyword-only fields and types, ``pack_attribute(namespaced=True)`` keys
#: ``*/<pack>.<field_id>``, and the core's consumer of ``resolvers()`` (``relations.resolve_relation``).
DOMAIN_PACK_CONTRACT_VERSION = "1.1"
#: Names a pack targeting 1.1 or later may not take, each also counted as owning its ``*/<name>.`` namespace. The
#: ontology registry's keys carry origin ``pack:core``, but that origin is a label, never proof: a 1.0 pack may still be
#: named ``core``. Whether a definition is canonical is decided by its key (``is_core_key``).
RESERVED_PACK_NAMES = frozenset({"core"})
#: The majors this release loads. A deprecated major still loads, with one warning per pack; a major leaves the table
#: only in a release made 12 months or more after the next major shipped (docs/domain-packs.md, "Stability").
SUPPORTED_CONTRACT_MAJORS: Mapping[str, MajorStatus] = MappingProxyType({"1": "current"})

_NAME = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_FIELD_ALIAS = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_RECORD_TYPE_ALIAS = re.compile(r"^[A-Z][A-Z0-9_]{0,62}$")
#: The org and connector the contract check asks ``kinds`` about; any answer, including none, is fine.
_PROBE = ("contract-check", "CONTRACT_CHECK", "contract-check")
FIELD_ALIASES_MEMBER = "field_aliases"
RECORD_TYPE_ALIASES_MEMBER = "record_type_aliases"


class IncompatiblePack(ValueError):
    """The pack does not meet the contract; the message lists every reason."""


class KindRule:
    """One way a source holds a pack's kind: records of these record types or item types, or
    containers (record groups) of these group types. Empty sets match nothing."""

    __slots__ = ("group_types", "item_types", "kind", "record_types")

    def __init__(self, kind: str, *, record_types: Iterable[str] = (), item_types: Iterable[str] = (),
                 group_types: Iterable[str] = ()) -> None:
        super().__init__()
        self.kind = kind
        self.record_types = frozenset(record_types)
        self.item_types = frozenset(item_types)
        self.group_types = frozenset(group_types)

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, KindRule) and (self.kind, self.record_types, self.item_types, self.group_types) == (
            other.kind, other.record_types, other.item_types, other.group_types)

    @override
    def __hash__(self) -> int:
        return hash((self.kind, self.record_types, self.item_types, self.group_types))

    @override
    def __repr__(self) -> str:
        return (f"KindRule({self.kind!r}, record_types={sorted(self.record_types)}, "
                f"item_types={sorted(self.item_types)}, group_types={sorted(self.group_types)})")


@runtime_checkable
class GraphView(Protocol):
    """A read-only view of the graph for one asker in one org. Every id it returns is a record the asker
    may read, and it never walks through a record they may not: a pack cannot reach what the asker cannot."""

    async def linked(self, record_ids: Sequence[str], relations: Sequence[str] = ()) -> Mapping[str, frozenset[str]]:
        """Records linked to each of ``record_ids`` in either direction; ``relations`` (link types) narrows them."""
        ...

    async def children(self, record_ids: Sequence[str]) -> Mapping[str, frozenset[str]]:
        """The direct children of each of ``record_ids`` in the record hierarchy."""
        ...


@runtime_checkable
class RelationshipResolver(Protocol):
    """Resolves record ids to the record ids they relate to, reading only through ``graph``."""

    async def resolve(self, record_ids: Sequence[str], graph: GraphView) -> set[str]: ...


@runtime_checkable
class DomainPack(Protocol):
    """The members every pack has. Two more are optional: ``field_aliases() -> Mapping[str, str]`` (other names
    for core fields, lower_snake_case) and ``record_type_aliases() -> Mapping[str, str]`` (other names for core
    record types, UPPER_SNAKE_CASE); each maps an alias to a core name."""

    name: str
    contract_version: str

    def attributes(self, org_id: str) -> Iterable[AttributeDefinition]: ...

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> Sequence[KindRule]: ...

    def resolvers(self) -> Mapping[str, RelationshipResolver]: ...


def pack_attribute(pack: str, field_id: str, label: str, attr_type: AttributeType, *, description: str = "",
                   aliases: Sequence[str] = (), visibility: Visibility = Visibility.RECORD,
                   namespaced: bool = False) -> AttributeDefinition:
    """An attribute a pack defines across sources, origin ``pack:<pack>``. Key ``*/<pack>.<field_id>`` when
    ``namespaced`` (1.1; no core key or other pack's key can collide with it), else the 1.0 key ``*/<field_id>``."""
    key = keys.pack_key(pack, field_id) if namespaced else attribute_key(ANY_SOURCE, field_id)
    return AttributeDefinition(key=key, label=label, type=attr_type, connector_name="",
                               connector_id=ANY_SOURCE, origin=f"pack:{pack}", description=description,
                               aliases=tuple(aliases), visibility=visibility)


def _major(pack: object) -> str | None:
    return major_of(getattr(pack, "contract_version", ""))


def _version_problems(pack: object, supported: Mapping[str, MajorStatus]) -> list[str]:
    return check_contract("domain_pack", str(getattr(pack, "contract_version", "")), supported,
                          serves=DOMAIN_PACK_CONTRACT_VERSION)


def _targets_1_0(pack: object) -> bool:
    """A pack written for 1.0 keeps 1.0's key rules: ``*/<field_id>`` with any field id, dots included."""
    return version_of(getattr(pack, "contract_version", "")) == (1, 0)


def _namespace_problem(key: str, pack: str) -> str | None:
    """Why a 1.1 pack's ``*`` key breaks the key rules; None when it keeps them. A key without the pack's own prefix is
    a 1.0-style key and stays legal in every 1.x, a dotted one included: a pack that names the contract by
    ``DOMAIN_PACK_CONTRACT_VERSION`` moved to 1.1 unchanged, and the registry already keeps a registered pack's
    namespace for that pack (``PackRegistry.attributes``)."""
    try:
        parsed = keys.parse_key(key)
    except keys.InvalidKey:
        return f"attribute {key} does not follow the key grammar"
    if len(parsed.parts) != 1:
        return f"attribute {key} has several parts; a pack key is one '{pack}.<field_id>' part"
    return None


def bare_keys(attributes: Iterable[object], pack: str) -> int:
    """How many of a pack's attributes use a 1.0 key without the pack's namespace."""
    prefix = f"{ANY_SOURCE}/{pack}{keys.PACK_SEPARATOR}"
    return sum(1 for a in attributes if isinstance(a, AttributeDefinition) and not a.key.startswith(prefix))


def _attribute_problems(pack: DomainPack) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    try:
        # A pack is someone else's code: what it returns is checked, not trusted to match its annotations.
        attributes: list[object] = list(pack.attributes(_PROBE[0]))
    except Exception as exc:
        return [f"attributes() raised {type(exc).__name__}: {exc}"]
    for a in attributes:
        if not isinstance(a, AttributeDefinition):
            problems.append(f"attributes() returned {type(a).__name__}, not AttributeDefinition")
            continue
        if a.connector_id != ANY_SOURCE:
            problems.append(f"attribute {a.key} is scoped to {a.connector_id!r}; a pack's attributes are scoped '*'")
        if a.origin != f"pack:{pack.name}":
            problems.append(f"attribute {a.key} has origin {a.origin!r}, not 'pack:{pack.name}'")
        if not _targets_1_0(pack) and (problem := _namespace_problem(a.key, pack.name)) is not None:
            problems.append(problem)
        if a.key in seen:
            problems.append(f"attribute {a.key} is defined twice")
        seen.add(a.key)
    return problems


def _kind_problems(pack: DomainPack) -> list[str]:
    try:
        rules: list[object] = list(pack.kinds(*_PROBE))
    except Exception as exc:
        return [f"kinds(org_id, connector_name, connector_id) raised {type(exc).__name__}: {exc}"]
    return [f"kinds() returned {type(r).__name__}, not KindRule" for r in rules if not isinstance(r, KindRule)]


def _resolver_problems(pack: DomainPack) -> list[str]:
    try:
        relations: dict[object, object] = dict(pack.resolvers())
    except Exception as exc:
        return [f"resolvers() raised {type(exc).__name__}: {exc}"]
    problems: list[str] = []
    for relation, resolver in relations.items():
        if not isinstance(relation, str) or not relation.startswith(f"{pack.name}."):
            problems.append(f"relation {relation!r} is not named '{pack.name}.<relation>'")
        if not isinstance(resolver, RelationshipResolver):
            problems.append(f"relation {relation!r} is not a RelationshipResolver")
    return problems


def core_field_names() -> frozenset[str]:
    return frozenset(record_fields.FIELDS)


def core_record_types() -> frozenset[str]:
    return frozenset(t.value for t in RecordType)


def _declared_aliases(pack: object, member: str) -> Mapping[object, object] | None:
    """What a pack's optional alias member returns; None when the pack does not define it."""
    method = getattr(pack, member, None)
    if method is None:
        return None
    if not callable(method):
        raise TypeError(f"{member} is not a method")
    declared = method()
    if not isinstance(declared, Mapping):
        raise TypeError(f"{member}() returned {type(declared).__name__}, not a mapping")
    return declared


def _alias_problems(pack: object, member: str, shape: re.Pattern[str], targets: Collection[str], noun: str) -> list[str]:
    try:
        declared = _declared_aliases(pack, member)
    except Exception as exc:
        return [f"{member}() failed: {type(exc).__name__}: {exc}"]
    case = "lower_snake_case" if shape is _FIELD_ALIAS else "UPPER_SNAKE_CASE"
    problems: list[str] = []
    for alias, target in (declared or {}).items():
        if not isinstance(alias, str) or not shape.match(alias):
            problems.append(f"{member}() alias {alias!r} is not {case}")
        elif target not in targets:
            problems.append(f"{member}() maps {alias!r} to {target!r}, which is not a core {noun}")
    return problems


def check_pack(pack: object, *, supported_majors: Mapping[str, MajorStatus] = SUPPORTED_CONTRACT_MAJORS) -> list[str]:
    """Every way ``pack`` breaks the contract; empty when it meets it. Run it in a pack's own tests."""
    if not isinstance(pack, DomainPack):
        return ["does not implement DomainPack (name, contract_version, attributes, kinds, resolvers)"]
    problems = _version_problems(pack, supported_majors)
    if not _NAME.match(str(pack.name)):
        problems.append(f"name {pack.name!r} is not lower_snake_case of 2 to 63 characters")
    elif pack.name in RESERVED_PACK_NAMES and not _targets_1_0(pack):
        # Reserved in 1.1; a pack written for 1.0, when the name was free, keeps loading on every 1.x.
        problems.append(f"name {pack.name!r} is reserved")
    problems += _attribute_problems(pack)
    problems += _kind_problems(pack)
    problems += _resolver_problems(pack)
    problems += _alias_problems(pack, FIELD_ALIASES_MEMBER, _FIELD_ALIAS, core_field_names(), "field")
    problems += _alias_problems(pack, RECORD_TYPE_ALIASES_MEMBER, _RECORD_TYPE_ALIAS, core_record_types(), "record type")
    return problems


class PackRegistry:
    """The packs in force, by name. Names and relation names are unique.

    A pack is someone else's code, so a pack that raises while answering is logged and contributes nothing to that
    answer; the other packs still do."""

    def __init__(self, *, supported_majors: Mapping[str, MajorStatus] = SUPPORTED_CONTRACT_MAJORS) -> None:
        super().__init__()
        self._supported = supported_majors
        self._packs: dict[str, DomainPack] = {}
        self._warned: set[tuple[str, ...]] = set()

    def register(self, pack: DomainPack) -> None:
        problems = check_pack(pack, supported_majors=self._supported)
        if not problems and pack.name in self._packs:
            problems.append(f"a pack named {pack.name!r} is already registered")
        if problems:
            raise IncompatiblePack(f"pack {getattr(pack, 'name', pack)!r}: " + "; ".join(problems))
        self._packs[pack.name] = pack
        try:
            bare = bare_keys(pack.attributes(_PROBE[0]), pack.name)
        except Exception:  # check_pack has just called it; a pack that now raises is handled where it answers
            bare = 0
        if bare:
            # DEBUG, as the registration line: the keys still load on every 1.x, and a supported pack loads silently.
            log_event(logger, "domain_pack.bare_keys_deprecated", level=logging.DEBUG, pack=pack.name, keys=bare)
        major = _major(pack) or "0"
        if is_deprecated(pack.contract_version, self._supported):
            logger.warning("domain pack %s targets contract %s, deprecated; support ends 12 months after contract "
                           "%d.0 shipped, see docs/domain-packs.md", pack.name, pack.contract_version, int(major) + 1)
        logger.debug("domain pack registered: %s (contract %s)", pack.name, pack.contract_version)

    def packs(self) -> list[DomainPack]:
        return list(self._packs.values())

    def _each(self, member: str, call: Callable[[DomainPack], Iterable[object]]) -> list[object]:
        out: list[object] = []
        for p in self._packs.values():
            try:
                out.extend(call(p))
            except Exception as exc:
                logger.error("domain pack %s: %s() failed (%s); it contributes nothing to this answer",
                             p.name, member, type(exc).__name__)
        return out

    def attributes(self, org_id: str) -> list[AttributeDefinition]:
        out: list[AttributeDefinition] = []
        core_added: set[str] = set()
        for a in self._each("attributes", lambda p: p.attributes(org_id)):
            if not isinstance(a, AttributeDefinition) or a.connector_id != ANY_SOURCE:
                continue
            if is_core_key(a.key):
                # A 1.0 pack key without its namespace can name a core key added later: the core's meaning is kept, and
                # still found by the lookups that found the pack's.
                self._warn_once(("attributes", "core", a.key, a.origin), "domain pack attribute %s from %s is a core "
                                "key; the core's definition is kept and the pack's ignored", a.key, a.origin)
                if a.key not in core_added:
                    core_added.add(a.key)
                    out.append(CORE_KEYS[a.key])
                continue
            if (owner := self._namespace_owner(a.key)) is not None and a.origin != f"pack:{owner}":
                # A dotted 1.0 key can spell another pack's namespace; that pack owns it, whichever registered first.
                self._warn_once(("attributes", "namespace", a.key, a.origin), "domain pack attribute %s from %s is in "
                                "pack %s's namespace; that pack's definition is kept", a.key, a.origin, owner)
                continue
            out.append(a)
        return out

    def _namespace_owner(self, key: str) -> str | None:
        """The registered or reserved pack name whose ``*/<pack>.`` namespace ``key`` is in, if any."""
        scope, _, field_id = key.partition(keys.KEY_SEPARATOR)
        name, dot, _ = field_id.partition(keys.PACK_SEPARATOR)
        owned = name in self._packs or name in RESERVED_PACK_NAMES
        return name if scope == ANY_SOURCE and dot and owned else None

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        return [k for k in self._each("kinds", lambda p: p.kinds(org_id, connector_name, connector_id))
                if isinstance(k, KindRule)]

    def resolver(self, relation: str) -> RelationshipResolver | None:
        for p in self._packs.values():
            try:
                found = p.resolvers().get(relation)
            except Exception as exc:
                logger.error("domain pack %s: resolvers() failed (%s); it resolves nothing for this answer",
                             p.name, type(exc).__name__)
                continue
            if found is not None:
                return found
        return None

    def field_aliases(self) -> dict[str, str]:
        """Pack aliases of core fields that neither name a core field or core alias nor are claimed by two packs."""
        return self._aliases(FIELD_ALIASES_MEMBER, core_field_names() | set(record_fields.FIELD_ALIASES))

    def record_type_aliases(self) -> dict[str, str]:
        """Pack aliases of core record types, by the same rules as ``field_aliases``."""
        return self._aliases(RECORD_TYPE_ALIASES_MEMBER, core_record_types() | set(record_fields.RECORD_TYPE_ALIASES))

    def _warn_once(self, key: tuple[str, ...], message: str, *args: object) -> None:
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(message, *args)

    def _aliases(self, member: str, core: Collection[str]) -> dict[str, str]:
        # The core table is read on every call, so a core alias added by an upgrade wins over a pack's from then on.
        claims: dict[str, dict[str, str]] = {}
        for p in self._packs.values():
            try:
                declared = _declared_aliases(p, member) or {}
            except Exception as exc:
                logger.error("domain pack %s: %s() failed (%s); its aliases are left out", p.name, member, type(exc).__name__)
                continue
            for alias, target in declared.items():
                claims.setdefault(str(alias), {})[p.name] = str(target)
        out: dict[str, str] = {}
        for alias in sorted(claims):
            owners = claims[alias]
            names = ", ".join(sorted(owners))
            if alias in core:
                self._warn_once((member, "core", alias, names), "domain pack alias %r from %s is a core name; "
                                "the core's meaning is kept and the alias ignored", alias, names)
            elif len(owners) > 1:
                self._warn_once((member, "shared", alias, names), "domain pack alias %r is claimed by %s; "
                                "it is ignored for all of them", alias, names)
            else:
                out[alias] = next(iter(owners.values()))
        return out


PacksHook = Callable[[], Iterable[object]]


def _resolve_hook(hook: object) -> PacksHook | None:
    """``edition_config.domain_packs``: None, a callable, or a ``"module:attr"`` path to one, imported on first use.
    The path form lets the hook name a pack without importing it, since a pack imports modules that import the hook's
    own module."""
    if hook is None:
        return None
    if isinstance(hook, str):
        module_name, sep, attr = hook.partition(":")
        if not sep or not module_name or not attr:
            raise ValueError(f"domain_packs {hook!r} is not 'module:attr'")
        hook = getattr(importlib.import_module(module_name), attr)
    if not callable(hook):
        raise TypeError(f"domain_packs resolves to {type(hook).__name__}, not a callable")
    return hook


def load_packs() -> PackRegistry:
    """The packs the `domain_packs` hook names; none when it is unset. A pack the contract refuses is logged and left out,
    so one bad pack cannot take the others down; a hook that cannot be read loads no pack and the core runs on."""
    from app import edition_config

    registry = PackRegistry()
    try:
        hook = _resolve_hook(getattr(edition_config, "domain_packs", None))
        offered = list(hook()) if hook is not None else []
    except Exception as exc:
        logger.error("domain packs not loaded: the domain_packs hook failed (%s)", type(exc).__name__)
        return registry
    for pack in offered:
        try:
            registry.register(pack)  # type: ignore[arg-type]
        except IncompatiblePack as exc:
            logger.error("domain pack left out: %s", error_text(exc))
        except Exception as exc:  # a pack that raises while it is checked is left out too, never the whole registry
            logger.error("domain pack left out: a %s could not be checked (%s)", type(pack).__name__,
                         type(exc).__name__)
    logger.debug("domain packs loaded: %d", len(registry.packs()))
    return registry


#: The process's registry once loaded, under ``"packs"``.
_loaded: dict[str, PackRegistry] = {}
_loaded_lock = threading.Lock()


def pack_registry() -> PackRegistry:
    """The process's packs, loaded once on first use."""
    found = _loaded.get("packs")
    if found is None:
        with _loaded_lock:
            found = _loaded.get("packs")
            if found is None:
                found = _loaded["packs"] = load_packs()
    return found


def reset_pack_registry() -> None:
    """Forget the loaded packs, so the next ``pack_registry()`` loads them again (tests, a changed hook)."""
    with _loaded_lock:
        _loaded.clear()


__all__ = ["PackRegistry", "load_packs", "pack_registry", "reset_pack_registry"]
