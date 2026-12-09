"""Offline local LLM integration via Ollama or HuggingFace transformers."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

import requests

from autofill.config import LLMConfig

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")


def extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Parse a JSON object from model output, tolerating markdown code fences."""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = _JSON_BLOCK_RE.search(cleaned)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


class LocalLLMClient:
    """Zero-cost local LLM wrapper supporting Ollama and local transformers."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self._disabled_reason: Optional[str] = None
        self._hf_model = None
        self._hf_tokenizer = None

    @property
    def available(self) -> bool:
        return self.config.backend != "none" and self._disabled_reason is None

    @property
    def disabled_reason(self) -> Optional[str]:
        return self._disabled_reason

    def probe(self) -> bool:
        """Fast startup check so an offline Ollama daemon never stalls form filling."""
        if self.config.backend == "none":
            return False
        if self.config.backend != "ollama":
            return self.available
        base_url = self.config.ollama_url.replace("://localhost:", "://127.0.0.1:")
        try:
            resp = requests.get(f"{base_url}/api/tags", timeout=1.5)
            resp.raise_for_status()
            self.config.ollama_url = base_url
            return True
        except requests.RequestException as exc:
            self._disabled_reason = f"Ollama not reachable ({exc})"
            return False

    def chat(self, system_prompt: str, user_prompt: str, expect_json: bool = False) -> Optional[str]:
        """Send a prompt to the configured local backend, returning text or None."""
        if not self.available:
            return None

        if self.config.backend == "ollama":
            return self._chat_ollama(system_prompt, user_prompt, expect_json=expect_json)
        if self.config.backend == "transformers":
            return self._chat_transformers(system_prompt, user_prompt)

        self._disabled_reason = f"Unsupported LLM backend: {self.config.backend}"
        return None

    def _chat_ollama(self, system_prompt: str, user_prompt: str, expect_json: bool) -> Optional[str]:
        payload: Dict[str, Any] = {
            "model": self.config.model,
            "stream": False,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "options": {"temperature": 0.1},
        }
        if expect_json:
            payload["format"] = "json"
        try:
            resp = requests.post(
                f"{self.config.ollama_url}/api/chat",
                json=payload,
                timeout=self.config.timeout_sec,
            )
            resp.raise_for_status()
            data = resp.json()
            msg = data.get("message") or {}
            return str(msg.get("content") or "").strip() or None
        except requests.RequestException as exc:
            self._disabled_reason = f"Ollama unavailable ({exc})"
            return None

    def _chat_transformers(self, system_prompt: str, user_prompt: str) -> Optional[str]:
        try:
            if self._hf_model is None or self._hf_tokenizer is None:
                import torch
                from transformers import AutoModelForCausalLM, AutoTokenizer

                self._hf_tokenizer = AutoTokenizer.from_pretrained(self.config.model)
                dtype = torch.float16 if torch.cuda.is_available() else torch.float32
                self._hf_model = AutoModelForCausalLM.from_pretrained(
                    self.config.model,
                    torch_dtype=dtype,
                    device_map="auto" if torch.cuda.is_available() else None,
                )

            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if hasattr(self._hf_tokenizer, "apply_chat_template"):
                prompt_text = self._hf_tokenizer.apply_chat_template(
                    messages,
                    tokenize=False,
                    add_generation_prompt=True,
                )
            else:
                prompt_text = f"{system_prompt}\n\n{user_prompt}\n"

            inputs = self._hf_tokenizer(prompt_text, return_tensors="pt")
            device = next(self._hf_model.parameters()).device
            inputs = {k: v.to(device) for k, v in inputs.items()}
            output_ids = self._hf_model.generate(
                **inputs,
                max_new_tokens=self.config.max_new_tokens,
                do_sample=False,
            )
            gen_ids = output_ids[0][inputs["input_ids"].shape[-1] :]
            return str(self._hf_tokenizer.decode(gen_ids, skip_special_tokens=True)).strip() or None
        except Exception as exc:
            self._disabled_reason = f"Transformers unavailable ({exc})"
            return None


def map_fields_with_llm(
    fields: List[Dict[str, Any]],
    profile_flat: Dict[str, str],
    job_context: Dict[str, Any],
    llm: LocalLLMClient,
) -> Dict[str, Dict[str, Any]]:
    """Ask the local LLM to map unknown form fields to profile keys or MISSING."""
    if not fields or not llm.available:
        return {}

    system_prompt = (
        "You map job application form fields to an applicant's profile data. "
        "Return ONLY valid JSON where each key is the field uid and each value is an object: "
        '{"status": "mapped" | "draft" | "missing", "profile_key": "<key or null>", "value": "<string or null>"}. '
        "Never invent personal facts, IDs, dates, or credentials not in the profile. "
        'Use "missing" if required data is absent. Use "draft" only for open-ended narrative questions.'
    )
    user_payload = {
        "job": {
            "title": job_context.get("title"),
            "source": job_context.get("source"),
            "department": job_context.get("department"),
            "project": job_context.get("project"),
        },
        "profile": profile_flat,
        "fields": fields,
    }
    raw = llm.chat(system_prompt, json.dumps(user_payload, ensure_ascii=False), expect_json=True)
    parsed = extract_json_object(raw or "")
    if not parsed:
        return {}

    cleaned: Dict[str, Dict[str, Any]] = {}
    for uid, item in parsed.items():
        if isinstance(item, dict):
            cleaned[str(uid)] = item
    return cleaned


def draft_open_answer(
    question_label: str,
    job_context: Dict[str, Any],
    profile_flat: Dict[str, str],
    notes_text: str,
    llm: LocalLLMClient,
) -> Optional[str]:
    """Draft a concise first-person answer for an open-ended question."""
    if not llm.available:
        return None

    system_prompt = (
        "Write a concise, factual, professional first-person response for a university research job application. "
        "Ground every claim strictly in the provided profile and notes. Do not fabricate publications, degrees, or dates."
    )
    user_payload = {
        "question": question_label,
        "job": {
            "title": job_context.get("title"),
            "source": job_context.get("source"),
            "department": job_context.get("department"),
            "project": job_context.get("project"),
            "summary": job_context.get("summary"),
        },
        "profile": profile_flat,
        "notes": notes_text[:2000],
    }
    return llm.chat(system_prompt, json.dumps(user_payload, ensure_ascii=False), expect_json=False)
