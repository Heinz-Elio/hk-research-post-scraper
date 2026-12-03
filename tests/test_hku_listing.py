"""HKU's PageUp cards keep stable requisition IDs and verified page ranges."""

import json
from unittest.mock import patch

from bs4 import BeautifulSoup
import pytest

import main

from sources.base import ListingFetchError
from sources.hku import _LISTING_SELECTOR, _load_listing, scrape


def _row(ref, title, dept, when):
    return f"""
    <div class="job-search-results-card">
      <h3 class="job-search-results-card-title"><a href="/jobs/job-{ref}">{title}</a></h3>
      <li class="job-component-requisition-identifier"><span>{ref}</span></li>
      <li class="job-component-department"><span>{dept}</span></li>
      <li class="job-component-closing-on"><span>Closing on: {when}</span></li>
    </div>
    """


def _page(rows, *, start, total):
    body = "\n".join(rows)
    end = start + len(rows) - 1 if rows else 0
    return f"""
    <html><body>
      <div class="table-counts"><p>Displaying <b>{start}&nbsp;-&nbsp;{end}</b> of <b>{total}</b> in total</p></div>
      {body}
    </body></html>
    """


PAGE_1 = _page(
    [
        _row("537730", "Clerk II (holding the functional title of Executive Assistant)", "Faculty of Arts", "2026-11-30"),
        _row("537812", "Post-doctoral Fellow in the Department of Sociology", "Department of Sociology", "2026-12-15"),
    ],
    start=1, total=3,
)
PAGE_2 = _page(
    [
        _row("537776", "Senior Research Assistant in Dermatology", "School of Clinical Medicine", "2026-12-22"),
    ], start=3, total=3,
)


def test_hku_reads_all_advertised_cards_even_without_next_link():
    requested = []

    def fake_fetch(url, timeout=25, retry=3, wait_for=None):
        requested.append(url)
        if "/jobs/search" in url:
            assert wait_for == _LISTING_SELECTOR
        html = PAGE_1 if "page=1" in url else PAGE_2
        return BeautifulSoup(html, "lxml")

    with patch("sources.hku.fetch", side_effect=fake_fetch), \
         patch("sources.hku.same_listing", return_value=False), \
         patch("sources.hku.finish_listing"), \
         patch("sources.hku.time.sleep"):
        posts = scrape()
    ids = [post["id"] for post in posts]
    assert ids == ["HKU_537812", "HKU_537776"]
    assert all(post["date_type"] == "deadline" for post in posts)
    assert all("/jobs/job-" in post["url"] for post in posts)
    assert sum("/jobs/search?page=2" in url for url in requested) == 1


def test_hku_missing_cards_does_not_store_a_hash(tmp_path, monkeypatch):
    monkeypatch.setattr("sources.base._LISTING_HASH_PATH", tmp_path / "listing_hashes.json")
    empty = BeautifulSoup("<html><body><p>Sign in</p></body></html>", "lxml")
    with patch("sources.hku.fetch", return_value=empty), \
         patch("sources.hku.finish_listing") as finish, \
         patch("sources.hku.time.sleep"):
        assert scrape() == []
    finish.assert_not_called()
    assert not (tmp_path / "listing_hashes.json").exists()


@pytest.mark.parametrize("second_page", [
    PAGE_1,
    PAGE_2.replace("537776", "537812"),
    PAGE_2.replace("of <b>3</b>", "of <b>4</b>"),
    "<div class='table-counts'>Displaying 3 - 3 of 3 in total</div>",
])
def test_hku_rejects_repeated_changed_or_missing_cards(second_page):
    with patch("sources.hku.fetch", side_effect=[
        BeautifulSoup(PAGE_1, "lxml"), BeautifulSoup(second_page, "lxml"),
    ]), patch("sources.hku.time.sleep"), pytest.raises(ListingFetchError) as error:
        _load_listing()
    assert error.value.pages == 1
    assert error.value.listed == 2


def test_hku_page_cap_does_not_verify_incomplete_listing():
    with patch("sources.hku.fetch", return_value=BeautifulSoup(PAGE_1, "lxml")), \
         patch("sources.hku._MAX_PAGES", 1), patch("sources.hku.time.sleep"), \
         pytest.raises(ListingFetchError, match="pagination limit") as error:
        _load_listing()
    assert error.value.pages == 1 and error.value.listed == 2


def test_hku_fetch_history_and_incomplete_listing_preserve_posts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(main, "ACTIVE_FILE", tmp_path / "research_posts.json")
    monkeypatch.setattr(main, "OUTDATED_FILE", tmp_path / "outdated_posts.json")
    monkeypatch.setattr(main, "PUBLIC_FILE", tmp_path / "docs" / "research_posts.json")
    monkeypatch.setattr(main, "EMBED_FILE", tmp_path / "docs" / "embeddings.json")
    hashes = tmp_path / "listing_hashes.json"
    monkeypatch.setattr("sources.base._LISTING_HASH_PATH", hashes)
    pages = {1: PAGE_1.replace("2026-", "2099-"), 2: PAGE_2.replace("2026-", "2099-")}
    details = []

    def fake_fetch(url, **kwargs):
        if "/jobs/search" in url:
            page = 1 if "page=1" in url else 2
            return BeautifulSoup(pages[page], "lxml") if page in pages else None
        details.append(url)
        if "537776" in url:
            return None
        description = "Support sociology research and review relevant publications. " * 4
        return BeautifulSoup(f'<div id="job-content">{description}</div>', "lxml")

    with patch("sources.hku.fetch", side_effect=fake_fetch), patch("sources.hku.time.sleep"):
        main.run(sources=["HKU"], generate_embeddings=False)
        old_hash = hashes.read_text(encoding="utf-8")
        main.run(sources=["HKU"], generate_embeddings=False)
        del pages[2]
        main.run(sources=["HKU"], generate_embeddings=False)
        del pages[1]
        main.run(sources=["HKU"], generate_embeddings=False)

    records = [
        json.loads(line)
        for line in (tmp_path / "fetch_status.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [record["state"] for record in records] == ["complete", "unchanged", "partial", "failed"]
    assert all(record["source"] == "HKU" and record["run_started_at"] for record in records)
    assert records[0]["detail_attempts"] == 2
    assert records[0]["detail_missing"] == 1
    assert records[1]["detail_attempts"] == 0
    assert records[2]["pages_read"] == 1
    assert records[2]["reason"] == "page 2: listing unavailable"
    assert len(details) == 2
    assert "HKU_537776" in main.load_json(main.PUBLIC_FILE)
    assert "HKU_537776" not in main.load_json(main.OUTDATED_FILE)
    assert hashes.read_text(encoding="utf-8") == old_hash
    assert "HKU        partial" in capsys.readouterr().out
