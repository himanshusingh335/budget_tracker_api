"""Shared paths and helpers. Imports the prod ingest module so the dataset uses prod's exact preprocessing."""
import json
import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]          # email-extractor-finetune/
REPO = PROJECT.parent                                    # budget_tracker_api/
INGEST_SRC = REPO / "email-ingest-service" / "src"
DATA = PROJECT / "data"
RAW = DATA / "raw" / "emails.jsonl"
LABELS = DATA / "labels" / "gptoss.jsonl"
QUEUE = DATA / "review" / "queue.jsonl"
OVERRIDES = DATA / "review" / "overrides.jsonl"
FINAL = DATA / "final"
PROD_CSV = REPO / "db_backup" / "csv_exports" / "email_transactions.csv"

FIELDS = ["is_transaction", "amount", "direction", "type", "description", "account_last4", "txn_date"]


def load_env() -> None:
    for path in (REPO / ".env", REPO / "email-ingest-service" / ".env"):
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def ingest(lookback_days: int | None = None):
    """Import prod's ingest.py. LOOKBACK_DAYS is read at import time, so set it first."""
    if lookback_days is not None:
        os.environ["LOOKBACK_DAYS"] = str(lookback_days)
    if str(INGEST_SRC) not in sys.path:
        sys.path.insert(0, str(INGEST_SRC))
    import ingest as mod
    return mod


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def append_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
