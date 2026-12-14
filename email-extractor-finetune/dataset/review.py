"""Step 3: review helpers.

  show   print queued items (optionally only those whose reasons contain --grep)
  spot   print a random sample of auto-accepted rows for a spot-check
  status how many queued items still lack a decision

Decisions live in data/review/overrides.jsonl, one per Message-ID (later lines win):
  {"message_id": ..., "action": "accept"}                 gpt-oss label is right
  {"message_id": ..., "action": "fix", "label": {...}}    replace the label (full ExtractedTxn dict)
  {"message_id": ..., "action": "exclude"}                drop the email from the dataset
Every decision can carry a "note".
"""
import argparse
import json
import random

from common import LABELS, OVERRIDES, QUEUE, RAW, read_jsonl


def decisions() -> dict:
    return {d["message_id"]: d for d in read_jsonl(OVERRIDES)}


def short(label):
    if not label:
        return label
    return {k: v for k, v in label.items() if v not in (None, "")}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["show", "spot", "status"])
    ap.add_argument("--grep", default="")
    ap.add_argument("--undecided", action="store_true")
    ap.add_argument("--n", type=int, default=0, help="spot: sample size (default 5%% of auto-accepted)")
    ap.add_argument("--chars", type=int, default=500)
    args = ap.parse_args()

    queue, dec = read_jsonl(QUEUE), decisions()
    if args.cmd == "status":
        auto = [q for q in queue if q.get("autofix") and q["message_id"] not in dec]
        left = [q for q in queue if q["message_id"] not in dec and not q.get("autofix")]
        print(f"{len(queue)} queued: {len(queue) - len(auto) - len(left)} decided by hand, "
              f"{len(auto)} auto-fixed from templates, {len(left)} undecided")
        return
    if args.cmd == "show":
        for q in queue:
            if args.grep and not any(args.grep in r for r in q["reasons"]):
                continue
            if args.undecided and (q["message_id"] in dec or q.get("autofix")):
                continue
            print(f"### {q['message_id']}  {q['received'][:10] if q['received'] else ''}  {q['subject'][:70]}")
            print(f"  reasons : {q['reasons']}")
            print(f"  gpt-oss : {short(q['label'])}")
            if q["template_fields"]:
                print(f"  template: {q['template']} {q['template_fields']}")
            if q["prod"]:
                p = q["prod"]
                print(f"  prod    : {p['Date']} {p['Type']} {p['Amount']} {p['Description']} acct={p['Account']}")
            body = q["input"].split("\n\n", 1)[-1]
            print(f"  body    : {body[:args.chars]}\n")
        return
    queued = {q["message_id"] for q in queue}
    labels = {r["message_id"]: r["label"] for r in read_jsonl(LABELS)}
    auto = [r for r in read_jsonl(RAW) if r["message_id"] not in queued and r["message_id"] in labels]
    random.seed(11)
    for r in random.sample(auto, min(len(auto), args.n or max(1, len(auto) // 20))):
        print(f"### {r['subject'][:70]}\n  gpt-oss : {short(labels[r['message_id']])}")
        print(f"  body    : {r['input'].split(chr(10) * 2, 1)[-1][:args.chars]}\n")


if __name__ == "__main__":
    main()
