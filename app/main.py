import asyncio
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.database import (
    get_payout,
    get_top_pending_payout,
    init_db,
    list_call_events,
    list_payouts,
    reset_demo_db,
)
from app.relay_engine import DashboardHub, RelayEngine
from app.twilio_client import (
    build_inbound_twiml,
    build_outbound_twiml,
    mint_voice_access_token_async,
    place_outbound_call_async,
    verify_twilio_signature,
)
from app.verifier import TERMINAL_STATES, VerificationEngine

E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
BROWSER_VOICE_IDENTITY = "clearwire_demo_vendor"


class TriggerCallRequest(BaseModel):
    payout_id: str
    phone_number: str = ""
    passcode: str
    mode: str = "pstn"


class VoiceTokenRequest(BaseModel):
    passcode: str
    identity: str = BROWSER_VOICE_IDENTITY


def _build_twilio_validation_url(request: Request, settings: Settings) -> str:
    """Resolve the exact URL Twilio signed, accounting for HTTPS reverse proxies."""
    public_base = settings.effective_public_base_url
    query = f"?{request.url.query}" if request.url.query else ""
    if public_base.startswith("https://"):
        return f"{public_base}{request.url.path}{query}"
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if forwarded_proto == "https":
        host = (
            request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
            or request.headers.get("Host", "").strip()
            or settings.effective_public_host
        )
        return f"https://{host}{request.url.path}{query}"
    return str(request.url)


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    """Create and configure the ClearWire FastAPI application."""
    settings = custom_settings or get_settings()
    init_db(settings.DATABASE_PATH)

    started_at = time.monotonic()
    hub = DashboardHub()
    verifier = VerificationEngine(settings.DATABASE_PATH, max_pin_attempts=settings.MAX_PIN_ATTEMPTS)
    relay_engine = RelayEngine(settings=settings, verifier=verifier, hub=hub)
    call_rate_buckets: dict[str, deque[float]] = defaultdict(deque)
    voice_api_key_cache: dict[str, str] = {}

    static_dir = Path(__file__).resolve().parent.parent / "static"

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        warmup_task = asyncio.create_task(relay_engine.warmup())
        try:
            yield
        finally:
            if not warmup_task.done():
                warmup_task.cancel()

    app = FastAPI(title="ClearWire", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.hub = hub
    app.state.verifier = verifier
    app.state.relay_engine = relay_engine
    app.state.rate_buckets = call_rate_buckets
    app.state.voice_api_key_cache = voice_api_key_cache

    @app.get("/")
    async def serve_console() -> FileResponse:
        return FileResponse(static_dir / "index.html")

    @app.get("/twilio.min.js")
    async def serve_twilio_sdk() -> FileResponse:
        return FileResponse(static_dir / "twilio.min.js", media_type="application/javascript")

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health() -> dict[str, Any]:
        payouts = list_payouts(settings.DATABASE_PATH)
        return {
            "status": "ok",
            "db": "ok",
            "payout_count": len(payouts),
            "active_calls": relay_engine.active_calls_count,
            "uptime_seconds": round(time.monotonic() - started_at, 1),
            "dry_run_twilio": settings.DRY_RUN_TWILIO,
            "validate_twilio_signature": settings.validate_signature,
        }

    @app.get("/api/state")
    async def get_state() -> dict[str, Any]:
        return {
            "payouts": list_payouts(settings.DATABASE_PATH),
            "events": list_call_events(settings.DATABASE_PATH, limit=100),
            "twilio_phone_number": settings.TWILIO_PHONE_NUMBER,
            "dry_run_twilio": settings.DRY_RUN_TWILIO,
            "public_base_url": settings.effective_public_base_url,
            "public_host": settings.effective_public_host,
        }

    @app.post("/api/reset")
    async def reset_demo() -> dict[str, Any]:
        payouts = reset_demo_db(settings.DATABASE_PATH)
        verifier._dtmf_buffers.clear()
        call_rate_buckets.clear()
        payload = {"type": "full_state", "payouts": payouts, "events": []}
        await hub.broadcast(payload)
        return {"ok": True, "payouts": payouts}

    @app.post("/api/voice-token")
    async def create_voice_token(body: VoiceTokenRequest) -> dict[str, Any]:
        if body.passcode.strip() != settings.JUDGE_PASSCODE:
            raise HTTPException(status_code=403, detail="Invalid judge passcode.")

        token_res = await mint_voice_access_token_async(
            settings,
            identity=body.identity or BROWSER_VOICE_IDENTITY,
            key_cache=voice_api_key_cache,
        )
        if not token_res.get("ok"):
            raise HTTPException(
                status_code=token_res.get("status_code", 502),
                detail=token_res.get("error", "Failed to mint Twilio voice token."),
            )
        return {
            "ok": True,
            "token": token_res["token"],
            "identity": token_res["identity"],
            "auto_provisioned": token_res["auto_provisioned"],
        }

    async def _trigger_outbound_call(body: TriggerCallRequest, request: Request) -> dict[str, Any]:
        if body.passcode.strip() != settings.JUDGE_PASSCODE:
            raise HTTPException(status_code=403, detail="Invalid judge passcode.")

        mode = (body.mode or "pstn").strip().lower()
        raw_phone = (body.phone_number or "").strip()
        is_browser_target = mode == "browser" or raw_phone.lower() == f"client:{BROWSER_VOICE_IDENTITY}"
        if is_browser_target:
            target = f"client:{BROWSER_VOICE_IDENTITY}"
        else:
            if not E164_RE.match(raw_phone):
                raise HTTPException(status_code=422, detail="Phone number must be in E.164 format, e.g. +14155550199.")
            target = raw_phone

        payout = get_payout(settings.DATABASE_PATH, body.payout_id)
        if not payout:
            raise HTTPException(status_code=404, detail="Payout not found.")
        if payout["status"] in TERMINAL_STATES:
            raise HTTPException(status_code=409, detail=f"Payout is already {payout['status']}.")

        client_ip = request.client.host if request.client else "local"
        bucket_key = f"{'browser' if is_browser_target else 'pstn'}:{client_ip}"
        hourly_limit = (
            settings.BROWSER_RATE_LIMIT_CALLS_PER_HOUR
            if is_browser_target
            else settings.RATE_LIMIT_CALLS_PER_HOUR
        )
        now = time.monotonic()
        bucket = call_rate_buckets[bucket_key]
        while bucket and now - bucket[0] > 3600:
            bucket.popleft()
        if len(bucket) >= hourly_limit:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit reached ({hourly_limit} outbound calls per hour).",
            )
        bucket.append(now)

        call_res = await place_outbound_call_async(payout, target, settings)
        if not call_res.get("ok"):
            raise HTTPException(
                status_code=call_res.get("status_code", 502),
                detail=call_res.get("error", "Failed to start call."),
            )

        verifier.start_call(payout["id"], call_res["call_sid"], caller_phone=target)
        updated = get_payout(settings.DATABASE_PATH, payout["id"])
        await hub.broadcast({"type": "payout_update", "payout": updated})
        await relay_engine._broadcast_event(
            payout["id"],
            "CALL",
            (
                f"Dry-run outbound call staged for {target} ({call_res['call_sid']}). "
                "Run scripts/simulate_call.py to interact locally."
                if call_res.get("dry_run")
                else f"Outbound Twilio call placed to {target} ({call_res['call_sid']})."
            ),
            call_sid=call_res["call_sid"],
        )
        return {"ok": True, "call": call_res, "payout": updated}

    @app.post("/voice/outbound")
    async def voice_outbound_trigger(body: TriggerCallRequest, request: Request) -> dict[str, Any]:
        return await _trigger_outbound_call(body, request)

    @app.post("/api/calls/outbound")
    async def api_calls_outbound(body: TriggerCallRequest, request: Request) -> dict[str, Any]:
        return await _trigger_outbound_call(body, request)

    @app.post("/api/calls/trigger")
    async def trigger_call(body: TriggerCallRequest, request: Request) -> dict[str, Any]:
        return await _trigger_outbound_call(body, request)

    async def _validate_twilio_request(request: Request) -> None:
        if not settings.validate_signature:
            return
        form_data = await request.form()
        params = {k: str(v) for k, v in form_data.items()}
        sig = request.headers.get("X-Twilio-Signature", "")
        validation_url = _build_twilio_validation_url(request, settings)
        valid = verify_twilio_signature(
            validation_url,
            params,
            sig,
            settings.TWILIO_AUTH_TOKEN,
            enforce=True,
        )
        if not valid:
            raise HTTPException(status_code=403, detail="Invalid Twilio signature.")

    @app.post("/voice/outbound/{payout_id}")
    @app.post("/twiml/outbound/{payout_id}")
    async def twiml_outbound(payout_id: str, request: Request) -> Response:
        await _validate_twilio_request(request)
        payout = get_payout(settings.DATABASE_PATH, payout_id)
        if not payout:
            raise HTTPException(status_code=404, detail="Payout not found.")
        xml_body = build_outbound_twiml(payout, settings.effective_public_host)
        return Response(content=xml_body, media_type="application/xml")

    @app.post("/voice/incoming")
    @app.post("/voice/inbound")
    @app.post("/twiml/inbound")
    async def twiml_inbound(request: Request) -> Response:
        await _validate_twilio_request(request)
        payout = get_top_pending_payout(settings.DATABASE_PATH)
        xml_body = build_inbound_twiml(payout, settings.effective_public_host)
        return Response(content=xml_body, media_type="application/xml")

    @app.websocket("/ws/relay")
    async def ws_relay(websocket: WebSocket) -> None:
        await relay_engine.handle_websocket(websocket)

    @app.websocket("/ws/dashboard")
    async def ws_dashboard(websocket: WebSocket) -> None:
        await hub.connect(websocket)
        try:
            await websocket.send_json(
                {
                    "type": "full_state",
                    "payouts": list_payouts(settings.DATABASE_PATH),
                    "events": list_call_events(settings.DATABASE_PATH, limit=100),
                }
            )
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            await hub.disconnect(websocket)
        except Exception:
            await hub.disconnect(websocket)

    return app


app = create_app()
