"""Pull recent bank alert emails from Gmail, extract transactions with a local LLM, POST them to backend-service.

Extraction uses the fine-tuned model from email-extractor-finetune/, served by the `ollama` compose service.
Runs once and exits (scheduled by host cron). Re-running over overlapping windows is safe: the backend
dedupes on the email's Message-ID.
"""
import email
import email.header
import imaplib
import logging
import os
import re
import sys
from datetime import date, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Literal, Optional
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
# httpx logs every request at INFO, which would bury the job's own summary lines.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("email-ingest")

IST = ZoneInfo("Asia/Kolkata")
LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", "2"))
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8502").rstrip("/")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/")
MODEL = "bank-extractor"  # registered in Ollama from ollama/Modelfile
# Extract and log rows but don't POST them (for testing against real mail).
DRY_RUN = os.getenv("DRY_RUN", "").lower() not in ("", "0", "false", "no")
MAX_BODY_CHARS = 4000

# Every HDFC sender, SBI Card spend alerts, plus any "Credit Card" subject as a safety net.
# Monthly SmartStatements are excluded up front; anything else non-transactional is rejected by the model.
# SBI Card's onlinesbicard@ sender also sends OTP/login/Touch ID mails, so match the alert subject
# ("Transaction Alert from SBI Card") to skip those without spending an LLM call.
GMAIL_QUERIES = [
    f"from:hdfcbank -from:hdfcbanksmartstatement newer_than:{LOOKBACK_DAYS}d",
    f'from:onlinesbicard@sbicard.com subject:"Transaction Alert" newer_than:{LOOKBACK_DAYS}d',
    f'subject:"Credit Card" newer_than:{LOOKBACK_DAYS}d',
]


class ExtractedTxn(BaseModel):
    is_transaction: bool = Field(description="False for anything that is not a completed money movement")
    amount: Optional[float] = Field(None, description="Absolute amount in rupees")
    direction: Optional[Literal["debit", "credit"]] = None
    type: Optional[Literal["UPI", "Credit Card", "Debit Card", "Net Banking", "Other"]] = None
    description: Optional[str] = None
    account_last4: Optional[str] = None
    txn_date: Optional[date] = None


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("style", "script") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _decode(part: Message) -> str:
    payload = part.get_payload(decode=True) or b""
    return payload.decode(part.get_content_charset() or "utf-8", errors="replace")


def body_text(msg: Message) -> str:
    plain, html = None, None
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_disposition() == "attachment":
            continue
        if ctype == "text/plain" and plain is None:
            plain = _decode(part)
        elif ctype == "text/html" and html is None:
            html = _decode(part)
    if plain and plain.strip():
        text = plain
    elif html:
        parser = _TextExtractor()
        parser.feed(html)
        text = " ".join(parser.parts)
    else:
        text = ""
    text = re.sub(r"https?://\S+|\[\]\([^)]*\)", "", text)  # tracking links are pure token noise
    return re.sub(r"\s+", " ", text).strip()[:MAX_BODY_CHARS]


def fetch_messages(user: str, password: str) -> list[Message]:
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        imap.login(user, password)
        # All Mail so archived alerts are still found; readonly=True (EXAMINE) never touches \Seen flags.
        status, _ = imap.select('"[Gmail]/All Mail"', readonly=True)
        if status != "OK":
            imap.select("INBOX", readonly=True)
        uids: set[bytes] = set()
        for query in GMAIL_QUERIES:
            status, data = imap.uid("SEARCH", "X-GM-RAW", f'"{query.replace(chr(34), chr(92) + chr(34))}"')
            if status != "OK":
                raise RuntimeError(f"IMAP search failed for {query!r}: {data}")
            uids.update(data[0].split())
        logger.info("Found %d candidate emails", len(uids))
        messages = []
        for uid in sorted(uids, key=int):
            status, data = imap.uid("FETCH", uid, "(BODY.PEEK[])")
            if status != "OK" or not data or not isinstance(data[0], tuple):
                logger.warning("Could not fetch UID %s", uid.decode())
                continue
            messages.append(email.message_from_bytes(data[0][1]))
        return messages
    finally:
        try:
            imap.logout()
        except Exception:
            pass


