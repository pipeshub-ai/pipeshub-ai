# Domain packs

A domain pack adds a domain layer on top of the PipesHub record foundation without changing the core: its own attributes,
what counts as its kinds of thing in each source, the relations it computes, and optionally other names for core fields and
record types.

The contract is `DOMAIN_PACK_CONTRACT_VERSION` (now **1.1**). Write a pack against
**`app.modules.record_index.pack_api`** only: everything else under `app.modules.record_index` is internal and may change in
any release.

## Public API

| Name | What it is |
| --- | --- |
| `DOMAIN_PACK_CONTRACT_VERSION` | the contract version PipesHub serves, `"major.minor"` |
| `DomainPack` | the protocol a pack implements (below) |
| `KindRule` | one way a source holds a kind: record types, item types or container (group) types |
| `RelationshipResolver` | the protocol of a named relation: `async resolve(record_ids, graph) -> set[str]` |
| `GraphView` | the read-only graph a resolver is given: `linked(record_ids, relations=())`, `children(record_ids)` |
| `AttributeDefinition`, `AttributeType`, `Visibility` | an attribute, its type (`keyword`, `number`, `date`; from 1.1 also `bool`, `enum`, `person`, `reference`, `text`) and who may see it. 1.1 adds keyword-only fields with defaults (`app/modules/attributes/definition.py`) |
| `ANY_SOURCE` | the scope (`*`) of an attribute that applies across sources |
| `pack_attribute(pack, field_id, label, type, ..., namespaced=False)` | builds a pack attribute, origin `pack:<pack>`: key `*/<pack>.<field_id>` with `namespaced=True` (1.1, preferred), else the 1.0 key `*/<field_id>` |
| `check_pack(pack)` | every way a pack breaks the contract; `[]` when it meets it |
| `IncompatiblePack` | raised when a pack that `check_pack` faults is registered |

## What a pack implements

```python
class DomainPack(Protocol):
    name: str                      # lower_snake_case, unique among the packs in force
    contract_version: str          # the version you wrote it for, e.g. DOMAIN_PACK_CONTRACT_VERSION

    def attributes(self, org_id: str) -> Iterable[AttributeDefinition]: ...
    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> Sequence[KindRule]: ...
    def resolvers(self) -> Mapping[str, RelationshipResolver]: ...

    # Optional:
    def field_aliases(self) -> Mapping[str, str]: ...        # alias -> core field, e.g. {"urgency": "priority"}
    def record_type_aliases(self) -> Mapping[str, str]: ...  # alias -> core record type, e.g. {"MATTER": "CASE"}
```

`attributes` and `kinds` take the org, so a pack can answer per org (for example from that org's own settings). `kinds` is
asked per connector instance; return an empty list for a source the pack has nothing in.

Rules `check_pack` enforces:

- attributes are scoped `*` (build them with `pack_attribute`) with origin `pack:<name>`, each key once and of one part;
- the name `core` is reserved for a pack that targets 1.1 or later: the ontology registry's own `*/` keys use it. A pack
  that targets 1.0 keeps loading under that name, so a pack whose `contract_version` is `DOMAIN_PACK_CONTRACT_VERSION`
  cannot be called `core`. Origin `pack:core` is only a label: whether a definition is canonical is decided by its key
  (`is_core_key`);
- `kinds(org_id, connector_name, connector_id)` returns `KindRule`s;
- every relation is named `<name>.<relation>`, so two packs cannot collide, and is a `RelationshipResolver`;
- a field alias is lower_snake_case and names a core field; a record type alias is UPPER_SNAKE_CASE and names a core record
  type;
- `contract_version` is `major.minor` with a supported major.

A pack that breaks a rule is refused at registration and logged; the other packs still load.

A 1.0 key without a namespace (`*/<field_id>`) still loads on every 1.x, but if it names a core key
(`app/modules/attributes/core_keys.py`) the core's definition is kept and returned in place of the pack's, with one
warning. A dotted 1.0 key that falls in a registered pack's namespace (`*/billing.tier` while a pack named `billing` is
registered) is ignored the same way: that pack owns its namespace whichever registered first. A reserved name owns its
namespace whether or not a pack has it: a `*/core.<x>` key is ignored unless its origin is `pack:core`. Such a key is not refused
at registration, from a 1.1 pack either: a pack that sets `contract_version = DOMAIN_PACK_CONTRACT_VERSION` moved to 1.1
without a change. A pack keeps the 1.0 key rules when its
`contract_version` parses as 1.0 (`"1.00"` too). Refusing bare keys outright would break 1.0 packs, so it waits for
contract 2.0.

