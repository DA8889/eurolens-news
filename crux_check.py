"""Which widely read news sites are we not collecting, that we can collect, and that publish news
EuroLens can use? (CRUX_SOURCE_CHECK_TASK.md, Part B.)

    python crux_check.py                      newest CrUX month, all 28 countries
    python crux_check.py --country HR DK      some countries only
    python crux_check.py --month 202611       a given CrUX month
    python crux_check.py --no-feeds           skip the live feed search (and so the trial)
    python crux_check.py --no-trial           skip the relevance trial
    python crux_check.py --trial-budget 0.50  USD cap for the trial (default 0.50)
    python crux_check.py --gdelt-hours 72     a longer GDELT window (default 24)

Use --gdelt-hours 72 for real runs: on 17 Dec 2026 the 24-hour window missed more than 5 of the brief's
test outlets (the brief's fallback). Run again a day or two later to judge "too few" outlets: the trial
pools each feed's headlines across runs.

Run it locally, not in Actions: Google News answers the Actions runner with HTTP 429. Besides
requirements.txt it needs `pip install openpyxl tldextract` (5.3 or later), in a local venv only,
never in the live collector. The trial uses score.py's production prompt and needs OPENROUTER_API_KEY;
without the key it is skipped and the report says so.

1. What we hold: every item of the last 30 archive days gets a registrable domain, from its
   source_domain, a direct feed's link, a (publisher name, feed id) map built from records that carry
   source_domain plus one live read of the Google News feeds, or an exact GDELT outlet-name match in the
   feed's country. Nothing is guessed: the rest stays unresolved. Each domain gets a status: direct,
   google_steady (20 or more of the 30 days), google_occasional (1 to 19) or none.
2. Which popular sites are news sites: the domains in GDELT's Article List over the window.
3. What is missing: in GDELT, home country C (gdelt_gal.country_of), in the top 1,000 or top 5,000 of
   C's CrUX file, not blocked by gdelt_filters.yaml, status none or google_occasional.
4. Can we collect it: for the 10 most active top-1,000 outlets per country, a direct feed (advertised
   section feeds first), else a Google News site: search. A route passes with 5 or more dated items,
   the newest under 48 hours old, and 5 or more items a day.
5. Is it relevant: up to 60 of the newest headlines per passing feed, scored with the production
   prompt, beside one feed EuroLens already holds per country as a yardstick. Headlines scored in
   the last 30 days (exports/crux_trial.jsonl) are pooled and not scored again, so a feed showing 20
   items at a time reaches the 30-headline minimum over two runs. Five sample headlines per outlet are
   translated into English.
6. The shortlist: recommended outlets only, at most 5 per country, 40 in all, 10 Google routes.

Writes only exports/crux_check_<YYYYMM>_<time>.md and .xlsx, exports/crux_candidates_<time>.yaml,
exports/crux_trial.jsonl (appended) and the CrUX files in .crux_cache/. Never writes sources.yaml,
archive/, scores/ or runs/, and popularity never touches a relevance or significance score. CrUX data:
Chrome UX Report (CC BY-SA 4.0), through github.com/InternetHealthReport/crux-top-lists-country;
internal use only for now.
"""
import argparse
import csv
import gzip
import io
import json
import os
import re
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import quote, urljoin, urlsplit

import requests
import tldextract
import yaml
from openpyxl import Workbook

import gdelt_gal
from add_source import Fail, FeedLinks, fetch, google_news, make_id
from collect import RELEVANT_MIN, ROOT, USER_AGENT, fetch_feed, host_of, iso, read_archive
from country_codes import NAMES, crux_code, to_canonical
from gdelt_filter import blocked_domain, load_rules
from score import CHUNK, MODEL, PROMPT_VERSION, WORKERS, InsufficientCredits, Meter, gloss, load_prompt, score_chunk
from verify_sources import check

CRUX_URL = ("https://raw.githubusercontent.com/InternetHealthReport/crux-top-lists-country/main/"
            "data/country/{cc}/{month}.csv.gz")
CACHE = ROOT / ".crux_cache"
EXPORTS = ROOT / "exports"
ARCHIVE_DAYS = 30
STEADY_DAYS = 20
MAX_BAND = 50000          # CrUX rows are sorted by band; read no further than the top 50,000
MISSING_BANDS = (1000, 5000)
ROUTES_PER_COUNTRY = 10
FRESH_HOURS = 48
MIN_DATED = 5
MIN_PER_DAY = 5
TRIAL_HEADLINES = 60
MIN_SCORED = 30
SHORT_PER_COUNTRY, SHORT_MAX, SHORT_GOOGLE = 5, 40, 10
WEAKEST = ["HR", "DK", "LU", "MT", "HU", "CY", "SK"]   # filled first, in this order
GLOSS_BUDGET = 0.10       # USD for the sample headlines' English translations
TRIAL_LOG = EXPORTS / "crux_trial.jsonl"   # every run's scored headlines, pooled by the next runs
POOL_DAYS = 30
SCORE_COST = 0.000018     # USD a headline with the production prompt (brief, section 5)
GOOGLE_PAUSE = 2          # seconds between Google News requests (it answers bursts with HTTP 429)
LOCAL_SEARCH = "https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={gl}:{hl}"
# Sites whose feed links use another domain than the one people visit.
ALIASES = {"vrtnws.be": "vrt.be", "apihrt.akamaized.net": "hrt.hr", "dailymail.co.uk": "dailymail.com"}
# The public broadcaster's direct feed per country, the trial's yardstick. Countries not listed use
# their Google News edition (the gn_ feed of that country).
YARDSTICKS = {"AT": "at_orf", "BE": "be_vrt_nl", "BG": "bg_bnt", "CZ": "cz_ct24", "DE": "de_tagesschau",
              "DK": "dk_dr", "EE": "ee_err_en", "EL": "el_ert", "FR": "fr_francetvinfo", "GB": "gb_bbc_news",
              "HR": "hr_hrt", "IE": "ie_rte", "LT": "lt_lrt_en", "LV": "lv_lsm_lv", "NL": "nl_nos",
              "PT": "pt_rtp", "RO": "ro_rri_en", "SE": "se_svt", "SI": "si_rtvslo", "SK": "sk_stvr"}
