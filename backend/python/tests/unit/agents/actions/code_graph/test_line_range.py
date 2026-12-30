"""`_parse_line_range`: the line ranges `read_code` accepts, in the forms models write them."""
import pytest

from app.agents.actions.code_graph.read import _parse_line_range


@pytest.mark.parametrize(
    ("lines", "span"),
    [
        ("40-80", (40, 80)),
        ("40", (40, 40)),
        ("[40, 80]", (40, 80)),
        ("[40-80]", (40, 80)),
        ("40, 80", (40, 80)),
        (" 40 - 80 ", (40, 80)),
        ("[ 40 ]", (40, 40)),
    ],
)
def test_the_forms_models_send_parse_to_one_span(lines: str, span: tuple[int, int]) -> None:
    assert _parse_line_range(lines) == span


@pytest.mark.parametrize("lines", ["", None, "80-40", "0-5", "40-", "-40", "a-b", "40-80-90", "[40, 80, 90]", "40 80", "40:80"])
def test_anything_else_is_refused(lines: str | None) -> None:
    assert _parse_line_range(lines) is None
