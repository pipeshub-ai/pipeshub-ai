"""Ruby calls: a bare identifier the method does not bind is a call (`self.name`), resolved through the class chain
(own, inherited, mixed-in methods) or a top-level `def` of its own file, never another file's by name; `X.new` and a
bare `new` call the class."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code

from .test_import_binding import _build, _targets

CALLS = RecordRelations.CALLS.value


def _bare(source: bytes) -> set[str]:
    return {f.to_name for f in parse_code(source, "ruby").pending if f.relation == CALLS and not f.is_member_call}


def _confidence(graph, from_path: str) -> dict[str, str]:
    out = {}
    for edge in graph.code_edges(CALLS):
        src = graph.blocks.get(edge["_from"].split("/", 1)[1])
        if src and graph.code_files.get(src["recordId"]) == from_path:
            doc = graph.blocks[edge["_to"].partition("/")[2]]
            out[f"{graph.code_files[doc['recordId']]}::{doc['qualifiedName']}"] = edge["confidence"]
    return out


BASE = b"""module Admin
  class Base
    def save
      validate
      return false unless errors.empty?

      persist
      true
    end

    def validate; end

    def to_h
      {}
    end

    private

    def persist
      Admin.store << to_h
    end
  end
end
"""


def test_bare_identifiers_are_call_facts() -> None:
    assert {"validate", "persist", "to_h", "errors"} <= _bare(BASE)


def test_locals_params_and_bound_names_are_not_calls() -> None:
    src = b"""class A
  def run(item, opts = {}, *rest, key:, **kw, &blk)
    total = 0
    x, y = 1, 2
    [1].each { |n| total += n }
    begin
      risky
    rescue StandardError => e
      e
    end
    for i in [1] do i end
    case item
    in [a, *r] then a
    in {name:, age: Integer => g} then name
    in Hash | [q] then q
    end
    item => {k:}
    item; opts; rest; key; kw; blk; total; x; y; n; r; g; k
  end
