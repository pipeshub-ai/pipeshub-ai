# Dashboard vectors

Written by hand, and changed on purpose only:

- `../*.schema.json`, and `../*.invalid.json`: documents each schema must refuse.
- `definitions.json`: what every reader answers. A case marked `writer` is about cleaning a draft, or about what is asked
  of a draft alone, and is for the Python reader; every other case is for both readers.
- `stored/v<n>.json`: one definition as version n stored it. Never edited once released: it must read for ever.

In every file of `contracts/dashboards`, a character a reader cannot see (a control, a joiner, a mark that turns the
direction of text or joins the letter before it, a space other than the usual one) is written as a JSON escape. A test
of the Python reader refuses a raw one and names its line.

Written by `contracts/harness/generate.sh`, never by hand: `backend/python/app/modules/dashboards/generated/` and
`backend/nodejs/apps/src/modules/dashboards/contract/generated/`.
