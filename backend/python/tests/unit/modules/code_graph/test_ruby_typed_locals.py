"""Ruby receivers typed by `X.new`: a method's local (`u = User.new; u.save`) and an `@ivar` assigned anywhere in
the file (`@repo = Repo.new`, `@memo ||= Repo.new`), resolved through the constant lookup. A name bound any other way
in the scope is untyped."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import _get_parser
from app.modules.parsers.code_parser.lang_config import config_for_language
from app.modules.parsers.code_parser.languages import ruby

from .test_import_binding import _build, _targets
from .test_ruby_constant_calls import _repo

CALLS = RecordRelations.CALLS.value


def _table(source: bytes, *, method: bool) -> dict[str, str]:
    root = _get_parser(config_for_language("ruby")).parse(source).root_node
    if method:
        root = next(n for n in root.named_children if n.type == "method")
    table: dict[str, str] = {}
    ruby.type_table(root, source, table, None)
    return table


@pytest.mark.asyncio
async def test_locals_typed_by_new_and_ivars(graph, index_file) -> None:
    await _repo(index_file, {
        "lib/repo.rb": b"class Repo\n  def fetch\n    1\n  end\nend\n",
        "lib/user.rb": b"class User\n  def save\n    true\n  end\nend\n",
        "lib/admin_user.rb": b"module Admin\n  class User\n    def save\n      false\n    end\n  end\nend\n",
        "lib/service.rb": (b"class Service\n  def initialize\n    @repo = Repo.new\n  end\n\n  def run(params)\n"
                           b"    @repo.fetch\n    u = User.new\n    u.save\n    a = Admin::User.new\n    a.save\n  end\nend\n"),
    })
    await _build(graph)
    assert {"lib/repo.rb::method:Repo.fetch", "lib/user.rb::method:User.save",
            "lib/admin_user.rb::method:Admin.User.save"} <= _targets(graph, CALLS, "lib/service.rb")


@pytest.mark.asyncio
async def test_untyped_or_shadowed_locals_stay_untyped(graph, index_file) -> None:
    """A block parameter shadowing a typed name, a reassigned local and a params value give no typed edge."""
    await _repo(index_file, {
        "lib/user.rb": b"class User\n  def save\n    true\n  end\nend\n",
        "lib/s.rb": (b"class S\n  def run(params)\n    p = params[:x]\n    p.save\n    v = User.new\n    v = params[:y]\n"
                     b"    v.save\n    w = User.new\n    [1].each { |w| w.save }\n  end\nend\n"),
    })
    await _build(graph)
    assert "lib/user.rb::method:User.save" not in _targets(graph, CALLS, "lib/s.rb")


def test_a_method_table_types_new_locals_and_drops_every_other_binding() -> None:
    source = (b"def run(arg)\n  u = User.new\n  r = Admin::Repo.new(1)\n  e = User.new\n  w = User.new\n  m = User.new\n"
              b"  f = User.new\n  k = User.new\n  arg = User.new\n"
              b"  begin\n  rescue => e\n  end\n"
              b"  for w in [1] do\n    body = User.new\n  end\n"
              b"  m, z = 1, 2\n"
              b"  case 1\n  in {k:}\n  end\n"
              b"  f = 2\n"
              b"  @iv = User.new\nend\n")
    assert _table(source, method=True) == {"u": "User", "r": "Admin::Repo", "body": "User", "@iv": "User"}


def test_the_file_table_types_ivars_only_and_reads_memo_assignments() -> None:
    source = (b"class S\n  def a\n    @r = Repo.new\n    @memo ||= User.new\n    @n = 1\n    @n = Repo.new\n"
              b"    @c = Repo.new\n    @c += 1\n    loc = Repo.new\n  end\n\n  def b\n    @two = Repo.new\n  end\n\n"
              b"  def c\n    @two = User.new\n  end\nend\n")
    assert _table(source, method=False) == {"@r": "Repo", "@memo": "User"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("user", "instance"), [
    (b"class User\n  def self.find(x)\n    1\n  end\n  def self.active\n    []\n  end\n  def active\n    true\n  end\nend\n",
     "method:User.active#2"),
    (b"class User\n  def self.find(x)\n    1\n  end\n  def active\n    true\n  end\n  def self.active\n    []\n  end\nend\n",
     "method:User.active"),
], ids=["class-method-first", "instance-method-first"])
async def test_a_local_typed_by_new_reaches_instance_methods_only(graph, index_file, user, instance) -> None:
    """`u = User.new; u.active` is the instance `active` whichever is defined first, and `u.find` (only a
    `def self.find`) is a NoMethodError, so no edge (review F2)."""
    await _repo(index_file, {
        "a/user.rb": user,
        "a/c.rb": b"class C\n  def f\n    u = User.new\n    u.find(1)\n    u.active\n  end\nend\n",
    })
    await _build(graph)
    assert {t for t in _targets(graph, CALLS, "a/c.rb") if "::method:" in t} == {f"a/user.rb::{instance}"}


@pytest.mark.asyncio
async def test_a_local_assigned_another_class_call_is_untyped(graph, index_file) -> None:
    """`x = User.find(1)` returns whatever `find` returns, not a User (review N14)."""
    await _repo(index_file, {
        "lib/user.rb": b"class User\n  def self.find(x)\n    new\n  end\n  def save\n    true\n  end\nend\n",
        "lib/s.rb": b"class S\n  def run\n    x = User.find(1)\n    x.save\n  end\nend\n",
    })
    await _build(graph)
    assert "lib/user.rb::method:User.save" not in _targets(graph, CALLS, "lib/s.rb")
