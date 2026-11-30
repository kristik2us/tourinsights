"""Popularity by US state, estimated from an artist's past sell-outs.

Wikipedia concert-tour articles list each show's city, venue and box-score attendance (for example
"17,500 / 17,500" or "13,128 (100%)"). This module reads those tables, maps each US city to its state,
and summarizes how often the artist sold out in each state. Shows without a published capacity are
listed but don't count toward sell-out rates.
"""

import math
import re
import time
import urllib.parse
from html.parser import HTMLParser

from . import cache, venues
from .sources import SourceError, _request

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_STATE_NAMES = {v.casefold(): v for v in STATES.values()}

# Cities whose Wikipedia titles (or unlinked table text) don't include the state.
CITY_STATES = {
    "atlanta": "GA", "austin": "TX", "baltimore": "MD", "boston": "MA", "buffalo": "NY", "charlotte": "NC",
    "chicago": "IL", "cincinnati": "OH", "cleveland": "OH", "columbus": "OH", "dallas": "TX", "denver": "CO",
    "detroit": "MI", "east rutherford": "NJ", "foxborough": "MA", "fort worth": "TX", "arlington": "TX",
    "honolulu": "HI", "houston": "TX", "indianapolis": "IN", "inglewood": "CA", "jacksonville": "FL",
    "kansas city": "MO", "landover": "MD", "las vegas": "NV", "paradise": "NV", "los angeles": "CA",
    "louisville": "KY", "memphis": "TN", "miami": "FL", "miami gardens": "FL", "milwaukee": "WI",
    "minneapolis": "MN", "nashville": "TN", "new orleans": "LA", "new york": "NY", "new york city": "NY",
    "brooklyn": "NY", "oklahoma city": "OK", "omaha": "NE", "orlando": "FL", "philadelphia": "PA",
    "phoenix": "AZ", "glendale": "AZ", "pittsburgh": "PA", "raleigh": "NC", "sacramento": "CA",
    "salt lake city": "UT", "san antonio": "TX", "san diego": "CA", "san francisco": "CA", "san jose": "CA",
    "santa clara": "CA", "seattle": "WA", "st. louis": "MO", "saint louis": "MO", "tampa": "FL",
    "washington, d.c.": "DC", "washington d.c.": "DC", "washington, dc": "DC",
    "albuquerque": "NM", "allentown": "PA", "anaheim": "CA", "anchorage": "AK", "atlantic city": "NJ",
    "auburn hills": "MI", "baton rouge": "LA", "biloxi": "MS", "birmingham": "AL", "boise": "ID",
    "bristow": "VA", "camden": "NJ", "charlottesville": "VA", "columbia": "SC", "corpus christi": "TX",
    "des moines": "IA", "el paso": "TX", "englewood": "CO", "fairfax": "VA", "fargo": "ND",
    "fort lauderdale": "FL", "fresno": "CA", "grand rapids": "MI", "green bay": "WI", "greensboro": "NC",
    "greenville": "SC", "hartford": "CT", "hershey": "PA", "holmdel": "NJ", "jackson": "MS",
    "knoxville": "TN", "lexington": "KY", "lincoln": "NE", "little rock": "AR", "lubbock": "TX",
    "madison": "WI", "mansfield": "MA", "minot": "ND", "mobile": "AL", "morrison": "CO", "newark": "NJ",
    "noblesville": "IN", "norfolk": "VA", "north little rock": "AR", "oakland": "CA", "pasadena": "CA",
    "providence": "RI", "richmond": "VA", "rosemont": "IL", "saint paul": "MN", "st. paul": "MN",
    "saratoga springs": "NY", "savannah": "GA", "shreveport": "LA", "sioux falls": "SD", "spokane": "WA",
    "st. petersburg": "FL", "sunrise": "FL", "tacoma": "WA", "the woodlands": "TX", "tinley park": "IL",
    "toledo": "OH", "tucson": "AZ", "tulsa": "OK", "uncasville": "CT", "uniondale": "NY",
    "university park": "PA", "wantagh": "NY", "west palm beach": "FL", "west valley city": "UT",
    "wichita": "KS", "wilkes-barre": "PA", "bossier city": "LA", "north charleston": "SC", "evansville": "IN",
    "rapid city": "SD", "detroit lakes": "MN", "cadott": "WI", "new brockton": "AL",
}
US_COUNTRY = re.compile(r"^(?:united states(?: of america)?|u\.?s\.?a?\.?)$", re.I)
SOLD_OUT_FILL = 0.98
# Sell-out rates are shrunk toward the artist's US-wide rate so one sold-out show doesn't top the ranking.
PRIOR_WEIGHT = 2.0
MAX_TOURS = 15
CACHE_SECONDS = 3600
# Parsed tour tables are also kept on disk so repeat searches (even after a restart) skip Wikipedia.
DISK_CACHE_SECONDS = cache.DAY
_cache: dict[str, tuple[float, dict]] = {}