# Section feeds worth preferring over a whole-site feed: politics, economy, national or world news.
SECTION = re.compile(r"politi|polity|econom|ekonom|økonomi|gospodar|wirtschaft|talous|gazdas|hospod|"
                     r"inland|national|nacional|nazional|domac|domov|kraj|belfold|belföld|world|welt|"
                     r"monde|mondo|mundo|svijet|svet|swiat|świat|verden|varlden|världen|maailma|europ", re.I)
EXTRACT = tldextract.TLDExtract(suffix_list_urls=())   # bundled suffix list, no network


@lru_cache(maxsize=None)
def registrable(host):
    """The registrable domain a host belongs to, after the alias table; None when there is none.

    >>> registrable("wiadomosci.onet.pl"), registrable("news.bbc.co.uk"), registrable("www.maltatoday.com.mt")
    ('onet.pl', 'bbc.co.uk', 'maltatoday.com.mt')
    >>> registrable("apihrt.akamaized.net"), registrable("www.vrtnws.be"), registrable(None)
    ('hrt.hr', 'vrt.be', None)
    """
    if not host:
        return None
    host = host.lower().removeprefix("www.")
    if host in ALIASES:
        return ALIASES[host]
    d = EXTRACT(host).top_domain_under_public_suffix or None
    return ALIASES.get(d, d)


def is_google(r):
    return "news.google.com" in r["url"]


def publisher(r):
    """A Google News record's publisher name.

    >>> publisher({"source_name": "Telex (via Google News)"})
    'Telex'
    """
    return r["source_name"].removesuffix(" (via Google News)")


def words(text):
    """Lowercase ASCII words of a name, accents dropped.

    >>> words("Új Szó - Napi"), words("B.T.")
    (['uj', 'szo', 'napi'], ['b', 't'])
    """
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.findall(r"[a-z0-9]+", ascii_text)


def looks_like(name, domain):
    """Whether a publisher name looks like a domain's site: the name joined up is the domain's label,
    the label is one of the name's words, or the name is the domain. Only ever used for a note.

    >>> looks_like("Jutarnji list", "jutarnji.hr"), looks_like("B.T.", "bt.dk"), looks_like("Index.hr", "index.hr")
    (True, True, True)
    >>> looks_like("Magyar Nemzeti Bank", "magyarnemzet.hu"), looks_like("N1 Slovenija", "n1info.hr")
    (False, False)
    >>> looks_like("avioradar.net", "net.hr"), looks_like("forum.bug.hr", "bug.hr")
    (False, True)
    """
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}", name.lower()):   # the name is itself a domain
        return registrable(name.lower()) == domain
    label = EXTRACT(domain).domain
    w = words(name)
    return label in w or label == "".join(w) or name.lower() == domain


def band_text(band):
    """A CrUX band in words; never "rank".

    >>> band_text(1000), band_text(None)
    ('top 1,000', 'not in the top 50,000')
    """
    return f"top {band:,}" if band else f"not in the top {MAX_BAND:,}"


def judge(dates, now):
    """(items a day, newest, reason the route fails or None) from a feed's item dates (UTC ISO).

    >>> now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    >>> judge(["2026-12-17T10:00:00Z", "2026-12-17T05:12:00Z", "2026-12-17T00:24:00Z",
    ...        "2026-12-16T19:36:00Z", "2026-12-16T14:48:00Z", "2026-12-16T10:00:00Z"], now)
    (5.0, '2026-12-17T10:00:00Z', None)
    >>> judge(["2026-12-14T10:00:00Z"] * 6, now)[2]
    'newest item 2026-12-14, over 48 hours old'
    >>> judge(["2026-12-17T10:00:00Z"] * 3, now)[2]
    'only 3 items with a title, link and date'
    """
    dates = sorted(dates)
    if len(dates) < MIN_DATED:
        return None, dates[-1] if dates else None, f"only {len(dates)} items with a title, link and date"
    span = (datetime.fromisoformat(dates[-1]) - datetime.fromisoformat(dates[0])).total_seconds() / 86400
    per_day = round((len(dates) - 1) / span, 1) if span > 0 else None
    if dates[-1] < iso(now - timedelta(hours=FRESH_HOURS)):
        return per_day, dates[-1], f"newest item {dates[-1][:10]}, over {FRESH_HOURS} hours old"
    if per_day is None or per_day < MIN_PER_DAY:
        return per_day, dates[-1], f"{per_day or 0} items a day, under {MIN_PER_DAY}"
    return per_day, dates[-1], None


