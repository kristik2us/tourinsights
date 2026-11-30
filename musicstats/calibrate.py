"""Fit model parameters to real past on-sale outcomes.

History CSV columns. Outcome columns may be blank when they're unknown:
  artist, spotify_popularity, spotify_followers, spotify_monthly_listeners, lastfm_listeners, lastfm_playcount,
  wikipedia_daily_views, wikipedia_momentum,
  capacity, shows, verified_fan, presale_sold_out, onsale_sold_out,
  observed_sessions, observed_bot_percent
"""

import csv
import math
from dataclasses import replace

from .model import Params, _estimate_core, engagement, fan_base, momentum_multiplier
from .sources import ArtistData


def _f(v):
    try:
        return float(v) if v is not None and str(v).strip() != "" else None
    except ValueError:
        return None


def _b(v):
    s = str(v or "").strip().lower()
    if s == "":
        return None
    return s in {"1", "true", "yes", "y"}


def _rows(path: str):
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            data = ArtistData(
                name=r.get("artist", ""),
                spotify_popularity=_f(r.get("spotify_popularity")),
                spotify_followers=int(_f(r.get("spotify_followers")) or 0) or None,
                spotify_monthly_listeners=int(_f(r.get("spotify_monthly_listeners")) or 0) or None,
                lastfm_listeners=int(_f(r.get("lastfm_listeners")) or 0) or None,
                lastfm_playcount=int(_f(r.get("lastfm_playcount")) or 0) or None,
                wiki_daily_views=_f(r.get("wikipedia_daily_views")),
                wiki_momentum=_f(r.get("wikipedia_momentum")),
            )
            yield data, r


def _fit_logistic(xs: list[float], ys: list[int], k: float, b: float, steps: int = 5000, lr: float = 0.05):
    for _ in range(steps):
        gk = gb = 0.0
        for x, y in zip(xs, ys):
            pred = 1 / (1 + math.exp(-(k * x + b)))
            gk += (pred - y) * x
            gb += pred - y
        # Light L2 pull toward the priors keeps tiny datasets from diverging.
        k -= lr * (gk / len(xs) + 0.01 * (k - 2.5))
        b -= lr * (gb / len(xs) + 0.01 * b)
    return k, b


def calibrate(path: str, base: Params | None = None) -> tuple[Params, dict]:
    p = base or Params()
    report: dict = {}
    rows = [(d, r) for d, r in _rows(path) if fan_base(d, p) and _f(r.get("capacity"))]
    report["usable_rows"] = len(rows)

    def core(d, r, params):
        eng = engagement(d)
        return _estimate_core(
            fan_base(d, params), 0.5 if eng is None else eng, int(_f(r["capacity"])),
            int(_f(r.get("shows")) or params.default_tour_shows), bool(_b(r.get("verified_fan"))), params, momentum_multiplier(d, params),
        )

    # 1. Demand scale from observed queue sizes.
    ratios = []
    for d, r in rows:
        obs = _f(r.get("observed_sessions"))
        if obs:
            est = core(d, r, p)
            bot_pct = _f(r.get("observed_bot_percent"))
            obs_humans = obs * (1 - (bot_pct / 100 if bot_pct is not None else est["share"]))
            if est["humans"] > 0:
                ratios.append(obs_humans / est["humans"])
    if ratios:
        scale = math.exp(sum(math.log(x) for x in ratios) / len(ratios))
        p = replace(p, intent_base=p.intent_base * scale, intent_engagement_boost=p.intent_engagement_boost * scale)
        report["demand_scale"] = round(scale, 3)

    # 2. Sell-out curve from presale/onsale outcomes.
    xs, ys = [], []
    for d, r in rows:
        eng = engagement(d)
        eng = 0.5 if eng is None else eng
        cap = _f(r["capacity"])
        shows = _f(r.get("shows")) or p.default_tour_shows
        demand = fan_base(d, p) * (p.intent_base + p.intent_engagement_boost * eng) * momentum_multiplier(d, p) / shows * p.tickets_per_buyer
        pre_inv = cap * p.presale_inventory_share
        pre_dem = demand * p.presale_eligible_share
        sold = min(pre_inv, pre_dem)
        for outcome, dem, inv in ((r.get("presale_sold_out"), pre_dem, pre_inv), (r.get("onsale_sold_out"), demand - sold, cap - sold)):
            y = _b(outcome)
            if y is not None and dem > 0 and inv > 0:
                xs.append(math.log(dem / inv))
                ys.append(int(y))
    if len(xs) >= 4 and 0 < sum(ys) < len(ys):
        k, b = _fit_logistic(xs, ys, p.sellout_k, p.sellout_b)
        p = replace(p, sellout_k=round(k, 4), sellout_b=round(b, 4))
        report["sellout_curve"] = {"k": p.sellout_k, "b": p.sellout_b, "observations": len(xs)}
    else:
        report["sellout_curve"] = "skipped (need >=4 outcomes including both sold-out and not)"

    # 3. Bot share level from observed bot percentages.
    bot_ratios = []
    for d, r in rows:
        obs = _f(r.get("observed_bot_percent"))
        if obs is not None:
            est = core(d, r, p)["share"]
            if est > 0:
                bot_ratios.append((obs / 100) / est)
    if bot_ratios:
        s = sum(bot_ratios) / len(bot_ratios)
        p = replace(p, bot_floor=min(p.bot_floor * s, 0.9), bot_ceiling=min(p.bot_ceiling * s, 0.95))
        report["bot_scale"] = round(s, 3)

    return p, report
