"""An OAuth app stored for another organization never resolves for this one.

The connector save paths link an app by id and copy its client ID and secret into a new
app when its settings change. That is safe only while the id resolves to this organization's
own apps; this pins the resolver's side of that.
"""

import pytest

from app.connectors.api.connector_resolvers import resolve_oauth_config
from tests.support.in_memory_config import InMemoryConfigService

PATH = "/services/oauth/servicenow"


@pytest.mark.asyncio
async def test_an_app_of_another_org_does_not_resolve() -> None:
    store = InMemoryConfigService()
    store.values[PATH] = [
        {"_id": "app-other", "orgId": "other-org", "config": {"clientId": "id", "clientSecret": "secret"}},
        {"_id": "app-own", "orgId": "org-1", "config": {"clientId": "id2", "clientSecret": "secret2"}},
    ]

    assert await resolve_oauth_config(None, PATH, "org-1", "app-other", store) is None
    own = await resolve_oauth_config(None, PATH, "org-1", "app-own", store)
    assert own is not None and own["_id"] == "app-own"