def verdict(relevant, scored):
    """The trial's verdict from the headlines scored and those at relevance 6 or more.

    >>> verdict(12, 60), verdict(7, 60), verdict(5, 60), verdict(10, 29)
    ('recommended', 'owner to decide', 'not relevant', 'too few to judge')
    """
    if scored < MIN_SCORED:
        return "too few to judge"
    share = relevant / scored
    return "recommended" if share >= 0.20 else "owner to decide" if share >= 0.10 else "not relevant"


def spread(items, n=5):
    """n items spread from the first to the last (all of them when there are n or fewer).

    >>> spread(list(range(9))), spread([1, 2])
    ([0, 2, 4, 6, 8], [1, 2])
    """
    if len(items) <= n:
        return items
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


# ---------------------------------------------------------------- step 1: what we hold

def resolve(records, feeds, live, gdelt_names):
    """Give each record a registrable domain in r["domain"] (None when unknown). Returns (Counter of
    how Google News items were resolved, Counter of unresolved (publisher, feed id))."""
    by_name = defaultdict(set)
    for r in records + live:
        if is_google(r) and r.get("source_domain"):
            by_name[(publisher(r), r["feed_id"])].add(registrable(r["source_domain"]))
    how, unresolved = Counter(), Counter()
    for r in records:
        d = basis = None
        if r.get("source_domain"):
            d, basis = registrable(r["source_domain"]), "source_domain"
        elif not is_google(r):
            d = registrable(host_of(r["url"]))
        else:
            key = (publisher(r), r["feed_id"])
            ds = by_name.get(key, set())
            if len(ds) == 1:
                d, basis = next(iter(ds)), "name_map"
            else:
                cc = feeds[r["feed_id"]].get("country")
                ds = {x for x in gdelt_names.get(key[0].lower(), ()) if cc not in NAMES or gdelt_gal.country_of(x)[0] == cc}
                if len(ds) == 1:
                    d, basis = next(iter(ds)), "gdelt_name"
            if not d:
                unresolved[key] += 1
        r["domain"] = d
        if d and is_google(r):
            how[basis] += 1
    return how, unresolved


def holdings(records):
    """{domain: {status, items, days, feeds}} for every resolved domain."""
    held = defaultdict(lambda: {"items": 0, "days": set(), "feeds": set(), "direct": False})
    for r in records:
        if r["domain"]:
            h = held[r["domain"]]
            h["items"] += 1
            h["days"].add(r["fetched_at"][:10])
            h["feeds"].add(r["feed_id"])
            h["direct"] |= not is_google(r)
    for h in held.values():
        h["status"] = ("direct" if h["direct"] else "google_steady" if len(h["days"]) >= STEADY_DAYS
                       else "google_occasional")
    return held


# ---------------------------------------------------------------- step 2: GDELT

def gdelt_window(hours):
    """({domain: {"articles", "names", "langs"}}, {outlet name lowercased: {domains}}, start, end)."""
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    latest = gdelt_gal.newest_file(session, datetime.now(timezone.utc).replace(second=0, microsecond=0))
    if latest is None:
        raise SystemExit("GDELT: no Article List file in the last 6 hours; try again later")
    end = latest + timedelta(minutes=1)
    start = end - timedelta(hours=hours)
    minutes = [start + timedelta(minutes=i) for i in range(int(hours * 60))]
    with ThreadPoolExecutor(gdelt_gal.WORKERS) as pool:
        results = list(pool.map(lambda m: gdelt_gal.fetch_minute(session, m), minutes))
    seen, sites, names = set(), {}, defaultdict(set)
    for _, recs, _ in results:
        for g in recs:
            d = registrable(g.get("domain"))
            if not d or not g.get("url") or g["url"] in seen:
                continue
            seen.add(g["url"])
            s = sites.setdefault(d, {"articles": 0, "names": Counter(), "langs": Counter()})
            s["articles"] += 1
            if g.get("outletName"):
                s["names"][g["outletName"]] += 1
                names[g["outletName"].lower()].add(d)
            if g.get("lang"):
                s["langs"][g["lang"]] += 1
    files = sum(1 for *_, st in results if st == "ok")
    print(f"GDELT: {files} files, {len(seen):,} articles, {len(sites):,} domains, {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC")
    return sites, names, start, end


# ---------------------------------------------------------------- step 3: CrUX

def crux_month(session):
    """The newest month with a CrUX country file, stepping back from the current month."""
    day = datetime.now(timezone.utc).replace(day=1)
    for _ in range(6):
        month = f"{day:%Y%m}"
        if (CACHE / f"at_{month}.csv.gz").exists() or session.head(CRUX_URL.format(cc="at", month=month), timeout=30).ok:
            return month
        day = (day - timedelta(days=1)).replace(day=1)
    raise SystemExit("CrUX: no country file in the last 6 months")


