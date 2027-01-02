"""What version of the code graph a block or a build was made by (O-10).

Three versions, because the kinds of change cost differently:

- PARSER_VERSION: what parsing and projection put in blocks and blobs (a new
  fact, a renamed symbol, a new field). Blocks carry it as ``parserVersion``
  and blobs as ``code_facts_version``; blocks of another version are
  re-indexed by the upgrade backfill. A change to one language's parse bumps
  that language in LANGUAGE_PARSER_VERSIONS instead, so only its blocks go
  stale: a block's version is ``parser_version_for(its language)``.
- EDGE_RULES_VERSION: how stored facts resolve to edges. A repo whose last
  full edge build ran under another one gets a full edge rebuild from its
  stored blocks and blobs -- no re-index, no LLM.
- EMBED_UNITS_VERSION: what a code record embeds besides its blocks. Folded
  into code groups' content hashes, so a reconcile re-embeds only classes; the
  class-units backfill adds the units to records indexed before them.

The first two were one CODE_GRAPH_VERSION up to 2026.10.19; values stored under it are
plain strings compared for equality, so nothing old fails to load.
"""
from __future__ import annotations

__all__ = ["EDGE_RULES_VERSION", "EMBED_UNITS_VERSION", "LANGUAGE_PARSER_VERSIONS", "PARSER_VERSION",
           "parse_version", "parser_version_for"]

# 2026.10.17: owner-qualified Go/C++ methods, name-matched calls for more
# languages, JSX/require/decorator/annotation facts, nameFolded.
# 2026.10.18: unnamed spans keyed by scope + content hash, not line range (P-10);
# code embedding units (SC-9).
# 2026.10.19: Java imports, heritage and typed receivers; Go receiver types;
# a package __init__.py keeps its imports on its nodes (re-exports).
# Left at the last CODE_GRAPH_VERSION so indexed repos are not re-indexed; the
# EXTENDS facts their blobs hold are read as INHERITS by the edge builder.
# 2026.11.8: Rust use paths, impls named by their type, traits, type table, callees, receiver chains, macro args.
# 2026.11.9: C/C++ includes, preprocessor branches, declarators, macros, static and C++ type facts.
# 2026.11.13: C# and PHP namespace, import, heritage and type-table facts; C# modifiers and typeParamCount.
# 2026.11.17: a function or method without a body is a declaration in every language, not only C/C++ and C#.
# 2026.11.19: an exported JS/TS module-level value is a definition; a bare call to a JS/TS parameter or local
# is no CALLS fact.
# 2026.11.20: Go embedded fields are heritage facts with context "embeds" (method promotion only).
# 2026.11.21: Python star imports, a literal `__all__`, scoped receiver types and chains, pytest fixtures.
# 2026.11.24: JS default imports are marked; a built-in-named JS call on an imported module is kept.
# 2026.11.25: Python and JS/TS INDIRECT_CALL facts for functions passed as values; accessors carry isAccessor.
# 2026.12.9: a Python name's plain qualified name is the definition it is bound to (not an @overload stub
# or a property setter).
# 2026.12.12: a span ends on its own last line, not the next definition's first (its indentation is the next
# span's); a Python parse with errors re-reads Cython statements masked (.pyx/.pxd).
# 2026.12.13: Python attribute reads and assignments on `self` or a typed receiver are CALLS facts (read/write),
# except a closed same-file class's own plain `self` attributes and builtin-typed receivers;
# a Python decorator's CALLS fact has context "decorator".
# A Python property's setter/deleter/`.getter` methods carry the modifier "setter"/"deleter"/"getter".
# `@Base.x.setter` (a role decorator naming a class) also carries "copies:Base".
# A Python class field's facts in a lambda or comprehension body carry nestedScope.
# A chained receiver (`self.engine.power`) is typed as a call on it is; a property decorator imported under an
# alias (`cached_property as fcp`) makes an accessor.
PARSER_VERSION = "2026.12.13"

