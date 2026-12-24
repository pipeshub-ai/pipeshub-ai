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
        (INHERITS, "Base", "Admin::Core", 4),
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
