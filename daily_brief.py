"""The EuroLens Daily Brief (owner 2026-12-18): a morning briefing on the most important news about Europe over the
last 24 hours, written by Sonnet 5.5 only from lines EuroLens gives it, every sentence checked.

    NEWS_BATCH=1 python daily_brief.py [--at 2026-12-18T06:00] [--context ../eurolens/public] [--budget 1.00]
    python daily_brief.py --dry-run      write the writer's input to exports/ and stop (no AI; titles untranslated)
    python daily_brief.py --test-recall [--confirm]   the memory recall test on calibration/memory_gold.csv (no AI;
                                         --confirm adds Haiku's confirmation, a few cents at most)

Run after stories.py, from its site files (stories.json, events.json, story/). Steps:
1. Candidates (code): storylines, and shown events outside a storyline, with at least MIN_NEW headlines published
   in the last HOURS; ranked by the best significance and relevance among those headlines, their outlets and
   countries (`rank`); coverage new, rising, steady or cooling against the HOURS before; FOLLOWED when one of them
   is in a strand you follow (tags/). The top CANDIDATES, plus up to FOLLOWED_EXTRA followed ones below them.
2. Lines, as the prompt (prompts/daily_brief_v2.txt) describes: NEW (L), the last HOURS' headlines, in English
   (stories.translate fills a missing title, Haiku); EARLIER (E), from memory (below); VISUALS (V), EuroLens
   pages for the story (the pair page of a pair its headlines are tagged with, the Economies page of the country
   they name most); CONTEXT (C), dates ahead in fixed wording from EuroLens's calendar (--context, the eurolens
   repo's public/ folder: EU meetings, central bank decisions and EU deadlines in the next CONTEXT_DAYS, elections
   in the next ELECTION_DAYS; none when the folder is absent).
3. Writer: Sonnet 5.5, thinking at its default. Code checks each answer (`problems`); one that fails is asked
   again with what it broke, up to ROUNDS answers in all; then there is no brief.
4. Checker: Haiku with prompts/summary_check_v1.txt, as for the storyline summaries. An unsupported sentence is
   dropped; an item that loses its bottom line or more than a third of its sentences is dropped.
5. Memory: each published item goes to briefs/memory.jsonl with the headlines it cites, its storyline and its
   thread, and its vectors (cluster.embed) to briefs/memory_vectors.npz.

Memory (owner 2026-12-18: recall must hold beyond 30 days). For each candidate:
  - the items of its storyline and every item of their threads (direct);
  - the lead headlines of its storyline's events before the last HOURS (a storyline spans 30 days);
  - items whose best cosine match against the candidate's name and top headlines, plus NAME_BONUS for each rare
    name they share (at most 2; a name in at most NAME_DF_SHARE of the items), is at least RECALL_T (similar). The
    test (calibration/memory_recall_*.md) set both: cosine alone missed stories retold in new words (Belgium's
    budget), and requiring a shared outlet country cut recall, as a story's outlets change over months;
  - at most RECALL_K items, at most PER_WEEK from one week, the oldest and newest of each thread always kept, so a
    long story shows its arc and not one busy week (`spread`);
  - Haiku confirms the similar items (prompts/memory_check_v1.txt); the others are dropped.
The recalled items' cited headlines, dated and with their outlets, are the EARLIER lines. A brief's own sentences
are never recalled: nothing written by AI comes back as a fact. A new item takes the thread of its best confirmed
match, else of its storyline's items, else starts one; threads never end, so a story with a tail of months keeps
one thread after its storyline's 30 days.

Outputs:
    briefs/YYYY/MM/YYYY-MM-DD.json      the brief with its sources, candidates, dropped sentences, model, prompt and
                                        cost (committed; collect.build_site copies the newest to site/brief.json)
    briefs/memory.jsonl, briefs/memory_vectors.npz     the memory (committed)
    briefs/costs.jsonl                  one line per run, outside score.py's daily budget
With NEWS_BATCH=1 every call goes through a batch at half the price (batch.py), as the owner chose for the brief.
"""
import argparse
import csv
import json
import math
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

import cluster
import stories
import summarize
from collect import ARCHIVE, ROOT, SCORES, SITE, iso, read_archive, read_tags
from country_codes import NAMES
from pairs import read_pairtags
from score import MODEL as HAIKU, WORKERS, Meter, chat, parse_json, strip_em_dashes, title_key

PROMPT = "daily_brief_v2"   # v2 (owner 2026-12-19): FOLLOWED never earns a place; a bar for "also"
CHECK_PROMPT = summarize.CHECK_PROMPT
MEMORY_PROMPT = "memory_check_v1"
WRITER = "anthropic/claude-sonnet-5.5"
BRIEFS = ROOT / "briefs"
MEMORY = BRIEFS / "memory.jsonl"
VECTORS = BRIEFS / "memory_vectors.npz"
COSTS = BRIEFS / "costs.jsonl"
GOLD = ROOT / "calibration" / "memory_gold.csv"
HOURS = 24
MIN_NEW = 2
CANDIDATES = 15
FOLLOWED_EXTRA = 3
NEW_LINES = 16          # per candidate
PER_EVENT = 4           # of those, from one event
EARLIER_LINES = 12      # per candidate: memory first, then the storyline's older events
STORY_EARLIER = 4
PER_ITEM_LINES = 2      # headlines of one memory item
CONTEXT_DAYS = 14
ELECTION_DAYS = 90
CONTEXT_TYPES = ("eu_summit", "eu_council", "eu_parliament", "central_bank", "eu_policy", "election")
RECALL_T = 0.50         # cosine plus the name bonus; set by --test-recall (calibration/memory_recall_*.md)
NAME_BONUS = 0.15
NAME_DF_SHARE = 0.05    # a name in more of the items than this (at least NAME_DF_MIN) is common, no bonus
NAME_DF_MIN = 6
NAME_STOP = set("the a an in on of for to and with after over as at by from new how why what who is are be eu europe "
                "european says said will could would has have more first last pm mp minister prime president "
                "government live update watch".split())
RECALL_K = 8
PER_WEEK = 2
ROUNDS = 3
WRITER_TOKENS = 32000   # a whole brief: its first answer on 18 Dec used 15,963 (12,009 of them thinking)
FIX_TOKENS = 8000       # rewriting a few sentences
SENTENCE_MAX = 35
TITLE_MAX = 14          # the prompt asks for 12
WORDS_MAX = 1300
FIELDS = ("bottom_line", "details", "background", "why_it_matters", "next")
JUDGING = re.compile(r"\b(landmark|historic|crucial|major|significant|dramatic|shock(ing)?|unprecedented|sweeping|"
                     r"tough|crackdown|slams?|slammed|blasts?|blasted)\b", re.I)
