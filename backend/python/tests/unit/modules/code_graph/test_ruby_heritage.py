"""Ruby heritage: `class A < Base` is an INHERITS fact and edge; `include M` / `extend M` in a class or module are
IMPLEMENTS."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code
from app.modules.parsers.code_parser.models import SINGLETON_MIXIN

from .test_import_binding import _build, _targets

INHERITS = RecordRelations.INHERITS.value
IMPLEMENTS = RecordRelations.IMPLEMENTS.value
OVERRIDES = RecordRelations.OVERRIDES.value
CALLS = RecordRelations.CALLS.value

SOURCE = b"""class Plain < Base
end

class Svc < Admin::Core::Base
  include Loggable
  def run; end
end

class Top < ::Root
end

class Row < Struct.new(:a)
end

class Lone
  class << self
    def build; end
  end
end
"""


def _heritage(source: bytes) -> list[tuple]:
    return sorted(((f.relation, f.to_name, f.qualified_prefix, f.line) for f in parse_code(source, "ruby").pending
                   if f.relation in (RecordRelations.INHERITS.value, RecordRelations.IMPLEMENTS.value)), key=lambda t: t[3])


def test_a_superclass_is_an_inherits_fact_with_its_scope() -> None:
    # An expression superclass and a class without one give nothing; an `include` is an IMPLEMENTS fact.
    assert _heritage(SOURCE) == [
        (INHERITS, "Base", None, 1),
        (INHERITS, "Base", "Admin.Core", 4),
        (IMPLEMENTS, "Loggable", None, 5),
        (INHERITS, "Root", None, 9),
    ]


def test_the_fact_belongs_to_its_class() -> None:
    parsed = parse_code(SOURCE, "ruby")
    owners = sorted(parsed.symbols[f.from_symbol].name for f in parsed.pending if f.relation == INHERITS)
    assert owners == ["Plain", "Svc", "Top"]


@pytest.mark.asyncio
async def test_a_superclass_in_another_file_is_an_inherits_edge(graph, index_file) -> None:
    await index_file("base", "app/models/base.rb", b"class Base\n  def save; end\nend\n", "ruby")
    await index_file("user", "app/models/user.rb", b"class User < Base\n  def name; end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, INHERITS, "app/models/user.rb") == {"app/models/base.rb::class:Base"}


def test_a_top_level_qualified_superclass_drops_the_leading_colons() -> None:
    assert _heritage(b"class A < ::X::Base\nend\n") == [(INHERITS, "Base", "X", 1)]


ADMIN_BASE = b"module Admin\n  class Base\n    def save; end\n  end\nend\n"


@pytest.mark.asyncio
async def test_a_base_qualified_by_a_namespace_outside_the_repo_is_no_repo_class(graph, index_file) -> None:
    """Rails: `< ActiveRecord::Base` is the library's, never the repo-unique `Admin::Base`."""
    await index_file("base", "app/admin/base.rb", ADMIN_BASE, "ruby")
    await index_file("user", "app/models/user.rb", b"class User < ActiveRecord::Base\n  def run\n    self.save\n  end\nend\n",
                     "ruby")
    await index_file("ctl", "app/controllers/app.rb", b"class AppController < ActionController::Base\nend\n", "ruby")
    await index_file("adm", "app/admin/user.rb", b"class AdminUser < Admin::Base\n  def save; end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, INHERITS, "app/models/user.rb") == set()
    # Nor does the base chain step there: `self.save` is ActiveRecord's, not `Admin::Base#save`.
    assert _targets(graph, RecordRelations.CALLS.value, "app/models/user.rb") == set()
    assert _targets(graph, INHERITS, "app/controllers/app.rb") == set()
    assert _targets(graph, INHERITS, "app/admin/user.rb") == {"app/admin/base.rb::class:Admin.Base"}
    overrides = _targets(graph, RecordRelations.OVERRIDES.value, "app/admin/user.rb")
    assert overrides == {"app/admin/base.rb::method:Admin.Base.save"}


@pytest.mark.asyncio
async def test_a_multi_segment_qualifier_picks_among_same_named_classes(graph, index_file) -> None:
    await index_file("a", "lib/a.rb", b"module Admin\n  module Core\n    class Base; end\n  end\nend\n", "ruby")
    await index_file("o", "lib/o.rb", b"module Other\n  class Base; end\nend\n", "ruby")
    await index_file("x", "lib/x.rb", b"class X < Admin::Core::Base\nend\nclass Y < Other::Base\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, INHERITS, "lib/x.rb") == {"lib/a.rb::class:Admin.Core.Base", "lib/o.rb::class:Other.Base"}


MIXINS = {
    "lib/auditable.rb": b"module Auditable\n  def audit; end\nend\n",
    "lib/helpers.rb": b"module Helpers\n  def help; end\nend\n",
    "lib/concern.rb": b"module Concern\n  include Helpers\nend\n",
    "lib/order.rb": b"class Order\n  include Auditable\n  extend Helpers\n  include Comparable\n  prepend Auditable\n"
                    b"  def run\n    audit\n  end\nend\n",
}


def test_include_and_extend_are_implements_facts_and_prepend_is_nothing() -> None:
    facts = [(f.relation, f.to_name, f.context) for f in parse_code(MIXINS["lib/order.rb"], "ruby").pending]
    assert [f for f in facts if f[0] == IMPLEMENTS] == [
        (IMPLEMENTS, "Auditable", None), (IMPLEMENTS, "Helpers", SINGLETON_MIXIN), (IMPLEMENTS, "Comparable", None)]
    # A mixin line is no call, `prepend` included (its methods wrap the class's: no heritage either, Q2).
    assert not {name for rel, name, _ in facts if rel == CALLS} & {"include", "extend", "prepend"}


@pytest.mark.asyncio
async def test_mixins_are_implements_edges_for_classes_and_modules(graph, index_file) -> None:
    for i, (path, src) in enumerate(MIXINS.items()):
        await index_file(f"r{i}", path, src, "ruby")
    await _build(graph)
    assert _targets(graph, IMPLEMENTS, "lib/order.rb") == {"lib/auditable.rb::module:Auditable",
                                                           "lib/helpers.rb::module:Helpers"}
    assert _targets(graph, IMPLEMENTS, "lib/concern.rb") == {"lib/helpers.rb::module:Helpers"}


@pytest.mark.asyncio
async def test_a_qualified_mixin_outside_the_repo_is_no_repo_module(graph, index_file) -> None:
    await index_file("c", "lib/concern.rb", b"module Concern\n  def c; end\nend\n", "ruby")
    await index_file("u", "app/models/u.rb", b"class U\n  include ActiveSupport::Concern\n  def f\n    c\n  end\nend\n",
                     "ruby")
    await _build(graph)
    assert _targets(graph, IMPLEMENTS, "app/models/u.rb") == set()
    # Nor does the bare `c` reach the local Concern by name (R1).
    assert _targets(graph, CALLS, "app/models/u.rb") == set()


@pytest.mark.asyncio
async def test_an_instance_method_overrides_nothing_through_extend(graph, index_file) -> None:
    """`extend Finders` adds singleton methods: an instance `def find` overrides none of them; `include` does."""
    await index_file("f", "lib/finders.rb", b"module Finders\n  def find; end\nend\n", "ruby")
    await index_file("u", "app/u.rb", b"class U\n  extend Finders\n  def find; end\nend\n", "ruby")
    await index_file("v", "app/v.rb", b"class V\n  include Finders\n  def find; end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, IMPLEMENTS, "app/u.rb") == {"lib/finders.rb::module:Finders"}
    assert _targets(graph, OVERRIDES, "app/u.rb") == set()
    assert _targets(graph, OVERRIDES, "app/v.rb") == {"lib/finders.rb::method:Finders.find"}


def test_a_nested_modules_constants_are_fields() -> None:
    """With `module` a method container (so its mixins are read), a nested module's assignments are field
    symbols, as a top-level module's are (R5: block ids of such files change with the Ruby bump)."""
    src = b"module A\n  module B\n    VERSION = '1'\n  end\nend\nclass Outer\n  module Inner\n    X = 1\n  end\nend\n"
    fields = sorted(".".join((*s.parent_chain, s.name)) for s in parse_code(src, "ruby").symbols if s.kind == "field")
    assert fields == ["A.B.VERSION", "Outer.Inner.X"]


def test_a_module_nested_in_a_class_reads_its_own_mixins() -> None:
    parsed = parse_code(b"class Outer\n  module Inner\n    include Helpers\n  end\nend\n", "ruby")
    owners = [(parsed.symbols[f.from_symbol].name, f.to_name) for f in parsed.pending if f.relation == IMPLEMENTS]
    assert owners == [("Inner", "Helpers")]


@pytest.mark.asyncio
@pytest.mark.parametrize("mixins", [b"  include Finders\n  extend Finders\n", b"  extend Finders\n  include Finders\n"],
                         ids=["include-first", "extend-first"])
async def test_a_module_both_included_and_extended_keeps_its_overrides(graph, index_file, mixins) -> None:
    """The `extend` writes the same IMPLEMENTS edge as the `include`: the instance side still overrides (review)."""
    await index_file("f", "lib/finders.rb", b"module Finders\n  def find; end\nend\n", "ruby")
    await index_file("w", "app/w.rb", b"class W\n" + mixins + b"  def find; end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, OVERRIDES, "app/w.rb") == {"lib/finders.rb::method:Finders.find"}
