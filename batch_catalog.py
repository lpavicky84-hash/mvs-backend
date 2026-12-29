"""Catalog labels never confer membership. All writes and permissions still use real IDs."""
import re
import unicodedata
from types import SimpleNamespace

PRODUCTS = {"aarambh": ("Aarambh Batch", "rec", "10"),
            "manzil": ("Manzil Batch", "rec", "12"),
            "jeet": ("Jeet Batch", "syc", "10"),
            "safalta": ("Safalta Batch", "syc", "12")}
MIXED = "NIOS LAKSHYA – MIX STREAM BATCH"
_MONTHS = {m[:3].lower(): m for m in
           "January February March April May June July August September October November December".split()}
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE = re.compile(r"\b(" + _MONTH + r")[\s._/'-]*(20\d\d)\b", re.I)
_DUAL = re.compile(r"\b" + _MONTH + r"(?![a-z])", re.I)
_KNOWN = re.compile(r"\b(aarambh|arambh|manzil|jeet|safalta)\b")
_REC = re.compile(r"\b(?:rec|recorded|recordings?|pre recorded)\b")
_OD = re.compile(r"\b(?:on ?demand|odes|syc)\b")


def words(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", str(value or "")).casefold()))


def combined(value):
    return len(_DUAL.findall(str(value or ""))) > 1 or len(re.findall(r"\b20\d\d\b", value or "")) > 1


def valid_session(label):
    return bool(_DATE.fullmatch(label or ""))


def strip_session(name):
    return _DATE.sub("", name).strip(" -·–—/()[]") or name


def session(value):
    value = " ".join(str(value or "").split())
    if combined(value):
        return value
    match = _DATE.fullmatch(value)
    if match:
        return _MONTHS[match[1][:3].lower()] + " " + match[2]
    return value


def preset(name):
    """Recognize legacy product names, including rows auto-created with a false live flag."""
    text = words(name)
    match = _KNOWN.search(text)
    if match and "crash" not in text and not re.search(r"\blive\b", text):
        return PRODUCTS[match[1] if match[1] != "arambh" else "aarambh"]
    return None


def mixed(name):
    text = words(name)
    return bool(re.search(r"\bmix(?:ed)?\s*streams?\b", text) and
                "crash" not in text and ("lakshya" in text or
                re.fullmatch(r"(?:nios )?mix(?:ed)?\s*streams?(?: batch)?", text)))


def mode(row):
    p = preset(row.name)
    if p:
        return p[1]
    raw = words(getattr(row, "mode", ""))
    if raw in ("rec", "recorded", "recording"):
        return "rec"
    if raw in ("syc", "on demand", "ondemand", "odes"):
        return "syc"
    text = words(row.name)
    return "syc" if _OD.search(text) else "rec" if _REC.search(text) else "live"


def available(row):
    return (row.active is not False and not getattr(row, "archived_at", None)
            and words(row.status) not in ("archived", "completed", "inactive", "draft"))


def identity(row):
    """Separate variants and grades; never use the month of a recorded pupil's exam."""
    name = row.name or ""
    raw = getattr(row, "session", "") or ""
    p = preset(name)
    grade = str(getattr(row, "class_level", "") or "")
    stream = words(getattr(row, "type", ""))
    short = words(_DATE.sub("", name))
    if p:
        name = words(p[0])
        grade = grade or p[2]
        if stream in ("class 10", "class 12", "10", "12", "recorded", "on demand", "rec", "syc"):
            stream = ""
    elif mixed(name):
        name, grade, stream = "lakshya mix stream", grade or "12", ""
    else:
        name = short or words(name)
        if "udaan" in name or "class 10" in name:
            grade = grade or "10"
        elif "lakshya" in name or "class 12" in name:
            grade = grade or "12"
        if stream and (stream in name.split() or stream == "class " + grade):
            stream = ""
    m = mode(row)
    live = m == "live"
    if live and not raw and combined(row.name):
        raw = " / ".join(_DUAL.findall(row.name) + re.findall(r"\b20\d\d\b", row.name))
    elif live and not raw and (match := _DATE.search(row.name or "")):
        raw = match[0]
    label = session(raw) if live else ""
    key = "|".join(("live" if live else "recorded", name, grade, stream))
    return dict(product_key=key, catalog_key=key + "|" + words(label), effective_mode=m,
                delivery_mode="live" if live else "recorded", session_label=label,
                legacy_shared=live and combined(label))


def rank(row):
    return (not available(row), mode(row) != "live" and words(row.mode) == "live",
            mode(row) != "live" and bool(row.session), not bool(row.type), row.id)


def metadata(rows):
    out, best = {}, {}
    for b in rows:
        info = out[b.id] = identity(b)
        key = info["catalog_key"]
        if key not in best or rank(b) < rank(best[key]):
            best[key] = b
    for info in out.values():
        info["canonical_id"] = best[info["catalog_key"]].id
    return out


def candidate(name, label="", kind="live", grade=None, stream=""):
    return SimpleNamespace(name=name, session=label, mode=kind, class_level=grade, type=stream)


def same_recording(rows, name, grade=None, stream=""):
    """Resolve an import to one existing product. Don't guess between distinct streams."""
    target = identity(candidate(name, kind="rec", grade=grade, stream=stream))
    matches = [b for b in rows if available(b) and mode(b) != "live"
               and (identity(b)["product_key"] == target["product_key"]
                    or (not grade and not stream and words(b.name) == words(name)))]
    if len({identity(b)["product_key"] for b in matches}) > 1:
        from fastapi import HTTPException
        raise HTTPException(409, "Choose the class and stream for " + name + ".")
    return min(matches, key=rank) if matches else None
