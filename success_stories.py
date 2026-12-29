"""Student success gallery. Portraits persist in the DB, never the container disk."""
import base64
import hashlib
import io
import json
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from PIL import Image, ImageOps
from sqlalchemy import Boolean, Column, Integer, LargeBinary, String, Text, case
from sqlalchemy.dialects.mysql import MEDIUMBLOB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, deferred, undefer

from database import Base, SessionLocal, get_db
from models import AppSetting
from security import get_admin, require_role

router = APIRouter(tags=["Success stories"])
_student_or_admin = require_role("student", "admin")
_MAX_PHOTO = 3 * 1024 * 1024
_SEED_KEY = "success_stories_mvs_v1"
_PORTRAIT_KEY = "success_stories_mvs_portraits_v2"


class SuccessStory(Base):
    __tablename__ = "success_stories"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    batch = Column(String(120), nullable=False, default="")
    score = Column(String(48), nullable=False)
    year = Column(Integer)
    story = Column(Text, nullable=False, default="")
    video_url = Column(String(1024), nullable=False, default="")
    position = Column(Integer, nullable=False, default=0)
    published = Column(Boolean, nullable=False, default=False)
    photo_key = Column(String(32), nullable=False)
    # List queries should never transfer the published image bytes.
    photo = deferred(Column(LargeBinary().with_variant(MEDIUMBLOB(), "mysql"), nullable=False))


def _interview(url):
    """Canonicalise links, dropping YouTube share parameters. No server-side fetch."""
    if not url:
        return ""
    invalid = HTTPException(400, "Use a YouTube link or an HTTPS URL ending in .mp4 or .webm.")
    if re.search(r"""[\s\\<>"']""", url):
        raise invalid
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise invalid
    host = parsed.netloc.lower()
    if parsed.scheme != "https" or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", host):
        raise invalid
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "www.youtube-nocookie.com"}:
        if parsed.path == "/watch":
            vid = parse_qs(parsed.query).get("v", [""])[0]
        else:
            vid = re.sub(r"^/(?:shorts|live|embed|v)/", "", parsed.path).rstrip("/")
    elif host == "youtu.be":
        vid = parsed.path.strip("/")
    elif parsed.path.lower().endswith((".mp4", ".webm")) and not parsed.query:
        return parsed._replace(fragment="").geturl()
    else:
        raise invalid
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        raise invalid
    return "https://www.youtube.com/watch?v=" + vid


def _jpeg(value, *, seed):
    msg = "Choose a JPG, PNG or WebP photo up to 3 MB and 12 MP, at least 32 pixels per side."
    try:
        prefix, data = value.split(",", 1)
        if prefix not in {"data:image/jpeg;base64", "data:image/png;base64", "data:image/webp;base64"}:
            raise ValueError
        raw = base64.b64decode(data, validate=True)
        if not 0 < len(raw) <= _MAX_PHOTO:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as im:
            if (min(im.size) < 32 or im.width * im.height > 12_000_000
                    or getattr(im, "is_animated", False)):
                raise ValueError
            if seed and im.format == "JPEG" and max(im.size) <= 960:
                im.load()
                return raw  # already cropped and encoded in the bundled gallery
            # Re-encode every upload, discarding location, EXIF and trailing data.
            photo = ImageOps.exif_transpose(im)
            photo.thumbnail((768, 960), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            if "A" in photo.getbands() or "transparency" in photo.info:
                bg = Image.new("RGB", photo.size, "white")
                rgba = photo.convert("RGBA")
                bg.paste(rgba, mask=rgba.getchannel("A"))
                photo = bg
            photo.convert("RGB").save(out, "JPEG", quality=88)
            return out.getvalue()
    except (ValueError, OSError, SyntaxError, TypeError, Image.DecompressionBombError):
        raise HTTPException(400, msg) from None


def _fields(data, *, creating, seed=False):
    strings = {"name": 100, "score": 48, "batch": 120, "story": 2500, "video_url": 1024}
    if (not isinstance(data, dict) or not data
            or data.keys() - strings.keys() - {"position", "published", "year", "photo"}):
        raise HTTPException(400, "Check the story fields.")
    if creating and not {"name", "score", "photo"} <= data.keys():
        raise HTTPException(400, "A student name, result and photo are required.")
    fields = {}
    for key, limit in strings.items():
        if key not in data:
            continue
        value = data[key]
        if (not isinstance(value, str) or len(value.strip()) > limit
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value)):
            raise HTTPException(400, f"Use up to {limit} characters for {key.replace('_', ' ')}.")
        value = value.strip()
        if key in ("name", "score") and not value:
            raise HTTPException(400, "A student name and result are required.")
        fields[key] = _interview(value) if key == "video_url" else value
    for key, low, high in (("year", 1900, 2100), ("position", 0, 99999)):
        if key not in data:
            continue
        value = data[key]
        if not (key == "year" and value is None) and not (type(value) is int and low <= value <= high):
            raise HTTPException(400, f"Choose a {key} between {low} and {high}.")
        fields[key] = value
    if "published" in data:
        if type(data["published"]) is not bool:
            raise HTTPException(400, "Select draft or published.")
        fields["published"] = data["published"]
    if "photo" in data:
        if not isinstance(data["photo"], str):
            raise HTTPException(400, "Choose a photo.")
        fields["photo"] = _jpeg(data["photo"], seed=seed)
    if "photo" in fields or fields.get("published") is False:
        fields["photo_key"] = secrets.token_hex(16)
    return fields


