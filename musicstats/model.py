"""Demand model: popularity score, sell-out odds, waiting-room size, and bot share.

All outputs are *estimates*. Nobody outside the ticketing platform can observe real
queue traffic, so this model infers it from public demand signals. The default
parameters below are reasonable starting assumptions. Run `musicstats calibrate` with
real past on-sale outcomes to fit them to your data.
"""

import json
import math
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .sources import ArtistData

VENUE_CAPACITY_HINTS = [
    ("stadium", 50000),
    ("field", 45000),
    ("park", 40000),
    ("arena", 16000),
    ("center", 15000),
    ("centre", 15000),
    ("amphitheat", 15000),
    ("pavilion", 12000),
    ("garden", 18000),
    ("coliseum", 12000),
    ("bowl", 17000),
    ("auditorium", 3000),
    ("theatre", 2500),
    ("theater", 2500),
    ("hall", 2000),
    ("ballroom", 1500),
    ("club", 800),
    ("bar", 300),
]
DEFAULT_CAPACITY = 5000


@dataclass
class Params:
    # Fraction of the fan base that actively tries to buy for a tour (before engagement scaling).
    intent_base: float = 0.01
    intent_engagement_boost: float = 0.04
    # Last.fm listeners → total fan-base multiplier when Spotify followers are unavailable.
    lastfm_to_fanbase: float = 8.0
    # Spotify monthly listeners → fan base. Monthly listeners include casual listeners, so this is a 1:1 starting point.
    monthly_listeners_to_fanbase: float = 1.0
    # Median daily Wikipedia views → fan base; a noisy proxy used only when Spotify and Last.fm are both missing.
    wiki_to_fanbase: float = 1500.0
    # Demand multiplier from Wikipedia momentum (last 30 days ÷ yearly median), dampened and capped.
    momentum_exponent: float = 0.5
    momentum_min: float = 0.75
    momentum_max: float = 1.5
    tickets_per_buyer: float = 2.5
    presale_inventory_share: float = 0.45
    presale_eligible_share: float = 0.40
    # Logistic sell-out curve on ln(demand / inventory).
    sellout_k: float = 2.5
    sellout_b: float = -0.6
    # Real people open more than one session (phones, laptops, friends helping).
    sessions_per_human: float = 1.7
    # Bot share of waiting-room sessions = floor + (ceiling - floor) * scarcity-driven curve.
    bot_floor: float = 0.08
    bot_ceiling: float = 0.65
    bot_k: float = 1.6
    bot_b: float = -1.0
    # Verified-fan / registration-gated sales block a portion of bot sessions.
    verified_fan_bot_reduction: float = 0.55
    default_tour_shows: int = 30

    @classmethod
    def load(cls, path: Path | None) -> "Params":
        if path and Path(path).exists():
            raw = json.loads(Path(path).read_text())
            known = {f.name for f in fields(cls)}
            return cls(**{k: v for k, v in raw.items() if k in known})
        return cls()

    def save(self, path: Path) -> None:
        Path(path).write_text(json.dumps(asdict(self), indent=2))


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def _lognorm(value: float | None, ceiling: float, floor: float = 1.0) -> float | None:
    if not value or value <= 0:
        return None
    return _clamp((math.log10(value) - math.log10(floor)) / (math.log10(ceiling) - math.log10(floor)))


def engagement(data: ArtistData) -> float | None:
    """Plays per listener on Last.fm: a proxy for fan intensity (10 → 0, 1000 → 1)."""
    if not data.lastfm_listeners or not data.lastfm_playcount:
        return None
    return _clamp((math.log10(data.lastfm_playcount / data.lastfm_listeners) - 1) / 2)


def popularity_score(data: ArtistData) -> tuple[float | None, dict]:
    components = {
        "spotify_popularity": (data.spotify_popularity / 100 if data.spotify_popularity is not None else None, 0.35),
        "spotify_followers": (_lognorm(data.spotify_followers, 1e8, 1e3), 0.25),
        "spotify_monthly_listeners": (_lognorm(data.spotify_monthly_listeners, 1e8, 1e3), 0.25),
        "lastfm_listeners": (_lognorm(data.lastfm_listeners, 1e7, 1e3), 0.20),
        "fan_engagement": (engagement(data), 0.20),
        "wikipedia_attention": (_lognorm(data.wiki_daily_views, 5e4, 10), 0.15),
    }
    available = {k: (v, w) for k, (v, w) in components.items() if v is not None}
    if not available:
        return None, {}
    total_w = sum(w for _, w in available.values())
    score = 100 * sum(v * w for v, w in available.values()) / total_w
    return round(score, 1), {k: round(v * 100, 1) for k, (v, _) in available.items()}


