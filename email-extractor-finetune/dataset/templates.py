"""Regex parsers for the known bank-alert formats. Used only to cross-check the gpt-oss labels (and later to
generate synthetic variants) — not part of the prod pipeline.

parse(input_text) -> (template_name, fields) or (None, None). `fields` holds only what the template determines
unambiguously; anything it leaves out is not cross-checked (e.g. the counterparty in NEFT narrations).
"""
import re
from datetime import date, datetime

AMT = r"([\d,]+(?:\.\d+)?)"
VPA = r"(\S+@\S+?)"


def _amt(s: str) -> float:
    return round(float(s.replace(",", "")), 2)


def _date(s: str, *fmts: str) -> str | None:
    s = s.strip().title()
    for f in fmts:
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    return None


def _clean_name(s: str) -> str:
    return " ".join(s.split()).strip(" .")


# (name, regex, builder). Order matters only when patterns could overlap.
TEMPLATES = [
    # 2024-25 UPI debit: "Rs.220.00 has been debited from account **4661 to VPA x@oksbi NAME on 22-12-24."
    ("hdfc_upi_debit_v1",
     re.compile(rf"Rs\.?\s?{AMT} has been debited from account (?:\*\*)?(\d{{4}}) to VPA {VPA}\s+(.*?) on (\d{{2}}-\d{{2}}-\d{{2}})\."),
     lambda m: dict(amount=_amt(m[1]), direction="debit", type="UPI", account_last4=m[2],
                    description=_clean_name(m[4]) or m[3].lstrip("*"), txn_date=_date(m[5], "%d-%m-%y"))),
    # 2024-25 UPI credit: "Rs.95.00 is successfully credited to your account **4661 by VPA x@okhdfcbank NAME on 22-12-24."
    ("hdfc_upi_credit_v1",
     re.compile(rf"Rs\.?\s?{AMT} is successfully credited to your account (?:\*\*)?(\d{{4}}) by VPA {VPA}\s+(.*?) on (\d{{2}}-\d{{2}}-\d{{2}})\."),
     lambda m: dict(amount=_amt(m[1]), direction="credit", type="UPI", account_last4=m[2],
                    description=_clean_name(m[4]) or m[3].lstrip("*"), txn_date=_date(m[5], "%d-%m-%y"))),
    # 2025-26 UPI debit from account: "Rs.30.00 is debited from your account ending 4661 towards VPA ***@ybl (NAME) on 10-12-26."
    ("hdfc_upi_debit_v2",
     re.compile(rf"Rs\.?\s?{AMT} (?:is|has been) debited from your account (?:ending )?(?:\*\*)?(\d{{4}}) towards VPA {VPA}\s*(?:\((.*?)\))? on (\d{{2}}-\d{{2}}-\d{{2}})"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", type="UPI", account_last4=m[2],
                    description=_clean_name(m[4] or "") or m[3].lstrip("*"), txn_date=_date(m[5], "%d-%m-%y"))),
    # UPI on RuPay credit card: "Rs.32.00 has been debited from your RuPay Credit Card (ending 2558) Paid to ***@ptybl Date: 10-12-26"
    ("hdfc_upi_rupay_cc",
     re.compile(rf"Rs\.?\s?{AMT} has been debited from your RuPay Credit Card \(?(?:ending )?(\d{{4}})\)? Paid to {VPA}\s*(?:\((.*?)\))?\s*Date: (\d{{2}}-\d{{2}}-\d{{2}})"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", type="UPI", account_last4=m[2],
                    description=_clean_name(m[4] or "") or m[3].lstrip("*"), txn_date=_date(m[5], "%d-%m-%y"))),
    # 2026 UPI credit: "Rs.544.00 has been successfully credited to your HDFC Bank account ending in 4661. ... a. Date: 10-12-26 b. Sender: NAME (VPA: ...)"
    ("hdfc_upi_credit_v2",
     re.compile(rf"Rs\.?\s?{AMT} has been successfully credited to your HDFC Bank account ending in (\d{{4}})\..*?Date: (\d{{2}}-\d{{2}}-\d{{2}}) b\. Sender: (.*?)\s*\(VPA"),
     lambda m: dict(amount=_amt(m[1]), direction="credit", type="UPI", account_last4=m[2],
                    description=_clean_name(m[4]), txn_date=_date(m[3], "%d-%m-%y"))),
    # 2025 UPI on RuPay CC: "Rs.105.00 has been debited from your HDFC Bank RuPay Credit Card XX2558 to paytm-x@ptybl HungerBox on 23-06-25."
    ("hdfc_upi_rupay_cc_v1",
     re.compile(rf"Rs\.?\s?{AMT} has been debited from your HDFC Bank RuPay Credit Card XX(\d{{4}}) to {VPA}\s+(.*?) on (\d{{2}}-\d{{2}}-\d{{2}})\."),
     lambda m: dict(amount=_amt(m[1]), direction="debit", type="UPI", account_last4=m[2],
                    description=_clean_name(m[4]) or m[3].lstrip("*"), txn_date=_date(m[5], "%d-%m-%y"))),
    # 2026 UPI on RuPay CC: "Rs.120.00 is debited from your HDFC Bank RuPay Credit Card ending 2558 and credited to VPA x@y (NAME) on 09 May, 2026."
    ("hdfc_upi_rupay_cc_v3",
     re.compile(rf"Rs\.?\s?{AMT} is debited from your HDFC Bank RuPay Credit Card ending (\d{{4}}) and credited to VPA {VPA}\s*(?:\((.*?)\))? on (\d{{2}} \w{{3}}, \d{{4}})"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", type="UPI", account_last4=m[2],
                    description=_clean_name(m[4] or "") or m[3].lstrip("*"), txn_date=_date(m[5], "%d %b, %Y"))),
    # 2026 account transfer: "Rs. INR 1,00,000.00 is deducted from your account ending XX2354 and added to ... account on 12-JAN-2026."
    ("hdfc_transfer_debit",
     re.compile(rf"Rs\. INR {AMT} is deducted from your account ending XX(\d{{4}}) and added to .*? on (\d{{2}}-\w{{3}}-\d{{4}})"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", account_last4=m[2], txn_date=_date(m[3], "%d-%b-%Y"))),
    # Credit card: "Rs. 570.00 has been debited from your HDFC Bank Credit Card ending 4504 towards SWIGGY FOOD on 09 Dec, 2026 at"
    # and "Rs.347.00 is debited from your HDFC Bank Credit Card ending 2558 towards WELLCARE FOREVER on 13 Aug, 2025 at"
    ("hdfc_cc_debit",
     re.compile(rf"Rs\.?\s?{AMT} (?:has been|is) debited from your HDFC Bank Credit Card ending (\d{{4}}) towards (.*?) on (\d{{2}} \w{{3}}, \d{{4}}) at"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", type="Credit Card", account_last4=m[2],
                    description=_clean_name(m[3]), txn_date=_date(m[4], "%d %b, %Y"))),
    # 2024-25 credit card: "Credit Card ending 4504 for Rs 458.38 at BOOKMYSHOW on 21-12-2024 16:11:09"
    ("hdfc_cc_debit_v1",
     re.compile(rf"Credit Card ending (\d{{4}}) for Rs\.?\s?{AMT} at (.*?) on (\d{{2}}-\d{{2}}-\d{{4}})"),
     lambda m: dict(amount=_amt(m[2]), direction="debit", type="Credit Card", account_last4=m[1],
                    description=_clean_name(m[3]), txn_date=_date(m[4], "%d-%m-%Y"))),
    # SBI Card: "Rs.9,700.00 spent on your SBI Credit Card ending 7777 at INDIGOAIRLINE on 28/02/26."
    ("sbi_cc_debit",
     re.compile(rf"Rs\.?\s?{AMT} spent on your SBI Credit Card ending (\d{{4}}) at (.*?) on (\d{{2}}/\d{{2}}/\d{{2}})"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", type="Credit Card", account_last4=m[2],
                    description=_clean_name(m[3]), txn_date=_date(m[4], "%d/%m/%y"))),
    # NACH / mandate debit: "Rs.5000.00 has been debited from HDFC Bank Account Number XXXXXXXXXX4661 towards INDIAN CLEARING CORP LTD/5WACF7 with UMRN ... on 26-Dec-2024"
    # Type is left to review (prompt says NEFT/IMPS/RTGS/net banking -> Net Banking, else Other).
    ("hdfc_nach_debit",
     re.compile(rf"Rs\.?\s?{AMT} has been debited from HDFC Bank Account Number X*(\d{{4}}) towards (.*?) with UMRN \S+ on (\d{{2}}-\w{{3}}-\d{{4}})"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", account_last4=m[2], txn_date=_date(m[4], "%d-%b-%Y"))),
    # Withdrawal (old + new layouts). Counterparty is buried in a narration -> description/type left to review.
    ("hdfc_withdrawal",
     re.compile(rf"(?:debited/drawn is|Amount debited:?) INR {AMT} (?:from your account|Account:) XX(\d{{4}}) (?:on|Date:) (\d{{2}}-\w{{3}}-\d{{4}})"),
     lambda m: dict(amount=_amt(m[1]), direction="debit", account_last4=m[2], txn_date=_date(m[3], "%d-%b-%Y"))),
    # Deposit (old + new layouts).
    ("hdfc_deposit",
     re.compile(rf"(?:credited/received is|Amount received:) INR {AMT} (?:in your account|Account:) XX(\d{{4}}) (?:on|Date:) (\d{{2}}-\w{{3}}-\d{{4}})"),
     lambda m: dict(amount=_amt(m[1]), direction="credit", account_last4=m[2], txn_date=_date(m[3], "%d-%b-%Y"))),
]


def parse(text: str):
    for name, rx, build in TEMPLATES:
        m = rx.search(text)
        if m:
            fields = {k: v for k, v in build(m).items() if v not in (None, "")}
            return name, {"is_transaction": True, **fields}
    return None, None
