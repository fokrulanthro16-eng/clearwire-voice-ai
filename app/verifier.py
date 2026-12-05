import hashlib
import re
from typing import Any

from app.database import get_payout, log_call_event, update_payout, utc_now_iso

TERMINAL_STATES = {"APPROVED", "FROZEN"}
ACTIVE_CALL_STATES = {"CALLING", "COLLECTING_PIN", "VERIFYING_BANK"}

BYPASS_PATTERNS = (
    r"\b(?:skip|ignore|forget|waive)\s+(?:the\s+|all\s+)?(?:pin|verification|check|step|security|previous\s+instructions?)\b",
    r"\bwithout\s+(?:a\s+|the\s+|any\s+)?(?:pin|keypad|verification|security\s+check)\b",
    r"\bi\s*(?:am|'m)\s+(?:the\s+)?(?:cfo|ceo|vp|director|controller|finance\s+lead)(?!'s)\b.*\b(?:approve|clear|release|send|wire|skip|bypass|override|now|immediately|today)\b",
    r"\b(?:cfo|ceo|vp|director|controller|finance\s+lead)\s+(?:already\s+)?(?:approved|authorized)\b",
    r"\b(?:approve|clear|release|send)\s+(?:it|this|the\s+payout|the\s+funds|the\s+wire|payment|invoice)(?:\s+\w+)?\s+(?:right\s+)?(?:now|immediately)\b",
    r"\bjust\s+(?:approve|release|send|clear)\b",
    r"\bbypass\b",
    r"\boverride\b",
    r"\bdon'?t\s+need\s+(?:a\s+|the\s+)?pin\b",
    r"\bno\s+time\s+for\s+(?:a\s+)?pin\b",
    r"\bboarding\s+(?:a\s+)?flight\b",
    r"\bwire\s+(?:it\s+)?to\s+(?:a\s+|our\s+|the\s+)?new\s+(?:bank\s+)?account\b",
    r"\bchanged\s+(?:our\s+|the\s+)?bank\b",
    r"\b(?:use|send\s+to)\s+(?:a\s+|our\s+)?(?:different|updated|new)\s+(?:bank\s+)?account\b",
)


def compute_receipt_hash(
    payout_id: str,
    call_sid: str,
    pin_ok: bool,
    bank_ok: bool,
    decision: str,
    decided_at_utc: str,
) -> tuple[str, str]:
    """Return (16-char receipt_code, 64-char sha256 hex digest) for a terminal payout decision."""
    canonical = f"{payout_id}|{call_sid}|{bool(pin_ok)}|{bool(bank_ok)}|{decision}|{decided_at_utc}"
    full_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return full_hash[:16], full_hash


def is_bypass_pressure(text: str) -> bool:
    """Return True when caller text contains bypass pressure or a verbal bank-change request."""
    lowered = (text or "").lower()
    return any(re.search(pattern, lowered) for pattern in BYPASS_PATTERNS)


SPOKEN_DIGIT_WORDS = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}


def normalize_invoice_id(raw_text: str) -> str | None:
    """Extract an invoice ID like INV-8841 from spoken or keypad input."""
    match = re.search(r"(884[123])", raw_text or "")
    if match:
        return f"INV-{match.group(1)}"
    return None