def fan_base(data: ArtistData, p: Params) -> int | None:
    candidates = []
    if data.spotify_followers:
        candidates.append(data.spotify_followers)
    if data.spotify_monthly_listeners:
        candidates.append(data.spotify_monthly_listeners * p.monthly_listeners_to_fanbase)
    if data.lastfm_listeners:
        candidates.append(data.lastfm_listeners * p.lastfm_to_fanbase)
    if not candidates and data.wiki_daily_views:
        candidates.append(data.wiki_daily_views * p.wiki_to_fanbase)
    return int(max(candidates)) if candidates else None


def momentum_multiplier(data: ArtistData, p: Params) -> float:
    if not data.wiki_momentum or data.wiki_momentum <= 0:
        return 1.0
    return _clamp(data.wiki_momentum ** p.momentum_exponent, p.momentum_min, p.momentum_max)


def guess_capacity(venue_name: str | None) -> tuple[int, bool]:
    """Returns (capacity, is_guess)."""
    name = (venue_name or "").lower()
    for hint, cap in VENUE_CAPACITY_HINTS:
        if hint in name:
            return cap, True
    return DEFAULT_CAPACITY, True


def sellout_probability(demand_tickets: float, inventory: float, p: Params) -> float:
    if inventory <= 0:
        return 1.0
    if demand_tickets <= 0:
        return 0.0
    return _sigmoid(p.sellout_k * math.log(demand_tickets / inventory) + p.sellout_b)


def bot_share(scarcity: float, p: Params, verified_fan: bool) -> float:
    """Share of waiting-room sessions that are automated. Grows with scarcity (resale profit)."""
    curve = _sigmoid(p.bot_k * math.log(max(scarcity, 1e-6)) + p.bot_b)
    share = p.bot_floor + (p.bot_ceiling - p.bot_floor) * curve
    if verified_fan:
        share *= 1 - p.verified_fan_bot_reduction
    return _clamp(share, 0.0, 0.95)


@dataclass
class ShowEstimate:
    capacity: int
    capacity_is_guess: bool
    active_buyers: int
    demand_ratio: float
    presale_sellout_probability: float
    onsale_sellout_probability: float
    human_sessions: int
    bot_sessions: int
    total_sessions: int
    human_percent: float
    bot_percent: float
    sessions_low: int
    sessions_high: int


def _estimate_core(fans: int, eng: float, capacity: int, shows: int, verified_fan: bool, p: Params, intent_scale: float):
    intent = (p.intent_base + p.intent_engagement_boost * eng) * intent_scale
    buyers = fans * intent / max(shows, 1)
    demand_tix = buyers * p.tickets_per_buyer

    presale_inv = capacity * p.presale_inventory_share
    presale_demand = demand_tix * p.presale_eligible_share
    presale_sold = min(presale_inv, presale_demand)
    onsale_inv = capacity - presale_sold
    onsale_demand = demand_tix - presale_sold

    scarcity = demand_tix / capacity
    share = bot_share(scarcity, p, verified_fan)
    humans = buyers * p.sessions_per_human
    bots = humans * share / (1 - share)
    return {
        "buyers": buyers,
        "ratio": scarcity,
        "p_pre": sellout_probability(presale_demand, presale_inv, p),
        "p_on": sellout_probability(onsale_demand, onsale_inv, p),
        "humans": humans,
        "bots": bots,
        "share": share,
    }


def estimate_show(
    data: ArtistData,
    p: Params,
    capacity: int | None = None,
    venue_name: str | None = None,
    shows: int | None = None,
    verified_fan: bool = False,
) -> ShowEstimate | None:
    if capacity is not None and capacity <= 0:
        raise ValueError("capacity must be greater than zero")
    if shows is not None and shows <= 0:
        raise ValueError("shows must be greater than zero")
    fans = fan_base(data, p)
    if not fans:
        return None
    if capacity:
        cap, guessed = capacity, False
    else:
        cap, guessed = guess_capacity(venue_name)
    n_shows = shows or p.default_tour_shows
    eng = engagement(data)
    eng = 0.5 if eng is None else eng
    hype = momentum_multiplier(data, p)

    mid = _estimate_core(fans, eng, cap, n_shows, verified_fan, p, hype)
    low = _estimate_core(fans, eng, cap, n_shows, verified_fan, p, 0.5 * hype)
    high = _estimate_core(fans, eng, cap, n_shows, verified_fan, p, 2.0 * hype)
    total = mid["humans"] + mid["bots"]
    return ShowEstimate(
        capacity=cap,
        capacity_is_guess=guessed,
        active_buyers=round(mid["buyers"]),
        demand_ratio=round(mid["ratio"], 2),
        presale_sellout_probability=round(mid["p_pre"], 3),
        onsale_sellout_probability=round(mid["p_on"], 3),
        human_sessions=round(mid["humans"]),
        bot_sessions=round(mid["bots"]),
        total_sessions=round(total),
        human_percent=round(100 * (1 - mid["share"]), 1),
        bot_percent=round(100 * mid["share"], 1),
        sessions_low=round(low["humans"] + low["bots"]),
        sessions_high=round(high["humans"] + high["bots"]),
    )
