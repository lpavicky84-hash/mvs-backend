"""
MVS Sales Intelligence — format-aware import pipeline.

Handles the real export format: a `.csv` that is actually UTF-16 (BOM FF FE) with a
TAB delimiter. Detects encoding + delimiter rather than assuming UTF-8 comma CSV.

Pipeline: detect/decode -> parse -> map columns -> validate (row-level) -> idempotent
commit (composite line key + DB unique). Source facts are stored verbatim; nothing is
silently dropped or "corrected". Money is parsed to integer paise (decimal-safe).
"""
import csv
import io
import hashlib
import json
from decimal import Decimal, InvalidOperation
from datetime import datetime

# Canonical column -> list of accepted source header spellings (case/space-insensitive).
_COLMAP = {
    "user_sno":      ["user s.no.", "user sno", "user s no", "s.no.", "sno"],
    "name":          ["name"],
    "email":         ["email"],
    "phone":         ["phone no.", "phone no", "phone", "phone number"],
    "username":      ["username", "user name"],
    "app_category":  ["app category"],
    "state":         ["state"],
    "district":      ["district"],
    "invoice":       ["invoice no.", "invoice no", "invoice", "invoice number"],
    "item_type":     ["item type"],
    "item":          ["item"],
    "item_id":       ["item id", "itemid"],
    "cgst":          ["cgst"],
    "igst":          ["igst"],
    "sgst":          ["sgst"],
    "remark":        ["remark", "remarks"],
    "currency":      ["currency"],
    "paid_amount":   ["paid amount", "paid_amount", "amount paid", "amount"],
    "purchase_at":   ["purchase date & time", "purchase date and time", "purchase date", "purchase at"],
    "start_at":      ["start date & time", "start date and time", "start date"],
    "expiry_at":     ["expiry date", "expiry date & time", "expire date"],
    "refund_status": ["refund status"],
    "registered_at": ["registration date & time", "registration date and time", "registration date"],
}

REQUIRED = ["invoice", "item", "currency", "paid_amount", "purchase_at"]

LOW_AMOUNT_DEFAULT_MINOR = 100 * 100   # ₹100 -> paise; below this => "low amount / review"


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw or b"").hexdigest()


def detect_and_decode(raw: bytes):
    """Return (text, encoding_name). Honours BOMs; falls back safely."""
    if not raw:
        return "", "empty"
    if raw[:2] == b"\xff\xfe":
        return raw.decode("utf-16-le", "replace"), "utf-16-le"
    if raw[:2] == b"\xfe\xff":
        return raw.decode("utf-16-be", "replace"), "utf-16-be"
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", "replace"), "utf-8-bom"
    # no BOM: try utf-8, then utf-16 (some tools omit BOM), then latin-1
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            return raw.decode(enc), enc
        except Exception:
            continue
    return raw.decode("utf-8", "replace"), "utf-8"


def detect_delimiter(text: str) -> str:
    """Pick the delimiter with the most occurrences in the header line."""
    first = ""
    for line in text.splitlines():
        if line.strip():
            first = line
            break
    counts = {"\t": first.count("\t"), ",": first.count(","), ";": first.count(";")}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _norm_header(h: str) -> str:
    return (h or "").replace("﻿", "").strip().lower()


def build_colindex(headers):
    """Map canonical key -> column index (or -1). Returns (index_map, missing_required)."""
    norm = [_norm_header(h) for h in headers]
    idx = {}
    for canon, spellings in _COLMAP.items():
        found = -1
        for sp in spellings:
            if sp in norm:
                found = norm.index(sp)
                break
        idx[canon] = found
    missing = [c for c in REQUIRED if idx.get(c, -1) < 0]
    return idx, missing


def parse_amount_minor(s):
    """'₹1,932.66' / '1,23,690' / '14' -> integer paise. Returns (minor:int|None, ok:bool)."""
    if s is None:
        return None, False
    t = str(s).strip()
    if t == "":
        return None, False
    # strip currency symbols, spaces, thousands separators (Indian + western), keep sign + dot
    for ch in ["₹", "Rs.", "Rs", "INR", ",", " ", " "]:
        t = t.replace(ch, "")
    try:
        d = Decimal(t)
    except (InvalidOperation, ValueError):
        return None, False
    return int((d * 100).to_integral_value()), True


_DT_FORMATS = [
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d",
    "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%d %b %Y %H:%M:%S", "%d %b %Y, %I:%M %p", "%d %b %Y %I:%M %p", "%d %b %Y",
    "%b %d, %Y %I:%M %p", "%b %d, %Y",
]


