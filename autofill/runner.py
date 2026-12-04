"""Interactive Playwright runner with human-in-the-loop pauses."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rich.console import Console
from rich.table import Table

from autofill.config import AutofillConfig
from autofill.llm import LocalLLMClient, draft_open_answer
from autofill.mapper import DomainFieldCache, FieldResolution, FormField, resolve_page_fields
from autofill.profile import ApplicantBundle
from autofill.shortlist import JobTarget, record_application_status

_CONSOLE = Console()

_WAF_OR_CAPTCHA_RE = re.compile(
    r"(verify you are human|captcha|recaptcha|hcaptcha|turnstile|incapsula|access denied|checking your browser)",
    re.I,
)
_SUBMIT_BTN_RE = re.compile(r"\b(submit|send\s+application|confirm\s+and\s+submit|apply\s+now)\b|提交|送出", re.I)
_APPLY_LINK_RE = re.compile(r"\b(apply(\s+now|\s+online|\s+for\s+this\s+job)?)\b|立即申請|申請職位", re.I)

_EXTRACT_FIELDS_JS = """(frameIdx) => {
  const controls = Array.from(document.querySelectorAll("input, select, textarea"));
  const results = [];
  let seq = 0;

  const isVisible = (el) => {
    if (el.disabled) return false;
    const type = (el.getAttribute("type") || "").toLowerCase();
    if (type === "hidden") return false;
    if (type === "file") return true;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  const findLabel = (el) => {
    if (el.id) {
      const explicit = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (explicit && explicit.innerText.trim()) return explicit.innerText.trim();
    }
    const wrapped = el.closest("label");
    if (wrapped && wrapped.innerText.trim()) return wrapped.innerText.trim();
    const labelledBy = el.getAttribute("aria-labelledby");
    if (labelledBy) {
      const texts = labelledBy.split(/\\s+/)
        .map((id) => document.getElementById(id)?.innerText?.trim())
        .filter(Boolean);
      if (texts.length) return texts.join(" ");
    }
    const row = el.closest("tr, .form-group, .field, [role='group'], li, div");
    if (row) {
      const labelLike = row.querySelector("label, legend, th, .label, .field-label");
      if (labelLike && labelLike.innerText.trim()) return labelLike.innerText.trim();
    }
    return "";
  };

  for (const el of controls) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute("type") || (tag === "textarea" ? "textarea" : tag === "select" ? "select" : "text")).toLowerCase();
    if (["submit", "button", "reset", "image"].includes(type)) continue;
    if (!isVisible(el)) continue;

    const uid = `f${frameIdx}_${seq++}`;
    el.setAttribute("data-hk-autofill-uid", uid);

    let options = [];
    if (tag === "select") {
      options = Array.from(el.options || []).map((o) => (o.text || o.value || "").trim()).filter(Boolean);
    }

    let currentValue = "";
    if (type === "checkbox" || type === "radio") {
      currentValue = el.checked ? (el.value || "checked") : "";
    } else if (tag === "select") {
      const selected = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
      currentValue = selected ? (selected.text || selected.value || "").trim() : "";
      if (/^(select|--|please select)/i.test(currentValue)) currentValue = "";
    } else if (type !== "file") {
      currentValue = (el.value || "").trim();
    }

    results.push({
      uid,
      tag,
      input_type: type,
      name: el.getAttribute("name") || "",
      dom_id: el.id || "",
      label: findLabel(el).slice(0, 240),
      placeholder: el.getAttribute("placeholder") || "",
      aria_label: el.getAttribute("aria-label") || "",
      required: Boolean(el.required || el.getAttribute("aria-required") === "true"),
      options,
      current_value: currentValue,
      accept: el.getAttribute("accept") || "",
      frame_index: frameIdx,
    });
  }
  return results;
}"""


@dataclass
class PageInspection:
    fields: List[FormField]
    frame_map: Dict[int, Any]
    has_submit: bool
    has_apply_cta: bool
    mailto_links: List[str]
    blocked_cue: bool


def _inspect_page(page: Any) -> PageInspection:
    fields: List[FormField] = []
    frame_map: Dict[int, Any] = {}
    for idx, frame in enumerate(page.frames):
        frame_map[idx] = frame
        try:
            raw_list = frame.evaluate(_EXTRACT_FIELDS_JS, idx)
        except Exception:
            continue
        for item in raw_list or []:
            fields.append(FormField(**item))

    try:
        meta = page.evaluate(
            """() => {
              const text = (document.body?.innerText || "").slice(0, 6000);
              const buttons = Array.from(document.querySelectorAll("button, input[type='submit'], a[role='button'], a"))
                .slice(0, 120)
                .map((el) => (el.innerText || el.value || "").trim())
                .filter(Boolean);
              const mailtos = Array.from(document.querySelectorAll("a[href^='mailto:']"))
                .map((a) => a.getAttribute("href"))
                .filter(Boolean);
              return { text, buttons, mailtos };
            }"""
        )
    except Exception:
        meta = {"text": "", "buttons": [], "mailtos": []}

    buttons = meta.get("buttons") or []
    has_submit = any(_SUBMIT_BTN_RE.search(b) for b in buttons)
    has_apply_cta = any(_APPLY_LINK_RE.search(b) for b in buttons)
    blocked_cue = bool(_WAF_OR_CAPTCHA_RE.search(meta.get("text") or ""))
    return PageInspection(
        fields=fields,
        frame_map=frame_map,
        has_submit=has_submit,
        has_apply_cta=has_apply_cta,
        mailto_links=list(dict.fromkeys(meta.get("mailtos") or [])),
        blocked_cue=blocked_cue,
    )


def _prompt_choice(prompt_text: str, valid: Tuple[str, ...], default: str) -> str:
    while True:
        raw = input(prompt_text).strip().lower()
        if not raw:
            return default
        if raw in valid:
            return raw
        _CONSOLE.print(f"[yellow]請輸入選項之一：{', '.join(valid)}[/yellow]")


def _handle_missing_and_drafts(
    fields: List[FormField],
    resolutions: List[FieldResolution],
    url: str,
    job: JobTarget,
    bundle: ApplicantBundle,
    cache: DomainFieldCache,
    llm: LocalLLMClient,
) -> None:
    """Interactive intervention for missing data and LLM open-ended drafts."""
    field_by_uid = {f.uid: f for f in fields}
    profile_flat = bundle.get_flat_fields()

    for res in resolutions:
        f = field_by_uid[res.uid]

        # Try offline LLM draft for unresolved textareas before asking the user from scratch.
        if res.status == "missing" and f.is_open_text and llm.available:
            draft = draft_open_answer(
                f.label or f.placeholder or f.name,
                {
                    "title": job.title,
                    "source": job.source,
                    "department": job.department,
                    "project": job.project,
                    "summary": job.summary,
                },
                profile_flat,
                bundle.notes_text,
                llm,
            )
            if draft:
                res.status = "llm_draft"
                res.value = draft

        if res.status == "llm_draft" and res.value:
            _CONSOLE.print(f"\n[cyan]開放題草稿[/cyan] ({f.descriptor}):")
            _CONSOLE.print(res.value)
            ans = input("按 Enter 採用草稿，輸入 's' 跳過，或直接輸入自訂內容: ").strip()
            if ans.lower() == "s":
                res.status = "special"
                res.value = None
                res.reason = "User skipped open-ended draft."
            elif ans:
                res.value = ans
            continue

        if res.status != "missing":
            continue

        if f.is_file:
            if not bundle.documents:
                _CONSOLE.print(f"[yellow]缺乏上傳檔案 ({f.descriptor})，請手動於瀏覽器選取。[/yellow]")
                res.status = "special"
                continue
            doc_items = list(bundle.documents.items())
            _CONSOLE.print(f"\n[yellow]請選擇要上傳到 [{f.descriptor}] 的檔案：[/yellow]")
            for idx, (dtype, path) in enumerate(doc_items, start=1):
                _CONSOLE.print(f"  [{idx}] {dtype}: {path.name}")
            choice = input("輸入編號 (Enter 跳過手動處理): ").strip()
            if choice.isdigit() and 1 <= int(choice) <= len(doc_items):
                dtype, path = doc_items[int(choice) - 1]
                res.status = "matched"
                res.doc_type = dtype
                res.value = str(path)
                cache.set(url, f, f"doc:{dtype}")
            else:
                res.status = "special"
                res.reason = "Skipped file upload for manual selection."
            continue

        # Prompt only for required fields or clearly labelled fields to avoid noise.
        if not f.required and not f.label:
            continue

        hint = f" ({res.profile_key})" if res.profile_key else ""
        opt_hint = f" [選項: {', '.join(f.options[:8])}]" if f.options else ""
        req_tag = " [必填]" if f.required else ""
        _CONSOLE.print(f"\n[yellow]缺乏資料{req_tag}[/yellow] {f.descriptor}{hint}{opt_hint}")
        user_val = input("請輸入內容 (直接按 Enter 跳過並於瀏覽器手動處理): ").strip()
        if not user_val:
            res.status = "special"
            res.reason = "Missing data; deferred to manual browser input."
            continue

        res.status = "matched"
        res.value = user_val
        save_key = res.profile_key or f"qa.{re.sub(r'[^a-z0-9]+', '_', (f.label or f.name or f.uid).lower()).strip('_')[:40]}"
        save_ans = input("是否存回 profile 供下次自動帶入? [Y/n]: ").strip().lower()
        if save_ans in ("", "y", "yes"):
            bundle.update_field(save_key, user_val, save=True)
            cache.set(url, f, save_key)


def _apply_resolutions(
    fields: List[FormField],
    resolutions: List[FieldResolution],
    frame_map: Dict[int, Any],
) -> Tuple[int, List[str]]:
    """Write resolved values into DOM elements and report failures for manual handling."""
    field_by_uid = {f.uid: f for f in fields}
    applied_count = 0
    manual_notes: List[str] = []

    for res in resolutions:
        f = field_by_uid[res.uid]
        if res.status == "special":
            manual_notes.append(f"{f.descriptor or f.uid}: {res.reason or '需人工確認'}")
            continue
        if res.status in ("already_filled", "missing") or res.value is None:
            continue

        frame = frame_map.get(f.frame_index)
        if not frame:
            manual_notes.append(f"{f.descriptor or f.uid}: 無法存取 iframe")
            continue

        locator = frame.locator(f'[data-hk-autofill-uid="{f.uid}"]').first
        try:
            if f.is_file:
                locator.set_input_files(res.value)
            elif f.tag == "select":
                try:
                    locator.select_option(label=res.value)
                except Exception:
                    locator.select_option(value=res.value)
            elif f.input_type == "checkbox":
                should_check = str(res.value).strip().lower() in ("true", "yes", "1", "checked", "是")
                if should_check:
                    locator.check()
            elif f.input_type == "radio":
                locator.check()
            else:
                locator.fill(res.value)
            applied_count += 1
        except Exception as exc:
            manual_notes.append(f"{f.descriptor or f.uid}: 自動填入失敗 ({exc.__class__.__name__})，請手動檢查")

    return applied_count, manual_notes


def _print_preview_table(
    fields: List[FormField],
    resolutions: List[FieldResolution],
    manual_notes: List[str],
    has_submit: bool,
) -> None:
    field_by_uid = {f.uid: f for f in fields}
    table = Table(title="本頁預覽摘要 (Preview — 不會自動送出)")
    table.add_column("欄位", style="bold")
    table.add_column("來源狀態")
    table.add_column("填入值 / 檔案")

    for res in resolutions:
        f = field_by_uid[res.uid]
        if res.status in ("missing",) and not f.required:
            continue
        val_display = res.value or ""
        if f.is_file and val_display:
            val_display = Path(val_display).name
        elif len(val_display) > 70:
            val_display = val_display[:67] + "..."
        table.add_row(f.descriptor or f.uid, res.status, val_display)

    _CONSOLE.print(table)
    if manual_notes:
        _CONSOLE.print("[yellow]需人工介入 / 手動處理項目：[/yellow]")
        for note in manual_notes:
            _CONSOLE.print(f"  - {note}")
    if has_submit:
        _CONSOLE.print("[bold green]偵測到 Submit/送出按鈕：已暫停於送出前預覽，請在瀏覽器核對後親手按送出。[/bold green]")


def _launch_context(pw: Any, config: AutofillConfig) -> Any:
    config.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    args = ["--disable-blink-features=AutomationControlled"]
    channels = (config.browser_channel,) if config.browser_channel else ("chrome", "msedge", None)
    last_err: Optional[Exception] = None
    for channel in channels:
        kwargs: Dict[str, Any] = {
            "user_data_dir": str(config.browser_profile_dir),
            "headless": False,
            "args": args,
        }
        if channel:
            kwargs["channel"] = channel
        try:
            return pw.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Unable to launch Chrome/Edge/Chromium: {last_err}")


def run_interactive_session(
    jobs: List[JobTarget],
    bundle: ApplicantBundle,
    config: AutofillConfig,
    dry_run: bool = False,
) -> None:
    """Walk through shortlisted jobs interactively in a visible persistent browser."""
    from playwright.sync_api import sync_playwright

    cache = DomainFieldCache(config.cache_path)
    llm = LocalLLMClient(config.llm)

    with sync_playwright() as pw:
        context = _launch_context(pw, config)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            for idx, job in enumerate(jobs, start=1):
                _CONSOLE.rule(f"[{idx}/{len(jobs)}] {job.source} | {job.title}")
                _CONSOLE.print(f"URL: {job.url}")
                page.goto(job.url, wait_until="domcontentloaded", timeout=60000)

                while True:
                    inspection = _inspect_page(page)

                    if inspection.blocked_cue:
                        _CONSOLE.print(
                            "[bold red]偵測到驗證碼 / WAF / 人機檢查，請在瀏覽器視窗中完成驗證。[/bold red]"
                        )
                        input("完成後請按 Enter 重新掃描頁面...")
                        continue

                    if not inspection.fields and inspection.mailto_links:
                        _CONSOLE.print(
                            f"[cyan]此職缺似乎採 Email 申請（無網頁表單）：{', '.join(inspection.mailto_links)}[/cyan]"
                        )
                        if bundle.documents:
                            _CONSOLE.print("可附檔案：" + ", ".join(f"{k}={v.name}" for k, v in bundle.documents.items()))

                    if not inspection.fields and inspection.has_apply_cta:
                        _CONSOLE.print("[cyan]目前為職缺說明頁（尚無表單），請在瀏覽器點擊 Apply / 登入。[/cyan]")

                    if inspection.fields:
                        resolutions = resolve_page_fields(
                            inspection.fields,
                            page.url,
                            job,
                            bundle,
                            cache,
                            llm,
                        )
                        _handle_missing_and_drafts(
                            inspection.fields,
                            resolutions,
                            page.url,
                            job,
                            bundle,
                            cache,
                            llm,
                        )
                        if dry_run:
                            _print_preview_table(inspection.fields, resolutions, [], inspection.has_submit)
                        else:
                            count, manual_notes = _apply_resolutions(
                                inspection.fields,
                                resolutions,
                                inspection.frame_map,
                            )
                            _CONSOLE.print(f"[green]已自動填入 {count} 個欄位。[/green]")
                            _print_preview_table(inspection.fields, resolutions, manual_notes, inspection.has_submit)

                    choice = _prompt_choice(
                        "\n下一步: [n] 重新掃描此頁(如按下一步/登入後) | [a] 標記已申請並前往下一職缺 | [s] 跳過此職缺 | [q] 結束: ",
                        ("n", "a", "s", "q"),
                        default="n",
                    )
                    if choice == "n":
                        continue
                    if choice == "a":
                        record_application_status(config.applied_path, job, status="applied")
                        _CONSOLE.print(f"[green]已記錄為 applied -> {config.applied_path}[/green]")
                        break
                    if choice == "s":
                        record_application_status(config.applied_path, job, status="skipped")
                        break
                    if choice == "q":
                        return
        finally:
            context.close()
