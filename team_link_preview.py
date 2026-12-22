"""Best-effort public chat previews. Run only in the bounded preview pool."""
import base64
from contextlib import suppress
from functools import lru_cache
from html.parser import HTMLParser
from http.client import HTTPResponse
from io import BytesIO
from ipaddress import ip_address, ip_network
import json
import re
import socket
import ssl
from threading import Timer
from time import monotonic
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

from PIL import Image, ImageOps


_IMAGES = {"image/jpeg", "image/jpg", "image/webp", "image/png", "image/gif"}
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_SENSITIVE = re.compile(
    r"(?:^|[&;])(?:[\w.-]*(?:token|passw|signature|secret|session|credential|auth|api[-_]?key)[\w.-]*|"
    r"code|jwt|sig|key|otp|email|phone|pin|x-amz-[\w.-]+)(?:=|&|;|$)", re.I)
_V6_PUBLIC = ip_network("2000::/3")
_MAX_PIXELS = 6_000_000


def _target(url):
    if len(url) > 4096 or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError
    p = urlsplit(url)
    port = {"http": 80, "https": 443}[p.scheme]
    if p.username is not None or p.port not in (None, port) or _SENSITIVE.search(unquote(p.query)):
        raise ValueError
    host = (p.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
    if (len(host) > 253 or not re.fullmatch(rf"(?:{_LABEL}\.)+(?=[a-z]){_LABEL}", host)
            or host.rsplit(".", 1)[1] in {"internal", "lan", "local", "localhost", "home", "arpa",
                                        "invalid", "onion", "test", "private", "corp"}):
        raise ValueError
    if re.search(r"/(?:reset[-_]?password|password[-_]?reset|unsubscribe|login|logout|activate|verify|"
                 r"confirm|magic[-_]?link|verify[-_]?email)(?:/|$)",
                 unquote(p.path), re.I):
        raise ValueError
    path = quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if p.query:
        path += "?" + quote(p.query, safe="/%:@!$&'()*+,;=-._~?")
    return host, port, path


def _resolve(host, port):
    # Check the entire answer set, then connect directly to this numeric address.
    # Never pass the original name to another resolver during the connection.
    answers = socket.getaddrinfo(host + ".", port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    for _, _, _, _, addr in answers:
        ip = ip_address(addr[0])
        if (not ip.is_global or ip.is_reserved or ip.is_multicast or str(ip) == "168.63.129.16"
                or (ip.version == 6 and (ip not in _V6_PUBLIC or ip.sixtofour or ip.teredo))):
            raise ValueError
    first = min(answers, key=lambda a: a[0] != socket.AF_INET)
    return first[0], first[4]


@lru_cache(maxsize=1)
def _tls():
    return ssl.create_default_context()


def _remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return min(left, 2.5)


def _stop(sock):
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _fetch(url, deadline, kind="page"):
    accepted = {"page": _IMAGES | {"text/html", "application/xhtml+xml"},
                "image": _IMAGES, "json": {"application/json", "text/json"}}[kind]
    for _ in range(3):
        _remaining(deadline)
        host, port, path = _target(url)
        family, address = _resolve(host, port)
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(_remaining(deadline))
            raw.connect(address)
            raw.settimeout(_remaining(deadline))
            # Verify the certificate against the original host, including SNI.
            sock = _tls().wrap_socket(raw, server_hostname=host) if port == 443 else raw
            with sock:
                # Socket timeouts alone do not stop a slow sequence of tiny reads.
                timer = Timer(_remaining(deadline), _stop, args=(sock,))
                timer.start()
                try:
                    sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
                                  "User-Agent: ExamTutor-LinkPreview/1.0\r\n"
                                  "Accept-Encoding: identity\r\nConnection: close\r\n\r\n").encode("ascii"))
                    with HTTPResponse(sock) as r:
                        r.begin()
                        if r.status in (301, 302, 303, 307, 308):
                            target = urljoin(url, r.headers["Location"] or "")
                            if target == url or (port == 443 and urlsplit(target).scheme != "https"):
                                raise ValueError
                            url = target
                            continue
                        mime = r.headers.get_content_type()
                        if (r.status != 200 or mime not in accepted or
                                r.headers.get("Content-Encoding", "identity").lower() != "identity"):
                            raise ValueError
                        limit = 1_500_000 if mime in _IMAGES else 256_000
                        if mime in _IMAGES and (r.length or 0) > limit:
                            raise ValueError
                        data = r.read(limit + 1)
                        if len(data) > limit and mime in _IMAGES:
                            raise ValueError
                        return url, mime, data[:limit]
                finally:
                    timer.cancel()
    raise ValueError