RELATIVE = re.compile(r"\b(today|yesterday|tomorrow|tonight|this (week|morning|afternoon|evening|weekend))\b", re.I)
LINE_ID = re.compile(r"\b[LECV]\d+\b")
QUOTED = re.compile(r"[\"“][^\"”]*[\"”]")
NOT_COUNTRIES = set(cluster.NOT_COUNTRIES)


def outlet(name):
    return re.sub(r" \(via google news\)$", "", name.lower())


def when(r):
    return r.get("published_at") or r["fetched_at"]


def words(text):
    return len(text.split())


# ------------------------------------------------------------------------------------------------ candidates

def rank(sig, rel, n_outlets, n_countries):
    """A candidate's order before the writer chooses: what matters, then how widely it is covered.

    >>> rank(8, 7, 15, 7) > rank(8, 7, 3, 1) > rank(5, 7, 3, 1)
    True
    """
    return round(sig + 0.5 * rel + math.log2(1 + n_outlets) + 0.5 * math.log2(1 + n_countries), 2)


def trend(n_new, n_prev, first_at, since):
    """Coverage against the HOURS before.

    >>> old, since = "2026-12-10T00:00:00Z", "2026-12-17T06:00:00Z"
    >>> [trend(10, 0, "2026-12-18T01:00:00Z", since), trend(10, 4, old, since), trend(4, 4, old, since),
    ...  trend(2, 6, old, since)]
    ['new', 'rising', 'steady', 'cooling']
    """
    if first_at >= since:
        return "new"
    if n_new > 1.5 * max(n_prev, 1):
        return "rising"
    return "cooling" if n_new < 0.67 * n_prev else "steady"


def load_candidates(now, records, scores, tags, pairtags):
    """Storylines and standalone shown events with news in the last HOURS, best first, each with its new headlines."""
    since, before, end = iso(now - timedelta(hours=HOURS)), iso(now - timedelta(hours=2 * HOURS)), iso(now + timedelta(hours=1))
    groups = []
    for s in json.loads((SITE / "stories.json").read_text(encoding="utf-8"))["storylines"]:
        path = SITE / "story" / f"{s['id']}.json"
        if path.exists():
            detail = json.loads(path.read_text(encoding="utf-8"))
            groups.append({"storyline": s["id"], "event": None, "name": s.get("name") or s["events"][0].get("title_en")
                           or s["events"][0]["title"], "section": s.get("section"), "summary": s.get("summary"),
                           "members": [{"id": m["id"], "event": e["id"], "title": m["title"], "title_en": m.get("title_en"),
                                        "url": m["url"], "source_name": m["source_name"], "source_country_raw": m.get("country"),
                                        "lang": m.get("lang"), "published_at": m["published_at"], "fetched_at": m["published_at"]}
                                       for e in detail["events"] for m in e["members"]]})
    for e in json.loads((SITE / "events.json").read_text(encoding="utf-8"))["events"]:
        if not e.get("storyline"):
            groups.append({"storyline": None, "event": e["id"], "name": e.get("title_en") or e["title"],
                           "section": e.get("section"), "summary": None,
                           "members": [{**m, "event": e["id"]} for m in e["members"]]})
    out = []
    for g in groups:
        ms = [{**records.get(m["id"], {}), **m} for m in g["members"]]
        new = [m for m in ms if since <= when(m) <= end]
        if len(new) < MIN_NEW:
            continue
        prev = [m for m in ms if before <= when(m) < since]
        sc = [scores[m["id"]] for m in new if m["id"] in scores]
        countries = sorted({m.get("source_country_raw") for m in new} - NOT_COUNTRIES)
        pair_count, named = Counter(), Counter()
        for m in new:
            t = pairtags.get(m["id"])
            if t:
                pair_count.update(t["pairs"])
                named.update(c for p in t["pairs"] for c in p.split("-"))
                named.update(t.get("eu") or [])
        strands = sorted({x for m in new for x in tags.get(m["id"], [])})
        out.append({**g, "new": new, "earlier": [m for m in ms if when(m) < since],
                    "outlets": len({outlet(m["source_name"]) for m in new}), "countries": countries,
                    "named": [c for c, _ in named.most_common()], "pairs": [p for p, _ in pair_count.most_common(2)],
                    "followed": strands,
                    "trend": trend(len(new), len(prev), min(when(m) for m in ms), since),
                    "rank": rank(max((s["significance"] for s in sc), default=0), max((s["relevance"] for s in sc), default=0),
                                 len({outlet(m["source_name"]) for m in new}), len(countries))})
    out.sort(key=lambda c: -c["rank"])
    top = out[:CANDIDATES]
    top += [c for c in out[CANDIDATES:] if c["followed"]][:FOLLOWED_EXTRA]
    for n, c in enumerate(top, 1):
        c["id"] = f"K{n}"
    return top


def pick_new(new, scores):
    """Up to NEW_LINES of a candidate's new headlines: an excerpt first, then the most significant, at most
    PER_EVENT from one event, an exact duplicate title once; newest first."""
    seen, per, out = set(), Counter(), []
    key = lambda m: (summarize.excerpt(m) is not None, (scores.get(m["id"]) or {}).get("significance", 0), when(m))
    for m in sorted(new, key=key, reverse=True):
        k = title_key(m["title"])
        if k in seen or per[m["event"]] >= PER_EVENT:
            continue
        seen.add(k)
        per[m["event"]] += 1
        out.append(m)
        if len(out) >= NEW_LINES:
            break
    return sorted(out, key=when, reverse=True)


def story_earlier(c):
    """The lead headline of up to STORY_EARLIER of the storyline's events before the last HOURS, the largest
    first, oldest first in the result."""
    by_event = defaultdict(list)
    for m in c["earlier"]:
        by_event[m["event"]].append(m)
    new_events = {m["event"] for m in c["new"]}
    old = sorted((ms for e, ms in by_event.items() if e not in new_events), key=lambda ms: -len(ms))[:STORY_EARLIER]
    return sorted((ms[0] for ms in old), key=when)


