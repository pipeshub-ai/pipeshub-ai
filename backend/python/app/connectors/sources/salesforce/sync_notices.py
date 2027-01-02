"""What a Salesforce sync tells the people who run the connector.

A sync that stops says why and what to do about it: sign in again, wait for the org's API
allowance, or give the connected user a permission. A sync that finishes but could not do
everything sends one warning listing what it could not do. A clean sync sends nothing.
The platform backs off repeats of the same notice, so a line names no count or time that
changes from one sync to the next unless the change is news.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Optional

from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.sources.salesforce.api_errors import (
    ACCOUNT_CHANGED,
    ANOTHER_ORG,
    FIELD_REFUSED,
    OBJECT_REFUSED,
    RIGHT_LOST,
    UNANSWERED,
    salesforce_error,
)
from app.services.notification.types import NotificationSeverity, NotificationType
from app.utils.url_redaction import redact_urls_in_text

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

_KEPT = "The sync stopped; nothing it had not read was removed."

CHATTER_NEEDS_VIEW_ALL = (
    "Deals and cases whose Chatter discussion changed could not be found: Salesforce lets only "
    "a user with the View All Data permission list Chatter posts. A deal's or a case's "
    "discussion is updated in search only when the record itself changes. Give the "
    "connected user View All Data."
)

QUERY_ALL_FILES = "Query All Files"
# Why a file has no content in PipesHub, stored with its record. Each sync finds these files again by the permission named.
FILE_REFUSED = (
    f"Salesforce does not let the connected user read this file. That user needs the {QUERY_ALL_FILES} permission."
)
FILE_NOT_FOUND = (
    "Salesforce did not find this file for the connected user: it was deleted there, or that user needs the "
    f"{QUERY_ALL_FILES} permission to read it."
)
FILES_REFUSED = (
    "Some files are listed without their content, because Salesforce does not let the connected user read them. Give the "
    f"connected user the {QUERY_ALL_FILES} permission, with a permission set: the standard administrator profile cannot "
    "have it. Salesforce gives it only together with View All Data. The next sync then reads these files; reindex any that "
    "is still marked as failed after it."
)
INTERNAL_FILES_HIDDEN = (
    "Some files are hidden from everybody here: Salesforce shows them to internal users only, or does not say who sees them, "
    "and some of its partner or customer users have a PipesHub account and would find them. Such a file comes back once it "
    "has Customer Access in Salesforce, or once none of those users has an account any more."
)
FILES_UNCHECKED = (
    "Some files were kept without a check: Salesforce no longer shows the connected user the records they are on, or the "
    "emails they came with, so PipesHub cannot see whether they are still there. Give the connected user access to these "
    "again, for example with the View All Data permission."
)
NO_EMAILS = (
    "Some files on tasks were kept without a check: each may have come with an email, and Salesforce does not show the "
    "connected user any emails. If your company has emails in Salesforce, give the connected user access to them, for example "
    "with the View All Data permission. If it has none, these files are not on their tasks any more: a full sync takes them out."
)

CHATTER_GONE = (
    "Salesforce no longer gives the connected user any Chatter posts. Deals and cases that change meanwhile are indexed "
    "without theirs. Once the connected user has Chatter again, the next sync brings them back. If Chatter was switched "
    "off on purpose, run a full sync: it takes the posts out of the other deals and cases too."
)

INTERNAL_LEFT_OUT = (
    "Internal Chatter posts and internal case comments were left out of deals and cases: Salesforce shows them to internal "
    "users only, and some of its partner or customer users have a PipesHub account, or may have one, and would find them "
    "here. A sync brings them back once none of those users has an account any more."
)

ACCESS_KEPT = (
    "Salesforce did not say who can read some records, so the access PipesHub already had "
    "for them was kept. A share removed in Salesforce may still apply in PipesHub until a "
    "later sync reads it."
)


ACCESS_NOT_FOLLOWED = (
    "Access taken away in Salesforce since the last complete sync may still apply in PipesHub until a sync gets through."
)

NEW_READERS_WAIT = (
    "Until a later sync reads them in full, nobody new gets access to the kinds of record that could not be read."
)

PEOPLE_UNSEEN = (
    "Salesforce did not show the connected user every person its restriction rules compare, so tasks these rules may hide "
    "are hidden from those people in PipesHub. Give the connected user a permission that shows all users, such as View All "
    "Users."
)

TASKS_NOT_SAID = (
    "Deals and cases do not say what the tasks and calls on them say, as a Salesforce restriction rule may hide those "
    "from somebody who can open the deal or case. It comes back a day after the last such rule is switched off."
)

LIST_PRICE_WITHHELD = (
    "Some people who can read products may not read price books in Salesforce, or not the standard one, so products show "
    "no list price. It comes back once everybody who can read products may read the standard price book."
)

PRICE_BOOKS_REFUSED = (
    "The connected Salesforce user may not read price books, so products came without a list price. Give the user Read "
    "access to Price Books; a product gets its price when it changes, or with a full sync."
)

FIELD_RIGHTS_UNREAD = (
    "Salesforce did not let the connected user read which fields are hidden from whom. So every field that can be "
    "hidden was left out of products, deals, cases and tasks, such as amounts, descriptions and case subjects. "
    "Give the connected user the View Setup and Configuration permission; the next sync adds the fields everyone "
    "may see."
)


ANOTHER_ACCOUNT = (
    "PipesHub now reads Salesforce with another account than before. Records that only this account may see come as they "
    "change; a full sync brings all of them at once."
)


RIGHTS_CHANGED = (
    "The rights or groups of the Salesforce account PipesHub is signed in with changed while this full sync ran. So nothing "
    "was taken out that it did not find, and the next sync reads Salesforce again. If this comes twice in a row, run a full "
    "sync once the account has the rights it needs."
)


# What a sync says that did not go on with another account, or with fewer rights, than it began with.
_STOPPED_ON_PURPOSE = {
    ACCOUNT_CHANGED: ("sync stopped, another account signed in", "The next sync reads Salesforce with the new account."),
    RIGHT_LOST: ("sync stopped, the account lost a right", "The next sync names the right, and keeps what was synced before."),
}


INDEXED_AGAIN = (
    "Some records were indexed with fields that some people may not see in Salesforce. They are being indexed again "
    "without those fields. Search does not find them until that is done."
)


@dataclass(frozen=True)
class Notice:
    type: NotificationType
    severity: NotificationSeverity
    event: str  # the title, after the connector's name
    message: str


# When the sync that took them out of search stopped.
INDEXED_AGAIN_NOTICE = Notice(
    NotificationType.CONNECTOR_WARNING, NotificationSeverity.WARNING, "some records are being indexed again", INDEXED_AGAIN)


def stopped_sync_notice(error: BaseException) -> Notice:
    """Why a sync stopped, and what will make the next one work."""
    answer = salesforce_error(error)
    status = answer.status if answer else None
    code = answer.error_code if answer else None
    # The stream helpers turn Salesforce's 401 into a 409 "reconnect".
    mapped_401 = isinstance(error, HTTPException) and error.status_code == HttpStatusCode.CONFLICT.value
    if code == ANOTHER_ORG:
        return Notice(
            NotificationType.CONNECTOR_AUTH_ERROR, NotificationSeverity.ERROR, "is signed in to another Salesforce org",
            f"{answer.detail} {_KEPT}",
        )
    if code in _STOPPED_ON_PURPOSE:
        event, next_sync = _STOPPED_ON_PURPOSE[code]
        return Notice(
            NotificationType.CONNECTOR_SYNC_ERROR, NotificationSeverity.WARNING, event, f"{answer.detail} {_KEPT} {next_sync}",
        )
    if status == HttpStatusCode.UNAUTHORIZED.value or code == "invalid_grant" or mapped_401:
        return Notice(
            NotificationType.CONNECTOR_AUTH_ERROR, NotificationSeverity.ERROR, "needs to be reconnected",
            f"Salesforce refused the connector's sign-in and it could not be renewed. {_KEPT} "
            "Sign in to Salesforce again from the connector's settings.",
        )
    if answer and answer.too_many_at_once:
        return Notice(
            NotificationType.CONNECTOR_SYNC_ERROR, NotificationSeverity.WARNING, "sync paused, Salesforce is busy",
            "Too many long requests of your Salesforce org ran at the same time, also when PipesHub asked again. "
            f"{_KEPT} The next sync continues.",
        )
    if answer and answer.chatter_hour_spent:
        return Notice(
            NotificationType.CONNECTOR_SYNC_ERROR, NotificationSeverity.WARNING,
            "sync paused, Salesforce Chatter limit reached",
            "The connected Salesforce user has used this hour's Chatter request allowance for this "
            f"app. {_KEPT} The next sync continues once Salesforce accepts Chatter requests again.",
        )
    if code == "REQUEST_LIMIT_EXCEEDED":
        return Notice(
            NotificationType.CONNECTOR_SYNC_ERROR, NotificationSeverity.ERROR,
            "sync paused, Salesforce API limit reached",
            "Your Salesforce org has used its API request allowance for the last 24 hours. "
            f"{_KEPT} The next sync continues once Salesforce accepts requests again.",
        )
    if status == HttpStatusCode.FORBIDDEN.value or code in (OBJECT_REFUSED, FIELD_REFUSED):
        return Notice(
            NotificationType.CONNECTOR_NOT_ACCESSIBLE, NotificationSeverity.ERROR, "cannot read Salesforce",
            f"Salesforce refused a request the sync needs ({code or 'HTTP 403'}: {answer.detail[:200]}). "
            f"{_KEPT} The connected Salesforce user needs the API Enabled permission and read access to "
            "what the connector syncs; a user with View All Data reads all of it.",
        )
    # The connector's own words where there was no answer, without the code.
    reason = answer.detail.rstrip(".") if code in UNANSWERED else str(answer or error)
    return Notice(
        NotificationType.CONNECTOR_SYNC_ERROR, NotificationSeverity.ERROR, "sync failed",
        f"The sync stopped: {redact_urls_in_text(reason)[:200]}. {_KEPT} Recent Salesforce changes "
        "may not be in search yet; the next sync tries again.",
    )


def stops_the_run(error: BaseException) -> bool:
    """Whether a failed step must end the sync rather than let the next object type run.

    Only an answer from Salesforce about one query is that query's own: a refused sign-in,
    a spent API allowance or a missing API permission fails every later request too, and
    anything that is not a Salesforce answer (the store, a bug, a request that got no answer)
    is not the object's fault."""
    answer = salesforce_error(error)
    # No status: the request never got Salesforce's answer (the connection, a token that could
    # not be renewed, a body that could not be read). Nothing says the object was the cause.
    if answer is None or answer.status is None:
        return True
    mapped_401 = isinstance(error, HTTPException) and error.status_code == HttpStatusCode.CONFLICT.value
    return (
        mapped_401
        or answer.status in (HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.FORBIDDEN.value)
        or answer.error_code in ("invalid_grant", "REQUEST_LIMIT_EXCEEDED")
    )


