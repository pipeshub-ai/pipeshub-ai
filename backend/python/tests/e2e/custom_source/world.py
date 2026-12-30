"""What a scenario works with: the orgs, a source, the CRM, the program that pushes it, and the comparison of every answer."""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from answers import Answers
from orgs import PEOPLE, NotOurOrg, Org, Source, make_org, open_org
from source_app.crm import Account, Crm
from source_app.export import Exporter
from standin import BASELINE, Standin

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from published import Published


@dataclass
class Install:
    first: Org
    second: Org
    standin: Standin | None
    restart: Callable[[], None] | None
    published: Published

    def __post_init__(self) -> None:
        self.first.watch = self.second.watch = self.published.check


def on_standin(published: Published) -> Install:
    standin = Standin(published)
    orgs = []
    for _ in range(2):
        org = make_org(standin.address, f"{standin.address}/mail", "unused")
        for name in PEOPLE:
            org.invite(name)
        orgs.append(org)
    orgs[0].baseline = [{"kind": kind, "question": word} for kind, (word, _text) in BASELINE.items()]
    return Install(orgs[0], orgs[1], standin, standin.restart, published)


def running(address: str, org_file: Path, second_address: str, second_file: Path, restart: str | None,
            published: Published) -> Install:
    try:
        first, second = open_org(org_file, address), open_org(second_file, second_address)
    except NotOurOrg as e:
        pytest.exit(str(e), returncode=4)
    if first.org_id == second.org_id:
        pytest.exit("The two org files name the same org", returncode=4)
    return Install(first, second, None, (lambda: _run(restart)) if restart else None, published)


def _run(command: str) -> None:
    subprocess.run(command, shell=True, check=True, timeout=600)


@dataclass
class World:
    org: Org
    source: Source
    crm: Crm
    push: Exporter
    answers: Answers
    install: Install


def make_world(install: Install, source: Source, seed: int | None = None) -> World:
    org = source.org
    crm = Crm([Account(n, org.people[n].email) for n in PEOPLE], seed)
    answers = Answers(crm, {n: org.people[n] for n in PEOPLE})
    if install.standin:  # nothing there takes long
        answers.step, answers.index_seconds = 0.02, 3
        source.client._sleep = lambda seconds: time.sleep(min(seconds, 0.1))
    push = Exporter(crm, source.client)
    answers.pushed, answers.stored = push.records, source.client.status
    return World(org, source, crm, push, answers, install)
