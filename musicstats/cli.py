import argparse
import csv
import json
import sys
from dataclasses import asdict

from . import bots, complaints, config, tours
from .calibrate import _rows as read_metrics_csv
from .calibrate import calibrate
from .model import Params, estimate_show, popularity_score
from .sources import clients_from_env, fetch_artist


def _pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def _int_or_none(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _positive_int(v):
    try:
        n = int(v)
    except ValueError as e:
        raise argparse.ArgumentTypeError("must be an integer") from e
    if n <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return n


def _analyze_one(data, args, params, row: dict | None = None) -> dict:
    row = row or {}
    score, parts = popularity_score(data)
    venue = args.venue or row.get("venue")
    capacity = args.capacity or _int_or_none(row.get("capacity"))
    shows = args.shows or _int_or_none(row.get("shows"))
    verified = args.verified_fan or str(row.get("verified_fan", "")).strip().lower() in {"1", "true", "yes"}
    show = estimate_show(data, params, capacity=capacity, venue_name=venue, shows=shows, verified_fan=verified)
    result = {
        "artist": data.name,
        "popularity_score": score,
        "popularity_components": parts,
        "metrics": {
            "spotify_popularity": data.spotify_popularity,
            "spotify_followers": data.spotify_followers,
            "spotify_monthly_listeners": data.spotify_monthly_listeners,
            "spotify_genres": data.spotify_genres[:5],
            "lastfm_listeners": data.lastfm_listeners,
            "lastfm_playcount": data.lastfm_playcount,
            "wikipedia_article": data.wiki_title,
            "wikipedia_daily_views": data.wiki_daily_views,
            "wikipedia_momentum": data.wiki_momentum,
        },
        "venue": venue,
        "estimate": asdict(show) if show else None,
        "errors": data.errors,
    }
    return result


def _print_report(results: list[dict]) -> None:
    print(f"\n{'#':>2}  {'Artist':<24} {'Pop':>5} {'Presale SO':>10} {'Onsale SO':>10} {'Queue sessions':>16} {'Human':>6} {'Bot':>6}")
    print("-" * 88)
    for i, r in enumerate(results, 1):
        e = r["estimate"]
        pop = f"{r['popularity_score']:.0f}" if r["popularity_score"] is not None else "n/a"
        if e:
            print(
                f"{i:>2}  {r['artist'][:24]:<24} {pop:>5} {_pct(e['presale_sellout_probability']):>10} "
                f"{_pct(e['onsale_sellout_probability']):>10} {e['total_sessions']:>16,} {e['human_percent']:>5.0f}% {e['bot_percent']:>5.0f}%"
            )
        else:
            print(f"{i:>2}  {r['artist'][:24]:<24} {pop:>5}   (insufficient data for show estimate)")

    for r in results:
        e = r["estimate"]
        print(f"\n== {r['artist']} ==")
        for k, v in r["metrics"].items():
            if v not in (None, []):
                print(f"  {k:<30} {v:,}" if isinstance(v, (int, float)) else f"  {k:<30} {v}")
        if r["popularity_components"]:
            print("  popularity breakdown:          " + ", ".join(f"{k}={v}" for k, v in r["popularity_components"].items()))
        if e:
            cap_note = " (guessed from venue name; pass --capacity)" if e["capacity_is_guess"] else ""
            print(f"  venue / capacity               {r['venue'] or 'n/a'} / {e['capacity']:,}{cap_note}")
            print(f"  est. active buyers per show    {e['active_buyers']:,}  (demand/capacity ratio {e['demand_ratio']})")
            print(f"  presale sell-out odds          {_pct(e['presale_sellout_probability'])}")
            print(f"  general onsale sell-out odds   {_pct(e['onsale_sellout_probability'])}")
            print(f"  waiting-room sessions          {e['total_sessions']:,}  (range {e['sessions_low']:,} – {e['sessions_high']:,})")
            print(f"    human sessions               {e['human_sessions']:,}  ({e['human_percent']}%)")
            print(f"    bot sessions                 {e['bot_sessions']:,}  ({e['bot_percent']}%)")
        for src, err in r["errors"].items():
            print(f"  ! {src}: {err}")
    print("\nNote: sell-out odds, queue sizes, and bot share are model estimates. Run `calibrate` with real outcomes to improve them.")


def cmd_analyze(args) -> int:
    params = Params.load(args.calibration)
    if args.metrics:
        datasets = list(read_metrics_csv(args.metrics))
    else:
        names = list(args.artists)
        if args.file:
            with open(args.file) as f:
                names += [line.strip() for line in f if line.strip() and not line.startswith("#")]
        if not names:
            print("Provide artist names, --file, or --metrics.", file=sys.stderr)
            return 2
        clients = clients_from_env()
        if not clients:
            print("No data sources enabled. Add keys to .env (see .env.example), enable Wikipedia, or use --metrics.", file=sys.stderr)
            return 2
        datasets = [(fetch_artist(n, clients), None) for n in names]

    results = [_analyze_one(d, args, params, row) for d, row in datasets]
    results.sort(key=lambda r: r["popularity_score"] or -1, reverse=True)

    if args.json:
        with open(args.json, "w") as f:
            json.dump(results, f, indent=2)
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["rank", "artist", "popularity", "presale_sellout_prob", "onsale_sellout_prob",
                        "total_sessions", "sessions_low", "sessions_high", "human_percent", "bot_percent", "capacity", "venue"])
            for i, r in enumerate(results, 1):
                e = r["estimate"] or {}
                w.writerow([i, r["artist"], r["popularity_score"], e.get("presale_sellout_probability"),
                            e.get("onsale_sellout_probability"), e.get("total_sessions"), e.get("sessions_low"),
                            e.get("sessions_high"), e.get("human_percent"), e.get("bot_percent"), e.get("capacity"), r["venue"]])
    _print_report(results)
    return 0


