"""Ruby calls: a bare identifier the method does not bind is a call (`self.name`), resolved through the class chain
(own, inherited, mixed-in methods) or a top-level `def` of its own file, never another file's by name; `X.new` and a
bare `new` call the class."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code

from .test_import_binding import _build, _targets

CALLS = RecordRelations.CALLS.value
IMPLEMENTS = RecordRelations.IMPLEMENTS.value
INHERITS = RecordRelations.INHERITS.value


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
    w ||= 1
    case item
    in [a, *r] then a
    in {name:, age: Integer => g} then name
    in Hash | [q] then q
    end
    item => {k:}
    item; opts; rest; key; kw; blk; total; x; y; n; r; g; k; w
  end
end
"""
    bare = _bare(src)
    assert "risky" in bare
    assert not bare & {"item", "opts", "rest", "key", "kw", "blk", "total", "x", "y", "n", "e", "i", "a", "r",
                       "name", "g", "q", "k", "w"}


def test_a_name_bound_in_one_method_is_a_call_in_another() -> None:
    """Bound names are per method: `helper = 1` in `a` leaves `helper` in `b` a call."""
    src = b"class A\n  def a\n    helper = 1\n    helper\n  end\n  def b\n    helper\n  end\nend\n"
    calls = [(f.to_name, f.line) for f in parse_code(src, "ruby").pending if f.relation == CALLS and not f.is_member_call]
    assert calls == [("helper", 7)]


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



def _confidence_all(graph) -> dict[str, str]:
    out = {}
    for edge in graph.code_edges(CALLS):
        src, doc = (graph.blocks[edge[end].partition("/")[2]] for end in ("_from", "_to"))
        out[f"{src['qualifiedName']} -> {graph.code_files[doc['recordId']]}::{doc['qualifiedName']}"] = edge["confidence"]
    return out


@pytest.mark.asyncio
async def test_a_modules_own_methods_call_each_other(graph, index_file) -> None:
    """`def self.` methods, `module_function` and a concern's instance methods call their siblings (review F1)."""
    await index_file("u", "lib/util.rb", b"module Util\n  def self.helper(x); end\n  def self.run\n    helper(1)\n"
                     b"    helper\n  end\nend\n", "ruby")
    await index_file("m", "lib/mf.rb", b"module Mf\n  module_function\n  def a(x); end\n  def b\n    a(1)\n  end\nend\n",
                     "ruby")
    await index_file("t", "app/models/concerns/trackable.rb",
                     b"module Trackable\n  extend ActiveSupport::Concern\n  def track(x); end\n  def run_track\n"
                     b"    track(1)\n  end\n  class << self\n    def build\n      helper2\n    end\n"
                     b"    def helper2; end\n  end\nend\n", "ruby")
    await _build(graph)
    assert _confidence_all(graph) == {
        "method:Util.run -> lib/util.rb::method:Util.helper": "EXTRACTED",
        "method:Mf.b -> lib/mf.rb::method:Mf.a": "EXTRACTED",
        "method:Trackable.run_track -> app/models/concerns/trackable.rb::method:Trackable.track": "EXTRACTED",
        "method:Trackable.build -> app/models/concerns/trackable.rb::method:Trackable.helper2": "EXTRACTED",
    }


