"""Step 4: synthetic training rows.

1. Template variants: take a real email of a known format and swap amount / account / date / merchant-or-name /
   VPA for new random values, then re-parse it with templates.parse(), so the label is derived from the new text.
   Only formats whose template determines every field are used.
2. Handcrafted edge cases rare in real mail: refunds and reversals (credits) and hard negatives (OTP, declined,
   payment due, upcoming mandate).

Rows carry synthetic=True and their template name. They never go to the test split.

    python email-extractor-finetune/dataset/synth.py --variants 600 --handcrafted 160
"""
import argparse
import random
import re
import string
from collections import defaultdict
from datetime import date, datetime, timedelta

from common import DATA, LABELS, RAW, read_jsonl, write_jsonl
from templates import TEMPLATES, parse

SYNTH = DATA / "synth" / "synth.jsonl"

# Role of each regex group, per template (see templates.py). ("date", fmt) gives the date format in the text.
ROLES = {
    "hdfc_upi_debit_v1": ["amt", "acct", "vpa", "name", ("date", "%d-%m-%y")],
    "hdfc_upi_credit_v1": ["amt", "acct", "vpa", "name", ("date", "%d-%m-%y")],
    "hdfc_upi_debit_v2": ["amt", "acct", "vpa", "name", ("date", "%d-%m-%y")],
    "hdfc_upi_rupay_cc": ["amt", "acct", "vpa", "name", ("date", "%d-%m-%y")],
    "hdfc_upi_credit_v2": ["amt", "acct", ("date", "%d-%m-%y"), "name"],
    "hdfc_upi_rupay_cc_v1": ["amt", "acct", "vpa", "name", ("date", "%d-%m-%y")],
    "hdfc_upi_rupay_cc_v3": ["amt", "acct", "vpa", "name", ("date", "%d %b, %Y")],
    "hdfc_cc_debit": ["amt", "acct", "name", ("date", "%d %b, %Y")],
    "hdfc_cc_debit_v1": ["acct", "amt", "name", ("date", "%d-%m-%Y")],
    "sbi_cc_debit": ["amt", "acct", "name", ("date", "%d/%m/%y")],
}
RX = {name: rx for name, rx, _ in TEMPLATES}

EXTRA_MERCHANTS = [
    "BIGBASKET", "ZEPTO MARKETPLACE", "BLINKIT", "AMAZON PAY INDIA", "FLIPKART INTERNET", "MAKEMYTRIP",
    "UBER INDIA", "OLA CABS", "RAPIDO", "IRCTC", "APOLLO PHARMACY", "DMART", "RELIANCE RETAIL", "DECATHLON",
    "STARBUCKS", "DOMINOS PIZZA", "CULT FIT", "JIO PREPAID", "AIRTEL PAYMENTS", "BESCOM", "ACT FIBERNET",
    "NETFLIX", "SPOTIFY INDIA", "PVR INOX", "NYKAA", "MYNTRA", "CROMA", "SHELL PETROL", "HP PETROL PUMP",
]
EXTRA_PEOPLE = ["RAHUL SHARMA", "PRIYA NAIR", "AMIT KUMAR", "SNEHA PATIL", "VIKRAM REDDY", "ANJALI GUPTA",
                "SURESH YADAV", "Mr RAMESH BABU", "KAVITA JOSHI", "MOHAMMED IRFAN"]
HANDLES = ["ybl", "okaxis", "oksbi", "okicici", "okhdfcbank", "ptybl", "paytm", "ibl", "axl", "yesbankltd", "fbpe"]


def indian_group(n: float) -> str:
    whole, frac = f"{n:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", head)
        whole = f"{head},{tail}"
    return f"{whole}.{frac}"


def rand_amount() -> float:
    r = random.random()
    if r < 0.15:
        return float(random.choice([1, 10, 20, 30, 50, 100, 500, 1000, 2000, 5000]))
    v = 10 ** random.uniform(0, 5.3)  # ₹1 .. ~₹2,00,000, log-uniform
    return round(v, 2) if random.random() < 0.4 else float(round(v))


def rand_vpa(like: str) -> str:
    user = "".join(random.choices(string.ascii_lowercase, k=random.randint(4, 9)))
    if random.random() < 0.5:
        user += str(random.randint(1, 99999))
    if random.random() < 0.3:
        user = "q" + str(random.randint(10 ** 8, 10 ** 9 - 1))
    handle = random.choice(HANDLES)
    if "*" in like:  # masked style, e.g. ******3413@ybl
        digits = "".join(random.choices(string.digits, k=4))
        return "*" * random.randint(6, 13) + digits + "@" + handle
    return f"{user}@{handle}"


