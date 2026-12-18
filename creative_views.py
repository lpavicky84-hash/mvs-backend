"""YouTube view refresh shared by the Graphics and YouTuber portals."""
from datetime import datetime, timezone

from sqlalchemy.orm import load_only

from models import VideoTask, VideoViewSnapshot


def refresh_task_views(db, scoped_tasks):
    """Use the caller's assignment filter both before and after the network call."""
    from video_tasks import _yt_get_key, _yt_fetch_views

    active = scoped_tasks.filter(VideoTask.cancelled == False, VideoTask.yt_video_id != "")
    ids = [vid for (vid,) in active.with_entities(VideoTask.yt_video_id).distinct()]
    if not ids:
        return {"ok": True, "updated": 0, "missing": 0}
    key = _yt_get_key(db)
    # Both callers own a read-only request transaction up to this point. Release
    # its pooled connection before waiting for one or more YouTube API batches.
    db.rollback()
    if not key:
        return {"ok": False, "updated": 0, "message": "YouTube API key is not configured."}
    try:
        counts = _yt_fetch_views(ids, key) or {}
        if not counts:
            return {"ok": False, "updated": 0, "message": "YouTube returned no view counts. Try again later."}
        rows = active.options(load_only(VideoTask.id, VideoTask.yt_video_id)).filter(
            VideoTask.yt_video_id.in_(list(counts))).all()
        stamp = datetime.now(timezone.utc).replace(tzinfo=None)
        for task in rows:
            views = counts[task.yt_video_id]
            task.yt_views = views
            task.yt_views_at = stamp
            db.add(VideoViewSnapshot(task_id=task.id, views=views))
        db.commit()
    except Exception:
        db.rollback()
        return {"ok": False, "updated": 0, "message": "Could not refresh live views. Please retry."}
    return {"ok": True, "updated": len(rows), "missing": len(set(ids).difference(counts))}
