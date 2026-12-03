"""Oracle Taleo career-section REST client.

CUHK and HKMU (and, later, other Taleo tenants such as the Airport
Authority) publish the job table through the same search endpoint.
Column order differs by tenant; callers map ``column`` themselves.
The detail page is still HTML, but the description and unposting date
are in the static ``!|!`` payload, so no browser is required.
"""

from __future__ import annotations

import re
import time
from typing import List, NoReturn, Optional
from urllib.parse import quote, unquote

from sources.base import REQUEST_DELAY, ListingFetchError, api_request, html_to_text

_MAX_PAGES = 40

_SEARCH_BODY = {
    "multilineEnabled": False,
    "sortingSelection": {"sortBySelectionParam": "3", "ascendingSortingOrder": "false"},
    "fieldData": {"fields": {"KEYWORD": "", "LOCATION": "", "CATEGORY": ""}, "valid": True},
    "filterSelectionParam": {
        "searchFilterSelections": [
            {"id": "POSTING_DATE", "selectedValues": []},
            {"id": "LOCATION", "selectedValues": []},
            {"id": "JOB_FIELD", "selectedValues": []},
        ]
    },
    "advancedSearchFiltersSelectionParam": {"searchFilterSelections": []},
}

_FIELD_LIST = re.compile(
    r"((?:reqlistitem\.[A-Za-z0-9_]+)(?:','reqlistitem\.[A-Za-z0-9_]+)+)"
)


def search_url(host: str, portal: str, lang: str = "en") -> str:
    return f"{host}/careersection/rest/jobboard/searchjobs?lang={lang}&portal={portal}"


def detail_url(host: str, section: str, contest_no: str, lang: str = "en") -> str:
    job = quote(str(contest_no).strip(), safe="")
    return f"{host}/careersection/{section}/jobdetail.ftl?job={job}&lang={lang}"


def search_jobs(host: str, portal: str, lang: str = "en") -> Optional[List[dict]]:
    """Read every advertised page, even when fewer rows are returned.

    CUHK can return fewer rows than totalCount over the advertised pages.
    Going past the last page repeats that page, so stop at the page boundary.
    """
    url = search_url(host, portal, lang=lang)
    headers = {"Content-Type": "application/json", "tz": "GMT+08:00"}
    collected: List[dict] = []
    seen = set()
    expected_total = None
    expected_size = None

    def fail(reason: str) -> NoReturn:
        raise ListingFetchError(reason, pages=page - 1, listed=len(collected))

    for page in range(1, _MAX_PAGES + 1):
        body = dict(_SEARCH_BODY)
        body["pageNo"] = page
        data = api_request("POST", url, json_body=body, extra_headers=headers)
        if data is None and page == 1:
            return None
        if not isinstance(data, dict):
            fail(f"page {page}: Taleo listing unavailable or invalid")
        paging = data.get("pagingData")
        try:
            total = int(str(paging["totalCount"]))
            page_size = int(str(paging["pageSize"]))
            current_page = int(str(paging["currentPageNo"]))
        except (KeyError, TypeError, ValueError):
            fail(f"page {page}: invalid or missing Taleo pagination metadata")
        if total < 0 or page_size <= 0 or current_page != page:
            fail(f"page {page}: inconsistent Taleo pagination metadata")
        if expected_total is not None and (total != expected_total or page_size != expected_size):
            fail(f"page {page}: Taleo pagination changed during the scrape")
        expected_total, expected_size = total, page_size
        rows = data.get("requisitionList")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            fail(f"page {page}: invalid Taleo listing rows")
        if len(rows) > page_size or len(collected) + len(rows) > total or (not rows and total):
            fail(f"page {page}: unexpected Taleo listing row count")
        ids = [str(row.get("contestNo") or "") for row in rows]
        if any(not ref for ref in ids) or len(set(ids)) != len(ids) or seen.intersection(ids):
            fail(f"page {page}: missing or repeated Taleo listing IDs")
        seen.update(ids)
        collected.extend(rows)
        if page * page_size >= total:
            if len(collected) != total:
                print(f"  [Taleo] read all {page} pages: {len(collected)} available rows "
                      f"({total} advertised slots)")
            return collected
        time.sleep(REQUEST_DELAY)
    raise ListingFetchError(
        f"Taleo pagination limit reached ({_MAX_PAGES} pages)",
        pages=_MAX_PAGES, listed=len(collected),
    )


def _unescape(value: str) -> str:
    text = unquote(value or "")
    if text.startswith("!*!"):
        text = text[3:]
    return (
        text.replace("\\:", ":")
        .replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
        .strip()
    )


def parse_detail_html(html: str) -> dict:
    """Title, department, description and unposting date from a Taleo detail page.

    Field order is not stable across tenants, so values are zipped to the
    ``reqlistitem.*`` names embedded in the page.
    """
    if not html:
        return {}
    parts = html.split("!|!")
    try:
        start = parts.index("descRequisition") + 1
        end = parts.index("descRequisition.size")
    except ValueError:
        return {}
    values = [_unescape(part) for part in parts[start:end]]
    lists = _FIELD_LIST.findall(html)
    if not lists:
        return {}
    fields = max(lists, key=len).split("','")
    bag = {}
    for field, value in zip(fields, values):
        bag.setdefault(field, value)
    description = html_to_text(bag.get("reqlistitem.description") or "")
    return {
        "title": bag.get("reqlistitem.title") or "",
        "contest_no": bag.get("reqlistitem.contestnumber") or "",
        "organization": bag.get("reqlistitem.organization") or "",
        "job_field": bag.get("reqlistitem.jobfield") or "",
        "description": description,
        "unposting_date": bag.get("reqlistitem.unpostingdate") or "",
    }


def fetch_detail(url: str) -> Optional[dict]:
    html = api_request("GET", url, expect="text")
    if not html:
        return None
    parsed = parse_detail_html(html)
    return parsed or None
