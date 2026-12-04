"""Configuration loading and path resolution for local autofill."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCAL_DIR = REPO_ROOT / ".autofill_local"
DEFAULT_CONFIG_PATH = DEFAULT_LOCAL_DIR / "config.yaml"


@dataclass
class LLMConfig:
    """Offline local LLM settings (Ollama or HuggingFace transformers)."""

    backend: str = "ollama"  # "ollama", "transformers", or "none"
    model: str = "qwen2.5:7b"
    ollama_url: str = "http://localhost:11434"
    timeout_sec: int = 45
    max_new_tokens: int = 350


@dataclass
class AutofillConfig:
    """Resolved local paths and runtime preferences."""

    drive_dir: Optional[Path] = None
    profile_path: Optional[Path] = None
    shortlist_path: Path = field(default_factory=lambda: DEFAULT_LOCAL_DIR / "shortlist.json")
    cache_path: Path = field(default_factory=lambda: DEFAULT_LOCAL_DIR / "field_cache.json")
    applied_path: Path = field(default_factory=lambda: DEFAULT_LOCAL_DIR / "applied_status.json")
    browser_profile_dir: Path = field(default_factory=lambda: DEFAULT_LOCAL_DIR / "browser_profile")
    posts_feed_path: Path = field(default_factory=lambda: REPO_ROOT / "docs" / "research_posts.json")
    browser_channel: Optional[str] = None  # None -> try chrome, msedge, chromium
    llm: LLMConfig = field(default_factory=LLMConfig)


def _expand_path(raw: Optional[str], base: Path) -> Optional[Path]:
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (base / p).resolve()
    return p


def load_config(config_path: Optional[Path] = None) -> AutofillConfig:
    """Load autofill config from YAML if present, otherwise return defaults."""
    cfg = AutofillConfig()
    target = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not target.exists():
        return cfg

    data: Dict[str, Any] = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    base = target.parent

    if data.get("drive_dir"):
        cfg.drive_dir = _expand_path(str(data["drive_dir"]), base)
    if data.get("profile_path"):
        cfg.profile_path = _expand_path(str(data["profile_path"]), base)
    if data.get("shortlist_path"):
        cfg.shortlist_path = _expand_path(str(data["shortlist_path"]), base) or cfg.shortlist_path
    if data.get("cache_path"):
        cfg.cache_path = _expand_path(str(data["cache_path"]), base) or cfg.cache_path
    if data.get("applied_path"):
        cfg.applied_path = _expand_path(str(data["applied_path"]), base) or cfg.applied_path
    if data.get("browser_profile_dir"):
        cfg.browser_profile_dir = _expand_path(str(data["browser_profile_dir"]), base) or cfg.browser_profile_dir
    if data.get("posts_feed_path"):
        cfg.posts_feed_path = _expand_path(str(data["posts_feed_path"]), base) or cfg.posts_feed_path
    if data.get("browser_channel"):
        cfg.browser_channel = str(data["browser_channel"]).strip() or None

    llm_raw = data.get("llm") or {}
    if isinstance(llm_raw, dict):
        cfg.llm = LLMConfig(
            backend=str(llm_raw.get("backend", cfg.llm.backend)).strip().lower(),
            model=str(llm_raw.get("model", cfg.llm.model)).strip(),
            ollama_url=str(llm_raw.get("ollama_url", cfg.llm.ollama_url)).rstrip("/"),
            timeout_sec=int(llm_raw.get("timeout_sec", cfg.llm.timeout_sec)),
            max_new_tokens=int(llm_raw.get("max_new_tokens", cfg.llm.max_new_tokens)),
        )
    return cfg