_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers_in(text: str) -> set[float]:
    out = set()
    for m in _NUMBER.finditer(text):
        try:
            out.add(round(float(m.group().replace(",", "")), 2))
        except ValueError:
            pass
    return out


def implausible(txn: ExtractedTxn, email_text: str) -> Optional[str]:
    """Why an extraction shouldn't be trusted, or None. Catches a small model's worst failure modes
    (misread digit grouping, e.g. 3,50,000 -> 3500000; invented card digits) by checking against the email text."""
    if not txn.is_transaction:
        return None
    if not txn.amount or not txn.direction:
        return "transaction without amount/direction"
    if round(txn.amount, 2) not in _numbers_in(email_text):
        return f"amount {txn.amount} not found in the email"
    if txn.account_last4 and txn.account_last4 not in email_text:
        return f"account {txn.account_last4} not found in the email"
    return None


def extract(client: httpx.Client, email_text: str) -> ExtractedTxn:
    # Only the email is sent: the system prompt the model was trained with is baked into its Ollama Modelfile.
    # No `format` (JSON-schema constrained decoding): it derails this fine-tuned model, which already emits
    # valid JSON on its own; the output is validated against ExtractedTxn here instead.
    r = client.post(f"{OLLAMA_URL}/api/chat", json={
        "model": MODEL,
        "messages": [{"role": "user", "content": email_text}],
        "stream": False,
        "options": {"temperature": 0},
        "keep_alive": "2m",
    })
    r.raise_for_status()
    return ExtractedTxn.model_validate_json(r.json()["message"]["content"])


def to_row(msg: Message, txn: ExtractedTxn) -> dict:
    received = parsedate_to_datetime(msg["Date"]).astimezone(IST).date() if msg["Date"] else datetime.now(IST).date()
    # Trust the body's date only if it's plausible relative to when the alert arrived.
    d = txn.txn_date if txn.txn_date and abs((received - txn.txn_date).days) <= 7 else received
    return {
        "Date": d.strftime("%d/%m/%y"),
        "Description": (txn.description or "Unknown").strip(),
        "Type": txn.type or "Other",
        "Amount": round(-txn.amount if txn.direction == "debit" else txn.amount, 2),
        "Account": txn.account_last4,
        "Year": d.year,
        "Month": d.month,
        "Day": d.day,
        "MessageId": msg["Message-ID"].strip(),
    }


def main() -> int:
    user, password = os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASSWORD"]
    ollama = httpx.Client(timeout=300)  # Pi 4 CPU: ~15 s per email, and the first call also loads the model

    rows, failures = [], 0
    for msg in fetch_messages(user, password):
        subject = str(email.header.make_header(email.header.decode_header(msg["Subject"] or "")))
        if not msg["Message-ID"]:
            logger.warning("Skipping email without Message-ID: %s", subject)
            continue
        email_text = f"From: {msg['From']}\nSubject: {subject}\n\n{body_text(msg)}"
        try:
            txn = extract(ollama, email_text)
        except Exception:
            failures += 1
            logger.exception("Extraction failed for %s", subject)
            continue
        reason = implausible(txn, email_text)
        if reason:
            # The model is deterministic, so a retry gives the same answer: this one needs a manual look.
            failures += 1
            logger.error("Extraction rejected (%s), not posted: %s", reason, subject)
            continue
        if not txn.is_transaction:
            logger.info("Not a transaction: %s", subject)
            continue
        row = to_row(msg, txn)
        logger.info("Extracted %s %s ₹%.2f %s", row["Date"], row["Type"], row["Amount"], row["Description"])
        rows.append(row)

    try:  # free the model's RAM now rather than after keep_alive
        ollama.post(f"{OLLAMA_URL}/api/generate", json={"model": MODEL, "keep_alive": 0})
    except Exception:
        pass

    if DRY_RUN:
        for row in rows:
            logger.info("DRY_RUN row: %s", row)
        logger.info("DRY_RUN: not posting %d rows", len(rows))
    elif rows:
        resp = httpx.post(f"{BACKEND_URL}/email-transactions", json=rows, timeout=30)
        resp.raise_for_status()
        logger.info("Backend: %s", resp.json())
    else:
        logger.info("No transactions to post")

    if failures:
        logger.error("%d email(s) not imported (see errors above); failed calls are retried on the next run", failures)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