@pytest.mark.asyncio
async def test_include_names_a_module_and_a_superclass_a_class(graph, index_file) -> None:
    """`include Searchable` is the concern, never a same-named class; `< Payment` is the class, never a nearer
    namespace module, and the class chain walks what the edges name (review F2, F3)."""
    await index_file("cs", "app/models/concerns/searchable.rb", b"module Searchable\n  def search; end\nend\n", "ruby")
    await index_file("ss", "app/services/searchable.rb", b"class Searchable\n  def search; end\nend\n", "ruby")
    await index_file("p", "app/models/post.rb", b"class Post\n  include Searchable\n  def run\n    search\n  end\nend\n",
                     "ruby")
    await index_file("pm", "app/models/refund/payment.rb", b"module Payment\n  def helper; end\nend\n", "ruby")
    await index_file("pc", "lib/payment.rb", b"class Payment\n  def charge; end\nend\n", "ruby")
    await index_file("r", "app/models/refund/refund.rb",
                     b"class Refund < Payment\n  def run\n    charge\n    helper\n  end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, IMPLEMENTS, "app/models/post.rb") == {"app/models/concerns/searchable.rb::module:Searchable"}
    assert _targets(graph, CALLS, "app/models/post.rb") == {"app/models/concerns/searchable.rb::method:Searchable.search"}
    assert _targets(graph, INHERITS, "app/models/refund/refund.rb") == {"lib/payment.rb::class:Payment"}
    assert _targets(graph, CALLS, "app/models/refund/refund.rb") == {"lib/payment.rb::method:Payment.charge"}


@pytest.mark.asyncio
async def test_include_and_extend_keep_method_kinds(graph, index_file) -> None:
    """Through `extend`, singleton callers (`def self.`, the class body) see the module's instance methods and
    instance methods see nothing; through `include`, instance methods see its instance methods only (review F4)."""
    await index_file("f", "lib/finders.rb", b"module Finders\n  def find_all; end\nend\n", "ruby")
    await index_file("h", "lib/helpy.rb", b"module Helpy\n  def h; end\n  def self.k; end\nend\n", "ruby")
    await index_file("a", "app/models/account.rb",
                     b"class Account\n  extend Finders\n  find_all\n  def inst\n    find_all\n  end\n"
                     b"  def self.s\n    find_all\n  end\nend\n", "ruby")
    await index_file("o", "app/models/order.rb",
                     b"class Order\n  include Helpy\n  def self.s\n    h\n  end\n  def i\n    h\n    k\n  end\nend\n",
                     "ruby")
    await _build(graph)
    got = _confidence_all(graph)
    found = {k.partition(":")[0] if k.startswith("statements:") else k.partition(" -> ")[0]
             for k in got if k.endswith("Finders.find_all")}
    assert found == {"method:Account.s", "statements"}
    assert {k for k in got if "Order" in k} == {"method:Order.i -> lib/helpy.rb::method:Helpy.h"}


@pytest.mark.asyncio
async def test_a_bare_name_the_chain_misses_counts_unresolved_or_external(graph, index_file) -> None:
    """A lowercase miss with a same-named def elsewhere is unresolved (a repo name, not proven), one with none is
    external: they differ in what the run reports."""
    from app.modules.code_graph.edge_builder import build_code_graph_edges

    from .conftest import GROUP_ID, ORG_ID

    await index_file("o", "lib/other.rb", b"class Other\n  def errors; end\nend\n", "ruby")
    await index_file("u", "app/u.rb", b"class U\n  def f\n    errors\n  end\nend\n", "ruby")
    result = await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID,
                                          record_group_id=GROUP_ID)
    one = (result.unresolved, result.external_refs)
    await index_file("u", "app/u.rb", b"class U\n  def f\n    errors\n    zzz_nowhere\n  end\nend\n", "ruby")
    result = await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID,
                                          record_group_id=GROUP_ID)
    assert (result.unresolved, result.external_refs) == (one[0], one[1] + 1)
    await index_file("o", "lib/other.rb", b"class Other\nend\n", "ruby")
    result = await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID,
                                          record_group_id=GROUP_ID)
    assert (result.unresolved, result.external_refs) == (one[0] - 1, one[1] + 2)


def test_a_hash_value_and_a_keyword_default_are_calls_and_a_default_binds_nothing() -> None:
    """`{key: helper}` and `{helper => 1}` evaluate `helper`; `def f(x = helper())` binds only `x`, so the body's
    `helper` is still a call (review)."""
    assert _bare(b"class H\n  def f\n    {key: helper}\n  end\nend\n") == {"helper"}
    assert _bare(b"class H\n  def f\n    {helper => 1}\n  end\nend\n") == {"helper"}
    calls = [(f.to_name, f.line) for f in parse_code(b"class A\n  def f(x = helper())\n    helper\n    x\n  end\nend\n",
                                                     "ruby").pending if f.relation == CALLS and not f.is_member_call]
    assert ("helper", 3) in calls and "x" not in {name for name, _ in calls}


