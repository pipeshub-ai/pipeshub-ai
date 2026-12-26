"""A .log file a source labels text/csv is read as text, not as a table.

Jira stores the mime the uploader's client sent; a comma-heavy log arrives as text/csv. Read as CSV,
every blank line starts a new "table" with its own header-detection, header-generation and summary
calls: one log made 287 header-detection calls and hit the 30-minute indexing limit on every attempt.
"""

from app.config.file_types import Route, legacy_route, parse_format


def test_a_log_labelled_text_csv_takes_the_text_route() -> None:
    found = legacy_route("text/csv", "log", code_ext="log", reads_as_code_file=False)
    assert found is not None and found.route is Route.PLAIN_TEXT


def test_a_log_labelled_text_csv_is_parsed_as_a_log() -> None:
    assert parse_format("text/csv", "log") == "log"


def test_a_real_csv_still_reads_as_csv() -> None:
    found = legacy_route("text/csv", "csv", code_ext="csv", reads_as_code_file=False)
    assert found is not None and found.route is Route.CSV


def test_a_cfg_labelled_tsv_takes_the_text_route() -> None:
    found = legacy_route("text/tab-separated-values", "cfg", code_ext="cfg", reads_as_code_file=False)
    assert found is not None and found.route is Route.PLAIN_TEXT


def test_a_log_labelled_json_stays_json() -> None:
    found = legacy_route("application/json", "log", code_ext="log", reads_as_code_file=False)
    assert found is not None and found.route is Route.JSON


def test_a_msg_labelled_text_csv_is_unchanged() -> None:
    # msg is decided by its extension too, but is not read as text; a table mime keeps its old route.
    found = legacy_route("text/csv", "msg", code_ext="msg", reads_as_code_file=False)
    assert found is not None and found.route is Route.CSV
