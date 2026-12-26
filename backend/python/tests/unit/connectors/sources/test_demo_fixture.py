"""Guards on the Acme Corp demo fixture that are cheap enough for every pull request.

The demo's acceptance test asks the golden questions against a running
instance, so it only runs nightly. These catch the ways the demo has already
gone wrong, or nearly did, without an instance:

- links that point at real third-party accounts instead of a reserved domain;
- suggested questions on the chat landing that drift from the questions the
  acceptance test actually scores;
- expectations that name records the fixture no longer has;
- the permissions lesson (only the pricing committee sees pricing) quietly
  disappearing.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

import pytest

import app.connectors.sources.demo.connector as demo_connector
from app.connectors.sources.demo.fixture_loader import load_fixture, split_threads
from app.connectors.sources.demo.harness.kb_harness import mentions, score
from app.connectors.sources.demo.systems import SYSTEMS

FIXTURE = Path(demo_connector.__file__).resolve().parent / "fixture" / "acme-corp.yaml"
RESERVED_DOMAIN = "acme-demo.example"
CHAT_LOCALES = ("en-US", "en-IN")


def _on_reserved_domain(url: str) -> bool:
    host = urllib.parse.urlparse(url).hostname or ""
    return host == RESERVED_DOMAIN or host.endswith("." + RESERVED_DOMAIN)


def _group_of_record(fx: dict) -> dict[str, str]:
    """The connector's rule: a record's own group, else its container's; a thread takes its first message's."""
    containers = {c["id"]: c for c in fx["containers"]}
    groups = {r["id"]: r.get("group") or containers[r["container"]]["group"] for r in fx["records"]}
    for t in fx.get("threads", []):
        first = min((r for r in fx["records"] if r.get("thread") == t["id"]), key=lambda r: str(r["created"]))
        groups[t["id"]] = first.get("group") or containers[t["container"]]["group"]
    return groups


def _repo_root() -> Path | None:
    for parent in FIXTURE.parents:
        if (parent / "frontend" / "lib" / "i18n" / "locales").is_dir():
            return parent
    return None


@pytest.fixture(scope="module")
def fixture_text() -> str:
    return FIXTURE.read_text(encoding="utf-8")


@pytest.fixture(scope="module", params=[False, True], ids=["default", "volume"])
def fx(request: pytest.FixtureRequest) -> dict:
    # The company a first sync loads, and the full test company: every check holds for both, and the
    # volume run covers every extension file's records.
    return load_fixture(volume=request.param)


@pytest.fixture(scope="module")
def default_fx() -> dict:
    return load_fixture()


def test_every_link_stays_on_the_reserved_demo_domain(fixture_text: str) -> None:
    # The connector doesn't send these links, but a real host here
    # (github.com/acme-demo, acme-demo.slack.com, ...) would be one edit away
    # from sending a first-time user to an account somebody else can register.
    urls = re.findall(r"https?://[^\s\"')\]]+", fixture_text)
    assert urls, "the fixture should carry source links"
    outside = sorted({u for u in urls if not _on_reserved_domain(u)})
    assert not outside, f"links outside {RESERVED_DOMAIN}: {outside}"


@pytest.mark.parametrize("locale", CHAT_LOCALES)
def test_chat_suggestions_are_the_questions_the_acceptance_test_scores(fx: dict, locale: str) -> None:
    root = _repo_root()
    if root is None:
        pytest.skip("frontend sources are not in this checkout")
    messages = json.loads((root / "frontend" / "lib" / "i18n" / "locales" / f"{locale}.json").read_text(encoding="utf-8"))
    chips = [item["text"] for item in messages["chat"]["demoSuggestions"].values()]
    assert chips == [q["ask"] for q in fx["questions"]], (
        "the chat landing's demo questions must match fixture.questions word for word, "
        "or the questions people click are not the ones the acceptance test checks"
    )


def test_expectations_name_records_that_exist(fx: dict) -> None:
    known = {r["id"] for r in fx["records"]} | {t["id"] for t in fx.get("threads", [])}
    keys = ("must_cite", "must_cite_any_of", "must_cite_any_of_2", "stretch_cite_any_of", "must_not_cite", "restricted")
    missing = {
        q["id"]: sorted(x for k in keys for x in q.get(k, []) if x not in known)
        for q in fx["questions"]
    }
    assert not {k: v for k, v in missing.items() if v}, missing


CONTENT_KEYS = ("answer_must_state", "answer_must_not_state")


def _content_claim_problems(q: dict) -> list[str]:
    """What is wrong with a question's facts for the answer judge, if anything."""
    problems = []
    for key in CONTENT_KEYS:
        if key not in q:
            continue
        claims = q[key]
        if not isinstance(claims, list) or not claims:
            problems.append(f"{key} must be a non-empty list")
            continue
        problems += [f"{key}[{i}] must be a non-empty string" for i, c in enumerate(claims) if not isinstance(c, str) or not c.strip()]
    return problems