def styled(name: str, like: str) -> str:
    return name.upper() if like.isupper() else name


def make_variant(src: dict, tname: str, names: list[str], accounts: list[str]) -> dict | None:
    text = src["input"]
    m = RX[tname].search(text)
    if not m:
        return None
    reps = []
    for gi, role in enumerate(ROLES[tname], start=1):
        if m.start(gi) < 0:
            continue
        old = m.group(gi)
        if role == "amt":
            a = rand_amount()
            new = indian_group(a) if "," in old or random.random() < 0.1 else f"{a:.2f}"
        elif role == "acct":
            new = random.choice(accounts) if random.random() < 0.7 else f"{random.randint(0, 9999):04d}"
        elif role == "vpa":
            new = rand_vpa(old)
        elif role == "name":
            new = styled(random.choice(names), old)
        else:
            fmt = role[1]
            d = date(2024, 6, 1) + timedelta(days=random.randint(0, 1000))
            new = d.strftime(fmt)
            if "%b" in fmt and old[3:6].isupper():
                new = new.upper()
        reps.append((m.start(gi), m.end(gi), new))
    for s, e, new in sorted(reps, reverse=True):
        text = text[:s] + new + text[e:]
    # The account digits often repeat later ("SMS BLOCK CC 2558"); keep the whole email consistent.
    for gi, role in enumerate(ROLES[tname], start=1):
        if role == "acct" and m.start(gi) >= 0:
            new_acct = next(n for s, _, n in reps if s == m.start(gi))
            text = re.sub(rf"(?<!\d){m.group(gi)}(?!\d)", new_acct, text)
    got_name, fields = parse(text)
    if got_name != tname or len(fields) < 7:
        return None
    return {"id": f"synth-{tname}-{random.getrandbits(40):x}", "template": tname, "synthetic": True,
            "kind": "variant", "input": text, "label": fields}


def card_last4(accounts):
    return random.choice(accounts) if random.random() < 0.7 else f"{random.randint(0, 9999):04d}"


