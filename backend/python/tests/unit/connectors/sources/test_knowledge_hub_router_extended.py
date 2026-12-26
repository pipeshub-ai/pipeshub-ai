"""Extended tests for knowledge_hub_router utility functions and kb_router utilities."""

import pytest
from fastapi import HTTPException

from app.connectors.sources.localKB.api.knowledge_hub_router import (
    _get_enum_values,
    _parse_comma_separated_str,
    _parse_date_range,
    _parse_size_range,
    _validate_enum_values,
    _validate_uuid_format,
)
from app.connectors.sources.localKB.api.kb_router import (
    _parse_comma_separated_str as kb_parse_comma,
)


# ===========================================================================
# _get_enum_values
# ===========================================================================

class TestGetEnumValues:
    def test_basic_enum(self):
        from enum import Enum

        class Color(Enum):
            RED = "red"
            GREEN = "green"

        result = _get_enum_values(Color)
        assert result == {"red", "green"}


# ===========================================================================
# _validate_enum_values
# ===========================================================================

class TestValidateEnumValues:
    def test_none_returns_none(self):
        assert _validate_enum_values(None, {"a", "b"}, "test") is None

    def test_empty_list_returns_none(self):
        assert _validate_enum_values([], {"a", "b"}, "test") is None

    def test_an_invalid_value_is_refused(self):
        """Dropping it would apply a filter the caller never asked for,
        returning a *wider* result set that looks like a correct answer."""
        with pytest.raises(HTTPException) as caught:
            _validate_enum_values(["valid", "invalid"], {"valid"}, "test")
        assert caught.value.status_code == 400
        assert "invalid" in caught.value.detail

    def test_all_invalid_values_are_refused(self):
        with pytest.raises(HTTPException) as caught:
            _validate_enum_values(["x", "y"], {"a", "b"}, "test")
        assert caught.value.status_code == 400

    def test_all_valid(self):
        result = _validate_enum_values(["a", "b"], {"a", "b", "c"}, "test")
        assert result == ["a", "b"]


# ===========================================================================
# _parse_comma_separated_str (knowledge_hub_router)
# ===========================================================================

class TestParseCommaSeparatedStr:
    def test_none(self):
        assert _parse_comma_separated_str(None) is None

    def test_empty(self):
        assert _parse_comma_separated_str("") is None

    def test_single(self):
        assert _parse_comma_separated_str("value") == ["value"]

    def test_multiple(self):
        result = _parse_comma_separated_str("a, b, c")
        assert result == ["a", "b", "c"]

    def test_empty_items_filtered(self):
        result = _parse_comma_separated_str("a,,b, ,c")
        assert result == ["a", "b", "c"]

    def test_too_many_items(self):
        items = ",".join([str(i) for i in range(101)])
        with pytest.raises(HTTPException):
            _parse_comma_separated_str(items)


# ===========================================================================
# _parse_comma_separated_str (kb_router)
# ===========================================================================

class TestKBParseCommaSeparatedStr:
    def test_none(self):
        assert kb_parse_comma(None) is None

    def test_basic(self):
        assert kb_parse_comma("a,b,c") == ["a", "b", "c"]

    def test_empty_string(self):
        assert kb_parse_comma("") is None


# ===========================================================================
# _validate_uuid_format
# ===========================================================================

class TestValidateUuidFormat:
    def test_none_passes(self):
        _validate_uuid_format(None, "test")  # Should not raise

    def test_valid_uuid(self):
        _validate_uuid_format("550e8400-e29b-41d4-a716-446655440000", "test")

    def test_knowledge_base_app_id(self):
        """KB apps now use UUID format, not knowledgeBase_ prefix"""
        kb_uuid = "550e8400-e29b-41d4-a716-446655440072"
        _validate_uuid_format(kb_uuid, "test")

    def test_invalid_format(self):
        with pytest.raises(HTTPException):
            _validate_uuid_format("not-a-uuid", "test")

    def test_partial_uuid(self):
        with pytest.raises(HTTPException):
            _validate_uuid_format("550e8400-e29b-41d4", "test")


# ===========================================================================
# _parse_date_range
# ===========================================================================

class TestParseDateRange:
    def test_none(self):
        assert _parse_date_range(None) is None

    def test_empty(self):
        assert _parse_date_range("") is None

    def test_gte_only(self):
        result = _parse_date_range("gte:1000000000000")
        assert result == {"gte": 1000000000000}

    def test_lte_only(self):
        result = _parse_date_range("lte:2000000000000")
        assert result == {"lte": 2000000000000}

    def test_both(self):
        result = _parse_date_range("gte:1000000000000,lte:2000000000000")
        assert result == {"gte": 1000000000000, "lte": 2000000000000}

    def test_invalid_timestamp(self):
        with pytest.raises(HTTPException):
            _parse_date_range("gte:not_a_number")

    def test_negative_timestamp(self):
        with pytest.raises(HTTPException):
            _parse_date_range("gte:-1")

    def test_too_large_timestamp(self):
        with pytest.raises(HTTPException):
            _parse_date_range("gte:99999999999999")

    def test_gte_greater_than_lte(self):
        with pytest.raises(HTTPException):
            _parse_date_range("gte:2000000000000,lte:1000000000000")

    @pytest.mark.parametrize("value", ["abc", "invalid:123", "1700000000000", "gte", "gte:1,2024-01-01"])
    def test_a_part_without_a_bound_is_refused_not_ignored(self, value):
        with pytest.raises(HTTPException) as refused:
            _parse_date_range(value)
        assert refused.value.status_code == 400
        assert refused.value.detail.startswith("Invalid date filter. Use gte:<time>")


# ===========================================================================
# _parse_size_range
# ===========================================================================

class TestParseSizeRange:
    def test_none(self):
        assert _parse_size_range(None) is None

    def test_empty(self):
        assert _parse_size_range("") is None

    def test_gte_only(self):
        result = _parse_size_range("gte:1024")
        assert result == {"gte": 1024}

    def test_lte_only(self):
        result = _parse_size_range("lte:1048576")
        assert result == {"lte": 1048576}

    def test_both(self):
        result = _parse_size_range("gte:1024,lte:1048576")
        assert result == {"gte": 1024, "lte": 1048576}

    def test_negative_size(self):
        with pytest.raises(HTTPException):
            _parse_size_range("gte:-1")

    def test_too_large_size(self):
        with pytest.raises(HTTPException):
            _parse_size_range("gte:2099511627776")  # > 1TB

    def test_invalid_value(self):
        with pytest.raises(HTTPException):
            _parse_size_range("gte:not_number")

    def test_gte_greater_than_lte(self):
        with pytest.raises(HTTPException):
            _parse_size_range("gte:2000,lte:1000")

    @pytest.mark.parametrize("value", ["abc", "invalid:123", "1024", "gte:1,big"])
    def test_a_part_without_a_bound_is_refused_not_ignored(self, value):
        with pytest.raises(HTTPException) as refused:
            _parse_size_range(value)
        assert refused.value.status_code == 400
        assert refused.value.detail.startswith("Invalid size filter. Use gte:<bytes>")
