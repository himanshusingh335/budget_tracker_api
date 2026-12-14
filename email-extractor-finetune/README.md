# email-extractor-finetune

Fine-tune a small local model (gemma-3-270m-it / Qwen2.5-0.5B-Instruct) to do email-ingest's extraction
so it runs locally on the Pi 4. email-ingest now uses this model only; gpt-oss-20b on OpenRouter is used just
for labelling training data (`dataset/label.py`).

**`data/` is gitignored and must stay that way.** It holds real bank emails. Nothing here uploads data anywhere
except the gpt-oss labelling calls to OpenRouter in `dataset/label.py`.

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

## Training

```bash
../.venv/bin/mlx_lm.lora -c training/lora_qwen2.5-0.5b.yaml      # ~70 min on an 8 GB M1
../.venv/bin/python training/evaluate.py --model Qwen/Qwen2.5-0.5B-Instruct \
    --adapter data/runs/qwen2.5-0.5b/adapters --split test
```
- **Batch size:** batch 2 with grad accumulation 4. At batch 8, the large-vocabulary output scores run out of memory.
- **Qwen learning rate:** 5e-5 with warmup. At 2e-4 it diverged within 80 steps; gemma was fine at 2e-4.

| model | test (64 real, last 4 weeks) | valid (105) |
|---|---|---|
| Qwen2.5-0.5B + LoRA | **98.4%** rows fully correct | 98.1% |
| gemma-3-270m + LoRA | 96.9% (one ₹3,50,000 read as 35,00,000) | 93.3% |

## Packaging for Ollama (Pi-compatible)

```bash
# 1. merge the adapter into the base weights
../.venv/bin/mlx_lm.fuse --model Qwen/Qwen2.5-0.5B-Instruct \
    --adapter-path data/runs/qwen2.5-0.5b/adapters --save-path data/models/qwen-extractor-fused
# 2. mlx writes a tokenizer_config the converter can't read; the tokenizer is unchanged, so restore the originals
cp -L ~/.cache/huggingface/hub/models--Qwen--Qwen2.5-0.5B-Instruct/snapshots/*/{tokenizer_config.json,tokenizer.json,vocab.json,merges.txt} \
    data/models/qwen-extractor-fused/
# 3. GGUF Q8_0 via llama.cpp's converter (in its own venv: pip install -r requirements/requirements-convert_hf_to_gguf.txt)
python llama.cpp/convert_hf_to_gguf.py data/models/qwen-extractor-fused --outtype q8_0 \
    --outfile data/models/bank-extractor-q8_0.gguf
# 4. import and score
ollama create bank-extractor -f training/Modelfile
../.venv/bin/python training/evaluate.py --ollama bank-extractor --split test --no-system
```
Notes:
- **Use GGUF, not safetensors.** Ollama >= 0.40 imports safetensors for its Mac-only MLX engine (`--quantize` only offers
  int8/mxfp8/…), which the Pi can't run.
- **Prompt template:** Ollama uses the Qwen chat template embedded in the GGUF, the same one used in training. The
  Modelfile's `SYSTEM` supplies the one-line system prompt, so callers send only the email.
- **Don't pass `format` (JSON-schema constrained decoding).** It derails this model: fields come back `null`, and only
  14% of rows are fully correct. Unconstrained output validated 100% on test and valid; email-ingest checks each reply
  with `ExtractedTxn` and `implausible()` instead.
- **Results:** Q8_0 through Ollama scores the same as MLX (98.4% test, 98.1% valid). The 531 MB model ran at 1.1 s/email
  on 4 M1 CPU threads.
- **Measured on the prod Pi 4** (8 GB, ollama/ollama:0.40.21 container, 2026-12-14): **12/12 exact**, median **14 s/email**
  (max 20 s for a 480-token email), with a one-off 11 s model load. Prompt ~54 tok/s, generation ~6 tok/s. Temperature
  went 49 → 62 °C with no throttling. A daily run of ~7 emails therefore takes about 2 minutes. The ollama image is
  3.7 GB on disk.
