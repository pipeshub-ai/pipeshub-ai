"""What the durable loop's wrap-up is told about a PipesHub run: which tools save, and the files named for the card."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.wrap_rules import requested_by, wrap_rules
from harness_core.engines.outcome import deliverable
from harness_core.engines.outcome.deliverable import (
    MAX_PARSED_REQUEST,
    requested_files,
)
from harness_core.kernel.durable.wrap import SaveAttempt
from harness_core.testing.run_spec import minimal_run_spec

if TYPE_CHECKING:
    from app.harness.assembly.context import RunContext

_PATHS = {
    "artifacts__save_artifact": "/tools/artifacts/save_artifact",
    "artifacts__update_artifact": "/tools/artifacts/update_artifact",
    "artifacts__promote_artifact": "/tools/artifacts/promote_artifact",
    "artifacts__list_artifacts": "/tools/artifacts/list_artifacts",
    "jira__save_artifact": "/tools/jira/save_artifact",
    "jira__search": "/tools/jira/search",
}


class _Registry:
    def path_for_name(self, name: str) -> str | None:
        return _PATHS.get(name)

    def names(self) -> list[str]:
        return ["run_code", *_PATHS]


class _Run:
    run_id = "run-1"

    def __init__(self, query: str, sub_agent: object = None) -> None:
        self.query, self.sub_agent = query, sub_agent


def _rules() -> Any:  # noqa: ANN401
    return wrap_rules(_Registry(), pricing_model="gpt-4o")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("request_text", "names"),
    [
        ("save the letter as reply.md", ("reply.md",)),
        ("draft reply.md. Also save the answer as answer.json in this shape", ("reply.md", "answer.json")),
        ("write report.md and figures.json", ("report.md", "figures.json")),
        ("save a.csv, b.csv and c.csv", ("a.csv", "b.csv", "c.csv")),
        ("write report.md, then check django.utils.html", ("report.md",)),
        ("what does config.json say?", ()),
        ("make a file about it", ()),
    ],
)
def test_every_file_the_request_names_is_owed_and_none_is_guessed(request_text: str, names: tuple[str, ...]) -> None:
    assert requested_files(request_text) == names


# Each request with the files the person named for making; ``()``: none, and naming one would be a false claim.
_NO_FILE = """make sure you check package.json
summarize report.pdf
what does config.json say about retries?
Give me a summary of contract.pdf
write a summary of report.pdf
Write me a short summary of Q3-report.pdf in bullet points
create a table comparing plan-a.xlsx and plan-b.xlsx
generate a list of the risks in audit.docx
prepare me for tomorrow's meeting using agenda.docx
Make a list of open questions from notes.md
draft a reply to the customer based on policy.pdf
Write an answer to Priya that explains what is in pricing.xlsx
explain the output of results.csv
why does the export in data.csv have empty rows?
is the output in summary.txt correct?
put the totals from sales.xlsx in a table here
create a Jira ticket about the broken link in README.md
write a SQL query that loads users.csv
write an email to Tom and attach nothing; the figures are in budget.xlsx
who last edited handbook.docx?
compare a.pdf and b.pdf
answer in a table
give me a table of open tickets
Save me time: what is new in changelog.md?
can you generate three interview questions from resume.pdf
translate letter.docx to German
find the file budget.xlsx and tell me the total
Create a chart of the revenue column of sales.csv
make this paragraph from intro.md shorter
How do I write a file in Python?
give me the link to a document about travel
give me the name of the person who owns a document called Travel policy
do not create a file, just answer: what is in plan.md?
Don't write report.md again, just tell me the cap
Fasse bericht.pdf zusammen
R\u00e9sume le fichier contrat.pdf
Write back the total you put in report.md
What did you put in report.md?
The report.md you generated has a wrong total. Which source did you use?
Did you save it as report.md?
you were asked to write report.md; how long did it take
write this up as a Word document like the template, old.docx
explain it as a PDF would, going by terms.docx
write me a summary of the call, as notes.md describes it
give me a summary of the report: notes.md is the source
write a page about the outage: timeline.md has the times
Write a summary as guide.md describes.
Draft the email as `tone.md` suggests
save the figures as layout.docx would have them""".splitlines()
_FILES: dict[str, tuple[str, ...]] = {
    "save it as summary.md": ("summary.md",),
    "Save the numbers as totals.csv with a header row": ("totals.csv",),
    "Write a report that lists the risks and save it as risks.md": ("risks.md",),
    "Write a report on Q3 churn and save it as churn.docx": ("churn.docx",),
    "Export the open tickets to tickets.csv": ("tickets.csv",),
    "Turn this into deck.pptx": ("deck.pptx",),
    "Call the file handover.md": ("handover.md",),
    "send me a file named totals.csv with the totals": ("totals.csv",),
    "Convert notes.md to notes.pdf": ("notes.pdf",),
    "Produce a one-page brief (brief.pdf) for the board": ("brief.pdf",),
    "Create two files: answer.json and reply.md": ("answer.json", "reply.md"),
    "Create:\n- answer.json\n- reply.md": ("answer.json", "reply.md"),
    "Write your answer to `answer.json`.": ("answer.json",),
    'Save the table as "Q3 report.xlsx"': ("Q3 report.xlsx",),
    "Save the chart as chart.png": ("chart.png",),
    "Generate the diagram as flow.svg": ("flow.svg",),
    "Write a script fetch.py that downloads the list": ("fetch.py",),
    "save the settings as config.yaml": ("config.yaml",),
    "Read input.csv and write output.csv with the totals": ("output.csv",),
    "Using data.xlsx, create summary.md": ("summary.md",),
    "Create summary.md from data.xlsx and notes.pdf": ("summary.md",),
    "Write summary.md, using figures.csv for the numbers": ("summary.md",),
    "save a.csv and b.csv, based on c.csv": ("a.csv", "b.csv"),
    "Save the summary as r\u00e9sum\u00e9.md": ("r\u00e9sum\u00e9.md",),
    "Update report.md with the new cap": ("report.md",),
}
# Asked for, and left unnamed on the card: another language, or a phrasing not plain enough to claim.
_SILENT = (
    "I need the results in results.xlsx", "Schreibe einen Bericht und speichere ihn als bericht.docx",
    "Erstelle eine Datei zusammenfassung.md", "In report.md, add a section on risks",
    "make the title in report.md bigger",
)


@pytest.mark.parametrize("request_text", [*_NO_FILE, *_SILENT])
def test_no_file_is_named_unless_the_request_plainly_asks_for_it(request_text: str) -> None:
    assert requested_files(request_text) == ()


@pytest.mark.parametrize(("request_text", "names"), _FILES.items())
def test_a_plain_save_phrase_names_its_files(request_text: str, names: tuple[str, ...]) -> None:
    assert requested_files(request_text) == names


_WRITES = {"code": "open(os.environ['OUTPUT_DIR']+'/a.md', 'w')"}
_FILE = {"artifact_id": "art-1", "name": "a.md", "version": 1, "visibility": "VISIBLE"}


def _ran(**data: object) -> str:
    return json.dumps({"exit_code": 0, **data})


def test_the_rules_know_which_tools_save() -> None:
    rules = _rules()
    assert [rules.saves(n) for n in ("run_code", "artifacts__save_artifact", "jira__save_artifact")] == [True, True, False]
    assert rules.saves("artifacts__update_artifact") and rules.saves("artifacts__promote_artifact")
    assert rules.can_save


@pytest.mark.parametrize(
    ("name", "args", "status", "content", "saved"),
    [
        ("run_code", _WRITES, "ok", _ran(artifacts=[_FILE]), SaveAttempt(True, ("a.md",))),
        # A registered file counts whatever the script calls its folder.
        ("run_code", {"code": "open(out, 'w')"}, "ok", _ran(artifacts=[_FILE]), SaveAttempt(True, ("a.md",))),
        # Exit code 0 and the store took nothing, or only part: the file is not saved.
        ("run_code", _WRITES, "ok", _ran(artifacts=[], artifact_errors=[{"file": "a.md"}]), SaveAttempt(False)),
        ("run_code", _WRITES, "ok", _ran(artifacts=[_FILE], artifact_errors=[{"file": "b.md"}]),
         SaveAttempt(False, ("a.md",))),
        # Nothing registered and nothing failed: no attempt to judge (a listing of the folder, a path, a staged file).
        ("run_code", _WRITES, "ok", _ran(artifacts=[]), None),
        ("run_code", _WRITES, "ok", _ran(artifacts=["/out/a.md"]), None),
        ("run_code", _WRITES, "ok", _ran(artifacts=[{**_FILE, "visibility": "STAGING"}]), None),
        ("run_code", _WRITES, "ok", "shortened beyond reading", None),
        ("run_code", _WRITES, "ok", '{"exit_code": 1}', SaveAttempt(False)),
        ("run_code", _WRITES, "error", "the sandbox rejected it", SaveAttempt(False)),
        ("run_code", {"code": "print(sum(rows))"}, "ok", '{"exit_code": 1}', None),
        ("artifacts__save_artifact", {}, "ok", json.dumps({"success": True, **_FILE}), SaveAttempt(True, ("a.md",))),
        ("artifacts__save_artifact", {}, "ok", json.dumps({"success": True, **_FILE, "visibility": "STAGING"}), None),
        ("artifacts__save_artifact", {}, "ok", '{"success": true}', None),
        ("artifacts__save_artifact", {}, "error", '{"success": false, "error": "not a Word file"}', SaveAttempt(False)),
        ("artifacts__save_artifact", {}, "ok", '{"success": false}', SaveAttempt(False)),
        ("jira__search", {}, "error", "", None),
    ],
)
def test_saved_means_a_file_the_call_registered(
    name: str, args: dict[str, str], status: str, content: str, saved: SaveAttempt | None
) -> None:
    assert _rules().attempt(name, args, status, content) == saved


def test_a_run_with_no_tool_that_saves_cannot_save() -> None:
    class _None(_Registry):
        def names(self) -> list[str]:
            return ["jira__search"]

    assert not wrap_rules(_None(), pricing_model="gpt-4o").can_save  # type: ignore[arg-type]


def test_a_sub_agent_owes_its_parent_an_answer_not_a_file() -> None:
    run: RunContext = _Run("save report.md", sub_agent=object())  # type: ignore[assignment]
    assert requested_by(minimal_run_spec(), run) == ()


@pytest.mark.parametrize(
    ("request_text", "names"),
    [
        ("Write a summary as guide.md covers.", ()),
        ("Write a summary as notes.md describes it", ()),
        ("Draft it as brief.md and plan.md describe.", ()),
        ("Save the summary same as template.xlsx to report.docx", ()),
        ("make it the same layout as template.xlsx", ()),
        # Left unnamed on purpose: nothing says the second is a file to make rather than one to follow.
        ("Save the summary in the same layout as template.xlsx to report.docx", ()),
        ("Save it as totals.csv with a header row", ("totals.csv",)),
        ("just save it as notes.md, please", ("notes.md",)),
        ("save the answer as a.md and b.md.", ("a.md", "b.md")),
    ],
)
def test_after_as_a_name_is_claimed_only_when_nothing_could_be_said_about_it(
    request_text: str, names: tuple[str, ...]
) -> None:
    assert requested_files(request_text) == names


def test_a_request_too_long_to_read_cheaply_names_no_file() -> None:
    ask = "save it as report.md"
    assert requested_files(ask.rjust(MAX_PARSED_REQUEST)) == ("report.md",)
    assert requested_files(ask.rjust(MAX_PARSED_REQUEST + 1)) == ()


class _Counted(str):
    """A sentence that counts the characters copied out of it."""

    copied: list[int]

    def __getitem__(self, key: Any) -> str:  # noqa: ANN401
        piece = super().__getitem__(key)
        self.copied.append(len(piece))
        return piece


def test_the_parse_copies_no_more_of_a_sentence_the_more_files_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    copied: list[int] = []

    def split(text: str) -> list[str]:
        sentence = _Counted(text)
        sentence.copied = copied
        return [sentence]

    monkeypatch.setattr(deliverable, "_SENTENCE", SimpleNamespace(split=split))
    text = "save it as a.md and " * 900

    assert requested_files(text) == ("a.md",)
    # A fixed window before each "as", never the whole of what came before it.
    assert sum(copied) <= 900 * 64


@pytest.mark.parametrize("lead", ["save", "save it as", "save (", "save a.md"])
def test_a_long_run_of_spaces_is_read_once(lead: str) -> None:
    # Two adjacent parts of a pattern that both take spaces would make this take tens of seconds.
    assert requested_files(f"{lead}{' ' * 19_000}q") == (("a.md",) if lead.endswith(".md") else ())
