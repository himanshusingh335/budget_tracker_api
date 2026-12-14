"""Step 2a: label every raw email with the prod OpenRouter model (gpt-oss-20b), using prod's prompt and schema.

Cached per Message-ID in data/labels/gptoss.jsonl; failed calls are not cached, so a re-run retries them.
Prints a worst-case cost estimate first and refuses to run above --max-usd unless --yes.

    python email-extractor-finetune/dataset/label.py --workers 8
"""
import argparse
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from common import LABELS, RAW, append_jsonl, ingest, load_env, read_jsonl

# Worst-case OpenRouter prices for gpt-oss-20b across providers (USD per 1M tokens); real is usually lower.
IN_PRICE, OUT_PRICE = 0.07, 0.20
EST_OUT_TOKENS = 1000  # structured output + reasoning, generous


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=None, help="default: EXTRACT_MODEL from .env")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-usd", type=float, default=2.0)
    ap.add_argument("--yes", action="store_true", help="run even if the estimate exceeds --max-usd")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    load_env()
    ing = ingest()
    model = args.model or os.environ.get("EXTRACT_MODEL", "openai/gpt-oss-20b")

    done = {r["message_id"] for r in read_jsonl(LABELS)}
    todo = [r for r in read_jsonl(RAW) if r["message_id"] not in done][: args.limit]
    in_tok = sum((len(ing.SYSTEM_PROMPT) + len(r["input"])) / 3.5 for r in todo)
    est = in_tok * IN_PRICE / 1e6 + len(todo) * EST_OUT_TOKENS * OUT_PRICE / 1e6
    print(f"{len(todo)} to label with {model} (already labelled: {len(done)}); worst-case cost ≈ ${est:.2f}")
    if not todo:
        return 0
    if est > args.max_usd and not args.yes:
        print(f"Estimate exceeds ${args.max_usd:.2f}; re-run with --yes to proceed.")
        return 1

    from langchain_openrouter import ChatOpenRouter

    llm = ChatOpenRouter(model=model, api_key=os.environ["OPENROUTER_API_KEY"], temperature=0)
    llm = llm.with_structured_output(ing.ExtractedTxn, include_raw=True)

    lock = threading.Lock()
    usage = {"in": 0, "out": 0, "ok": 0, "fail": 0}

    def work(r):
        for attempt in range(3):
            try:
                t = time.perf_counter()
                res = llm.invoke([("system", ing.SYSTEM_PROMPT), ("human", r["input"])])
                if res["parsed"] is None:
                    raise ValueError(f"unparsed: {res.get('parsing_error')}")
                um = getattr(res["raw"], "usage_metadata", None) or {}
                return {"message_id": r["message_id"], "model": model,
                        "label": res["parsed"].model_dump(mode="json"),
                        "in_tokens": um.get("input_tokens", 0), "out_tokens": um.get("output_tokens", 0),
                        "secs": round(time.perf_counter() - t, 2)}
            except Exception as e:
                err = repr(e)[:300]
                time.sleep(2 * (attempt + 1))
        return {"message_id": r["message_id"], "error": err}

    with ThreadPoolExecutor(args.workers) as pool:
        futures = [pool.submit(work, r) for r in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            out = fut.result()
            with lock:
                if "error" in out:
                    usage["fail"] += 1
                    print(f"  FAIL {out['message_id'][:40]}: {out['error']}", file=sys.stderr)
                else:
                    usage["ok"] += 1
                    usage["in"] += out["in_tokens"]
                    usage["out"] += out["out_tokens"]
                    append_jsonl(LABELS, [out])  # written as we go, so an interrupted run loses nothing
                if i % 50 == 0 or i == len(todo):
                    print(f"  {i}/{len(todo)}", file=sys.stderr)

    cost = usage["in"] * IN_PRICE / 1e6 + usage["out"] * OUT_PRICE / 1e6
    print(f"labelled {usage['ok']}, failed {usage['fail']}; tokens in {usage['in']:,} out {usage['out']:,}; "
          f"cost at worst-case prices ≈ ${cost:.2f} (check OpenRouter activity for the exact figure)")
    return 1 if usage["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