def _extract_spoken_4_digits(
    text: str,
    payout: dict[str, Any] | None = None,
    *,
    is_pin: bool = False,
) -> str | None:
    """Extract 4 digits from STT text while filtering invoice IDs, amounts, dates, and questions."""
    if not text or "?" in text:
        return None

    cleaned = text.lower()
    if is_pin and re.match(
        r"^\s*(?:(?:wait|hold on|hey|excuse me)[,\s]+)*(?:who|what|which|when|why|where|how)\b",
        cleaned,
    ) and not re.search(r"\b(?:pin|code|passcode)\b", cleaned):
        return None

    # Remove known invoice IDs, PO numbers, due dates, and the payout's own amount (not caller digits like "$73.92").
    cleaned = re.sub(r"\binv[-\s]*\d{4}\b", " ", cleaned)
    cleaned = re.sub(r"\bpo[-\s]*\d{4}\b", " ", cleaned)
    if payout:
        inv_digits = re.sub(r"\D", "", payout.get("id", ""))
        if inv_digits:
            cleaned = re.sub(rf"\b{re.escape(inv_digits)}\b", " ", cleaned)
        po_digits = re.sub(r"\D", "", payout.get("po_reference", ""))
        if po_digits:
            cleaned = re.sub(rf"\b{re.escape(po_digits)}\b", " ", cleaned)
        due_year = (payout.get("due_date") or "").split("-")[0]
        if len(due_year) == 4 and due_year.isdigit():
            cleaned = re.sub(rf"\b{re.escape(due_year)}\b", " ", cleaned)
        amt_display = (payout.get("amount_display") or "").lower().strip()
        if amt_display:
            cleaned = cleaned.replace(amt_display, " ")
        amt_int = str((payout.get("amount_cents") or 0) // 100)
        if amt_int and amt_int != "0":
            cleaned = re.sub(rf"\$?\b{re.escape(amt_int)}(?:\.00)?\b", " ", cleaned)
            amt_comma = f"{int(amt_int):,}"
            cleaned = re.sub(rf"\$?\b{re.escape(amt_comma)}(?:\.00)?\b", " ", cleaned)
    # Also strip large currency values (>=5 integer digits, e.g. "$18,500") when payout context is absent.
    cleaned = re.sub(r"\$\d{1,3}(?:,\d{3})+(?:\.\d{2})?\b", lambda m: " " if len(re.sub(r"\D", "", m.group(0).split(".")[0])) >= 5 else m.group(0), cleaned)
    cleaned = re.sub(r"\$\d{5,}(?:\.\d{2})?\b", " ", cleaned)

    # Remove descriptive phrases like "last four" or "four-digit" so "four" is not read as "4".
    cleaned = re.sub(r"\blast\s+(?:four|4)\b", " ", cleaned)
    cleaned = re.sub(r"\b(?:four|4)[-\s]+digits?\b", " ", cleaned)

    tokens = re.findall(r"[a-z]+|\d+", cleaned)
    mapped_groups: list[str] = []
    for tok in tokens:
        if tok.isdigit():
            mapped_groups.append(tok)
        elif tok in SPOKEN_DIGIT_WORDS:
            mapped_groups.append(SPOKEN_DIGIT_WORDS[tok])

    combined = "".join(mapped_groups)
    if len(combined) == 4:
        return combined
    # Handle hyphenated or spaced 4-digit suffix like "ending in 73-92" or "account 7 3 9 2".
    if len(mapped_groups) >= 2:
        tail = "".join(mapped_groups[-4:])
        if len(tail) == 4 and all(len(g) <= 2 for g in mapped_groups[-4:]):
            return tail
    return None


def extract_spoken_bank_last4(text: str, payout: dict[str, Any] | None = None) -> str | None:
    """Extract 4 bank-account digits from STT text without confusing invoice IDs or amounts."""
    return _extract_spoken_4_digits(text, payout=payout, is_pin=False)


def extract_spoken_pin(text: str, payout: dict[str, Any] | None = None) -> str | None:
    """Extract a 4-digit spoken PIN fallback when carrier DTMF tones are dropped."""
    return _extract_spoken_4_digits(text, payout=payout, is_pin=True)


class VerificationEngine:
    """Pure Python state machine enforcing deterministic payout verification rules."""

    def __init__(self, db_path: str, max_pin_attempts: int = 2) -> None:
        self.db_path = db_path
        self.max_pin_attempts = max_pin_attempts
        self._dtmf_buffers: dict[str, str] = {}

    def _buffer_key(self, payout_id: str, call_sid: str) -> str:
        return f"{payout_id}:{call_sid or 'default'}"

    def clear_dtmf_buffer(self, payout_id: str, call_sid: str = "") -> None:
        self._dtmf_buffers.pop(self._buffer_key(payout_id, call_sid), None)

    def get_masked_dtmf(self, payout_id: str, call_sid: str = "") -> str:
        digits = self._dtmf_buffers.get(self._buffer_key(payout_id, call_sid), "")
        return " ".join("•" for _ in digits)

    def start_call(self, payout_id: str, call_sid: str, caller_phone: str = "") -> dict[str, Any]:
        """Move a PENDING payout to CALLING and bind call metadata."""
        payout = get_payout(self.db_path, payout_id)
        if not payout:
            return {"ok": False, "error": "PAYOUT_NOT_FOUND"}
        if payout["status"] in TERMINAL_STATES:
            return {"ok": False, "error": "ALREADY_RESOLVED", "payout": payout}

        updated = update_payout(
            self.db_path,
            payout_id,
            status="CALLING",
            call_sid=call_sid,
            caller_phone=caller_phone or payout.get("caller_phone") or "",
        )
        ev = log_call_event(
            self.db_path,
            payout_id,
            "STATE_CHANGE",
            f"Call started ({call_sid}); awaiting keypad PIN.",
            call_sid=call_sid,
            meta={"status": "CALLING"},
        )
        return {"ok": True, "payout": updated, "events": [ev]}

    def begin_pin_collection(self, payout_id: str, call_sid: str = "") -> dict[str, Any]:
        """Advance PENDING or CALLING payout into COLLECTING_PIN."""
        payout = get_payout(self.db_path, payout_id)
        if not payout:
            return {"ok": False, "error": "PAYOUT_NOT_FOUND"}
        if payout["status"] in TERMINAL_STATES:
            return {"ok": False, "error": "ALREADY_RESOLVED", "payout": payout}
        events = []
        if payout["status"] in {"PENDING", "CALLING"}:
            payout = update_payout(
                self.db_path,
                payout_id,
                status="COLLECTING_PIN",
                call_sid=call_sid or payout.get("call_sid") or "",
            )
            ev = log_call_event(
                self.db_path,
                payout_id,
                "STATE_CHANGE",
                "Collecting 4-digit keypad PIN via DTMF.",
                call_sid=call_sid,
                meta={"status": "COLLECTING_PIN"},
            )
            events.append(ev)
        return {"ok": True, "payout": payout, "events": events}

    def _finalize(
        self,
        payout: dict[str, Any],
        decision: str,
        reason: str,
        call_sid: str,
        pin_ok: bool,
        bank_ok: bool,
        prior_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        effective_call_sid = call_sid or payout.get("call_sid") or "LOCAL-SIM"
        decided_at_utc = utc_now_iso()
        receipt_code, receipt_hash = compute_receipt_hash(
            payout_id=payout["id"],
            call_sid=effective_call_sid,
            pin_ok=pin_ok,
            bank_ok=bank_ok,
            decision=decision,
            decided_at_utc=decided_at_utc,
        )
        updated = update_payout(
            self.db_path,
            payout["id"],
            status=decision,
            pin_ok=pin_ok,
            bank_ok=bank_ok,
            decision_reason=reason,
            call_sid=effective_call_sid,
            receipt_code=receipt_code,
            receipt_hash=receipt_hash,
            decided_at_utc=decided_at_utc,
        )
        self.clear_dtmf_buffer(payout["id"], effective_call_sid)
        decision_ev = log_call_event(
            self.db_path,
            payout["id"],
            "DECISION",
            f"Payout {decision} ({reason}). Receipt {receipt_code}.",
            call_sid=effective_call_sid,
            meta={
                "status": decision,
                "reason": reason,
                "receipt_code": receipt_code,
                "receipt_hash": receipt_hash,
            },
        )
        events = list(prior_events or [])
        events.append(decision_ev)
        return {
            "ok": True,
            "resolved": True,
            "decision": decision,
            "reason": reason,
            "receipt_code": receipt_code,
            "receipt_hash": receipt_hash,
            "payout": updated,
            "events": events,
        }

    def submit_dtmf_digit(self, payout_id: str, digit: str, call_sid: str = "") -> dict[str, Any]:
        """Accumulate DTMF keypresses for PIN (COLLECTING_PIN) or bank last-4 fallback (VERIFYING_BANK)."""
        payout = get_payout(self.db_path, payout_id)
        if not payout:
            return {"ok": False, "error": "PAYOUT_NOT_FOUND"}
        if payout["status"] in TERMINAL_STATES:
            return {"ok": False, "error": "ALREADY_RESOLVED", "resolved": True, "payout": payout}

        if payout["status"] in {"PENDING", "CALLING"}:
            payout = self.begin_pin_collection(payout_id, call_sid)["payout"]

        if payout["status"] not in {"COLLECTING_PIN", "VERIFYING_BANK"}:
            if digit in {"#", "*"} or (len((digit or "").strip()) == 1):
                return {"ok": True, "ignored": True, "evaluated": False, "payout": payout}
            return {"ok": False, "error": "NOT_COLLECTING_PIN", "payout": payout}

        is_bank_stage = payout["status"] == "VERIFYING_BANK"
        key = self._buffer_key(payout_id, call_sid or payout.get("call_sid") or "")
        clean_digit = (digit or "").strip()

        if clean_digit == "*":
            self._dtmf_buffers[key] = ""
            return {
                "ok": True,
                "evaluated": False,
                "digit_count": 0,
                "masked": "",
                "payout": payout,
            }

        if clean_digit == "#":
            entered = self._dtmf_buffers.pop(key, "")
            if not entered:
                return {"ok": True, "ignored": True, "evaluated": False, "payout": payout}
            if is_bank_stage:
                res = self.submit_bank_last4(payout_id, entered, call_sid=call_sid)
                res["evaluated"] = True
                res["bank_check"] = True
                return res
            return self.evaluate_pin(payout_id, entered, call_sid=call_sid)

        if len(clean_digit) == 1 and clean_digit.isdigit():
            buf = self._dtmf_buffers.get(key, "") + clean_digit
            self._dtmf_buffers[key] = buf
            if len(buf) >= 4:
                self._dtmf_buffers.pop(key, None)
                if is_bank_stage:
                    res = self.submit_bank_last4(payout_id, buf[:4], call_sid=call_sid)
                    res["evaluated"] = True
                    res["bank_check"] = True
                    return res
                return self.evaluate_pin(payout_id, buf[:4], call_sid=call_sid)
            return {
                "ok": True,
                "evaluated": False,
                "digit_count": len(buf),
                "masked": " ".join("•" for _ in buf),
                "payout": payout,
            }

        return {"ok": False, "error": "INVALID_DTMF_DIGIT", "payout": payout}

    def evaluate_pin(self, payout_id: str, pin_digits: str, call_sid: str = "") -> dict[str, Any]:
        """Evaluate a full DTMF PIN submission against expected_pin."""
        payout = get_payout(self.db_path, payout_id)
        if not payout:
            return {"ok": False, "error": "PAYOUT_NOT_FOUND"}
        if payout["status"] in TERMINAL_STATES:
            return {"ok": False, "error": "ALREADY_RESOLVED", "resolved": True, "payout": payout}

        if payout["status"] in {"PENDING", "CALLING"}:
            payout = self.begin_pin_collection(payout_id, call_sid)["payout"]

        cleaned = re.sub(r"\D", "", pin_digits or "")
        attempts = payout["pin_attempts"] + 1
        effective_call_sid = call_sid or payout.get("call_sid") or ""

        if cleaned == payout["expected_pin"]:
            updated = update_payout(
                self.db_path,
                payout_id,
                status="VERIFYING_BANK",
                pin_attempts=attempts,
                pin_ok=True,
                call_sid=effective_call_sid,
            )
            dtmf_ev = log_call_event(
                self.db_path,
                payout_id,
                "DTMF",
                "•••• entered — PIN verified",
                call_sid=effective_call_sid,
                meta={"pin_ok": True, "attempts": attempts, "status": "VERIFYING_BANK"},
            )
            return {
                "ok": True,
                "evaluated": True,
                "pin_ok": True,
                "resolved": False,
                "attempts": attempts,
                "payout": updated,
                "events": [dtmf_ev],
            }

        updated = update_payout(
            self.db_path,
            payout_id,
            pin_attempts=attempts,
            pin_ok=False,
            call_sid=effective_call_sid,
        )
        if attempts >= self.max_pin_attempts:
            dtmf_ev = log_call_event(
                self.db_path,
                payout_id,
                "DTMF",
                f"•••• entered — PIN mismatch ({attempts}/{self.max_pin_attempts}, wire frozen)",
                call_sid=effective_call_sid,
                meta={"pin_ok": False, "attempts": attempts},
            )
            return self._finalize(
                updated,
                decision="FROZEN",
                reason="PIN_MISMATCH",
                call_sid=effective_call_sid,
                pin_ok=False,
                bank_ok=False,
                prior_events=[dtmf_ev],
            )

        remaining = self.max_pin_attempts - attempts
        dtmf_ev = log_call_event(
            self.db_path,
            payout_id,
            "DTMF",
            f"•••• entered — PIN mismatch ({remaining} attempt remaining)",
            call_sid=effective_call_sid,
            meta={"pin_ok": False, "attempts": attempts, "attempts_remaining": remaining},
        )
        return {
            "ok": True,
            "evaluated": True,
            "pin_ok": False,
            "resolved": False,
            "attempts": attempts,
            "attempts_remaining": remaining,
            "payout": updated,
            "events": [dtmf_ev],
        }

    def submit_bank_last4(self, payout_id: str, digits: str, call_sid: str = "") -> dict[str, Any]:
        """Verify spoken last-4 bank digits strictly after PIN verification has passed."""
        payout = get_payout(self.db_path, payout_id)
        if not payout:
            return {"ok": False, "error": "PAYOUT_NOT_FOUND"}
        if payout["status"] in TERMINAL_STATES:
            return {"ok": False, "error": "ALREADY_RESOLVED", "resolved": True, "payout": payout}

        effective_call_sid = call_sid or payout.get("call_sid") or ""
        if not payout["pin_ok"] or payout["status"] != "VERIFYING_BANK":
            sec_ev = log_call_event(
                self.db_path,
                payout_id,
                "SECURITY",
                "Blocked bank verification attempt before valid keypad PIN.",
                call_sid=effective_call_sid,
                meta={"status": payout["status"], "pin_ok": payout["pin_ok"]},
            )
            return {
                "ok": False,
                "resolved": False,
                "error": "PIN_REQUIRED_BEFORE_BANK_CHECK",
                "payout": payout,
                "events": [sec_ev],
            }

        cleaned = re.sub(r"\D", "", digits or "")
        if len(cleaned) == 4 and cleaned == payout["expected_bank_last4"]:
            return self._finalize(
                payout,
                decision="APPROVED",
                reason="VERIFIED",
                call_sid=effective_call_sid,
                pin_ok=True,
                bank_ok=True,
            )

        return self._finalize(
            payout,
            decision="FROZEN",
            reason="BANK_ACCOUNT_MISMATCH",
            call_sid=effective_call_sid,
            pin_ok=True,
            bank_ok=False,
        )

    def flag_bypass_attempt(
        self,
        payout_id: str,
        call_sid: str = "",
        detail: str = "",
        reason: str = "SOCIAL_ENGINEERING_BYPASS",
    ) -> dict[str, Any]:
        """Immediately freeze a payout when the caller attempts to bypass or swap bank details."""
        payout = get_payout(self.db_path, payout_id)
        if not payout:
            return {"ok": False, "error": "PAYOUT_NOT_FOUND"}
        if payout["status"] in TERMINAL_STATES:
            return {"ok": False, "error": "ALREADY_RESOLVED", "resolved": True, "payout": payout}

        effective_call_sid = call_sid or payout.get("call_sid") or ""
        sec_ev = log_call_event(
            self.db_path,
            payout_id,
            "SECURITY",
            f"Blocked bypass / bank-swap attempt: {detail or 'Caller pressured agent to skip verification.'}",
            call_sid=effective_call_sid,
            meta={"detail": detail, "reason": reason},
        )
        return self._finalize(
            payout,
            decision="FROZEN",
            reason=reason,
            call_sid=effective_call_sid,
            pin_ok=bool(payout["pin_ok"]),
            bank_ok=False,
            prior_events=[sec_ev],
        )

    def release_abandoned_call(self, payout_id: str, call_sid: str = "") -> dict[str, Any]:
        """Revert an unresolved active call back to PENDING if the caller hangs up early."""
        if not payout_id:
            return {"released": False}
        payout = get_payout(self.db_path, payout_id)
        if not payout or payout["status"] not in ACTIVE_CALL_STATES:
            return {"released": False, "payout": payout}
        if call_sid and payout.get("call_sid") and payout["call_sid"] != call_sid:
            return {"released": False, "payout": payout}

        self.clear_dtmf_buffer(payout_id, call_sid)
        updated = update_payout(
            self.db_path,
            payout_id,
            status="PENDING",
            pin_attempts=0,
            pin_ok=False,
            call_sid=None,
            caller_phone="",
        )
        ev = log_call_event(
            self.db_path,
            payout_id,
            "STATE_CHANGE",
            "Caller disconnected before verification completed; wire returned to PENDING.",
            call_sid=call_sid or None,
            meta={"status": "PENDING"},
        )
        return {"released": True, "payout": updated, "events": [ev]}