def nothing_can_be_asked(error: BaseException) -> bool:
    """Whether Salesforce answers no request at all until somebody signs in again or the day's allowance is back."""
    answer = salesforce_error(error)
    return (answer is not None and answer.day_spent) or stopped_sync_notice(error).type is NotificationType.CONNECTOR_AUTH_ERROR


def object_unread(what: str, error_class: str, status: int | None) -> str:
    """One object type this sync could not read; no Salesforce text, which can quote the query."""
    answer = f"HTTP {status}" if status else "no answer"
    return (
        f"Salesforce {what} could not be read ({error_class}, {answer}). What was synced before is "
        "kept, and the next sync reads them again."
    )


def object_waits(what: str, parents: list[str]) -> str:
    return (
        f"Salesforce {what} was not synced this time because {', '.join(parents)} could not be read; "
        "the next sync reads it."
    )


def object_cut(what: str) -> str:
    return (
        f"Salesforce said more {what} records follow but gave no way to read them, so some were not "
        "synced this time; the next sync reads them again."
    )


def file_refusal(status: int, answer: str) -> str | None:
    """Why Salesforce does not give the content of a file, None when its answer is not about that file."""
    if status == HttpStatusCode.NOT_FOUND.value:
        return FILE_NOT_FOUND
    return FILE_REFUSED if "INSUFFICIENT_ACCESS" in answer else None


