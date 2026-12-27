"""
whatsapp.py — WhatsApp template sending for MVS Portal (Combirds / generic BSP).

admin_routes.py isko `import whatsapp as W` karke use karta hai. Isliye ye poora
interface deta hai:  cfg(), is_configured(), missing(), build_message(),
build_params(), send()  +  send_announce().

CONFIG (do me se koi bhi tarika — dono chalte hain):
  1) Portal ke Admin -> WhatsApp Settings me daalo (DB me app_settings me save hota).
  2) Ya Railway Environment Variables me (WA_API_URL, WA_API_KEY, ...).
  Portal-settings ki value pehle use hoti hai, warna env var, warna default.

Keys:
  wa_api_url / WA_API_URL     -> Combirds send-message endpoint (POST)
  wa_api_key / WA_API_KEY     -> Combirds API key/token
  wa_format  / WA_FORMAT      -> "campaign" (AiSensy/Interakt style) | "meta" (Cloud API)
  wa_welcome / WA_WELCOME     -> approved WELCOME template name (Template 1)
  wa_announce/ WA_ANNOUNCE    -> approved ANNOUNCEMENT template name (Template 2)
  wa_lang    / WA_LANG        -> template language code (default "en")
  wa_link    / WA_LINK        -> portal link (default https://app.mvsfoundation.in)
  wa_sender  / WA_SENDER      -> optional sender/channel/from id (agar API maange)

Sab kuch guarded hai — koi bhi galti pe (False, "reason") return hota hai, kabhi
crash nahi. Network ke liye stdlib urllib use hota hai (koi extra dependency nahi).
"""

import os
import json
import urllib.request
import urllib.parse

PORTAL_LINK_DEFAULT = "https://app.mvsfoundation.in"

# 5-variable welcome template ke default texts (image 2 wala) — portal se editable.
DEFAULT_INTRO = ("To access your Notes, DPPs, Doubt Support, Tests, Teacher Interaction, "
                 "and other study resources, please log in to the Class Manager Portal "
                 "today by clicking the link below:")
DEFAULT_LOGIN = "*Login Class Manager:\n{link}"
DEFAULT_NOTE = ("Note: Your Live & Recorded Classes will continue to be available on the "
                "Manish Verma Classes App, just as before. Please log in to the Class Manager "
                "Portal today to enjoy all the additional learning features.")

# ---- config resolution: app_settings (DB) > env var > default -------------
_ENV = {
    "wa_api_url":  "WA_API_URL",
    "wa_api_key":  "WA_API_KEY",
    "wa_format":   "WA_FORMAT",
    "wa_welcome":  "WA_WELCOME",
    "wa_announce": "WA_ANNOUNCE",
    "wa_welcome_msg": "WA_WELCOME_MSG",
    "wa_login":    "WA_LOGIN",
    "wa_note":     "WA_NOTE",
    "wa_lang":     "WA_LANG",
    "wa_link":     "WA_LINK",
    "wa_sender":   "WA_SENDER",
    "wa_otp":      "WA_OTP",
}


def _db_get(key):
    """app_settings se ek value padho (bina session ke, engine se). None agar na mile."""
    try:
        from database import engine
        from sqlalchemy import text as _t
        with engine.connect() as conn:
            row = conn.execute(_t("SELECT value FROM app_settings WHERE `key`=:k"),
                               {"k": key}).fetchone()
            if row and row[0] is not None:
                v = str(row[0]).strip()
                return v or None
    except Exception:
        pass
    return None


def _val(key, default=""):
    v = _db_get(key)
    if v:
        return v
    v = os.environ.get(_ENV.get(key, ""), "")
    return (v.strip() if v else default)


def cfg(db=None):
    """One settings snapshot per operation, never cached across admins or jobs."""
    def rows(session):
        from models import AppSetting
        return dict(session.query(AppSetting.key, AppSetting.value)
                    .filter(AppSetting.key.in_(list(_ENV))).all())
    if db is None:
        try:
            from database import SessionLocal
            with SessionLocal() as session:
                settings = rows(session)
        except Exception:
            settings = {}
    else:
        settings = rows(db)

    def _val(key, default=""):
        stored = str(settings.get(key) or "").strip()
        return stored or os.environ.get(_ENV[key], "").strip() or default
    return {
        "provider": "combirds",
        "api_url":  _val("wa_api_url"),
        "api_key":  _val("wa_api_key"),
        "format":   (_val("wa_format", "campaign") or "campaign").lower(),
        "campaign": _val("wa_welcome"),          # welcome template/campaign name
        "template": _val("wa_welcome"),          # (alias — admin_routes cfg() me dono padha jaata)
        "announce": _val("wa_announce"),
        "welcome_msg": _val("wa_welcome_msg"),   # {{2}} intro (blank = default)
        "intro":    _val("wa_welcome_msg") or DEFAULT_INTRO,   # {{2}}
        "login":    _val("wa_login") or DEFAULT_LOGIN,         # {{3}} login + link
        "note":     _val("wa_note") or DEFAULT_NOTE,           # {{5}} note
        "lang":     _val("wa_lang", "en"),
        "link":     _val("wa_link", PORTAL_LINK_DEFAULT),
        "sender":   _val("wa_sender"),
        "params":   ["name", "intro", "login", "phone", "note"],  # {{1}}..{{5}}
    }


