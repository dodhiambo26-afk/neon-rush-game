"""Fan Zone Tournament membership, duration and prize-pool accounting.

Fan Zone is deliberately separate from capacity tournaments: it starts immediately,
has no entry threshold, accepts M-Pesa only, and computes prizes from paid entries.
Admin-granted entries are eligible to rank but do not increase the paid pool.
"""
from datetime import datetime, timedelta, timezone
from firebase_admin import firestore
import database as db

KIND = "fan_zone"
ENTRY_KES = 25
PRIZE_SHARES = (25, 15, 10)


def _campaign():
    return db.db().collection("fan_zone_tournament").document("current")


def _members():
    return db.db().collection("fan_zone_members")


def get_status():
    ref = _campaign()
    snap = ref.get()
    if not snap.exists:
        ref.set({
            "name": "Fan Zone Tournament", "entry_price_kes": ENTRY_KES,
            "paid_members": 0, "complimentary_members": 0, "total_members": 0,
            "prize_pool_kes": 0, "status": "active", "duration_hours": 24,
            "started_at": datetime.now(timezone.utc),
            "created_at": datetime.now(timezone.utc),
        }, merge=True)
        snap = ref.get()
    data = snap.to_dict() or {}
    end = data.get("ends_at")
    if data.get("status") == "active" and isinstance(end, datetime) and datetime.now(timezone.utc) >= end:
        ref.set({"status": "finished", "finished_at": datetime.now(timezone.utc)}, merge=True)
        data["status"] = "finished"
    data.setdefault("paid_members", 0)
    data.setdefault("complimentary_members", 0)
    data["total_members"] = int(data["paid_members"]) + int(data["complimentary_members"])
    data.setdefault("prize_pool_kes", int(data["paid_members"]) * ENTRY_KES)
    # Preserve the exact percentage share to two decimal places. Flooring to
    # whole shillings understated the published prize shares for small pools.
    data["prizes"] = [
        {"position": i, "share_percent": pct,
         "amount_kes": round(int(data["prize_pool_kes"]) * pct / 100, 2)}
        for i, pct in enumerate(PRIZE_SHARES, 1)
    ]
    return data


def set_duration(hours, admin_id):
    hours = int(hours)
    if not 1 <= hours <= 720:
        raise ValueError("Tournament duration must be between 1 and 720 hours.")
    ref = _campaign()
    now = datetime.now(timezone.utc)
    snap = ref.get()
    data = snap.to_dict() if snap.exists else {}
    if data.get("status", "active") != "active":
        raise ValueError("Only an active Fan Zone Tournament can have its duration set.")
    # Admin setting the duration starts the configured countdown now.
    ref.set({"duration_hours": hours,
             "ends_at": now + timedelta(hours=hours),
             "duration_updated_at": now, "duration_updated_by": str(admin_id)}, merge=True)
    return get_status()


def has_access(uid):
    return _members().document(str(int(uid))).get().exists


def grant_admin_access(uid, admin_id):
    ref = _members().document(str(int(uid)))
    campaign = _campaign()
    txn = db.db().transaction()

    @firestore.transactional
    def apply(t):
        member = next(t.get(ref), None)
        camp = next(t.get(campaign), None)
        if member is not None and member.exists:
            return False
        cd = camp.to_dict() if camp is not None and camp.exists else {}
        if cd.get("status", "active") != "active":
            return False
        free = int(cd.get("complimentary_members", 0)) + 1
        paid = int(cd.get("paid_members", 0))
        t.set(ref, {"telegram_id": str(int(uid)), "source": "admin",
                    "granted_by": str(admin_id), "joined_at": datetime.now(timezone.utc),
                    "amount_kes": 0})
        t.set(campaign, {"complimentary_members": free, "total_members": paid + free}, merge=True)
        return True
    return apply(txn)


def confirm_mpesa_payment(uid, payment_id, receipt, pending_id):
    uid = str(int(uid))
    member_ref = _members().document(uid)
    campaign_ref = _campaign()
    payment_ref = db.db().collection("payments").document(str(payment_id))
    pending_ref = db.db().collection("mpesa_transactions").document(str(pending_id))
    txn = db.db().transaction()

    @firestore.transactional
    def apply(t):
        member = next(t.get(member_ref), None)
        prior = next(t.get(payment_ref), None)
        pending = next(t.get(pending_ref), None)
        camp = next(t.get(campaign_ref), None)
        if prior is not None and prior.exists:
            return {"processed": False, "reason": "duplicate_payment"}
        if pending is None or not pending.exists:
            return {"processed": False, "reason": "unknown_payment"}
        pd = pending.to_dict() or {}
        if str(pd.get("telegram_id")) != uid or pd.get("payment_type") != KIND or int(pd.get("amount", 0)) != ENTRY_KES:
            return {"processed": False, "reason": "invalid_payment"}
        cd = camp.to_dict() if camp is not None and camp.exists else {}
        if cd.get("status", "active") != "active":
            return {"processed": False, "reason": "tournament_finished"}
        existing_member = member.to_dict() if member is not None and member.exists else {}
        if existing_member and existing_member.get("source") != "admin":
            return {"processed": False, "reason": "already_paid_member"}
        paid = int(cd.get("paid_members", 0)) + 1
        free = max(0, int(cd.get("complimentary_members", 0)) - (1 if existing_member else 0))
        now = datetime.now(timezone.utc)
        t.set(member_ref, {"telegram_id": uid, "source": "mpesa", "joined_at": now,
                           "amount_kes": ENTRY_KES, "payment_id": str(payment_id),
                           "mpesa_receipt": str(receipt)}) 
        t.set(campaign_ref, {"paid_members": paid, "complimentary_members": free,
                             "total_members": paid + free, "prize_pool_kes": paid * ENTRY_KES,
                             "updated_at": now}, merge=True)
        t.set(payment_ref, {"payment_id": str(payment_id), "telegram_id": uid,
                            "amount": ENTRY_KES, "currency": "KES", "payment_type": KIND,
                            "provider": "mpesa", "mpesa_receipt": str(receipt),
                            "status": "success", "created_at": now,
                            "reconciliation_status": "confirmed_success"})
        t.update(pending_ref, {"status": "success", "payment_id": str(payment_id),
                               "mpesa_receipt": str(receipt), "paid_at": now,
                               "reconciliation_status": "confirmed_success"})
        return {"processed": True, "success": True, "telegram_id": uid}
    return apply(txn)


def leaderboard(limit=100):
    best = {}
    for snap in db.db().collection("scores").where("mode", "==", KIND).stream():
        item = snap.to_dict() or {}
        uid = str(item.get("telegram_id") or "")
        if not uid or not has_access(uid) or db.is_banned(uid):
            continue
        try:
            score = int(item.get("score", 0))
        except (TypeError, ValueError):
            continue
        if uid not in best or score > int(best[uid].get("score", 0)):
            best[uid] = item
    rows = sorted(best.values(), key=lambda x: -int(x.get("score", 0)))
    return rows[:max(1, min(1000, int(limit)))]
