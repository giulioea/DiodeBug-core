"""Structured server logs supplement durable private attempt records."""

import json
import logging

log = logging.getLogger("diodebug.accounting")


def log_accounting(store, review_id):
    review = store.details(review_id)
    log.info(
        "review_accounting %s",
        json.dumps(
            {
                "review_id": review_id,
                "status": review["status"],
                "estimate": review["estimate"],
                "reported_cost_usd": review["spent"],
                "unknown_cost_attempts": review["unknown_costs"],
                "token_usage": review["token_usage"],
                "attempts": [
                    {
                        k: a.get(k)
                        for k in (
                            "id",
                            "task_key",
                            "status",
                            "cost",
                            "usage",
                            "generation_id",
                        )
                    }
                    for a in review["attempts"]
                ],
            },
            ensure_ascii=False,
        ),
    )
