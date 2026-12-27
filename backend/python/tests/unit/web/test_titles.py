"""A web source's title reaches the reader without the markup its page or search API put in it."""

import pytest

from app.web.fetch.parsers import parse_body
from app.web.fetch.remote import markdown_page
from app.web.search._parse import web_result
from app.web.titles import plain_title
from tests.support.cpu_budget import thread_cpu

LABEL = '<content styleCode="bold">METFORMIN tablets, for oral use <br/>Initial U.S. Approval: 1995</content>'
PLAIN = "METFORMIN tablets, for oral use Initial U.S. Approval: 1995"


@pytest.mark.parametrize(
    ("title", "shown"),
    [
        (LABEL, PLAIN),
        ("The <b>best</b>  plan\n today", "The best plan today"),
        ("How List<String> differs from List<Integer>", "How List<String> differs from List<Integer>"),
        ("Effect at p < 0.05 and x > 3", "Effect at p < 0.05 and x > 3"),
        ("H<sub>2</sub>O and COVID-<b>19</b>", "H2O and COVID-19"),
        ("HTML <b> vs <strong>", "HTML <b> vs <strong>"),
        ("<p>First</p><p>Second</p> line<br>two<br />three", "First Second line two three"),
        ("<b>Bold <i>and</i> more</b>", "Bold and more"),
        ("<b>Outer <b>inner</b> tail</b>", "Outer inner tail"),
        ("<b>Kept</b> and a <b> left open", "Kept and a <b> left open"),
        ("HTML vs </b>", "HTML vs </b>"),
        ("HTML <b> vs </b>", "HTML vs"),
        ("List</String> and </b>stray", "List</String> and </b>stray"),
        ("<b>Kept</b> then </b>", "Kept then </b>"),
        ("", ""),
    ],
)
def test_markup_goes_and_text_stays(title: str, shown: str) -> None:
    assert plain_title(title) == shown


def test_a_long_run_of_open_tags_is_read_once() -> None:
    title = "<b> " * 20_000
    assert plain_title(title) == " ".join(["<b>"] * 20_000)


def test_search_hits_and_fetched_pages_have_plain_titles() -> None:
    assert web_result("s", "https://fda.gov", LABEL, "").title == PLAIN
    assert markdown_page("https://fda.gov", "Some text.", LABEL, "s").title == PLAIN


def test_a_title_escaped_in_the_page_is_plain_too() -> None:
    escaped = LABEL.replace("<", "&lt;").replace(">", "&gt;")
    body = f"<html><head><title>{escaped}</title></head><body><p>Some readable text here.</p></body></html>"
    assert parse_body("text/html", body.encode(), url="https://fda.gov").title == PLAIN


@pytest.mark.parametrize(("line", "title"), [
    ("## Plan for C# ##  ", "Plan for C#"),
    ("# a # b #", "a # b"),
    ("# ###", "#"),
])
def test_a_page_without_a_title_takes_its_first_heading(line: str, title: str) -> None:
    assert markdown_page("https://a.example", f"intro\n\n{line}\n\ntext", "", "s").title == title


def test_a_long_run_of_spaces_in_a_heading_is_read_in_linear_time() -> None:
    with thread_cpu() as cpu:
        assert markdown_page("https://a.example", "# a" + " " * 2_500 + "x", "", "s").title.startswith("a")
    assert cpu.seconds < 5, "trying every end of the heading takes over 10 s"