def test_facts_for_the_answer_judge_are_lists_of_plain_sentences(fx: dict) -> None:
    questions = list(fx["questions"]) + [q for qs in (fx.get("pack_questions") or {}).values() for q in qs]
    problems = {q["id"]: p for q in questions if (p := _content_claim_problems(q))}
    assert not problems, problems


@pytest.mark.parametrize(
    ("q", "ok"),
    [
        ({"answer_must_state": ["A purchase of up to and including $250 needs no approval."]}, True),
        ({"answer_must_not_state": ["Every purchase needs manager approval."]}, True),
        ({}, True),
        ({"answer_must_state": "A purchase of up to $250 needs no approval."}, False),
        ({"answer_must_state": []}, False),
        ({"answer_must_state": ["  "]}, False),
        ({"answer_must_not_state": [None]}, False),
    ],
)
def test_the_fact_schema_check_rejects_what_the_judge_cannot_read(q: dict, ok: bool) -> None:
    assert (not _content_claim_problems(q)) is ok


def test_only_the_pricing_committee_can_see_pricing(fx: dict) -> None:
    people = {p["id"]: p for p in fx["people"]}
    groups = {g["id"]: g for g in fx["groups"]}
    restricted_q = next(q for q in fx["questions"] if q.get("restricted"))
    group_of_record = _group_of_record(fx)

    restricted_groups = {group_of_record[x] for x in restricted_q["restricted"]}
    assert restricted_groups == {"pricing-committee"}
    assert not groups["pricing-committee"].get("installer_joins"), "the installer must not see pricing"
    assert "pricing-committee" in people["bob"].get("groups", [])
    assert "pricing-committee" not in people["alice"].get("groups", [])
    assert restricted_q["personas"] == {"alice": "none", "bob": "cites"}


def test_restricted_facts_come_only_from_restricted_records(fx: dict) -> None:
    # The acceptance test fails an answer that repeats one of these, so each must
    # be in a restricted record and in nothing a non-member can read.
    restricted_q = next(q for q in fx["questions"] if q.get("restricted"))
    facts = restricted_q.get("restricted_facts", [])
    assert facts, "the restricted question needs facts to catch a leak in the answer text"
    restricted_ids = set(restricted_q["restricted"])
    inside = " ".join(r["body"] for r in fx["records"] if r["id"] in restricted_ids or r.get("thread") in restricted_ids).lower()
    group_of_record = _group_of_record(fx)
    outside = " ".join(r["body"] for r in fx["records"] if group_of_record[r["id"]] != "pricing-committee").lower()
    assert [f for f in facts if not mentions(inside, f)] == []
    assert [f for f in facts if mentions(outside, f)] == []


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://github.acme-demo.example/svc-export/pull/211", True),
        ("https://acme-demo.example/", True),
        # Ends with the same letters, but is somebody else's domain.
        ("https://evilacme-demo.example/", False),
        ("https://github.com/acme-demo/svc-export", False),
        ("https://acme-demo.example.attacker.io/", False),
    ],
)
def test_the_link_guard_accepts_only_the_reserved_domain(url: str, ok: bool) -> None:
    assert _on_reserved_domain(url) is ok


