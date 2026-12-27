"""One sync's label attributes for the personal GitHub connector: the definitions pass and the values of each issue.

The pass reads every label of every repository in scope and saves them as the connector's catalog scope, once per run
and before the first issue page is built. Saving is all or nothing: a repository whose labels could not be read, or a
scope that was not resolved completely, would drop attributes the catalog still holds, so the stored catalog is then
left as it was and this run's issues keep the values they hold.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import DefinitionsPass, DefinitionsUnreadable
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.sources.github import issue_labels
from app.models import entities
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.connectors.core.attributes.kit import AttributeKit
    from app.sources.external.github.github_async import GhObject


class LabelAttributes:
    def __init__(self, connector: Any) -> None:  # noqa: ANN401
        self.c = connector
        self.reset()

    def reset(self) -> None:
        """A new run: the next issue page reads the definitions again."""
        self.attempted = False
        self.found: DefinitionsPass | None = None

    def kit(self) -> AttributeKit:
        name = self.c.connector_name
        return issue_labels.attribute_kit_for(self.c.connector_id, getattr(name, "value", str(name)))

    async def load(self, repos: Iterable[GhObject], *, complete: bool) -> None:
        self.attempted = True
        self.found = None
        repos = list(repos)
        if not complete:
            log_event(self.c.logger, "github.labels.scope_incomplete", level=logging.WARNING,
                      connector_id=self.c.connector_id, repos=len(repos))
            return
        # The catalog names each repository and its labels to every reader of the connector, so it is open only where
        # the connector says every record is readable by all its users regardless of grants (the personal connector).
        shown = getattr(self.c.repo_scope, "hides_by_grants", True) is False
        definitions = []
        for repo in repos:
            if getattr(repo, "has_issues", True) is False:
                continue
            labels = await self._read(repo)
            if labels is None:
                return
            definitions.append(issue_labels.repository_definition(
                repo.id, str(getattr(repo, "full_name", "") or ""), labels, shown_to_every_reader=shown,
            ))
        try:
            found = await self.kit().register(self.c.config_service, self.c.data_entities_processor.org_id, definitions)
        except Exception as e:
            error_class.log_failure(self.c.logger, "github.labels.register_failed", e, include_error_text=False,
                                    connector_id=self.c.connector_id, repos=len(definitions))
            return
        if found.left_out or found.refused:
            log_event(self.c.logger, "github.labels.not_all_registered", level=logging.WARNING,
                      connector_id=self.c.connector_id, definitions=len(found.definitions),
                      left_out=found.left_out, refused=found.refused)
        self.found = found

    async def _read(self, repo: GhObject) -> list[Mapping[str, Any]] | None:
        c = self.c

        async def page(number: int) -> Any:  # noqa: ANN401
            return await c.runtime.ds_call(c.data_source.list_labels, repo.owner.login, repo.name,
                                           per_page=issue_labels.LABELS_PAGE_SIZE, page=number)

        try:
            return await issue_labels.read_repository_labels(page)
        except ReconnectRequiredError:
            raise
        except (issue_labels.LabelsUnread, DefinitionsUnreadable) as e:
            error_class.log_failure(c.logger, "github.labels.unread", e, include_error_text=False,
                                    connector_id=c.connector_id, repo_id=repo.id)
            return None

    def values(self, repo: GhObject, issue_payload: Mapping[str, Any]) -> dict[str, Any] | None:
        """An issue's label values by catalog key; None leaves what the record holds (nothing read this run, or the
        repository past the fetched window)."""
        if not entities.SOURCE_ATTRIBUTES_WRITE or self.found is None:
            return None
        definition = self.found.fetched.get(str(repo.id))
        if definition is None or not issue_labels.labels_readable(issue_payload):
            return None
        return self.kit().values(issue_labels.issue_record(repo.id, issue_payload), {str(repo.id): definition})