# One language's own parser version, keyed by its lang_config name: a date like PARSER_VERSION, since readers
# compare stamps as three integers (symbol_index._version). A language's effective version is the later of this
# and PARSER_VERSION, so a global bump still re-stamps every language and an old entry is simply outgrown.
# test_parser_versions.py pins each language's config and handler modules to its version.
# A value is owed only to what shipped: a PR merged after another live value takes the next free date, strictly
# after every live PARSER_VERSION and LANGUAGE_PARSER_VERSIONS value (fixes/DECISIONS.md).
# ruby 2026.12.24: `class A < Base` and `class A < M::Base` are INHERITS facts; `include`/`extend` are IMPLEMENTS
# (`extend` with context "extend"), also in modules, so a nested module's constants are fields; bare identifiers the
# method does not bind are CALLS facts; `X.new` and a bare `new` call the class; mixin lines are no CALLS.
# A compact `class A::B` is named B under A; a type table of method locals and `@ivars` assigned `X.new`.
# kotlin 2026.12.24: delegation specifiers are heritage facts (`: Base()` INHERITS, `: Iface` and `Iface by x`
# IMPLEMENTS, an interface's supertypes INHERITS). A type table (written types, `val b = Box()`, explicit imports;
# shadowing names drop a type), function scopes, `!f()` / `n?.f()` callees, and the body of a delegating
# `class` / `object` the grammar reads as a trailing lambda; a written type's outer qualifier (`AlertDialog.Builder`),
# and a `catch` block's own scope.
# java 2026.12.24: the type table keeps a written type's qualifier (`ImmutableSet.Builder`, `com.acme.Box`).
# ruby 2026.12.29: a hash value or key (`{key: helper}`) and a keyword parameter's default are calls; a parameter's
# default expression binds no name; `::Top.new` keeps its top-level marker (qualifier "::").
# kotlin 2026.12.29: a function's table leaves out its nested functions and `catch` blocks (each its own scope, a
# `catch` block's own bindings hiding its function's); an explicit import keeps the imported type's full path
# (`import com.acme.Other as Config` is `com.acme.Other`).
# go 2026.12.31: a receiver is typed by the declaration that reaches it, block by block (never another function's
# same-named parameter); `x := F()` / `x := pkg.F()` give `=F()` / `=pkg.F()`, which the builder types from F's
# declared first result, recorded in the type table as `F()`; a local bound with no usable type is `=` (never the
# imported package of that name).
# java, csharp and php 2027.01.11: a receiver is typed by the binding that reaches it, per method (never another
# method's same-named parameter); `var x = F()` / `$x = $y->f()` give `=this.F()` / `=T.F()` / `=f()`, which the
# builder types from F's declared return type, recorded in the type table as `Owner.F()` (`?` when F's overloads
# disagree; PHP's `static` return is `static`, the class the call is made on). Java's table drops a name written
# with two types.
LANGUAGE_PARSER_VERSIONS: dict[str, str] = {"java": "2027.01.11", "kotlin": "2026.12.29", "ruby": "2026.12.29",
                                            "go": "2026.12.31", "csharp": "2027.01.11", "php": "2027.01.11"}


def parse_version(value: str) -> tuple[int, int, int]:
    """A version as its three integers; anything else raises ValueError."""
    year, month, day = (int(part) for part in value.split("."))
    return year, month, day


def parser_version_for(language: str | None) -> str:
    """The parser version a block or blob of ``language`` is stamped with."""
    own = LANGUAGE_PARSER_VERSIONS.get(language or "")
    return own if own and parse_version(own) > parse_version(PARSER_VERSION) else PARSER_VERSION

# 2026.10.20: EXTENDS merged into INHERITS (an interface extending one stays
# INHERITS); the full rebuild this forces replaces stored EXTENDS edges.
# 2026.11.8: Rust paths placed by a crate resolver, impls as parts of their type, typed receiver chains.
# 2026.11.9: C/C++ include scope, header/source pairing, wrapper macros, static linkage, C++ typed calls.
# 2026.11.13: C# and PHP resolvers; super calls skip interfaces.
# 2026.11.15: tsconfig/jsconfig `paths` place JS/TS imports; module bindings and module-level values in calls.
# 2026.11.16: Go embedding promotes the embedded type's methods, depth by depth.
# 2026.11.21: Python import scoping, star re-exports, function-local imports as the file's, scoped receivers.
# 2026.11.24: blocks carry externalRefs, the library calls they make (`requests:get`).
# 2026.11.25: INDIRECT_CALL edges to functions and methods passed as values (never to an accessor).
# 2026.12.9: Python bases through a bound module's re-exports (`models.Model`); a name's shadowed definitions
# are no targets.
# 2026.12.11: ties go the same way every build: an overload's body wins, then the first declared;
# a file's blocks in source order, in incremental builds too; a package's later module-level re-export of a name
# wins; a Rust type's inherent impls before its trait impls.
# 2026.12.12: a Python bare call in a function is never a method (a module function of a method's own name);
# class-body code (field values, decorators) reads the class's own earlier definitions first.
# A qualified base through a module's aliased re-export (`pkg.B` for `from .x import A as B`).
# A Python property read or assignment calls its getter or setter.
# 2026.12.24: a Ruby base qualified by a namespace the repo does not define (`< ActiveRecord::Base`) is outside
# the repo, never a same-named repo class. Go imports are IMPORTS_FROM edges to each non-test file of the package;
# a Ruby bare call is the class chain's method (own, inherited, mixed in), a lowercase one never another file's by
# name; a qualified Ruby constructor pins its namespace or is external; no OVERRIDES through `extend`.
# A Ruby call on a constant reaches the class-level methods of what Ruby's constant lookup names (enclosing
# namespaces outward, then the top level; a reopened class whole); `X.new` and locals typed by it use that lookup,
# a typed local only instance methods. JVM (Java, Kotlin) files see their package's types (package from the path;
# another module's same package INFERRED, the caller's own module first; `Outer.Name` only a `Name` nested in
# `Outer`, a bare name only a top-level type).
# 2026.12.24 (shared with the tsconfig paths change): a repository connector's tsconfig/jsconfig is read from
# its stored lines (its `paths` and `baseUrl` apply).
EDGE_RULES_VERSION = "2026.12.24"

# What a code record embeds besides its blocks (class header units, the residue unit). It is folded into code
# groups' content hashes only, so a bump re-indexes each class while unchanged blocks keep their vectors.
# 2026.11.25: class header units and one residue unit per code file.
EMBED_UNITS_VERSION = "2026.11.25"
