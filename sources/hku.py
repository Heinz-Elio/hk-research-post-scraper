import re
import time
from typing import List, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from sources.base import (
    REQUEST_DELAY,
    ListingFetchError,
    ListingUnchanged,
    fetch,
    finish_listing,
    is_research_related,
    job_content,
    make_post,
    note_counts,
    note_detail,
    parse_date,
    prepare_posts,
    safe_text,
    same_listing,
)

KEY = "HKU"
NAME = "University of Hong Kong"

# The old /en/listing/ table now redirects to PageUp's card-based search.
_PAGE = "https://jobs.hku.hk/jobs/search?page={page}"
_LISTING_SELECTOR = ".table-counts"
_MAX_PAGES = 40
_COUNTS = re.compile(r"Displaying\s+(\d+)\s*-\s*(\d+)\s+of\s+(\d+)\s+in total", re.I)


def _jobs_from_cards(soup: BeautifulSoup, base: str) -> Optional[List[tuple]]:
    """Keep the published requisition number so existing HKU IDs remain stable."""
    if soup.select_one(_LISTING_SELECTOR) is None:
        return None
    jobs = []
    for card in soup.select(".job-search-results-card"):
        link = card.select_one(".job-search-results-card-title a[href]")
        job_num = safe_text(card.select_one(".job-component-requisition-identifier span"))
        if not link or not job_num or not safe_text(link) or not link["href"]:
            return None
        title = safe_text(link)
        detail_url = urljoin(base, link["href"])
        dept = safe_text(card.select_one(".job-component-department span"))
        close_raw = re.sub(
            r"^Closing on:\s*", "",
            safe_text(card.select_one(".job-component-closing-on span")), flags=re.I,
        )
        jobs.append((job_num, title, dept, close_raw, detail_url))
    return jobs


def _load_listing() -> Optional[List[tuple]]:
    base = "https://jobs.hku.hk"
    collected = []
    seen_refs = set()
    expected_total = None
    # Some responses omit pagination links. The displayed range and total
    # still tell us whether to request another page and verify what it returns.
    for page in range(1, _MAX_PAGES + 1):
        soup = fetch(_PAGE.format(page=page), wait_for=_LISTING_SELECTOR)
        jobs = _jobs_from_cards(soup, base) if soup else None
        if jobs is None:
            reason = f"page {page}: " + ("results cards or count missing" if soup else "listing unavailable")
            if page == 1:
                note_counts(KEY, 0, None, state="failed", reason=reason)
                return None
            raise ListingFetchError(reason, pages=page - 1, listed=len(collected))
        count = _COUNTS.fullmatch(soup.select_one(_LISTING_SELECTOR).get_text(" ", strip=True))
        if not count:
            raise ListingFetchError(f"page {page}: invalid listing count", pages=page - 1, listed=len(collected))
        start, end, total = map(int, count.groups())
        refs = [job[0] for job in jobs]
        if (
            (expected_total is not None and expected_total != total)
            or (total > 0 and (start != len(collected) + 1 or end < start or end > total))
            or (total == 0 and (start != 0 or end != 0 or jobs))
            or (total > 0 and len(jobs) != end - start + 1)
            or len(set(refs)) != len(refs) or seen_refs.intersection(refs)
        ):
            raise ListingFetchError(f"page {page}: inconsistent listing range or IDs",
                                    pages=page - 1, listed=len(collected))
        expected_total = total
        seen_refs.update(refs)
        collected.extend(jobs)
        if len(collected) == total:
            return collected
        time.sleep(REQUEST_DELAY)
    raise ListingFetchError("HKU pagination limit reached", pages=_MAX_PAGES, listed=len(collected))


def scrape() -> List[dict]:
    """https://jobs.hku.hk/jobs/search"""
    posts: List[dict] = []
    collected = _load_listing()
    if collected is None:
        return posts
    chosen = []
    for job_num, title, dept, close_raw, detail_url in collected:
        if not is_research_related(title, department=dept):
            continue
        chosen.append((job_num, title, dept, close_raw, detail_url))

    print(f"  [HKU] {len(collected)} listing rows, {len(chosen)} match the research filter")
    note_counts(KEY, len(collected), len(chosen))
    listing_rows = [
        f"{ref}|{title}|{dept}|{close}|{detail}"
        for ref, title, dept, close, detail in chosen
    ]
    if same_listing(KEY, listing_rows):
        return ListingUnchanged()

    for job_num, title, dept, close_raw, detail_url in chosen:
        close_date = parse_date(close_raw)
        time.sleep(REQUEST_DELAY)
        detail = fetch(detail_url)
        content = job_content(detail)
        note_detail(KEY, content)
        posts.append(
            make_post(
                source=KEY,
                ref=job_num,
                title=title,
                url=detail_url,
                content=content,
                close_date=close_date,
                department=dept,
            )
        )
    prepare_posts(posts)
    finish_listing(KEY, posts)
    return posts
