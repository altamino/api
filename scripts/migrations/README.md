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

## `backfill_email_keys.py`

Adds `emailKey` (the canonical mailbox, see `EmailProcessor.Canonical`) to
legacy `Users` rows created before the field existed, and reports mailboxes
that already own more than one account. Rows in a duplicate group are left
without the key so the unique index can be built; they keep working through
the regex fallback until an operator merges them.

```sh
python -m scripts.migrations.backfill_email_keys --dry-run   # plan + duplicates
python -m scripts.migrations.backfill_email_keys             # write emailKey
```