def handcrafted(names: list[str], accounts: list[str]) -> dict:
    """Edge cases. Formats imitate HDFC/SBI wording but are made up — they teach rules, not layouts."""
    a = rand_amount()
    amt = f"{a:.2f}"
    acct = card_last4(accounts)
    merch = random.choice(names).upper()
    d = date(2024, 6, 1) + timedelta(days=random.randint(0, 1000))
    kind = random.choice(["refund_cc", "reversal_upi", "otp", "declined", "due", "mandate_upcoming", "refund_sbi"])
    frm = "HDFC Bank InstaAlerts <alerts@hdfcbank.bank.in>"
    neg = {"is_transaction": False}
    if kind == "refund_cc":
        subj = "Refund credited to your HDFC Bank Credit Card"
        body = (f"HDFC BANK Dear Customer, Greetings from HDFC Bank! Rs.{amt} has been credited to your HDFC Bank "
                f"Credit Card ending {acct} towards refund from {merch} on {d:%d %b, %Y}. The refund will reflect in "
                f"your next statement. Warm regards, HDFC Bank")
        label = dict(is_transaction=True, amount=a, direction="credit", type="Credit Card", description=merch,
                     account_last4=acct, txn_date=d.isoformat())
    elif kind == "refund_sbi":
        frm, subj = "SBI Card Transaction Alert <onlinesbicard@sbicard.com>", "Transaction Alert from SBI Card"
        body = (f"Dear Cardholder, This is to inform you that a refund of Rs.{indian_group(a)} from {merch} has been "
                f"credited to your SBI Credit Card ending {acct} on {d:%d/%m/%y}.")
        label = dict(is_transaction=True, amount=a, direction="credit", type="Credit Card", description=merch,
                     account_last4=acct, txn_date=d.isoformat())
    elif kind == "reversal_upi":
        subj = "❗  You have done a UPI txn. Check details!"
        body = (f"HDFC BANK Dear Customer, Rs.{amt} has been reversed and credited back to your account ending {acct} "
                f"for the failed UPI transaction to VPA {rand_vpa('x')} ({merch}) on {d:%d-%m-%y}. "
                f"UPI transaction reference no.: {random.randint(10**11, 10**12 - 1)}. Warm Regards, HDFC Bank")
        label = dict(is_transaction=True, amount=a, direction="credit", type="UPI", description=merch,
                     account_last4=acct, txn_date=d.isoformat())
    elif kind == "otp":
        subj = "OTP for transaction on your HDFC Bank Credit Card"
        body = (f"HDFC BANK Dear Customer, {random.randint(100000, 999999)} is the One Time Password (OTP) for your "
                f"transaction of Rs.{amt} at {merch} on your HDFC Bank Credit Card ending {acct}. Do not share it "
                f"with anyone. Warm regards, HDFC Bank")
        label = neg
    elif kind == "declined":
        subj = "Transaction declined on your HDFC Bank Credit Card"
        body = (f"HDFC BANK Dear Customer, Your transaction of Rs.{amt} at {merch} on {d:%d %b, %Y} using your HDFC "
                f"Bank Credit Card ending {acct} has been declined due to insufficient limit. No amount has been "
                f"debited. Warm regards, HDFC Bank")
        label = neg
    elif kind == "due":
        subj = "Payment due reminder for your HDFC Bank Credit Card"
        body = (f"HDFC BANK Dear Customer, This is a reminder that the total amount due of Rs.{indian_group(a)} on "
                f"your HDFC Bank Credit Card ending {acct} is payable by {d:%d %b, %Y}. Minimum amount due: "
                f"Rs.{indian_group(round(a * 0.05, 2))}. Please ignore if already paid. Warm regards, HDFC Bank")
        label = neg
    else:
        subj = "Upcoming E-mandate (Auto payment) on your HDFC Bank Credit Card"
        body = (f"HDFC BANK Dear Customer, Greetings from HDFC Bank! There is an upcoming E-mandate (Auto payment) of "
                f"Rs.{amt} for {merch}. Amount will be debited from your HDFC Bank Credit Card ending {acct} on "
                f"{d:%d/%m/%Y}. Thank you for banking with us. Warm regards, HDFC Bank")
        label = neg
    return {"id": f"synth-hand-{kind}-{random.getrandbits(40):x}", "template": f"hand_{kind}", "synthetic": True,
            "kind": "handcrafted", "input": f"From: {frm}\nSubject: {subj}\n\n{body}", "label": label}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variants", type=int, default=600)
    ap.add_argument("--handcrafted", type=int, default=160)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--test-days", type=int, default=28,
                    help="must match build.py: only mail older than the test window is used as source material")
    args = ap.parse_args()
    random.seed(args.seed)

    raw = read_jsonl(RAW)
    cutoff = (max(datetime.fromisoformat(r["received"]) for r in raw if r["received"])
              - timedelta(days=args.test_days)).isoformat()
    raw = [r for r in raw if (r["received"] or "") < cutoff]
    allowed = {r["message_id"] for r in raw}
    labels = {r["message_id"]: r["label"] for r in read_jsonl(LABELS) if r["message_id"] in allowed}
    by_t = defaultdict(list)
    for r in raw:
        t, _ = parse(r["input"])
        if t in ROLES:
            by_t[t].append(r)
    names = sorted({l["description"] for l in labels.values() if l.get("is_transaction") and l.get("description")
                    and "@" not in l["description"]}) + EXTRA_MERCHANTS + EXTRA_PEOPLE
    accounts = sorted({l["account_last4"] for l in labels.values() if l.get("account_last4")}) or ["1234"]

    # Spread variants evenly across formats so rare ones (SBI, RuPay v3) get as many as common ones.
    out, per = [], max(1, args.variants // max(1, len(by_t)))
    for t, srcs in sorted(by_t.items()):
        made = tries = 0
        while made < per and tries < per * 5:
            tries += 1
            v = make_variant(random.choice(srcs), t, names, accounts)
            if v:
                out.append(v)
                made += 1
    out += [handcrafted(names, accounts) for _ in range(args.handcrafted)]
    write_jsonl(SYNTH, out)
    counts = defaultdict(int)
    for r in out:
        counts[r["template"]] += 1
    print(f"{len(out)} synthetic rows -> {SYNTH}  (sources: mail before {cutoff[:10]})")
    for t, n in sorted(counts.items()):
        print(f"  {n:4}  {t}")


if __name__ == "__main__":
    main()