def line(m):
    """A source line in the prompt's form: date | outlet (country) | English headline | excerpt."""
    cc = m.get("source_country_raw")
    if cc and m["source_name"].endswith(f"({cc})"):  # "LSM (LV)" already names its country
        m = {**m, "source_country_raw": None}
    return summarize.source_line({**m, "title": m.get("title_en") or m["title"]})


# ------------------------------------------------------------------------------------------------ context

def context_lines(now, folder, countries):
    """Dates ahead from EuroLens's calendar, in fixed wording: EU-level ones, and country ones for the countries the
    candidates concern. [] when the calendar is absent."""
    path = Path(folder) / "calendar" / "events.json" if folder else None
    if not path or not path.exists():
        return []
    today, out = now.date().isoformat(), []
    for e in json.loads(path.read_text(encoding="utf-8"))["events"]:
        if e["type"] not in CONTEXT_TYPES or e.get("status") == "cancelled":
            continue
        horizon = (now + timedelta(days=ELECTION_DAYS if e["type"] == "election" else CONTEXT_DAYS)).date().isoformat()
        if (e.get("end") or e["start"]) < today or e["start"] > horizon:
            continue
        eu = {"EU27_2020", "EA21"} & set(e["countries"])
        if not eu and not set(e["countries"]) & set(countries):
            continue
        d0 = date.fromisoformat(e["start"])
        when_ = f"{d0.day} {d0:%b %Y}"
        if e.get("end") and e["end"] != e["start"]:
            d1 = date.fromisoformat(e["end"])
            when_ = f"{d0.day} to {d1.day} {d1:%b %Y}" if d0.month == d1.month else f"{d0.day} {d0:%b} to {d1.day} {d1:%b %Y}"
        names = [NAMES[c] for c in e["countries"] if c in NAMES and NAMES[c] not in e["title"]]
        where = " (" + ", ".join(names) + ")" if names and not eu else ""
        out.append((e["start"], f"{when_} | {e['title']}{where}"))
    return [t for _, t in sorted(set(out))]


# ------------------------------------------------------------------------------------------------ memory