def fields_left_out(sobject: str, fields: list[str]) -> str:
    return (
        f"The connected Salesforce user cannot read these {sobject} fields, so they were left out: "
        f"{', '.join(sorted(fields))}. Give the user field-level access, then run a full sync to add them."
    )


# Most kinds have a Read and a View All of their own. Tasks have neither, roles no Read, and these have another View All.
_SHOWS = {"Task": "Access Activities", "UserRole": "View Roles and Role Hierarchy"}
_SHOWS_ALL = {
    "ContentVersion": "Query All Files", "PermissionSetAssignment": "View Setup and Configuration",
    **{kind: f"View All Data for {kind}" for kind in ("Product2", "Task")}, "User": "View All Users",
}


def _about(count: int) -> str:
    """In one digit, as the platform holds back a notice only while it says the same."""
    return str(count) if count < 10 else f"about {round(count, 1 - len(str(count))):,}"


def sees_less(
    refused: Collection[str], hidden: Collection[str], kept_until: Optional[Mapping[str, int]], ended: Collection[str],
    closed: Optional[Mapping[str, int]] = None,
) -> Optional[str]:
    """The rights that would show what the connected account does not see (sight.py): the kinds it may not read at all,
    and those of which it is not shown some records. Each with the day on which the access stored of it ends, or ended, where
    it did not end at once; ``kept_until`` is None where PipesHub writes nobody's access, so that none ends. ``closed``: how
    many records nobody reads for that reason, by kind, where it is known."""
    writes_access, kept_until = kept_until is not None, kept_until or {}
    out, rights = {*refused, *hidden}, dict[tuple[str, str], list[str]]()
    for kind in sorted(out, key=lambda kind: (kind in _SHOWS_ALL, kind not in refused, kind)):
        end = ""
        if kind in kept_until:
            day = _day(kept_until[kind])
            end = f"by {day}" if kind not in ended else f"closed since {day}" if kept_until[kind] else "closed"
        right = (
            _SHOWS.get(kind, "Read on {}") if kind in refused else _SHOWS_ALL.get(kind, "View All on {} or View All Data")
        )
        rights.setdefault((right, end), []).append(kind)
    if not rights:
        return None
    wanted = []
    for (right, end), kinds in rights.items():
        many = sum((closed or {}).get(kind, 0) for kind in kinds)
        note = f" ({end}{f', {_about(many)} record(s)' if many else ''})" if end else ""
        wanted.append(right.format(", ".join(kinds)) + note)
    told = [
        "The Salesforce account PipesHub is signed in with does not see all that PipesHub needs. "
        f"{'What it does not see was kept as it is. ' if writes_access else ''}"
        f"Give the account these rights: {'; '.join(wanted)}.",
    ]
    with_day = out & kept_until.keys()
    if with_day - set(ended):
        told.append("Until the day given everybody keeps the access they had. After that only the access this account can "
                    "check is left, until an account with the right is signed in.")
    if with_day & set(ended):
        told.append("Where it says closed, only the access this account can check is left. The first sync with the right "
                    "gives the rest back.")
    told.append("If the account is meant to see less, delete this connector and connect it again with that account.")
    return " ".join(told)