def parse_dt(s):
    """Parse a timestamp into a naive datetime (interpreted as IST-local export time)."""
    if s is None:
        return None
    t = str(s).strip()
    if not t:
        return None
    t = t.replace("Z", "").strip()
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(t, fmt)
        except Exception:
            continue
    # last resort: ISO parser
    try:
        return datetime.fromisoformat(t)
    except Exception:
        return None


def line_key(invoice, item_id, item_label):
    """Composite source identity — invoice + item id (fallback item label). Stable for dedup."""
    inv = (invoice or "").strip()
    iid = (item_id or "").strip()
    lab = (item_label or "").strip()
    return "%s|%s" % (inv, iid if iid else lab)


def parse_file(raw: bytes):
    """Parse raw bytes into structured rows + detected metadata. No DB access.
    Returns dict: {encoding, delimiter, headers, colindex, missing_required, rows:[...]}.
    Each row: {canon_key: value, ...} + _row_number."""
    text, encoding = detect_and_decode(raw)
    delimiter = detect_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    all_rows = [r for r in reader if any((c or "").strip() for c in r)]
    if not all_rows:
        return {"encoding": encoding, "delimiter": delimiter, "headers": [],
                "colindex": {}, "missing_required": REQUIRED[:], "rows": []}
    headers = all_rows[0]
    colindex, missing = build_colindex(headers)
    rows = []
    for n, raw_row in enumerate(all_rows[1:], start=1):
        rec = {"_row_number": n}
        for canon, ci in colindex.items():
            rec[canon] = (raw_row[ci].strip() if 0 <= ci < len(raw_row) else "")
        rows.append(rec)
    return {"encoding": encoding, "delimiter": delimiter, "headers": headers,
            "colindex": colindex, "missing_required": missing, "rows": rows}


def validate_row(rec, low_minor=LOW_AMOUNT_DEFAULT_MINOR):
    """Return (status, note, parsed) — status in valid|low_amount|warning|rejected."""
    inv = (rec.get("invoice") or "").strip()
    item = (rec.get("item") or "").strip()
    cur = (rec.get("currency") or "").strip() or "INR"
    minor, amt_ok = parse_amount_minor(rec.get("paid_amount"))
    pat = parse_dt(rec.get("purchase_at"))
    reasons = []
    if not inv:
        reasons.append("blank invoice")
    if not item:
        reasons.append("blank item/batch label")
    if not amt_ok:
        reasons.append("unreadable paid amount")
    if pat is None:
        reasons.append("unparseable purchase date")
    parsed = {
        "invoice": inv, "item": item, "item_id": (rec.get("item_id") or "").strip(),
        "currency": cur, "paid_minor": (minor if amt_ok else 0),
        "purchase_at": pat, "start_at": parse_dt(rec.get("start_at")),
        "expires_at": parse_dt(rec.get("expiry_at")),
        "refund_status": (rec.get("refund_status") or "").strip(),
        "name": (rec.get("name") or "").strip(), "phone": (rec.get("phone") or "").strip(),
        "email": (rec.get("email") or "").strip(), "state": (rec.get("state") or "").strip(),
        "district": (rec.get("district") or "").strip(),
        "item_type": (rec.get("item_type") or "").strip(),
        "row_number": rec.get("_row_number", 0),
    }
    if reasons:
        return "rejected", "; ".join(reasons), parsed
    if amt_ok and minor is not None and minor < 0:
        return "review", "negative paid amount — needs review", parsed
    if amt_ok and minor is not None and minor < low_minor:
        return "low_amount", "paid amount below review threshold", parsed
    return "valid", "", parsed


def summarize(parsed_rows):
    """Non-PII aggregate summary of a parsed+validated set (for preview/import summary)."""
    total = len(parsed_rows)
    valid = [p for (st, _n, p) in parsed_rows if st in ("valid", "low_amount")]
    sum_minor = sum(p["paid_minor"] for p in valid)
    dates = [p["purchase_at"] for (_s, _n, p) in parsed_rows if p["purchase_at"]]
    invoices = set(p["invoice"] for (_s, _n, p) in parsed_rows if p["invoice"])
    currencies = sorted(set(p["currency"] for (_s, _n, p) in parsed_rows if p["currency"]))
    by_status = {}
    for (st, _n, _p) in parsed_rows:
        by_status[st] = by_status.get(st, 0) + 1
    return {
        "total_rows": total,
        "valid_rows": by_status.get("valid", 0) + by_status.get("low_amount", 0),
        "low_amount_rows": by_status.get("low_amount", 0),
        "review_rows": by_status.get("review", 0),
        "rejected_rows": by_status.get("rejected", 0),
        "unique_invoices": len(invoices),
        "sum_paid_minor": sum_minor,
        "currencies": currencies,
        "period_start": (min(dates).isoformat() if dates else None),
        "period_end": (max(dates).isoformat() if dates else None),
    }
