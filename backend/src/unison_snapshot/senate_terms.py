"""Senate service dates from the official States in the Senate tables."""
from __future__ import annotations

from datetime import date, datetime, timezone
from html import unescape
from http.client import HTTPException
import json
from pathlib import Path
import re
import time
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .codec import digest, encode
from .senate_members import SenateRosterError


STATES = """
AK AL AR AZ CA CO CT DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT
NC ND NE NH NJ NM NV NY OH OK OR PA RI SC SD TN TX UT VA VT WA WI WV WY
""".split()
SOURCE = "senate_state_terms"
URL = "https://www.senate.gov/states/{}/senators.shtml"


def _text(cell: str) -> str:
    cell = re.sub(r"<sup>.*?</sup>", "", cell, flags=re.S)
    return " ".join(unescape(re.sub(r"<[^>]+>", "", cell)).split())


def _date(cell: str) -> date:
    value = _text(cell).replace("Sept.", "Sep.").replace(".", "")
    return datetime.strptime(value, "%b %d, %Y").date()


def parse_terms(state: str, content: bytes, archived: dict) -> list[dict]:
    table = re.search(r'<table\b[^>]*class="senatorTable"[^>]*>(.*?)</table>',
                      content.decode("utf-8"), re.S)
    if not table:
        raise SenateRosterError("Senate service table is missing")
    rows = []
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table[1], re.S):
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S)
        if len(cells) != 5:
            continue
        _, label, began, ended, _ = cells
        try:
            end = None if _text(ended) == "Present" else _date(ended)
            if end and end < date(2025, 1, 1):
                continue
            start = _date(began)
        except ValueError:
            continue
        link = re.search(r'href="https?://bioguide\.congress\.gov/scripts/biodisplay\.pl\?index=([A-Z]\d{6})"', label)
        name = re.fullmatch(r"(.+?)\s+\(([DRI])\)", _text(label))
        if not link or not name or (end and end < start):
            continue
        bioguide = link[1]
        full = re.sub(r",?\s+(?:Jr|Sr|II|III|IV|V)\.?$", "", name[1], flags=re.I)
        parts = full.split()
        if len(parts) < 2:
            continue
        last = archived[bioguide]["last_name"] if bioguide in archived else parts[-1]
        if not full.endswith(" " + last):
            last = parts[-1]
        first = full[:-len(last)].strip()
        party = name[2]
        rows.append({
            "person_id": f"senate:{bioguide}", "bioguide_id": bioguide,
            "first_name": first, "last_name": last, "official_name": f"{last} ({party}-{state})",
            "state": state, "party": party, "start": start.isoformat(),
            "end": end.isoformat() if end else None, "evidence_url": URL.format(state),
        })
    if not rows:
        raise SenateRosterError("No usable Senate terms with member IDs")
    # A returning member may have several terms. Use one name for the ID only
    # when the archived XML and a row on this same page agree (e.g. Ohio).
    confirmed = {}
    for row in rows:
        member = archived.get(row["bioguide_id"])
        if (member and row["last_name"] == member["last_name"] and
                row["first_name"].split()[0] == member["first_name"].split()[0]):
            confirmed[row["bioguide_id"]] = row
    for row in rows:
        other = confirmed.get(row["bioguide_id"])
        if other and row["last_name"] != other["last_name"]:
            row.update(first_name=other["first_name"], last_name=other["last_name"],
                       official_name=f"{other['last_name']} ({row['party']}-{state})")
    return rows


class _StatePageRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SenateRosterError(f"Unexpected Senate state page redirect (HTTP {code})")


def _fetch(state: str) -> tuple[bytes, dict]:
    url = URL.format(state)
    request = Request(url, headers={
        "User-Agent": "unison-senate-identity/0.2 (+https://github.com/hunterhigh/us-politician-trades-data)"})
    with build_opener(_StatePageRedirects).open(request, timeout=10) as response:
        if response.status != 200 or response.geturl() != url:
            raise SenateRosterError("Unexpected Senate state page response")
        headers = {k.lower(): v for k, v in response.headers.items()
                   if k.lower() in {"etag", "last-modified", "content-type"}}
        return response.read(), headers


def _archive_page(folder: Path, state: str, content: bytes, headers: dict) -> str:
    sha = digest(content)
    page = folder / f"{sha}.html"
    if not page.exists():
        page.write_bytes(content)
        page.with_suffix(".json").write_bytes(encode({
            "source_id": SOURCE, "source_url": URL.format(state), "state": state,
            "sha256": sha, "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "headers": headers, "archive_path": f"senate_efd/terms/{page.name}",
        }))
    return sha


def discover_terms(root: Path, current: dict, prior: dict, *, fetch=_fetch, sleep=time.sleep) -> dict:
    folder = root / "senate_efd/terms"
    folder.mkdir(parents=True, exist_ok=True)
    archived = {}
    for path in sorted((root / "senate_efd/members").glob("*.roster.json")):
        for member in json.loads(path.read_bytes())["members"]:
            archived[member["bioguide_id"]] = member
    archived.update({m["bioguide_id"]: m for m in current["members"]})
    pages = prior.get("pages", {}).copy()
    members = []
    requested = False
    for state in STATES:
        expected = {m["person_id"] for m in current["members"] if m["state"] == state}
        rows = []
        if state in pages:
            rows = parse_terms(state, (folder / f"{pages[state]}.html").read_bytes(), archived)
        if not rows or {r["person_id"] for r in rows if not r["end"]} != expected:
            if requested:
                sleep(1)
            requested = True
            try:
                content, headers = fetch(state)
                rows = parse_terms(state, content, archived)
            except (OSError, HTTPException, SenateRosterError, UnicodeDecodeError) as error:
                print(f"Senate terms {state} unavailable, keeping previous archive: {error}")
            else:
                pages[state] = _archive_page(folder, state, content, headers)
        members.extend(rows)
    snapshot = {"pages": pages, "members": members}
    sha = digest(encode(snapshot))
    metadata = {"source_id": SOURCE, "sha256": sha, "record_count": len(members)}
    path = folder / f"{sha}.roster.json"
    if not path.exists():
        path.write_bytes(encode({"metadata": metadata, **snapshot}))
    return {**metadata, "pages": pages}
