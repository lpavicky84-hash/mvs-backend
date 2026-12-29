"""Cloudflare R2 storage helper (S3-compatible).

Env vars (Railway):
  R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET, R2_PUBLIC_URL

Usage:
  import r2_storage as R2
  if R2.is_configured():
      url = R2.upload_bytes("photos/teacher/5.jpg", data, "image/jpeg")
"""
import os
import logging
import threading
import time

_STATE = {"client": None}
_fallback_lock = threading.Lock()
_fallbacks = {}
_logger = logging.getLogger("mvs.storage")


def _record_fallback(source, reason, size):
    """Only record fixed categories and lengths, never object names, URLs or payloads."""
    now = time.monotonic()
    with _fallback_lock:
        stat = _fallbacks.setdefault((source, reason), {"calls": 0, "encoded_bytes": 0, "last": None})
        stat["calls"] += 1
        stat["encoded_bytes"] += size
        if stat["last"] is not None and now - stat["last"] < 300:
            return
        stat["last"] = now
        count = stat["calls"]
    _logger.warning("R2 fallback source=%s reason=%s encoded_bytes=%d calls_since_start=%d",
                    source, reason, size, count)


def fallback_stats():
    """Process counters, not confirmed writes. Callers can discard or retry a fallback."""
    with _fallback_lock:
        return [{"source": source, "reason": reason, "calls": stat["calls"],
                 "encoded_bytes": stat["encoded_bytes"]}
                for (source, reason), stat in sorted(_fallbacks.items())]


def decode_image_upload(value, limit):
    """Validate a bounded browser data URI or base64 image. Never follow a URL."""
    import base64
    import io
    from fastapi import HTTPException
    from PIL import Image
    invalid = "Use a valid JPEG, PNG, WebP or GIF image."
    if not isinstance(value, str):
        raise HTTPException(400, invalid)
    if len(value) > 4*((limit+2)//3)+128:
        raise HTTPException(413, "Image exceeds the upload limit.")
    try:
        text = value.strip()
        if text.startswith("data:"):
            hdr, _, text = text.partition(",")
            if not hdr.lower().endswith(";base64"):
                raise ValueError()
        data = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
        if len(data) > limit:
            raise HTTPException(413, "Image exceeds the upload limit.")
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF")) as img:
            if img.width * img.height > 25_000_000:
                raise HTTPException(413, "Please use a smaller image.")
            ext = "jpg" if img.format == "JPEG" else img.format.lower()
            mime = Image.MIME[img.format]
            img.verify()
        return data, mime, ext
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, invalid) from None


def _cfg():
    return {
        "account_id": (os.getenv("R2_ACCOUNT_ID") or "").strip(),
        "access_key": (os.getenv("R2_ACCESS_KEY_ID") or "").strip(),
        "secret_key": (os.getenv("R2_SECRET_ACCESS_KEY") or "").strip(),
        "bucket":     (os.getenv("R2_BUCKET") or "").strip(),
        "public_url": (os.getenv("R2_PUBLIC_URL") or "").strip().rstrip("/"),
    }


def is_configured():
    c = _cfg()
    return bool(c["account_id"] and c["access_key"] and c["secret_key"] and c["bucket"])


def _client():
    """Lazy boto3 client (import inside so app boots even if boto3 missing)."""
    if _STATE["client"] is not None:
        return _STATE["client"]
    if not is_configured():
        return None
    c = _cfg()
    import boto3
    from botocore.config import Config
    endpoint = "https://%s.r2.cloudflarestorage.com" % c["account_id"]
    _STATE["client"] = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=c["access_key"],
        aws_secret_access_key=c["secret_key"],
        config=Config(signature_version="s3v4", region_name="auto",
                      connect_timeout=8, read_timeout=30,
                      retries={"max_attempts": 3, "mode": "standard"}),
    )
    return _STATE["client"]


def public_url(key):
    c = _cfg()
    return "%s/%s" % (c["public_url"], str(key).lstrip("/"))