end
"""
    bare = _bare(src)
    assert "risky" in bare
    assert not bare & {"item", "opts", "rest", "key", "kw", "blk", "total", "x", "y", "n", "e", "i", "a", "r",
                       "name", "g", "q", "k"}


def test_a_definition_name_and_a_methods_slot_are_no_calls() -> None:
    assert _bare(b"class A\n  def go; end\n  def self.make; end\n  alias run go\nend\nfoo.bar\n") == {"foo"}


@pytest.mark.asyncio
async def test_a_bare_call_is_the_classs_own_method_at_extracted(graph, index_file) -> None:
    """A same-named def in a subclass or an unrelated file is not the target; the own one is, as a proven edge."""
    await index_file("base", "lib/admin/base.rb", BASE, "ruby")
    await index_file("user", "lib/admin/user.rb",
                     b"module Admin\n  class User < Base\n    def validate; end\n  end\nend\n", "ruby")
    await index_file("other", "lib/other.rb", b"class Other\n  def to_h; end\n  def persist; end\nend\n", "ruby")
    await _build(graph)
    got = _confidence(graph, "lib/admin/base.rb")
    for method in ("validate", "persist", "to_h"):
        assert got.get(f"lib/admin/base.rb::method:Admin.Base.{method}") == "EXTRACTED", method
    assert not {t for t in got if not t.startswith("lib/admin/base.rb")}


@pytest.mark.asyncio
async def test_a_bare_call_reaches_an_inherited_and_a_mixed_in_method(graph, index_file) -> None:
    await index_file("base", "lib/base.rb", b"class Base\n  def require_admin; end\nend\n", "ruby")
    await index_file("aud", "lib/auditable.rb", b"module Auditable\n  def audit; end\nend\n", "ruby")
    await index_file("o", "lib/order.rb",
                     b"class Order < Base\n  include Auditable\n  def run\n    audit\n    require_admin\n  end\nend\n", "ruby")
    await index_file("x", "lib/x.rb", b"class X\n  def audit; end\nend\n", "ruby")
    await _build(graph)
    assert _confidence(graph, "lib/order.rb") == {"lib/auditable.rb::method:Auditable.audit": "EXTRACTED",
                                                  "lib/base.rb::method:Base.require_admin": "EXTRACTED"}


@pytest.mark.asyncio
async def test_a_bare_name_the_class_chain_misses_never_reaches_another_file(graph, index_file) -> None:
    """Rails' `params`, `errors` and an `attr_reader :name` come from library classes: another class's
    same-named def is never their target (review F1)."""
    await index_file("u", "app/models/user.rb",
                     b"class User < ApplicationRecord\n  attr_reader :name\n  def greet\n    name.upcase\n    errors\n"
                     b"    params\n    helper\n  end\nend\ndef helper; end\n", "ruby")
    await index_file("r", "app/services/report.rb", b"class Report\n  def name; 'r'; end\n  def errors; []; end\nend\n",
                     "ruby")
    await index_file("f", "app/services/form.rb", b"class Form\n  def params; {}; end\n  def helper; end\nend\n", "ruby")
    await _build(graph)
    # Only the file's own top-level `def helper` is in scope.
    assert _targets(graph, CALLS, "app/models/user.rb") == {"app/models/user.rb::method:helper"}


@pytest.mark.asyncio
async def test_a_pattern_variable_is_no_call(graph, index_file) -> None:
    await index_file("a", "a.rb", b"class A\n  def f(x)\n    case x\n    in [a, b]\n      a\n    end\n  end\nend\n", "ruby")
    await index_file("b", "b.rb", b"class B\n  def a; end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "a.rb") == set()


EXPORTER = b"""module Admin
  class Exporter
    def to_csv; end

    def self.export(rows)
      new(rows.map { |row| User.new(row) }).to_csv
    end

    def self.make
      new
    end

    class << self
      def build
        self.new
      end
    end
  end
end
"""


@pytest.mark.asyncio
async def test_new_calls_the_class(graph, index_file) -> None:
    await index_file("user", "lib/admin/user.rb", b"module Admin\n  class User\n  end\nend\n", "ruby")
    await index_file("exp", "lib/admin/exporter.rb", EXPORTER, "ruby")
    await index_file("spec", "spec/user_spec.rb", b"RSpec.describe 'x' do\n  it 'y' do\n    Admin::User.new\n  end\nend\n",
                     "ruby")
    await _build(graph)
    assert {"lib/admin/user.rb::class:Admin.User", "lib/admin/exporter.rb::class:Admin.Exporter"} <= \
        _targets(graph, CALLS, "lib/admin/exporter.rb")
    assert _targets(graph, CALLS, "spec/user_spec.rb") == {"lib/admin/user.rb::class:Admin.User"}


def test_a_bare_new_without_arguments_names_the_enclosing_class() -> None:
    names = {f.to_name for f in parse_code(EXPORTER, "ruby").pending if f.relation == CALLS}
    assert "new" not in names and "Exporter" in names


@pytest.mark.asyncio
async def test_a_qualified_constructor_outside_the_repo_is_no_repo_class(graph, index_file) -> None:
    """`ActiveSupport::Concern.new` is the library's, never the repo's `Concern` (review F2)."""
    await index_file("c", "lib/concern.rb", b"class Concern\nend\n", "ruby")
    await index_file("l", "lib/my_app/logger.rb", b"module MyApp\n  class Logger\n  end\nend\n", "ruby")
    await index_file("s", "lib/other/svc.rb",
                     b"module Other\n  class Svc\n    def f\n      ActiveSupport::Concern.new\n      ActiveSupport::Logger.new\n"
                     b"      MyApp::Logger.new\n    end\n  end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "lib/other/svc.rb") == {"lib/my_app/logger.rb::class:MyApp.Logger"}

