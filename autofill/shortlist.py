"""Load and enrich exported shortlist items and track applied status."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set


@dataclass
class JobTarget:
    """Single shortlisted job post ready for application."""

    id: str
    title: str
    url: str
    source: str = ""
    department: Optional[str] = None
    project: Optional[str] = None
    close_date: Optional[str] = None
    date_type: Optional[str] = None
    work_type: Optional[str] = None
    min_degree: Optional[str] = None
    summary: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


def load_posts_index(feed_path: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """Index local research_posts.json by post id."""
    if not feed_path or not feed_path.exists():
        return {}
    raw = json.loads(feed_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return {}
    return {str(item["id"]): item for item in raw if isinstance(item, dict) and item.get("id")}


def load_shortlist(
    shortlist_path: Optional[Path] = None,
    ids: Optional[Iterable[str]] = None,
    feed_path: Optional[Path] = None,
) -> List[JobTarget]:
    """Load shortlisted jobs from exported JSON and/or explicit IDs.

    Supports formats produced by docs/index.html ("Export shortlist") as well as
    plain ID lists (["HKU_123", ...]) or {"shortlist": [...]}.
    """
    feed = load_posts_index(feed_path)
    entries: List[Dict[str, Any]] = []

    if shortlist_path and shortlist_path.exists():
        raw = json.loads(shortlist_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("posts"), list):
            entries.extend(raw["posts"])
        elif isinstance(raw, dict) and isinstance(raw.get("shortlist"), list):
            entries.extend({"id": x} if isinstance(x, str) else x for x in raw["shortlist"])
        elif isinstance(raw, list):
            entries.extend({"id": x} if isinstance(x, str) else x for x in raw)

    if ids:
        seen = {str(e.get("id")) for e in entries if isinstance(e, dict) and e.get("id")}
        for post_id in ids:
            pid = str(post_id).strip()
            if pid and pid not in seen:
                entries.append({"id": pid})
                seen.add(pid)

    targets: List[JobTarget] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        pid = str(entry["id"])
        merged: Dict[str, Any] = {}
        if pid in feed:
            merged.update(feed[pid])
        merged.update({k: v for k, v in entry.items() if v not in (None, "")})

        url = str(merged.get("url") or "").strip()
        if not url:
            continue
        targets.append(
            JobTarget(
                id=pid,
                title=str(merged.get("title") or pid),
                url=url,
                source=str(merged.get("source") or ""),
                department=merged.get("department"),
                project=merged.get("project"),
                close_date=merged.get("close_date"),
                date_type=merged.get("date_type"),
                work_type=merged.get("work_type"),
                min_degree=merged.get("min_degree"),
                summary=str(merged.get("summary") or ""),
                extra=merged,
            )
        )
    return targets


def load_applied_ids(applied_path: Path) -> Set[str]:
    """Return IDs previously marked as applied in applied_status.json."""
    if not applied_path.exists():
        return set()
    try:
        raw = json.loads(applied_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return set()

    if isinstance(raw, dict) and isinstance(raw.get("applied"), list):
        return {str(x) for x in raw["applied"] if x}
    if isinstance(raw, list):
        return {str(x) for x in raw if isinstance(x, str) and x}
    return set()


def record_application_status(
    applied_path: Path,
    job: JobTarget,
    status: str,
    note: str = "",
) -> None:
    """Persist application outcome in a format compatible with docs/index.html Import applied."""
    applied_path.parent.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {"applied": [], "records": {}}
    if applied_path.exists():
        try:
            loaded = json.loads(applied_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data["applied"] = list(loaded.get("applied") or [])
                data["records"] = dict(loaded.get("records") or {})
        except (json.JSONDecodeError, OSError):
            pass

    if status == "applied" and job.id not in data["applied"]:
        data["applied"].append(job.id)
    data["records"][job.id] = {
        "id": job.id,
        "title": job.title,
        "source": job.source,
        "url": job.url,
        "status": status,
        "note": note,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    applied_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
