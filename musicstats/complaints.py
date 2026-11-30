"""Find and categorize news coverage of presale/onsale problems for an artist (Google News RSS).

Google News returns headlines only, so classification runs on the headline text. Each match records the
exact phrases that triggered it so you can audit the result.
"""

import re
from collections import Counter

from .sources import SourceError

WINDOWS = {"week": 7, "month": 30, "year": 365, "2years": 730, "3years": 1095}
WINDOW_LABELS = {"week": "week", "month": "month", "year": "year", "2years": "2 years", "3years": "3 years"}


def _rx(*terms: str) -> re.Pattern:
    return re.compile(r"(?<!\w)(?:" + "|".join(terms) + r")(?!\w)", re.I)


_A = "['’]?"  # straight or curly apostrophe, or none
_NOT = rf"(?:did ?n{_A}t|does ?n{_A}t|won{_A}t|would ?n{_A}t|is ?n{_A}t|was ?n{_A}t|were ?n{_A}t|are ?n{_A}t|not|never|stopped)"
_CODE = r"(?:pass ?codes?|(?:access|presale|pre-sale|offer|promo|unlock|fan ?club|verified fan|artist) codes?|codes?)"

CATEGORIES = {
    # Website issues
    "site_crash_outage": _rx(r"crash(?:ed|es|ing)?", r"outages?", r"went (?:down|offline)", r"overload(?:ed)?",
                             r"(?:site|website|app|servers?|system) (?:is |was |went |goes )?(?:down|offline|overwhelmed|broken|frozen)",
                             r"froze", r"freez(?:e|es|ing)", r"50[0234]", r"(?:service|site) unavailable"),
    "site_errors": _rx(r"errors?", r"glitch(?:y|ed|es)?", r"bugs?", r"buggy", r"403", r"pardon the interruption",
                       r"something went wrong", rf"(?:wouldn|won|didn|doesn|couldn){_A}t load", r"spinning", r"timed? ?out",
                       r"blank screen", r"technical (?:issues?|problems?|difficult\w*)"),
    "checkout_payment": _rx(r"(?:checkout|payments?|cards?|transactions?) (?:failed|failures?|declined|errors?|issues?|problems?|rejected)",
                            r"(?:tickets?|seats?) (?:disappeared|vanished|dropped|removed) from (?:my |the |their )?carts?",
                            r"(?:kicked|dropped|removed) from (?:my |the |their )?carts?", r"charged twice", r"double[- ]charged",
                            rf"couldn{_A}t (?:buy|purchase|check ?out|pay|complete)", r"unable to (?:buy|purchase|check ?out|pay)"),
    "login_account": _rx(rf"(?:couldn{_A}t|can{_A}t|cannot|unable to) (?:log ?in|sign ?in|access (?:my |their )?accounts?)",
                         r"(?:log-?in|sign-?in) (?:issues?|problems?|errors?|failures?)",
                         r"(?:locked|logged|kicked) out of (?:my |their |fans['’]? )?accounts?",
                         r"accounts? (?:locked|suspended|banned|disabled|flagged|cancell?ed|hacked)", r"two-factor", r"2fa",
                         r"password resets?"),
    "queue_waiting_room": _rx(r"queue[ds]?", r"waiting ?room", r"in line", r"(?:people|\d[\d,k]*\+?) (?:ahead|in front)",
                              r"(?:line|queue) position", r"kicked (?:me )?out", r"stuck (?:in|at)", r"lost my (?:spot|place)",
                              r"put (?:me )?(?:back|at the back)"),
    # Bots
    "bots_automated": _rx(r"bots?", r"botters?", r"botting", r"bot (?:attacks?|traffic|armies|army|nets?)", r"botnets?",
                          r"automated (?:buyers?|bots?|software|purchas\w*|scripts?|traffic)", r"ddos", r"cyber ?attacks?",
                          r"fake (?:accounts?|fans?)", r"bots act", r"captchas?"),
    "scalpers_brokers": _rx(r"scalp(?:er|ers|ing|ed)?", r"brokers?", r"resellers?", r"flippers?", r"touts?"),
    # Passcodes / presale access
    "passcode_failure": _rx(rf"{_CODE} {_NOT} (?:work\w*|accepted|valid)", rf"invalid {_CODE}", rf"wrong {_CODE}",
                            rf"{_CODE} (?:rejected|expired|denied|failed|failures?|errors?|issues?|problems?|glitch\w*|mix-?ups?|already used|used up)"),
    "code_not_received": _rx(rf"never (?:got|received) (?:a |my |the |their |any )?{_CODE}",
                             rf"didn{_A}t (?:get|receive) (?:a |my |the |their |any )?{_CODE}", rf"no {_CODE} (?:sent|arrived|received)",
                             rf"{_CODE} (?:never|not) (?:arrived|sent|came|delivered)", rf"(?:missing|delayed|late) {_CODE}"),
    "code_leaked_shared": _rx(rf"{_CODE} (?:leaked|shared|posted|sold|resold)", rf"leaked {_CODE}", rf"(?:selling|sold) {_CODE}"),
    "verified_fan_waitlist": _rx(r"waitlist(?:ed)?", r"wait ?listed", r"verified fan.{0,30}(?:rejected|denied|waitlist|didn['’]?t)",
                                 r"not selected"),
    # Other
    "sold_out_fast": _rx(r"sold out", r"sell ?outs?", r"gone in (?:\w+ )?(?:seconds|minutes)", r"no tickets? (?:left|available)",
                         r"nothing (?:left|available)", rf"didn{_A}t get (?:any )?tickets?", r"got shut out", r"shut out"),
    "pricing_fees": _rx(r"dynamic pricing", r"platinum", r"fees?", r"overpriced", r"price gouging", r"gouging",
                        r"\$\d[\d,]{2,}", r"too expensive", r"insane prices?", r"price hikes?"),
    "resale_markup": _rx(r"stub ?hub", r"seat ?geek", r"vivid ?seats", r"viagogo", r"resale", r"marked up", r"mark ?ups?",
                         r"listed (?:at|for)", r"already (?:listed|on resale)"),
}

