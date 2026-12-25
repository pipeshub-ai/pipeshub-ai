# Render

**There is no Render Blueprint.** Community notes, **not yet tested on a live platform**.

## Intended layout

| Service | Source | Storage | Settings |
| --- | --- | --- | --- |
| `pipeshub` web service | `pipeshubai/pipeshub-ai`, a `slim` tag | one persistent disk | `PORT=3000`, health check `/api/v1/health/ready` |
| Render PostgreSQL | managed | managed | private connection |

## What blocks it today

1. The app cannot prepare a managed PostgreSQL database itself. Roles and schema need the migration image
   (`pipeshubai/pipeshub-migrate`), which is not published.
2. The app keeps data in three directories; putting them on one disk is untested.
3. Release 1.3.0 has no packaged PostgreSQL-only stack and no `/api/v1/health/ready` route.
4. Release 1.3.0 does not check the setup token, and a Render address is public at once.
5. Whether Render's database user may create the roles PipesHub needs is unverified.

A [disk](https://render.com/docs/disks) also means a short outage on every deploy.

## Size and cost basis

A 4 vCPU, 8 GB instance (USD 175) plus managed PostgreSQL (USD 55) and a disk is about USD 235 a month, from
[list prices](https://render.com/pricing) read on 2026-12-24.
