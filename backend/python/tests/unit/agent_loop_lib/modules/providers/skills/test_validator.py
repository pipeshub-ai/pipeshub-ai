"""`SkillValidator.validate_resource_path`/`validate_resource_budget` — the
single source of truth every bundled-resource write path (graph store,
filesystem store, the package importer, the REST `resource` route, and
`skill_manage`) calls before persisting a resource, so a traversal/absolute
path can never reach `_upload_staged_files` at sandbox-upload time."""

from __future__ import annotations

import pytest

from app.agent_loop_lib.modules.providers.skills.validator import (
    MAX_RESOURCE_FILE_BYTES,
    MAX_RESOURCE_PATH_LENGTH,
    SkillFormatError,
    SkillValidator,
)


@pytest.fixture
def validator() -> SkillValidator:
    return SkillValidator()


class TestValidateResourcePath:
    @pytest.mark.parametrize(
        "path",
        [
            "scripts/unpack.py",
            "scripts/lib/util.py",
            "forms.md",
            "ooxml/schemas/a.xsd",
            "a" * 10,
        ],
    )
    def test_accepts_normal_relative_paths(self, validator: SkillValidator, path: str) -> None:
        validator.validate_resource_path(path)  # must not raise

    @pytest.mark.parametrize(
        "path",
        [
            "../a",
            "../../etc/passwd",
            "scripts/../../etc/passwd",
            "..",
        ],
    )
    def test_rejects_traversal_segments(self, validator: SkillValidator, path: str) -> None:
        with pytest.raises(SkillFormatError, match="traversal"):
            validator.validate_resource_path(path)

    def test_rejects_absolute_paths(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="relative"):
            validator.validate_resource_path("/etc/passwd")

    def test_rejects_backslashes(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="forward slashes"):
            validator.validate_resource_path("a\\b")

    def test_rejects_skill_md(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="reserved"):
            validator.validate_resource_path("SKILL.md")

    def test_rejects_empty_string(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="non-empty"):
            validator.validate_resource_path("")

    def test_rejects_non_string(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="non-empty"):
            validator.validate_resource_path(None)

    def test_rejects_over_length_path(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="character limit"):
            validator.validate_resource_path("a" * (MAX_RESOURCE_PATH_LENGTH + 1))

    def test_rejects_control_characters(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="control characters"):
            validator.validate_resource_path("scripts/a\x00b.py")