def not_answered(until: Mapping[str, int], now_ms: int) -> list[str]:
    """``until``: the kinds Salesforce gave no answer about, with the day up to which access waits for one (sight.py)."""
    by_day: dict[tuple[bool, str], list[str]] = {}
    for kind, end in sorted(until.items()):
        by_day.setdefault((end <= now_ms, _day(end)), []).append(kind)
    return [
        f"Salesforce did not answer what PipesHub asks about these in each sync: {', '.join(kinds)}. " + (
            f"So since {day} only the access the connected account can check is left there. The first sync with an answer "
            "gives the rest back."
            if over else
            f"So the access people had there was left as it was. The next sync asks again. If there is no answer until {day}, "
            "only the access the connected account can check is left after that."
        )
        for (over, day), kinds in by_day.items()
    ]


def fields_withheld(sobject: str, fields: list[str]) -> str:
    return (
        f"Salesforce hides these {sobject} fields from some people who can read {sobject} records, so they were left "
        f"out for everyone: {', '.join(sorted(fields))}. A field comes back once each of these people may see it."
    )


def fields_needed(sobject: str, fields: list[str]) -> str:
    return (
        f"The connected Salesforce user cannot read these {sobject} fields, which the connector needs "
        f"to place each {sobject} and decide who can read it: {', '.join(sorted(fields))}. No {sobject} "
        "was synced; give the user field-level access to them."
    )


