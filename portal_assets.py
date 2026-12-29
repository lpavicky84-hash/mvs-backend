"""Public portal shell and brand assets only. Never cache API data here."""
import hashlib
import io
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=48)
def public_tag(data):
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return 'W/"' + hashlib.sha256(raw).hexdigest()[:20] + '"'


def unchanged(request, tag):
    """GET validators use weak comparison, including when a proxy rewrites W/."""
    target = tag.removeprefix("W/")
    return any(item.strip().removeprefix("W/") in (target, "*")
               for item in request.headers.get("if-none-match", "").split(","))


def accepts(header, encoding):
    for item in header.lower().split(","):
        name, *params = item.strip().split(";")
        if name.strip() != encoding:
            continue
        for param in params:
            key, _, value = param.partition("=")
            if key.strip() == "q":
                try:
                    return 0 < float(value) <= 1
                except ValueError:
                    return False
        return True
    return False


def brand_response(request, data, mime="image/png"):
    from starlette.responses import Response
    tag = public_tag(data)
    headers = {"Cache-Control": "public, max-age=86400", "ETag": tag}
    if unchanged(request, tag):
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=mime, headers=headers)


@lru_cache(maxsize=4)
def smaller_icon(data, side):
    """A small web/notification rendition. Keep original artwork for PDF and install."""
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(data)) as src:
        img = ImageOps.exif_transpose(src).convert("RGBA")
        img.thumbnail((side, side), Image.Resampling.LANCZOS)
        if img.getextrema()[3][0] == 255:
            img = img.convert("RGB")
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()


@lru_cache(maxsize=1)
def web_logo(path, mtime_ns, ctime_ns, size):
    """Bound the display size and avoid expanding an already compact JPEG."""
    raw = Path(path).read_bytes()
    try:
        png = smaller_icon(raw, 192)
        if len(png) < len(raw):
            return png, "image/png"
    except (ImportError, OSError, ValueError):
        pass
    return raw, "image/jpeg" if raw.startswith(b"\xff\xd8") else "image/png"


def _packed_path(path, version):
    return Path(path).with_name(".mvs_app-" + version + ".br")


@lru_cache(maxsize=1)
def packed_js(path, version):
    """A missing, stale or truncated build asset falls back to the gzip route."""
    try:
        blob = _packed_path(path, version).read_bytes()
        digest, data = blob[:32], blob[32:]
        if data and digest == hashlib.sha256(data).digest():
            return data
    except OSError:
        pass
    return None


def build_static_js():
    """Compress only during image build. No compression subprocess in web requests."""
    import subprocess
    path = Path(__file__).with_name("mvs_app.js")
    raw = path.read_bytes()
    version = hashlib.sha256(raw).hexdigest()[:20]
    packed = subprocess.run(["brotli", "-q", "9", "-c"], input=raw, check=True,
                            stdout=subprocess.PIPE, timeout=90).stdout
    check = subprocess.run(["brotli", "-d", "-c"], input=packed, check=True,
                           stdout=subprocess.PIPE, timeout=25).stdout
    if not packed or check != raw:
        raise ValueError("Portal JS did not round-trip")
    _packed_path(path, version).write_bytes(hashlib.sha256(packed).digest() + packed)
    print(f"Portal JS compressed from {len(raw)} to {len(packed)} bytes")


if __name__ == "__main__":
    build_static_js()
