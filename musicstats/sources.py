"""API clients for Spotify, Last.fm, Wikipedia, and Google News (stdlib only)."""

import base64
import json
import re
import statistics
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.utils import parsedate_to_datetime

from . import cache, config

TIMEOUT = 15
MAX_RETRY_WAIT = 5
# host -> time its Retry-After expires; requests to a throttled host fail instantly until then.
_blocked_until: dict[str, float] = {}


class SourceError(Exception):
    pass


def _wait_text(seconds: float) -> str:
    if seconds >= 5400:
        return f"{round(seconds / 3600)} h"
    if seconds >= 90:
        return f"{round(seconds / 60)} min"
    return f"{round(seconds)} s"


def _request(url: str, *, data: bytes | None = None, headers: dict | None = None, retries: int = 3,
             text: bool = False):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    host = urllib.parse.urlsplit(url).netloc
    if (left := _blocked_until.get(host, 0) - time.time()) > 0:
        raise SourceError(f"{host} is rate-limiting requests; try again in about {_wait_text(left)}")
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = resp.read().decode()
                return body if text else json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = float(e.headers.get("Retry-After") or 2 ** attempt)
                except ValueError:  # an HTTP date rather than seconds
                    wait = 60.0
                # Long waits (Wikimedia asks for ~50 s when busy) would stall the whole search; give up instead.
                if wait > MAX_RETRY_WAIT or attempt == retries - 1:
                    _blocked_until[host] = time.time() + wait
                    raise SourceError(f"{host} is rate-limiting requests; try again in about {_wait_text(wait)}") from e
                time.sleep(wait)
                continue
            raise SourceError(f"HTTP {e.code} from {host}") from e
        except urllib.error.URLError as e:
            raise SourceError(f"Network error: {e.reason}") from e
    raise SourceError("Retries exhausted")


@dataclass
class ArtistData:
    name: str
    spotify_popularity: float | None = None
    spotify_followers: int | None = None
    # Not available from Spotify's API; entered manually from the artist's Spotify page.
    spotify_monthly_listeners: int | None = None
    spotify_genres: list[str] = field(default_factory=list)
    spotify_url: str | None = None
    spotify_latest_release: str | None = None
    spotify_latest_release_date: str | None = None
    spotify_release_count: int | None = None
    lastfm_listeners: int | None = None
    lastfm_playcount: int | None = None
    wiki_title: str | None = None
    wiki_daily_views: float | None = None
    wiki_momentum: float | None = None
    errors: dict[str, str] = field(default_factory=dict)


class Spotify:
    def __init__(self, client_id: str, client_secret: str):
        self._id, self._secret = client_id, client_secret
        self._token: str | None = None
        self._expires = 0.0

    def _auth(self) -> str:
        if self._token and time.time() < self._expires - 30:
            return self._token
        creds = base64.b64encode(f"{self._id}:{self._secret}".encode()).decode()
        resp = _request(
            "https://accounts.spotify.com/api/token",
            data=b"grant_type=client_credentials",
            headers={"Authorization": f"Basic {creds}", "Content-Type": "application/x-www-form-urlencoded"},
        )
        self._token = resp["access_token"]
        self._expires = time.time() + resp.get("expires_in", 3600)
        return self._token

    def artist(self, name: str) -> dict | None:
        q = urllib.parse.urlencode({"q": name, "type": "artist", "limit": 5})
        resp = _request(f"https://api.spotify.com/v1/search?{q}", headers={"Authorization": f"Bearer {self._auth()}"})
        items = resp.get("artists", {}).get("items", [])
        if not items:
            return None
        exact = [a for a in items if a.get("name", "").casefold() == name.casefold()]
        return exact[0] if exact else items[0]

    def releases(self, artist_id: str) -> dict:
        """Albums and singles, newest first (still available in development mode)."""
        q = urllib.parse.urlencode({"include_groups": "album,single", "limit": 10})
        return _request(f"https://api.spotify.com/v1/artists/{artist_id}/albums?{q}",
                        headers={"Authorization": f"Bearer {self._auth()}"})


class LastFM:
    def __init__(self, api_key: str):
        self._key = api_key

    def artist(self, name: str) -> dict | None:
        q = urllib.parse.urlencode(
            {"method": "artist.getinfo", "artist": name, "api_key": self._key, "format": "json", "autocorrect": 1}
        )
        resp = _request(f"https://ws.audioscrobbler.com/2.0/?{q}")
        return resp.get("artist")