class TestValidateResourceBudget:
    def test_accepts_resources_within_limits(self, validator: SkillValidator) -> None:
        validator.validate_resource_budget({"scripts/a.py": "print(1)"})  # must not raise

    def test_accepts_empty_resources(self, validator: SkillValidator) -> None:
        validator.validate_resource_budget({})  # must not raise

    def test_rejects_a_single_file_over_the_per_file_cap(self, validator: SkillValidator) -> None:
        oversized = "x" * (MAX_RESOURCE_FILE_BYTES + 1)
        with pytest.raises(SkillFormatError, match="per-file limit"):
            validator.validate_resource_budget({"assets/big.bin": oversized})

    def test_rejects_totals_over_the_per_skill_cap_even_if_no_single_file_is_over(
        self, validator: SkillValidator
    ) -> None:
        chunk = "x" * (MAX_RESOURCE_FILE_BYTES // 2)
        resources = {f"assets/chunk-{i}.bin": chunk for i in range(11)}
        with pytest.raises(SkillFormatError, match="per-skill limit"):
            validator.validate_resource_budget(resources)


class TestPathsTheHarnessWouldReadAsAnother:
    @pytest.mark.parametrize(
        "path",
        ["scripts/a\x7fb.py", "scripts/a\x85b.py", "scripts/\u202egnp.exe", "scripts/a\u2066b.py"],
    )
    def test_rejects_del_c1_and_bidi_controls(self, validator: SkillValidator, path: str) -> None:
        with pytest.raises(SkillFormatError, match="control characters"):
            validator.validate_resource_path(path)

    def test_rejects_a_path_not_in_nfc_form(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="NFC"):
            validator.validate_resource_path("notes/cafe\u0301.md")
        validator.validate_resource_path("notes/caf\u00e9.md")  # must not raise

    def test_rejects_skill_md_in_any_case(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="reserved"):
            validator.validate_resource_path("skill.MD")

    def test_rejects_a_path_deeper_than_the_harness_mounts(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="deeper"):
            validator.validate_resource_path("/".join(["d"] * 40))

    def test_rejects_two_paths_that_differ_only_by_case_or_form(self, validator: SkillValidator) -> None:
        with pytest.raises(SkillFormatError, match="differ only"):
            validator.validate_resource_sizes({"assets/Deck.pptx": 1, "assets/deck.pptx": 1})
        with pytest.raises(SkillFormatError, match="differ only"):
            validator.validate_resource_sizes({"caf\u00e9.md": 1, "cafe\u0301.md": 1})


class TestHarnessLimits:
    def test_skill_md_counts_towards_the_per_skill_cap(self, validator: SkillValidator) -> None:
        from unittest.mock import patch

        with patch("app.agent_loop_lib.modules.providers.skills.validator.MAX_SKILL_RESOURCE_BYTES", 20):
            validator.validate_resource_sizes({"a.bin": 10}, skill_md_bytes=10)
            with pytest.raises(SkillFormatError, match="per-skill limit"):
                validator.validate_resource_sizes({"a.bin": 10}, skill_md_bytes=11)
            with pytest.raises(SkillFormatError, match="per-skill limit"):
                validator.validate_resource_budget({"a.md": "a"}, skill_md="x" * 20)

    def test_caps_the_file_count_with_skill_md_as_one_of_them(self, validator: SkillValidator) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import (
            MAX_RESOURCE_FILES,
        )
        from harness_core.skills.types import SkillBundleLimits

        assert MAX_RESOURCE_FILES + 1 == SkillBundleLimits().max_files
        validator.validate_resource_sizes({f"f{i}": 0 for i in range(MAX_RESOURCE_FILES)})
        with pytest.raises(SkillFormatError, match="at most"):
            validator.validate_resource_sizes({f"f{i}": 0 for i in range(MAX_RESOURCE_FILES + 1)})

    def test_the_env_can_lower_the_caps_but_not_raise_them_past_the_harness(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.validator import (
            resource_limits,
        )
        from harness_core.skills.types import SkillBundleLimits

        harness = SkillBundleLimits()
        assert resource_limits(1 << 40, 1 << 40) == (harness.max_file_bytes, harness.max_total_bytes)
        assert resource_limits(1024, 2048) == (1024, 2048)
        assert resource_limits(0, -5) == (1, 1)


class TestBoundaries:
    """The exact limits, and paths that look like others."""

    def test_a_file_of_exactly_the_per_file_cap_is_accepted_and_one_byte_more_is_not(
        self, validator: SkillValidator,
    ) -> None:
        validator.validate_resource_sizes({"assets/deck.pptx": MAX_RESOURCE_FILE_BYTES})
        with pytest.raises(SkillFormatError, match="per-file limit"):
            validator.validate_resource_sizes({"assets/deck.pptx": MAX_RESOURCE_FILE_BYTES + 1})

    def test_text_counts_in_utf8_bytes_not_characters(self, validator: SkillValidator) -> None:
        from unittest.mock import patch

        text = "é" * 6  # 6 characters, 12 bytes
        with patch("app.agent_loop_lib.modules.providers.skills.validator.MAX_RESOURCE_FILE_BYTES", 10):
            with pytest.raises(SkillFormatError, match="12 bytes"):
                validator.validate_resource_budget({"notes.md": text})
            validator.validate_resource_budget({"notes.md": "e" * 10})

    @pytest.mark.parametrize("mark", ["​", "‎", "‏", "؜", "﻿"])
    def test_rejects_marks_that_show_nothing(self, validator: SkillValidator, mark: str) -> None:
        with pytest.raises(SkillFormatError, match="invisible"):
            validator.validate_resource_path(f"scripts/run{mark}.py")

    def test_keeps_the_joiners_some_scripts_spell_words_with(self, validator: SkillValidator) -> None:
        validator.validate_resource_path("notes/می‌خواهم.md")  # ZWNJ (Persian)

    def test_depth_32_is_accepted_and_pins_and_33_is_not(self, validator: SkillValidator) -> None:
        from harness_core.skills.types import validate_skill_files

        deepest = "/".join(["d"] * 31 + ["f.md"])
        validator.validate_resource_path(deepest)
        # Every path the validator accepts is one a run can pin.
        assert deepest in validate_skill_files({"SKILL.md": b"x", deepest: b"y"})
        with pytest.raises(SkillFormatError, match="deeper"):
            validator.validate_resource_path("/".join(["d"] * 32 + ["f.md"]))

    @pytest.mark.parametrize("path", ["skill.MD", "Skill.md", "SKILL.md"])
    def test_root_skill_md_in_any_case_is_reserved_but_a_nested_one_is_a_file(
        self, validator: SkillValidator, path: str,
    ) -> None:
        with pytest.raises(SkillFormatError, match="reserved"):
            validator.validate_resource_path(path)
        validator.validate_resource_path(f"docs/{path}")