_STATE_CODE = {name: code for code, name in STATES.items()}


def normalize_state(value: str | None) -> str | None:
    """'ca', 'CA', 'california' → 'California'. Returns None when it isn't a US state."""
    v = (value or "").strip().rstrip(".")
    if not v:
        return None
    if v.upper() in STATES:
        return STATES[v.upper()]
    return _STATE_NAMES.get(v.casefold()) or ("District of Columbia" if v.casefold() in ("d.c", "washington, d.c") else None)


class _Tables(HTMLParser):
    """Collects every `wikitable` as rows of cells: {text, links, rowspan, colspan}."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[dict]]] = []
        self._stack: list[list | None] = []
        self._row: list | None = None
        self._cell: dict | None = None
        self._skip = 0

    def _in_table(self) -> bool:
        return bool(self._stack) and self._stack[-1] is not None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self._stack.append([] if "wikitable" in (a.get("class") or "") else None)
        elif not self._in_table():
            return
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            span = lambda k: max(1, min(500, int(re.sub(r"\D", "", a.get(k) or "") or 1)))
            self._cell = {"text": "", "links": [], "rowspan": span("rowspan"), "colspan": span("colspan")}
        elif self._cell is None:
            return
        elif tag == "a" and a.get("title"):
            self._cell["links"].append(a["title"])
        elif tag in ("sup", "style"):
            self._skip += 1
        elif tag == "br":
            self._cell["text"] += " "

    def handle_endtag(self, tag):
        if tag == "table" and self._stack:
            t = self._stack.pop()
            if t:
                self.tables.append(t)
        elif not self._in_table():
            return
        elif tag in ("sup", "style") and self._skip:
            self._skip -= 1
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = " ".join(self._cell["text"].split())
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self._stack[-1].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None and not self._skip:
            self._cell["text"] += data


def _grid(rows: list[list[dict]]) -> list[list[dict]]:
    """Expand rowspan/colspan so every row has one entry per column. Spanned cells are the same object."""
    out, carry = [], {}
    for row in rows:
        line, col, cells = [], 0, list(row)
        while cells or col in carry:
            if col in carry:
                cell, left = carry[col]
                line.append(cell)
                if left > 1:
                    carry[col] = (cell, left - 1)
                else:
                    del carry[col]
                col += 1
                continue
            c = cells.pop(0)
            for _ in range(c["colspan"]):
                line.append(c)
                if c["rowspan"] > 1:
                    carry[col] = (c, c["rowspan"] - 1)
                col += 1
        out.append(line)
    return out


def _num(s: str) -> int | None:
    s = s.replace(",", "").replace("\u00a0", "")
    return int(s) if s.isdigit() else None


def parse_attendance(text: str) -> tuple[int | None, int | None, float | None]:
    """'17,500 / 18,000' → (17500, 18000, 0.972); '13,128 (100%)' → (13128, 13128, 1.0); '150' → (150, None, None)."""
    t = text.replace("\u2009", "").replace("\u00a0", " ")
    m = re.search(r"([\d,]+)\s*/\s*([\d,]+)", t)
    if m:
        att, cap = _num(m.group(1)), _num(m.group(2))
        if att is not None and cap:
            return att, cap, round(min(att / cap, 1.0), 3)
    m = re.search(r"([\d,]+)\s*\(\s*([\d.]+)\s*%\s*\)", t)
    if m:
        att, share = _num(m.group(1)), float(m.group(2)) / 100
        if att is not None and share > 0:
            return att, round(att / share), round(min(share, 1.0), 3)
    m = re.match(r"\s*([\d,]{2,})\b", t)
    return (_num(m.group(1)), None, None) if m else (None, None, None)


def _state_for(cell: dict | None, city: str, state_cell: dict | None) -> str | None:
    if state_cell:
        for v in [state_cell["text"], *state_cell["links"]]:
            if s := normalize_state(v):
                return s
    for title in (cell or {}).get("links", []):
        if ", " in title:
            suffix = title.rsplit(", ", 1)[1]
            if s := normalize_state(suffix):
                return s
        if code := CITY_STATES.get(title.casefold()):
            return STATES[code]
    code = CITY_STATES.get(city.casefold())
    return STATES[code] if code else None


def _col(header: list[str], *names: str) -> int | None:
    for i, h in enumerate(header):
        h = h.casefold()
        if any(h == n or h.startswith(n + " ") or h.startswith(n + "(") for n in names):
            return i
    return None


def extract_shows(html: str, tour: str) -> list[dict]:
    """US engagements from a tour article. A multi-night run sharing one box score is one engagement."""
    p = _Tables()
    p.feed(html)
    shows = []
    for table in p.tables:
        g = _grid(table)
        if len(g) < 2:
            continue
        header = [c["text"] for c in g[0]]
        i_city, i_att = _col(header, "city"), _col(header, "attendance")
        if i_city is None or i_att is None:
            continue
        i_date, i_venue = _col(header, "date"), _col(header, "venue")
        i_country, i_state = _col(header, "country"), _col(header, "state")
        year = (re.search(r"\b(19|20)\d{2}\b", header[i_date]) or [None])[0] if i_date is not None else None
        prev = None
        for line in g[1:]:
            if len(line) <= max(i_city, i_att) or len({id(c) for c in line}) == 1:
                continue
            city_cell, att_cell = line[i_city], line[i_att]
            city = city_cell["text"]
            if not city or city.casefold() == "total" or (i_date is not None and line[i_date]["text"].casefold() == "total"):
                continue
            country = line[i_country]["text"] if i_country is not None and i_country < len(line) else ""
            state = _state_for(city_cell, city, line[i_state] if i_state is not None and i_state < len(line) else None)
            if country and not US_COUNTRY.match(country):
                continue
            if not state:
                if not country:
                    continue  # no country column and no US state: not a US show
                state = "Unknown"
            date = line[i_date]["text"] if i_date is not None else ""
            venue = line[i_venue]["text"] if i_venue is not None and i_venue < len(line) else ""
            if prev and prev["_att"] is att_cell and prev["city"] == city and prev["venue"] == venue:
                prev["dates"].append(date)
                continue
            att, cap, fill = parse_attendance(att_cell["text"])
            prev = {"tour": tour, "year": year, "dates": [date], "city": city, "state": state, "venue": venue,
                    "attendance": att, "capacity": cap, "fill": fill,
                    "sold_out": None if fill is None else fill >= SOLD_OUT_FILL, "_att": att_cell}
            shows.append(prev)
    # Repeat rows for a city are often unlinked; reuse the state resolved elsewhere in the article.
    learned = {s["city"].casefold(): s["state"] for s in shows if s["state"] != "Unknown"}
    for s in shows:
        s.pop("_att", None)
        s["shows"] = len(s["dates"])
        if s["state"] == "Unknown":
            s["state"] = learned.get(s["city"].casefold(), "Unknown")
    return _annotate(shows)


def _annotate(shows: list[dict]) -> list[dict]:
    """Venue lookups, recomputed on every load so venue-list edits apply to cached tours too."""
    for s in shows:
        code = _STATE_CODE.get(s["state"])
        s["ticketer"] = venues.ticketer_for(s["venue"], s["city"], code, s["year"])
        s["venue_type"] = venues.venue_type_for(s["venue"], s["city"], code)
    return shows


def _venue_capacities(shows: list[dict]) -> None:
    """Per-night capacity from the box score (capacity ÷ dates); shows without one borrow the median
    from the same venue's other box scores, else stay None."""
    seen: dict[tuple, list[int]] = {}
    for s in shows:
        per = round(s["capacity"] / s["shows"]) if s["capacity"] and s["shows"] else None
        s["venue_capacity"] = per
        if per and s["venue"]:
            seen.setdefault((venues.key(s["venue"]), s["city"].casefold()), []).append(per)
    for s in shows:
        if s["venue_capacity"] is None and s["venue"]:
            got = sorted(seen.get((venues.key(s["venue"]), s["city"].casefold()), []))
            s["venue_capacity"] = got[len(got) // 2] if got else None


def summarize(shows: list[dict]) -> dict:
    """Rank states by a popularity index (0-100): 50% smoothed sell-out rate, 20% average fill,
    30% sold-out show dates (log-scaled against the artist's busiest state)."""
    _venue_capacities(shows)
    known = [s for s in shows if s["sold_out"] is not None]
    us_rate = sum(s["sold_out"] for s in known) / len(known) if known else None
    prior = us_rate if us_rate is not None else 0.5
    states = {}
    for s in shows:
        if s["state"] != "Unknown":
            states.setdefault(s["state"], []).append(s)
    sold_dates = {st: sum(s["shows"] for s in ss if s["sold_out"]) for st, ss in states.items()}
    peak = max(sold_dates.values(), default=0)
    rows = []
    for state, ss in states.items():
        k = [s for s in ss if s["sold_out"] is not None]
        sold = sum(s["sold_out"] for s in k)
        smoothed = (sold + PRIOR_WEIGHT * prior) / (len(k) + PRIOR_WEIGHT)
        avg_fill = sum(s["fill"] for s in k) / len(k) if k else None
        volume = math.log1p(sold_dates[state]) / math.log1p(peak) if peak else 0.0
        index = round(100 * (0.5 * smoothed + 0.2 * avg_fill + 0.3 * volume), 1) if k else None
        cities = sorted({s["city"] for s in ss})
        tix: dict[str, int] = {}
        for s in ss:
            if s["ticketer"] != "Unknown":
                tix[s["ticketer"]] = tix.get(s["ticketer"], 0) + 1
        rows.append({
            "state": state, "engagements": len(ss), "show_dates": sum(s["shows"] for s in ss),
            "with_capacity": len(k), "sold_out": sold, "sold_out_dates": sold_dates[state],
            "sellout_rate": round(sold / len(k), 3) if k else None,
            "avg_fill": round(avg_fill, 3) if avg_fill is not None else None,
            "attendance": sum(s["attendance"] or 0 for s in ss) or None,
            "popularity_index": index,
            "vs_us": round(smoothed / prior, 2) if k and prior else None,
            "cities": cities,
            "ticketers": dict(sorted(tix.items(), key=lambda kv: -kv[1])),
        })
    rows.sort(key=lambda r: (r["popularity_index"] is None, -(r["popularity_index"] or 0), -(r["attendance"] or 0)))
    for rank, r in enumerate(rows, 1):
        r["rank"] = rank
    order = {r["state"]: r["rank"] for r in rows}
    listed = sorted(shows, key=lambda s: (order.get(s["state"], 999), -(s["fill"] or 0), -(s["attendance"] or 0)))
    return {
        "us_engagements": len(shows),
        "us_show_dates": sum(s["shows"] for s in shows),
        "with_capacity": len(known),
        "sold_out": sum(s["sold_out"] for s in known),
        "us_sellout_rate": round(us_rate, 3) if us_rate is not None else None,
        "unknown_state": sum(1 for s in shows if s["state"] == "Unknown"),
        "by_state": rows,
        "shows": listed,
    }


def _api(wiki, params: dict) -> dict:
    q = urllib.parse.urlencode({**params, "format": "json", "formatversion": 2})
    return _request(f"https://{wiki._lang}.wikipedia.org/w/api.php?{q}", headers=wiki._headers)


def tour_titles(wiki, artist_title: str) -> list[str]:
    resp = _api(wiki, {"action": "query", "list": "categorymembers", "cmtitle": f"Category:{artist_title} concert tours",
                       "cmnamespace": 0, "cmlimit": 50})
    return [m["title"] for m in resp.get("query", {}).get("categorymembers", [])][:MAX_TOURS]


def _page_html(wiki, title: str) -> str:
    """Rendered article HTML. The REST endpoint is served from Wikimedia's CDN cache, so it's quicker and
    lighter than action=parse (which re-renders); fall back to parse if REST fails."""
    url = f"https://{wiki._lang}.wikipedia.org/api/rest_v1/page/html/{urllib.parse.quote(title.replace(' ', '_'), safe='')}"
    try:
        return _request(url, headers=wiki._headers, text=True)
    except SourceError as e:
        if "rate-limiting" in str(e):
            raise
        return _api(wiki, {"action": "parse", "page": title, "prop": "text", "redirects": 1})["parse"]["text"]


def fetch(wiki, artist_title: str) -> dict:
    """Tour history for a resolved Wikipedia artist title. Cached for an hour in memory and, per tour
    article, for a day on disk, so repeat searches and server restarts don't refetch from Wikipedia."""
    hit = _cache.get(artist_title)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    errors = []
    titles = cache.get("tour-lists", f"{wiki._lang}:{artist_title}", DISK_CACHE_SECONDS)
    if titles is None:
        titles = tour_titles(wiki, artist_title)
        cache.put("tour-lists", f"{wiki._lang}:{artist_title}", titles)
    # One page at a time: Wikimedia asks API clients not to send parallel requests, and bursts get
    # rate-limited (HTTP 429 with ~50 s waits), which is slower than fetching serially.
    results = []
    for title in titles:
        shows = cache.get("tour-pages", f"{wiki._lang}:{title}", DISK_CACHE_SECONDS)
        if shows is None:
            try:
                shows = extract_shows(_page_html(wiki, title), title)
                cache.put("tour-pages", f"{wiki._lang}:{title}", shows)
            except (SourceError, KeyError) as e:
                errors.append(f"{title}: {e}")
                shows = []
                if "rate-limiting" in str(e):
                    break  # the rest would be refused too; the next search picks up where this left off
        results.append((title, _annotate(shows)))
    skipped = len(titles) - len(results)
    if skipped:
        errors.append(f"{skipped} more tour article(s) skipped")
    shows = [s for _, ss in results for s in ss]
    out = {
        **summarize(shows),
        "tours_checked": len(titles),
        "tours_with_us_shows": [{"title": t, "url": f"https://{wiki._lang}.wikipedia.org/wiki/{urllib.parse.quote(t.replace(' ', '_'))}"}
                                for t, ss in results if ss],
        "errors": errors,
    }
    if not errors:
        _cache[artist_title] = (time.time(), out)
    return out


def for_location(result: dict, state: str | None, city: str | None) -> dict | None:
    """The entered state's ranking and shows (optionally narrowed to the entered city)."""
    st = normalize_state(state)
    if not st:
        return None
    row = next((r for r in result["by_state"] if r["state"] == st), None)
    shows = [s for s in result["shows"] if s["state"] == st]
    city_shows = [s for s in shows if city and s["city"].casefold() == city.strip().casefold()]
    return {"state": st, "summary": row, "states_ranked": len(result["by_state"]),
            "city": city.strip() if city else None, "city_shows": len(city_shows),
            "city_sold_out": sum(1 for s in city_shows if s["sold_out"])}
