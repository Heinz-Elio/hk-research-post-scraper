"""Load applicant profile, attachments, and notes from a local Google Drive folder."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

_DOC_PATTERNS = {
    "cv": re.compile(r"(?:^|[_\-\s])(cv|resume|curriculum[_\-\s]?vitae|履歷)(?:$|[_\-\s.])", re.I),
    "cover_letter": re.compile(r"(?:^|[_\-\s])(cover[_\-\s]?letter|motivation|求職信)(?:$|[_\-\s.])", re.I),
    "transcript": re.compile(r"(?:^|[_\-\s])(transcript|grade|成績單)(?:$|[_\-\s.])", re.I),
    "certificate": re.compile(r"(?:^|[_\-\s])(cert|certificate|diploma|degree|證書|畢業)(?:$|[_\-\s.])", re.I),
    "reference": re.compile(r"(?:^|[_\-\s])(ref|reference|recommend|推薦信)(?:$|[_\-\s.])", re.I),
    "publication": re.compile(r"(?:^|[_\-\s])(pub|publication|paper|writing[_\-\s]?sample|著作)(?:$|[_\-\s.])", re.I),
}
_UPLOAD_EXTS = {".pdf", ".doc", ".docx", ".rtf", ".txt"}
_NOTE_EXTS = {".txt", ".md"}


@dataclass
class ApplicantBundle:
    """Everything needed to fill an application from local Drive files."""

    profile_path: Path
    data: Dict[str, Any]
    documents: Dict[str, Path] = field(default_factory=dict)
    notes_text: str = ""
    source_dir: Optional[Path] = None

    def get_flat_fields(self) -> Dict[str, str]:
        """Flatten scalar profile values into canonical dot-keys and aliases."""
        flat: Dict[str, str] = {}

        def _walk(prefix: str, node: Any) -> None:
            if isinstance(node, dict):
                for k, v in node.items():
                    key = f"{prefix}.{k}" if prefix else str(k)
                    _walk(key, v)
            elif isinstance(node, list):
                if node and all(not isinstance(item, (dict, list)) for item in node):
                    flat[prefix] = ", ".join(str(item) for item in node if item is not None)
                elif node and isinstance(node[0], dict):
                    # Also expose primary item (e.g., education[0].degree -> education.degree)
                    _walk(prefix, node[0])
            elif node is not None:
                text = str(node).strip()
                if text:
                    flat[prefix] = text

        _walk("", self.data)
        return flat

    def update_field(self, dotted_key: str, value: str, save: bool = True) -> None:
        """Store a newly provided answer in the in-memory profile and optionally persist it."""
        parts = [p for p in dotted_key.split(".") if p]
        if not parts:
            return
        cursor = self.data
        for part in parts[:-1]:
            nxt = cursor.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[part] = nxt
            cursor = nxt
        cursor[parts[-1]] = value
        if save:
            save_profile(self.profile_path, self.data)


def save_profile(profile_path: Path, data: Dict[str, Any]) -> None:
    """Save profile data back to YAML or JSON."""
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    if profile_path.suffix.lower() == ".json":
        profile_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        profile_path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )


def find_profile_file(drive_dir: Optional[Path], explicit_profile: Optional[Path] = None) -> Optional[Path]:
    """Locate profile.yaml / profile.yml / profile.json."""
    if explicit_profile and explicit_profile.exists():
        return explicit_profile
    if drive_dir and drive_dir.exists():
        for name in ("profile.yaml", "profile.yml", "profile.json"):
            candidate = drive_dir / name
            if candidate.exists():
                return candidate
    return explicit_profile


def discover_documents(drive_dir: Optional[Path], declared: Optional[Dict[str, Any]] = None) -> Dict[str, Path]:
    """Resolve attachment paths from profile config and file name discovery in drive_dir."""
    docs: Dict[str, Path] = {}
    if isinstance(declared, dict):
        for doc_type, raw_path in declared.items():
            if not raw_path:
                continue
            p = Path(str(raw_path)).expanduser()
            if not p.is_absolute() and drive_dir:
                p = (drive_dir / p).resolve()
            if p.exists() and p.is_file():
                docs[str(doc_type).lower()] = p

    if not drive_dir or not drive_dir.exists():
        return docs

    for path in sorted(drive_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in _UPLOAD_EXTS:
            continue
        if path.name.lower().startswith("profile."):
            continue
        for doc_type, pattern in _DOC_PATTERNS.items():
            if doc_type not in docs and pattern.search(path.name):
                docs[doc_type] = path
                break
    return docs


def load_notes(drive_dir: Optional[Path], max_chars: int = 4000) -> str:
    """Read optional plain-text/Markdown notes from the Drive folder for open-ended drafts."""
    if not drive_dir or not drive_dir.exists():
        return ""
    chunks: List[str] = []
    total = 0
    for path in sorted(drive_dir.glob("*")):
        if not path.is_file() or path.suffix.lower() not in _NOTE_EXTS:
            continue
        if path.name.lower().startswith("profile."):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore").strip()
        if not text:
            continue
        header = f"## {path.name}\n{text}"
        if total + len(header) > max_chars:
            remain = max(0, max_chars - total)
            if remain > 60:
                chunks.append(header[:remain])
            break
        chunks.append(header)
        total += len(header) + 2
    return "\n\n".join(chunks)


def load_applicant_bundle(
    drive_dir: Optional[Path] = None,
    profile_path: Optional[Path] = None,
) -> ApplicantBundle:
    """Load structured profile, documents, and notes from the local Drive directory."""
    resolved_profile = find_profile_file(drive_dir, profile_path)
    if not resolved_profile or not resolved_profile.exists():
        hint = str(resolved_profile or (drive_dir / "profile.yaml" if drive_dir else "profile.yaml"))
        raise FileNotFoundError(
            f"Profile file not found ({hint}). Copy autofill/templates/profile.example.yaml and fill in your details."
        )

    raw_text = resolved_profile.read_text(encoding="utf-8")
    if resolved_profile.suffix.lower() == ".json":
        data = json.loads(raw_text) or {}
    else:
        data = yaml.safe_load(raw_text) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Profile must be a mapping object: {resolved_profile}")

    base_dir = drive_dir if (drive_dir and drive_dir.exists()) else resolved_profile.parent
    docs = discover_documents(base_dir, data.get("documents"))
    notes = load_notes(base_dir)
    return ApplicantBundle(
        profile_path=resolved_profile,
        data=data,
        documents=docs,
        notes_text=notes,
        source_dir=base_dir,
    )