MUSIC_DESC = re.compile(
    r"\b(singer|songwriter|band|musician|rapper|group|duo|trio|dj|producer|vocalist|guitarist|"
    r"pianist|composer|music|musical|hip[- ]hop|rock|pop|metal|punk|indie|country|jazz|r&b|"
    r"electronic|supergroup|orchestra|ensemble|boy band|girl group|idol)\b",
    re.I,
)
TITLE_VARIANTS = ("", " (band)", " (musician)", " (singer)", " (rapper)", " (group)", " (DJ)", " (duo)")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).casefold().strip()


class Wikipedia:
    """English Wikipedia page views (human traffic only). No API key needed."""

    def __init__(self, contact: str | None = None, lang: str = "en"):
        ua = f"musicstats/0.1 ({contact})" if contact else "musicstats/0.1 (artist demand research tool)"
        self._headers = {"User-Agent": ua, "Api-User-Agent": ua}
        self._lang = lang

    def resolve_title(self, name: str) -> str | None:
        titles = "|".join(name + v for v in TITLE_VARIANTS)
        q = urllib.parse.urlencode({
            "action": "query", "titles": titles, "redirects": 1, "prop": "pageprops|description",
            "ppprop": "disambiguation", "format": "json", "formatversion": 2,
        })
        resp = _request(f"https://{self._lang}.wikipedia.org/w/api.php?{q}", headers=self._headers)
        query = resp.get("query", {})
        # Map each requested title to the page it finally resolves to (normalization → redirects).
        hops = {n["from"]: n["to"] for n in query.get("normalized", [])}
        hops.update({r["from"]: r["to"] for r in query.get("redirects", [])})
        pages = {p["title"]: p for p in query.get("pages", []) if not p.get("missing") and not p.get("invalid")}
        candidates = []
        for variant in TITLE_VARIANTS:
            t = name + variant
            seen = set()
            while t in hops and t not in seen:
                seen.add(t)
                t = hops[t]
            page = pages.get(t)
            if not page or "disambiguation" in page.get("pageprops", {}):
                continue
            if MUSIC_DESC.search(page.get("description", "")) and page["title"] not in candidates:
                candidates.append(page["title"])
        # A redirect can land on a different act (e.g. "Prince (band)" → "The Revolution"), so prefer titles matching the name.
        for title in candidates:
            if _fold(re.sub(r"\s*\([^)]*\)$", "", title)) == _fold(name):
                return title
        return candidates[0] if candidates else None

    def pageviews(self, title: str, days: int = 365, today: date | None = None) -> list[int]:
        end = (today or date.today()) - timedelta(days=1)
        start = end - timedelta(days=days - 1)
        article = urllib.parse.quote(title.replace(" ", "_"), safe="")
        url = (f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/{self._lang}.wikipedia/"
               f"all-access/user/{article}/daily/{start:%Y%m%d}/{end:%Y%m%d}")
        try:
            items = _request(url, headers=self._headers).get("items", [])
        except SourceError as e:
            if "HTTP 404" in str(e):
                return []
            raise
        return [int(i.get("views", 0)) for i in items]


def summarize_pageviews(views: list[int]) -> tuple[float | None, float | None]:
    """Returns (baseline = median daily views over the window, momentum = last-30-day mean ÷ baseline).

    The median resists news spikes, so it tracks lasting fan interest. Momentum captures current buzz.
    """
    if not views:
        return None, None
    baseline = statistics.median(views)
    if len(views) < 60 or baseline <= 0:
        return round(float(baseline), 1), None
    recent = views[-30:]
    return round(float(baseline), 1), round(sum(recent) / len(recent) / baseline, 2)


