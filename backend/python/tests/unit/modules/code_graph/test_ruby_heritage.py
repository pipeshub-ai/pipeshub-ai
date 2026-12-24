"""Ruby class heritage: `class A < Base` is an INHERITS fact and, across files, an INHERITS edge."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code

from .test_import_binding import _build, _targets

INHERITS = RecordRelations.INHERITS.value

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
    # An expression superclass and a class without one give nothing; a mixin is not heritage yet.
    assert _heritage(SOURCE) == [
        (INHERITS, "Base", None, 1),
        (INHERITS, "Base", "Admin.Core", 4),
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