def _built_portraits(directory, count):
    """Use only a complete set of build-time JPEGs, never a partial refresh."""
    if not directory.is_dir():
        return None
    portraits = []
    try:
        for index in range(1, count + 1):
            raw = (directory / f"{index}.jpg").read_bytes()
            uri = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
            if not raw.startswith(b"\xff\xd8") or _jpeg(uri, seed=True) != raw:
                raise ValueError("Expected a pre-sized JPEG")
            portraits.append(raw)
    except (OSError, ValueError, HTTPException):
        print("Success stories: incomplete portrait build, retaining original gallery.")
        return None
    return portraits


def _refresh_portraits(db, seeds):
    # Never insert on upgrade, even if the admin removed every story.
    # Lock existing rows before comparing, so an upload cannot race us.
    candidates = (db.query(SuccessStory).options(undefer(SuccessStory.photo))
                  .filter(SuccessStory.name.in_([seed.name for _, seed in seeds.values()]))
                  .order_by(SuccessStory.id).with_for_update().all())
    matches = {}
    for row in candidates:
        key = (row.name, row.score, hashlib.sha256(row.photo).hexdigest())
        if key in seeds:
            # Skip ambiguous copies, even when the photo bytes are identical.
            matches[key] = row if key not in matches else None

    # IDs can be shifted or have gaps. The original rows were inserted in
    # manifest order, so ignore later out-of-order copies of deleted stories.
    updated = last = 0
    for key, row in matches.items():
        index, seed = seeds[key]
        if row is None or index <= last:
            continue
        last = index
        if row.photo != seed.photo:
            row.photo = seed.photo
            row.photo_key = seed.photo_key
            updated += 1
    return updated


