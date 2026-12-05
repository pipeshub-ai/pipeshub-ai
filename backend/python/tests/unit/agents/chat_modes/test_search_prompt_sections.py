"""``edition_services.search_prompt_sections``: named paragraphs of the knowledge-search mode text a request may
replace. The default replaces nothing, so the text is byte for byte what the switches alone give; a named
replacement changes only its paragraph; an unknown name changes nothing; an empty text drops the paragraph."""

from __future__ import annotations

import itertools

import pytest

from app import edition_services
from app.agents.chat_modes import internal_search_prompt as prompt
from app.agents.chat_modes import setup
from app.agents.chat_modes.internal_search_prompt import (
    CONFLICTS_SECTION,
    OTHER_SOURCES_SECTION,
    REPLACEABLE_SECTIONS,
    SECOND_VALUE_SECTION,
    internal_search_instructions,
)
from app.agents.chat_modes.policy import (
    AGENT_POLICY,
    INTERNAL_SEARCH_POLICY,
    WEB_SEARCH_POLICY,
)
from app.agents.chat_modes.setup import apply_mode_instructions

_SWITCHES = list(itertools.product((False, True), repeat=3))


def _text(sections=None, *, composition=True, thorough=True, entity_tools=False) -> str:
    return internal_search_instructions(
        composition=composition, thorough=thorough, entity_tools=entity_tools, sections=sections,
    )


def test_the_default_replaces_nothing() -> None:
    assert dict(edition_services.search_prompt_sections({})) == {}


@pytest.mark.parametrize(("composition", "thorough", "entity_tools"), _SWITCHES)
def test_no_sections_is_the_text_of_the_switches(composition: bool, thorough: bool, entity_tools: bool) -> None:
    plain = internal_search_instructions(composition=composition, thorough=thorough, entity_tools=entity_tools)
    for sections in (None, {}, {"unknown": "x"}):
        assert _text(sections, composition=composition, thorough=thorough, entity_tools=entity_tools) == plain


def test_each_section_replaces_its_own_paragraph_only() -> None:
    plain = _text()
    defaults = {
        OTHER_SOURCES_SECTION: prompt._SEEK_OTHER_VERSIONS,
        CONFLICTS_SECTION: prompt._RESOLVE_CONFLICTS,
        SECOND_VALUE_SECTION: prompt._SECOND_VALUE,
    }
    assert set(defaults) == REPLACEABLE_SECTIONS
    for name, default in defaults.items():
        replaced = _text({name: "REPLACED."})
        assert default in plain and default not in replaced and "REPLACED." in replaced
        assert replaced == plain.replace(default, "REPLACED.")


def test_an_empty_section_drops_its_paragraph() -> None:
    dropped = _text({OTHER_SOURCES_SECTION: "", CONFLICTS_SECTION: "", SECOND_VALUE_SECTION: ""})
    assert prompt._SEEK_OTHER_VERSIONS not in dropped
    assert prompt._RESOLVE_CONFLICTS not in dropped and prompt._SECOND_VALUE not in dropped
    assert "\n\n\n" not in dropped and not dropped.endswith("\n")
    assert prompt._COMPOSE in dropped


def test_without_composition_the_other_sources_paragraph_is_still_replaceable() -> None:
    assert _text({OTHER_SOURCES_SECTION: "R."}, composition=False).endswith("\n\nR.")


def test_the_request_state_reaches_the_extension_point_and_its_sections_are_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    def sections(context):  # noqa: ANN202
        seen.append(context)
        return {CONFLICTS_SECTION: "REPLACED CONFLICT TEXT."}

    monkeypatch.setattr(edition_services, "search_prompt_sections", sections)
    monkeypatch.setattr(setup, "answer_composition_rules_enabled", lambda: True)
    state: dict[str, object] = {"instructions": "base"}
    apply_mode_instructions(state, INTERNAL_SEARCH_POLICY)
    assert seen == [state]
    assert "REPLACED CONFLICT TEXT." in str(state["instructions"])
    assert prompt._RESOLVE_CONFLICTS not in str(state["instructions"])


def test_other_modes_do_not_ask_the_extension_point(monkeypatch: pytest.MonkeyPatch) -> None:
    def sections(context):  # noqa: ANN202
        raise AssertionError("only the knowledge-search mode reads sections")

    monkeypatch.setattr(edition_services, "search_prompt_sections", sections)
    for policy in (WEB_SEARCH_POLICY, AGENT_POLICY):
        assert policy.system_prompt_key != "internal_search"
        apply_mode_instructions({"instructions": "base"}, policy)
