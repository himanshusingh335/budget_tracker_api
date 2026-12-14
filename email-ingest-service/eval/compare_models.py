"""Compare local Ollama models against the prod OpenRouter model on real bank-alert emails.

Read-only: fetches the same emails the ingest job would (IMAP, mailbox opened read-only) and never
POSTs to the backend. Emails and reference (OpenRouter) results are cached in --workdir so reruns
with other local models are cheap. Disagreements are written as CSV to --workdir — keep that out of
the repo, it contains transaction data.

    python email-ingest-service/eval/compare_models.py --days 5 \
        --models gemma3:1b,llama3.2:1b,qwen2.5:3b,gemma3:4b --workdir /tmp/eval
"""
import argparse
import csv
import email
import email.header
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]  # budget_tracker_api/
SRC = Path(__file__).resolve().parents[1] / "src"
FIELDS = ["is_transaction", "amount", "direction", "type", "description", "account_last4", "txn_date"]

# Rough CPU-only throughput for a Raspberry Pi 5 (q4 GGUF via llama.cpp/Ollama): (prefill tok/s, gen tok/s).
# Only used for a ballpark runtime estimate; real numbers should be measured on the Pi.
PI_RATES = {1: (60, 15), 3: (20, 6), 4: (15, 4.5)}


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def pi_bucket(model: str) -> int:
    tag = model.split(":")[-1].lower()
    return 1 if tag.startswith("1b") else 3 if tag.startswith("3b") else 4


def norm(field, v):
    if v is None or v == "":
        return None
    if field == "amount":
        return round(float(v), 2)
    if field == "description":
        return " ".join(str(v).lower().split())
    return str(v)


def compare(ref: dict, got: dict | None) -> dict[str, bool]:
    if got is None:
        return {f: False for f in FIELDS}
    out = {"is_transaction": ref["is_transaction"] == got["is_transaction"]}
    for f in FIELDS[1:]:
        # Detail fields only matter when the reference says it's a real transaction.
        out[f] = True if not ref["is_transaction"] else norm(f, ref.get(f)) == norm(f, got.get(f))
    return out