def _extract_key(v):
    """R2 object key from a stored value (R2 URL / bare key). None if it's NOT an R2
    object (base64, Google-Drive link, unknown host) -> caller must not rewrite it."""
    if not v:
        return None
    s = str(v).strip()
    c = _cfg()
    base = (c.get("public_url") or "")
    if s.startswith("http"):
        from urllib.parse import urlparse
        p = urlparse(s)
        host = (p.netloc or "").lower()
        pub_host = (urlparse(base).netloc or "").lower() if base else ""
        is_r2 = ("r2.dev" in host) or ("r2.cloudflarestorage.com" in host) or (pub_host and host == pub_host)
        if not is_r2:
            return None  # e.g. Google Drive / external link -> leave as-is
        path = (p.path or "").lstrip("/")
        bkt = str(c.get("bucket") or "")
        if "cloudflarestorage.com" in host and bkt and path.startswith(bkt + "/"):
            path = path[len(bkt) + 1:]
        return path or None
    # bare R2 key heuristic (NOT base64): short, clean path, with an extension
    import re as _re
    if len(s) < 400 and "/" in s and "." in s.rsplit("/", 1)[-1] \
            and _re.match(r'^[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-.]+)+$', s):
        return s.lstrip("/")
    return None


def to_custom_domain(v):
    """Kisi bhi R2 URL/key ko custom-domain (R2_PUBLIC_URL, e.g. mvsdatabase.com) par
    rewrite karo. Non-R2 (Drive/base64) ko waisa hi chhodo -> kuch tootega nahi."""
    base = (_cfg().get("public_url") or "").rstrip("/")
    if not base or not v:
        return v
    key = _extract_key(v)
    return "%s/%s" % (base, key) if key else v


def serve_url(v):
    """Custom-domain public URL for a stored value, or None if it's base64/unknown
    (in that case the server must proxy the bytes). R2 objects -> CDN URL."""
    base = (_cfg().get("public_url") or "").rstrip("/")
    if not base:
        return None
    key = _extract_key(v)
    return "%s/%s" % (base, key) if key else None


def _direct_media_on():
    """Opt-in: media ko server se proxy karne ke bajaye CDN (custom domain) par 302
    redirect karo -> server load ~0, sab kuch mvsdatabase.com se. Default OFF (safe).
    R2 bucket par GET ke liye CORS policy add karne ke baad hi ON karein."""
    return (os.getenv("R2_DIRECT_MEDIA") or "").strip().lower() in ("1", "true", "yes", "on")


def signed_dpp_download(value):
    """Short-lived GET for an already authorized, stored DPP PDF only."""
    import re
    from urllib.parse import urlsplit
    if (not _direct_media_on() or not is_configured() or not isinstance(value, str)
            or len(value) > 600 or (os.getenv("R2_PROXY_FORCE") or "").strip().lower() in ("1", "true", "yes", "on")):
        return None
    cfg = _cfg()
    base = cfg["public_url"]
    key = value[len(base)+1:] if base and value.startswith(base + "/") else value
    if not re.fullmatch(r"dpp-pdf/[0-9a-fA-F]{16,32}[.]pdf", key, re.I):
        return None
    try:
        url = _client().generate_presigned_url("get_object",
            Params={"Bucket": cfg["bucket"], "Key": key}, ExpiresIn=90)
        target = urlsplit(url)
        if target.scheme == "https" and target.hostname == cfg["account_id"].lower() + ".r2.cloudflarestorage.com":
            return url
    except Exception:
        pass
    return None


def _redirect_to(url):
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url=url, status_code=302,
                            headers={"Cache-Control": "public, max-age=86400"})


def upload_bytes(key, data, content_type="application/octet-stream", cache_seconds=31536000):
    """Upload bytes -> return public URL. key e.g. 'photos/teacher/5.jpg'."""
    cli = _client()
    if not cli:
        raise RuntimeError("R2 not configured")
    c = _cfg()
    cli.put_object(
        Bucket=c["bucket"], Key=str(key).lstrip("/"), Body=data,
        ContentType=content_type,
        CacheControl="public, max-age=%d, immutable" % int(cache_seconds),
    )
    return public_url(key)


