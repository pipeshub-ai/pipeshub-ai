"""Ruby calls on a constant (`User.active`, `Admin::User.active`, `Formatting.money`) and `User.new`: the class or
module the constant names by Ruby's lookup (the enclosing namespaces outward, then the top level; `::X` the top
level only), then a class-level method of it (`def self.`, `class << self`, a superclass's, an `extend`ed module's,
any of a module's). All blocks of one constant (a class reopened in another file) are one class."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code

from .test_import_binding import _build, _targets
from .test_ruby_calls import _confidence

CALLS = RecordRelations.CALLS.value

RB = {
    "lib/formatting.rb": b"module Formatting\n  module_function\n\n  def money(c)\n    c\n  end\nend\n",
    "lib/fmt.rb": b"module Fmt\n  def self.fmt(x)\n    x\n  end\nend\n",
    "lib/other.rb": b"class Other\n  def self.fmt(x)\n    1\n  end\nend\n",
    "lib/helpers.rb": b"module Helpers\n  def helper_x\n    1\n  end\nend\n",
    "lib/inc.rb": b"module Inc\n  def inc_only\n    1\n  end\nend\n",
    "app/models/base_record.rb": b"class BaseRecord\n  def self.find_by_slug(s)\n    s\n  end\n\n  def save\n    true\n  end\nend\n",
    "app/models/user.rb": (b"class User < BaseRecord\n  extend Helpers\n  include Inc\n\n  class << self\n    def active\n"
                           b"      1\n    end\n  end\n\n  def name\n    'u'\n  end\nend\n"),
    "app/models/admin/user.rb": b"module Admin\n  class User\n    def self.active\n      []\n    end\n  end\nend\n",
    "app/c.rb": (b"class C\n  def index\n    User.active\n    User.find_by_slug(1)\n    User.helper_x\n    Formatting.money(1)\n"
                 b"    Fmt.fmt(1)\n    Admin::User.active\n  end\n\n  def negatives\n    User.name\n    User.save\n"
                 b"    User.where(1)\n    ActiveRecord::Base.connection\n    User.inc_only\n  end\nend\n"),
    "app/admin_c.rb": (b"module Admin\n  class AdminC\n    def index\n      User.active\n    end\n\n    def top\n"
                       b"      ::User.active\n    end\n  end\nend\n"),
}


def _callers(graph, target: str) -> set[str]:
    """The qualified names of the blocks with a CALLS edge to *target* (`path::qualifiedName`)."""
    out = set()
    for edge in graph.code_edges(CALLS):
        doc = graph.blocks.get(edge["_to"].partition("/")[2])
        if doc and f"{graph.code_files[doc['recordId']]}::{doc['qualifiedName']}" == target:
            out.add(graph.blocks[edge["_from"].split("/", 1)[1]]["qualifiedName"])
    return out


async def _repo(index_file, files: dict[str, bytes]) -> None:
    for i, (path, src) in enumerate(files.items()):
        await index_file(f"r{i}", path, src, "ruby")


@pytest.mark.asyncio
async def test_a_constant_receiver_reaches_class_level_methods(graph, index_file) -> None:
    await _repo(index_file, RB)
    await _build(graph)
    assert {
        "app/models/user.rb::method:User.active", "app/models/base_record.rb::method:BaseRecord.find_by_slug",
        "lib/helpers.rb::method:Helpers.helper_x", "lib/formatting.rb::method:Formatting.money",
        "lib/fmt.rb::method:Fmt.fmt", "app/models/admin/user.rb::method:Admin.User.active",
    } <= _targets(graph, CALLS, "app/c.rb")
    assert set(_confidence(graph, "app/c.rb").values()) == {"INFERRED"}


@pytest.mark.asyncio
async def test_a_bare_constant_is_looked_up_lexically_and_colons_mean_the_top_level(graph, index_file) -> None:
    await _repo(index_file, RB)
    await _build(graph)
    assert _callers(graph, "app/models/admin/user.rb::method:Admin.User.active") >= {"method:Admin.AdminC.index"}
    assert "method:Admin.AdminC.top" not in _callers(graph, "app/models/admin/user.rb::method:Admin.User.active")
    assert "method:Admin.AdminC.top" in _callers(graph, "app/models/user.rb::method:User.active")


@pytest.mark.asyncio
async def test_a_constant_receiver_never_reaches_instance_methods_included_ones_or_other_classes(graph, index_file) -> None:
    """`User.name` / `User.save` are instance methods, `inc_only` comes from an `include` (instance side only),
    `User.where` is the library's, `Fmt.fmt` is never Other's."""
    await _repo(index_file, RB)
    await _build(graph)
    got = _targets(graph, CALLS, "app/c.rb")
    assert not got & {"app/models/user.rb::method:User.name", "app/models/base_record.rb::method:BaseRecord.save",
                      "lib/other.rb::method:Other.fmt", "lib/inc.rb::method:Inc.inc_only"}


@pytest.mark.asyncio
async def test_a_class_method_beside_a_same_named_instance_method(graph, index_file) -> None:
    await _repo(index_file, {
        "a/user.rb": b"class User\n  def active\n    1\n  end\n\n  def self.active\n    2\n  end\nend\n",
        "a/c.rb": b"class CA\n  def x\n    User.active\n  end\nend\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "a/c.rb") == {"a/user.rb::method:User.active#2"}
    assert any("static" in s.modifiers for s in parse_code(b"def self.active\nend\n", "ruby").symbols)


@pytest.mark.asyncio
async def test_a_class_reopened_in_another_file_is_one_constant(graph, index_file) -> None:
    await _repo(index_file, {
        "b/acct.rb": b"class Acct\n  def save\n    1\n  end\nend\n",
        "b/acct_scopes.rb": b"class Acct\n  def self.recent\n    []\n  end\nend\n",
        "b/c.rb": b"class CB\n  def x\n    Acct.recent\n    a = Acct.new\n    a.save\n  end\nend\n",
    })
    await _build(graph)
    got = _targets(graph, CALLS, "b/c.rb")
    assert {"b/acct_scopes.rb::method:Acct.recent", "b/acct.rb::method:Acct.save"} <= got
    assert {t for t in got if "::class:" in t} == {"b/acct.rb::class:Acct"}   # `Acct.new`: one of its blocks, stably


@pytest.mark.asyncio
async def test_a_class_method_defined_in_two_files_of_one_class_goes_to_the_nearest(graph, index_file) -> None:
    """A reopened `User` defining `def self.x` in two files: the one nearest the caller, by path (review N1)."""
    one = b"class User\n  def self.x\n    1\n  end\nend\n"
    await _repo(index_file, {"app/a/user.rb": one, "lib/b/user.rb": one,
                             "app/a/c.rb": b"class C\n  def f\n    User.x\n  end\nend\n"})
    await _build(graph)
    assert _targets(graph, CALLS, "app/a/c.rb") == {"app/a/user.rb::method:User.x"}


def test_a_compact_class_is_named_by_its_last_constant_under_its_namespace() -> None:
    symbols = parse_code(b"class Billing::Invoice < Base\n  def self.due\n  end\nend\n", "ruby").symbols
    assert {(s.kind, s.parent_chain, s.name) for s in symbols if s.name} == {
        ("class", ("Billing",), "Invoice"), ("method", ("Billing", "Invoice"), "due")}


@pytest.mark.asyncio
async def test_a_compact_class_is_reached_by_its_path_and_from_its_namespace_only(graph, index_file) -> None:
    await _repo(index_file, {
        "c/invoice.rb": b"class Billing::Invoice\n  def self.due\n    1\n  end\nend\n",
        "c/c.rb": (b"module Billing\n  class Job\n    def x\n      Invoice.due\n    end\n  end\nend\n\n"
                   b"class CC\n  def y\n    Billing::Invoice.due\n  end\n\n  def z\n    Invoice.due\n  end\nend\n"),
    })
    await _build(graph)
    # Never CC.z: a top-level `Invoice` is a NameError.
    assert _callers(graph, "c/invoice.rb::method:Billing.Invoice.due") == {"method:Billing.Job.x", "method:CC.y"}


@pytest.mark.asyncio
async def test_a_nested_class_is_never_reached_bare_from_outside(graph, index_file) -> None:
    await _repo(index_file, {
        "d/outer.rb": b"class Outer2\n  class Inner2\n    def self.go\n    end\n  end\nend\n",
        "d/c.rb": b"class CD\n  def x\n    Inner2.go\n  end\nend\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "d/c.rb") == set()


@pytest.mark.asyncio
async def test_a_same_file_constant_call_stays_extracted(graph, index_file) -> None:
    await _repo(index_file, {
        "e/top.rb": b"class Top\n  def self.t\n  end\nend\n",
        "e/c.rb": (b"module Ns\n  class Top\n    def self.t\n    end\n  end\n\n  class CE\n    def x\n      ::Top.t\n    end\n\n"
                   b"    def y\n      Top.t\n    end\n  end\nend\n"),
    })
    await _build(graph)
    assert _confidence(graph, "e/c.rb") == {"e/top.rb::method:Top.t": "INFERRED", "e/c.rb::method:Ns.Top.t": "EXTRACTED"}


@pytest.mark.asyncio
async def test_new_names_the_class_by_the_constant_lookup(graph, index_file) -> None:
    """`User.new` beside an `Admin::User` elsewhere is the top-level User (the name ladder saw two and gave up), and
    inside `module Admin` it is Admin::User."""
    await _repo(index_file, {
        "lib/user.rb": b"class User\nend\n",
        "lib/admin_user.rb": b"module Admin\n  class User\n  end\nend\n",
        "lib/s.rb": b"class S\n  def a\n    User.new\n  end\nend\n",
        "lib/admin_s.rb": b"module Admin\n  class S2\n    def a\n      User.new\n    end\n  end\nend\n",
        "lib/q.rb": b"class Q\n  def a\n    Admin::User.new\n  end\nend\n",
    })
    await _build(graph)
    assert _confidence(graph, "lib/s.rb") == {"lib/user.rb::class:User": "INFERRED"}
    assert _confidence(graph, "lib/admin_s.rb") == {"lib/admin_user.rb::class:Admin.User": "INFERRED"}
    assert _confidence(graph, "lib/q.rb") == {"lib/admin_user.rb::class:Admin.User": "EXTRACTED"}   # a written path
