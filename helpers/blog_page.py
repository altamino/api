"""Batch blog DTO reads within a single page; no shared access or response cache."""

from helpers.history_lookup import PageLookup
from helpers.profile_read_fields import PAGE_FIELDS
from objects.blogs import Blog


async def project_blog_page(db, ndc_id, viewer_uid, blogs):
    results = []
    for offset in range(0, len(blogs), 100):
        chunk = blogs[offset : offset + 100]
        author_lookup = await PageLookup.load(
            db.get(f"x{ndc_id}", "Users"),
            "id",
            [item["authorId"] for item in chunk],
            PAGE_FIELDS,
        )
        root_ids = list(dict.fromkeys(f"blog:{item['id']}" for item in chunk))
        comment_counts = {}
        async for count in db.get(f"x{ndc_id}", "Comments").aggregate(
            [
                {"$match": {"rootId": {"$in": root_ids}}},
                {"$group": {"_id": "$rootId", "count": {"$sum": 1}}},
            ]
        ):
            comment_counts[count["_id"]] = count["count"]
        frame_cache = {}
        for item in chunk:
            results.append(
                await Blog.Info(
                    item,
                    db,
                    ndcId=ndc_id,
                    trigger_uid=viewer_uid,
                    xndc_users=author_lookup,
                    comment_counts=comment_counts,
                    frame_cache=frame_cache,
                )
            )
    return results
