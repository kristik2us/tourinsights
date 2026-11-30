"""Venue -> usual concert ticketing company.

The built-in list lives in ``musicstats/data/venue_ticketers.json``. Each entry has a name, former
names (``aliases``), city/state code, the current ``ticketer``, and optionally a ``history`` list for
venues that switched companies (``{"until": 2019, "ticketer": "AXS"}`` = shows before 2019 used AXS).
Put your own corrections in
``venue_ticketers.local.json`` at the project root (same format; or set MUSICSTATS_VENUE_TICKETERS to
another path). Local entries win over built-in ones.

A tour can still sell through a different company than the venue's house ticketer, so this is the
venue's *usual* ticketer, not a record of the sale.
"""

import difflib
import json
import os
import re
from pathlib import Path

DATA_FILE = Path(__file__).parent / "data" / "venue_ticketers.json"
LOCAL_FILE = Path(__file__).resolve().parents[1] / "venue_ticketers.local.json"
UNKNOWN = "Unknown"
FUZZY_CUTOFF = 0.88

_GENERIC = re.compile(r"\b(the|at|of|and|arena|center|centre|stadium|field|amphitheatre|amphitheater|theatre|theater|"
                      r"pavilion|coliseum|fieldhouse|park|hall|ballroom|music|live|bowl|garden)\b")


def key(name: str) -> str:
    s = name.casefold().replace("&", " and ").replace("’", "'")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^\s*the\s+", "", s))


def _core(name: str) -> str:
    """Name without generic venue words, used for fuzzy matching ("Toyota Ctr" vs "Toyota Center")."""
    s = name.casefold().replace("&", " and ")
    return re.sub(r"[^a-z0-9]", "", _GENERIC.sub(" ", re.sub(r"\(.*?\)", " ", s)))


class VenueIndex:
    def __init__(self, entries: list[dict]):
        self.by_key: dict[str, list[dict]] = {}
        self.by_core: dict[str, list[dict]] = {}
        for e in entries:
            for n in [e["name"], *e.get("aliases", [])]:
                self.by_key.setdefault(key(n), []).append(e)
                c = _core(n)
                if len(c) >= 4:
                    self.by_core.setdefault(c, []).append(e)

    @staticmethod
    def _pick(cands: list[dict], city: str | None, state: str | None) -> dict | None:
        if not cands:
            return None
        local = [e for e in cands if e.get("_local")]
        if local:
            cands = local
        # A city/state match beats a same-named venue elsewhere.
        for test in (lambda e: city and e.get("city", "").casefold() == city.casefold(),
                     lambda e: state and e.get("state") == state,
                     lambda e: not e.get("city") and not e.get("state")):
            hit = [e for e in cands if test(e)]
            if hit:
                return hit[-1]
        return cands[-1] if len({e["ticketer"] for e in cands}) == 1 else None

    def find(self, venue: str | None, city: str | None = None, state: str | None = None) -> dict | None:
        if not venue:
            return None
        hit = self._pick(self.by_key.get(key(venue), []), city, state)
        if hit:
            return hit
        core = _core(venue)
        if len(core) < 4:
            return None
        hit = self._pick(self.by_core.get(core, []), city, state)
        if hit:
            return hit
        # Spelling variants: only accept a close match in the same state, to avoid cross-country mix-ups.
        if state:
            pool = {c: es for c, es in self.by_core.items() if any(e.get("state") == state for e in es)}
            close = difflib.get_close_matches(core, pool, n=1, cutoff=FUZZY_CUTOFF)
            if close:
                return self._pick([e for e in pool[close[0]] if e.get("state") == state], city, state)
        return None

    def ticketer(self, venue: str | None, city: str | None = None, state: str | None = None,
                 year: int | str | None = None) -> str:
        e = self.find(venue, city, state)
        if not e:
            return UNKNOWN
        try:
            y = int(str(year)[:4]) if year else None
        except ValueError:
            y = None
        if y:
            # history: [{"until": 2021, "ticketer": "Ticketmaster"}, ...] = who sold shows before each year.
            for h in sorted(e.get("history", []), key=lambda h: h["until"]):
                if y < int(h["until"]):
                    return h["ticketer"]
        return e["ticketer"]


    def venue_type(self, venue: str | None, city: str | None = None, state: str | None = None) -> str:
        e = self.find(venue, city, state)
        if e:
            return e.get("type") or type_from_name(e["name"])
        return type_from_name(venue)


# Only words that reliably mean one kind of venue. "Coliseum", "Dome", "Bowl", "Park", "Center" and
# "Pavilion" are used for several kinds, so those venues need an explicit "type" in the JSON.
_TYPE_WORDS = [
    ("Amphitheater", re.compile(r"\b(amphitheat(re|er)|amp)\b")),
    ("Theater", re.compile(r"\b(theat(re|er)|auditorium|music hall|playhouse|opera house)\b")),
    ("Club", re.compile(r"\bballroom\b")),
    ("Arena", re.compile(r"\b(arena|fieldhouse)\b")),
    ("Stadium", re.compile(r"\b(stadium|ballpark|ball park|field)\b")),
]


def type_from_name(name: str | None) -> str:
    if not name:
        return UNKNOWN
    s = name.casefold()
    hits = {t for t, rx in _TYPE_WORDS if rx.search(s)}
    return hits.pop() if len(hits) == 1 else UNKNOWN


def _load(path: Path, local: bool = False) -> list[dict]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text())
    entries = data["venues"] if isinstance(data, dict) else data
    return [{**e, "_local": local} for e in entries if e.get("name") and e.get("ticketer")]


_index: VenueIndex | None = None


def index() -> VenueIndex:
    global _index
    if _index is None:
        local = Path(os.environ.get("MUSICSTATS_VENUE_TICKETERS") or LOCAL_FILE)
        _index = VenueIndex(_load(DATA_FILE) + _load(local, local=True))
    return _index


def ticketer_for(venue: str | None, city: str | None = None, state: str | None = None,
                 year: int | str | None = None) -> str:
    return index().ticketer(venue, city, state, year)


def venue_type_for(venue: str | None, city: str | None = None, state: str | None = None) -> str:
    """Stadium / Arena / Amphitheater / Theater / Club / Festival site, or Unknown when not sure."""
    return index().venue_type(venue, city, state)
