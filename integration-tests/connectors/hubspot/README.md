# Live HubSpot connector tests

This suite runs **10 tests** against a real HubSpot account, the running PipesHub
API, and the configured Neo4j or ArangoDB graph. The HubSpot API is never mocked.

The HubSpot connector is **personal**: it syncs the records of the HubSpot user
whose email is the connector creator's PipesHub email. Those are the records the
user owns or that are shared with them or one of their teams. The suite checks
that behavior.

For each run the module fixture:

1. finds the HubSpot user with the PipesHub test user's email and their owner id;
2. creates three deals: one owned by that user, one shared with them, and one
   that is neither;
3. creates a personal HubSpot connector with a service key and syncs it.

Afterwards it deletes the deals and the connector.

## Prepare the HubSpot account

- Use a small, dedicated HubSpot test account.
- Invite the **PipesHub test user's email** (the account the suite signs in as)
  to the HubSpot account. Make it a normal user, **not a Super Admin**: a Super
  Admin gets every record, which would hide the per-user filtering.
- Create a **service key** (Development > Keys > Service keys) with these scopes:
  - the connector's read scopes: `crm.objects.deals.read`,
    `crm.objects.contacts.read`, `crm.objects.companies.read`,
    `crm.objects.owners.read`, `crm.objects.tickets.read`,
    `crm.objects.line_items.read`, `crm.objects.products.read`,
    `sales-email-read`, `files.read`, `settings.users.read` and
    `settings.users.teams.read`;
  - `crm.objects.deals.write`, which the suite uses to seed and change its own
    deals.

## Configure

Set the key in `integration-tests/.env.local` or `.env.prod`, or as an
environment variable:

```text
HUBSPOT_TEST_SERVICE_KEY=pat-...
```

Without it the suite skips while developing and fails on a run meant to cover it
(see `helper/source_credentials.py`).

The running PipesHub stack needs the usual settings from the
[integration test guide](../../README.md): `PIPESHUB_BASE_URL`, the PipesHub API
client or the local test user, and the graph settings.
`test_06_owned_deal_reaches_completed_indexing` uses the session's
`ai_models_configured` fixture, so model credentials are needed too.

## Run

```bash
cd integration-tests
pytest connectors/hubspot -m hubspot
```