def fetch_emails(days: int, cache: Path) -> list[dict]:
    if cache.exists():
        return json.loads(cache.read_text())
    os.environ["LOOKBACK_DAYS"] = str(days)
    import ingest  # noqa: E402  (reads LOOKBACK_DAYS at import)

    items = []
    for msg in ingest.fetch_messages(os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASSWORD"]):
        if not msg["Message-ID"]:
            continue
        subject = str(email.header.make_header(email.header.decode_header(msg["Subject"] or "")))
        items.append({
            "id": msg["Message-ID"].strip(),
            "subject": subject,
            "input": f"From: {msg['From']}\nSubject: {subject}\n\n{ingest.body_text(msg)}",
        })
    cache.write_text(json.dumps(items, indent=1))
    return items


def run_reference(items, model: str, cache: Path) -> dict:
    results = json.loads(cache.read_text()) if cache.exists() else {}
    todo = [it for it in items if it["id"] not in results]
    if todo:
        import ingest
        from langchain_openrouter import ChatOpenRouter

        llm = ChatOpenRouter(model=model, api_key=os.environ["OPENROUTER_API_KEY"], temperature=0)
        llm = llm.with_structured_output(ingest.ExtractedTxn)
        for it in todo:
            t = time.perf_counter()
            try:
                txn = llm.invoke([("system", ingest.SYSTEM_PROMPT), ("human", it["input"])])
                results[it["id"]] = {"out": txn.model_dump(mode="json"), "secs": time.perf_counter() - t}
            except Exception as e:  # keep going; a failed reference row is excluded from scoring
                results[it["id"]] = {"out": None, "error": repr(e), "secs": time.perf_counter() - t}
            print(f"  ref {len(results)}/{len(items)}", file=sys.stderr)
        cache.write_text(json.dumps(results, indent=1))
    return results


def run_ollama(items, model: str, host: str) -> dict:
    import ingest

    schema = ingest.ExtractedTxn.model_json_schema()
    results = {}
    with httpx.Client(timeout=600) as client:
        # Warm-up so model load time doesn't land on the first email.
        client.post(f"{host}/api/generate", json={"model": model, "prompt": "hi", "options": {"num_predict": 1}})
        for i, it in enumerate(items, 1):
            body = {
                "model": model,
                "messages": [{"role": "system", "content": ingest.SYSTEM_PROMPT}, {"role": "user", "content": it["input"]}],
                "format": schema,
                "stream": False,
                "options": {"temperature": 0},
            }
            t = time.perf_counter()
            r = client.post(f"{host}/api/chat", json=body)
            secs = time.perf_counter() - t
            try:
                r.raise_for_status()
                data = r.json()
                txn = ingest.ExtractedTxn.model_validate_json(data["message"]["content"])
                results[it["id"]] = {"out": txn.model_dump(mode="json"), "secs": secs,
                                     "prompt_tokens": data.get("prompt_eval_count", 0),
                                     "gen_tokens": data.get("eval_count", 0)}
            except Exception as e:
                results[it["id"]] = {"out": None, "error": repr(e)[:300], "secs": secs,
                                     "prompt_tokens": 0, "gen_tokens": 0}
            print(f"  {model} {i}/{len(items)}", file=sys.stderr)
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--models", default="gemma3:1b,llama3.2:1b,qwen2.5:3b,gemma3:4b")
    ap.add_argument("--reference", default=None, help="OpenRouter model (default: EXTRACT_MODEL from .env)")
    ap.add_argument("--ollama", default="http://localhost:11434")
    ap.add_argument("--workdir", required=True, help="Where caches and the disagreement CSV go (not the repo)")
    args = ap.parse_args()

    load_env(ROOT / ".env")
    load_env(Path(__file__).resolve().parents[1] / ".env")
    sys.path.insert(0, str(SRC))
    ref_model = args.reference or os.environ.get("EXTRACT_MODEL", "openai/gpt-oss-20b")
    work = Path(args.workdir)
    work.mkdir(parents=True, exist_ok=True)

    items = fetch_emails(args.days, work / f"emails_{args.days}d.json")
    print(f"{len(items)} candidate emails over {args.days} days", file=sys.stderr)
    ref = run_reference(items, ref_model, work / f"ref_{ref_model.replace('/', '_')}_{args.days}d.json")
    scored = [it for it in items if ref[it["id"]]["out"] is not None]
    n_txn = sum(ref[it["id"]]["out"]["is_transaction"] for it in scored)
    print(f"reference {ref_model}: {len(scored)} scored ({n_txn} transactions, "
          f"{len(items) - len(scored)} reference failures), "
          f"mean {statistics.mean(r['secs'] for r in ref.values()):.1f}s/email\n")

    rows_out, summary = [], []
    for model in [m.strip() for m in args.models.split(",") if m.strip()]:
        res = run_ollama(scored, model, args.ollama)
        (work / f"local_{model.replace(':', '_')}_{args.days}d.json").write_text(json.dumps(res, indent=1))
        per_field = {f: 0 for f in FIELDS}
        full = errors = 0
        for it in scored:
            r_out, g = ref[it["id"]]["out"], res[it["id"]]
            cmp = compare(r_out, g["out"])
            errors += g["out"] is None
            for f, ok in cmp.items():
                per_field[f] += ok
            if all(cmp.values()):
                full += 1
            else:
                for f, ok in cmp.items():
                    if not ok:
                        rows_out.append({"model": model, "subject": it["subject"], "field": f,
                                         "reference": (r_out or {}).get(f),
                                         "local": (g["out"] or {}).get(f) if g["out"] else g.get("error"),
                                         "email_input": it["input"][:600]})
        secs = sorted(g["secs"] for g in res.values())
        pt = statistics.mean(g["prompt_tokens"] for g in res.values())
        gt = statistics.mean(g["gen_tokens"] for g in res.values())
        pre, gen = PI_RATES[pi_bucket(model)]
        pi_secs = pt / pre + gt / gen
        summary.append((model, full, per_field, errors, statistics.mean(secs),
                        secs[max(0, int(len(secs) * 0.95) - 1)], pt, gt, pi_secs))

    n = len(scored)
    print(f"{'model':<14}{'full-row':>9}" + "".join(f"{f[:8]:>10}" for f in FIELDS)
          + f"{'err':>5}{'mean s':>8}{'p95 s':>7}{'in tok':>8}{'out tok':>8}{'~Pi s/email':>12}")
    for model, full, pf, err, mean_s, p95, pt, gt, pi_s in summary:
        print(f"{model:<14}{full / n:>9.0%}" + "".join(f"{pf[f] / n:>10.0%}" for f in FIELDS)
              + f"{err:>5}{mean_s:>8.2f}{p95:>7.2f}{pt:>8.0f}{gt:>8.0f}{pi_s:>12.0f}")
    print(f"\n(~Pi s/email is a rough Raspberry Pi 5 CPU estimate; x{n} emails per {args.days} days)")

    out_csv = work / "disagreements.csv"
    with out_csv.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["model", "subject", "field", "reference", "local", "email_input"])
        w.writeheader()
        w.writerows(rows_out)
    print(f"{len(rows_out)} field disagreements -> {out_csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
