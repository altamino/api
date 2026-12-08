"""Idempotent MongoDB index migration for the 2026-12 performance work.

Run this manually after deploying the matching code; it is safe to re-run.
Only plain (non-unique, non-sparse, non-partial) indexes are created, and any
collection that already has an equivalent index is skipped.

Usage:
    python -m scripts.migrations.ensure_perf_indexes            # create
    python -m scripts.migrations.ensure_perf_indexes --dry-run  # plan only
"""

import argparse
import asyncio
import json
import re

from helpers.database.mongo import Database

# Per-community indexes (databases named x<number>, including x0).
INDEXES = {
    "Users": [
        ("perf_following_v1", [("following", 1)]),
        ("perf_role_v1", [("role", 1)]),
        ("perf_recent_created_v1", [("createdTime", -1), ("id", 1)]),
        ("perf_role_created_v1", [("role", -1), ("createdTime", -1)]),
        ("perf_featured_time_v1", [("featuredType", -1), ("featuredTime", -1)]),
        ("perf_profile_status_v1", [("status", 1)]),
    ],
    "Notifications": [
        ("perf_uid_created_v1", [("uid", 1), ("createdTime", -1)]),
    ],
    "Notices": [
        (
            "perf_target_status_created_v1",
            [("targetUid", 1), ("status", 1), ("createdTime", -1), ("id", 1)],
        ),
        (
            "perf_uid_status_created_v1",
            [("uid", 1), ("status", 1), ("createdTime", -1), ("id", 1)],
        ),
    ],
    "Reactions": [
        ("target_createdTime_idx", [("target", 1), ("createdTime", 1)]),
    ],
}

# Global database indexes.
GLOBAL_INDEXES = {
    "CoinHistory": [
        ("perf_wallet_uid_seq_v1", [("uid", 1), ("seq", -1)]),
    ],
}

SCOPE = re.compile(r"x[0-9]+")


def covered(existing, keys):
    """True when an equivalent plain index already exists (same key prefix)."""
    for index in existing.values():
        if any(
            index.get(flag)
            for flag in ("sparse", "partialFilterExpression", "hidden", "collation")
        ):
            continue
        if [tuple(pair) for pair in index.get("key", [])][: len(keys)] == keys:
            return True
    return False


async def migrate_collection(collection, name, keys, dry_run, sleep, report):
    existing = await collection.index_information()
    if covered(existing, keys):
        report["already_covered"] += 1
        return
    if name in existing:
        # Never replace an index under a different definition.
        report["failed"].append([collection.database.name, collection.name, name])
        return
    if dry_run:
        report["planned"].append([collection.database.name, collection.name, name])
        return
    try:
        await collection.create_index(keys, name=name, maxTimeMS=20000)
        actual = await collection.index_information()
        assert [tuple(pair) for pair in actual[name]["key"]] == keys
        report["created"].append([collection.database.name, collection.name, name])
    except Exception as exc:  # transient failures are reported, not hidden
        report["failed"].append(
            [collection.database.name, collection.name, name, type(exc).__name__]
        )
    await asyncio.sleep(sleep)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--sleep", type=float, default=0.15)
    args = parser.parse_args()

    db = await Database().init()
    report = {"created": [], "planned": [], "failed": [], "already_covered": 0}
    try:
        users = db.get(table="Users")
        client = users.database.client
        main_db_name = users.database.name
        scopes = sorted(
            (
                name
                for name in await client.list_database_names()
                if SCOPE.fullmatch(name)
            ),
            key=lambda name: int(name[1:]),
        )
        for scope in scopes:
            names = set(await client[scope].list_collection_names())
            for table, specs in INDEXES.items():
                if table not in names:
                    continue
                collection = client[scope][table]
                for name, keys in specs:
                    await migrate_collection(
                        collection, name, keys, args.dry_run, args.sleep, report
                    )
            print("SCOPE", scope, flush=True)

        main_db = client[main_db_name]
        names = set(await main_db.list_collection_names())
        for table, specs in GLOBAL_INDEXES.items():
            if table not in names:
                continue
            for name, keys in specs:
                await migrate_collection(
                    main_db[table], name, keys, args.dry_run, args.sleep, report
                )
    finally:
        db.close()
    print("RESULT", json.dumps(report), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
