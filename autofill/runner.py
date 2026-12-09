"""Interactive Playwright runner with in-browser HUD and auto Save & Continue."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rich.console import Console

from autofill.config import AutofillConfig
from autofill.llm import LocalLLMClient, draft_open_answer
from autofill.mapper import DomainFieldCache, FieldResolution, FormField, resolve_page_fields
from autofill.profile import ApplicantBundle
from autofill.shortlist import JobTarget, record_application_status

_CONSOLE = Console(soft_wrap=True)

_WAF_OR_CAPTCHA_RE = re.compile(
    r"(verify you are human|captcha|recaptcha|hcaptcha|turnstile|incapsula|access denied|checking your browser)",
    re.I,
)
_SUBMIT_BTN_RE = re.compile(
    r"\b(submit(\s+application)?|send\s+application|confirm\s+and\s+submit|complete\s+application|final\s+submit)\b|提交申請|送出申請|確認提交",
    re.I,
)
_NEXT_BTN_RE = re.compile(
    r"\b(save\s*(?:&|and)\s*continue|save\s*(?:&|and)\s*next|next(\s+step|\s+page)?|continue|proceed)\b|儲存並繼續|下一步|繼續",
    re.I,
)
_EXCLUDE_NAV_RE = re.compile(r"\b(previous|back|cancel|reset|withdraw|decline|search)\b|上一步|返回|取消", re.I)
_APPLY_LINK_RE = re.compile(r"\b(apply(\s+now|\s+online|\s+for\s+this\s+job)?)\b|立即申請|申請職位", re.I)

_EXTRACT_FIELDS_JS = """(frameIdx) => {
  const controls = Array.from(document.querySelectorAll("input, select, textarea"));
  const results = [];
  let seq = 0;

  const isVisible = (el) => {
    if (el.closest("#__hk_autofill_hud")) return false;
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

_SCAN_BUTTONS_JS = """(frameIdx) => {
  const nodes = Array.from(document.querySelectorAll("button, input[type='submit'], input[type='button'], a[role='button'], a.btn, a"));
  const btns = [];
  let seq = 0;
  for (const el of nodes) {
    if (el.closest("#__hk_autofill_hud")) continue;
    if (el.disabled) continue;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") continue;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const text = (el.innerText || el.value || el.getAttribute("aria-label") || el.title || "").trim().replace(/\\s+/g, " ");
    if (!text || text.length > 80) continue;
    const bid = `b${frameIdx}_${seq++}`;
    el.setAttribute("data-hk-autofill-btn", bid);
    btns.push({ bid, text, tag: el.tagName.toLowerCase(), frame_index: frameIdx });
  }
  return btns;
}"""

_HUD_RENDER_JS = """(payload) => {
  window.__hkAutofillAction = null;
  if (document.body && document.body.tagName === "FRAMESET") return false;
  const mount = document.documentElement || document.body;
  if (!mount) return false;

  let root = document.getElementById("__hk_autofill_hud");
  if (!root) {
    root = document.createElement("div");
    root.id = "__hk_autofill_hud";
    mount.appendChild(root);
  }
  root.style.setProperty("all", "initial", "important");
  root.style.setProperty("display", "block", "important");
  root.style.setProperty("visibility", "visible", "important");
  root.style.setProperty("opacity", "1", "important");
  root.style.setProperty("pointer-events", "auto", "important");
  root.style.setProperty("position", "fixed", "important");
  root.style.setProperty("right", "16px", "important");
  root.style.setProperty("bottom", "16px", "important");
  root.style.setProperty("width", "380px", "important");
  root.style.setProperty("max-width", "calc(100vw - 32px)", "important");
  root.style.setProperty("max-height", "82vh", "important");
  root.style.setProperty("overflow-y", "auto", "important");
  root.style.setProperty("z-index", "2147483647", "important");
  root.style.setProperty("background", "#111827", "important");
  root.style.setProperty("color", "#f9fafb", "important");
  root.style.setProperty("border", "1px solid #374151", "important");
  root.style.setProperty("border-radius", "12px", "important");
  root.style.setProperty("box-shadow", "0 16px 40px rgba(0, 0, 0, 0.45)", "important");
  root.style.setProperty("font-family", "system-ui, -apple-system, Segoe UI, sans-serif", "important");
  root.style.setProperty("font-size", "13px", "important");
  root.style.setProperty("line-height", "1.4", "important");
  root.style.setProperty("padding", "12px 14px", "important");
  root.style.setProperty("box-sizing", "border-box", "important");

  const el = (tag, styles, text) => {
    const node = document.createElement(tag);
    if (styles) Object.assign(node.style, styles);
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  };

  const badgeColors = {
    info: "#1d4ed8",
    ok: "#047857",
    warn: "#b45309",
    submit: "#0f766e",
  };
  const badgeBg = badgeColors[payload.tone] || badgeColors.info;

  const frag = document.createDocumentFragment();

  const header = el("div", { display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "8px" });
  const titleBox = el("div");
  titleBox.appendChild(el("div", { fontSize: "11px", color: "#9ca3af" }, `[${payload.index}/${payload.total}] ${payload.source || ""}`));
  titleBox.appendChild(el("div", { fontWeight: "700", fontSize: "13px", color: "#ffffff" }, payload.title || ""));
  header.appendChild(titleBox);

  const headerBtns = el("div", { display: "flex", gap: "6px", flexShrink: "0" });
  const origLink = el("a", {
    color: "#93c5fd",
    fontSize: "11px",
    textDecoration: "none",
    padding: "3px 6px",
    border: "1px solid #374151",
    borderRadius: "6px",
    display: "inline-block",
  }, "原頁");
  origLink.href = payload.jobUrl || "#";
  origLink.target = "_blank";
  origLink.rel = "noopener";
  headerBtns.appendChild(origLink);

  const toggleBtn = el("button", {
    background: "#374151",
    color: "#e5e7eb",
    border: "none",
    borderRadius: "6px",
    padding: "3px 8px",
    fontSize: "11px",
    cursor: "pointer",
  }, "縮小");
  toggleBtn.type = "button";
  headerBtns.appendChild(toggleBtn);
  header.appendChild(headerBtns);
  frag.appendChild(header);

  const body = el("div");
  body.id = "__hk_hud_body";

  body.appendChild(el("div", {
    marginTop: "8px",
    padding: "6px 8px",
    borderRadius: "6px",
    background: badgeBg,
    color: "#ffffff",
    fontSize: "12px",
    fontWeight: "600",
  }, payload.statusText || ""));

  if (payload.mailtos && payload.mailtos.length) {
    const mailBox = el("div", {
      marginTop: "8px",
      padding: "8px",
      background: "#1e3a8a",
      borderRadius: "6px",
      fontSize: "12px",
      color: "#ffffff",
    });
    mailBox.appendChild(document.createTextNode("Email 申請："));
    payload.mailtos.forEach((m, i) => {
      if (i > 0) mailBox.appendChild(document.createTextNode(", "));
      const a = el("a", { color: "#93c5fd", textDecoration: "underline" }, m);
      a.href = m;
      mailBox.appendChild(a);
    });
    body.appendChild(mailBox);
  }

  if (payload.notes && payload.notes.length) {
    const ul = el("ul", { margin: "8px 0 0", paddingLeft: "18px", color: "#fcd34d", fontSize: "12px" });
    payload.notes.forEach((n) => ul.appendChild(el("li", null, n)));
    body.appendChild(ul);
  }

  const inputStyle = {
    width: "100%",
    boxSizing: "border-box",
    padding: "6px",
    borderRadius: "6px",
    border: "1px solid #4b5563",
    background: "#1f2937",
    color: "#f9fafb",
    fontSize: "12px",
  };

  (payload.prompts || []).forEach((item, idx) => {
    const card = el("div", {
      marginTop: "8px",
      padding: "8px",
      background: "#1f2937",
      borderRadius: "8px",
      border: "1px solid #374151",
    });
    const labelRow = el("div", { fontWeight: "600", marginBottom: "4px", color: "#fde68a" }, `${idx + 1}. ${item.label || item.uid}`);
    if (item.required) {
      labelRow.appendChild(el("span", { color: "#fca5a5" }, " *必填"));
    }
    card.appendChild(labelRow);

    let ctrl;
    if (item.is_file) {
      ctrl = el("select", inputStyle);
      const defOpt = el("option", null, "-- 選擇雲端硬碟檔案 (或手動於網頁選取) --");
      defOpt.value = "";
      ctrl.appendChild(defOpt);
      (payload.documents || []).forEach((d) => {
        const opt = el("option", null, `${d.type}: ${d.name}`);
        opt.value = d.path;
        ctrl.appendChild(opt);
      });
    } else if (item.options && item.options.length) {
      ctrl = el("select", inputStyle);
      const defOpt = el("option", null, "-- 請選擇 --");
      defOpt.value = "";
      ctrl.appendChild(defOpt);
      item.options.forEach((o) => {
        const opt = el("option", null, o);
        opt.value = o;
        if (o === item.draft) opt.selected = true;
        ctrl.appendChild(opt);
      });
    } else if (item.is_open_text) {
      ctrl = el("textarea", Object.assign({}, inputStyle, { resize: "vertical" }));
      ctrl.rows = 3;
      ctrl.placeholder = "輸入回答...";
      ctrl.value = item.draft || "";
    } else {
      ctrl = el("input", inputStyle);
      ctrl.type = "text";
      ctrl.placeholder = "輸入內容（留空則略過）";
      ctrl.value = item.draft || "";
    }
    ctrl.setAttribute("data-hud-input", item.uid);
    card.appendChild(ctrl);

    if (!item.is_file && !item.is_open_text) {
      const saveLabel = el("label", {
        display: "flex",
        alignItems: "center",
        gap: "6px",
        marginTop: "4px",
        fontSize: "11px",
        color: "#d1d5db",
        cursor: "pointer",
      });
      const chk = el("input");
      chk.type = "checkbox";
      chk.checked = true;
      chk.setAttribute("data-hud-save", item.uid);
      saveLabel.appendChild(chk);
      saveLabel.appendChild(document.createTextNode("存回 profile.yaml 供下次使用"));
      card.appendChild(saveLabel);
    }
    body.appendChild(card);
  });

  const actionsRow = el("div", { display: "flex", flexWrap: "wrap", gap: "6px", marginTop: "10px" });
  const makeActBtn = (act, label, bg) => {
    const b = el("button", {
      padding: "7px 10px",
      border: "none",
      borderRadius: "6px",
      background: bg,
      color: "#ffffff",
      fontWeight: "600",
      fontSize: "12px",
      cursor: "pointer",
    }, label);
    b.type = "button";
    b.setAttribute("data-hud-act", act);
    b.addEventListener("click", () => {
      const inputs = {};
      root.querySelectorAll("[data-hud-input]").forEach((node) => {
        const uid = node.getAttribute("data-hud-input");
        const saveEl = root.querySelector(`[data-hud-save="${CSS.escape(uid)}"]`);
        inputs[uid] = {
          value: (node.value || "").trim(),
          save: saveEl ? Boolean(saveEl.checked) : false,
        };
      });
      window.__hkAutofillAction = { type: act, inputs };
    });
    return b;
  };

  if (payload.showApplyNext) {
    actionsRow.appendChild(makeActBtn("apply_next", "套用並下一步", "#059669"));
  }
  const hasPrompts = Boolean(payload.prompts && payload.prompts.length);
  actionsRow.appendChild(makeActBtn("apply_rescan", hasPrompts ? "套用並重掃" : "重掃此頁", "#2563eb"));
  actionsRow.appendChild(makeActBtn("applied", "已申請 → 下一職缺", "#0d9488"));
  actionsRow.appendChild(makeActBtn("skip", "跳過", "#4b5563"));
  actionsRow.appendChild(makeActBtn("quit", "結束", "#991b1b"));
  body.appendChild(actionsRow);

  toggleBtn.addEventListener("click", () => {
    const collapsed = body.style.display === "none";
    body.style.display = collapsed ? "block" : "none";
    toggleBtn.textContent = collapsed ? "縮小" : "展開";
  });

  frag.appendChild(body);
  root.replaceChildren(frag);
  return true;
}"""


@dataclass
class ActionButton:
    bid: str
    text: str
    tag: str
    frame_index: int


@dataclass
class PageInspection:
    fields: List[FormField]
    frame_map: Dict[int, Any]
    has_submit: bool
    next_button: Optional[ActionButton]
    apply_button: Optional[ActionButton]
    mailto_links: List[str]
    blocked_cue: bool
    page_text_hint: str = ""


def classify_action_buttons(buttons: List[ActionButton]) -> Tuple[bool, Optional[ActionButton], Optional[ActionButton]]:
    """Identify submit vs intermediate 'Save & Continue / Next' vs 'Apply Now' buttons."""
    has_submit = False
    next_btn: Optional[ActionButton] = None
    apply_btn: Optional[ActionButton] = None

    for btn in buttons:
        txt = btn.text.strip()
        if not txt or _EXCLUDE_NAV_RE.search(txt):
            continue
        if _SUBMIT_BTN_RE.search(txt):
            has_submit = True
            continue
        if _NEXT_BTN_RE.search(txt):
            # Prefer explicit "Save and Continue" / "Save & Next" over generic "Continue".
            if next_btn is None or re.search(r"save", txt, re.I):
                next_btn = btn
            continue
        if _APPLY_LINK_RE.search(txt) and apply_btn is None:
            apply_btn = btn

    return has_submit, next_btn, apply_btn


def should_auto_advance(
    inspection: PageInspection,
    resolutions: List[FieldResolution],
    fields: List[FormField],
    manual_notes: List[str],
    dry_run: bool,
    already_attempted_sig: Optional[str],
    current_sig: str,
) -> bool:
    """Return True only when an intermediate wizard page can safely advance automatically."""
    if dry_run or inspection.blocked_cue or inspection.has_submit or inspection.next_button is None:
        return False
    if manual_notes:
        return False
    if already_attempted_sig == current_sig:
        return False

    field_by_uid = {f.uid: f for f in fields}
    for res in resolutions:
        f = field_by_uid[res.uid]
        if res.status in ("special", "llm_draft"):
            return False
        if res.status == "missing" and (f.required or f.is_file):
            return False
    return True


def page_state_signature(url: str, fields: List[FormField]) -> str:
    """Compact signature to detect whether a page actually transitioned after clicking Next."""
    names = ",".join(f"{f.cache_signature}:{'1' if f.current_value else '0'}" for f in fields[:30])
    return f"{url}|{len(fields)}|{names}"


def _inspect_page(page: Any) -> PageInspection:
    fields: List[FormField] = []
    buttons: List[ActionButton] = []
    frame_map: Dict[int, Any] = {}

    for idx, frame in enumerate(page.frames):
        frame_map[idx] = frame
        try:
            raw_fields = frame.evaluate(_EXTRACT_FIELDS_JS, idx)
            for item in raw_fields or []:
                fields.append(FormField(**item))
        except Exception:
            pass
        try:
            raw_btns = frame.evaluate(_SCAN_BUTTONS_JS, idx)
            for item in raw_btns or []:
                buttons.append(ActionButton(**item))
        except Exception:
            pass

    try:
        meta = page.evaluate(
            """() => {
              const text = (document.body?.innerText || "").slice(0, 6000);
              const mailtos = Array.from(document.querySelectorAll("a[href^='mailto:']"))
                .map((a) => a.getAttribute("href"))
                .filter(Boolean);
              return { text, mailtos };
            }"""
        )
    except Exception:
        meta = {"text": "", "mailtos": []}

    has_submit, next_btn, apply_btn = classify_action_buttons(buttons)
    blocked_cue = bool(_WAF_OR_CAPTCHA_RE.search(meta.get("text") or ""))
    return PageInspection(
        fields=fields,
        frame_map=frame_map,
        has_submit=has_submit,
        next_button=next_btn,
        apply_button=apply_btn,
        mailto_links=list(dict.fromkeys(meta.get("mailtos") or [])),
        blocked_cue=blocked_cue,
    )


def _highlight_attention_fields(
    fields: List[FormField],
    resolutions: List[FieldResolution],
    frame_map: Dict[int, Any],
) -> None:
    """Outline fields that need user attention directly on the page."""
    field_by_uid = {f.uid: f for f in fields}
    for res in resolutions:
        f = field_by_uid[res.uid]
        if res.status not in ("missing", "special", "llm_draft"):
            continue
        if res.status == "missing" and not f.required and not f.label:
            continue
        frame = frame_map.get(f.frame_index)
        if not frame:
            continue
        color = "#ef4444" if res.status == "special" or f.required else "#f59e0b"
        try:
            frame.locator(f'[data-hk-autofill-uid="{f.uid}"]').first.evaluate(
                f"(el) => {{ el.style.outline = '2px solid {color}'; el.style.outlineOffset = '2px'; }}"
            )
        except Exception:
            pass


def _prepare_llm_drafts(
    fields: List[FormField],
    resolutions: List[FieldResolution],
    job: JobTarget,
    bundle: ApplicantBundle,
    llm: LocalLLMClient,
) -> None:
    """Generate offline LLM drafts for unresolved open-ended textareas."""
    if not llm.available:
        return
    field_by_uid = {f.uid: f for f in fields}
    profile_flat = bundle.get_flat_fields()
    for res in resolutions:
        f = field_by_uid[res.uid]
        if res.status == "missing" and f.is_open_text:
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
        if res.status in ("already_filled", "missing", "llm_draft") or res.value is None:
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
            manual_notes.append(f"{f.descriptor or f.uid}: 自動填入失敗 ({exc.__class__.__name__})，請在網頁手動輸入")

    return applied_count, manual_notes


def _build_hud_prompts(
    fields: List[FormField],
    resolutions: List[FieldResolution],
) -> Tuple[List[Dict[str, Any]], Dict[str, FieldResolution]]:
    field_by_uid = {f.uid: f for f in fields}
    prompts: List[Dict[str, Any]] = []
    prompt_res_map: Dict[str, FieldResolution] = {}

    for res in resolutions:
        f = field_by_uid[res.uid]
        if res.status == "llm_draft":
            prompts.append(
                {
                    "uid": f.uid,
                    "label": f.descriptor or f.uid,
                    "required": f.required,
                    "is_file": False,
                    "is_open_text": True,
                    "options": [],
                    "draft": res.value or "",
                }
            )
            prompt_res_map[f.uid] = res
        elif res.status == "missing" and (f.required or f.is_file or f.label):
            prompts.append(
                {
                    "uid": f.uid,
                    "label": f.descriptor or f.uid,
                    "required": f.required,
                    "is_file": f.is_file,
                    "is_open_text": f.is_open_text,
                    "options": f.options[:30],
                    "draft": "",
                }
            )
            prompt_res_map[f.uid] = res

    return prompts, prompt_res_map


def _apply_hud_inputs(
    hud_inputs: Dict[str, Dict[str, Any]],
    fields: List[FormField],
    prompt_res_map: Dict[str, FieldResolution],
    url: str,
    bundle: ApplicantBundle,
    cache: DomainFieldCache,
    frame_map: Dict[int, Any],
) -> None:
    """Apply values entered in the browser HUD to the page DOM and optionally save to profile."""
    field_by_uid = {f.uid: f for f in fields}
    to_write_fields: List[FormField] = []
    to_write_res: List[FieldResolution] = []

    for uid, entry in hud_inputs.items():
        val = str(entry.get("value") or "").strip()
        if not val or uid not in field_by_uid or uid not in prompt_res_map:
            continue
        f = field_by_uid[uid]
        res = prompt_res_map[uid]
        new_res = FieldResolution(
            uid=uid,
            status="matched",
            value=val,
            profile_key=res.profile_key,
            doc_type=res.doc_type,
        )
        to_write_fields.append(f)
        to_write_res.append(new_res)

        if entry.get("save") and not f.is_file and not f.is_open_text:
            save_key = res.profile_key or (
                f"qa.{re.sub(r'[^a-z0-9]+', '_', (f.label or f.name or f.uid).lower()).strip('_')[:40]}"
            )
            bundle.update_field(save_key, val, save=True)
            cache.set(url, f, save_key)
        elif f.is_file:
            for dtype, path in bundle.documents.items():
                if str(path) == val:
                    cache.set(url, f, f"doc:{dtype}")
                    break

    if to_write_fields:
        _apply_resolutions(to_write_fields, to_write_res, frame_map)


def _click_button(btn: ActionButton, frame_map: Dict[int, Any]) -> bool:
    frame = frame_map.get(btn.frame_index)
    if not frame:
        return False
    try:
        frame.locator(f'[data-hk-autofill-btn="{btn.bid}"]').first.click(timeout=8000)
        return True
    except Exception:
        return False


def _select_hud_frame(page: Any) -> Any:
    """Pick the main renderable frame (handling <frameset> portals like PeopleSoft)."""
    try:
        is_frameset = page.evaluate("() => Boolean(document.body && document.body.tagName === 'FRAMESET')")
        if not is_frameset:
            return page.main_frame
    except Exception:
        return page.main_frame

    best_frame = None
    best_area = -1
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        try:
            area = frame.evaluate(
                """() => {
                  if (!document.body || document.body.tagName === 'FRAMESET') return -1;
                  return (window.innerWidth || 0) * (window.innerHeight || 0);
                }"""
            )
            if isinstance(area, (int, float)) and area > best_area:
                best_area = area
                best_frame = frame
        except Exception:
            continue
    return best_frame or page.main_frame


def _render_hud_with_retry(hud_frame: Any, hud_payload: Dict[str, Any]) -> bool:
    for attempt in range(3):
        try:
            rendered = hud_frame.evaluate(_HUD_RENDER_JS, hud_payload)
            if rendered:
                return True
        except Exception as exc:
            if attempt == 2:
                _CONSOLE.print(f"[yellow][hud] 注入失敗 ({exc.__class__.__name__}): {exc}[/yellow]")
        time.sleep(0.4)
    return False


def _wait_for_hud_or_navigation(
    context: Any,
    page: Any,
    hud_frame: Any,
    hud_payload: Dict[str, Any],
    tagged_uids: List[str],
    all_fields_count: int = 0,
    had_password: bool = False,
) -> Dict[str, Any]:
    """Render the in-browser HUD and wait for HUD action, new tab, login/modal change, or navigation."""
    start_url = page.url
    start_frame_urls = [f.url for f in page.frames]
    known_pages = [p for p in context.pages if not p.is_closed()]
    nav_state = {"changed": False}

    def _on_frame_navigated(frame: Any) -> None:
        if frame == page.main_frame or frame == hud_frame:
            nav_state["changed"] = True

    page.on("framenavigated", _on_frame_navigated)
    try:
        if not _render_hud_with_retry(hud_frame, hud_payload):
            # Fallback if page cannot run JS (e.g. browser error page, frameset without body, or PDF viewer).
            _CONSOLE.print("[yellow][hud] 無法在此頁面顯示 HUD，改由終端確認：[/yellow]")
            ans = input("[Enter] 重試掃描 | [a] 已申請 | [s] 跳過 | [q] 結束: ").strip().lower()
            return {"a": {"type": "applied"}, "s": {"type": "skip"}, "q": {"type": "quit"}}.get(ans, {"type": "rescan"})

        _CONSOLE.print(f"[dim][hud] 已顯示控制面板（{hud_payload['statusText']}）[/dim]")

        while True:
            live_pages = [p for p in context.pages if not p.is_closed()]
            new_pages = [p for p in live_pages if p not in known_pages]
            if new_pages:
                target_page = new_pages[-1]
                _CONSOLE.print("[cyan][browser] 偵測到新分頁，切換過去...[/cyan]")
                try:
                    target_page.wait_for_load_state("domcontentloaded", timeout=8000)
                except Exception:
                    pass
                time.sleep(0.8)
                return {"type": "switch_page", "page": target_page}

            if page.is_closed():
                if live_pages:
                    return {"type": "switch_page", "page": live_pages[-1]}
                return {"type": "quit"}

            if nav_state["changed"] or page.url != start_url:
                _CONSOLE.print(f"[cyan][nav] 偵測到頁面跳轉／重新整理，等待載入後重掃：{page.url}[/cyan]")
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=8000)
                except Exception:
                    pass
                time.sleep(0.9)
                return {"type": "rescan"}

            cur_frame_urls = [f.url for f in page.frames]
            if cur_frame_urls != start_frame_urls:
                _CONSOLE.print("[cyan][nav] 偵測到子框架 (iframe) 切換，重新掃描...[/cyan]")
                time.sleep(0.8)
                return {"type": "rescan"}

            try:
                state = hud_frame.evaluate(
                    """(info) => {
                      if (window.__hkAutofillAction) {
                        const act = window.__hkAutofillAction;
                        window.__hkAutofillAction = null;
                        return { kind: "action", action: act };
                      }
                      if (!document.getElementById("__hk_autofill_hud")) {
                        return { kind: "hud_missing" };
                      }
                      if (info.expectedUids.length > 0) {
                        const firstPresent = document.querySelector(`[data-hk-autofill-uid="${info.expectedUids[0]}"]`);
                        if (!firstPresent) return { kind: "dom_changed" };
                      }
                      const controls = Array.from(document.querySelectorAll("input, select, textarea")).filter((el) => {
                        if (el.closest("#__hk_autofill_hud") || el.disabled) return false;
                        const t = (el.getAttribute("type") || "").toLowerCase();
                        if (t === "hidden") return false;
                        if (t === "file") return true;
                        const st = window.getComputedStyle(el);
                        if (st.display === "none" || st.visibility === "hidden") return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                      });
                      if (controls.length !== info.hudFieldCount) {
                        return { kind: "dom_changed" };
                      }
                      const hasPwd = controls.some((el) => (el.getAttribute("type") || "").toLowerCase() === "password");
                      if (info.hadPassword && !hasPwd) {
                        return { kind: "dom_changed" };
                      }
                      return { kind: "idle" };
                    }""",
                    {
                        "expectedUids": tagged_uids[:1],
                        "hudFieldCount": len(tagged_uids),
                        "hadPassword": had_password,
                    },
                )
            except Exception:
                time.sleep(0.7)
                return {"type": "rescan"}

            kind = state.get("kind")
            if kind == "action":
                return state["action"]
            if kind in ("dom_changed", "hud_missing"):
                _CONSOLE.print("[cyan][nav] 偵測到表單或登入狀態變化，重新掃描...[/cyan]")
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                time.sleep(0.8)
                return {"type": "rescan"}

            time.sleep(0.35)
    finally:
        try:
            page.remove_listener("framenavigated", _on_frame_navigated)
        except Exception:
            pass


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
            ctx = pw.chromium.launch_persistent_context(**kwargs)
            ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            return ctx
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Unable to launch Chrome/Edge/Chromium: {last_err}")


def run_interactive_session(
    jobs: List[JobTarget],
    bundle: ApplicantBundle,
    config: AutofillConfig,
    dry_run: bool = False,
) -> None:
    """Walk through shortlisted jobs using an in-browser HUD and auto Save & Continue."""
    from playwright.sync_api import sync_playwright

    cache = DomainFieldCache(config.cache_path)
    llm = LocalLLMClient(config.llm)
    if config.llm.backend == "ollama":
        if llm.probe():
            _CONSOLE.print(f"[green][llm] Ollama 就緒 ({config.llm.model})[/green]")
        else:
            _CONSOLE.print(f"[yellow][llm] {llm.disabled_reason}；改用規則與快取模式[/yellow]")

    doc_payload = [{"type": k, "name": v.name, "path": str(v)} for k, v in bundle.documents.items()]
    _CONSOLE.print(f"[cyan][browser] 正在啟動瀏覽器 ({config.browser_profile_dir})...[/cyan]")

    with sync_playwright() as pw:
        context = _launch_context(pw, config)
        page = context.pages[0] if context.pages else context.new_page()
        _CONSOLE.print("[green][browser] 瀏覽器已就緒[/green]")

        try:
            for idx, job in enumerate(jobs, start=1):
                _CONSOLE.rule(f"[{idx}/{len(jobs)}] {job.source} | {job.title}")
                # Print raw URL on one logical line without Rich hard-wrapping so terminal links don't break.
                print(f"URL: {job.url}", flush=True)
                _CONSOLE.print("[dim][nav] 正在開啟職缺網頁...[/dim]")
                try:
                    page.goto(job.url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_load_state("networkidle", timeout=2500)
                except Exception as exc:
                    _CONSOLE.print(f"[yellow][nav] 頁面載入逾時或中斷，仍嘗試掃描目前畫面 ({exc.__class__.__name__})[/yellow]")
                last_auto_next_sig: Optional[str] = None

                while True:
                    _CONSOLE.print(f"[dim][scan] 掃描頁面中 ({page.url})...[/dim]")
                    inspection = _inspect_page(page)
                    _CONSOLE.print(
                        f"[dim][scan] 偵測到 {len(inspection.fields)} 個表單欄位 (frames={len(inspection.frame_map)}, "
                        f"submit={inspection.has_submit}, next={inspection.next_button.text if inspection.next_button else None}, "
                        f"blocked={inspection.blocked_cue})[/dim]"
                    )
                    manual_notes: List[str] = []
                    prompts: List[Dict[str, Any]] = []
                    prompt_res_map: Dict[str, FieldResolution] = {}
                    applied_count = 0
                    resolutions: List[FieldResolution] = []

                    if inspection.blocked_cue:
                        status_text = "偵測到人機驗證 / WAF / 登入提示，請直接在網頁完成後繼續。"
                        tone = "warn"
                    elif inspection.fields:
                        resolutions = resolve_page_fields(
                            inspection.fields,
                            page.url,
                            job,
                            bundle,
                            cache,
                            llm,
                        )
                        _prepare_llm_drafts(inspection.fields, resolutions, job, bundle, llm)

                        if not dry_run:
                            applied_count, manual_notes = _apply_resolutions(
                                inspection.fields,
                                resolutions,
                                inspection.frame_map,
                            )
                            _highlight_attention_fields(inspection.fields, resolutions, inspection.frame_map)

                        _CONSOLE.print(f"[green][fill] 已自動填入 {applied_count} 個欄位[/green]")
                        current_sig = page_state_signature(page.url, inspection.fields)
                        if should_auto_advance(
                            inspection,
                            resolutions,
                            inspection.fields,
                            manual_notes,
                            dry_run=dry_run,
                            already_attempted_sig=last_auto_next_sig,
                            current_sig=current_sig,
                        ):
                            _CONSOLE.print(
                                f"[cyan][nav] 自動點擊「{inspection.next_button.text}」前往下一步...[/cyan]"
                            )
                            last_auto_next_sig = current_sig
                            if _click_button(inspection.next_button, inspection.frame_map):
                                try:
                                    page.wait_for_load_state("domcontentloaded", timeout=10000)
                                except Exception:
                                    pass
                                time.sleep(1.2)
                                continue
                            manual_notes.append(f"無法自動點擊「{inspection.next_button.text}」，請手動點擊下一步。")

                        if last_auto_next_sig == current_sig and inspection.next_button is not None:
                            manual_notes.append("已嘗試自動按 Save & Continue 但頁面未前進，請檢查網頁驗證或必填欄位。")

                        prompts, prompt_res_map = _build_hud_prompts(inspection.fields, resolutions)
                        if inspection.has_submit:
                            status_text = f"送出前預覽：已填 {applied_count} 欄（偵測到送出按鈕，請核對後親手送出）"
                            tone = "submit"
                        elif prompts or manual_notes:
                            status_text = f"已填 {applied_count} 欄；尚有項目需補資料或確認"
                            tone = "warn"
                        else:
                            status_text = f"已自動填入 {applied_count} 個欄位"
                            tone = "ok"
                    elif inspection.mailto_links:
                        status_text = "此職缺採 Email 申請（無網頁表單）"
                        tone = "info"
                    elif inspection.apply_button:
                        status_text = f"職缺說明頁（可點擊網頁上的「{inspection.apply_button.text}」開始申請）"
                        tone = "info"
                    else:
                        status_text = "此頁尚未偵測到表單欄位（可能需先登入或點擊申請按鈕）"
                        tone = "info"

                    hud_payload = {
                        "index": idx,
                        "total": len(jobs),
                        "source": job.source,
                        "title": job.title,
                        "jobUrl": job.url,
                        "statusText": status_text,
                        "tone": tone,
                        "prompts": prompts,
                        "notes": manual_notes,
                        "mailtos": inspection.mailto_links,
                        "documents": doc_payload,
                        "showApplyNext": bool(inspection.next_button and not inspection.has_submit),
                    }
                    hud_frame = _select_hud_frame(page)
                    hud_frame_idx = next((i for i, f in inspection.frame_map.items() if f == hud_frame), 0)
                    hud_frame_uids = [f.uid for f in inspection.fields if f.frame_index == hud_frame_idx]
                    had_password = any(f.input_type == "password" for f in inspection.fields)
                    action = _wait_for_hud_or_navigation(
                        context,
                        page,
                        hud_frame,
                        hud_payload,
                        hud_frame_uids,
                        all_fields_count=len(inspection.fields),
                        had_password=had_password,
                    )
                    act_type = action.get("type")

                    if act_type == "switch_page" and action.get("page") is not None:
                        page = action["page"]
                        try:
                            page.bring_to_front()
                        except Exception:
                            pass
                        continue
                    if act_type in ("apply_rescan", "apply_next"):
                        _apply_hud_inputs(
                            action.get("inputs") or {},
                            inspection.fields,
                            prompt_res_map,
                            page.url,
                            bundle,
                            cache,
                            inspection.frame_map,
                        )
                        if act_type == "apply_next" and inspection.next_button:
                            _click_button(inspection.next_button, inspection.frame_map)
                            try:
                                page.wait_for_load_state("domcontentloaded", timeout=10000)
                            except Exception:
                                pass
                            time.sleep(1.0)
                        continue
                    if act_type == "applied":
                        record_application_status(config.applied_path, job, status="applied")
                        _CONSOLE.print(f"[green]已記錄為 applied -> {config.applied_path}[/green]")
                        break
                    if act_type == "skip":
                        record_application_status(config.applied_path, job, status="skipped")
                        break
                    if act_type == "quit":
                        return
        finally:
            context.close()
