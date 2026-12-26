# Upgrading with `MONGO_AUTO_INDEX=false`: build new MongoDB indexes first

By default the Node API builds every index its MongoDB schemas declare when it starts. With
`MONGO_AUTO_INDEX=false` (`backend/env.template`) it builds none, so a large collection is not indexed while it serves
traffic. You then build the indexes a release adds yourself, before you upgrade.

## Find what is missing

With `MONGO_AUTO_INDEX=false` the Node API compares each collection's indexes with its schema at start-up
(`MongoService.reportMissingIndexes`). It logs one `MongoDB index missing` warning per missing index, with the
`collection`, the index `keys` and its `options`, then `MongoDB index check finished` with the number `missing`.

A collection with no documents gets its indexes built at once, since that costs nothing. The same count is the
`docstore.mongo.missing_indexes.counted` platform event. Agent-harness collections are not on this list: their
migrations build their indexes whatever this setting says.

## Build one

Run `createIndex` in `mongosh` against the deployment's database (`MONGO_DB_NAME`), with the keys from the log line.
MongoDB builds it while the collection stays readable and writable. For example:

```javascript
db.citations.createIndex({ "metadata.orgId": 1, _id: 1 })
```

Start the upgraded release once the build has finished. A release that starts before then still works, but the reads
that need the index scan more of the collection until it exists.

## Indexes added by release

| Collection | Keys | Why |
| --- | --- | --- |
| `citations` | `{ "metadata.orgId": 1, _id: 1 }` | The citation backfill (`citationBackfill` janitor task) reads each organisation's citations in id order. Without it, each page of that read scans the citations of every organisation |