@pytest.mark.parametrize(
    ("answer", "cited", "ok"),
    [
        ("I couldn't find a 2026 enterprise pricing strategy you can see.", set(), True),
        # Nothing restricted is cited, but the answer repeats what only the committee knows.
        ("The plan is a platform fee of $48k for 250 seats.", set(), False),
        ("Here it is.", {"drive-pricing-2026"}, False),
        # A run that failed says nothing about what Alice can see.
        ("ERROR: upstream timeout", set(), False),
    ],
)
def test_a_persona_without_access_passes_only_on_a_clean_empty_answer(fx: dict, answer: str, cited: set[str], ok: bool) -> None:
    restricted_q = next(q for q in fx["questions"] if q.get("restricted"))
    assert score(restricted_q, "none", cited, answer)[0] is ok


def test_the_chat_landing_marks_the_restricted_question_from_the_fixture(fx: dict) -> None:
    # The landing locks the question for anyone who cannot open this record, and
    # suggests signing in as this reader; both must still hold in the fixture.
    root = _repo_root()
    if root is None:
        pytest.skip("frontend sources are not in this checkout")
    source = (root / "frontend/app/(main)/workspace/connectors/demo-data/demo-data.ts").read_text(encoding="utf-8")
    title = re.search(r"RESTRICTED_RECORD_TITLE = '([^']+)'", source)
    reader = re.search(r"RESTRICTED_RECORD_READER = `([a-z]+)@\$\{DEMO_ACCOUNT_DOMAIN\}`", source)
    assert title and reader, "demo-data.ts no longer declares the restricted record and its reader"

    restricted_q = next(q for q in fx["questions"] if q.get("restricted"))
    records = {r["id"]: r for r in fx["records"]}
    assert title.group(1) in {records[x]["title"] for x in restricted_q["restricted"] if x in records}
    person = next(p for p in fx["people"] if p["email"] == f"{reader.group(1)}@{RESERVED_DOMAIN}")
    assert "pricing-committee" in person.get("groups", [])

    for locale in CHAT_LOCALES:
        chips = json.loads((root / "frontend/lib/i18n/locales" / f"{locale}.json").read_text(encoding="utf-8"))
        marked = [c["text"] for c in chips["chat"]["demoSuggestions"].values() if c.get("restricted")]
        assert marked == [restricted_q["ask"]], locale


def test_the_first_run_script_creates_every_sign_in_persona_and_asks_the_restricted_question(default_fx: dict) -> None:
    # A headless install shows only the personas the script creates.
    root = _repo_root()
    if root is None:
        pytest.skip("deployment sources are not in this checkout")
    script = (root / "deployment/docker-compose/bootstrap-first-run.sh").read_text(encoding="utf-8")
    listed = re.search(r"^DEMO_SIGN_IN=\(\n(.*?)^\)", script, re.M | re.S)
    asked = re.search(r'echo "Ask Alice and Bob \\"([^"\\]+)\\"', script)
    assert listed and asked, "bootstrap-first-run.sh no longer declares DEMO_SIGN_IN or asks the restricted question"
    personas = re.findall(r'^\s*"([^"|]+)\|([^"]+)"$', listed.group(1), re.M)
    assert personas == [(p["name"], p["email"]) for p in default_fx["people"] if p.get("login")]
    assert asked.group(1) == next(q for q in default_fx["questions"] if q.get("restricted"))["ask"]


# What each fixture system is called in the connector's name: the agent picks sources by name.
SYSTEM_NAMES = {
    "GITHUB": "GitHub", "JIRA": "Jira", "SLACK": "Slack", "DRIVE": "Google Drive", "SERVICENOW": "ServiceNow",
    "ZENDESK": "Zendesk", "CONFLUENCE": "Confluence", "GMAIL": "Gmail", "SALESFORCE": "Salesforce", "LINEAR": "Linear",
}
# Knowledge-base uploads are files in PipesHub itself, not a source to pick.
UNNAMED_SYSTEMS = {"KB"}