def crux_bands(session, cc, month):
    """({domain: best band}, {domain: home page origin}) from one country's CrUX file, top 50,000 only.
    The home page is the domain's own or www. origin when listed, else its best-ranked origin."""
    path = CACHE / f"{crux_code(cc)}_{month}.csv.gz"
    if not path.exists():
        resp = session.get(CRUX_URL.format(cc=crux_code(cc), month=month), timeout=120)
        resp.raise_for_status()
        CACHE.mkdir(exist_ok=True)
        path.write_bytes(resp.content)
    bands, home = {}, {}
    rows = csv.reader(io.StringIO(gzip.decompress(path.read_bytes()).decode("utf-8")))
    next(rows)
    for origin, rank in rows:
        if int(rank) > MAX_BAND:
            break
        host = urlsplit(origin).hostname
        d = registrable(host)
        if not d:
            continue
        bands.setdefault(d, int(rank))
        if d not in home or (host in (d, "www." + d) and urlsplit(home[d]).hostname not in (d, "www." + d)):
            home[d] = origin
    return bands, home


# ---------------------------------------------------------------- step 4: routes

def try_feed(out, feed_url, fetched_at, now):
    """Read one feed as collect.py would and judge it. Returns a route dict (ok False with a reason)."""
    feed = {"id": f"crux_{out['domain']}", "name": out["name"], "url": feed_url, "country": out["country"],
            "tier": "broadcaster", "lang": out["lang"]}
    records, health = fetch_feed(feed, fetched_at)
    if not health["ok"]:
        return {"ok": False, "reason": f"{feed_url}: {health['error']}"}
    per_day, newest, reason = judge([r["published_at"] for r in records if r["published_at"]], now)
    described = sum(1 for r in records if r["snippet"] and not r["snippet"].startswith(r["title"][:40]))
    return {"ok": reason is None, "reason": reason and f"{feed_url}: {reason}", "feed_url": feed_url,
            "items_per_day": per_day, "newest": newest, "records": records,
            "has_descriptions": not is_google({"url": feed_url}) and described * 2 >= len(records)}


def direct_route(out, fetched_at, now):
    """The site's own feed: advertised section feeds first, then what add_source.find_feed picks.
    Never raises: one odd site must not stop the others."""
    try:
        return _direct_route(out, fetched_at, now)
    except Exception as e:
        return {"ok": False, "reason": f"error: {type(e).__name__}: {str(e)[:200]}"}


def _direct_route(out, fetched_at, now):
    try:
        _, resp = fetch(out["home"])
    except Fail as e:
        return {"ok": False, "reason": f"home page: {e}"}
    finder = FeedLinks()
    finder.feed(resp.text)
    advertised = list(dict.fromkeys(urljoin(resp.url, h) for h in finder.hrefs))
    sections = [u for u in advertised if SECTION.search(u)][:3]
    reasons = []
    for url in sections + [out["home"]]:
        row = check({"id": out["domain"], "name": out["name"], "country": out["country"],
                     "tier": "broadcaster", "urls": [url]}, now)
        if not row["feed_url"]:
            reasons.append(row["error"])
            continue
        got = try_feed(out, row["feed_url"], fetched_at, now)
        if got["ok"]:
            got["other_feeds"] = [u for u in advertised if u != got["feed_url"]]
            return got
        reasons.append(got["reason"])
    return {"ok": False, "reason": "; ".join(dict.fromkeys(reasons))}


def google_route(out, fetched_at, now):
    """A Google News site: search. First in the site's own country and language edition, then in the
    UK English edition add_source.py --via-google uses: for a local-language site the local edition
    carries far more (17 Dec 2026: wort.lu 100 items in 7 days there, 8 in the UK edition)."""
    reasons = []
    if out["lang"]:
        gl = "GR" if out["country"] == "EL" else out["country"]
        url = LOCAL_SEARCH.format(q=quote(f"site:{out['domain']} when:7d"), hl=out["lang"], gl=gl)
        got = try_feed(out, url, fetched_at, now)
        time.sleep(GOOGLE_PAUSE)
        if got["ok"]:
            return got
        reasons.append(got["reason"])
    try:
        feed_url, _, _ = google_news(out["domain"])
    except Fail as e:
        return {"ok": False, "reason": "; ".join(reasons + [f"Google News: {e}"])}
    time.sleep(GOOGLE_PAUSE)
    got = try_feed(out, feed_url, fetched_at, now)
    if not got["ok"]:
        got["reason"] = "; ".join(reasons + [got["reason"]])
    return got


def find_routes(outs, now):
    fetched_at = iso(now)
    with ThreadPoolExecutor(8) as pool:
        direct = list(pool.map(lambda o: direct_route(o, fetched_at, now), outs))
    for out, got in zip(outs, direct):
        if got["ok"]:
            out.update(got, route="direct")
        else:
            g = google_route(out, fetched_at, now)
            if g["ok"]:
                out.update(g, route="google")
            else:
                out.update(route="not collectable", reason=f"{got['reason']} | {g['reason']}")
        print(f"  {out['country']} {out['domain']}: {out['route']}")


