"""What the durable loop's wrap-up is told about a PipesHub run: which tools save, and the files named for the card."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.wrap_rules import requested_by, wrap_rules
from harness_core.engines.outcome.deliverable import requested_files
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
write a page about the outage: timeline.md has the times""".splitlines()
_FILES: dict[str, tuple[str, ...]] = {
    "save it as summary.md": ("summary.md",),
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


def test_the_rules_know_which_tools_save() -> None:
    rules = _rules()
    assert [rules.saves(n) for n in ("run_code", "artifacts__save_artifact", "jira__save_artifact")] == [True, True, False]
    assert rules.saves("artifacts__update_artifact") and rules.saves("artifacts__promote_artifact")
    assert rules.can_save


@pytest.mark.parametrize(
    ("name", "args", "status", "content", "saved"),
    [
        ("run_code", {"code": "open(os.environ['OUTPUT_DIR']+'/a', 'w')"}, "ok", '{"exit_code": 0}', True),
        ("run_code", {"code": "Packer.toBuffer(d); process.env.OUTPUT_DIR"}, "ok", '{"exit_code": 1}', False),
        ("run_code", {"code": "process.env.OUTPUT_DIR"}, "error", "the sandbox rejected it", False),
        ("run_code", {"code": "print(sum(rows))"}, "ok", '{"exit_code": 1}', None),
        ("artifacts__save_artifact", {}, "ok", '{"success": true}', True),
        ("artifacts__save_artifact", {}, "error", '{"success": false, "error": "not a Word file"}', False),
        ("artifacts__save_artifact", {}, "ok", '{"success": false}', False),
        ("jira__search", {}, "error", "", None),
    ],
)
def test_a_save_attempt_is_told_from_a_script_that_only_computes(
    name: str, args: dict[str, str], status: str, content: str, saved: bool | None
) -> None:
    assert _rules().attempt(name, args, status, content) is saved


def test_a_run_with_no_tool_that_saves_cannot_save() -> None:
    class _None(_Registry):
        def names(self) -> list[str]:
            return ["jira__search"]

    assert not wrap_rules(_None(), pricing_model="gpt-4o").can_save  # type: ignore[arg-type]


def test_a_sub_agent_owes_its_parent_an_answer_not_a_file() -> None:
    run: RunContext = _Run("save report.md", sub_agent=object())  # type: ignore[assignment]
    assert requested_by(minimal_run_spec(), run) == ()