def missing(config=None):
    c = config or cfg()
    need = []
    if not c["api_url"]:
        need.append("WA_API_URL (Combirds send endpoint)")
    if not c["api_key"]:
        need.append("WA_API_KEY (Combirds API key)")
    if not c["campaign"]:
        need.append("WA_WELCOME (approved welcome template name)")
    return need


def is_configured():
    return len(missing()) == 0


# ---- phone helpers --------------------------------------------------------
def _digits(p):
    return "".join(ch for ch in str(p or "") if ch.isdigit())


def welcome_number(phone):
    """Canonical 10-digit Indian destination for the welcome flow only."""
    import re
    raw = re.sub(r"[\s().-]", "", str(phone or ""))
    m = re.fullmatch(r"(?:(?:\+|00)?91|0)?([0-9]{10})", raw)
    return m.group(1) if m and m.group(1) != '0000000000' else ""


def _welcome_rejected(body):
    # Some gateways return HTTP 200 with a negative receipt. Only inspect
    # structured status fields, never match free text in the message itself.
    try:
        value = json.loads(body)
    except (ValueError, TypeError):
        return False
    def rejected(v, depth=0):
        if depth > 4:
            return False
        if isinstance(v, list):
            return any(rejected(item, depth+1) for item in v)
        if not isinstance(v, dict):
            return v is False
        obj = {str(k).lower(): x for k, x in v.items()}
        if any(obj.get(k) for k in ("error", "errors")
               if str(obj.get(k)).lower().strip() not in ("false","none","0","null")):
            return True
        if any(str(obj.get(k)).strip().lower() in ("false", "0", "no") for k in ("success","ok")):
            return True
        for key in ("status", "state", "message_status"):
            status = str(obj.get(key, "")).strip().lower()
            if status in ("error","failed","failure","fail","rejected","denied","invalid","false","undeliverable"):
                return True
            if status.isascii() and status.isdigit() and len(status)==3 and 400 <= int(status) <= 599:
                return True
        return any(rejected(obj[key], depth+1) for key in ("data","result","response","messages") if key in obj)
    return rejected(value)


def _phone_intl(p, plus=False):
    """India: 10-digit -> 91XXXXXXXXXX (ya +91...). Pehle se 91/0 ho to handle."""
    d = _digits(p)
    if len(d) > 10 and d.startswith("91"):
        d = d[2:]
    d = d[-10:]
    if len(d) != 10:
        return ""
    return (("+91" if plus else "91") + d)


# ---- message / params builders (preview + send) ---------------------------
def _resolve(text, name, batch, link):
    """{name}/{batch}/{link} tokens replace. NEWLINE allowed (admin jahan Enter
    dabayega wahan line-break aayega); sirf tab aur 4+ consecutive spaces hatao,
    aur 3+ blank lines ko max 2 tak."""
    t = str(text or "")
    t = (t.replace("{name}", str(name or ""))
          .replace("{batch}", str(batch or ""))
          .replace("{link}", str(link or "")))
    t = t.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    while "     " in t:            # 4+ consecutive spaces not allowed
        t = t.replace("     ", " ")
    while "\n\n\n" in t:           # 3+ blank lines -> 2
        t = t.replace("\n\n\n", "\n\n")
    return t.strip()


def _welcome_body(name, batch, link):
    from_cfg = cfg().get("welcome_msg")
    if from_cfg:
        return _resolve(from_cfg, name, batch, link)
    # default agar admin ne message set nahi kiya
    return _resolve("welcome to {batch} batch. Your Class Manager is now active — "
                    "login with your registered mobile at {link}", name, batch or "your", link)


def build_params(name, batch, phone, message=None, *, config=None):
    """5-variable welcome template:
      {{1}} = student ka naam
      {{2}} = intro (welcome message — admin editable; announce me custom message)
      {{3}} = *Login Class Manager: + link
      {{4}} = student ka registered mobile
      {{5}} = note (extra info)"""
    c = config or cfg()
    link = c["link"] or ""
    intro = _resolve(message if message is not None else c["intro"], name, batch, link)
    login = _resolve(c["login"], name, batch, link)
    note = _resolve(c["note"], name, batch, link)
    ph = _phone_intl(phone, plus=True) or str(phone or "").strip()
    return [str(name or "Student"), intro, login, ph, note]