# ---------------------------------------------------------------- step 5: trial

def newest(records, n=TRIAL_HEADLINES):
    return sorted(records, key=lambda r: r["published_at"] or r["fetched_at"], reverse=True)[:n]


def run_trial(jobs, budget):
    """Score each job's records (a list of dicts with "records", in priority order). Sets "scores"
    ({id: relevance}) on each. Returns the Meter."""
    system, meter = load_prompt(), Meter(budget)
    chunks = [(job, job["records"][i:i + CHUNK]) for job in jobs for i in range(0, len(job["records"]), CHUNK)]
    for job in jobs:
        job["scores"] = {}
    with ThreadPoolExecutor(WORKERS) as pool:
        futures = {pool.submit(score_chunk, chunk, system, meter): job for job, chunk in chunks}
        for f in as_completed(futures):
            try:
                futures[f]["scores"].update({i: rs[0] for i, rs in f.result().items()})
            except InsufficientCredits as e:
                print(f"trial: OpenRouter credits exhausted ({e})")
                meter.spent = meter.budget
    return meter


def load_pool(now):
    """{feed URL: {id: (title, relevance)}}: headlines earlier runs scored with this prompt, last 30 days."""
    pool = defaultdict(dict)
    if TRIAL_LOG.exists():
        cutoff = iso(now - timedelta(days=POOL_DAYS))
        with TRIAL_LOG.open(encoding="utf-8") as f:
            for line in f:
                x = json.loads(line)
                if x["prompt"] == PROMPT_VERSION and x["scored_at"] >= cutoff:
                    pool[x["feed_url"]][x["id"]] = (x["title"], x["relevance"])
    return pool


def to_score(records, carried):
    """The records no earlier run scored.

    >>> [r["id"] for r in to_score([{"id": "a"}, {"id": "b"}], {"a": ("Old", 7)})]
    ['b']
    """
    return [r for r in records if r["id"] not in carried]


def pooled(carried, records, scores):
    """{id: (title, relevance)}: earlier runs' scored headlines plus this run's (unscored ones left out).

    >>> pooled({"a": ("Old", 7)}, [{"id": "b", "title": "New"}, {"id": "c", "title": "Unscored"}], {"b": 3})
    {'a': ('Old', 7), 'b': ('New', 3)}
    """
    out = dict(carried)
    out.update({r["id"]: (r["title"], scores[r["id"]]) for r in records if r["id"] in scores})
    return out


def log_scores(jobs, now):
    """Append this run's new scores to exports/crux_trial.jsonl, the pool the next run reads."""
    lines = [{"feed_url": j["feed_url"], "id": r["id"], "title": r["title"], "relevance": j["scores"][r["id"]],
              "prompt": PROMPT_VERSION, "model": MODEL, "scored_at": iso(now)}
             for j in jobs for r in j["records"] if r["id"] in j["scores"]]
    EXPORTS.mkdir(exist_ok=True)
    with TRIAL_LOG.open("a", encoding="utf-8") as f:
        f.writelines(json.dumps(l, ensure_ascii=False) + "\n" for l in lines)
    return len(lines)


def trial_result(job):
    scored = pooled(job["carried"], job["records"], job["scores"])
    relevant = sum(1 for _, s in scored.values() if s >= RELEVANT_MIN)
    job["scored"], job["share"] = len(scored), (relevant / len(scored) if scored else None)
    job["verdict"] = verdict(relevant, len(scored)) if scored else "not scored (budget)"
    job["samples"] = spread(sorted(scored.items(), key=lambda kv: -kv[1][1]))


def trial(outlets, yardsticks, budget, now):
    """Step 5 for outlets that passed step 4 and for yardstick jobs, each with "feed_url" and "records"
    (as fetch_feed returns them). Pools with earlier runs, scores only new headlines (weakest countries
    first), logs them, and sets scored, share, verdict, samples, relevant_per_day and english. Returns
    the report's trial line."""
    pool = load_pool(now)
    order = {cc: i for i, cc in enumerate(WEAKEST)}
    outlets = sorted(outlets, key=lambda o: (order.get(o["country"], len(WEAKEST)), -o["articles"]))
    jobs = outlets + yardsticks
    for job in jobs:
        job["carried"] = pool.get(job["feed_url"], {})
        job["records"] = to_score(newest(job["records"]), job["carried"])
    meter = run_trial(jobs, budget)
    new = log_scores(jobs, now)
    for job in jobs:
        trial_result(job)
    for o in outlets:
        o["relevant_per_day"] = round(o["items_per_day"] * o["share"], 1) if o["share"] is not None else None
    samples = [{"id": i, "title": t} for o in outlets if o["lang"] != "en" for i, (t, _) in o["samples"]]
    gmeter = Meter(GLOSS_BUDGET)
    english = gloss(samples, gmeter) if samples else {}
    for o in outlets:
        o["english"] = english
    carried = sum(len(j["carried"]) for j in jobs)
    return (f"prompt {PROMPT_VERSION}, {MODEL}, {new:,} headlines scored this run and {carried:,} carried over "
            f"from earlier runs, {len(outlets)} outlets plus {len(yardsticks)} yardsticks, "
            f"${meter.spent:.3f} of ${budget:.2f}{' (budget reached)' if meter.exhausted() else ''}; "
            f"English samples ${gmeter.spent:.3f}")


