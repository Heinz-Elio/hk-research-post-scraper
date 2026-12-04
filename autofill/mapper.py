"""Rule-based, domain-cached, and local-LLM field resolution."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from autofill.llm import LocalLLMClient, map_fields_with_llm
from autofill.profile import ApplicantBundle
from autofill.shortlist import JobTarget

_PLATFORM_SUFFIXES = (
    "taleo.net",
    "pageuppeople.com",
    "oraclecloud.com",
    "csod.com",
    "workday.com",
    "myworkdayjobs.com",
)


@dataclass
class FormField:
    """Normalized representation of a visible form control extracted from the DOM."""

    uid: str
    tag: str
    input_type: str = "text"
    name: str = ""
    dom_id: str = ""
    label: str = ""
    placeholder: str = ""
    aria_label: str = ""
    required: bool = False
    options: List[str] = field(default_factory=list)
    current_value: str = ""
    accept: str = ""
    frame_index: int = 0

    @property
    def is_file(self) -> bool:
        return self.tag == "input" and self.input_type == "file"

    @property
    def is_open_text(self) -> bool:
        return self.tag == "textarea"

    @property
    def descriptor(self) -> str:
        parts = [self.label, self.aria_label, self.placeholder, self.name, self.dom_id]
        return " | ".join(p.strip() for p in parts if p and p.strip())

    @property
    def cache_signature(self) -> str:
        anchor = (self.label or self.name or self.dom_id or self.placeholder).strip().lower()
        anchor = re.sub(r"\s+", " ", anchor)
        return f"{self.tag}:{self.input_type}:{anchor}"


@dataclass
class FieldResolution:
    """Decision on how to handle a single form field."""

    uid: str
    status: str  # matched, cached, llm_mapped, llm_draft, missing, special, already_filled
    value: Optional[str] = None
    profile_key: Optional[str] = None
    doc_type: Optional[str] = None
    reason: str = ""


_RULE_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("personal.email", re.compile(r"\b(e-?mail)\b|電郵|郵箱", re.I)),
    ("personal.phone", re.compile(r"\b(phone|mobile|tel(?:ephone)?|contact\s*no\.?)\b|電話|手機", re.I)),
    ("personal.title", re.compile(r"\b(salutation|title|prefix)\b|稱謂", re.I)),
    ("personal.first_name", re.compile(r"\b(first\s*name|given\s*names?|forename)\b|名字", re.I)),
    ("personal.last_name", re.compile(r"\b(last\s*name|family\s*name|surname)\b|姓氏", re.I)),
    ("personal.chinese_name", re.compile(r"\bchinese\s*name\b|中文姓名", re.I)),
    ("personal.full_name", re.compile(r"\b(full\s*name|applicant\s*name|your\s*name)\b|^name$|姓名", re.I)),
    ("personal.address", re.compile(r"\b(street\s*address|mailing\s*address|address\s*line|address)\b|通訊地址|地址", re.I)),
    ("personal.city", re.compile(r"\b(city|town|district)\b|城市|地區", re.I)),
    ("personal.country", re.compile(r"\b(country|country/region)\b|國家", re.I)),
    ("personal.nationality", re.compile(r"\b(nationality|citizenship)\b|國籍", re.I)),
    ("personal.hk_work_authorized", re.compile(r"\b(legally\s+authorized|eligible\s+to\s+work|right\s+to\s+work|work\s+in\s+hong\s+kong)\b", re.I)),
    ("personal.require_visa", re.compile(r"\b(visa\s+sponsor|work\s+visa|require\s+sponsorship)\b", re.I)),
    ("links.linkedin", re.compile(r"\blinkedin\b", re.I)),
    ("links.github", re.compile(r"\bgithub\b", re.I)),
    ("links.scholar", re.compile(r"\bgoogle\s*scholar\b|\bscholar\b", re.I)),
    ("links.orcid", re.compile(r"\borcid\b", re.I)),
    ("links.website", re.compile(r"\b(website|homepage|portfolio|personal\s+url)\b|個人網站", re.I)),
    ("education.degree", re.compile(r"\b(highest\s*degree|degree\s*level|qualification|academic\s*level)\b|學歷|學位", re.I)),
    ("education.institution", re.compile(r"\b(university|institution|school\s*name|alma\s*mater)\b|畢業院校|大學", re.I)),
    ("education.major", re.compile(r"\b(major|field\s*of\s*study|discipline|programme)\b|主修|專業", re.I)),
    ("education.gpa", re.compile(r"\bgpa\b|\bgrade\s*point\b", re.I)),
    ("education.graduation_year", re.compile(r"\b(graduation\s*year|year\s*graduated|completion\s*year)\b|畢業年份", re.I)),
    ("experience.current_title", re.compile(r"\b(current\s*(?:job\s*)?title|present\s*position|current\s*role)\b|現職", re.I)),
    ("experience.current_employer", re.compile(r"\b(current\s*employer|present\s*employer|current\s*organization)\b", re.I)),
    ("experience.years", re.compile(r"\b(years\s*of\s*(?:relevant\s*)?experience)\b|工作年資", re.I)),
    ("availability.notice_period", re.compile(r"\b(notice\s*period|availability|when\s+can\s+you\s+start)\b|到職時間|通知期", re.I)),
    ("availability.earliest_start", re.compile(r"\b(earliest\s*start\s*date|available\s*date|start\s*date)\b", re.I)),
    ("compensation.expected_salary", re.compile(r"\b(expected\s*salary|salary\s*expectation|desired\s*salary)\b|期望薪酬", re.I)),
    ("application.referral_source", re.compile(r"\b(how\s+did\s+you\s+hear|source\s+of\s+application|referred\s+by)\b|得知途徑", re.I)),
    ("application.consent", re.compile(r"\b(privacy\s*policy|personal\s*data|declaration|agree|consent|confirm)\b|聲明|同意", re.I)),
]

_DOC_FIELD_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("cv", re.compile(r"\b(cv|resume|curriculum\s*vitae)\b|履歷", re.I)),
    ("cover_letter", re.compile(r"\b(cover\s*letter|application\s*letter|motivation)\b|求職信", re.I)),
    ("transcript", re.compile(r"\b(transcript|academic\s*record)\b|成績單", re.I)),
    ("certificate", re.compile(r"\b(certificate|diploma|degree\s*cert)\b|證書|學位證明", re.I)),
    ("reference", re.compile(r"\b(reference|recommendation)\b|推薦信", re.I)),
    ("publication", re.compile(r"\b(publication|writing\s*sample|paper)\b|著作", re.I)),
]

_SPECIAL_PATTERNS = re.compile(
    r"\b(captcha|recaptcha|turnstile|verification\s*code|otp|one-time\s*password|password)\b|驗證碼|密碼",
    re.I,
)


def domain_cache_key(url: str) -> str:
    """Group shared ATS platforms (Taleo, PageUp, Oracle, CSOD) under one cache key."""
    host = (urlparse(url).netloc or "").lower().split(":")[0]
    for suffix in _PLATFORM_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return suffix
    return host or "unknown"


class DomainFieldCache:
    """Persistent mapping cache from (platform_or_host, field_signature) -> profile_key."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: Dict[str, Dict[str, str]] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = {str(k): dict(v) for k, v in loaded.items() if isinstance(v, dict)}
            except (json.JSONDecodeError, OSError):
                self.data = {}

    def get(self, url: str, field_obj: FormField) -> Optional[str]:
        host_key = domain_cache_key(url)
        return self.data.get(host_key, {}).get(field_obj.cache_signature)

    def set(self, url: str, field_obj: FormField, profile_key: str) -> None:
        host_key = domain_cache_key(url)
        bucket = self.data.setdefault(host_key, {})
        bucket[field_obj.cache_signature] = profile_key
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")


