"""Incremental builds equal full builds for the lookups that use no import edge: Ruby constants (lexical, top level,
reopened and compact classes, `extend`ed modules), Ruby receivers typed by `X.new`, and the JVM package scope (a
Kotlin object or type added to a package, a test root, a Java class moved between packages, a duplicate in another
module). The selection of what an incremental build re-resolves rests on the names a file refers to, so each step
re-projects the touched files, drops the deleted ones (passing the names they defined, as production does) and
compares the CALLS edges with a fresh full build."""
import pytest

from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.code_graph.deleted_files import defined_names
from app.modules.code_graph.edge_builder import build_code_graph_edges
from app.modules.parsers.code_parser import CodeFileParser
from app.modules.parsers.code_parser.lang_config import detect_language

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider

PARSER = CodeFileParser()
RB_CALLER = "class UsersController\n  def index\n    User.active\n    Admin::User.active\n  end\nend\n"
RB_ADMIN_CALLER = "module Admin\n  class UsersController\n    def index\n      User.active\n    end\n  end\nend\n"
SCEN = {
    "rb-add-class-method": [
        {"app/c.rb": RB_CALLER, "app/user.rb": "class User\n  def active\n  end\nend\n"},
        {"app/user.rb": "class User\n  def self.active\n  end\nend\n"},
        {"app/admin_user.rb": "module Admin\n  class User\n    def self.active\n    end\n  end\nend\n"},
        {"app/user.rb": None},
    ],
    "rb-lexical-shadow-added": [
        {"app/a.rb": RB_ADMIN_CALLER, "app/user.rb": "class User\n  def self.active\n  end\nend\n"},
        {"app/admin_user.rb": "module Admin\n  class User\n    def self.active\n    end\n  end\nend\n"},
        {"app/admin_user.rb": None},
    ],
    "rb-typed-local": [
        {"lib/s.rb": "class S\n  def run\n    u = User.new\n    u.save\n    @r = Repo.new\n  end\n  def go\n    @r.fetch\n  end\nend\n",
         "lib/user.rb": "class User\nend\n", "lib/repo.rb": "class Repo\nend\n"},
        {"lib/user.rb": "class User\n  def save\n  end\nend\n"},
        {"lib/repo.rb": "class Repo\n  def fetch\n  end\nend\n"},
        {"lib/user2.rb": "module Admin\n  class User\n    def save\n    end\n  end\nend\n"},
    ],
    "rb-extend-module": [
        {"lib/c.rb": "class C\n  def x\n    Svc.helper\n  end\nend\n", "lib/svc.rb": "class Svc\n  extend Helpers\nend\n"},
        {"lib/helpers.rb": "module Helpers\n  def helper\n  end\nend\n"},
    ],
    "kt-object-added": [
        {"svc/src/main/kotlin/com/acme/Use.kt": "package com.acme\nclass Use {\n  fun go(b: Box) { b.parseM(); Registry.register(b) }\n}\n",
         "svc/src/main/kotlin/com/acme/Box.kt": "package com.acme\nclass Box {\n  fun parseM() = 1\n}\n"},
        {"svc/src/main/kotlin/com/acme/Registry.kt": "package com.acme\nobject Registry {\n  fun register(b: Box) {}\n}\n"},
        {"svc/src/test/kotlin/com/acme/Box.kt": "package com.acme\nclass Box {\n  fun parseM() = 2\n}\n"},
        {"svc/src/test/kotlin/com/acme/Box.kt": None},
        {"svc/src/main/kotlin/com/acme/other/Box.kt": "package com.acme.other\nclass Box {\n  fun parseM() = 3\n}\n"},
    ],
    "rb-reopened-and-compact": [
        {"app/c.rb": "class C\n  def x\n    Acct.recent\n    a = Acct.new\n    a.save\n    Billing::Invoice.due\n  end\nend\n",
         "app/acct.rb": "class Acct\n  def save\n  end\nend\n"},
        {"app/acct_scopes.rb": "class Acct\n  def self.recent\n  end\nend\n"},
        {"app/invoice.rb": "class Billing::Invoice\n  def self.due\n  end\nend\n"},
        {"app/acct.rb": None},
    ],
    "java-move-package": [
        {"m/src/main/java/a/Use.java": "package a;\nclass Use {\n  void go() { Registry.register(); }\n}\n",
         "m/src/main/java/b/Registry.java": "package b;\nclass Registry {\n  static void register() {}\n}\n"},
        {"m/src/main/java/b/Registry.java": None,
         "m/src/main/java/a/Registry.java": "package a;\nclass Registry {\n  static void register() {}\n}\n"},
        {"n/src/main/java/a/Registry.java": "package a;\nclass Registry {\n  static void register() {}\n}\n"},
    ],
}


async def _project(graph: FakeGraphProvider, path: str, source: str) -> None:
    name = path.rsplit("/", 1)[-1]
    language = detect_language(name)
    container = PARSER.parse_to_blocks(source.encode(), name, path, language)
    graph.code_files[f"r:{path}"] = path
    graph.blobs[f"r:{path}"] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
    await write_code_file_blocks_to_graph(graph_provider=graph, context=BlockProjectionContext(
        org_id=ORG_ID, record_id=f"r:{path}", record_group_id=GROUP_ID, connector_id="c", language=language,
        file_path=path), block_containers=container)


async def _full(files: dict[str, str]) -> FakeGraphProvider:
    graph = FakeGraphProvider()
    for path, source in files.items():
        await _project(graph, path, source)
    await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID, record_group_id=GROUP_ID)
    return graph


def _calls(graph: FakeGraphProvider) -> set[tuple]:
    def name(ref: str) -> str:
        key = ref.split("/", 1)[1]
        block = graph.blocks.get(key)
        return f"{graph.code_files[block['recordId']]}::{block['qualifiedName']}" if block else graph.code_files.get(key, ref)
    return {(name(e["_from"]), name(e["_to"]), e.get("confidence")) for e in graph.code_edges("CALLS")}


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", sorted(SCEN))
async def test_an_incremental_build_matches_a_full_build(scenario: str) -> None:
    steps = SCEN[scenario]
    files = dict(steps[0])
    graph = await _full(files)
    seen = _calls(graph)
    for i, step in enumerate(steps[1:], 1):
        deleted, touched = set(), set()
        for path, source in step.items():
            if source is None:
                deleted |= await defined_names(graph, ORG_ID, f"r:{path}")
                await graph.delete_blocks_for_records([f"r:{path}"])
                for table in (graph.code_files, graph.blobs, graph.referenced_names):
                    table.pop(f"r:{path}", None)
                files.pop(path)
            else:
                files[path] = source
                await _project(graph, path, source)
                touched.add(f"r:{path}")
        await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                     touched_record_ids=touched, deleted_names=deleted, facts_source=graph)
        got = _calls(graph)
        assert got == _calls(await _full(files)), f"step {i}"
        seen |= got
    assert seen, "the scenario builds some edge"
