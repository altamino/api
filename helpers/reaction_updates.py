"""Ephemeral invalidations: no contents, recipient lists or viewer-relative selections.

Only feature-opted-in WebSockets receive these. Offline clients recover their
summaries from REST; old APKs retain their existing individual routes.
"""

import json, logging
from helpers.database.redis import get

log = logging.getLogger(__name__)


async def invalidate_message(ndc, thread, message):
    try:
        await get().publish(
            "ws:commands",
            json.dumps(
                {
                    "_reaction_dirty": 1,
                    "ndcId": ndc,
                    "threadId": thread,
                    "messageId": message,
                }
            ),
        )
    except Exception as exc:
        # A PubSub outage must not turn a committed reaction into a failed mutation.
        log.warning("Reaction invalidation unavailable: %s", type(exc).__name__)
