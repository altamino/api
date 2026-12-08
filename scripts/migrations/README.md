# Migrations

Manual, idempotent database changes that are **not** applied automatically by the
application. Run them yourself after a matching code deploy.

## `ensure_perf_indexes.py`

Creates the non-unique performance indexes used by the 2026-12 work:

- Per community database (`x0`, `x22`, …):
  - `Users`: `following`, `role`, `(createdTime, id)`, `(role, createdTime)`,
    `(featuredType, featuredTime)`, `status`
  - `Notifications`: `(uid, createdTime)`
  - `Notices`: `(targetUid, status, createdTime, id)`, `(uid, status, createdTime, id)`
  - `Reactions`: `(target, createdTime)`
- Global database: `CoinHistory` `(uid, seq)`

Safe to re-run: an existing equivalent plain index on the same key prefix is
skipped, and an index name collision is reported instead of replaced.

```sh
python -m scripts.migrations.ensure_perf_indexes --dry-run   # plan only
python -m scripts.migrations.ensure_perf_indexes             # create
```