def build_message(name, batch, phone, template=None, message=None, *, config=None):
    """Preview text — jaisa template render hoga (5 variables)."""
    p = build_params(name, batch, phone, message=message, config=config)
    return ("Hi " + p[0] + ",\n\n" + p[1] + "\n\n" + p[2]
            + "\n\nYour registered mobile number: " + p[3]
            + "\n\n" + p[4])


# ---- the send -------------------------------------------------------------
def _post(url, headers, payload, timeout=15):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
        return r.status, body


def _send_raw(phone, template, params, username=None, button_otp=None, *, config=None, welcome=False):
    """Ek number pe template message bhejo. -> (ok, detail).
    button_otp diya ho (OTP/copy-code button wale auth template) to Combirds ke
    'buttons' array format me wo value bhi bhejte hain — warna Meta delivery fail kar deta hai."""
    c = config or cfg()
    if not (c["api_url"] and c["api_key"] and template):
        return False, "WhatsApp not configured (api_url / api_key / template missing)"
    fmt = c["format"]
    p10 = _phone_intl(phone, plus=False)
    if not p10:
        return False, "Invalid phone"
    # userName = contact ka naam (OTP/param NAHI). Fallback: pehla param, phir "Student".
    uname = (str(username).strip() if username else "") or (str(params[0]) if params else "") or "Student"

    if fmt == "meta":
        # Meta Cloud API / most BSP passthrough style
        headers = {"Authorization": "Bearer " + c["api_key"]}
        payload = {
            "messaging_product": "whatsapp",
            "to": p10,
            "type": "template",
            "template": {
                "name": template,
                "language": {"code": c["lang"] or "en"},
                "components": [{
                    "type": "body",
                    "parameters": [{"type": "text", "text": str(x)} for x in (params or [])],
                }],
            },
        }
    else:
        # "campaign" style (AiSensy / Interakt / many Indian BSPs incl. Combirds)
        headers = {}
        payload = {
            "apiKey": c["api_key"],
            "campaignName": template,
            "destination": p10,
            "userName": uname,
            "templateParams": [str(x) for x in (params or [])],
        }
        # Authentication / copy-code button wale template (e.g. OTP) ke liye Combirds ka
        # 'buttons' array — OTP button param yahan jaata hai. Bina iske Meta delivery FAIL karta hai.
        if button_otp is not None and str(button_otp) != "":
            payload["buttons"] = [{
                "type": "button",
                "sub_type": "url",
                "index": 0,
                "parameters": [{"type": "text", "text": str(button_otp)}],
            }]
        if c["sender"]:
            payload["source"] = c["sender"]

    try:
        status, body = _post(c["api_url"], headers, payload)
        ok = (200 <= status < 300)
        # kuch BSP 200 ke saath body me success:false bhejte hain
        low = (body or "").lower()
        if ok and ('"success":false' in low.replace(" ", "") or '"status":"error"' in low.replace(" ", "")):
            ok = False
        if welcome and ok and _welcome_rejected(body):
            ok = False
        return ok, f"HTTP {status}: {body[:280]}"
    except urllib.error.HTTPError as e:
        try:
            eb = e.read().decode("utf-8", "replace")
        except Exception:
            eb = ""
        return False, f"HTTP {e.code}: {eb[:280]}"
    except Exception as e:
        return False, f"Send failed: {str(e)[:200]}"


def otp_template():
    """OTP/forgot-password ka campaign/template naam \u2014 portal setting (wa_otp) > env (WA_OTP) > 'otp1'."""
    return _val("wa_otp") or "otp1"


def send(phone, text=None, name="", batch="", template=None, params=None, button_otp=None, *, config=None):
    """admin_routes yahi call karta hai (welcome). template/params na ho to welcome.
    button_otp -> OTP/copy-code button wale auth template ke liye button value."""
    c = config or cfg()
    welcome = template is None and params is None and button_otp is None
    if welcome:
        phone = welcome_number(phone)
        if not phone:
            return False, "Invalid phone"
    tmpl = template or c["campaign"]
    prm = params if params is not None else build_params(name, batch, phone, config=c)
    return _send_raw(phone, tmpl, prm, username=(name or ""), button_otp=button_otp, config=c, welcome=welcome)


def send_announce(phone, name, message, *, config=None):
    """Announcement (Template 2) — {{1}}=name, {{2}}=custom message."""
    c = config or cfg()
    tmpl = c["announce"] or c["campaign"]
    return _send_raw(phone, tmpl, build_params(name, None, phone, message=message, config=c), config=c)