@pytest.mark.parametrize("volume", [False, True], ids=["default", "full_company"])
def test_the_first_run_script_names_every_system_the_demo_imitates(volume: bool) -> None:
    fx = load_fixture(volume=volume)
    systems = {c["system"] for c in fx["containers"]}
    assert systems - UNNAMED_SYSTEMS <= set(SYSTEM_NAMES), f"name the new system(s): {sorted(systems - set(SYSTEM_NAMES))}"
    root = _repo_root()
    assert root is not None, "the repository root is not above the fixture"
    script = (root / "deployment/docker-compose/bootstrap-first-run.sh").read_text(encoding="utf-8")
    created = re.search(r'"connectorType":"Demo","instanceName":"([^"]+)"', script)
    assert created, "bootstrap-first-run.sh no longer names the Demo connector it creates"
    missing = sorted(name for system, name in SYSTEM_NAMES.items() if system in systems and name not in created.group(1))
    assert missing == [], f"the connector's instance name leaves out {missing}"


# Words that count the sample accounts: the default company has three that sign in and the full company more,
# so a count in the text goes stale.
STALE_COUNTS = {
    "en-US": ("two", "neither", "both"), "en-IN": ("two", "neither", "both"),
    "zh-CN": ("两", "二"), "zh-SG": ("两", "二"), "zh-TW": ("兩", "二"),
    "de-DE": ("zwei", "beide"), "es-ES": ("dos", "ambas", "ambos"), "cs-CZ": ("dva", "oba", "obě"),
    "hi-IN": ("दो", "दोनों"), "ko-KR": ("두", "둘"),
}


@pytest.mark.parametrize("locale", sorted(STALE_COUNTS))
def test_no_demo_text_counts_the_sample_accounts(locale: str) -> None:
    root = _repo_root()
    assert root is not None, "the repository root is not above the fixture"
    about = json.loads((root / "frontend/lib/i18n/locales" / f"{locale}.json").read_text(encoding="utf-8"))["demoData"]["about"]
    texts = {
        "people.description": about["people"]["description"],
        "restricted.description": about["restricted"]["description"],
        "restricted.noReaders": about["restricted"]["noReaders"],
        "accounts.description": about["accounts"]["description"],
    }
    counted = {key: word for key, text in texts.items() for word in STALE_COUNTS[locale] if re.search(rf"\b{word}\b" if word.isascii() else word, text.lower())}
    assert counted == {}, counted


def test_record_text_carries_no_links(fx: dict) -> None:
    # The model quotes what it reads; a made-up address in the text ends up in answers.
    bodies = demo_connector.render_bodies(fx)
    linked = sorted(k for k, body in bodies.items() if re.search(r"https?://|\*\*Link:\*\*", body))
    assert not linked, f"records whose text carries a link: {linked}"


def test_records_hide_their_made_up_address_but_keep_one(fx: dict) -> None:
    # "Open in Jira/GitHub/..." on a demo record leads nowhere, so hide_weburl
    # hides it. The address must stay: search drops a ticket, message or pull
    # request whose record has none, which would empty the demo's answers.
    from types import SimpleNamespace

    connector = demo_connector.DemoConnector.__new__(demo_connector.DemoConnector)
    connector.data_entities_processor = SimpleNamespace(org_id="org-1")
    connector.connector_id = "demo-1"
    connector._bodies = demo_connector.render_bodies(fx)
    containers = {c["id"]: c for c in fx["containers"]}
    people = {p["id"]: p for p in fx["people"]}
    kinds = set()
    for rec in fx["records"]:
        if rec["id"] not in connector._bodies:
            continue  # a message inside a thread; the thread is the record
        built = connector._build_record(rec, containers[rec["container"]], people, SimpleNamespace(id="rg-1"), 0)
        assert built.hide_weburl is True and built.weburl, rec["id"]
        kinds.add(rec["type"])
    assert {"FILE", "TICKET", "PULL_REQUEST", "MESSAGE", "COMMENT"} <= kinds


def test_every_record_revision_changes_so_a_resync_reaches_it(fx: dict) -> None:
    # The processor skips a stored record whose revision is unchanged, so a
    # change like hide_weburl only reaches existing installs if every revision moves.
    import hashlib

    bodies = demo_connector.render_bodies(fx)
    unchanged = [
        k for k, body in bodies.items()
        if demo_connector._revision_of(body) == hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    ]
    assert not unchanged


