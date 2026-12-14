"""Step 2b: cross-check gpt-oss labels against the regex templates and against prod's email_transactions rows.

Anything suspicious goes to data/review/queue.jsonl with the reasons. Everything else is auto-accepted.

    python email-extractor-finetune/dataset/crosscheck.py
"""
import csv
from collections import Counter

from common import LABELS, PROD_CSV, QUEUE, RAW, read_jsonl, write_jsonl
from templates import parse


def norm(field, v):
    if v is None or v == "":
        return None
    if field == "amount":
        return round(float(v), 2)
    if field == "description":
        return " ".join(str(v).lower().split())
    return str(v)


def prod_rows() -> dict:
    if not PROD_CSV.exists():
        return {}
    with PROD_CSV.open() as f:
        return {r["MessageId"].strip(): r for r in csv.DictReader(f)}


def main() -> None:
    labels = {r["message_id"]: r["label"] for r in read_jsonl(LABELS)}
    prod = prod_rows()
    queue, stats = [], Counter()

    for e in read_jsonl(RAW):
        mid, label = e["message_id"], labels.get(e["message_id"])
        tname, tfields = parse(e["input"])
        reasons = []
        if label is None:
            reasons.append("unlabelled")
        else:
            if tfields:
                stats["template_match"] += 1
                if not label["is_transaction"]:
                    reasons.append(f"template {tname} matched but gpt-oss says not a transaction")
                else:
                    diffs = [f for f, v in tfields.items() if norm(f, v) != norm(f, label.get(f))]
                    if diffs:
                        reasons.append(f"template {tname} disagrees on " + ", ".join(diffs))
            elif label["is_transaction"]:
                reasons.append("no template; gpt-oss says transaction")
            if label["is_transaction"] and (not label.get("amount") or not label.get("direction")):
                reasons.append("transaction without amount/direction (prod would drop it)")
            if label["is_transaction"] and any(c in e["input"] for c in ("USD ", "EUR ", "GBP ")):
                reasons.append("foreign currency")
            if mid in prod and label["is_transaction"]:
                p = prod[mid]
                stats["prod_match"] += 1
                amt = label.get("amount") or 0
                signed = -amt if label.get("direction") == "debit" else amt
                pdiff = [k for k, a, b in [
                    ("amount", round(float(p["Amount"]), 2), round(signed or 0, 2)),
                    ("type", p["Type"], label.get("type")),
                    ("description", norm("description", p["Description"]), norm("description", label.get("description"))),
                    ("account", p["Account"] or None, label.get("account_last4")),
                ] if a != b]
                if pdiff:
                    reasons.append("prod row differs on " + ", ".join(pdiff))
            elif mid in prod:
                reasons.append("in prod table but gpt-oss now says not a transaction")

        stats["queued" if reasons else "auto_accepted"] += 1
        stats["positive" if label and label["is_transaction"] else "negative"] += 1
        # If the only problem is the regex template disagreeing with gpt-oss on fields the template determines
        # unambiguously (it was right on every one checked by hand: gpt-oss misreads DD-MM-YY dates and returns
        # VPAs instead of names), take the template's values without manual review.
        autofix = None
        if reasons and all(r.startswith(f"template {tname} disagrees") for r in reasons):
            autofix = {**label, **tfields}
            stats["autofixed_by_template"] += 1
        if reasons:
            queue.append({"autofix": autofix,"message_id": mid, "received": e["received"], "subject": e["subject"],
                          "reasons": reasons, "template": tname, "template_fields": tfields,
                          "label": label, "prod": prod.get(mid), "input": e["input"][:1200]})

    write_jsonl(QUEUE, queue)
    print(dict(stats))
    by_reason = Counter(r.split(" disagrees")[0].split(";")[0] for q in queue for r in q["reasons"])
    for r, n in by_reason.most_common():
        print(f"  {n:4}  {r}")
    print(f"{len(queue)} queued for review -> {QUEUE}")


if __name__ == "__main__":
    main()