class _Metadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = {}
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag == "meta":
            fields = dict(attrs)
            key = (fields.get("property") or fields.get("name") or "").lower()
            value = (fields.get("content") or "").strip()
            if value and key.startswith(("og:", "twitter:")):
                self.tags.setdefault(key, value)

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title and data.strip():
            self.tags.setdefault("title", data.strip())


def _thumbnail(data):
    # Older Pillow builds allocate a WebP canvas before exposing the dimensions.
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        tag = data[12:16]
        if tag == b"VP8X":
            w, h = [1 + int.from_bytes(data[n:n+3], "little") for n in (24, 27)]
        elif tag == b"VP8L":
            v = int.from_bytes(data[21:25], "little")
            w, h = 1 + (v & 16383), 1 + ((v >> 14) & 16383)
        elif tag == b"VP8 ":
            w, h = [int.from_bytes(data[n:n+2], "little") & 16383 for n in (26, 28)]
        else:
            raise ValueError
        if not 0 < w * h <= _MAX_PIXELS:
            raise ValueError
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF")) as im:
        if im.width * im.height > _MAX_PIXELS or max(im.size) > 8192:
            raise ValueError
        im.thumbnail((520, 520))
        thumb = ImageOps.exif_transpose(im).convert("RGB")
        # Re-encode a single frame. Do not forward any original file or metadata.
        thumb.info.clear()
        for width in (520, 300):
            thumb.thumbnail((width, width))
            out = BytesIO()
            thumb.save(out, "JPEG", quality=76)
            if out.tell() <= 72_000:
                return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")
    return ""


def _youtube(host, p):
    if host in ("youtu.be", "www.youtu.be"):
        vid = p.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
                  "youtube-nocookie.com", "www.youtube-nocookie.com"):
        if p.path == "/watch":
            vid = parse_qs(p.query).get("v", [""])[0]
        else:
            m = re.match(r"/(?:shorts|embed|live|v)/([^/]+)", p.path)
            vid = m[1] if m else ""
    else:
        return ""
    return vid if re.fullmatch("[A-Za-z0-9_-]{11}", vid) else ""


def preview(url: str) -> dict:
    """Fetch public metadata, retaining a useful title if just the image fails."""
    deadline = monotonic() + 4.0
    title, image, video = "", "", False
    try:
        host, _, _ = _target(url)
        p = urlsplit(url)
        vid = _youtube(host, p)
        if vid:
            video = True
            api = "https://www.youtube.com/oembed?format=json&url=" + quote(
                "https://www.youtube.com/watch?v=" + vid, safe="")
            title = json.loads(_fetch(api, deadline, "json")[2]).get("title", "")
        else:
            if host in ("www.instagram.com", "instagram.com", "m.instagram.com"):
                post = re.fullmatch(r"/(reel|p|tv)/([\w-]+)/?", p.path)
                if post:
                    url = f"https://www.instagram.com/{post[1]}/{post[2]}/"
                    video = post[1] in ("reel", "tv")
            page, mime, data = _fetch(url, deadline)
            if mime not in _IMAGES:
                parser = _Metadata()
                parser.feed(data.decode("utf-8", "replace"))
                tags = parser.tags
                title = tags.get("og:title") or tags.get("twitter:title") or tags.get("title")
                video = video or tags.get("og:type", "").startswith("video") or bool(tags.get("og:video"))
                src = (tags.get("og:image:secure_url") or tags.get("og:image") or
                       tags.get("og:image:url") or tags.get("twitter:image") or tags.get("twitter:image:src"))
                data = _fetch(urljoin(page, src), deadline, "image")[2] if src else b""
            if data and monotonic() < deadline:
                image = _thumbnail(data)
    except Exception:
        # Optional metadata must not break chat. Do not log private message URLs.
        pass
    if isinstance(title, str):
        title = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", " ", title)
        title = " ".join(title.encode("utf-8", "replace").decode().split())[:200]
    else:
        title = ""
    return {"title": title, "image": image, "is_video": video} if title or image else {}
