"""`LoadSkillTool` — the level-2 progressive-disclosure tool — must resolve
and stage a loaded skill's bundle (its own `SKILL.md` plus every bundled
resource, and transitively every skill it `requires`) via the injected
`SkillBundleResolver`/`SkillMaterializer` (see `bundle.py`) so the next
fresh coding sandbox receives them at `skills/<name>/<path>` (see
`input_staging.py`'s `add_staged_skill_resources` and the builtin
`office-utils`/`docx`/`pptx` packs this exists for)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.core.types import ToolResult
from app.agent_loop_lib.modules.providers.skills.base import (
    Skill,
    SkillFilter,
    SkillInUseError,
    SkillMetadata,
    matches_filter,
)
from app.agent_loop_lib.modules.providers.skills.bundle import SkillBundle
from app.agent_loop_lib.modules.providers.skills.loader import render_skill_md
from app.agent_loop_lib.tools.builtin.data.skills import (
    LoadSkillResourceTool,
    LoadSkillTool,
    SkillManageTool,
    SkillSearchTool,
    SkillsListTool,
)
from app.agent_loop_lib.tools.builtin.sandbox import input_staging
from app.agent_loop_lib.tools.builtin.sandbox.input_staging import (
    peek_staged_skill_resources,
)


def _tool_result(content: object, *, is_error: bool = False) -> ToolResult:
    return ToolResult(tool_call_id="call-1", name="tool", content=content, is_error=is_error)


@pytest.fixture(autouse=True)
def _reset_staged_skill_resources():
    token = input_staging._staged_skill_resources.set(None)
    yield
    input_staging._staged_skill_resources.reset(token)


def _skill(name: str, *, requires: list[str] | None = None, resources: dict[str, list[str]] | None = None) -> Skill:
    return Skill(
        metadata=SkillMetadata(name=name, description=f"use {name}", requires=requires or []),
        body=f"# {name}\n\ninstructions",
        resources=resources or {},
    )


def _skill_md_bytes(skill: Skill) -> bytes:
    return render_skill_md(skill).encode("utf-8")


class _FakeSkillManager:
    """Implements just the surface `SkillBundleResolver`/`LoadSkillTool`
    depend on: `activate_skill` (full body) and `get_resources` (bulk read,
    mirroring `SkillManager.get_resources` -> `SkillReader.get_resources`)."""

    def __init__(self, skills: dict[str, Skill], resources: dict[str, dict[str, str]] | None = None) -> None:
        self._skills = skills
        self._resources = resources or {}

    async def activate_skill(self, name: str, session_id: str | None = None) -> Skill:
        skill = self._skills.get(name)
        if skill is None:
            raise RegistryError(f"Skill {name!r} not found")
        return skill

    async def get_resources(self, name: str) -> dict[str, str]:
        return dict(self._resources.get(name, {}))


class TestLoadSkillStagesResources:
    async def test_stages_the_skills_own_skill_md_even_with_no_bundled_resources(self) -> None:
        """SKILL.md itself always travels with the bundle (fixes problem 6
        in the plan: a skill whose scripts read sibling files relative to
        SKILL.md, or that tells the model to `cat` a reference, has
        something to read) — a "no resources" skill is not a staging no-op."""
        skill = _skill("docx")
        manager = _FakeSkillManager({"docx": skill})
        tool = LoadSkillTool(manager)

        result = await tool.execute(name="docx")

        assert result.success
        assert peek_staged_skill_resources() == {"skills/docx/SKILL.md": _skill_md_bytes(skill)}

    async def test_stages_the_skills_own_resources(self) -> None:
        skill = _skill("office-utils", resources={"scripts": ["scripts/unpack.py", "scripts/pack.py"]})
        manager = _FakeSkillManager(
            {"office-utils": skill},
            {"office-utils": {"scripts/unpack.py": "print('unpack')", "scripts/pack.py": "print('pack')"}},
        )
        tool = LoadSkillTool(manager)

        result = await tool.execute(name="office-utils")

        assert result.success
        staged = peek_staged_skill_resources()
        assert staged == {
            "skills/office-utils/SKILL.md": _skill_md_bytes(skill),
            "skills/office-utils/scripts/unpack.py": b"print('unpack')",
            "skills/office-utils/scripts/pack.py": b"print('pack')",
        }

    async def test_stages_transitively_required_skills_resources(self) -> None:
        office_utils = _skill("office-utils", resources={"scripts": ["scripts/unpack.py"]})
        docx = _skill("docx", requires=["office-utils"])
        manager = _FakeSkillManager(
            {"office-utils": office_utils, "docx": docx},
            {"office-utils": {"scripts/unpack.py": "print('unpack')"}},
        )
        tool = LoadSkillTool(manager)

        result = await tool.execute(name="docx")

        assert result.success
        staged = peek_staged_skill_resources()
        assert staged == {
            "skills/docx/SKILL.md": _skill_md_bytes(docx),
            "skills/office-utils/SKILL.md": _skill_md_bytes(office_utils),
            "skills/office-utils/scripts/unpack.py": b"print('unpack')",
        }

    async def test_requires_cycle_does_not_infinite_loop(self) -> None:
        a = _skill("a", requires=["b"], resources={"scripts": ["scripts/a.py"]})
        b = _skill("b", requires=["a"], resources={"scripts": ["scripts/b.py"]})
        manager = _FakeSkillManager(
            {"a": a, "b": b},
            {"a": {"scripts/a.py": "a"}, "b": {"scripts/b.py": "b"}},
        )
        tool = LoadSkillTool(manager)

        result = await tool.execute(name="a")

        assert result.success
        staged = peek_staged_skill_resources()
        assert staged == {
            "skills/a/SKILL.md": _skill_md_bytes(a),
            "skills/a/scripts/a.py": b"a",
            "skills/b/SKILL.md": _skill_md_bytes(b),
            "skills/b/scripts/b.py": b"b",
        }

    async def test_missing_required_skill_is_skipped_not_fatal(self) -> None:
        docx = _skill("docx", requires=["missing-skill"])
        manager = _FakeSkillManager({"docx": docx})
        tool = LoadSkillTool(manager)

        result = await tool.execute(name="docx")

        assert result.success
        assert result.data["name"] == "docx"
        assert peek_staged_skill_resources() == {"skills/docx/SKILL.md": _skill_md_bytes(docx)}

    async def test_unknown_skill_returns_error_without_staging(self) -> None:
        manager = _FakeSkillManager({})
        tool = LoadSkillTool(manager)

        result = await tool.execute(name="nonexistent")

        assert result.success
        assert "error" in result.data
        assert not peek_staged_skill_resources()

    async def test_output_includes_sandbox_root_not_root_dir(self) -> None:
        skill = _skill("docx")
        manager = _FakeSkillManager({"docx": skill})
        tool = LoadSkillTool(manager)

        result = await tool.execute(name="docx")

        assert result.data["sandbox_root"] == "skills/docx"
        assert "root_dir" not in result.data
        assert "working directory" in result.data["sandbox_note"]


class TestLoadSkillToolInjectedDependencies:
    """`LoadSkillTool` depends on the `SkillMaterializer` protocol, not a
    concrete implementation — it must not import `input_staging` at all
    (Dependency Inversion, and the seam a future `VfsSkillMaterializer`
    swaps into via `skills_wiring.register_skill_tools`)."""

    async def test_does_not_import_input_staging_module(self) -> None:
        import app.agent_loop_lib.tools.builtin.data.skills as skills_module

        assert not hasattr(skills_module, "add_staged_skill_resources")

    async def test_uses_the_injected_materializer_instead_of_the_default(self) -> None:
        skill = _skill("office-utils", resources={"scripts": ["scripts/unpack.py"]})
        manager = _FakeSkillManager(
            {"office-utils": skill}, {"office-utils": {"scripts/unpack.py": "print('unpack')"}},
        )

        class _RecordingMaterializer:
            def __init__(self) -> None:
                self.materialized: list[SkillBundle] = []

            async def materialize(self, bundles: list[SkillBundle]) -> None:
                self.materialized.extend(bundles)

        materializer = _RecordingMaterializer()
        tool = LoadSkillTool(manager, materializer=materializer)

        await tool.execute(name="office-utils")

        assert peek_staged_skill_resources() is None  # default StagingSkillMaterializer never ran
        assert [b.name for b in materializer.materialized] == ["office-utils"]
        assert materializer.materialized[0].mount_path == "skills/office-utils"
        assert materializer.materialized[0].files["scripts/unpack.py"] == b"print('unpack')"


class TestSkillManageToolDeleteGuard:
    async def test_in_use_delete_returns_error_output(self) -> None:
        manager = AsyncMock()
        manager.delete = AsyncMock(side_effect=SkillInUseError(
            "pdf-extractor",
            used_by_agents=[{"id": "a1", "name": "Support Bot"}],
            required_by_skills=[],
        ))
        tool = SkillManageTool(manager)
        result = await tool.execute(action="delete", name="pdf-extractor")
        assert result.success is False
        assert "pdf-extractor" in (result.error or "")
        assert "agent" in (result.error or "").lower()


class TestSkillManageToolConflicts:
    """A store write that no longer matches the skill it read is reported, never raised
    out of the tool and never reported as done."""

    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("write_resource", {"action": "write_file", "path": "n.md", "file_content": "x"}),
            ("remove_resource", {"action": "remove_file", "path": "n.md"}),
            ("delete", {"action": "delete"}),
            ("rollback", {"action": "rollback", "version": "1.0.0"}),
        ],
    )
    async def test_a_conflict_is_an_error_output(self, method: str, args: dict) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        manager = AsyncMock()
        setattr(manager, method, AsyncMock(side_effect=SkillConflictError("deploy", current_updated_at=0)))
        result = await SkillManageTool(manager).execute(name="deploy", **args)
        assert result.success is False
        assert "was modified" in (result.error or "")


class TestSkillToolSummaries:
    """`display_name`/`summarize_args`/`summarize_result` are what let old
    (pre-summary) and new persisted `MessagePart`s render sensible chat
    timeline labels without a schema change — see the "Skill activity UX"
    plan. The one invariant that matters most: a skill's full Markdown
    `body` (or a resource file's `content`) must never leak into a
    summary, since those are exactly what these summaries exist to hide
    from the collapsed timeline."""

    def test_load_skill_args_and_result_summaries(self) -> None:
        tool = LoadSkillTool(manager=object())
        assert tool.display_name == "Loaded skill"
        assert tool.summarize_args({"name": "docx"}) == "Loading skill docx"

        body = "# docx\n\nvery long instructions " * 50
        result = _tool_result({"name": "docx", "body": body, "resources": {}})
        summary = tool.summarize_result({"name": "docx"}, result)
        assert summary == "Loaded skill docx"
        assert body not in summary

    def test_load_skill_result_summary_flags_deprecation(self) -> None:
        tool = LoadSkillTool(manager=object())
        result = _tool_result({"name": "old-skill", "body": "...", "deprecated": True})
        assert tool.summarize_result({"name": "old-skill"}, result) == "Loaded skill old-skill (deprecated)"

    def test_load_skill_result_summary_surfaces_unknown_skill_without_body(self) -> None:
        tool = LoadSkillTool(manager=object())
        result = _tool_result({"error": "Unknown skill: 'nope'."})
        assert tool.summarize_result({"name": "nope"}, result) == "Unknown skill: 'nope'."

    def test_load_skill_result_summary_surfaces_execution_error(self) -> None:
        tool = LoadSkillTool(manager=object())
        result = _tool_result("boom", is_error=True)
        assert tool.summarize_result({"name": "docx"}, result) == "boom"

    def test_load_skill_resource_summaries_never_contain_file_content(self) -> None:
        tool = LoadSkillResourceTool(manager=object())
        assert tool.display_name == "Loaded skill file"
        assert tool.summarize_args({"name": "docx", "path": "scripts/unpack.py"}) == "Loading docx/scripts/unpack.py"

        file_body = "print('unpack')" * 100
        result = _tool_result({"name": "docx", "path": "scripts/unpack.py", "content": file_body})
        summary = tool.summarize_result({"name": "docx", "path": "scripts/unpack.py"}, result)
        assert summary == "Loaded docx/scripts/unpack.py"
        assert file_body not in summary

    def test_skill_search_summaries(self) -> None:
        tool = SkillSearchTool(manager=object())
        assert tool.display_name == "Searched skills"
        assert tool.summarize_args({"query": "pdf"}) == 'Searching skills: "pdf"'

        result = _tool_result({"matches": [{"name": "pdf-extractor"}, {"name": "docx"}]})
        summary = tool.summarize_result({"query": "pdf"}, result)
        assert summary == 'Found 2 skills matching "pdf"'

    def test_skill_search_result_summary_singular(self) -> None:
        tool = SkillSearchTool(manager=object())
        result = _tool_result({"matches": [{"name": "docx"}]})
        assert tool.summarize_result({"query": "docx"}, result) == 'Found 1 skill matching "docx"'

    def test_skills_list_summaries(self) -> None:
        tool = SkillsListTool(manager=object())
        assert tool.display_name == "Listed skills"
        assert tool.summarize_args({}) == "Listing skills"
        assert tool.summarize_args({"category": "devops"}) == "Listing skills (category=devops)"

        result = _tool_result({"skills": [{"name": "docx"}, {"name": "pptx"}], "count": 2})
        assert tool.summarize_result({}, result) == "Found 2 skills"

    def test_skill_manage_create_summaries(self) -> None:
        tool = SkillManageTool(manager=object())
        assert tool.display_name == "Managed skill"
        args = {"action": "create", "name": "docx", "body": "long body " * 50}
        assert tool.summarize_args(args) == "Creating skill docx"

        result = _tool_result({"name": "docx", "created": True, "category": None})
        summary = tool.summarize_result(args, result)
        assert summary == "Created skill docx"
        assert "long body" not in summary

    def test_skill_manage_rollback_and_health_summaries(self) -> None:
        tool = SkillManageTool(manager=object())

        rollback_args = {"action": "rollback", "name": "docx", "version": "v2"}
        rollback_result = _tool_result({"name": "docx", "rolled_back_to": "v2", "version": "v2"})
        assert tool.summarize_result(rollback_args, rollback_result) == "Rolled back skill docx to v2"

        health_args = {"action": "health", "name": "docx"}
        health_result = _tool_result({"name": "docx", "recommended_action": "keep", "reason": "used often"})
        assert tool.summarize_result(health_args, health_result) == "Skill docx health check: keep"

    def test_skill_manage_result_summary_surfaces_execution_error(self) -> None:
        tool = SkillManageTool(manager=object())
        args = {"action": "delete", "name": "docx"}
        result = _tool_result("Skill 'docx' not found, or lives in a read-only root", is_error=True)
        assert tool.summarize_result(args, result) == "Skill 'docx' not found, or lives in a read-only root"


class _CatalogManager:
    """`list_skills` over a fixed catalog using the REAL `matches_filter`, so a
    filter-semantics regression fails here instead of only in production."""

    def __init__(self, metadatas: list[SkillMetadata]) -> None:
        self._metadatas = metadatas

    async def list_skills(self, filt: SkillFilter | None = None) -> list[SkillMetadata]:
        if filt is None:
            return list(self._metadatas)
        return [m for m in self._metadatas if matches_filter(m, filt)]


class TestSkillsListBlankFilters:
    """A blank optional filter must mean "unfiltered", not "match the empty
    string". Models routinely emit `""` rather than omitting an optional
    parameter; the observed payload
    `{"category": "", "subcategory": "", "tags": ["pdf"], "status": "active"}`
    returned 0 skills against a catalog holding two matching ones, because
    `matches_filter` compared every skill's real category against `""`."""

    @staticmethod
    def _catalog() -> list[SkillMetadata]:
        return [
            SkillMetadata(
                name="pdf", description="pdf things",
                category="documents", subcategory="pdf", tags=["pdf", "pdfkit"],
            ),
            SkillMetadata(
                name="file-conversion", description="convert things",
                category="documents", subcategory="conversion", tags=["conversion", "pdf"],
            ),
            SkillMetadata(
                name="data-analysis", description="analyze things",
                category="data", subcategory="analysis", tags=["pandas"],
            ),
        ]

    async def test_blank_category_and_subcategory_do_not_empty_the_catalog(self) -> None:
        tool = SkillsListTool(_CatalogManager(self._catalog()))
        out = await tool.execute(category="", subcategory="", tags=["pdf"], status="active")
        assert out.success is True
        assert out.data["count"] == 2
        assert sorted(s["name"] for s in out.data["skills"]) == ["file-conversion", "pdf"]

    async def test_blank_tag_entries_are_dropped_rather_than_matched(self) -> None:
        tool = SkillsListTool(_CatalogManager(self._catalog()))
        out = await tool.execute(tags=[""])
        assert out.data["count"] == 3

    async def test_real_filters_still_narrow(self) -> None:
        tool = SkillsListTool(_CatalogManager(self._catalog()))
        out = await tool.execute(category="data")
        assert [s["name"] for s in out.data["skills"]] == ["data-analysis"]


class _ResourceManager:
    def __init__(self, content: str | bytes) -> None:
        self._content = content

    async def load_resource(self, name: str, path: str) -> str | bytes:
        return self._content


class TestLoadSkillResourceIsCapped:
    async def test_a_large_text_file_returns_its_start_and_where_the_rest_is(self) -> None:
        from app.agent_loop_lib.tools.builtin.data.skills import (
            RESOURCE_CONTENT_MAX_CHARS,
        )

        content = "x" * (RESOURCE_CONTENT_MAX_CHARS + 10)
        out = await LoadSkillResourceTool(_ResourceManager(content)).execute(name="deck", path="references/big.md")

        assert out.success is True
        assert out.data["content"] == content[:RESOURCE_CONTENT_MAX_CHARS]
        assert out.data["truncated"] is True and out.data["characters"] == len(content)
        assert "skills/deck/references/big.md" in out.data["note"]

    async def test_a_text_file_within_the_cap_is_returned_whole(self) -> None:
        out = await LoadSkillResourceTool(_ResourceManager("print('hi')")).execute(name="deck", path="scripts/run.py")
        assert out.data == {"name": "deck", "path": "scripts/run.py", "content": "print('hi')"}

    async def test_exactly_the_cap_is_whole_and_one_more_is_cut(self) -> None:
        from app.agent_loop_lib.tools.builtin.data.skills import (
            RESOURCE_CONTENT_MAX_CHARS,
        )

        at_cap = "y" * RESOURCE_CONTENT_MAX_CHARS
        out = await LoadSkillResourceTool(_ResourceManager(at_cap)).execute(name="deck", path="notes.md")
        assert out.data == {"name": "deck", "path": "notes.md", "content": at_cap}

        over = at_cap + "z"
        out = await LoadSkillResourceTool(_ResourceManager(over)).execute(name="deck", path="notes.md")
        assert out.data["truncated"] is True and out.data["content"] == at_cap

    async def test_multi_byte_text_is_cut_on_characters_not_bytes(self) -> None:
        from app.agent_loop_lib.tools.builtin.data.skills import (
            RESOURCE_CONTENT_MAX_CHARS,
        )

        content = "日本語😀" * 17_500  # 70,000 characters, far more bytes
        out = await LoadSkillResourceTool(_ResourceManager(content)).execute(name="deck", path="notes.md")

        assert out.data["characters"] == 70_000
        assert len(out.data["content"]) == RESOURCE_CONTENT_MAX_CHARS
        assert content.startswith(out.data["content"])
        out.data["content"].encode("utf-8")  # whole characters: no half of a surrogate pair or a code point


class TestLoadSkillResourceOfABinaryFile:
    async def test_the_model_gets_where_it_is_not_its_bytes(self) -> None:
        import json

        pptx = b"PK\x03\x04" + bytes(range(256)) * 64
        tool = LoadSkillResourceTool(_ResourceManager(pptx))

        out = await tool.execute(name="deck", path="assets/template.pptx")

        assert out.success is True
        assert out.data["binary"] is True and out.data["size"] == len(pptx)
        assert "content" not in out.data
        assert "skills/deck/assets/template.pptx" in out.data["note"]
        json.dumps(out.data)  # nothing binary goes into the model's context
        summary = tool.summarize_result({"name": "deck", "path": "assets/template.pptx"}, _tool_result(out.data))
        assert summary == "Loaded deck/assets/template.pptx"


class _UnreadableFilesManager(_FakeSkillManager):
    """A manager whose skill loads but whose files cannot be read now, as a pinned run's reads say so."""

    async def get_resources(self, name: str) -> dict[str, str | bytes]:
        raise RegistryError(f"The files of skill {name!r} can't be read right now; try again shortly")


class TestLoadSkillWhenItsFilesCannotBeRead:
    async def test_the_model_reads_a_tool_error_and_nothing_is_staged(self) -> None:
        skill = _skill("deck")
        tool = LoadSkillTool(_UnreadableFilesManager({"deck": skill}, {"deck": {"notes.md": "x"}}))

        out = await tool.execute(name="deck")

        assert out.success is True
        assert out.data == {"error": "The files of skill 'deck' can't be read right now; try again shortly"}
        assert not peek_staged_skill_resources()

    @pytest.mark.parametrize(
        "message",
        ["Skill 'deck' is no longer available to this run", "The files of skill 'deck' can't be read right now; try again shortly"],
    )
    async def test_a_withdrawn_or_unreadable_skill_is_named_as_such_not_as_unknown(self, message: str) -> None:
        manager = AsyncMock()
        manager.activate_skill.side_effect = RegistryError(message)
        out = await LoadSkillTool(manager).execute(name="deck")
        assert out.data == {"error": message}

    async def test_a_skill_not_assigned_still_reads_as_unknown(self) -> None:
        manager = AsyncMock()
        manager.activate_skill.side_effect = RegistryError("Skill 'deck' is not assigned to this agent")
        out = await LoadSkillTool(manager).execute(name="deck")
        assert out.data == {"error": "Unknown skill: 'deck'."}


class TestWhenThisConversationCannotRunCode:
    """Without code execution nothing a skill bundles can be used: the tools say so rather than point at a sandbox."""

    async def test_load_skill_says_the_bundled_files_cant_be_used(self) -> None:
        skill = _skill("deck", resources={"assets": ["assets/template.pptx"]})
        manager = _FakeSkillManager({"deck": skill}, {"deck": {"assets/template.pptx": "x"}})

        without = await LoadSkillTool(manager, code_execution=False).execute(name="deck")
        with_code = await LoadSkillTool(manager).execute(name="deck")

        assert "Code execution is not available" in without.data["sandbox_note"]
        assert "tell the user" in without.data["sandbox_note"]
        assert with_code.data["sandbox_note"].startswith("Bundled files are available to run_code")

    async def test_a_skill_with_no_files_keeps_the_usual_note(self) -> None:
        manager = _FakeSkillManager({"plain": _skill("plain")})

        result = await LoadSkillTool(manager, code_execution=False).execute(name="plain")

        assert result.data["sandbox_note"].startswith("Bundled files are available to run_code")

    async def test_load_skill_resource_does_not_say_a_binary_file_is_in_the_sandbox(self) -> None:
        manager = AsyncMock()
        manager.load_resource.return_value = b"PK"

        without = await LoadSkillResourceTool(manager, code_execution=False).execute(name="deck", path="assets/t.pptx")
        with_code = await LoadSkillResourceTool(manager).execute(name="deck", path="assets/t.pptx")

        assert "in the sandbox" not in without.data["note"]
        assert "Code execution is not available" in without.data["note"]
        assert "in the sandbox at skills/deck/assets/t.pptx" in with_code.data["note"]
