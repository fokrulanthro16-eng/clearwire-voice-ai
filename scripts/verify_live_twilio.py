"""Verify Twilio credentials, purchased phone number, Voice webhook, and live endpoints."""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx
from twilio.request_validator import RequestValidator
from twilio.rest import Client

# Allow running directly as `python scripts/verify_live_twilio.py`
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import Settings, get_settings


def configure_twilio_webhook(
    settings: Settings,
    client: Client | None = None,
) -> dict[str, Any]:
    """Verify Twilio REST credentials, confirm phone number, and set incoming voice webhook."""
    sid = settings.TWILIO_ACCOUNT_SID.strip()
    token = settings.TWILIO_AUTH_TOKEN.strip()
    phone = settings.TWILIO_PHONE_NUMBER.strip()
    base_url = settings.effective_public_base_url.rstrip("/")

    if not sid or not token:
        raise ValueError("Missing TWILIO_ACCOUNT_SID or TWILIO_AUTH_TOKEN in .env.")
    if not phone or phone == "+15550108840" or not phone.startswith("+"):
        raise ValueError("Set your purchased TWILIO_PHONE_NUMBER (E.164 format) in .env first.")
    if not base_url.startswith("https://") or "localhost" in base_url or "127.0.0.1" in base_url:
        raise ValueError(
            f"PUBLIC_BASE_URL must be an HTTPS public URL (ngrok, Render, or Railway), got: {base_url}"
        )

    twilio_client = client or Client(sid, token)

    account = twilio_client.api.accounts(sid).fetch()
    try:
        bal = twilio_client.balance.fetch()
        balance_info = f"{bal.balance} {bal.currency}"
    except Exception:
        balance_info = "unavailable"

    matches = twilio_client.incoming_phone_numbers.list(phone_number=phone, limit=1)
    if not matches:
        raise LookupError(f"Phone number {phone} was not found on Twilio account {sid}.")

    number_record = matches[0]
    voice_webhook_url = f"{base_url}/voice/inbound"
    updated = twilio_client.incoming_phone_numbers(number_record.sid).update(
        voice_url=voice_webhook_url,
        voice_method="POST",
    )

    return {
        "account_sid": sid,
        "account_name": getattr(account, "friendly_name", sid),
        "account_status": getattr(account, "status", "unknown"),
        "balance": balance_info,
        "phone_number": getattr(updated, "phone_number", phone),
        "phone_sid": number_record.sid,
        "voice_url": getattr(updated, "voice_url", voice_webhook_url),
        "voice_method": getattr(updated, "voice_method", "POST"),
    }


def verify_public_endpoints(
    settings: Settings,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Verify live /health and POST /voice/inbound TwiML under PUBLIC_BASE_URL."""
    base_url = settings.effective_public_base_url.rstrip("/")
    expected_ws_url = f"wss://{settings.effective_public_host}/ws/relay"
    health_url = f"{base_url}/health"
    incoming_url = f"{base_url}/voice/inbound"

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    try:
        health_resp = client.get(health_url)
        if health_resp.status_code != 200:
            raise RuntimeError(f"GET {health_url} returned HTTP {health_resp.status_code}.")
        health_json = health_resp.json()
        if health_json.get("status") != "ok":
            raise RuntimeError(f"GET {health_url} unexpected payload: {health_json}")

        form_params = {"CallSid": "CA_VERIFY_LIVE_CHECK", "From": settings.TWILIO_PHONE_NUMBER}
        headers: dict[str, str] = {}
        if settings.validate_signature and settings.TWILIO_AUTH_TOKEN:
            sig = RequestValidator(settings.TWILIO_AUTH_TOKEN).compute_signature(
                incoming_url,
                form_params,
            )
            headers["X-Twilio-Signature"] = sig

        twiml_resp = client.post(incoming_url, data=form_params, headers=headers)
        if twiml_resp.status_code != 200:
            raise RuntimeError(
                f"POST {incoming_url} returned HTTP {twiml_resp.status_code}: {twiml_resp.text}"
            )

        root = ET.fromstring(twiml_resp.text)
        relay = root.find("./Connect/ConversationRelay")
        if relay is None:
            raise RuntimeError("TwiML response is missing <Connect><ConversationRelay>.")
        if relay.attrib.get("url") != expected_ws_url:
            raise RuntimeError(
                f"Unexpected ConversationRelay URL: {relay.attrib.get('url')} != {expected_ws_url}"
            )

        return {
            "health_status": health_json.get("status"),
            "relay_url": relay.attrib.get("url"),
            "dtmf_detection": relay.attrib.get("dtmfDetection"),
            "interruptible": relay.attrib.get("interruptible"),
        }
    finally:
        if owns_client:
            client.close()


def main() -> int:
    settings = get_settings()
    try:
        twilio_res = configure_twilio_webhook(settings)
        endpoint_res = verify_public_endpoints(settings)
    except Exception as exc:
        print(f"[ERROR] {exc}")
        return 1

    print("[OK] Twilio live verification succeeded:")
    print(f"  Account      : {twilio_res['account_name']} ({twilio_res['account_status']})")
    print(f"  Balance      : {twilio_res['balance']}")
    print(f"  Phone Number : {twilio_res['phone_number']} ({twilio_res['phone_sid']})")
    print(f"  Voice URL    : {twilio_res['voice_method']} {twilio_res['voice_url']}")
    print(f"  Health Check : {endpoint_res['health_status']}")
    print(f"  Relay WSS    : {endpoint_res['relay_url']}")
    print(
        "\nNext step: confirm DRY_RUN_TWILIO=false and VALIDATE_TWILIO_SIGNATURE=true in your environment."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
