"""Shared deterministic ranking for paid NEON RUSH ARENA tournaments."""
from datetime import datetime, timezone


def _achievement_timestamp(value):
    """Return a sortable UTC timestamp; missing/invalid timestamps rank last."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        try:
            return value.timestamp()
        except (ValueError, OSError, OverflowError):
            return float("inf")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError, OSError, OverflowError):
            return float("inf")
    return float("inf")


def rank_best_verified_scores(items, session_key, is_eligible, limit=100):
    """Return one highest server-verified score per eligible player.

    A higher score replaces a player's previous best. Equal best scores retain
    the earliest server-recorded achievement timestamp. The original score
    documents are never modified or deleted.
    """
    best_by_player = {}
    for source in items:
        item = dict(source or {})
        uid = str(item.get("telegram_id") or "").strip()
        if (
            not uid
            or str(item.get("session_key") or "") != str(session_key)
            or item.get("verification_status") != "server_replayed"
            or not is_eligible(uid)
        ):
            continue
        try:
            score = int(item.get("score", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        achieved_at = _achievement_timestamp(item.get("created_at"))
        current = best_by_player.get(uid)
        if current is None or score > current["_rank_score"] or (
            score == current["_rank_score"]
            and achieved_at < current["_rank_time"]
        ):
            item["_rank_score"] = score
            item["_rank_time"] = achieved_at
            best_by_player[uid] = item

    ranked = sorted(
        best_by_player.values(),
        key=lambda row: (
            -row["_rank_score"],
            row["_rank_time"],
            str(row.get("telegram_id", "")),
        ),
    )
    for row in ranked:
        row.pop("_rank_score", None)
        row.pop("_rank_time", None)
    return ranked[:max(1, min(1000, int(limit)))]
