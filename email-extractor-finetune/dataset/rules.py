"""Label normalisation applied to every real row in build.py, so equivalent emails get identical targets.

A tiny model learns whatever inconsistency the labels contain; gpt-oss phrased the same counterparty several ways
(e.g. "NAME", "NAME account", "IB FUNDS TRANSFER DR-XXXX1234-NAME"). These rules pick one form per case.
"""
import re

IB_TRANSFER = re.compile(r"IB (?:SS )?FUNDS TRANSFER (?:DR|CR)-X*\d{4}-([A-Za-z .]+?)(?= account| on |\s*$)")
NACH = re.compile(r"towards (.+?)/\w+ with UMRN")


def normalise(text: str, label: dict) -> dict:
    if not label.get("is_transaction"):
        return {"is_transaction": False}
    label = dict(label)
    desc = (label.get("description") or "").strip()
    desc = desc.lstrip("*")  # masked VPAs: "****payu@mairtel" -> "payu@mairtel"
    m = IB_TRANSFER.search(text)
    if m and ("IB FUNDS TRANSFER" in desc or desc.endswith(" account") or desc == m.group(1).strip()):
        desc, label["type"] = m.group(1).strip(), "Net Banking"
    m = NACH.search(text)
    if m:  # mandate debits via the clearing corp: one name, Net Banking (the majority label)
        desc, label["type"] = m.group(1).strip(), "Net Banking"
    label["description"] = " ".join(desc.split()) or None
    return label