@pytest.mark.asyncio
async def test_a_top_level_constructor_is_the_top_level_class(graph, index_file) -> None:
    """`::Top.new` inside `module N` (which has its own `Top`) is the top-level Top; `Top.new` is N::Top (review)."""
    await index_file("t", "lib/top.rb", b"class Top\nend\n", "ruby")
    await index_file("n", "lib/n/top.rb", b"module N\n  class Top\n  end\nend\n", "ruby")
    await index_file("a", "lib/n/a.rb", b"module N\n  class A\n    def f\n      ::Top.new\n    end\n  end\nend\n", "ruby")
    await index_file("b", "lib/n/b.rb", b"module N\n  class B\n    def f\n      Top.new\n    end\n  end\nend\n", "ruby")
    await index_file("c", "lib/c.rb", b"class C\n  def f\n    ::Logger.new\n  end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "lib/n/a.rb") == {"lib/top.rb::class:Top"}
    assert _targets(graph, CALLS, "lib/n/b.rb") == {"lib/n/top.rb::class:N.Top"}
    assert _targets(graph, CALLS, "lib/c.rb") == set()


@pytest.mark.asyncio
async def test_a_bare_call_reaches_a_method_of_the_class_reopened_in_another_file(graph, index_file) -> None:
    await index_file("a", "lib/a.rb", b"module Admin\n  class User\n    def foo; end\n  end\nend\n", "ruby")
    await index_file("b", "lib/b.rb", b"class Admin::User\n  def bar\n    foo\n  end\nend\n", "ruby")
    await index_file("o", "lib/o.rb", b"class User\n  def foo; end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "lib/b.rb") == {"lib/a.rb::method:Admin.User.foo"}


@pytest.mark.asyncio
async def test_mixins_are_searched_in_ruby_s_ancestor_order(graph, index_file) -> None:
    """`class C < B; include M1; include M2`: C, M2, M1, then B. Class-level: `extend` likewise (review)."""
    await index_file("b", "lib/b.rb", b"class B\n  def f; end\n  def self.g; end\nend\n", "ruby")
    await index_file("m1", "lib/m1.rb", b"module M1\n  def f; end\n  def g; end\nend\n", "ruby")
    await index_file("m2", "lib/m2.rb", b"module M2\n  def f; end\n  def g; end\nend\n", "ruby")
    await index_file("c", "lib/c.rb", b"class C < B\n  include M1\n  include M2\n  def run\n    f\n  end\nend\n", "ruby")
    await index_file("d", "lib/d.rb", b"class D < B\n  extend M1\n  extend M2\nend\n", "ruby")
    await index_file("u", "lib/u.rb", b"class U\n  def run\n    D.g\n  end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "lib/c.rb") == {"lib/m2.rb::method:M2.f"}
    assert _targets(graph, CALLS, "lib/u.rb") == {"lib/m2.rb::method:M2.g"}


@pytest.mark.asyncio
async def test_a_reopened_class_s_mixins_are_one_order_from_each_of_its_blocks(graph, index_file) -> None:
    """`C` in a.rb includes M1, its reopening in b.rb includes M2: `f` is M2#f from both blocks (review)."""
    await index_file("m1", "lib/m1.rb", b"module M1\n  def f; end\nend\n", "ruby")
    await index_file("m2", "lib/m2.rb", b"module M2\n  def f; end\nend\n", "ruby")
    await index_file("a", "lib/a.rb", b"class C\n  include M1\n  def a\n    f\n  end\nend\n", "ruby")
    await index_file("b", "lib/b.rb", b"class C\n  include M2\n  def b\n    f\n  end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "lib/a.rb") == {"lib/m2.rb::method:M2.f"}
    assert _targets(graph, CALLS, "lib/b.rb") == {"lib/m2.rb::method:M2.f"}


@pytest.mark.asyncio
async def test_a_class_reopened_in_the_same_file_keeps_its_mixins_in_source_order(graph, index_file) -> None:
    """`class C; include M1` then `class C; include M2` in one file: `f` is M2#f from both blocks (review)."""
    await index_file("m1", "lib/m1.rb", b"module M1\n  def f; end\nend\n", "ruby")
    await index_file("m2", "lib/m2.rb", b"module M2\n  def f; end\nend\n", "ruby")
    await index_file("b", "lib/c.rb", b"class C\n  include M1\n  def a\n    f\n  end\nend\nclass C\n  include M2\n  def b\n    f\n  end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "lib/c.rb") == {"lib/m2.rb::method:M2.f"}


@pytest.mark.asyncio
async def test_an_extended_module_s_includes_give_class_level_methods_and_never_instance_ones(graph, index_file) -> None:
    """`module M; include N` extended by C: `C.f` is N#f. `extend M` alone gives an instance of C nothing (review)."""
    await index_file("n", "lib/n.rb", b"module N\n  def f; end\nend\n", "ruby")
    await index_file("m", "lib/m.rb", b"module M\n  include N\n  def h; end\nend\n", "ruby")
    await index_file("c", "lib/c.rb", b"class C\n  extend M\nend\n", "ruby")
    await index_file("u", "lib/u.rb", b"class U\n  def run\n    C.f\n  end\nend\n", "ruby")
    await index_file("v", "lib/v.rb", b"class V\n  def run\n    c = C.new\n    c.h\n  end\nend\n", "ruby")
    await _build(graph)
    assert _targets(graph, CALLS, "lib/u.rb") == {"lib/n.rb::method:N.f"}
    assert _targets(graph, CALLS, "lib/v.rb") == {"lib/c.rb::class:C"}
