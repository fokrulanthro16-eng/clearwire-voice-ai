import asyncio
import logging
import re
import uuid
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from twilio.base.exceptions import TwilioRestException
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from app.config import Settings

logger = logging.getLogger("clearwire.twilio")


def clean_public_host(public_host: str) -> str:
    """Strip scheme and trailing slashes from PUBLIC_HOST."""
    host = (public_host or "localhost:8000").strip()
    for prefix in ("https://", "http://", "wss://", "ws://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix):]
    return host.rstrip("/")


def build_outbound_twiml(payout: dict[str, Any], public_host: str) -> str:
    """Build ConversationRelay TwiML for an outbound verification call."""
    host = clean_public_host(public_host)
    relay_url = f"wss://{host}/ws/relay"
    greeting = (
        f"ClearWire verifying {payout['vendor_name']} {payout['id']} for "
        f"{payout['amount_display']}, please enter your four-digit PIN."
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f"    <ConversationRelay url={quoteattr(relay_url)} "
        'dtmfDetection="true" interruptible="true" welcomeGreetingInterruptible="true" '
        'interruptSensitivity="medium" '
        f"welcomeGreeting={quoteattr(greeting)}>\n"
        f'      <Parameter name="payout_id" value={quoteattr(payout["id"])}/>\n'
        '      <Parameter name="direction" value="outbound"/>\n'
        "    </ConversationRelay>\n"
        "  </Connect>\n"
        "</Response>"
    )


def build_inbound_twiml(payout: dict[str, Any] | None, public_host: str) -> str:
    """Build ConversationRelay TwiML for an inbound verification call."""
    host = clean_public_host(public_host)
    relay_url = f"wss://{host}/ws/relay"
    if payout:
        greeting = (
            f"ClearWire verifying {payout['vendor_name']} {payout['id']} for "
            f"{payout['amount_display']}, please enter your four-digit PIN."
        )
        param_xml = (
            f'      <Parameter name="payout_id" value={quoteattr(payout["id"])}/>\n'
            '      <Parameter name="direction" value="inbound"/>\n'
        )
    else:
        greeting = "ClearWire verification, please say invoice 8841, 8842, or 8843."
        param_xml = '      <Parameter name="direction" value="inbound"/>\n'

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f"    <ConversationRelay url={quoteattr(relay_url)} "
        'dtmfDetection="true" interruptible="true" welcomeGreetingInterruptible="true" '
        'interruptSensitivity="medium" '
        f"welcomeGreeting={quoteattr(greeting)}>\n"
        f"{param_xml}"
        "    </ConversationRelay>\n"
        "  </Connect>\n"
        "</Response>"
    )


def verify_twilio_signature(
    url: str,
    params: dict[str, Any],
    signature: str,
    auth_token: str,
    enforce: bool,
) -> bool:
    """Validate X-Twilio-Signature when enforcement is enabled."""
    if not enforce:
        return True
    if not auth_token or not signature:
        return False
    validator = RequestValidator(auth_token)
    return bool(validator.validate(url, params, signature))


def _normalize_phone_digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def is_same_phone(phone_a: str, phone_b: str) -> bool:
    """Return True when two phone strings represent the same phone number."""
    da = _normalize_phone_digits(phone_a)
    db = _normalize_phone_digits(phone_b)
    return bool(da and db and da == db)


def resolve_external_phone(
    setup_msg: dict[str, Any],
    settings: Settings,
    stored_phone: str = "",
) -> str:
    """Resolve the external caller/callee E.164 number, never returning our Twilio number."""
    params = setup_msg.get("customParameters") or {}
    direction = (params.get("direction") or setup_msg.get("direction") or "").strip().lower()
    our_number = settings.TWILIO_PHONE_NUMBER

    from_num = (setup_msg.get("from") or "").strip()
    to_num = (setup_msg.get("to") or "").strip()
    param_phone = (params.get("caller_phone") or "").strip()
    stored = (stored_phone or "").strip()

    if direction == "outbound":
        candidates = [stored, to_num, param_phone, from_num]
    else:
        candidates = [from_num, to_num, param_phone, stored]

    for candidate in candidates:
        if candidate and not is_same_phone(candidate, our_number):
            return candidate
    return ""