GROUPS = {
    "website": ("site_crash_outage", "site_errors", "checkout_payment", "login_account", "queue_waiting_room"),
    "bots": ("bots_automated", "scalpers_brokers"),
    "passcodes": ("passcode_failure", "code_not_received", "code_leaked_shared", "verified_fan_waitlist"),
}

# Categories that describe a failure on their own; the rest need a negative word or a second category.
INHERENTLY_NEGATIVE = {"site_crash_outage", "site_errors", "checkout_payment", "login_account", "bots_automated",
                       "scalpers_brokers", "passcode_failure", "code_not_received", "code_leaked_shared", "verified_fan_waitlist"}

NEGATIVE = _rx(r"scam(?:my|med)?", r"ridiculous", r"joke", r"frustrat\w*", r"angry", r"furious", r"disappoint\w*", r"worst",
               r"rigged", r"unfair", r"insane", r"awful", r"terrible", r"horrible", r"disgust\w*", r"devastat\w*",
               r"heartbroken", r"so done", r"fuck\w*", r"bullshit", r"bs", r"nightmare", r"absurd", r"robbed", r"greed\w*",
               r"pathetic", r"hate", r"crying", r"cried", r"gave up", r"ugh", r"wtf", r"failed?", r"useless", r"mess",
               # Wording common in news headlines about troubled sales.
               r"chaos", r"chaotic", r"outrage[ds]?", r"backlash", r"fiasco", r"debacle", r"meltdown", r"slam(?:s|med)?",
               r"blast(?:s|ed)?", r"fum(?:e|es|ing)", r"lawsuits?", r"sue[sd]?", r"investigat\w*", r"probe", r"complain\w*",
               r"frenzy", r"woes?", r"fail(?:s|ure)", r"disaster", r"criticis\w*", r"anger(?:ed)?", r"upset")

PHASES = {
    "presale": _rx(r"pre-?sales?", r"verified fan", r"fan ?club", r"artist presale", r"(?:citi|amex|capital one|chase) (?:presale|card)",
                   r"presale code", r"early access"),
    "onsale": _rx(r"on-?sales?", r"on sale", r"general (?:sale|public|onsale)", r"public sale", r"general admission sale"),
}

