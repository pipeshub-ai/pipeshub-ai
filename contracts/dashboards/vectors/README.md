# Dashboard vectors

Written by hand, and changed on purpose only:

- `../*.schema.json`, and `../*.invalid.json`: documents each schema must refuse.
- `definitions.json`: what every reader answers. A case marked `writer` is about cleaning a draft, or about what is asked
  of a draft alone, and is for the Python reader; every other case is for both readers.
- `stored/v<n>.json`: one definition as version n stored it. Never edited once released: it must read for ever.

Written by `contracts/harness/generate.sh`, never by hand: `backend/python/app/modules/dashboards/generated/` and
`backend/nodejs/apps/src/modules/dashboards/contract/generated/`.
