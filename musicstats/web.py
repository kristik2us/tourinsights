"""Local web UI: enter artist / venue / city / state and download the stats as CSV or JSON."""

import argparse
import base64
import hmac
import ipaddress
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import complaints, config, tours
from . import venue_capacity as venue_capacity_lookup
from .model import Params, estimate_show, popularity_score
from .sources import ArtistData, SourceError, clients_from_env, fetch_artist

STATIC = Path(__file__).resolve().parent / "static"
MAX_BODY = 64 * 1024
DEMAND_SOURCES = {"spotify", "lastfm", "wikipedia"}

_clients_lock = threading.Lock()
_clients: dict | None = None


def _get_clients() -> dict:
    global _clients
    with _clients_lock:
        if _clients is None:
            _clients = clients_from_env()
        return _clients


def _is_loopback_host(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_demo_password(host: str, password: str | None) -> None:
    if not password and not _is_loopback_host(host):
        raise ValueError("MUSICSTATS_DEMO_PASSWORD is required when binding to a non-loopback host")


def _num(v, cast=float, *, positive=False):
    if v is None or str(v).strip() == "":
        return None
    try:
        n = cast(float(str(v).replace(",", "")))
    except ValueError:
        raise ValueError(f"not a number: {v!r}")
    if positive and n <= 0:
        raise ValueError(f"must be greater than zero: {v!r}")
    if n < 0:
        raise ValueError(f"must be non-negative: {v!r}")
    return n


def analyze(req: dict, params: Params, clients: dict) -> dict:
    artist = (req.get("artist") or "").strip()
    if not artist:
        raise ValueError("artist is required")
    venue = (req.get("venue") or "").strip() or None
    city = (req.get("city") or "").strip()
    state = (req.get("state") or "").strip()
    capacity = _num(req.get("capacity"), int, positive=True)
    shows = _num(req.get("shows"), int, positive=True)
    verified = bool(req.get("verified_fan"))

    window = req.get("news_window") or "month"
    if window not in complaints.WINDOWS:
        raise ValueError(f"news_window must be one of {', '.join(complaints.WINDOWS)}")

    def get_capacity():
        if capacity is not None:
            return {"capacity": capacity, "source": "entered"}
        if venue and "wikipedia" in clients:
            hit = venue_capacity_lookup.lookup(clients["wikipedia"], venue, city or None, tours.normalize_state(state))
            if hit:
                return {**hit, "source": "wikipedia"}
        return None

    def get_news():
        if not (req.get("include_news", True) and "google_news" in clients):
            return None, []
        items, nerrs = complaints.fetch(clients["google_news"], data.name, window=window)
        return {**complaints.analyze(items, data.name), "window": window}, nerrs

    def get_tours():
        if not (req.get("include_tours", True) and "wikipedia" in clients and data.wiki_title):
            return None, None
        try:
            th = tours.fetch(clients["wikipedia"], data.wiki_title)
            return {**th, "location": tours.for_location(th, state, city)}, None
        except SourceError as e:
            return None, str(e)

    # The lookups hit different services, so run them side by side instead of one after another.
    with ThreadPoolExecutor(max_workers=3) as pool:
        cap_job = pool.submit(get_capacity)
        data = fetch_artist(artist, clients) if clients else ArtistData(name=artist)
        news_job, tours_job = pool.submit(get_news), pool.submit(get_tours)

        # Manual values override or fill in for missing API data.
        for key, cast in (("spotify_popularity", float), ("spotify_followers", int), ("spotify_monthly_listeners", int),
                          ("lastfm_listeners", int), ("lastfm_playcount", int),
                          ("wiki_daily_views", float), ("wiki_momentum", float)):
            v = _num(req.get(key), cast)
            if v is not None:
                setattr(data, key, v)
        if data.spotify_popularity is not None:
            data.spotify_popularity = min(data.spotify_popularity, 100)

        venue_capacity = cap_job.result()
        news, nerrs = news_job.result()
        tour_history, terr = tours_job.result()
    if nerrs:
        data.errors["google_news"] = "; ".join(nerrs[:3])
    if terr:
        data.errors["wikipedia_tours"] = terr
    elif tour_history and tour_history["errors"]:
        data.errors["wikipedia_tours"] = "; ".join(tour_history["errors"][:3])

    score, parts = popularity_score(data)
    est = estimate_show(data, params, capacity=venue_capacity["capacity"] if venue_capacity else None,
                        venue_name=venue, shows=shows, verified_fan=verified)

    warnings = []
    demand = DEMAND_SOURCES & set(clients)
    if not demand:
        warnings.append("No data sources enabled. Using only the manual metrics you entered.")
    elif demand == {"wikipedia"}:
        warnings.append("Only Wikipedia is enabled. Add a Last.fm key (or manual metrics) for sharper estimates.")
    if data.spotify_url and data.spotify_monthly_listeners is None and data.spotify_followers is None:
        warnings.append("Spotify's API doesn't return monthly listeners or followers. Copy them from the artist's "
                        "Spotify page into Manual metrics to use them in the score.")
    if est is None:
        warnings.append("Not enough data for a show estimate. Add API keys or enter followers/listeners manually.")
    if state and not tours.normalize_state(state):
        warnings.append(f"'{state}' isn't a US state, so it can't be matched to state popularity.")

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "input": {"artist": artist, "venue": venue, "city": city or None, "state": state or None,
                  "capacity": capacity, "shows": shows, "verified_fan": verified},
        "artist": data.name,
        "popularity_score": score,
        "popularity_components": parts,
        "metrics": {
            "spotify_popularity": data.spotify_popularity,
            "spotify_followers": data.spotify_followers,
            "spotify_monthly_listeners": data.spotify_monthly_listeners,
            "spotify_genres": data.spotify_genres[:5],
            "spotify_latest_release": data.spotify_latest_release,
            "spotify_latest_release_date": data.spotify_latest_release_date,
            "spotify_release_count": data.spotify_release_count,
            "spotify_url": data.spotify_url,
            "lastfm_listeners": data.lastfm_listeners,
            "lastfm_playcount": data.lastfm_playcount,
            "wikipedia_article": data.wiki_title,
            "wikipedia_daily_views": data.wiki_daily_views,
            "wikipedia_momentum": data.wiki_momentum,
        },
        "estimate": asdict(est) if est else None,
        "venue_capacity": venue_capacity,
        "news": news,
        "tour_history": tour_history,
        "warnings": warnings,
        "errors": data.errors,
        "sources_enabled": sorted(clients),
    }