ON_SALE_CONTEXT = _rx(r"tickets?", r"ticketmaster", r"live ?nation", r"axs", r"seatgeek", r"presale", r"pre-sale", r"onsale",
                      r"on sale", r"queue", r"waiting room", r"verified fan", r"sold out", r"resale")


def _text(item: dict) -> str:
    return f"{item.get('title') or ''}\n{item.get('body') or ''}"


def _mentions_artist(text: str, artist: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(artist) + r"(?!\w)", text, re.I))


def classify(item: dict) -> dict:
    text = _text(item)
    cats = {name: sorted({m.group(0).lower() for m in rx.finditer(text)}) for name, rx in CATEGORIES.items()}
    cats = {k: v for k, v in cats.items() if v}
    negative = sorted({m.group(0).lower() for m in NEGATIVE.finditer(text)})
    phases = [p for p, rx in PHASES.items() if rx.search(text)]
    inherently_negative = INHERENTLY_NEGATIVE & set(cats)
    is_complaint = bool(cats) and bool(negative or inherently_negative or len(cats) >= 2)
    return {"is_complaint": is_complaint, "categories": cats, "negative_terms": negative,
            "phase": phases[0] if len(phases) == 1 else ("both" if phases else "unspecified")}


def analyze(items: list[dict], artist: str | None = None) -> dict:
    """Classify articles that name the artist and are about a ticket sale."""
    units = []
    for it in items:
        text = _text(it)
        if artist and not _mentions_artist(text, artist):
            continue
        if not ON_SALE_CONTEXT.search(text):
            continue
        units.append({**it, **classify(it)})

    complaints = [u for u in units if u["is_complaint"]]
    n_c = len(complaints) or 1
    cat_counts = Counter(c for u in complaints for c in u["categories"])
    phase_counts = Counter(u["phase"] for u in complaints)
    group_counts = {g: sum(1 for u in complaints if set(members) & set(u["categories"])) for g, members in GROUPS.items()}
    term_counts = Counter(t for u in complaints for terms in [*u["categories"].values(), u["negative_terms"]] for t in terms)
    top = sorted(complaints, key=lambda u: u.get("published") or "", reverse=True)[:15]

    return {
        "artist": artist,
        "articles_analyzed": len(units),
        "outlets": len({u.get("source") for u in units if u.get("source")}),
        "complaints": len(complaints),
        "complaint_rate": round(len(complaints) / len(units), 3) if units else None,
        "by_category": {k: {"count": v, "share": round(v / n_c, 3)} for k, v in cat_counts.most_common()},
        "by_phase": dict(phase_counts.most_common()),
        "by_group": {g: {"count": n, "share": round(n / n_c, 3)} for g, n in group_counts.items()},
        "bot_mention_share": round(group_counts["bots"] / n_c, 3) if complaints else None,
        "top_phrases": term_counts.most_common(10),
        "top_complaints": [
            {"title": u.get("title"), "source": u.get("source"), "url": u.get("url"), "published": u.get("published"),
             "phase": u["phase"], "categories": sorted(u["categories"])}
            for u in top
        ],
    }


QUERIES = (
    '(presale OR "pre-sale" OR onsale OR "on sale" OR tickets OR "verified fan")',
    '(ticketmaster OR tickets) (bots OR scalpers OR queue OR crash OR "sold out" OR fees OR "dynamic pricing" OR resale OR chaos OR backlash)',
    '(presale OR tickets) (code OR codes OR passcode OR "access code") (invalid OR "not working" OR error OR glitch OR leaked OR waitlist)',
    '(tickets OR presale OR onsale) (website OR site OR app OR checkout OR login OR account) (crash OR down OR outage OR error OR glitch OR bots)',
)


def fetch(news, artist: str, window: str = "month") -> tuple[list[dict], list[str]]:
    """Search Google News for sale-related coverage of the artist. Results are deduplicated by headline."""
    days = WINDOWS[window]
    items, errors, seen = [], [], set()
    for q in QUERIES:
        try:
            for a in news.search(f'"{artist}" {q}', days=days):
                key = (a.get("title") or "").casefold()
                if key and key not in seen:
                    seen.add(key)
                    items.append(a)
        except SourceError as e:
            errors.append(str(e))
    return items, errors