def read_memory():
    if not MEMORY.exists():
        return []
    with MEMORY.open(encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def item_texts(it):
    """The texts a memory item is matched on: its title (with the bottom line, for a brief's item) and each of its
    headlines in English."""
    head = it["title"] + (". " + it["bottom_line"] if it.get("bottom_line") else "")
    return [head] + [h.get("title_en") or h["title"] for h in it["headlines"]]


def vectors(items):
    """(row item index, unit vectors) for `items`, reusing briefs/memory_vectors.npz for the items it holds."""
    have = {}
    if VECTORS.exists():
        z = np.load(VECTORS)
        for i, v in zip(z["ids"], z["vecs"]):
            have.setdefault(str(i), []).append(v)
    todo = [it for it in items if it["id"] not in have]
    if todo:
        texts = [(it["id"], t) for it in todo for t in item_texts(it)]
        for (i, _), v in zip(texts, cluster.embed([t for _, t in texts]).astype(np.float16)):
            have.setdefault(i, []).append(v)
    rows = [(n, v) for n, it in enumerate(items) for v in have.get(it["id"], [])]
    if not rows:
        return np.zeros(0, int), np.zeros((0, 384), np.float32)
    return np.array([n for n, _ in rows]), np.array([v for _, v in rows], np.float32)


def save_vectors(items):
    rows = vectors(items)
    BRIEFS.mkdir(exist_ok=True)
    np.savez_compressed(VECTORS, ids=np.array([items[n]["id"] for n in rows[0]]), vecs=rows[1].astype(np.float16))


def spread(found, mem, k=RECALL_K, per_week=PER_WEEK):
    """At most `k` of `found` ({item index: (similarity, how)}): the oldest and newest item of each thread first,
    then the best, at most `per_week` from one ISO week.

    >>> mem = [{"date": d, "thread": t} for d, t in [("2026-10-05", "a"), ("2026-10-06", "a"), ("2026-10-07", "a"),
    ...        ("2026-11-20", "a"), ("2026-12-01", "b")]]
    >>> sorted(spread({0: (0.9, "s"), 1: (0.95, "s"), 2: (0.99, "s"), 3: (0.7, "s"), 4: (0.8, "s")}, mem, k=4))
    [0, 2, 3, 4]
    """
    by_thread = defaultdict(list)
    for i in found:
        by_thread[mem[i].get("thread") or mem[i]["date"]].append(i)
    must = {i for ids in by_thread.values() for i in (min(ids, key=lambda i: mem[i]["date"]),
                                                      max(ids, key=lambda i: mem[i]["date"]))}
    weeks, out = Counter(), []
    for i in sorted(found, key=lambda i: (i not in must, -found[i][0])):
        w = date.fromisoformat(mem[i]["date"]).isocalendar()[:2]
        if len(out) >= k or (weeks[w] >= per_week and i not in must):
            continue
        weeks[w] += 1
        out.append(i)
    return out


def names(text):
    """The capitalised names in a text, lower case, a possessive dropped.

    >>> sorted(names("Cyprus’s Schengen bid: De Wever meets the EU"))
    ['cyprus', 'schengen', 'wever']
    """
    out = {re.sub(r"[’']s$", "", w).lower() for w in re.findall(r"[A-ZÀ-Ž][\w’'-]+", text) if len(w) > 2}
    return out - NAME_STOP


def item_names(mem):
    """Each item's rare names: those in at most NAME_DF_SHARE of the items (at least NAME_DF_MIN)."""
    sets = [set().union(*(names(t) for t in item_texts(it))) for it in mem]
    df = Counter(x for s in sets for x in s)
    most = max(NAME_DF_MIN, NAME_DF_SHARE * len(mem))
    return [{x for x in s if df[x] <= most} for s in sets]


def recall(qvecs, qtexts, mem, rows, rare, direct=(), t=RECALL_T, k=RECALL_K, bonus=NAME_BONUS):
    """{item index: (score, "direct" | "similar")} for a candidate: `direct` items always; others whose score is at
    least `t`: the best cosine match between any of the candidate's vectors and any of the item's, plus `bonus` for
    each of the item's rare names (`rare`, from item_names) in the candidate's texts, at most 2; then `spread`."""
    ids, vecs = rows
    best = defaultdict(float)
    if len(vecs) and len(qvecs):
        for i, s in zip(ids, (vecs @ qvecs.T).max(axis=1)):
            best[int(i)] = max(best[int(i)], float(s))
    qn = set().union(*(names(x) for x in qtexts)) if qtexts else set()
    found = {i: (best.get(i, 1.0), "direct") for i in direct}
    for i, s in best.items():
        score = s + bonus * min(2, len(qn & rare[i]))
        if i not in found and score >= t:
            found[i] = (score, "similar")
    return {i: found[i] for i in spread(found, mem, k)}


def confirm(cases, meter):
    """[(candidate, memory item)] -> [True/False/None]: Haiku's verdict on whether the item is the same story."""
    system = (ROOT / "prompts" / f"{MEMORY_PROMPT}.txt").read_text(encoding="utf-8")

    def text(n, c, it):
        heads = "\n".join(f"  now: {' '.join((m.get('title_en') or m['title']).split())}" for m in c["new"][:5])
        earlier = "\n".join(f"  earlier: {' '.join((h.get('title_en') or h['title']).split())}" for h in it["headlines"][:3])
        return f"{n}. Now: {c['name']}\n{heads}\n   Earlier item, {it['date']}: {it['title']}\n{earlier}"

    def one(chunk):
        user = "\n\n".join(text(n, c, it) for n, (c, it) in enumerate(chunk, 1))
        got = summarize.ask(system, user, 40 * len(chunk) + 100, meter, lambda d: d if isinstance(d, dict) else None)
        return [(got or {}).get(str(n), {}).get("same") if isinstance((got or {}).get(str(n)), dict) else None
                for n in range(1, len(chunk) + 1)]

    chunks = [cases[i:i + 20] for i in range(0, len(cases), 20)]
    with ThreadPoolExecutor(WORKERS) as pool:
        return [v for got in pool.map(one, chunks) for v in got]


def remember(cands, mem, now, meter):
    """For each candidate, the memory items to use: [(item, similarity, how)], confirmed; [] when memory is empty."""
    if not mem:
        return {c["id"]: [] for c in cands}
    rows, rare = vectors(mem), item_names(mem)
    by_story = defaultdict(set)
    for n, it in enumerate(mem):
        if it.get("storyline"):
            by_story[it["storyline"]].add(n)
    by_thread = defaultdict(set)
    for n, it in enumerate(mem):
        by_thread[it["thread"]].add(n)
    queries = {c["id"]: [c["name"]] + [m.get("title_en") or m["title"] for m in c["new"][:5]] for c in cands}
    flat = [(c["id"], t) for c in cands for t in queries[c["id"]]]
    qv = cluster.embed([t for _, t in flat])
    out, cases = {}, []
    for c in cands:
        q = np.array([v for (cid, _), v in zip(flat, qv) if cid == c["id"]], np.float32)
        direct = set(by_story.get(c["storyline"], ()))
        for n in list(direct):
            direct |= by_thread[mem[n]["thread"]]
        found = recall(q, queries[c["id"]], mem, rows, rare, direct)
        out[c["id"]] = [(mem[i], s, how) for i, (s, how) in found.items()]
        cases += [(c, mem[i]) for i, (s, how) in found.items() if how == "similar"]
    verdicts = dict(zip(((c["id"], it["id"]) for c, it in cases), confirm(cases, meter) if cases else []))
    return {cid: sorted([(it, s, how) for it, s, how in got if how == "direct" or verdicts.get((cid, it["id"])) is True],
                        key=lambda x: x[0]["date"]) for cid, got in out.items()}


# ------------------------------------------------------------------------------------------------ the prompt

def build(now, cands, recalled, context, scores):
    """The writer's input, and {line id: source} for every line in it."""
    sources, parts, nl, ne, nv = {}, [], 0, 0, 0
    first = now - timedelta(hours=HOURS)
    parts.append(f"Brief date: {now.day} {now:%B %Y}. The last 24 hours: {first.day} {first:%b %Y} {first:%H:%M} to "
                 f"{now.day} {now:%b %Y} {now:%H:%M} UTC.")
    for c in cands:
        head = [f"CANDIDATE {c['id']}", c["name"], c.get("section") or "no section"]
        if c["named"]:
            head.append("countries named: " + ", ".join(c["named"][:6]))
        head.append(f"{len(c['new'])} headlines from {c['outlets']} outlets in {len(c['countries'])} countries in the last 24 hours")
        head.append(f"coverage {c['trend']}")
        if c["followed"]:
            head.append("FOLLOWED")
        block = [" | ".join(head), "NEW"]
        for m in pick_new(c["new"], scores):
            nl += 1
            sources[f"L{nl}"] = {"kind": "new", "candidate": c["id"], **source(m), "line": line(m)}
            block.append(f"L{nl} | {line(m)}")
        earlier = [h for it, _, _ in recalled.get(c["id"], []) for h in it["headlines"][:PER_ITEM_LINES]]
        earlier += story_earlier(c)
        earlier = sorted(earlier[:EARLIER_LINES], key=when)
        if earlier:
            block.append("EARLIER")
            for m in earlier:
                ne += 1
                sources[f"E{ne}"] = {"kind": "earlier", "candidate": c["id"], **source(m), "line": line(m)}
                block.append(f"E{ne} | {line(m)}")
        vis = [{"view": "pair", "pair": p, "label": f"Relations: {NAMES[p[:2]]}–{NAMES[p[3:]]}"} for p in c["pairs"]
               if p[:2] in NAMES and p[3:] in NAMES]
        if c["named"] and c["named"][0] in NAMES:
            vis.append({"view": "country", "country": c["named"][0], "label": f"Economies: {NAMES[c['named'][0]]}"})
        if vis:
            block.append("VISUALS")
            for v in vis:
                nv += 1
                sources[f"V{nv}"] = {"kind": "visual", "candidate": c["id"], **v}
                block.append(f"V{nv} | {v['label']} (EuroLens page)")
        parts.append("\n".join(block))
    if context:
        block = ["CONTEXT (dates ahead, for the whole brief)"]
        for n, t in enumerate(context, 1):
            sources[f"C{n}"] = {"kind": "context", "text": t}
            block.append(f"C{n} | {t}")
        parts.append("\n".join(block))
    return "\n\n".join(parts), sources


def source(m):
    return {"id": m["id"], "title": m["title"], "title_en": m.get("title_en") if m.get("lang") != "en" else None,
            "url": m["url"], "outlet": m["source_name"], "country": m.get("source_country_raw"), "date": when(m)[:10]}


def source_text(sources, i):
    """A source as the writer saw it (a headline line with its excerpt), for the number and support checks."""
    s = sources[i]
    if s["kind"] == "context":
        return s["text"]
    if s["kind"] == "visual":
        return s["label"]
    return s["line"]


# ------------------------------------------------------------------------------------------------ checks

def sentences(data):
    """Every sentence object of an answer with its place: [(where, item index or None, sentence)]."""
    out = [("bottom_line", None, s) for s in data.get("bottom_line") or []]
    for n, it in enumerate(data.get("items") or []):
        for f in FIELDS:
            out += [(f, n, s) for s in it.get(f) or []]
        if isinstance(it.get("open"), dict):
            out.append(("open", n, it["open"]))
    out += [("also", None, s) for s in data.get("also") or []]
    return out


def sentence_problems(s, sources, numbers_in):
    """What one sentence ({"text", "sources"}) breaks, each problem starting 'sentence "'."""
    text = strip_em_dashes(" ".join(s["text"].split()))
    q = f'sentence "{text[:90]}"'
    out = []
    cites = [x for x in s.get("sources") or [] if isinstance(x, str)]
    if not cites:
        out.append(f"{q} cites no line")
    for x in cites:
        if x not in sources:
            out.append(f"{q} cites {x}, which is not a line")
        elif sources[x]["kind"] == "visual":
            out.append(f'{q} cites {x}, a visual: put it in "visual", cite lines')
    have = set().union(*(numbers_in.get(x, set()) for x in cites)) if cites else set()
    extra = summarize.numbers(text) - have
    if extra:
        out.append(f"{q} has a number ({', '.join(sorted(extra))}) none of its lines gives")
    for w in JUDGING.findall(QUOTED.sub("", text)):
        out.append(f'{q} uses "{w[0] if isinstance(w, tuple) else w}", a judging word: drop it or attribute it')
    if RELATIVE.search(text):
        out.append(f'{q} says "{RELATIVE.search(text).group(0)}": write the date')
    if LINE_ID.search(text):
        out.append(f"{q} names a line id in its text")
    if words(text) > SENTENCE_MAX:
        out.append(f"{q} has {words(text)} words; at most {SENTENCE_MAX}")
    return out


def problems(data, sources, cand_ids, numbers_in):
    """What breaks the prompt's rules, in words the writer is sent back. [] when the answer is fine.

    >>> src = {"L1": {"kind": "new", "candidate": "K1"}, "V1": {"kind": "visual", "candidate": "K1"}}
    >>> nums = {"L1": {"17", "2026", "12"}}
    >>> ok = {"bottom_line": [{"text": "Ministers met on 17 December.", "sources": ["L1"]}],
    ...       "items": [{"candidate": "K1", "title": "Ministers meet", "bottom_line": [{"text": "They met.", "sources": ["L1"]}],
    ...                  "details": [], "background": [], "why_it_matters": [], "next": [], "open": None, "visual": "V1"}],
    ...       "also": []}
    >>> problems(ok, src, {"K1"}, nums)
    []
    >>> bad = json.loads(json.dumps(ok)); bad["bottom_line"][0] = {"text": "A historic deal on 18 December, see L1.", "sources": ["L1", "L9"]}
    >>> problems(bad, src, {"K1"}, nums)[:3]
    ['sentence "A historic deal on 18 December, see L1." cites L9, which is not a line', 'sentence "A historic deal on 18 December, see L1." has a number (1, 18) none of its lines gives', 'sentence "A historic deal on 18 December, see L1." uses "historic", a judging word: drop it or attribute it']
    """
    if not isinstance(data, dict) or not isinstance(data.get("items"), list) or not isinstance(data.get("bottom_line"), list):
        return ['the answer must be one JSON object with "bottom_line", "items" and "also"']
    out = []
    if not data["bottom_line"]:
        out.append('"bottom_line" is empty')
    if not data["items"]:
        out.append('"items" is empty')
    total = 0
    for where, n, s in sentences(data):
        if not isinstance(s, dict) or not isinstance(s.get("text"), str) or not s["text"].strip():
            out.append(f"a sentence in {where} is not {{\"text\", \"sources\"}}")
            continue
        total += words(strip_em_dashes(" ".join(s["text"].split())))
        out += sentence_problems(s, sources, numbers_in)
    for n, it in enumerate(data["items"], 1):
        if not isinstance(it, dict):
            out.append(f"item {n} is not an object")
            continue
        if it.get("candidate") not in cand_ids:
            out.append(f'item {n} has candidate "{it.get("candidate")}", which is not a candidate')
        if not it.get("bottom_line"):
            out.append(f"item {n} has no bottom_line")
        title = " ".join(str(it.get("title") or "").split())
        if not title or words(title) > TITLE_MAX:
            out.append(f"item {n}'s title must be 1 to 12 words")
        total += words(title)
        cited = {x for f in FIELDS for s in it.get(f) or [] if isinstance(s, dict) for x in s.get("sources") or [] if isinstance(x, str)}
        have = set().union(*(numbers_in.get(x, set()) for x in cited)) if cited else set()
        if summarize.numbers(title) - have:
            out.append(f"item {n}'s title has a number its sentences' lines do not give")
        v = it.get("visual")
        if v is not None and not (v in sources and sources[v]["kind"] == "visual" and sources[v]["candidate"] == it.get("candidate")):
            out.append(f'item {n}\'s visual "{v}" is not one of its candidate\'s VISUALS')
    for s in data.get("also") or []:
        if isinstance(s, dict) and s.get("candidate") not in cand_ids:
            out.append(f'an "also" line has candidate "{s.get("candidate")}", which is not a candidate')
    if total > WORDS_MAX:
        out.append(f"the brief has {total} words; keep it near 800 by choosing fewer stories")
    return list(dict.fromkeys(out))


def swap(data, new):
    """`data` with each sentence whose id() is in `new` replaced by its list of sentences (none drops it); an
    "also" line's candidate carries over, and an "open" keeps only the first.

    >>> a, b = {"text": "A.", "sources": ["L1"]}, {"text": "B.", "sources": ["L2"], "candidate": "K1"}
    >>> d = {"bottom_line": [a], "items": [{"open": None}], "also": [b]}
    >>> swap(d, {id(a): [], id(b): [{"text": "B1.", "sources": ["L2"]}, {"text": "B2.", "sources": ["L2"]}]})["also"]
    [{'candidate': 'K1', 'text': 'B1.', 'sources': ['L2']}, {'candidate': 'K1', 'text': 'B2.', 'sources': ['L2']}]
    >>> d["bottom_line"]
    []
    """
    def one(ss):
        out = []
        for s in ss:
            if id(s) not in new:
                out.append(s)
                continue
            out += [{k: s[k] for k in ("candidate",) if k in s} | x for x in new[id(s)]]
        return out

    data["bottom_line"] = one(data["bottom_line"])
    for it in data["items"]:
        for f in FIELDS:
            it[f] = one(it.get(f) or [])
        if isinstance(it.get("open"), dict):
            it["open"] = (one([it["open"]]) or [None])[0]
    data["also"] = one(data.get("also") or [])
    return data


def fix_sentences(system, data, sources, numbers_in, meter):
    """`data` with the sentences that break a rule rewritten from their own cited lines, in one small request
    instead of a whole new brief. Unchanged if the answer is unusable."""
    bad = [(s, ps) for _, _, s in sentences(data) if (ps := sentence_problems(s, sources, numbers_in))]
    parts = []
    for k, (s, ps) in enumerate(bad, 1):
        cites = [x for x in s.get("sources") or [] if x in sources and sources[x]["kind"] != "visual"]
        parts.append(f"S{k}. {s['text']}\nBREAKS\n" + "\n".join(f"- {p}" for p in ps) + "\nITS LINES\n"
                     + "\n".join(f"{x} | {source_text(sources, x)}" for x in cites))
    user = ("You are not writing the brief this time. Some sentences of a brief you wrote break the rules. Rewrite each "
            "so it keeps every rule, using only the lines given under it, cited by their ids. You may split a "
            "sentence in two, or drop it if its lines cannot support it. Answer with one JSON object and nothing "
            'else: {"S1": [{"text": "...", "sources": ["L3"]}], "S2": []}\n\n' + "\n\n".join(parts))
    content, finish, usage = chat(WRITER, system, user, FIX_TOKENS, reasoning=None)
    meter.add(usage)
    try:
        got = parse_json(content) if finish != "length" else None
    except (ValueError, json.JSONDecodeError):
        got = None
    if not isinstance(got, dict):
        return data
    new = {}
    for k, (s, _) in enumerate(bad, 1):
        v = got.get(f"S{k}")
        if isinstance(v, list) and all(isinstance(x, dict) and isinstance(x.get("text"), str) and isinstance(x.get("sources"), list) for x in v):
            new[id(s)] = [{"text": x["text"], "sources": [y for y in x["sources"] if isinstance(y, str)]} for x in v[:2]]
    return swap(data, new)


def write_brief(system, user, sources, cand_ids, meter):
    """The writer's checked answer, or None after ROUNDS failed answers; and the problems of each failed one. When
    only single sentences break the rules, those are rewritten (a few cents less than a whole new brief)."""
    numbers_in = {i: summarize.numbers(source_text(sources, i)) for i in sources}
    ask, history = user, []
    for _ in range(ROUNDS):
        content, finish, usage = chat(WRITER, system, ask, WRITER_TOKENS, reasoning=None)
        meter.add(usage)
        try:
            data = parse_json(content) if finish != "length" else None
        except (ValueError, json.JSONDecodeError):
            data = None
        found = problems(data, sources, cand_ids, numbers_in) if data is not None else ["the answer was not one JSON object"]
        history.append(found)
        print(f"brief: writer answer {len(history)}: {len(found)} problems", flush=True)
        if not found:
            return data, history
        if data is not None and all(p.startswith('sentence "') for p in found):
            data = fix_sentences(system, data, sources, numbers_in, meter)
            found = problems(data, sources, cand_ids, numbers_in)
            history.append(found)
            print(f"brief: after rewriting those sentences: {len(found)} problems", flush=True)
            if not found:
                return data, history
            content = json.dumps(data, ensure_ascii=False)
        ask = (user + "\n\nYOUR LAST ANSWER\n" + (content or "")[:20000] + "\n\nIT BREAKS THESE RULES; ANSWER AGAIN "
               "WITH THE WHOLE BRIEF, FIXED:\n" + "\n".join(f"- {p}" for p in found[:40]))
    return None, history


def unsupported(data, sources, meter):
    """{id(sentence): reason} for the sentences the checker finds unsupported by their lines, or None."""
    flat = [s for _, _, s in sentences(data)]
    system = (ROOT / "prompts" / f"{CHECK_PROMPT}.txt").read_text(encoding="utf-8")

    def one(chunk):
        user = "\n\n".join(f"{n}. {s['text']}\n" + "\n".join(f"  [{x}] {source_text(sources, x)}" for x in s["sources"])
                           for n, s in enumerate(chunk, 1))
        return summarize.ask(system, user, 120 * len(chunk) + 100, meter, lambda d: summarize.verdicts(d, len(chunk)))

    chunks = [flat[i:i + 25] for i in range(0, len(flat), 25)]
    with ThreadPoolExecutor(WORKERS) as pool:
        got = list(pool.map(one, chunks))
    if any(g is None for g in got):
        return None
    return {id(chunk[n - 1]): why for chunk, bad in zip(chunks, got) for n, why in bad.items()}


def prune(data, bad):
    """The answer without unsupported sentences, and the dropped sentences with why. An item that loses its bottom
    line or more than a third of its sentences goes."""
    dropped = []

    def keep(ss, where):
        out = []
        for s in ss:
            if id(s) in bad:
                dropped.append({"where": where, "text": s["text"], "sources": s["sources"], "why": bad[id(s)]})
            else:
                out.append(s)
        return out

    data["bottom_line"] = keep(data["bottom_line"], "bottom_line")
    items = []
    for it in data["items"]:
        n_all = sum(len(it.get(f) or []) for f in FIELDS) + (1 if it.get("open") else 0)
        before = len(dropped)
        for f in FIELDS:
            it[f] = keep(it.get(f) or [], f"{it['candidate']}.{f}")
        if it.get("open"):
            it["open"] = (keep([it["open"]], f"{it['candidate']}.open") or [None])[0]
        lost = len(dropped) - before
        if not it["bottom_line"] or lost > n_all / 3:
            dropped.append({"where": it["candidate"], "text": it["title"], "sources": [], "why": f"item dropped: {lost} of {n_all} sentences unsupported"})
            continue
        items.append(it)
    data["items"] = items
    data["also"] = keep(data.get("also") or [], "also")
    return data, dropped


# ------------------------------------------------------------------------------------------------ the run

def tidy(data, sources):
    """The published brief: em dashes stripped, sources as their ids (the file's "sources" resolves them)."""
    def s_(s):
        return {"text": strip_em_dashes(" ".join(s["text"].split())), "sources": [x for x in s["sources"] if x in sources]}
    out = {"bottom_line": [s_(s) for s in data["bottom_line"]], "items": [], "also": []}
    for it in data["items"]:
        out["items"].append({"candidate": it["candidate"], "title": strip_em_dashes(" ".join(it["title"].split())),
                             **{f: [s_(s) for s in it.get(f) or []] for f in FIELDS},
                             "open": s_(it["open"]) if it.get("open") else None,
                             "visual": sources[it["visual"]] if it.get("visual") in sources else None})
    out["also"] = [{"candidate": s.get("candidate"), **s_(s)} for s in data.get("also") or []]
    return out


def thread_of(c, recalled, mem):
    """A new item's thread: its best confirmed match's, else its storyline's items', else None (a new thread)."""
    got = recalled.get(c["id"]) or []
    if got:
        return max(got, key=lambda x: x[1])[0]["thread"]
    same = [it for it in mem if c["storyline"] and it.get("storyline") == c["storyline"]]
    return same[-1]["thread"] if same else None


def update_memory(brief, cands, recalled, mem, sources, day):
    by_id = {c["id"]: c for c in cands}
    new = []
    for n, it in enumerate(brief["items"], 1):
        c = by_id[it["candidate"]]
        cited = dict.fromkeys(x for f in FIELDS for s in it[f] for x in s["sources"] if sources[x]["kind"] == "new")
        iid = f"{day}#{n}"
        new.append({"id": iid, "date": day, "thread": thread_of(c, recalled, mem) or iid,
                    "storyline": c["storyline"], "event": c["event"], "title": it["title"],
                    "bottom_line": " ".join(s["text"] for s in it["bottom_line"]),
                    "countries": sorted(set(c["countries"]) | set(c["named"])),
                    "headlines": [{k: sources[x][k] for k in ("id", "title", "title_en", "url", "outlet", "country", "date")}
                                  | {"source_name": sources[x]["outlet"], "source_country_raw": sources[x]["country"],
                                     "published_at": sources[x]["date"] + "T00:00:00Z", "lang": None}
                                  for x in cited]})
    BRIEFS.mkdir(exist_ok=True)
    keep = [x for x in read_memory() if x["date"] != day]  # a rerun of a day replaces that day's items
    if VECTORS.exists():  # and their vectors, whose ids ("day#n") the new items reuse
        z = np.load(VECTORS)
        ok = np.array([not str(i).startswith(f"{day}#") for i in z["ids"]], dtype=bool)
        np.savez_compressed(VECTORS, ids=z["ids"][ok], vecs=z["vecs"][ok])
    MEMORY.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in keep + new), encoding="utf-8")
    save_vectors(keep + new)
    return new