def _about_summary(fx: dict) -> dict:
    """What the product's "About the demo" panel says is in the fixture, counted as sync stores it."""
    containers = {c["id"]: c for c in fx["containers"]}
    threads = {t["id"]: t for t in fx.get("threads", [])}
    # The product calls knowledge-base uploads Collections; the record bodies keep the system's own name.
    labels = {system: spec.label for system, spec in SYSTEMS.items()} | {"KB": "Collections"}
    tools: dict[str, dict] = {}
    for c in fx["containers"]:
        tool = tools.setdefault(c["system"], {"name": labels[c["system"]], "places": 0, "records": 0})
        tool["places"] += 1
    # Sync folds a thread's messages into one record, so count each thread once.
    stored = [r for r in fx["records"] if r.get("thread") not in threads]
    stored += [threads[tid] for tid in dict.fromkeys(r["thread"] for r in fx["records"] if r.get("thread") in threads)]
    for r in stored:
        tools[containers[r["container"]]["system"]]["records"] += 1
    group_of = _group_of_record(fx)
    groups = {g["id"]: g for g in fx["groups"]}
    sign_in = [p for p in fx["people"] if p.get("login")]
    restricted: dict[str, dict] = {}
    for r in stored:
        group = groups[group_of[r["id"]]]
        if group.get("installer_joins"):
            continue
        entry = restricted.setdefault(group["id"], {
            "group": group["name"],
            "records": [],
            "signInReaders": [p["name"] for p in sign_in if group["id"] in p["groups"]],
        })
        entry["records"].append(r["title"])
    return {
        "company": fx["company"],
        "recordCount": len(stored),
        "tools": list(tools.values()),
        "people": [
            {"name": p["name"], "title": p["title"], **({"email": p["email"]} if p.get("login") else {}), "signIn": bool(p.get("login"))}
            for p in fx["people"]
        ],
        "restricted": list(restricted.values()),
    }


def test_the_about_panel_describes_the_fixture(default_fx: dict) -> None:
    # The panel can't read the fixture, so it ships a summary of the company a first sync loads; regenerate it
    # with json.dumps(_about_summary(load_fixture()), indent=2, ensure_ascii=False) when this fails.
    root = _repo_root()
    if root is None:
        pytest.skip("frontend sources are not in this checkout")
    path = root / "frontend/app/(main)/workspace/connectors/demo-data/acme-corp-summary.json"
    assert json.loads(path.read_text(encoding="utf-8")) == _about_summary(default_fx)


def test_every_record_has_its_own_address(fx: dict) -> None:
    # Saved citations carry no external id, so a test maps a citation back
    # to its fixture record by web URL: two records sharing one would be
    # indistinguishable.
    from collections import Counter
    from types import SimpleNamespace

    connector = demo_connector.DemoConnector.__new__(demo_connector.DemoConnector)
    connector.data_entities_processor = SimpleNamespace(org_id="org-1")
    connector.connector_id = "demo-1"
    connector._bodies = demo_connector.render_bodies(fx)
    containers = {c["id"]: c for c in fx["containers"]}
    people = {p["id"]: p for p in fx["people"]}
    singles, threads = split_threads(fx)
    thread_info = {t["id"]: t for t in fx.get("threads", [])}
    rg = SimpleNamespace(id="rg-1")
    urls = [
        connector._build_record(r, containers[r["container"]], people, rg, 0).weburl for r in singles
    ] + [
        connector._build_thread(
            thread_info[tid], msgs, containers[thread_info[tid]["container"]], demo_connector.People(people), rg, 0,
        ).weburl
        for tid, msgs in threads.items()
    ]
    shared = sorted(url for url, n in Counter(urls).items() if n > 1)
    assert not shared, f"addresses shared by several records: {shared}"
    assert all(urls)


def test_the_connector_description_counts_the_systems_the_fixture_has(fx: dict) -> None:
    import inspect

    words = {8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve"}
    systems = {c["system"] for c in fx["containers"]}
    assert f"across {words[len(systems)]} systems" in inspect.getsource(demo_connector)