def task_rules_unclear(names: list[str]) -> str:
    return (
        f"PipesHub cannot work out these Salesforce restriction rules on tasks in full: {', '.join(sorted(names))}. Where it "
        "is not clear whom a rule concerns, it counts for these people too, and where it is not clear which tasks a rule "
        "leaves them, these are hidden. PipesHub can follow a rule whose user part and record part each compare one plain "
        "field with one value, written as Salesforce holds it, or with a plain field of the user. The user part can also name "
        "one custom permission."
    )


def task_rules_unread(closes_at_ms: int | None) -> Notice:
    """``closes_at_ms``: when the rules read last stop to count, None when they do not count any more."""
    unread = "PipesHub could not read the Salesforce restriction rules, which can hide tasks from people."
    right = (
        "the View Setup and Configuration and View Restriction and Scoping Rules permissions (on Professional and Group "
        "Edition the first is enough)"
    )
    if closes_at_ms is None:
        message = (
            f"{unread} So only people with the View All Data permission see tasks in PipesHub, and deals and cases do not "
            f"say what the tasks and calls on them say. Give the connected user {right}; the next sync puts this right."
        )
    else:
        message = (
            f"{unread} Somebody may see a task here that such a rule hides from them in Salesforce. From {_day(closes_at_ms)} "
            "on, only people with the View All Data permission see tasks in PipesHub, and deals and cases no longer say what "
            f"the tasks and calls on them say. To prevent this, give the connected user {right}."
        )
    return Notice(
        NotificationType.CONNECTOR_WARNING, NotificationSeverity.WARNING, "cannot read the restriction rules", message)


def task_rules_unfollowed(closes_at_ms: int | None) -> Notice:
    """The rules are known, and not what they compare. ``closes_at_ms``: as for ``task_rules_unread``."""
    unsaid = "Salesforce does not say at the moment what its restriction rules on tasks compare, such as who owns a task."
    if closes_at_ms is None:
        message = f"{unsaid} So only people with the View All Data permission see tasks in PipesHub until a sync can read it."
    else:
        message = (
            f"{unsaid} Until a sync can read it, nobody sees another task in PipesHub, and somebody may still see one that such "
            f"a rule hides from them in Salesforce. If it lasts until {_day(closes_at_ms)}, only people with the View All Data "
            "permission see tasks in PipesHub from then on."
        )
    return Notice(
        NotificationType.CONNECTOR_WARNING, NotificationSeverity.WARNING, "cannot follow the restriction rules", message)


def _day(at_ms: int) -> str:
    day = datetime.fromtimestamp(at_ms / 1000, UTC)
    return f"{day.day} {day:%B %Y}"


FROZEN_USERS_UNREAD = (
    "Salesforce did not say which of its users are frozen. Until it does, nobody new gets access. People who had access "
    "keep following what Salesforce lets them read, also those frozen since that list was last read. If this comes "
    "again, the connected user lacks the Manage Users permission."
)


def unreadable_list(what: str) -> str:
    """``what``: as ``SalesforceEligibility`` names its lists."""
    if what == "frozen users":
        return FROZEN_USERS_UNREAD
    if what == "restriction rules":
        return (
            "Salesforce did not say which restriction rules hide tasks from people. Until a later sync reads them, a rule "
            "added or changed since they were last read is not followed."
        )
    return f"The list of Salesforce {what} could not be read, so the access that depends on it was left as it was."


class SyncProblems:
    """What one sync could not do, sent as one warning when it finishes."""

    MAX_SHOWN = 10

    def __init__(self) -> None:
        self._lines: list[str] = []
        self.skipped_records = 0

    def note(self, problem: str) -> None:
        if problem not in self._lines:
            self._lines.append(problem)

    def has(self, problem: str) -> bool:
        return problem in self._lines

    def notice(self) -> Optional[Notice]:
        lines = list(self._lines)
        if self.skipped_records:
            lines.append(
                f"{self.skipped_records} Salesforce record(s) could not be read and were skipped; "
                "the connector's log names them."
            )
        if not lines:
            return None
        text = "\n".join(f"- {line}" for line in lines[: self.MAX_SHOWN])
        if len(lines) > self.MAX_SHOWN:
            text += f"\n- and {len(lines) - self.MAX_SHOWN} more (see the connector's log)"
        return Notice(
            NotificationType.CONNECTOR_WARNING, NotificationSeverity.WARNING,
            "sync finished with problems", f"The sync finished, but:\n{text}",
        )