def _format_twilio_error(action: str, exc: Exception) -> str:
    if isinstance(exc, TwilioRestException):
        detail = (exc.msg or str(exc)).splitlines()[0].strip()
        return f"Twilio {action} failed (code {exc.code}): {detail}"
    return f"Twilio {action} failed: {exc}"


def place_outbound_call(payout: dict[str, Any], to_phone: str, settings: Settings) -> dict[str, Any]:
    """Initiate an outbound Twilio call or simulate one in DRY_RUN_TWILIO mode."""
    if settings.DRY_RUN_TWILIO:
        call_sid = f"CA_DRY_{uuid.uuid4().hex[:16]}"
        logger.info(
            "DRY_RUN_TWILIO outbound call | payout=%s to=%s call_sid=%s",
            payout["id"],
            to_phone,
            call_sid,
        )
        return {
            "ok": True,
            "dry_run": True,
            "call_sid": call_sid,
            "to": to_phone,
            "from": settings.TWILIO_PHONE_NUMBER,
        }

    if not settings.TWILIO_ACCOUNT_SID or not settings.TWILIO_AUTH_TOKEN:
        return {"ok": False, "error": "Twilio credentials are not configured.", "status_code": 400}

    base_url = settings.effective_public_base_url
    twiml_url = f"{base_url}/voice/outbound/{escape(payout['id'])}"
    try:
        client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
        call = client.calls.create(
            to=to_phone,
            from_=settings.TWILIO_PHONE_NUMBER,
            url=twiml_url,
        )
        return {
            "ok": True,
            "dry_run": False,
            "call_sid": call.sid,
            "to": to_phone,
            "from": settings.TWILIO_PHONE_NUMBER,
        }
    except Exception as exc:
        logger.warning("Outbound call error for %s: %s", to_phone, exc)
        status_code = 400 if isinstance(exc, TwilioRestException) and exc.status in (400, 403, 404) else 502
        return {
            "ok": False,
            "error": _format_twilio_error("outbound call", exc),
            "status_code": status_code,
        }


async def place_outbound_call_async(
    payout: dict[str, Any],
    to_phone: str,
    settings: Settings,
) -> dict[str, Any]:
    """Run outbound Twilio call placement off the async event loop."""
    return await asyncio.to_thread(place_outbound_call, payout, to_phone, settings)


def format_sms_receipt(payout: dict[str, Any]) -> str:
    """Format the concise SHA-256 audit receipt SMS payload."""
    reason = payout.get("decision_reason") or "RESOLVED"
    receipt = payout.get("receipt_code") or "PENDING"
    return (
        f"ClearWire Receipt | {payout['id']} ({payout['vendor_name']}) | "
        f"{payout['amount_display']} | {payout['status']} [{reason}] | "
        f"SHA256: {receipt}"
    )


def send_sms_receipt(payout: dict[str, Any], to_phone: str, settings: Settings) -> dict[str, Any]:
    """Send SMS receipt via Twilio Messaging API or log exact payload in dry-run mode."""
    body = format_sms_receipt(payout)
    target = (to_phone or "").strip()

    if settings.DRY_RUN_TWILIO or not target or not (settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN):
        logger.info("DRY_RUN_TWILIO SMS receipt | to=%s | body=%s", target or "LOCAL_SIM", body)
        return {
            "ok": True,
            "dry_run": True,
            "sms_status": "DRY_RUN_LOGGED",
            "sms_body": body,
            "to": target or "LOCAL_SIM",
        }

    if target.lower().startswith("client:"):
        logger.info("WebRTC browser session receipt logged | to=%s | body=%s", target, body)
        return {
            "ok": True,
            "dry_run": False,
            "sms_status": "BROWSER_SESSION_LOGGED",
            "sms_body": body,
            "to": target,
        }

    if is_same_phone(target, settings.TWILIO_PHONE_NUMBER):
        logger.warning("Blocked SMS receipt because recipient matches Twilio sender number: %s", target)
        return {
            "ok": False,
            "dry_run": False,
            "sms_status": "SKIPPED_SAME_NUMBER",
            "sms_body": body,
            "to": target,
            "error": "Recipient number matches TWILIO_PHONE_NUMBER.",
        }

    try:
        client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
        msg_service_sid = (settings.TWILIO_MESSAGING_SERVICE_SID or "").strip()
        msg_kwargs: dict[str, Any] = {"body": body, "to": target}
        if msg_service_sid:
            msg_kwargs["messaging_service_sid"] = msg_service_sid
        else:
            msg_kwargs["from_"] = settings.TWILIO_PHONE_NUMBER
        message = client.messages.create(**msg_kwargs)
        return {
            "ok": True,
            "dry_run": False,
            "sms_status": f"SENT ({message.sid})",
            "sms_body": body,
            "to": target,
            "sid": message.sid,
        }
    except Exception as exc:
        err_msg = _format_twilio_error("SMS", exc)
        logger.warning("SMS receipt dispatch failed for %s: %s", target, err_msg)
        code = getattr(exc, "code", "ERR")
        return {
            "ok": False,
            "dry_run": False,
            "sms_status": f"DELIVERY_FAILED ({code})",
            "sms_body": body,
            "to": target,
            "error": err_msg,
        }