class GoogleNews:
    """Google News RSS search (no key). The feed's terms limit it to personal, non-commercial use; see README."""

    URL = "https://news.google.com/rss/search"

    def __init__(self, hl: str = "en-US", gl: str = "US"):
        self._hl, self._gl = hl, gl

    def search(self, query: str, days: int = 30) -> list[dict]:
        # Google throttles repeated feed requests, so reuse results for an hour.
        return _cached("google-news", f"{self._hl}:{self._gl}:{days}:{query}", cache.HOUR,
                       lambda: self._search(query, days))

    def _search(self, query: str, days: int) -> list[dict]:
        q = urllib.parse.urlencode({"q": f"{query} when:{days}d", "hl": self._hl, "gl": self._gl,
                                    "ceid": f"{self._gl}:{self._hl.split('-')[0]}"})
        req = urllib.request.Request(f"{self.URL}?{q}", headers={"User-Agent": "musicstats/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return parse_news_rss(resp.read())
        except urllib.error.HTTPError as e:
            raise SourceError(f"HTTP {e.code} from news.google.com") from e
        except urllib.error.URLError as e:
            raise SourceError(f"Network error: {e.reason}") from e


def parse_news_rss(xml_bytes: bytes) -> list[dict]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise SourceError(f"bad RSS from Google News: {e}") from e
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        source = (it.findtext("source") or "").strip()
        # Google appends " - Outlet" to every headline.
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3]
        try:
            published = parsedate_to_datetime(it.findtext("pubDate") or "").date().isoformat()
        except (TypeError, ValueError):
            published = None
        out.append({"id": (it.findtext("guid") or it.findtext("link") or title).strip(), "title": title,
                    "source": source or None, "url": (it.findtext("link") or "").strip(), "published": published})
    return out


def clients_from_env() -> dict:
    config.load_dotenv()
    clients = {}
    if (config.get("MUSICSTATS_DISABLE_WIKIPEDIA") or "").lower() not in {"1", "true", "yes"}:
        clients["wikipedia"] = Wikipedia(config.get("WIKIMEDIA_CONTACT"))
    if config.get("SPOTIFY_CLIENT_ID") and config.get("SPOTIFY_CLIENT_SECRET"):
        clients["spotify"] = Spotify(config.get("SPOTIFY_CLIENT_ID"), config.get("SPOTIFY_CLIENT_SECRET"))
    if config.get("LASTFM_API_KEY"):
        clients["lastfm"] = LastFM(config.get("LASTFM_API_KEY"))
    if (config.get("MUSICSTATS_DISABLE_GOOGLE_NEWS") or "").lower() not in {"1", "true", "yes"}:
        clients["google_news"] = GoogleNews()
    return clients


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _cached(kind: str, key: str, ttl: float, fn):
    """fn() via the disk cache (None results included). Errors aren't cached."""
    got = cache.get(kind, key, ttl)
    if got is None:
        got = {"v": fn()}
        cache.put(kind, key, got)
    return got["v"]


def fetch_artist(name: str, clients: dict) -> ArtistData:
    data = ArtistData(name=name)
    norm = name.strip().casefold()

    if sp := clients.get("spotify"):
        try:
            a = _cached("spotify-artist", norm, 6 * cache.HOUR, lambda: sp.artist(name))
            if a:
                data.name = a.get("name", name)
                data.spotify_popularity = a.get("popularity")
                data.spotify_followers = _int((a.get("followers") or {}).get("total"))
                data.spotify_genres = a.get("genres") or []
                data.spotify_url = (a.get("external_urls") or {}).get("spotify")
                if a.get("id"):
                    rel = _cached("spotify-releases", a["id"], 6 * cache.HOUR, lambda: sp.releases(a["id"]))
                    items = sorted(rel.get("items") or [], key=lambda x: x.get("release_date") or "", reverse=True)
                    data.spotify_release_count = _int(rel.get("total"))
                    if items:
                        data.spotify_latest_release = items[0].get("name")
                        data.spotify_latest_release_date = items[0].get("release_date")
            else:
                data.errors["spotify"] = "artist not found"
        except SourceError as e:
            data.errors["spotify"] = str(e)

    if fm := clients.get("lastfm"):
        try:
            a = _cached("lastfm-artist", norm, 6 * cache.HOUR, lambda: fm.artist(name))
            if a:
                stats = a.get("stats", {})
                data.lastfm_listeners = _int(stats.get("listeners"))
                data.lastfm_playcount = _int(stats.get("playcount"))
            else:
                data.errors["lastfm"] = "artist not found"
        except SourceError as e:
            data.errors["lastfm"] = str(e)


    if wp := clients.get("wikipedia"):
        lang = getattr(wp, "_lang", "en")
        try:
            # Article titles rarely change and daily views update once a day, so cache both: this is what
            # keeps back-to-back searches working when Wikipedia is rate-limiting.
            title = None
            for n in dict.fromkeys([data.name, name]):
                got = cache.get("wiki-titles", f"{lang}:{n}", 7 * cache.DAY)
                if got is None:
                    got = {"title": wp.resolve_title(n)}
                    cache.put("wiki-titles", f"{lang}:{n}", got)
                if got["title"]:
                    title = got["title"]
                    break
            if title:
                data.wiki_title = title
                vkey = f"{lang}:{title}:{date.today():%Y%m%d}"
                views = cache.get("wiki-views", vkey, cache.DAY)
                if views is None:
                    views = wp.pageviews(title)
                    cache.put("wiki-views", vkey, views)
                data.wiki_daily_views, data.wiki_momentum = summarize_pageviews(views)
            else:
                data.errors["wikipedia"] = "no music article found"
        except SourceError as e:
            data.errors["wikipedia"] = str(e)

    return data
