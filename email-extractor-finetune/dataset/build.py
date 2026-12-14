"""Step 5: assemble the fine-tuning dataset (mlx-lm chat JSONL) from reviewed real mail + synthetic rows.

  data/final/train.jsonl  valid.jsonl  test.jsonl     {"messages": [system, user, assistant]}
  data/final/test_meta.jsonl                          message_id/subject per test row (for scoring)
  data/final/holdout.jsonl                            whole format held out, if --holdout-template

Real rows: gpt-oss label, overridden by review decisions; queued rows with no decision are left out.
Split by time: test = the last --test-days of real mail (no synthetic rows). valid = a random --valid-frac of the
older real rows. train = the rest of the real rows + synthetic rows (capped at --max-synth-frac of train).

    python email-extractor-finetune/dataset/build.py
"""
import argparse
import json
import random
from collections import Counter
from datetime import datetime, timedelta

from common import FIELDS, FINAL, LABELS, OVERRIDES, QUEUE, RAW, ingest, read_jsonl, write_jsonl
from synth import SYNTH
from rules import normalise
from templates import parse

SYSTEM = "Extract the bank transaction from this email as JSON."


def canonical(label: dict) -> dict:
    """Fixed key order, all fields present, nulls for non-transactions, validated against prod's schema."""
    ing = ingest()
    if not label.get("is_transaction"):
        label = {"is_transaction": False}
    txn = ing.ExtractedTxn.model_validate(label)
    d = txn.model_dump(mode="json")
    if d["description"]:
        d["description"] = " ".join(d["description"].split())
    return {k: d[k] for k in FIELDS}


def to_chat(inp: str, label: dict) -> dict:
    return {"messages": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": inp},
        {"role": "assistant", "content": json.dumps(label, ensure_ascii=False, separators=(",", ":"))},
    ]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-days", type=int, default=28)
    ap.add_argument("--valid-frac", type=float, default=0.1)
    ap.add_argument("--max-synth-frac", type=float, default=0.5)
    ap.add_argument("--holdout-template", default=None, help="e.g. sbi_cc_debit: keep this format out of train")
    ap.add_argument("--tokenizer", action="append", default=[],
                    help="HF tokenizer id for length stats, e.g. Qwen/Qwen2.5-0.5B-Instruct (repeatable)")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    random.seed(args.seed)

    labels = {r["message_id"]: r["label"] for r in read_jsonl(LABELS)}
    dec = {d["message_id"]: d for d in read_jsonl(OVERRIDES)}
    queue = {q["message_id"]: q for q in read_jsonl(QUEUE)}
    skipped = Counter()
    real = []
    for e in read_jsonl(RAW):
        mid = e["message_id"]
        label = labels.get(mid)
        d = dec.get(mid)
        if d and d["action"] == "exclude":
            skipped["excluded in review"] += 1
            continue
        if d and d["action"] == "fix":
            label = d["label"]
        elif mid in queue and not d:
            if not queue[mid].get("autofix"):
                skipped["queued, undecided"] += 1
                continue
            label = queue[mid]["autofix"]
        if label is None:
            skipped["unlabelled"] += 1
            continue
        real.append({"id": mid, "received": e["received"], "subject": e["subject"], "input": e["input"],
                     "template": parse(e["input"])[0], "label": canonical(normalise(e["input"], label))})

    cutoff = (max(datetime.fromisoformat(r["received"]) for r in real) - timedelta(days=args.test_days)).isoformat()
    holdout = [r for r in real if args.holdout_template and r["template"] == args.holdout_template]
    pool = [r for r in real if r not in holdout]
    test = [r for r in pool if r["received"] >= cutoff]
    older = [r for r in pool if r["received"] < cutoff]
    random.shuffle(older)
    n_valid = int(len(older) * args.valid_frac)
    valid, train_real = older[:n_valid], older[n_valid:]

    # Synthetic rows: drop the held-out format's variants; cap the share of train.
    synth = [dict(r, label=canonical(r["label"])) for r in read_jsonl(SYNTH)
             if r["template"] != args.holdout_template]
    random.shuffle(synth)
    cap = int(len(train_real) * args.max_synth_frac / (1 - args.max_synth_frac))
    synth = synth[:cap]
    train = train_real + synth
    random.shuffle(train)

    # Integrity checks.
    ids = [[r["id"] for r in s] for s in (train, valid, test, holdout)]
    assert sum(map(len, ids)) == len(set().union(*map(set, ids))), "a row appears in more than one split"
    assert not any(r.get("synthetic") for r in test + valid + holdout), "synthetic row outside train"

    FINAL.mkdir(parents=True, exist_ok=True)
    for name, rows in (("train", train), ("valid", valid), ("test", test), ("holdout", holdout)):
        write_jsonl(FINAL / f"{name}.jsonl", [to_chat(r["input"], r["label"]) for r in rows])
    write_jsonl(FINAL / "test_meta.jsonl", [{"message_id": r["id"], "received": r["received"],
                                             "subject": r["subject"], "template": r["template"]} for r in test])

    print(f"skipped: {dict(skipped)}")
    print(f"test cutoff: {cutoff[:10]}  (last {args.test_days} days of real mail)")
    for name, rows in (("train", train), ("valid", valid), ("test", test), ("holdout", holdout)):
        pos = sum(r["label"]["is_transaction"] for r in rows)
        types = Counter(r["label"]["type"] for r in rows if r["label"]["is_transaction"])
        print(f"{name:8} {len(rows):5} rows | synthetic {sum(bool(r.get('synthetic')) for r in rows):4} | "
              f"positive {pos:4} negative {len(rows) - pos:4} | {dict(types)}")
    fmt = Counter(r["template"] or "(no template)" for r in train)
    print("train by format:", dict(fmt.most_common()))

    for tok_id in args.tokenizer:
        from tokenizers import Tokenizer
        tok = Tokenizer.from_pretrained(tok_id)
        lens = sorted(len(tok.encode(SYSTEM + r["input"] + json.dumps(r["label"])).ids) for r in train)
        q = lambda p: lens[min(len(lens) - 1, int(len(lens) * p))]
        print(f"tokens [{tok_id}]: p50 {q(.5)}  p95 {q(.95)}  max {lens[-1]}")

    print("\n--- 3 random train examples ---")
    for ex in random.sample(train, 3):
        print(ex["input"][:300].replace("\n", " | "), "\n  =>", json.dumps(ex["label"]), "\n")


if __name__ == "__main__":
    main()