### Relations

`app/modules/record_index/relations.py` holds the helper that runs a relation: `resolve_relation(registry, relation,
record_ids, view)` with an `AccessCheckedGraphView`, which never walks from and never returns a record the asker cannot
read, and the resolver's answer is cut to what the asker reads once more. It is a helper, not yet an execution path: no
query path calls it, so registering a pack's resolvers runs nothing by itself. A caller builds the view with its own two
ports (a reader of raw links and children, and the asker's access check); no graph store supplies them yet.

### Aliases: the core always wins

An alias lets a question use a pack's word for a core field or record type. Two rules keep an alias from ever taking a pack
down:

- an alias that is a core field, core record type or core alias is **ignored** with one warning, and the pack loads. This
  holds when a later release adds the core alias: the core's meaning is kept, and the pack keeps working;
- an alias that two packs claim is **ignored for both** with one warning naming them, whatever order they load in.

What `check_pack` cannot see, and a pack must still keep:

- **Read only through the `GraphView`.** It returns only records the asker may read and never walks through one they may
  not, so a resolver that reads nothing else cannot reach anything the asker cannot. Do not open a database client.
- **Restricted fields stay restricted.** An attribute whose source shows or hides it per user is `Visibility.RESTRICTED`; its
  values are never indexed or shown.
- **No model-visible tools.** What a pack adds is found through the same lookups as everything else, and the core writes any
  sentence the model reads about it.
- **Answer quickly and do not raise.** A pack that raises while answering is logged and contributes nothing to that answer.

## Example

[`backend/python/examples/domain_packs/support_desk.py`](../backend/python/examples/domain_packs/support_desk.py) is a complete
pack in about 70 lines: two attributes, one kind held as tickets in help desks and as cases in a CRM, one relation
(`support_desk.escalated_to`) and one field alias. Its test,
`backend/python/tests/unit/modules/record_index/test_pack_contract.py`, is the contract test: it runs `check_pack`, registers
the pack, checks the example imports nothing but `pack_api`, and runs the relation against a view that hides a record, to show
the relation cannot return it. Copy both to start a pack; keep `assert check_pack(pack) == []` in your tests.

## Stability

The contract follows semantic versioning on `DOMAIN_PACK_CONTRACT_VERSION`:

- **Minor (1.0 to 1.1)** only adds: a new optional member with a default, a new optional argument, a new name in `pack_api`.
  A pack written for 1.0 loads unchanged on every 1.x.
- **Major (1.x to 2.0)** may break: a member renamed or removed, a signature or meaning changed. Each major's changes and how
  to move a pack across are listed below when it ships.
- **Support window.** When a new major ships, the previous major stays supported for **12 months**: packs written for it keep
  loading, with one deprecation warning per pack in the log, and their behaviour does not change.
- **Enforced by release, never by date.** Which majors load is a fixed table in each release
  (`SUPPORTED_CONTRACT_MAJORS`: each major `current` or `deprecated`). No clock is read. A major is removed from the table
  only in a release made at least 12 months after the next major shipped, so an installation that does not upgrade never
  loses a pack, whatever its clock says. A pack for a major not in the table is refused at registration with a message
  naming the version it targets and the majors supported.
- The public surface is locked by a test (`PUBLIC_API` in the contract test): a change to it is a contract change and is
  recorded here.

| Version | Status | Support ends | Changes |
| --- | --- | --- | --- |
| 1.0 | current | 12 months after 2.0 ships | First published version. |
| 1.1 | current | 12 months after 2.0 ships | Additive: definition fields and types, `pack_attribute(namespaced=True)`, the reserved name `core`, the core's relation consumer. Version checks shared with other contracts (`app/modules/attributes/contracts.py`, `check_contract`). |

## Loading

The core loads packs through the extension hook `app.edition_config.domain_packs`. It is `None` (no packs), a callable
returning the packs, or a `"module:attr"` path to such a callable. The path is imported only when packs are first loaded, so
the hook module never imports a pack (a pack imports core modules that import the hook module). The packs are loaded once per
process; a pack the contract refuses is logged and left out, and a hook that cannot be imported or called loads no pack while
the core runs on.
