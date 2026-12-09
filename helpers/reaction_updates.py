"""Ephemeral invalidations carry no content, recipients or viewers; only opted-in sockets get them; others use REST."""

import json
import logging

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
        # a PubSub outage must not fail an already committed reaction
        log.warning("Reaction invalidation unavailable: %s", type(exc).__name__)
