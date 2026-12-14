"""Score a (fine-tuned) model on data/final/{test,valid}.jsonl, field by field, with greedy decoding.

    ../.venv/bin/python training/evaluate.py --model Qwen/Qwen2.5-0.5B-Instruct \
        --adapter data/runs/qwen2.5-0.5b/adapters --split test

Writes every miss to data/runs/<run>/errors_<split>.jsonl (gitignored, contains mail text).
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dataset"))
from common import DATA, FIELDS, FINAL, ingest, read_jsonl, write_jsonl  # noqa: E402


def norm(field, v):
    if v is None or v == "":
        return None
    if field == "amount":
        return round(float(v), 2)
    if field == "description":
        return " ".join(str(v).lower().split())
    return str(v)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--adapter", default=None)
    ap.add_argument("--split", default="test", choices=["test", "valid", "holdout"])
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--run", default=None, help="name for the errors file (default: adapter's parent dir name)")
    args = ap.parse_args()

    from mlx_lm import load, stream_generate

    ing = ingest()
    model, tok = load(args.model, adapter_path=args.adapter)
    rows = read_jsonl(FINAL / f"{args.split}.jsonl")[: args.limit]

    per_field = {f: 0 for f in FIELDS}
    full = bad_json = 0
    tp = fp = fn = 0  # is_transaction as the positive class
    errors, gen_tps, prompt_tps, secs = [], [], [], []
    for i, row in enumerate(rows, 1):
        msgs = row["messages"]
        want = json.loads(msgs[-1]["content"])
        prompt = tok.apply_chat_template(msgs[:-1], add_generation_prompt=True, tokenize=False)
        t = time.perf_counter()
        text, last = "", None
        for last in stream_generate(model, tok, prompt, max_tokens=160):
            text += last.text
        secs.append(time.perf_counter() - t)
        if last:
            gen_tps.append(last.generation_tps)
            prompt_tps.append(last.prompt_tps)
        try:
            got = ing.ExtractedTxn.model_validate_json(text.strip()).model_dump(mode="json")
        except Exception:
            got = None
            bad_json += 1
        ok = {f: got is not None and norm(f, got.get(f)) == norm(f, want.get(f)) for f in FIELDS}
        for f, v in ok.items():
            per_field[f] += v
        full += all(ok.values())
        if got is not None:
            tp += got["is_transaction"] and want["is_transaction"]
            fp += got["is_transaction"] and not want["is_transaction"]
            fn += (not got["is_transaction"]) and want["is_transaction"]
        if not all(ok.values()):
            errors.append({"email": msgs[1]["content"][:700], "want": want, "got": got if got else text,
                           "wrong": [f for f, v in ok.items() if not v]})
        if i % 20 == 0:
            print(f"  {i}/{len(rows)}", file=sys.stderr)

    n = len(rows)
    run = args.run or (Path(args.adapter).parent.name if args.adapter else "base")
    write_jsonl(DATA / "runs" / run / f"errors_{args.split}.jsonl", errors)
    print(f"\n{run} on {args.split} ({n} emails)")
    print(f"  full row correct : {full / n:.1%}   ({n - full} wrong, {bad_json} unparseable)")
    print("  per field        : " + "  ".join(f"{f}={per_field[f] / n:.0%}" for f in FIELDS))
    print(f"  is_transaction   : precision {tp / max(1, tp + fp):.1%}  recall {tp / max(1, tp + fn):.1%}")
    print(f"  speed (this Mac) : {statistics.mean(secs):.2f}s/email, prompt {statistics.mean(prompt_tps):.0f} tok/s, "
          f"generate {statistics.mean(gen_tps):.0f} tok/s")
    print(f"  errors -> {DATA / 'runs' / run / f'errors_{args.split}.jsonl'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
