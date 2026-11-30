"""Venue capacity from the venue's Wikipedia infobox (official MediaWiki API, no scraping).

Infobox capacities are often a list ("Concerts: 19,000 / Basketball: 18,104" or capacities by year), so we
prefer a concert figure, then the current one ("present"), then the latest dated one, then the first.
Returns None when the article or a usable figure can't be found.
"""

import re
import threading
import urllib.parse

from . import cache
from .sources import SourceError, _request
from .venues import key

MIN_CAP, MAX_CAP = 100, 150_000
_cache: dict[tuple, dict | None] = {}
_lock = threading.Lock()

_NUM = re.compile(r"(?<![\d,])(\d{1,3}(?:,\d{3})+|\d{3,6})(?![\d,])")
_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d)\b")
_ERA = re.compile(r"\(\s*(1[89]|20)\d\d\s*(?:[–-]\s*(?:(1[89]|20)\d\d|present)?\s*)?\)", re.I)
_RANGE = re.compile(r"(\d[\d,]*)\s*[–-]\s*(\d[\d,]*)")


def _field(wikitext: str, name: str) -> str | None:
    """Raw value of an infobox parameter, keeping nested templates intact."""
    m = re.search(rf"\|\s*{name}\s*=", wikitext)
    if not m:
        return None
    i, depth, out = m.end(), 0, []
    while i < len(wikitext):
        two = wikitext[i:i + 2]
        if two in ("{{", "[["):
            depth += 1
            out.append(two)
            i += 2
            continue
        if two in ("}}", "]]"):
            if depth == 0:
                break
            depth -= 1
            out.append(two)
            i += 2
            continue
        if wikitext[i] == "|" and depth == 0:
            break
        out.append(wikitext[i])
        i += 1
    return "".join(out)


def _clean(raw: str) -> list[str]:
    s = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", " ", raw, flags=re.S)
    s = re.sub(r"\{\{\s*(efn|refn|sfn|cite|citation|nbsp)[^{}]*\}\}", " ", s, flags=re.I)
    s = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", s)
    s = re.sub(r"<br\s*/?>|\{\{|\}\}|\||\*", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>|&nbsp;", " ", s)
    return [ln.strip() for ln in s.split("\n") if _NUM.search(ln)]


def parse_capacity(raw: str | None) -> tuple[int, str] | None:
    """(capacity, the line it came from) from an infobox capacity value."""
    if not raw:
        return None
    lines = []
    for ln in _clean(raw):
        # "2,500–6,000 (variable)": a concert can use the full range, so take the top.
        body = _RANGE.sub(lambda m: m.group(2) if _NUM.fullmatch(m.group(1)) and _NUM.fullmatch(m.group(2)) else m.group(0),
                          _ERA.sub(" ", ln))
        nums = [int(n.replace(",", "")) for n in _NUM.findall(_YEAR.sub(" ", body))]
        nums = [n for n in nums if MIN_CAP <= n <= MAX_CAP]
        if nums:
            lines.append((ln, nums[0]))
    if not lines:
        return None
    for test in (lambda ln: "concert" in ln.casefold(),
                 lambda ln: "present" in ln.casefold()):
        hit = [x for x in lines if test(x[0])]
        if hit:
            return hit[0][1], hit[0][0]
    dated = [x for x in lines if _ERA.search(x[0])]
    if dated:
        return dated[-1][1], dated[-1][0]
    return lines[0][1], lines[0][0]


def _api(wiki, params: dict) -> dict:
    q = urllib.parse.urlencode({**params, "format": "json", "formatversion": 2})
    return _request(f"https://{wiki._lang}.wikipedia.org/w/api.php?{q}", headers=wiki._headers)


def _pages(wiki, **params) -> list[dict]:
    resp = _api(wiki, {"action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
                       "redirects": 1, **params})
    q = resp.get("query", {})
    order = {t: i for i, t in enumerate(params.get("titles", "").split("|"))}
    for r in q.get("redirects", []):
        order.setdefault(r["to"], order.get(r["from"], 99))
    pages = [p for p in q.get("pages", []) if p.get("revisions")]
    return sorted(pages, key=lambda p: (order.get(p["title"], p.get("index", 99))))


def _title_matches(title: str, venue: str) -> bool:
    return key(re.sub(r"\s*\(.*\)$", "", title)) == key(venue)


def lookup(wiki, venue: str | None, city: str | None = None, state_name: str | None = None) -> dict | None:
    """{"capacity", "detail", "title", "url"} for a venue, or None if not found."""
    if not venue or not venue.strip():
        return None
    venue = venue.strip()
    ck = (venue.casefold(), (city or "").casefold(), (state_name or "").casefold())
    with _lock:
        if ck in _cache:
            return _cache[ck]
    dkey = f"{wiki._lang}:" + "|".join(ck)
    if cache.has("venue-capacity", dkey, 30 * cache.DAY):
        return cache.get("venue-capacity", dkey, 30 * cache.DAY)
    tries = [f"{venue} ({x})" for x in (city, state_name) if x] + [venue]
    try:
        pages = _pages(wiki, titles="|".join(tries))
        if not any(_ok(p, venue, city, exact=True) for p in pages):
            pages += _pages(wiki, generator="search", gsrsearch=" ".join(filter(None, [venue, city])), gsrlimit=5)
    except SourceError:
        return None  # don't cache network failures
    found = None
    for p in pages:
        if _ok(p, venue, city, exact=p["title"] in tries):
            got = parse_capacity(_field(_text(p), "capacity"))
            if got:
                found = {"capacity": got[0], "detail": got[1], "title": p["title"],
                         "url": f"https://{wiki._lang}.wikipedia.org/wiki/{urllib.parse.quote(p['title'].replace(' ', '_'))}"}
                break
    with _lock:
        _cache[ck] = found
    cache.put("venue-capacity", dkey, found)
    return found


def _text(p: dict) -> str:
    return p["revisions"][0]["slots"]["main"]["content"]


def _ok(p: dict, venue: str, city: str | None, exact: bool) -> bool:
    text = _text(p)
    if "capacity" not in text[:20000] or re.search(r"\{\{\s*disambig", text, re.I):
        return False
    if not (exact or _title_matches(p["title"], venue)
            or any(key(venue) in key(_field(text, f) or "") for f in ("name", "former_names", "former names"))):
        return False
    # Same-named venues exist in many cities ("Fox Theatre"); make sure the article is the right one.
    return not city or city.casefold() in text[:6000].casefold()