def cmd_bots(args) -> int:
    verdicts = bots.classify(bots.load_csv(args.sessions))
    summary = bots.summarize(verdicts)
    if args.out:
        bots.write_csv(verdicts, args.out)
    print(json.dumps(summary, indent=2))
    return 0


def cmd_complaints(args) -> int:
    clients = clients_from_env()
    if "google_news" not in clients:
        print("Google News is disabled (MUSICSTATS_DISABLE_GOOGLE_NEWS is set).", file=sys.stderr)
        return 2
    items, errors = complaints.fetch(clients["google_news"], args.artist, window=args.window)
    result = complaints.analyze(items, args.artist)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(result, f, indent=2)
    print(f"\n{args.artist}: {result['complaints']} complaint stories in {result['articles_analyzed']} sale-related "
          f"articles from {result['outlets']} outlets, past {complaints.WINDOW_LABELS[args.window]} (rate {_pct(result['complaint_rate'] or 0)})")
    for cat, v in result["by_category"].items():
        print(f"  {cat:<22} {v['count']:>4}  ({_pct(v['share'])})")
    if result["by_phase"]:
        print("  by phase: " + ", ".join(f"{k}={v}" for k, v in result["by_phase"].items()))
    for c in result["top_complaints"][:8]:
        print(f"  - {c['published'] or '?'} [{c['source'] or '?'}] {c['title'][:100]}")
    for e in errors:
        print(f"  ! {e}", file=sys.stderr)
    return 0


