# Custom sources, tested as a client

This suite plays a company that connects its own system. It knows only the public description of the API: it imports nothing from `app/`, reads no database, and talks to PipesHub over HTTP.

| File | What it is |
| --- | --- |
| `client.py` | The push client: batches, retries, uploads |
| `source_app/` | A small made-up CRM. `crm.readers(id)` works out who may read what, and is the answer sheet. `export.py` turns the CRM into pushes |
| `people.py` | One person: signs in and uses search, the record page, download, chat, the public search API and MCP |
| `answers.py` | Asks as every person and compares with the CRM. Any word of something hidden, anywhere in an answer, fails |
| `orgs.py` | Makes an org for this suite on a running PipesHub, and refuses every other org |
| `published.py` | The published description, read from the OpenAPI file. The stand-in refuses what its schemas do not allow, and every answer to a push, from the stand-in or a running PipesHub, must match them |
| `standin.py` | A stand-in for PipesHub, to try the client and the scenarios without one |
| `test_live_01` to `17`, `test_live_random.py` | One file per scenario, and random changes |
| `test_client.py`, `test_checks_bite.py` | The client's retries, and proof that a leak is noticed. Stand-in only |

## Run it

From `backend/python`. Without `--address` it stops with an error, and a run of all of `tests/` does not collect it.

```bash
python -m pytest tests/e2e/custom_source --address standin
```

`--spec <file>` names another OpenAPI file than the one of this repository. A file without the push API stops the run.

This proves the client and the answer sheet. **It proves nothing about PipesHub.**

Against a running PipesHub, an install of its own with an AI model, its feature on, and Mailpit for its mails:

```bash
cd tests/e2e/custom_source
python orgs.py --address http://localhost:3000 --mail http://localhost:8025 --smtp-host mailpit --out ~/first-org.json
python orgs.py --address http://localhost:4000 --mail http://localhost:8025 --smtp-host mailpit --out ~/second-org.json
cd -
python -m pytest tests/e2e/custom_source --address http://localhost:3000 --org-file ~/first-org.json \
  --second-address http://localhost:4000 --second-org-file ~/second-org.json \
  --restart-command 'docker restart my-test-connectors' --random-minutes 120 --evidence ~/evidence \
  --ignore tests/e2e/custom_source/test_client.py --ignore tests/e2e/custom_source/test_checks_bite.py
```

- An install takes one sign-up, so the second org is on a second install unless yours can hold several.
- The org files hold passwords: `orgs.py` writes them for your user only, and not inside a repository.
- Scenario 11 needs `baseline` in the first org file: questions about a Collection and about another connector that you set up in that org, such as `[{"kind": "collection", "question": "…"}, {"kind": "connector", "question": "…"}]`.
- `--evidence` keeps every request and answer, with secrets blanked out.
- `--files-as-notes` is for an install that takes no files yet: every file goes as a note, and the run says so.
- Scenario 19 creates agents and a service account in the test org.
- Scenario 0 proves that people can read an org's **first** source only on an org that never had one: a new install, and this scenario before any other.
