"""Step 1: pull raw alert emails with prod's Gmail queries over a long lookback.

Read-only IMAP (same as prod). Appends only Message-IDs not already in data/raw/emails.jsonl.

    python email-extractor-finetune/dataset/fetch.py --days 730
"""
import argparse
import email.header
from collections import Counter
from email.utils import parsedate_to_datetime

from common import RAW, append_jsonl, ingest, load_env, read_jsonl


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=730)
    args = ap.parse_args()

    load_env()
    ing = ingest(args.days)
    import os

    seen = {r["message_id"] for r in read_jsonl(RAW)}
    new = []
    for msg in ing.fetch_messages(os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASSWORD"]):
        mid = (msg["Message-ID"] or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        subject = str(email.header.make_header(email.header.decode_header(msg["Subject"] or "")))
        received = parsedate_to_datetime(msg["Date"]).astimezone(ing.IST).isoformat() if msg["Date"] else None
        new.append({
            "message_id": mid,
            "received": received,
            "from": msg["From"],
            "subject": subject,
            # Exactly the string prod's main() sends to the model.
            "input": f"From: {msg['From']}\nSubject: {subject}\n\n{ing.body_text(msg)}",
        })
    append_jsonl(RAW, new)

    rows = read_jsonl(RAW)
    dates = sorted(r["received"] for r in rows if r["received"])
    print(f"added {len(new)}; total {len(rows)} emails, {dates[0][:10] if dates else '-'} .. {dates[-1][:10] if dates else '-'}")
    by_month = Counter(d[:7] for d in dates)
    for m in sorted(by_month):
        print(f"  {m}  {by_month[m]}")


if __name__ == "__main__":
    main()