def _safe_cell(v):
    """Wikipedia text is user-editable, so block spreadsheet formula injection."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def cmd_states(args) -> int:
    clients = clients_from_env()
    wiki = clients.get("wikipedia")
    if not wiki:
        print("Wikipedia is disabled (MUSICSTATS_DISABLE_WIKIPEDIA is set).", file=sys.stderr)
        return 2
    title = wiki.resolve_title(args.artist)
    if not title:
        print(f"No Wikipedia music article found for {args.artist!r}.", file=sys.stderr)
        return 1
    r = tours.fetch(wiki, title)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(r, f, indent=2)
    if args.csv:
        cols = ["state", "city", "venue", "venue_type", "venue_capacity", "ticketer", "tour", "year", "shows", "dates", "attendance", "capacity", "fill", "sold_out"]
        with open(args.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for s in r["shows"]:
                w.writerow([_safe_cell("; ".join(s[c]) if c == "dates" else s[c]) for c in cols])
    print(f"\n{title}: {r['us_engagements']} US engagements ({r['us_show_dates']} dates) in {r['tours_checked']} tours; "
          f"{r['sold_out']} of {r['with_capacity']} with box scores sold out")
    if not r["by_state"]:
        print("  No US box-score tables found on Wikipedia for this artist.")
    print(f"  {'#':>2}  {'State':<22}{'Index':>6}{'Shows':>7}{'Sold out':>10}{'Rate':>7}  Cities")
    for s in r["by_state"][: args.top]:
        idx = "—" if s["popularity_index"] is None else f"{s['popularity_index']:.0f}"
        rate = "—" if s["sellout_rate"] is None else _pct(s["sellout_rate"])
        print(f"  {s['rank']:>2}  {s['state']:<22}{idx:>6}{s['engagements']:>7}{s['sold_out']:>10}{rate:>7}  {', '.join(s['cities'][:4])}")
    for e in r["errors"]:
        print(f"  ! {e}", file=sys.stderr)
    return 0


def cmd_calibrate(args) -> int:
    params, report = calibrate(args.history, Params.load(args.calibration))
    params.save(args.output)
    print(json.dumps(report, indent=2))
    print(f"Saved calibrated parameters to {args.output}")
    return 0


def main(argv=None) -> int:
    config.load_dotenv()
    ap = argparse.ArgumentParser(prog="musicstats", description=__doc__)
    ap.add_argument("--calibration", default=str(config.DEFAULT_CALIBRATION), help="model parameter file (default: calibration.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("analyze", help="fetch artist data, rank popularity, and estimate sell-out odds and queue traffic")
    a.add_argument("artists", nargs="*")
    a.add_argument("--file", help="text file with one artist per line")
    a.add_argument("--metrics", help="offline: CSV of artist metrics instead of calling APIs")
    a.add_argument("--capacity", type=_positive_int, help="venue capacity (guessed from the venue name if omitted)")
    a.add_argument("--venue", help="venue name (used to guess capacity when --capacity is omitted)")
    a.add_argument("--shows", type=_positive_int, help="number of shows on the tour/run (default: model default)")
    a.add_argument("--verified-fan", action="store_true", help="sale uses verified-fan / registration gating")
    a.add_argument("--json", help="write full results to JSON")
    a.add_argument("--csv", help="write ranked summary to CSV")
    a.set_defaults(func=cmd_analyze)

    b = sub.add_parser("bots", help="classify sessions in a waiting-room/site log as human vs bot")
    b.add_argument("sessions", help="CSV session log")
    b.add_argument("--out", help="write per-session verdicts to CSV")
    b.set_defaults(func=cmd_bots)

    r = sub.add_parser("complaints", help="find Google News coverage of presale/onsale problems for an artist")
    r.add_argument("artist")
    r.add_argument("--window", choices=list(complaints.WINDOWS), default="month")
    r.add_argument("--json", help="write full results to JSON")
    r.set_defaults(func=cmd_complaints)

    s = sub.add_parser("states", help="rank US states by an artist's past sell-outs (Wikipedia tour box scores)")
    s.add_argument("artist")
    s.add_argument("--top", type=int, default=20, help="number of states to print")
    s.add_argument("--json", help="write full results to JSON")
    s.add_argument("--csv", help="write every US show to CSV")
    s.set_defaults(func=cmd_states)

    c = sub.add_parser("calibrate", help="fit model parameters to past on-sale outcomes")
    c.add_argument("history", help="CSV of past on-sales")
    c.add_argument("--output", default=str(config.DEFAULT_CALIBRATION))
    c.set_defaults(func=cmd_calibrate)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