def run(now, folder, budget, dry):
    meter = Meter(budget)
    records = {r["id"]: r for r in read_archive(now, 3, ARCHIVE)}
    scores = {s["id"]: s for s in read_archive(now, 3, SCORES)}
    cands = load_candidates(now, records, scores, read_tags(now, 3), read_pairtags(now, 3))
    if not cands:
        print("brief: no candidates (has stories.py run with scores?)")
        return
    english = stories.read_english(now)
    heads = [(m["id"], m["title"], m.get("lang")) for c in cands for m in pick_new(c["new"], scores)]
    if not dry:
        english = stories.translate(now, english, heads, meter)
    for c in cands:
        for m in c["new"] + c["earlier"]:
            if m.get("lang") != "en" and m["id"] in english:
                m["title_en"] = english[m["id"]]
    mem = [it for it in read_memory() if it["date"] < now.date().isoformat()]  # a rerun never recalls its own day
    recalled = remember(cands, mem, now, meter) if not dry else {c["id"]: [] for c in cands}
    countries = {x for c in cands for x in c["named"] + c["countries"]}
    user, sources = build(now, cands, recalled, context_lines(now, folder, countries), scores)
    system = (ROOT / "prompts" / f"{PROMPT}.txt").read_text(encoding="utf-8")
    day = now.date().isoformat()
    if dry:
        {i: summarize.numbers(source_text(sources, i)) for i in sources}  # every source readable by the checks
        path = ROOT / "exports" / f"brief_input_{day}.txt"
        path.parent.mkdir(exist_ok=True)
        path.write_text(user, encoding="utf-8")
        print(f"brief: {len(cands)} candidates, {len(sources)} lines, {words(user)} words; input in {path}")
        return
    data, history = write_brief(system, user, sources, {c["id"] for c in cands}, meter)
    status = {"date": day, "run_at": iso(datetime.now(timezone.utc)), "model": WRITER, "prompt": PROMPT,
              "candidates": len(cands), "answers": len(history)}
    if data is None:
        print(f"brief: no brief, {ROUNDS} answers failed the checks: {history[-1][:5]}")
        log(status | {"published": False, "cost": round(meter.spent, 6)})
        return
    bad = unsupported(data, sources, meter)
    if bad is None:
        print("brief: no brief, the checker's answer was unusable twice")
        log(status | {"published": False, "cost": round(meter.spent, 6)})
        return
    data, dropped = prune(data, bad)
    if not data["bottom_line"] or not data["items"]:
        print(f"brief: no brief, too much was unsupported ({len(dropped)} dropped)")
        log(status | {"published": False, "cost": round(meter.spent, 6)})
        return
    brief = tidy(data, sources)
    used = {x for _, _, s in sentences(brief) for x in s["sources"]}
    by_id = {c["id"]: c for c in cands}
    for it in brief["items"] + brief["also"]:
        c = by_id.get(it["candidate"]) or {}
        it["storyline"], it["event"] = c.get("storyline"), c.get("event")
    out = {"date": day, "made_at": iso(datetime.now(timezone.utc)), "window_hours": HOURS,
           "model": WRITER, "prompt": PROMPT, "checker": HAIKU, "check_prompt": CHECK_PROMPT, **brief,
           "sources": {x: {k: v for k, v in sources[x].items() if k != "line"}
                       for x in sorted(used, key=lambda x: (x[0], int(x[1:])))},
           "run": {"candidates": [{k: c[k] for k in ("id", "name", "storyline", "event", "rank", "trend", "outlets",
                                                       "countries", "named", "followed")} | {"new": len(c["new"])}
                                  for c in cands],
                   "recalled": {cid: [{"id": it["id"], "similarity": round(s, 3), "how": how} for it, s, how in got]
                                for cid, got in recalled.items() if got},
                   "answers": history, "dropped": dropped, "cost_usd": round(meter.spent, 4)}}
    path = BRIEFS / f"{now:%Y}" / f"{now:%m}" / f"{day}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    new = update_memory(brief, cands, recalled, mem, sources, day)
    (SITE / "brief.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    log(status | {"published": True, "items": len(brief["items"]), "also": len(brief["also"]),
                  "dropped": len(dropped), "memory_items": len(new), "cost": round(meter.spent, 6)})
    print(f"brief: {len(brief['items'])} items, {len(brief['also'])} also, {len(dropped)} sentences dropped, "
          f"{len(new)} memory items, ${meter.spent:.4f}; {path}")


