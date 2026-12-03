import asyncio
import base64
import hmac
import logging
import os
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request

import database as db

logger = logging.getLogger(__name__)
router = APIRouter()
KENYA = ZoneInfo("Africa/Nairobi")
MONTHLY_MEMBERSHIP_KES = 200


def normalize_kenyan_phone(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("0") and len(digits) == 10:
        digits = "254" + digits[1:]
    elif digits.startswith("7") or digits.startswith("1"):
        if len(digits) == 9:
            digits = "254" + digits
    if not re.fullmatch(r"254[17]\d{8}", digits):
        raise ValueError("Enter a valid Kenyan mobile number, e.g. 0712345678.")
    return digits



async def reconcile_stale_mpesa_payments(application=None):
    """Check old STK requests with Daraja and apply only final query results."""
    key = os.getenv("MPESA_CONSUMER_KEY", "").strip()
    secret = os.getenv("MPESA_CONSUMER_SECRET", "").strip()
    passkey = os.getenv("MPESA_PASSKEY", "").strip()
    shortcode = os.getenv("MPESA_SHORTCODE", "").strip()
    environment = os.getenv("MPESA_ENVIRONMENT", "sandbox").strip().lower()
    if not all([key, secret, passkey, shortcode]) or environment not in ("sandbox", "production"):
        return

    base_url = (
        "https://sandbox.safaricom.co.ke"
        if environment == "sandbox"
        else "https://api.safaricom.co.ke"
    )
    candidates = db.list_mpesa_reconciliation_candidates()
    if not candidates:
        return

    try:
        async with httpx.AsyncClient(timeout=25) as client:
            token_response = await client.get(
                f"{base_url}/oauth/v1/generate",
                params={"grant_type": "client_credentials"},
                auth=(key, secret),
            )
            token_response.raise_for_status()
            access_token = token_response.json().get("access_token")
            if not access_token:
                raise RuntimeError("Daraja did not return an access token.")

            for item in candidates:
                now = datetime.now(KENYA).strftime("%Y%m%d%H%M%S")
                password = base64.b64encode(
                    f"{shortcode}{passkey}{now}".encode("utf-8")
                ).decode("utf-8")
                payload = {
                    "BusinessShortCode": shortcode,
                    "Password": password,
                    "Timestamp": now,
                    "CheckoutRequestID": item["checkout_request_id"],
                }
                try:
                    response = await client.post(
                        f"{base_url}/mpesa/stkpushquery/v1/query",
                        json=payload,
                        headers={"Authorization": f"Bearer {access_token}"},
                    )
                    response.raise_for_status()
                    result = response.json()
                    outcome = db.process_mpesa_query_result(
                        item["internal_id"], result
                    )
                    if (
                        outcome.get("reason") == "confirmed_failed"
                        and outcome.get("payment_type") in ("tournament_10k", "tournament_1k")
                        and outcome.get("telegram_id")
                    ):
                        import capacity_tournaments
                        capacity_tournaments.release_slot(
                            outcome["payment_type"], outcome["telegram_id"], "mpesa_query_failed", outcome.get("internal_id")
                        )
                    if outcome.get("success") and application and outcome.get("telegram_id"):
                        try:
                            text = (
                                "🎉 M-PESA PAYMENT CONFIRMED BY SAFARICOM!\\n\\n"
                                + (
                                    "Your KSh 25 weekly tournament entry is now confirmed."
                                    if outcome.get("payment_type") == "weekly_entry"
                                    else (
                                        "Your KSh 35 Mega Tournament membership is confirmed and counted toward the 100,000 target."
                                        if outcome.get("payment_type") == "mega_tournament"
                                        else (
                                            "Your KSh 50 entry to the 10,000-player tournament is confirmed."
                                            if outcome.get("payment_type") == "tournament_10k"
                                            else (
                                                "Your KSh 50 entry to the 1,000-player tournament is confirmed."
                                                if outcome.get("payment_type") == "tournament_1k"
                                                else "Your KSh 200 monthly membership is now active."
                                            )
                                        )
                                    )
                                )
                                + "\\n\\nYour payment was recovered automatically. "
                                "If the receipt is not yet displayed, it will be attached when Safaricom's callback arrives."
                            )
                            payment_type = result.get("payment_type")
                confirmations = {
                    "fan_zone": "Your KSh 25 Fan Zone entry is confirmed. You can now play and compete for the top-three prize shares.\\n\\n",
                    "weekly_entry": "Your KSh 25 weekly tournament entry is now confirmed for this week's session.\\n\\n",
                    "mega_tournament": "Your Mega Tournament payment is confirmed. Your unique paid membership has been counted toward the 100,000 target.\\n\\n",
                    "tournament_10k": "Your KSh 50 entry to the 10,000-player tournament is confirmed. You are eligible for its prizes.\\n\\n",
                    "tournament_1k": "Your KSh 50 entry to the 1,000-player tournament is confirmed. You are eligible for its prizes.\\n\\n",
                }
                endings = {
                    "weekly_entry": "Good luck in the weekly tournament!",
                    "mega_tournament": "The Mega Tournament will unlock when the 100,000 paid-member target is reached.",
                    "tournament_10k": "Good luck in the 10,000-player tournament!",
                    "tournament_1k": "Good luck in the 1,000-player tournament!",
                }
                message = (
                    "🎉 M-PESA PAYMENT CONFIRMED!\\n\\n"
                    + confirmations.get(payment_type, "Your NEON RUSH ARENA payment is confirmed.\\n\\n")
                    + f"Receipt: {result.get('receipt', 'confirmed')}\\n"
                    + endings.get(payment_type, "Good luck!")
                )
                await application.bot.send_message(
                    chat_id=int(result["telegram_id"]),
                    text=message,
                )
            except Exception:
                            logger.exception("Could not send reconciled M-Pesa confirmation.")
                except Exception:
                    logger.exception(
                        "M-Pesa reconciliation query failed for a pending checkout."
                    )
    except Exception:
        logger.exception("M-Pesa reconciliation batch failed.")


async def mpesa_reconciliation_loop(application=None):
    """Run reconciliation periodically; no new STK charges are ever initiated."""
    while True:
        try:
            await reconcile_stale_mpesa_payments(application)
        except Exception:
            logger.exception("Unexpected M-Pesa reconciliation loop error.")
        await asyncio.sleep(300)


async def initiate_stk_push(telegram_id, phone, payment_type="monthly_membership"):
    internal_id = uuid.uuid4().hex
    key = os.getenv("MPESA_CONSUMER_KEY", "").strip()
    secret = os.getenv("MPESA_CONSUMER_SECRET", "").strip()
    passkey = os.getenv("MPESA_PASSKEY", "").strip()
    # For Buy Goods, MPESA_SHORTCODE is the Safaricom-approved Store Number
    # used for Daraja Go-Live; the customer-facing Till is configured separately.
    shortcode = os.getenv("MPESA_SHORTCODE", "").strip()
    till_number = os.getenv("MPESA_TILL_NUMBER", "").strip()
    environment = os.getenv("MPESA_ENVIRONMENT", "sandbox").strip().lower()
    callback_secret = os.getenv("MPESA_CALLBACK_SECRET", "").strip()
    render_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

    if not all([key, secret, passkey, shortcode, callback_secret, render_url]):
        raise RuntimeError(
            "M-Pesa is not fully configured. The administrator must set "
            "MPESA_CALLBACK_SECRET and confirm the Daraja Sandbox credentials in Render."
        )
    if environment not in ("sandbox", "production"):
        raise RuntimeError("MPESA_ENVIRONMENT must be sandbox or production.")

    phone = normalize_kenyan_phone(phone)
    if payment_type == "weekly_entry":
        period_key = db.current_weekly_session()
        if db.has_weekly_entry(telegram_id, period_key):
            return {"already_active": True}
        amount = 25
        reference = "NRWEEKLY"
        description = "Weekly Tournament Entry"
    elif payment_type == "monthly_membership":
        period_key = db.current_month_key()
        if db.has_monthly_access(telegram_id, period_key):
            return {"already_active": True}
        amount = MONTHLY_MEMBERSHIP_KES
        reference = "NEONRUSH"
        description = "Monthly Membership"
    elif payment_type in ("tournament_10k", "tournament_1k"):
        import capacity_tournaments
        cfg = capacity_tournaments.TOURNAMENTS[payment_type]
        campaign = capacity_tournaments.get_status(payment_type)
        if campaign.get("status") == "finished":
            raise ValueError("This tournament has finished and is closed to new entries.")
        if capacity_tournaments.has_access(payment_type, telegram_id):
            return {"already_active": True}
        if environment != "production":
            raise RuntimeError("Live M-Pesa checkout requires MPESA_ENVIRONMENT=production in Render.")
        if capacity_tournaments.has_pending_payment(payment_type, telegram_id):
            raise ValueError("You already have a pending payment for this tournament. Complete or wait for it before starting another.")
        capacity_tournaments.reserve_slot(payment_type, telegram_id, "mpesa", checkout_id=internal_id, ttl_minutes=30)
        period_key = cfg["session_key"]
        amount = cfg["entry_kes"]
        reference = "NR" + cfg["slug"].upper()
        description = cfg["name"][:30]
    elif payment_type == "fan_zone":
        import fan_zone_tournament
        campaign = fan_zone_tournament.get_status()
        if campaign.get("status") == "finished":
            raise ValueError("Fan Zone Tournament has finished and is closed.")
        if fan_zone_tournament.has_access(telegram_id):
            return {"already_active": True}
        amount = fan_zone_tournament.ENTRY_KES
        period_key = "fan-zone-current"
        reference = "FANZONE"
        description = "Fan Zone Tournament Entry"
    elif payment_type == "mega_tournament":
        import mega_tournament
        campaign = mega_tournament.get_status()
        if campaign.get("status") == "finished":
            raise ValueError("The 100K Mega Tournament has finished and is no longer accepting entries.")
        if mega_tournament.has_access(telegram_id):
            return {"already_active": True}
        if mega_tournament.has_pending_payment(telegram_id):
            raise ValueError("You already have a pending Mega Tournament payment. Complete or wait for that M-Pesa request before starting another.")
        period_key = mega_tournament.SESSION_KEY
        amount = mega_tournament.ENTRY_KES
        reference = "NRMEGA100K"
        description = "100K Mega Tournament Entry"
    else:
        raise ValueError("Unsupported M-Pesa payment type.")

    base_url = (
        "https://sandbox.safaricom.co.ke"
        if environment == "sandbox"
        else "https://api.safaricom.co.ke"
    )
    callback_url = f"{render_url}/api/mpesa/callback/{callback_secret}"
    try:
        db.create_mpesa_pending(internal_id, telegram_id, phone, period_key, payment_type)
    except Exception:
        if payment_type in ("tournament_10k", "tournament_1k"):
            capacity_tournaments.release_slot(payment_type, telegram_id, "pending_record_creation_failed", internal_id)
        raise

    now = datetime.now(KENYA).strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        f"{shortcode}{passkey}{now}".encode("utf-8")
    ).decode("utf-8")
    # If a Till is configured, default to Buy Goods. Existing PayBill
    # sandbox setups continue to default to CustomerPayBillOnline.
    default_transaction_type = (
        "CustomerBuyGoodsOnline" if till_number else "CustomerPayBillOnline"
    )
    transaction_type = os.getenv(
        "MPESA_TRANSACTION_TYPE", default_transaction_type
    ).strip()
    if transaction_type == "CustomerBuyGoodsOnline" and not till_number:
        db.fail_mpesa_pending(internal_id, "Missing MPESA_TILL_NUMBER.")
        if payment_type in ("tournament_10k", "tournament_1k"):
            capacity_tournaments.release_slot(payment_type, telegram_id, "invalid_transaction_type_config", internal_id)
        raise RuntimeError(
            "Buy Goods is selected but MPESA_TILL_NUMBER is missing in Render."
        )

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            token_response = await client.get(
                f"{base_url}/oauth/v1/generate",
                params={"grant_type": "client_credentials"},
                auth=(key, secret),
            )
            token_response.raise_for_status()
            access_token = token_response.json().get("access_token")
            if not access_token:
                raise RuntimeError("Daraja did not return an access token.")

            payload = {
                "BusinessShortCode": shortcode,
                "Password": password,
                "Timestamp": now,
                "TransactionType": transaction_type,
                "Amount": amount,
                "PartyA": phone,
                "PartyB": (
                    till_number
                    if transaction_type == "CustomerBuyGoodsOnline"
                    else shortcode
                ),
                "PhoneNumber": phone,
                "CallBackURL": callback_url,
                "AccountReference": reference,
                "TransactionDesc": description,
            }
            response = await client.post(
                f"{base_url}/mpesa/stkpush/v1/processrequest",
                json=payload,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            response.raise_for_status()
            data = response.json()
    except Exception as exc:
        db.fail_mpesa_pending(internal_id, type(exc).__name__)
        if payment_type in ("tournament_10k", "tournament_1k"):
            capacity_tournaments.release_slot(payment_type, telegram_id, "provider_request_failed", internal_id)
        raise RuntimeError(
            "Safaricom could not be reached or rejected the request. Please try again."
        ) from exc

    if str(data.get("ResponseCode", "")) != "0":
        db.fail_mpesa_pending(internal_id, data.get("ResponseDescription") or data)
        if payment_type in ("tournament_10k", "tournament_1k"):
            capacity_tournaments.release_slot(payment_type, telegram_id, "provider_rejected", internal_id)
        raise RuntimeError(
            str(data.get("ResponseDescription") or "Safaricom rejected the STK request.")
        )

    checkout_id = data.get("CheckoutRequestID")
    merchant_id = data.get("MerchantRequestID")
    if not checkout_id or not merchant_id:
        db.fail_mpesa_pending(internal_id, "Missing Daraja request identifiers.")
        if payment_type in ("tournament_10k", "tournament_1k"):
            capacity_tournaments.release_slot(payment_type, telegram_id, "invalid_provider_response", internal_id)
        raise RuntimeError("Daraja response did not include payment request IDs.")

    db.update_mpesa_checkout(internal_id, checkout_id, merchant_id, {
        "response_code": data.get("ResponseCode"),
        "customer_message": data.get("CustomerMessage"),
    })
    return {
        "already_active": False,
        "customer_message": data.get("CustomerMessage")
            or "Check your phone and enter your M-Pesa PIN to complete payment.",
    }


@router.post("/api/mpesa/callback/{secret}")
async def mpesa_callback(secret: str, request: Request):
    expected = os.getenv("MPESA_CALLBACK_SECRET", "").strip()
    if not expected or not hmac.compare_digest(secret, expected):
        raise HTTPException(status_code=404, detail="Not found.")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid callback JSON.")

    result = db.process_mpesa_callback(payload)
    if (
        result.get("reason") == "provider_declined"
        and result.get("payment_type") in ("tournament_10k", "tournament_1k")
        and result.get("telegram_id")
    ):
        import capacity_tournaments
        capacity_tournaments.release_slot(
            result["payment_type"], result["telegram_id"], "mpesa_declined", result.get("internal_id")
        )
    if result.get("success") and result.get("telegram_id"):
        application = getattr(request.app.state, "bot_application", None)
        if application:
            try:
                await application.bot.send_message(
                    chat_id=int(result["telegram_id"]),
                    text=(
                        "🎉 M-PESA PAYMENT CONFIRMED!\n\n"
                        + (
                            "Your KSh 25 Fan Zone entry is confirmed. You can now play and compete for the top-three prize shares.\n\n"
                            if result.get("payment_type") == "fan_zone"
                            else (
                                "Your KSh 25 weekly tournament entry is now confirmed for this week's session.\n\n"
                                if result.get("payment_type") == "weekly_entry"
                                else (
                                "Your Mega Tournament payment is confirmed. Your unique paid membership has been counted toward the 100,000 target.\n\n"
                                if result.get("payment_type") == "mega_tournament"
                                else (
                                    "Your KSh 50 entry to the 10,000-player tournament is confirmed. You are eligible for its prizes.\n\n"
                                    if result.get("payment_type") == "tournament_10k"
                                    else (
                                        "Your KSh 50 entry to the 1,000-player tournament is confirmed. You are eligible for its prizes.\n\n"
                                        if result.get("payment_type") == "tournament_1k"
                                        else "Your KSh 200 NEON RUSH ARENA monthly membership is now active until the end of this month.\n\n"
                                    )
                                )
                            )
                        )
                        + f"Receipt: {result.get('receipt', 'confirmed')}\n"
                        + (
                            "Good luck in the weekly tournament!"
                            if result.get("payment_type") == "weekly_entry"
                            else (
                                "The Mega Tournament will unlock when the 100,000 paid-member target is reached."
                                if result.get("payment_type") == "mega_tournament"
                                else (
                                    "Good luck in the 10,000-player tournament!"
                                    if result.get("payment_type") == "tournament_10k"
                                    else (
                                        "Good luck in the 1,000-player tournament!"
                                        if result.get("payment_type") == "tournament_1k"
                                        else "Good luck!"
                                    )
                                )
                            )
                        )
                    ),
                )
            except Exception:
                logger.exception("Could not send M-Pesa confirmation to player.")

    return {"ResultCode": 0, "ResultDesc": "Accepted"}
