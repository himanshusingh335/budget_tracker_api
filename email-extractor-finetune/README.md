# email-extractor-finetune

Fine-tune a small local model (gemma-3-270m-it / Qwen2.5-0.5B-Instruct) to do email-ingest's extraction
(currently gpt-oss-20b on OpenRouter), so it can run on the Pi 4.

**`data/` is gitignored and must stay that way.** It holds real bank emails. Nothing here uploads data anywhere
except the gpt-oss labelling calls to OpenRouter, the same calls the prod job already makes.

Uses the repo's shared root `.venv`. Run everything from this folder with `../.venv/bin/python`.

## Building the dataset

| step | command | output |
|---|---|---|
| 1. fetch | `dataset/fetch.py --days 730` | `data/raw/emails.jsonl`: prod's Gmail queries, read-only IMAP, prod's exact model input |
| 2a. label | `dataset/label.py` | `data/labels/gptoss.jsonl`: gpt-oss-20b, prod prompt + schema, cached; prints a cost estimate first |
| 2b. cross-check | `dataset/crosscheck.py` | `data/review/queue.jsonl`: disagreements with the regex templates (`templates.py`) and with prod rows |
| 3. review | `dataset/review.py status / show --undecided / spot` | decisions go in `data/review/overrides.jsonl` (accept / fix / exclude) |
| 4. synth | `dataset/synth.py` | `data/synth/synth.jsonl`: format variants with new values, plus handcrafted refunds and hard negatives |
| 5. build | `dataset/build.py [--tokenizer HF_ID] [--holdout-template NAME]` | `data/final/{train,valid,test}.jsonl` (mlx-lm chat format) |

Label precedence in `build.py`: review override > template auto-fix (for queued rows whose only issue is a template
disagreement) > gpt-oss. Then `rules.normalise` maps equivalent counterparties to one form.

### What we learned about the gpt-oss labels
- **Dates:** it misreads `DD-MM-YY` as `YY-MM-DD` about 10% of the time on HDFC UPI alerts. The templates fix these
  rows automatically. In prod, `to_row`'s 7-day guard falls back to the received date.
- **Descriptions:** it sometimes returns the VPA, or "VPA + name", instead of the readable name the prompt asks for.
  Templates fix these.
- **Foreign currency:** USD e-mandates (Anthropic) have no rupee amount in the email. Labels keep the USD number, as
  prod stores it, because the schema has no currency field. One prod row (03/10/26) holds an invented INR conversion.
- **OTP:** it once labelled an OTP mail as a transaction with an invented amount. Fixed in review.

### Splits
- **test:** the last 28 days of real mail only.
- **valid:** a random 10% of older real mail.
- **train:** the rest of the real mail, plus synthetic rows (capped at 50%).
- Synthetic rows are generated only from mail older than the test window.

## Next: training (not done yet)
`mlx_lm.lora` on the two base models, fuse the adapter, convert to GGUF, `ollama create`, then score `data/final/test.jsonl`.