# ---------------------------------------------------------------- step 6: shortlist

def shortlist(outs):
    """Recommended outlets: weakest countries first, then the rest by relevant headlines a day."""
    rec = sorted((o for o in outs if o.get("verdict") == "recommended"), key=lambda o: -o["relevant_per_day"])
    picked, per_cc = [], Counter()

    def take(o):
        google = sum(1 for p in picked if p["route"] == "google")
        if len(picked) < SHORT_MAX and per_cc[o["country"]] < SHORT_PER_COUNTRY and (o["route"] != "google" or google < SHORT_GOOGLE):
            picked.append(o)
            per_cc[o["country"]] += 1

    for cc in WEAKEST:
        for o in (o for o in rec if o["country"] == cc):
            take(o)
    for o in (o for o in rec if o["country"] not in WEAKEST):
        take(o)
    return picked


# ---------------------------------------------------------------- output

def pct(x):
    return "" if x is None else f"{x:.0%}"


def sample_text(o, english=False):
    return "\n".join(f"{s} | {o['english'].get(i, t) if english else t}" for i, (t, s) in o.get("samples", []))


def write_outputs(ctx):
    now, month, outs = ctx["now"], ctx["month"], ctx["missing"]
    EXPORTS.mkdir(exist_ok=True)
    stem = EXPORTS / f"crux_check_{month}_{now:%Y%m%dT%H%MZ}"
    resolved = ctx["resolved_share"]
    lines = [f"# CrUX source check, {now:%Y-%m-%d}", ""]
    if resolved < 0.80:
        lines += [f"**Only {resolved:.0%} of the Google News items in the archive window could be traced to a "
                  "website (the aim is 80%). Some outlets listed as missing may already be collected through "
                  "Google News: see each row's note and the Unresolved sheet.**", ""]
    how = ctx["how"]
    lines += [
        f"- CrUX month: {month} (Chrome UX Report, CC BY-SA 4.0, through InternetHealthReport/crux-top-lists-country)",
        f"- Archive window: {ctx['archive_from']} to {ctx['archive_to']}, {ctx['n_records']:,} items from active feeds, "
        f"{ctx['n_google']:,} through Google News",
        f"- Google News items traced to a website: {resolved:.1%} (source_domain {how['source_domain']:,}, "
        f"publisher map {how['name_map']:,}, GDELT outlet name {how['gdelt_name']:,})",
        f"- GDELT window: {ctx['gdelt_from']:%Y-%m-%d %H:%M} to {ctx['gdelt_to']:%Y-%m-%d %H:%M} UTC, "
        f"{ctx['gdelt_domains']:,} domains",
        f"- Relevance trial: {ctx['trial_note']}", ""]
    lines += ["## By country", "",
              "| Country | News sites in the top 1,000 | direct | steady | occasional | none | Missing (top 1,000 / top 5,000) | Yardstick, relevant share |",
              "|---|---|---|---|---|---|---|---|"]
    for cc in ctx["countries"]:
        c = ctx["summary"][cc]
        y = ctx["yardsticks"].get(cc)
        ytext = ("" if not y else y["feed_id"] if "scores" not in y
                 else f"{y['feed_id']}, no headlines read" if not y["scored"]
                 else f"{y['feed_id']}, {pct(y['share'])} of {y['scored']}")
        lines.append(f"| {cc} {NAMES[cc]} | {c['sites']} | {c['direct']} | {c['google_steady']} | {c['google_occasional']} | "
                     f"{c['none']} | {c['missing_1000']} / {c['missing_5000']} | {ytext} |")
    low = [cc for cc, y in ctx["yardsticks"].items() if y.get("scored", 0) >= MIN_SCORED and y["share"] < 0.20]
    if low:
        lines += ["", f"Yardstick feeds under 20% relevant (on {MIN_SCORED} or more headlines): {', '.join(low)}. "
                      "The 20% line may need moving for these countries."]
    lines += ["", "## Missing outlets", ""]
    for cc in ctx["countries"]:
        rows = [o for o in outs if o["country"] == cc]
        if not rows:
            continue
        lines += [f"### {cc} {NAMES[cc]}", "",
                  "| Outlet | Domain | Band | Status | GDELT articles | Route | Items a day | Relevant share | Verdict | Note |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for o in rows:
            note = "; ".join(x for x in (o.get("note"), o.get("reason") if o.get("route") == "not collectable" else None) if x)
            lines.append(f"| {o['name'].replace('|', '/')} | {o['domain']} | {band_text(o['band'])} | {o['status']} | {o['articles']} | "
                         f"{o.get('route', '')} | {o.get('items_per_day') or ''} | {pct(o.get('share'))} | "
                         f"{o.get('verdict', '')} | {note.replace('|', '/')[:300]} |")
        lines.append("")
    short = ctx["shortlist"]
    lines += ["## Shortlist", ""]
    if short:
        lines += ["| Country | Outlet | Route | Feed | Items a day | Relevant share | Relevant a day |", "|---|---|---|---|---|---|---|"]
        lines += [f"| {o['country']} | {o['name'].replace('|', '/')} | {o['route']} | {o['feed_url']} | {o['items_per_day']} | "
                  f"{pct(o['share'])} | {o['relevant_per_day']} |" for o in short]
        per_day = sum(o["items_per_day"] for o in short)
        lines += ["", f"**Totals: {len(short)} outlets on the shortlist, about {per_day:,.0f} headlines a day, "
                      f"about ${per_day * SCORE_COST:.2f} a day more to score.**"]
    else:
        lines.append(ctx.get("short_note") or "No outlet was recommended.")
    (stem.with_suffix(".md")).write_text("\n".join(lines) + "\n", encoding="utf-8")

    wb = Workbook(write_only=True)
    gdelt_gal.add_sheet(wb, "Missing", [
        "country", "domain", "outlet name", "CrUX band", "status", "items in 30 days", "days seen",
        "GDELT articles", "route", "feed URL", "items a day", "has descriptions", "newest item",
        "relevant share", "headlines scored", "relevant headlines a day", "verdict", "note", "sample headlines (score)",
        "sample headlines in English"], [
        [o["country"], o["domain"], o["name"], band_text(o["band"]), o["status"], o["items"], o["days"],
         o["articles"], o.get("route"), o.get("feed_url"), o.get("items_per_day"), o.get("has_descriptions"),
         o.get("newest"), o.get("share"), o.get("scored"), o.get("relevant_per_day"), o.get("verdict"),
         "; ".join(x for x in (o.get("note"), o.get("reason")) if x) or None,
         sample_text(o) or None, sample_text(o, english=True) or None] for o in outs])
    gdelt_gal.add_sheet(wb, "Held", ["country", "domain", "CrUX band in home country", "status", "items",
                                     "days seen", "feed ids"], ctx["held_rows"])
    gdelt_gal.add_sheet(wb, "Unresolved", ["publisher name", "feed id", "items"],
                        [[n, f, c] for (n, f), c in ctx["unresolved"].most_common()])
    gdelt_gal.add_sheet(wb, "Home unknown", ["domain", "outlet name", "countries where it is in the top 1,000"],
                        ctx["home_unknown"])
    wb.save(stem.with_suffix(".xlsx"))
    print(f"wrote {stem.with_suffix('.md').relative_to(ROOT)} and .xlsx")

    if short:
        taken = set(ctx["feed_ids"])
        out = [f"# Shortlist from crux_check.py, {iso(now)} (CrUX {month}). Set approved: true on the ones you want,",
               "# then add each with add_source.py. Nothing here is fetched by collect.py.", "", "candidates:"]
        for o in short:
            fid = make_id(o["country"], o["name"], taken)
            taken.add(fid)
            entry = {"id": fid, "tier": "broadcaster", "country": o["country"],
                     "name": o["name"] + (" (via Google News)" if o["route"] == "google" else ""),
                     "lang": o["lang"], "license": "broadcaster_snippet", "urls": [o["feed_url"]],
                     "approved": False,
                     "note": f"crux_check {now:%Y-%m-%d}: {band_text(o['band'])} in {o['country']}, {o['route']} route, "
                             f"{o['items_per_day']} items a day, {pct(o['share'])} relevant"}
            out.append("  - {" + ", ".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in entry.items()) + "}")
        path = EXPORTS / f"crux_candidates_{now:%Y%m%dT%H%MZ}.yaml"
        text = "\n".join(out) + "\n"
        assert len(yaml.safe_load(text)["candidates"]) == len(short)
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--country", nargs="+", help="some countries only (steps 3 to 6)")
    ap.add_argument("--month", help="CrUX month, YYYYMM (default: the newest)")
    ap.add_argument("--no-feeds", action="store_true", help="skip the live feed search, and so the trial")
    ap.add_argument("--no-trial", action="store_true", help="skip the relevance trial")
    ap.add_argument("--trial-budget", type=float, default=0.50, help="USD cap for the trial")
    ap.add_argument("--gdelt-hours", type=float, default=24)
    a = ap.parse_args()
    countries = [cc for cc, _ in sorted(NAMES.items())]
    if a.country:
        countries = [to_canonical(c) for c in a.country]
        if None in countries:
            ap.error(f"unknown country in {a.country}")
    now = datetime.now(timezone.utc)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    feeds = {f["id"]: f for f in yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8"))["feeds"]}
    active = {i for i, f in feeds.items() if f.get("fetch", True)}

    # Step 2 first: step 1 needs GDELT's outlet names.
    sites, gdelt_names, g_from, g_to = gdelt_window(a.gdelt_hours)

    # Step 1
    records = [r for r in read_archive(now, ARCHIVE_DAYS) if r["feed_id"] in active]
    gfeeds = [f for i, f in feeds.items() if i in active and "news.google.com" in f["url"]]
    with ThreadPoolExecutor(8) as pool:
        live = [r for recs, _ in pool.map(lambda f: fetch_feed(f, iso(now)), gfeeds) for r in recs]
    how, unresolved = resolve(records, feeds, live, gdelt_names)
    n_google = sum(1 for r in records if is_google(r))
    resolved_share = sum(how.values()) / n_google if n_google else 1.0
    held = holdings(records)
    print(f"archive: {len(records):,} items, Google News {n_google:,}, traced {resolved_share:.1%}, {len(held):,} domains held")

    # Step 3
    month = a.month or crux_month(session)
    crux = {cc: crux_bands(session, cc, month) for cc, _ in sorted(NAMES.items())}
    rules = load_rules(ROOT / "gdelt_filters.yaml")

    def news_site(d, cc):
        return d in sites and gdelt_gal.country_of(d)[0] == cc and not blocked_domain(d, rules["domains"])

    def site_name(d):
        names = sites[d]["names"]
        return names.most_common(1)[0][0] if names else d

    unresolved_in = defaultdict(list)   # country -> unresolved (publisher, feed id), for the "may be held" note
    for (n, f), _ in unresolved.most_common():
        unresolved_in[feeds[f].get("country")].append((n, f))
    summary, missing = {}, []
    for cc in countries:
        bands, home = crux[cc]
        c = Counter()
        for d, band in bands.items():
            if band not in MISSING_BANDS or not news_site(d, cc):
                continue
            status = held[d]["status"] if d in held else "none"
            if band == 1000:
                c["sites"] += 1
                c[status] += 1
            if status not in ("none", "google_occasional"):
                continue
            c[f"missing_{band}"] += 1
            similar = [f"{n} ({f})" for n, f in unresolved_in[cc] if looks_like(n, d)][:3]
            h = held.get(d)
            missing.append({"country": cc, "domain": d, "name": site_name(d), "band": band, "status": status,
                            "home": home[d], "articles": sites[d]["articles"],
                            "lang": (sites[d]["langs"].most_common(1) or [(None,)])[0][0],
                            "items": h["items"] if h else 0, "days": len(h["days"]) if h else 0,
                            "note": f"may already be held as {', '.join(similar)}" if similar else None})
        summary[cc] = c
    missing.sort(key=lambda o: (countries.index(o["country"]), o["band"], -o["articles"]))

    tops = defaultdict(list)
    for cc, (bands, _) in crux.items():
        for d, band in bands.items():
            if band == 1000 and d in sites and gdelt_gal.country_of(d)[0] is None and not blocked_domain(d, rules["domains"]):
                tops[d].append(cc)
    home_unknown = [[d, site_name(d), " ".join(ccs)] for d, ccs in sorted(tops.items()) if len(ccs) <= 3]

    held_rows = []
    for d, h in sorted(held.items()):
        home_cc = gdelt_gal.country_of(d)[0]
        band = crux[home_cc][0].get(d) if home_cc in crux else None
        held_rows.append([home_cc, d, band_text(band) if home_cc in crux else None, h["status"], h["items"],
                          len(h["days"]), " ".join(sorted(h["feeds"]))])

    # Step 4
    checked = []
    for cc in countries:
        top = [o for o in missing if o["country"] == cc and o["band"] == 1000]
        checked += sorted(top, key=lambda o: -o["articles"])[:ROUTES_PER_COUNTRY]
    for o in missing:
        o.setdefault("route", "not checked")
    if not a.no_feeds:
        print(f"routes: checking {len(checked)} outlets")
        find_routes(checked, now)

    # Step 5
    key = bool(os.environ.get("OPENROUTER_API_KEY"))
    yardsticks = {}
    for cc in countries:
        fid = YARDSTICKS.get(cc) or next((i for i in sorted(active) if i.startswith("gn_") and feeds[i].get("country") == cc), None)
        if fid:
            yardsticks[cc] = {"feed_id": fid}
    passing = [o for o in checked if o.get("route") in ("direct", "google")]
    trial_ran = False
    if a.no_feeds:
        trial_note = "not run (--no-feeds)"
    elif a.no_trial:
        trial_note = "not run (--no-trial)"
    elif not key:
        trial_note = "not run: OPENROUTER_API_KEY is not set"
    else:
        for y in yardsticks.values():
            recs, _ = fetch_feed(feeds[y["feed_id"]], iso(now))
            y.update(feed_url=feeds[y["feed_id"]]["url"], records=recs)
        trial_note = trial(passing, list(yardsticks.values()), a.trial_budget, now)
        trial_ran = True
    for o in missing:
        if o["route"] == "not collectable":
            o["verdict"] = "not collectable"

    # Step 6
    short = shortlist(passing) if trial_ran else []
    write_outputs({
        "now": now, "month": month, "missing": missing, "countries": countries, "summary": summary,
        "how": how, "resolved_share": resolved_share, "n_records": len(records), "n_google": n_google,
        "archive_from": min(r["fetched_at"][:10] for r in records), "archive_to": max(r["fetched_at"][:10] for r in records),
        "gdelt_from": g_from, "gdelt_to": g_to, "gdelt_domains": len(sites), "trial_note": trial_note,
        "yardsticks": yardsticks, "shortlist": short, "unresolved": unresolved, "held_rows": held_rows,
        "home_unknown": home_unknown, "feed_ids": list(feeds),
        "short_note": None if short else f"No shortlist: the relevance trial was {trial_note}.",
    })


if __name__ == "__main__":
    main()