async def send_sms_receipt_async(
    payout: dict[str, Any],
    to_phone: str,
    settings: Settings,
) -> dict[str, Any]:
    """Run Twilio SMS receipt dispatch off the async event loop."""
    return await asyncio.to_thread(send_sms_receipt, payout, to_phone, settings)


def mint_voice_access_token(
    settings: Settings,
    identity: str = "clearwire_demo_vendor",
    key_cache: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Mint a Twilio Voice AccessToken with incoming_allow=True, reusing or provisioning an API key."""
    account_sid = (settings.TWILIO_ACCOUNT_SID or "").strip()
    if not account_sid:
        return {"ok": False, "error": "TWILIO_ACCOUNT_SID is not configured.", "status_code": 400}

    key_sid = (settings.TWILIO_API_KEY_SID or "").strip()
    key_secret = (settings.TWILIO_API_KEY_SECRET or "").strip()
    auto_provisioned = False

    if (not key_sid or not key_secret) and key_cache is not None:
        key_sid = (key_cache.get("sid") or "").strip()
        key_secret = (key_cache.get("secret") or "").strip()

    if not key_sid or not key_secret:
        auth_token = (settings.TWILIO_AUTH_TOKEN or "").strip()
        if not auth_token:
            return {
                "ok": False,
                "error": "TWILIO_API_KEY_SID/SECRET or TWILIO_AUTH_TOKEN is required to mint a voice token.",
                "status_code": 400,
            }
        try:
            client = Client(account_sid, auth_token)
            key = client.new_keys.create(friendly_name="ClearWire Voice WebRTC")
            key_sid = key.sid
            key_secret = key.secret
            auto_provisioned = True
            if key_cache is not None:
                key_cache["sid"] = key_sid
                key_cache["secret"] = key_secret
            logger.info(
                "Auto-provisioned Twilio API Key %s; set TWILIO_API_KEY_SID and TWILIO_API_KEY_SECRET in env to persist across restarts.",
                key_sid,
            )
        except Exception as exc:
            logger.warning("Twilio API key provisioning failed: %s", exc)
            status_code = 400 if isinstance(exc, TwilioRestException) and exc.status in (400, 401, 403, 404) else 502
            return {
                "ok": False,
                "error": _format_twilio_error("API key provisioning", exc),
                "status_code": status_code,
            }

    clean_identity = re.sub(r"[^A-Za-z0-9_]", "_", (identity or "clearwire_demo_vendor").strip()) or "clearwire_demo_vendor"
    token = AccessToken(account_sid, key_sid, key_secret, identity=clean_identity, ttl=3600)
    token.add_grant(VoiceGrant(incoming_allow=True))
    jwt_token = token.to_jwt()
    if isinstance(jwt_token, bytes):
        jwt_token = jwt_token.decode("utf-8")

    return {
        "ok": True,
        "token": jwt_token,
        "identity": clean_identity,
        "api_key_sid": key_sid,
        "auto_provisioned": auto_provisioned,
    }


async def mint_voice_access_token_async(
    settings: Settings,
    identity: str = "clearwire_demo_vendor",
    key_cache: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Mint a Twilio Voice AccessToken off the async event loop."""
    return await asyncio.to_thread(mint_voice_access_token, settings, identity, key_cache)