def match_option(raw_value: str, options: List[str]) -> Optional[str]:
    """Match a profile value against available <select> / radio options safely."""
    if not options:
        return raw_value
    target = raw_value.strip().lower()
    if not target:
        return None

    # Normalize boolean aliases for Yes/No dropdowns.
    bool_aliases = {
        "true": "yes",
        "false": "no",
        "y": "yes",
        "n": "no",
        "是": "yes",
        "否": "no",
    }
    normalized = bool_aliases.get(target, target)

    for opt in options:
        if opt.strip().lower() in (target, normalized):
            return opt

    for opt in options:
        low = opt.strip().lower()
        if not low or low.startswith("select") or low.startswith("--") or low == "please select":
            continue
        if target in low or normalized in low or low in target:
            return opt
    return None


def _resolve_profile_value(
    profile_key: str,
    profile_flat: Dict[str, str],
    field_obj: FormField,
) -> Optional[str]:
    val = profile_flat.get(profile_key)
    if not val and profile_key == "personal.full_name":
        first = profile_flat.get("personal.first_name", "")
        last = profile_flat.get("personal.last_name", "")
        combined = f"{first} {last}".strip()
        val = combined or None
    if not val:
        return None
    if field_obj.options:
        return match_option(val, field_obj.options)
    return val


def match_field_by_rule(field_obj: FormField) -> Optional[str]:
    """Return canonical profile key or document type for a field, if unambiguously matched."""
    text = field_obj.descriptor
    if not text:
        return None

    if field_obj.is_file:
        for doc_type, pattern in _DOC_FIELD_PATTERNS:
            if pattern.search(text):
                return f"doc:{doc_type}"
        return None

    # Avoid misclassifying long open-ended prompts as short contact fields.
    if field_obj.is_open_text and len(field_obj.label) > 65:
        return None

    for profile_key, pattern in _RULE_PATTERNS:
        if pattern.search(text):
            return profile_key
    return None


