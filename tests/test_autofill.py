"""Unit tests for the local autofill package and shortlist integration."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from autofill.config import LLMConfig, load_config
from autofill.llm import LocalLLMClient, extract_json_object
from autofill.mapper import DomainFieldCache, FieldResolution, FormField, domain_cache_key, match_option, resolve_page_fields
from autofill.profile import load_applicant_bundle
from autofill.runner import ActionButton, PageInspection, classify_action_buttons, page_state_signature, should_auto_advance
from autofill.shortlist import JobTarget, load_applied_ids, load_shortlist, record_application_status


def test_shortlist_load_enrich_and_applied_tracking(tmp_path: Path):
    feed_path = tmp_path / "research_posts.json"
    feed_path.write_text(
        json.dumps(
            [
                {
                    "id": "HKU_101",
                    "title": "Research Assistant",
                    "url": "https://jobs.hku.hk/en/job/101",
                    "source": "HKU",
                    "department": "Computer Science",
                }
            ]
        ),
        encoding="utf-8",
    )
    shortlist_path = tmp_path / "shortlist.json"
    shortlist_path.write_text(
        json.dumps({"posts": [{"id": "HKU_101"}, {"id": "CUHK_202", "title": "RA II", "url": "https://cuhk.taleo.net/202", "source": "CUHK"}]}),
        encoding="utf-8",
    )

    jobs = load_shortlist(shortlist_path=shortlist_path, ids=["HKU_101"], feed_path=feed_path)
    assert [j.id for j in jobs] == ["HKU_101", "CUHK_202"]
    assert jobs[0].url == "https://jobs.hku.hk/en/job/101"
    assert jobs[0].department == "Computer Science"

    applied_path = tmp_path / "applied_status.json"
    record_application_status(applied_path, jobs[0], status="applied")
    assert load_applied_ids(applied_path) == {"HKU_101"}


def test_profile_bundle_discovery_and_update(tmp_path: Path):
    drive_dir = tmp_path / "DriveJobApply"
    drive_dir.mkdir()
    (drive_dir / "My_CV_2026.pdf").write_bytes(b"%PDF-1.4")
    (drive_dir / "Cover_Letter_Draft.docx").write_bytes(b"docx")
    (drive_dir / "Official_Transcript.pdf").write_bytes(b"%PDF-1.4")
    (drive_dir / "research_notes.md").write_text("Focus on computer vision and medical imaging.", encoding="utf-8")
    (drive_dir / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "personal": {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"},
                "education": [{"degree": "MPhil", "institution": "HKU"}],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    bundle = load_applicant_bundle(drive_dir=drive_dir)
    assert bundle.documents["cv"].name == "My_CV_2026.pdf"
    assert bundle.documents["cover_letter"].name == "Cover_Letter_Draft.docx"
    assert bundle.documents["transcript"].name == "Official_Transcript.pdf"
    assert "computer vision" in bundle.notes_text

    flat = bundle.get_flat_fields()
    assert flat["personal.email"] == "ada@example.com"
    assert flat["education.degree"] == "MPhil"

    bundle.update_field("availability.notice_period", "Immediately", save=True)
    reloaded = load_applicant_bundle(drive_dir=drive_dir)
    assert reloaded.get_flat_fields()["availability.notice_period"] == "Immediately"


def test_mapper_rules_cache_and_llm_fallback(tmp_path: Path):
    drive_dir = tmp_path / "Drive"
    drive_dir.mkdir()
    (drive_dir / "CV.pdf").write_bytes(b"%PDF")
    (drive_dir / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "personal": {
                    "first_name": "Tai Man",
                    "last_name": "Chan",
                    "email": "taiman@example.com",
                    "hk_work_authorized": "Yes",
                },
                "qa": {"orcid_number": "0000-0001-2345-6789"},
            }
        ),
        encoding="utf-8",
    )
    bundle = load_applicant_bundle(drive_dir=drive_dir)
    cache = DomainFieldCache(tmp_path / "cache.json")
    job = JobTarget(id="CUHK_1", title="Research Assistant", url="https://cuhk.taleo.net/apply", source="CUHK")

    fields = [
        FormField(uid="f0_0", tag="input", input_type="text", label="First Name", required=True),
        FormField(uid="f0_1", tag="input", input_type="email", label="Email Address", required=True),
        FormField(
            uid="f0_2",
            tag="select",
            input_type="select",
            label="Legally authorized to work in Hong Kong?",
            options=["-- Select --", "Yes", "No"],
        ),
        FormField(uid="f0_3", tag="input", input_type="file", label="Upload CV / Resume"),
        FormField(uid="f0_4", tag="input", input_type="password", label="Account Password"),
        FormField(uid="f0_5", tag="input", input_type="text", label="Researcher Identifier Code"),
    ]

    llm = LocalLLMClient(LLMConfig(backend="ollama"))
    llm.chat = Mock(
        return_value=json.dumps(
            {
                "f0_5": {"status": "mapped", "profile_key": "qa.orcid_number", "value": None},
            }
        )
    )

    res = resolve_page_fields(fields, job.url, job, bundle, cache, llm)
    by_uid = {r.uid: r for r in res}

    assert by_uid["f0_0"].status == "matched"
    assert by_uid["f0_0"].value == "Tai Man"
    assert by_uid["f0_1"].value == "taiman@example.com"
    assert by_uid["f0_2"].value == "Yes"
    assert by_uid["f0_3"].doc_type == "cv"
    assert by_uid["f0_4"].status == "special"
    assert by_uid["f0_5"].status == "llm_mapped"
    assert by_uid["f0_5"].value == "0000-0001-2345-6789"

    # Second run on another Taleo school should hit domain cache without calling LLM again.
    llm.chat.reset_mock()
    res2 = resolve_page_fields([fields[5]], "https://hkmu.taleo.net/apply", job, bundle, cache, llm)
    assert res2[0].status == "cached"
    assert res2[0].value == "0000-0001-2345-6789"
    llm.chat.assert_not_called()


def test_domain_cache_key_and_option_matching():
    assert domain_cache_key("https://cuhk.taleo.net/careersection/job") == "taleo.net"
    assert domain_cache_key("https://jobs.hku.hk/en/job/123") == "jobs.hku.hk"
    assert match_option("true", ["Please select", "Yes", "No"]) == "Yes"
    assert match_option("Dr", ["Mr", "Ms", "Dr."]) == "Dr."


def test_extract_json_and_config_load(tmp_path: Path):
    parsed = extract_json_object("Here you go:\n```json\n{\"a\": {\"status\": \"missing\"}}\n```")
    assert parsed == {"a": {"status": "missing"}}

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "drive_dir: ./drive\nllm:\n  backend: transformers\n  model: Qwen/Qwen2.5-1.5B-Instruct\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.drive_dir == (tmp_path / "drive").resolve()
    assert cfg.llm.backend == "transformers"
    assert cfg.llm.model == "Qwen/Qwen2.5-1.5B-Instruct"


def test_ollama_offline_degrades_gracefully(monkeypatch: pytest.MonkeyPatch):
    import requests as req

    def _fail(*args, **kwargs):
        raise req.ConnectionError("Connection refused")

    monkeypatch.setattr(req, "get", _fail)
    monkeypatch.setattr(req, "post", _fail)
    llm_probe = LocalLLMClient(LLMConfig(backend="ollama"))
    assert not llm_probe.probe()
    assert not llm_probe.available

    llm = LocalLLMClient(LLMConfig(backend="ollama"))
    assert llm.chat("sys", "usr") is None
    assert not llm.available
    assert "Ollama unavailable" in (llm.disabled_reason or "")


def test_button_classification_and_auto_advance():
    buttons = [
        ActionButton(bid="b0_0", text="Previous", tag="button", frame_index=0),
        ActionButton(bid="b0_1", text="Continue", tag="button", frame_index=0),
        ActionButton(bid="b0_2", text="Save and Continue", tag="button", frame_index=0),
    ]
    has_submit, next_btn, apply_btn = classify_action_buttons(buttons)
    assert not has_submit
    assert next_btn is not None and next_btn.text == "Save and Continue"
    assert apply_btn is None

    submit_buttons = [
        ActionButton(bid="b0_0", text="Back", tag="button", frame_index=0),
        ActionButton(bid="b0_1", text="Submit Application", tag="button", frame_index=0),
    ]
    has_submit2, next_btn2, _ = classify_action_buttons(submit_buttons)
    assert has_submit2
    assert next_btn2 is None

    fields = [FormField(uid="f0_0", tag="input", input_type="text", label="First Name", required=True)]
    ok_res = [FieldResolution(uid="f0_0", status="matched", value="Ming Wai")]
    insp = PageInspection(
        fields=fields,
        frame_map={},
        has_submit=False,
        next_button=next_btn,
        apply_button=None,
        mailto_links=[],
        blocked_cue=False,
    )
    sig = page_state_signature("https://example.com/step1", fields)

    assert should_auto_advance(insp, ok_res, fields, [], dry_run=False, already_attempted_sig=None, current_sig=sig)
    # Prevent loop if clicking Save & Continue left page unchanged.
    assert not should_auto_advance(insp, ok_res, fields, [], dry_run=False, already_attempted_sig=sig, current_sig=sig)
    # Pause when a required field is missing or an LLM draft needs review.
    missing_res = [FieldResolution(uid="f0_0", status="missing")]
    assert not should_auto_advance(insp, missing_res, fields, [], dry_run=False, already_attempted_sig=None, current_sig=sig)
    draft_res = [FieldResolution(uid="f0_0", status="llm_draft", value="Draft")]
    assert not should_auto_advance(insp, draft_res, fields, [], dry_run=False, already_attempted_sig=None, current_sig=sig)
