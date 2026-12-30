# Railway

**There is no Railway template.** Community notes, **not yet tested on a live platform**.

## Intended layout

| Service | Source | Volume | Settings |
| --- | --- | --- | --- |
| `pipeshub` | `pipeshubai/pipeshub-ai`, a `slim` tag | one | public domain on port 3000, health check `/api/v1/health/ready` with a 900 s timeout |
| `Postgres` | Railway PostgreSQL | its own | private network only |

## What blocks it today

1. The app cannot prepare a managed PostgreSQL database itself. Roles and schema need the migration image
   (`pipeshubai/pipeshub-migrate`), which is not published.
2. The app keeps data in three directories, and a Railway service
   [takes one volume](https://docs.railway.com/volumes/reference). Moving them under one directory is untested.
3. Release 1.3.0 has no packaged PostgreSQL-only stack and no `/api/v1/health/ready` route.
4. Release 1.3.0 does not check the setup token, and a Railway domain is public at once.
5. Whether Railway's database user may create the roles PipesHub needs is unverified.

The five-service stack in `compose.yaml` is not offered here either: the app service would need the three volumes.

## Size and cost basis

Plan for at least 8 GB RAM for the app and database. Railway's [list prices](https://docs.railway.com/reference/pricing/plans)
on 2026-12-24 were USD 10 per GB of RAM, USD 20 per vCPU and USD 0.15 per GB of volume a month, plus a USD 20 Pro
subscription. At those rates 8 GB of RAM used all month is USD 80 before CPU and storage; you pay for what you use.
The [volume limit](https://docs.railway.com/volumes/reference) is 5 GB on Hobby, so real use needs Pro.