class Handler(BaseHTTPRequestHandler):
    params: Params
    demo_password: str | None = None

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _authorized(self) -> bool:
        if self.demo_password is None:
            return True
        scheme, separator, token = self.headers.get("Authorization", "").partition(" ")
        if not separator or scheme.casefold() != "basic":
            return False
        try:
            credentials = base64.b64decode(token, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        _, separator, password = credentials.partition(":")
        return bool(separator) and hmac.compare_digest(
            password.encode("utf-8"), self.demo_password.encode("utf-8")
        )

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="musicstats demo", charset="UTF-8"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        if not self._require_auth():
            return
        if self.path in ("/", "/index.html"):
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self._json(200, {"sources_enabled": sorted(_get_clients())})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._require_auth():
            return
        if self.path != "/api/analyze":
            return self._json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._json(413, {"error": "request too large"})
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("expected a JSON object")
            self._json(200, analyze(req, self.params, _get_clients()))
        except (ValueError, json.JSONDecodeError) as e:
            self._json(400, {"error": str(e)})

    def log_message(self, fmt, *args):
        pass


def main(argv=None):
    config.load_dotenv()
    ap = argparse.ArgumentParser(prog="musicstats.web")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--calibration", default=str(config.DEFAULT_CALIBRATION))
    args = ap.parse_args(argv)
    demo_password = config.get("MUSICSTATS_DEMO_PASSWORD")
    try:
        _validate_demo_password(args.host, demo_password)
    except ValueError as e:
        ap.error(str(e))
    Handler.demo_password = demo_password
    Handler.params = Params.load(args.calibration)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"musicstats web UI at http://{args.host}:{args.port}  (sources: {', '.join(sorted(_get_clients())) or 'none - manual mode'})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
