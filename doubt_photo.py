"""Minimise a scoped learner photo for the existing academic vision service."""
import base64
import io
import re
import threading
from functools import lru_cache

_LIMIT = 20 * 1024 * 1024
_MAX_PIXELS = 25_000_000
_decode_slots = threading.BoundedSemaphore(2)
_VALID_KEY = re.compile(r"(?:doubt-img|doubt-resp|exam-q)/[a-fA-F0-9]{16,32}(?:\.[a-zA-Z0-9]{1,8})?")
_PRIVATE = re.compile(
    r"\b(?:aadha+a?r|aadhar|receipt|invoice|payment|upi|password|otp|passcode|admit card|hall ticket|"
    r"roll (?:no|number)|identity|id card|marksheet|registration|bank account|enrol(?:l)?ment|personal details)\b"
    r"|आधार|रसीद|भुगतान|पासवर्ड|प्रवेश पत्र|पहचान पत्र|\[private\]", re.I)


def eligible(context, text):
    """Nonacademic and sensitive documents must stay out of the image path."""
    title = " ".join([context["subject"], context["topic"]])
    if _PRIVATE.search(title + " " + context["question"] + " " + text):
        return False
    return not re.search(r"\b(?:feedback|review video|complaint|admissions?|fees?|technical support)\b",
                         title, re.I)


def image_type(mime):
    t = (mime or "").split(";", 1)[0].strip().lower()
    return t in ("", "application/octet-stream", "image/jpeg", "image/jpg", "image/webp", "image/png")


@lru_cache(maxsize=1)
def _reader():
    # The normal download client has long retry windows. Do not occupy the
    # interactive request queue for the duration of those retries.
    import boto3
    from botocore.config import Config
    import r2_storage
    c = r2_storage._cfg()
    return boto3.client("s3", endpoint_url="https://%s.r2.cloudflarestorage.com" % c["account_id"],
                        aws_access_key_id=c["access_key"], aws_secret_access_key=c["secret_key"],
                        region_name="auto", config=Config(signature_version="s3v4", connect_timeout=2,
                            read_timeout=3, retries={"total_max_attempts": 1}))


def _bytes(value, follow):
    # Only read the exact object of this doubt from the school's bucket.
    # Never request a URL from a question, redirect, or user-supplied attachment.
    import r2_storage
    if not isinstance(value, str) or not value or len(value) > 4*((_LIMIT+2)//3)+128:
        return
    if value.startswith(("https://", "http://", "doubt-")):
        c = r2_storage._cfg()
        base = c["public_url"]
        if base and value.startswith(base + "/"):
            key = value[len(base)+1:]
        else:
            key = value
        if not (_VALID_KEY.fullmatch(key) and key.startswith("doubt-resp/" if follow else ("doubt-img/", "exam-q/"))
                and r2_storage.is_configured()):
            return
        stream = _reader().get_object(Bucket=c["bucket"], Key=key, Range="bytes=0-%d" % _LIMIT)["Body"]
        try:
            return stream.read(_LIMIT+1)
        finally:
            stream.close()
    if value.startswith("data:"):
        header, _, value = value.partition(",")
        if not re.fullmatch(r"data:image/(?:jpeg|jpg|png|webp);base64", header, re.I):
            return
    return base64.b64decode(value + "=" * (-len(value) % 4), validate=True)


def prepare(value, follow=False):
    """Decode only bounded, still photos. Re-encode in memory without metadata."""
    from PIL import Image, ImageOps
    if not _decode_slots.acquire(blocking=False):
        return None
    try:
        raw = _bytes(value, follow)
        if not raw or len(raw) > _LIMIT:
            return None
        with Image.open(io.BytesIO(raw), formats=("JPEG", "WEBP", "PNG")) as src:
            if src.width*src.height > _MAX_PIXELS or min(src.size) < 32 or getattr(src, "is_animated", False):
                return None
            # The portal stacks up to eight photos into a single vertical
            # sheet. Keep the handwriting legible instead of shrinking the
            # whole strip to the height of one page.
            stacked = src.height > 2.15 * src.width
            src.thumbnail((1280, 8200) if stacked else (2304, 2304), Image.Resampling.LANCZOS)
            frame = ImageOps.exif_transpose(src)
            if "A" in frame.getbands() or "transparency" in frame.info:
                layer = frame.convert("RGBA")
                frame = Image.new("RGB", layer.size, "white")
                frame.paste(layer, mask=layer.getchannel("A"))
            else:
                frame = frame.convert("RGB")
            frame.info.clear()
            parts = []
            top = total = 0
            while top < frame.height:
                end = min(frame.height, top + 2304)
                tile = frame if not top and end == frame.height else frame.crop((0, top, frame.width, end))
                out = io.BytesIO()
                tile.save(out, format="JPEG", quality=88)
                total += out.tell()
                if total > 7 * 1024 * 1024:
                    return None
                parts.append(base64.b64encode(out.getbuffer()).decode("ascii"))
                if end == frame.height:
                    break
                top = end - 120
            return parts[0] if len(parts) == 1 else parts
    finally:
        _decode_slots.release()