def log(line):
    BRIEFS.mkdir(exist_ok=True)
    with COSTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


# ------------------------------------------------------------------------------------------------ recall test

def test_recall(confirm_too=False):
    """Recall and wrong items per query story on the gold set (calibration/memory_gold.csv: stories from the archive,
    memory items over 30 days older than their queries, and distractors that share a country), over a range of
    thresholds, with and without the name bonus. With `confirm_too`, Haiku's confirmation (memory_check_v1) is run on
    what the chosen setting finds, for the figures after it (a few cents' worth at most). Written to
    calibration/memory_recall_<today>.md."""
    rows = list(csv.DictReader(GOLD.open(encoding="utf-8")))
    items, queries, story_names = {}, defaultdict(list), {}
    for r in rows:
        if r["role"] == "name":                      # as a storyline's name: the first text of a candidate's query
            story_names[r["story"]] = r["title"]
            continue
        if r["role"] == "query":
            queries[r["story"]].append(r["title"])
            continue
        it = items.setdefault(r["item"], {"id": r["item"], "story": r["story"], "date": r["date"], "title": r["title"],
                                          "thread": r["item"], "headlines": []})
        it["headlines"].append({"title": r["title"]})
    mem = list(items.values())
    for it in mem:
        it["headlines"] = it["headlines"][1:]        # the first is the title
    texts = [(n, t) for n, it in enumerate(mem) for t in item_texts(it)]
    rows_, rare = (np.array([n for n, _ in texts]), cluster.embed([t for _, t in texts])), item_names(mem)
    queries = {k: [story_names[k]] + ts for k, ts in queries.items()}
    qv = {k: cluster.embed(ts) for k, ts in queries.items()}

    def measure(t, bonus):
        rs, wrong, worst, got = [], [], (1.0, ""), {}
        for k, ts in queries.items():
            got[k] = recall(qv[k], ts, mem, rows_, rare, t=t, bonus=bonus)
            mine = [n for n, it in enumerate(mem) if it["story"] == k]
            r = sum(1 for n in mine if n in got[k]) / len(mine)
            rs.append(r)
            wrong.append(sum(1 for n in got[k] if mem[n]["story"] != k))
            worst = min(worst, (r, k))
        return sum(rs) / len(rs), worst, sum(wrong) / len(wrong), got

    lines = ["# Memory recall test", "", f"{date.today().isoformat()}: {len(queries)} stories, "
             f"{sum(1 for it in mem if it['story'] != '-')} memory items, {sum(1 for it in mem if it['story'] == '-')} "
             f"distractor items. Recall: the share of a story's items found; wrong: items of another story or a "
             f"distractor among those found, per story; at most {RECALL_K} items, {PER_WEEK} a week. Before Haiku's "
             f"confirmation, which is there to drop the wrong ones.", "",
             "| threshold | name bonus | recall | worst story | wrong per story |", "|---|---|---|---|---|"]
    for t in [x / 100 for x in range(35, 71, 5)]:
        for bonus in (0.0, NAME_BONUS):
            r, worst, w, _ = measure(t, bonus)
            lines.append(f"| {t:.2f} | {bonus:.2f} | {r:.2f} | {worst[1]} {worst[0]:.2f} | {w:.1f} |")
    r, worst, w, got = measure(RECALL_T, NAME_BONUS)
    lines += ["", f"In use: threshold {RECALL_T:.2f}, name bonus {NAME_BONUS:.2f}: recall {r:.2f} (worst {worst[1]} "
                  f"{worst[0]:.2f}), {w:.1f} wrong per story, before confirmation."]
    if confirm_too:
        meter = Meter(0.10)
        cases = [({"name": queries[k][0], "new": [{"title": x} for x in queries[k][1:]]}, mem[n], k)
                 for k in queries for n in got[k]]
        verdicts = confirm([(c, it) for c, it, _ in cases], meter)
        kept = defaultdict(set)
        for (c, it, k), v in zip(cases, verdicts):
            if v is True:
                kept[k].add(it["id"])
        rs, wrong, missed = [], [], []
        for k in queries:
            mine = {it["id"] for it in mem if it["story"] == k}
            rs.append(len(mine & kept[k]) / len(mine))
            wrong.append(len(kept[k] - mine))
            missed += [f"{k}: {it['date']} {it['title'][:80]}" for it in mem if it["id"] in {mem[n]["id"] for n in got[k]}
                       and it["story"] == k and it["id"] not in kept[k]]
        lines += [f"After Haiku's confirmation ({len(cases)} cases, ${meter.spent:.4f}): recall {sum(rs) / len(rs):.2f}, "
                  f"{sum(wrong) / len(wrong):.1f} wrong per story."]
        lines += ["", "Found but not confirmed:"] + [f"- {m}" for m in missed] if missed else []
    path = ROOT / "calibration" / f"memory_recall_{date.today().isoformat()}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--at", help="as if it were this UTC time, e.g. 2026-12-18T06:00")
    ap.add_argument("--context", default=str(ROOT.parent / "eurolens" / "public"),
                    help="the eurolens repo's public/ folder, for its calendar")
    ap.add_argument("--budget", type=float, default=1.00, help="USD cap for this run")
    ap.add_argument("--dry-run", action="store_true", help="write the writer's input to exports/ and stop")
    ap.add_argument("--test-recall", action="store_true", help="the memory recall test (no AI)")
    ap.add_argument("--confirm", action="store_true", help="with --test-recall: also run Haiku's confirmation")
    a = ap.parse_args()
    if a.test_recall:
        return test_recall(a.confirm)
    now = datetime.fromisoformat(a.at).replace(tzinfo=timezone.utc) if a.at else datetime.now(timezone.utc)
    run(now, a.context, a.budget, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
