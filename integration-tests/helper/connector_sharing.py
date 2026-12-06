"""Who may use a team connector, on a build that manages that apart from the connector itself.

A stock stack opens a team connector's records to every member of the org, so a suite has nothing to do. A build
that limits a connector to the people it is given to adds ``suite_extensions/connector_sharing.py``
(helper/suite_extensions.py) with ``sharing(client, connector_id)``, which returns an object, or ``None`` when that
stack manages nothing:

* ``everyone(enabled)``                         share with every member, or stop
* ``members(method, user_ids, team_ids)``        ``"POST"`` gives these people and teams the connector, ``"DELETE"`` takes it back

Without an extension ``for_connector`` returns ``None``, and a suite treats every person as allowed to use the connector.
"""

from __future__ import annotations

from typing import Any, Protocol

from helper import suite_extensions


class Sharing(Protocol):
    def everyone(self, enabled: bool) -> None: ...

    def members(self, method: str, user_ids: list[str], team_ids: list[str]) -> None: ...


def for_connector(client: Any, connector_id: str) -> Sharing | None:
    for module in suite_extensions.modules("connector_sharing"):
        factory = getattr(module, "sharing", None)
        sharing = factory(client, connector_id) if factory else None
        if sharing is not None:
            return sharing
    return None
