"""Classify waiting-room / site sessions as human, bot, or uncertain from session logs.

This only works on logs you legitimately own: your own site, your queue vendor's
(Queue-it, Cloudflare Waiting Room, Akamai, etc.) exports, or data a partner shares.
It uses explainable heuristics so you can audit every decision.

Expected CSV columns. All are optional except session_id, and missing columns are skipped:
  session_id, ip, user_agent, asn_type (residential|mobile|datacenter|hosting|vpn|proxy),
  requests, duration_s, js_challenge_passed (true/false), pointer_events, fingerprint
"""

import csv
import ipaddress
from collections import Counter
from dataclasses import dataclass, field

AUTOMATION_UA_TOKENS = (
    "headlesschrome", "phantomjs", "selenium", "puppeteer", "playwright", "webdriver",
    "python-requests", "python-urllib", "aiohttp", "httpx", "curl/", "wget/", "go-http-client",
    "okhttp", "java/", "libwww", "scrapy", "node-fetch", "axios/",
)
NON_RESIDENTIAL_ASN = {"datacenter", "hosting", "cloud", "proxy", "vpn"}

BOT_THRESHOLD = 0.6
HUMAN_THRESHOLD = 0.3


@dataclass
class Verdict:
    session_id: str
    score: float
    label: str
    reasons: list[str] = field(default_factory=list)


def _truthy(v) -> bool | None:
    if v is None or str(v).strip() == "":
        return None
    return str(v).strip().lower() in {"1", "true", "yes", "y", "t"}


def _float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _subnet(ip: str | None) -> str | None:
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return None
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


def classify(rows: list[dict]) -> list[Verdict]:
    ip_counts = Counter(r.get("ip") for r in rows if r.get("ip"))
    subnet_counts = Counter(s for r in rows if (s := _subnet(r.get("ip"))))
    fp_ips: dict[str, set] = {}
    for r in rows:
        if r.get("fingerprint"):
            fp_ips.setdefault(r["fingerprint"], set()).add(r.get("ip"))

    verdicts = []
    for r in rows:
        score, reasons = 0.0, []

        def add(points: float, why: str):
            nonlocal score
            score += points
            reasons.append(why)

        ua = (r.get("user_agent") or "").lower()
        if "user_agent" in r and not ua:
            add(0.4, "empty user agent")
        elif any(t in ua for t in AUTOMATION_UA_TOKENS):
            add(0.6, "automation tool in user agent")

        if (r.get("asn_type") or "").strip().lower() in NON_RESIDENTIAL_ASN:
            add(0.35, f"non-residential network ({r['asn_type']})")

        reqs, dur = _float(r.get("requests")), _float(r.get("duration_s"))
        if reqs is not None and dur and dur > 0:
            rate = reqs / dur
            if rate > 2:
                add(0.3, f"very high request rate ({rate:.1f}/s)")
            elif rate > 0.5:
                add(0.15, f"elevated request rate ({rate:.1f}/s)")

        if _truthy(r.get("js_challenge_passed")) is False:
            add(0.3, "failed/skipped JS challenge")

        pointer = _float(r.get("pointer_events"))
        if pointer is not None and pointer == 0 and (dur or 0) > 10:
            add(0.2, "no pointer/touch input over a long session")

        ip = r.get("ip")
        if ip and ip_counts[ip] > 20:
            add(0.35, f"shared IP ({ip_counts[ip]} sessions)")
        elif ip and ip_counts[ip] > 5:
            add(0.2, f"shared IP ({ip_counts[ip]} sessions)")
        sn = _subnet(ip)
        if sn and subnet_counts[sn] > 50:
            add(0.2, f"busy subnet ({subnet_counts[sn]} sessions in {sn})")

        fp = r.get("fingerprint")
        if fp and len(fp_ips.get(fp, ())) > 10:
            add(0.25, f"fingerprint reused ({len(fp_ips[fp])} IPs)")

        # Mobile carrier IPs are heavily shared through CGNAT, so soften the IP-volume signals.
        if (r.get("asn_type") or "").strip().lower() == "mobile" and score > 0:
            score *= 0.8

        score = min(score, 1.0)
        label = "bot" if score >= BOT_THRESHOLD else "human" if score < HUMAN_THRESHOLD else "uncertain"
        verdicts.append(Verdict(str(r.get("session_id", "")), round(score, 2), label, reasons))
    return verdicts


def summarize(verdicts: list[Verdict]) -> dict:
    n = len(verdicts) or 1
    c = Counter(v.label for v in verdicts)
    bot, human, unc = c["bot"] / n, c["human"] / n, c["uncertain"] / n
    reason_counts = Counter(r.split(" (")[0] for v in verdicts if v.label != "human" for r in v.reasons)
    return {
        "sessions": len(verdicts),
        "human": c["human"],
        "bot": c["bot"],
        "uncertain": c["uncertain"],
        "human_percent": round(100 * (human + unc / 2), 1),
        "bot_percent": round(100 * (bot + unc / 2), 1),
        "bot_percent_range": [round(100 * bot, 1), round(100 * (bot + unc), 1)],
        "top_bot_signals": reason_counts.most_common(5),
    }


def load_csv(path: str) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def write_csv(verdicts: list[Verdict], path: str) -> None:
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["session_id", "score", "label", "reasons"])
        for v in verdicts:
            w.writerow([v.session_id, v.score, v.label, "; ".join(v.reasons)])
