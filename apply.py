"""Manual CLI entry point for local semi-automated job applications."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import List, Optional

from rich.console import Console

from autofill.config import DEFAULT_CONFIG_PATH, DEFAULT_LOCAL_DIR, load_config
from autofill.profile import load_applicant_bundle
from autofill.runner import run_interactive_session
from autofill.shortlist import load_applied_ids, load_shortlist

_CONSOLE = Console()
_TEMPLATES_DIR = Path(__file__).resolve().parent / "autofill" / "templates"


def _init_local_workspace(drive_dir: Optional[str]) -> None:
    DEFAULT_LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    cfg_dst = DEFAULT_CONFIG_PATH
    if not cfg_dst.exists():
        template = (_TEMPLATES_DIR / "config.example.yaml").read_text(encoding="utf-8")
        if drive_dir:
            template = template.replace(
                "G:/My Drive/JobApply",
                drive_dir.replace("\\", "/"),
            )
        cfg_dst.write_text(template, encoding="utf-8")
        _CONSOLE.print(f"[green]Created config:[/green] {cfg_dst}")
    else:
        _CONSOLE.print(f"[yellow]Config already exists:[/yellow] {cfg_dst}")

    profile_dst = DEFAULT_LOCAL_DIR / "profile.yaml"
    if not drive_dir and not profile_dst.exists():
        profile_dst.write_text((_TEMPLATES_DIR / "profile.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        _CONSOLE.print(f"[green]Created sample profile:[/green] {profile_dst}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Semi-automated local job application helper.")
    parser.add_argument("--init", action="store_true", help="Initialize .autofill_local/config.yaml from template.")
    parser.add_argument("--config", type=Path, default=None, help="Path to autofill config.yaml.")
    parser.add_argument("--drive-dir", type=str, default=None, help="Override local Google Drive synced folder.")
    parser.add_argument("--shortlist", type=Path, default=None, help="Path to exported shortlist.json.")
    parser.add_argument("--ids", type=str, default=None, help="Comma-separated post IDs (e.g. HKU_123,CUHK_456).")
    parser.add_argument("--include-applied", action="store_true", help="Include posts already marked applied.")
    parser.add_argument("--dry-run", action="store_true", help="Resolve and preview fields without modifying the DOM.")
    parser.add_argument("--list", action="store_true", help="Print resolved shortlist targets and Drive files, then exit.")
    args = parser.parse_args(argv)

    if args.init:
        _init_local_workspace(args.drive_dir)
        return 0

    cfg = load_config(args.config)
    if args.drive_dir:
        cfg.drive_dir = Path(args.drive_dir).expanduser()
    if args.shortlist:
        cfg.shortlist_path = args.shortlist

    if not args.list:
        _CONSOLE.print("[dim][init] 載入設定與 Google Drive 資料夾...[/dim]")
    bundle = load_applicant_bundle(drive_dir=cfg.drive_dir, profile_path=cfg.profile_path)
    explicit_ids = [s.strip() for s in args.ids.split(",") if s.strip()] if args.ids else None
    jobs = load_shortlist(
        shortlist_path=cfg.shortlist_path,
        ids=explicit_ids,
        feed_path=cfg.posts_feed_path,
    )

    if not args.include_applied:
        applied_ids = load_applied_ids(cfg.applied_path)
        jobs = [j for j in jobs if j.id not in applied_ids]
    if not args.list:
        _CONSOLE.print(f"[dim][init] 待申請職缺：{len(jobs)} 筆，附件：{len(bundle.documents)} 個[/dim]")

    if args.list:
        summary = {
            "drive_dir": str(bundle.source_dir),
            "profile_path": str(bundle.profile_path),
            "documents": {k: str(v) for k, v in bundle.documents.items()},
            "jobs": [{"id": j.id, "source": j.source, "title": j.title, "url": j.url} for j in jobs],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if not jobs:
        _CONSOLE.print(
            f"[yellow]找不到待申請職缺。請先從網頁 Export shortlist 到 {cfg.shortlist_path}，或傳入 --shortlist / --ids。[/yellow]"
        )
        return 1

    run_interactive_session(jobs, bundle, cfg, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