def delete_key(key):
    cli = _client()
    if not cli:
        return False
    try:
        cli.delete_object(Bucket=_cfg()["bucket"], Key=str(key).lstrip("/"))
        return True
    except Exception:
        return False


def store_photo_value(key, raw, content_type="image/jpeg"):
    """Photo ko R2 par upload karke URL return karo (photo_b64 field me yehi URL
    save hoga). R2 na ho ya fail ho -> base64 string (purana tarika, fallback)."""
    return _store_or_fallback(key, raw, content_type or "image/jpeg", "photo")


def photo_response(value):
    """photo_b64 field ka value -> image response. 'http' se shuru (R2 URL) ho to
    R2 par redirect (free egress), warna base64 decode karke serve."""
    from fastapi import HTTPException
    if not value:
        raise HTTPException(status_code=404, detail="No photo")
    if isinstance(value, str) and value.startswith("http"):
        from fastapi.responses import RedirectResponse
        # R2 URL ho to custom domain (mvsdatabase.com) par serve karo -> purane pub-*.r2.dev
        # links bhi wahi domain se khulenge. Non-R2 (Drive) waisa hi.
        # browser 1 din cache kare — warna har render par 302 dobara hit hota tha (photo flood)
        return RedirectResponse(url=to_custom_domain(value), status_code=302,
                                headers={"Cache-Control": "public, max-age=86400"})
    import base64 as _b64
    from fastapi import Response
    return Response(content=_b64.b64decode(value), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


def new_key(prefix, filename=""):
    """Unique R2 key banao, e.g. 'materials/ab12cd34ef56.pdf'."""
    import uuid
    ext = ""
    if filename and "." in str(filename):
        ext = "." + str(filename).rsplit(".", 1)[-1].lower()[:8]
    return "%s/%s%s" % (str(prefix).strip("/"), uuid.uuid4().hex[:16], ext)


def store_file_value(key, raw, content_type="application/octet-stream"):
    """File R2 par upload -> URL return (DB field me yehi save hoga). R2 na ho/fail
    ho -> base64 string (purana tarika, fallback)."""
    return _store_or_fallback(key, raw, content_type or "application/octet-stream", "file")


def _store_or_fallback(key, raw, content_type, source):
    import base64 as _b64
    reason = "unconfigured"
    if is_configured():
        try:
            return upload_bytes(key, raw, content_type)
        except Exception:
            reason = "upload_failed"
    encoded = _b64.b64encode(raw).decode("ascii")
    _record_fallback(source, reason, len(encoded))
    return encoded


def file_response(value, media_type="application/octet-stream", filename=None, download=True):
    """DB field ka value -> file response. http URL / R2 key / base64 — sabko
    bulletproof resolve karke serve. (Pehle bare key ko base64 samajh ke corrupt kar deta tha.)"""
    from fastapi import HTTPException, Response
    if not value:
        raise HTTPException(status_code=404, detail="Not found")
    # DEFAULT: R2 object ho to server se proxy NA karo -> CDN (custom domain / mvsdatabase.com)
    # par 302 redirect. Cloudflare R2 egress FREE hota hai -> Railway ka egress bill ~0.
    # (serve_url sirf ASAL R2 object par URL deta hai; base64 / Google-Drive link -> None ->
    #  neeche proxy fallback, kuch tootega nahi.) Emergency me R2_PROXY_FORCE=1 se off.
    if (os.getenv("R2_PROXY_FORCE") or "").strip().lower() not in ("1", "true", "yes", "on"):
        _su = serve_url(value)
        if _su:
            return _redirect_to(_su)
    data = _resolve_bytes(value)
    if data is None:
        raise HTTPException(status_code=502, detail="File storage se retrieve nahi ho pa raha.")
    headers = {}
    if filename:
        disp = "attachment" if download else "inline"
        headers["Content-Disposition"] = '%s; filename="%s"' % (disp, filename)
    return Response(content=data, media_type=media_type, headers=headers)


def _fetch_r2_bytes(url):
    """Authenticated S3 GET by key — works even when the bucket is NOT public.
    Extracts the object key from the stored URL and fetches with credentials."""
    try:
        cli = _client()
        if not cli:
            return None
        c = _cfg()
        pub = (c.get("public_url") or "").rstrip("/")
        key = url
        if pub and url.startswith(pub):
            key = url[len(pub):].lstrip("/")
        else:
            from urllib.parse import urlparse
            path = urlparse(url).path.lstrip("/")
            # custom-domain/S3-style URL may include the bucket name as first path segment
            bkt = str(c.get("bucket") or "")
            if bkt and path.startswith(bkt + "/"):
                path = path[len(bkt) + 1:]
            key = path
        if not key:
            return None
        obj = cli.get_object(Bucket=c["bucket"], Key=key)
        return obj["Body"].read()
    except Exception:
        return None


def _looks_like_error(data):
    """R2/S3 access-denied ya HTML error page ko file samajh ke serve na karein."""
    if not data or len(data) < 10:
        return True
    head = data[:400].lstrip()
    low = head[:200].lower()
    if head[:5] == b"<?xml" or head[:6] == b"<Error" or low[:5] == b"<html" or low[:9] == b"<!doctype":
        return True
    if b"AccessDenied" in head or b"<Error>" in head or b"NoSuchKey" in head:
        return True
    return False


def _resolve_bytes(value):
    """Stored value (http URL / R2 KEY / base64) -> raw file bytes. Bulletproof.
    Pehle 'encrypted'/corrupt is wajah se hota tha ki ek bare R2 key (jaise UUID) ko
    base64 samajh ke decode kar deta tha -> garbage PDF. Ab key ho to R2 se seedha fetch."""
    if not value:
        return None
    v = value if isinstance(value, str) else str(value)
    import base64 as _b64

    def _valid(b):
        if not b or len(b) < 8:
            return False
        return (b[:4] == b"%PDF" or b[:3] == b"\xff\xd8\xff" or b[:8].startswith(b"\x89PNG")
                or (b[:4] == b"RIFF" and b"WEBP" in b[:16]) or b[:6] in (b"GIF87a", b"GIF89a")
                or b[:2] == b"PK" or b[:4] == b"\x25\x21\x50\x53")

    # 1) full http(s) URL -> authenticated R2 GET, phir public fetch
    if v.startswith("http"):
        d = _fetch_r2_bytes(v)
        if d and not _looks_like_error(d):
            return d
        try:
            import urllib.request
            req = urllib.request.Request(v, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=25) as r:
                if getattr(r, "status", 200) in (200, 206):
                    d2 = r.read()
                    if d2 and not _looks_like_error(d2):
                        return d2
        except Exception:
            pass
        return None

    # 2) base64? decode aur magic-bytes se validate
    dec = None
    try:
        s = v.split(",")[-1]
        s = "".join(s.split())
        s += "=" * (-len(s) % 4)
        dec = _b64.b64decode(s)
    except Exception:
        dec = None
    if _valid(dec):
        return dec

    # 3) bare R2 KEY / relative path -> authenticated GET
    try:
        cli = _client()
        c = _cfg()
        if cli:
            key = v.strip().lstrip("/")
            pub = (c.get("public_url") or "").rstrip("/")
            if pub and key.startswith(pub.split("://")[-1]):
                key = key.split("/", 1)[-1] if "/" in key else key
            bkt = str(c.get("bucket") or "")
            if bkt and key.startswith(bkt + "/"):
                key = key[len(bkt) + 1:]
            obj = cli.get_object(Bucket=c["bucket"], Key=key)
            d3 = obj["Body"].read()
            if d3 and not _looks_like_error(d3):
                return d3
    except Exception:
        pass

    # 4) last resort: jo bhi base64 decode hua (bhale magic match na kiya)
    return dec


def object_ok(value):
    """Stored value SACH-MUCH readable hai? Submit ke turant baad verify (read-after-write) —
    taaki dud/adhoora upload kabhi store na ho (warna teacher ko baad me 'Could not load' aata).
    R2 URL -> HEAD (authenticated), fail ho to public byte-fetch; base64/inline -> decode-length.
    Best-effort True/False, kabhi exception nahi."""
    if not value:
        return False
    v = str(value)
    if v.startswith("http"):
        key = _extract_key(v)
        if key:
            try:
                cli = _client()
                if cli:
                    h = cli.head_object(Bucket=_cfg()["bucket"], Key=key)
                    if int(h.get("ContentLength", 0) or 0) > 0:
                        return True
            except Exception:
                pass
        try:
            d = _fetch_r2_bytes(v)
            if d and not _looks_like_error(d):
                return True
        except Exception:
            pass
        return False
    try:
        import base64 as _b64
        s = v.split(",")[-1]
        s = "".join(s.split())
        s += "=" * (-len(s) % 4)
        return len(_b64.b64decode(s)) > 8
    except Exception:
        return False


def _sniff_ct(raw):
    """File ke ASAL magic bytes se content-type. Unknown -> None.
    Yahi single source of truth hai taaki galat label kabhi store/serve na ho."""
    if not raw or len(raw) < 4:
        return None
    if raw[:4] == b"%PDF": return "application/pdf"
    if raw[:3] == b"\xff\xd8\xff": return "image/jpeg"
    if raw[:8].startswith(b"\x89PNG"): return "image/png"
    if raw[:4] == b"RIFF" and b"WEBP" in raw[:16]: return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"): return "image/gif"
    if raw[:2] == b"BM": return "image/bmp"
    if raw[:4] in (b"II*\x00", b"MM\x00*"): return "image/tiff"
    if raw[4:8] == b"ftyp": return "video/mp4"           # iOS .mov/.mp4 container
    if raw[:4] == b"\x1a\x45\xdf\xa3": return "video/webm"
    if raw[:4] == b"OggS": return "audio/ogg"
    if raw[:3] == b"ID3" or raw[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"): return "audio/mpeg"
    return None


def proxy_response(value, media_type="application/octet-stream", filename=None, download=True, sniff=False, force_proxy=False):
    """Inline viewer / same-origin ke liye: R2 URL ho to server-side fetch karke bytes
    STREAM karo (cross-origin fetch/CORS ki dikkat nahi aayegi, aur URL pe b64decode crash
    bhi nahi). Base64 ho to decode. R2 se authenticated fetch pehle (bucket public na ho tab
    bhi), phir public URL. Corrupt/error bytes kabhi serve nahi hote.
    sniff=True -> content-type file ke ASAL magic bytes se pakdo."""
    from fastapi import HTTPException, Response
    if not value:
        raise HTTPException(status_code=404, detail="Not found")
    # DEFAULT: R2 object -> CDN par 302 redirect (free egress), server se proxy nahi.
    # base64 / non-R2 -> serve_url None -> neeche proxy fallback. Emergency: R2_PROXY_FORCE=1.
    # force_proxy=True -> redirect SKIP: hamesha bytes stream + sniff. (Answer-sheet jaisi
    # files jinka stored ContentType galat ho sakta hai -> CDN galat type bhejta -> browser
    # ko "corrupt" lagti. Proxy+sniff se content-type HAMESHA asal bytes se set hota hai.)
    if not force_proxy and (os.getenv("R2_PROXY_FORCE") or "").strip().lower() not in ("1", "true", "yes", "on"):
        _su = serve_url(value)
        if _su:
            return _redirect_to(_su)
    data = _resolve_bytes(value)
    if data is None:
        raise HTTPException(status_code=502,
                            detail="File storage se abhi retrieve nahi ho pa raha (R2 read permission ya bucket check karein).")
    # magic bytes se ASAL type pakdo (galat label theek karne ke liye)
    if sniff and data:
        if data[:4] == b"%PDF": media_type = "application/pdf"
        elif data[:3] == b"\xff\xd8\xff": media_type = "image/jpeg"
        elif data[:8].startswith(b"\x89PNG"): media_type = "image/png"
        elif data[:4] == b"RIFF" and b"WEBP" in data[:16]: media_type = "image/webp"
        elif data[:6] in (b"GIF87a", b"GIF89a"): media_type = "image/gif"
        # ---- audio (voice notes): iOS mp4/aac vs webm/ogg/mp3 auto-detect ----
        elif data[4:8] == b"ftyp": media_type = "audio/mp4"
        elif data[:4] == b"\x1a\x45\xdf\xa3": media_type = "audio/webm"
        elif data[:4] == b"OggS": media_type = "audio/ogg"
        elif data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"): media_type = "audio/mpeg"
    headers = {}
    if filename:
        _tail = filename.rsplit("/", 1)[-1]
        if "." not in _tail:
            _ext = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png",
                    "image/webp": "webp", "image/gif": "gif", "audio/mp4": "m4a",
                    "audio/webm": "webm", "audio/ogg": "ogg", "audio/mpeg": "mp3"}.get(media_type)
            if _ext:
                filename = filename + "." + _ext
        disp = "attachment" if download else "inline"
        headers["Content-Disposition"] = '%s; filename="%s"' % (disp, filename)
    return Response(content=data, media_type=media_type, headers=headers)


def normalize(value, prefix, content_type="application/octet-stream"):
    """Store-time helper: base64/dataURL -> R2 par upload -> URL return.
    Agar pehle se http URL hai -> waise hi. None/empty -> waise hi.
    R2 na ho ya fail -> base64 waise ka waisa (data loss nahi)."""
    if not value or not isinstance(value, str):
        return value
    if value.startswith("http"):
        return value
    if not is_configured():
        _record_fallback("normalize", "unconfigured", len(value))
        return value
    try:
        import base64 as _b64
        s = value.split(",")[-1]
        s = "".join(s.split())          # whitespace/newlines hatao
        s += "=" * (-len(s) % 4)        # padding theek karo (warna decode toot/kharab)
        raw = _b64.b64decode(s)
    except Exception:
        return value
    if not raw or len(raw) < 8:
        return value
    ct = (content_type or "").lower()
    # image/pdf ke liye magic bytes check — decode galat nikla to base64 hi rehne do (corrupt na ho)
    if ("image" in ct or "pdf" in ct or "jpeg" in ct or "png" in ct):
        _head = raw[:1024]
        _ok = (raw[:3] == b"\xff\xd8\xff" or raw[:8].startswith(b"\x89PNG") or b"%PDF" in _head
               or raw[:4] == b"RIFF" or raw[:6] in (b"GIF87a", b"GIF89a") or raw[:2] == b"BM"
               or raw[:4] in (b"II*\x00", b"MM\x00*") or b"ftyp" in raw[:40])
        if not _ok and len(raw) < 300:
            return value
    # BULLETPROOF: file ke ASAL magic bytes ko caller ke content_type se zyada trust karo.
    # (Root cause: answer-sheet PDF ko bhi "image/jpeg" bol ke bheja jaata tha -> R2 par
    #  galat ContentType + .jpg key -> CDN se serve hone par browser PDF ko image samajhta
    #  -> "corrupt / open nahi hoti". Ab stored type HAMESHA sahi hoga.)
    eff_ct = _sniff_ct(raw) or (content_type or "application/octet-stream")
    ct = eff_ct.lower()
    ext = ".bin"
    if "pdf" in ct: ext = ".pdf"
    elif "png" in ct: ext = ".png"
    elif "webp" in ct: ext = ".webp"
    elif "gif" in ct: ext = ".gif"
    elif "tiff" in ct: ext = ".tiff"
    elif "bmp" in ct: ext = ".bmp"
    elif "webm" in ct: ext = ".webm"
    elif "ogg" in ct: ext = ".ogg"
    elif ("mp4" in ct) or ("m4a" in ct) or ("aac" in ct) or ("quicktime" in ct): ext = ".mp4"
    elif "mp3" in ct or "mpeg" in ct: ext = ".mp3"
    elif "jpeg" in ct or "jpg" in ct or "image" in ct: ext = ".jpg"
    try:
        return upload_bytes(new_key(prefix, "f" + ext), raw, eff_ct)
    except Exception:
        _record_fallback("normalize", "upload_failed", len(value))
        return value


def r2_selftest():
    """R2 upload + read (authenticated + public) test — diagnose karta hai ki
    downloads kyun fail ho rahe (e.g. token write-only, bucket private)."""
    out = {"configured": is_configured(), "upload": False, "auth_read": False,
           "public_read": False, "public_url_set": bool((_cfg() or {}).get("public_url")),
           "detail": ""}
    if not is_configured():
        out["detail"] = "R2 env vars not fully set."
        return out
    import time as _t
    key = "healthcheck/selftest-%d.txt" % int(_t.time())
    payload = b"mvs-r2-selftest"
    try:
        url = upload_bytes(key, payload, "text/plain", cache_seconds=60)
        out["upload"] = True
    except Exception as e:
        out["detail"] = "upload failed: %s" % (str(e)[:200])
        return out
    try:
        d = _fetch_r2_bytes(url)
        out["auth_read"] = bool(d == payload)
        if not out["auth_read"]:
            out["detail"] += " auth_read mismatch/none;"
    except Exception as e:
        out["detail"] += " auth_read error: %s;" % (str(e)[:120])
    try:
        import urllib.request
        with urllib.request.urlopen(urllib.request.Request(url), timeout=12) as r:
            out["public_read"] = (r.read() == payload)
    except Exception as e:
        out["detail"] += " public_read error: %s;" % (str(e)[:120])
    try:
        delete_key(key)
    except Exception:
        pass
    return out


def _cors_origins():
    """CORS ke liye allowed origins. Default '*' (files already public-readable hain, GET safe).
    Chaho to R2_CORS_ORIGINS env me comma-separated domains do (e.g. app ka domain)."""
    raw = (os.getenv("R2_CORS_ORIGINS") or "*").strip()
    if raw in ("", "*"):
        return ["*"]
    return [o.strip() for o in raw.split(",") if o.strip()] or ["*"]


def ensure_cors():
    """Bucket par CORS policy set karo taaki browser ka fetch() CDN (cross-origin) se bhi PDF/image
    padh sake. Idempotent + best-effort — kabhi app ko na roke. Deploy par apne-aap chalta hai,
    isliye Cloudflare dashboard chhune ki zaroorat NAHI. (force_proxy wala server-proxy to waise bhi
    chalta hi rahega; ye uske upar CDN-direct path ko bhi unlock karta hai.)"""
    out = {"configured": is_configured(), "applied": False, "detail": ""}
    cli = _client()
    if not cli:
        out["detail"] = "R2 not configured"
        return out
    rules = [{
        "AllowedMethods": ["GET", "HEAD"],
        "AllowedOrigins": _cors_origins(),
        "AllowedHeaders": ["*"],
        "ExposeHeaders": ["Content-Length", "Content-Type", "Content-Disposition",
                          "ETag", "Accept-Ranges", "Content-Range"],
        "MaxAgeSeconds": 86400,
    }]
    try:
        cli.put_bucket_cors(Bucket=_cfg()["bucket"],
                            CORSConfiguration={"CORSRules": rules})
        out["applied"] = True
        out["origins"] = _cors_origins()
    except Exception as e:
        out["detail"] = str(e)[:300]
    return out


def get_cors():
    """Abhi bucket par set CORS rules padho (verify ke liye)."""
    cli = _client()
    if not cli:
        return {"configured": False, "rules": []}
    try:
        r = cli.get_bucket_cors(Bucket=_cfg()["bucket"])
        return {"configured": True, "rules": r.get("CORSRules", [])}
    except Exception as e:
        # NoSuchCORSConfiguration = abhi tak set nahi hua
        return {"configured": True, "rules": [], "detail": str(e)[:200]}