def seed_once():
    """Install the gallery once, then refresh only untouched v1 portraits."""
    directory = Path(__file__).with_name(".success-v2")
    with SessionLocal() as db:
        if db.get(AppSetting, _PORTRAIT_KEY) is not None:
            return
        if not directory.is_dir() and db.get(AppSetting, _SEED_KEY) is not None:
            return

    # The original manifest determines both insert order and photo identity.
    # Validate all assets before opening the transaction or taking row locks.
    data = json.loads(Path(__file__).with_name("success_seed.json").read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("Missing stories")
    portraits = _built_portraits(directory, len(data))
    seeds = {}
    for index, item in enumerate(data, start=1):
        seed = SuccessStory(**_fields(item, creating=True, seed=True))
        previous = hashlib.sha256(seed.photo).hexdigest()
        if portraits:
            seed.photo = portraits[index - 1]
        seeds[seed.name, seed.score, previous] = (index, seed)
    if len(seeds) != len(data):
        raise ValueError("Duplicate portrait identity")

    # A missing build falls back to the original seed and leaves v2 retryable.
    marker = _PORTRAIT_KEY if portraits else _SEED_KEY
    updated = 0
    with SessionLocal.begin() as db:
        db.add(AppSetting(key=marker, value="1"))
        try:
            db.flush()
        except IntegrityError:
            db.rollback()  # another worker already inserted this unique marker
            return
        if portraits and db.get(AppSetting, _SEED_KEY) is not None:
            updated = _refresh_portraits(db, seeds)
        else:
            if portraits:
                db.add(AppSetting(key=_SEED_KEY, value="1"))
            if not db.query(SuccessStory.id).first():
                db.add_all(row for _, row in seeds.values())
                updated = len(seeds)
    if portraits:
        print(f"Success stories v2: {updated} portraits updated.", flush=True)


def _item(row, preview=None):
    photo_url = f"/api/success-stories/photos/{row.id}/{row.photo_key}.jpg"
    if preview is not None:
        photo_url = "data:image/jpeg;base64," + base64.b64encode(preview).decode("ascii")
    return dict(id=row.id, name=row.name, batch=row.batch, score=row.score, year=row.year,
                story=row.story, video_url=row.video_url, position=row.position,
                published=row.published, photo_url=photo_url)


_order = (SuccessStory.position.asc(), SuccessStory.id.desc())


@router.get("/api/success-stories")
def gallery(response: Response, db: Session = Depends(get_db), _=Depends(_student_or_admin)):
    response.headers["Cache-Control"] = "private, no-store"
    rows = db.query(SuccessStory).filter_by(published=True).order_by(*_order)
    return {"items": [_item(row) for row in rows]}


@router.get("/api/success-stories/photos/{story_id}/{key}.jpg", include_in_schema=False)
def portrait(story_id: int, key: str, db: Session = Depends(get_db)):
    # Images in <img> cannot carry an Authorization header. Only a published
    # story's opaque URL works. Hiding or replacing its portrait rotates the key.
    if not (0 < story_id <= 2147483647 and re.fullmatch("[a-f0-9]{32}", key)):
        raise HTTPException(404, "Photo unavailable.")
    data = db.query(SuccessStory.photo).filter_by(id=story_id, photo_key=key, published=True).scalar()
    if data is None:
        raise HTTPException(404, "Photo unavailable.")
    return Response(data, media_type="image/jpeg", headers={
        "Cache-Control": "private, max-age=120", "Cross-Origin-Resource-Policy": "same-origin",
    })


@router.get("/api/admin/success-stories")
def manage(response: Response, db: Session = Depends(get_db), _=Depends(get_admin)):
    response.headers["Cache-Control"] = "private, no-store"
    draft = case((SuccessStory.published.is_(False), SuccessStory.photo))
    rows = db.query(SuccessStory, draft).order_by(*_order)
    return {"items": [_item(row, preview) for row, preview in rows]}


async def _payload(request: Request, _=Depends(get_admin)):
    """Check the admin grant before buffering any photo. Bound chunked requests too."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Expected a JSON story.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_PHOTO * 4 // 3 + 65536:
            raise HTTPException(413, "Choose a photo under 3 MB.")
        body.extend(chunk)
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid story data.") from None


def _current(db, story_id):
    if 0 < story_id <= 2147483647:
        row = db.query(SuccessStory).filter_by(id=story_id).with_for_update().first()
        if row is not None:
            return row
    raise HTTPException(404, "This story no longer exists.")


@router.post("/api/admin/success-stories")
def create(data=Depends(_payload), db: Session = Depends(get_db)):
    row = SuccessStory(**_fields(data, creating=True))
    db.add(row)
    db.flush()
    story_id = row.id
    db.commit()
    return {"ok": True, "id": story_id}


@router.put("/api/admin/success-stories/{story_id}")
def update(story_id: int, data=Depends(_payload), db: Session = Depends(get_db)):
    fields = _fields(data, creating=False)
    row = _current(db, story_id)
    for key, value in fields.items():
        setattr(row, key, value)
    db.commit()
    return {"ok": True, "id": story_id}


@router.delete("/api/admin/success-stories/{story_id}")
def remove(story_id: int, db: Session = Depends(get_db), _=Depends(get_admin)):
    db.delete(_current(db, story_id))
    db.commit()
    return {"ok": True}