def resolve_page_fields(
    fields: List[FormField],
    url: str,
    job: JobTarget,
    bundle: ApplicantBundle,
    cache: DomainFieldCache,
    llm: Optional[LocalLLMClient] = None,
) -> List[FieldResolution]:
    """Resolve all form fields on the current page via rules -> cache -> local LLM."""
    profile_flat = bundle.get_flat_fields()
    resolutions: Dict[str, FieldResolution] = {}
    unknown_fields: List[FormField] = []

    for f in fields:
        if _SPECIAL_PATTERNS.search(f.descriptor) or f.input_type == "password":
            resolutions[f.uid] = FieldResolution(
                uid=f.uid,
                status="special",
                reason="Login, password, or verification field requires manual handling.",
            )
            continue

        if f.current_value and not f.is_file and f.input_type not in ("checkbox", "radio"):
            resolutions[f.uid] = FieldResolution(
                uid=f.uid,
                status="already_filled",
                value=f.current_value,
            )
            continue

        rule_key = match_field_by_rule(f)
        if rule_key:
            if rule_key.startswith("doc:"):
                doc_type = rule_key.split(":", 1)[1]
                doc_path = bundle.documents.get(doc_type)
                if doc_path:
                    resolutions[f.uid] = FieldResolution(
                        uid=f.uid,
                        status="matched",
                        value=str(doc_path),
                        doc_type=doc_type,
                    )
                else:
                    resolutions[f.uid] = FieldResolution(
                        uid=f.uid,
                        status="missing",
                        doc_type=doc_type,
                        reason=f"Missing '{doc_type}' document in Drive folder.",
                    )
                continue

            val = _resolve_profile_value(rule_key, profile_flat, f)
            if val is not None:
                resolutions[f.uid] = FieldResolution(
                    uid=f.uid,
                    status="matched",
                    value=val,
                    profile_key=rule_key,
                )
            else:
                resolutions[f.uid] = FieldResolution(
                    uid=f.uid,
                    status="missing",
                    profile_key=rule_key,
                    reason=f"Profile field '{rule_key}' is empty or option did not match.",
                )
            continue

        cached_key = cache.get(url, f)
        if cached_key:
            if cached_key.startswith("doc:"):
                doc_type = cached_key.split(":", 1)[1]
                doc_path = bundle.documents.get(doc_type)
                if doc_path:
                    resolutions[f.uid] = FieldResolution(
                        uid=f.uid,
                        status="cached",
                        value=str(doc_path),
                        doc_type=doc_type,
                    )
                    continue
            else:
                val = _resolve_profile_value(cached_key, profile_flat, f)
                if val is not None:
                    resolutions[f.uid] = FieldResolution(
                        uid=f.uid,
                        status="cached",
                        value=val,
                        profile_key=cached_key,
                    )
                    continue

        unknown_fields.append(f)

    if unknown_fields and llm and llm.available:
        llm_payload = [
            {
                "uid": f.uid,
                "tag": f.tag,
                "type": f.input_type,
                "label": f.label or f.aria_label or f.placeholder or f.name,
                "required": f.required,
                "options": f.options[:25],
            }
            for f in unknown_fields
            if not f.is_file
        ]
        if llm_payload:
            llm_out = map_fields_with_llm(
                llm_payload,
                profile_flat,
                {
                    "title": job.title,
                    "source": job.source,
                    "department": job.department,
                    "project": job.project,
                },
                llm,
            )
            for f in unknown_fields:
                if f.uid in resolutions:
                    continue
                decision = llm_out.get(f.uid)
                if not decision:
                    continue
                status = str(decision.get("status") or "").lower()
                pkey = decision.get("profile_key")
                val = decision.get("value")
                if status == "mapped" and pkey and pkey in profile_flat:
                    resolved_val = _resolve_profile_value(str(pkey), profile_flat, f)
                    if resolved_val is not None:
                        cache.set(url, f, str(pkey))
                        resolutions[f.uid] = FieldResolution(
                            uid=f.uid,
                            status="llm_mapped",
                            value=resolved_val,
                            profile_key=str(pkey),
                        )
                        continue
                if status == "mapped" and val:
                    matched = match_option(str(val), f.options) if f.options else str(val)
                    if matched is not None:
                        resolutions[f.uid] = FieldResolution(
                            uid=f.uid,
                            status="llm_mapped",
                            value=matched,
                        )
                        continue
                if status == "draft" and val:
                    resolutions[f.uid] = FieldResolution(
                        uid=f.uid,
                        status="llm_draft",
                        value=str(val),
                    )

    for f in fields:
        if f.uid not in resolutions:
            resolutions[f.uid] = FieldResolution(
                uid=f.uid,
                status="missing",
                reason="No matching rule, cache entry, or local LLM mapping.",
            )

    return [resolutions[f.uid] for f in fields]
