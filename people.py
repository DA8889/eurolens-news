"""People named in the News page's events (owner 2026-12-19), for its search: who each event's headlines name, in
one English spelling, written only from the event's own headlines and the outlets' RSS excerpts.

stories.py calls update() each run, after the standfirsts, for the events the site lists: every event in events.json
and ai.json, and every event of a developing storyline; then index() for site/people.json.

AI only lists and spells (Haiku), and every name is checked by code:
  - the writer (prompts/people_v1.txt) gets the event's English title and up to LINES numbered source lines, and
    answers each person's name in English, the name as a cited line writes it ("as") and the lines that name them;
  - check() keeps a person only if "as" is in one of the lines cited, case and accents ignored, and is spelt like
    the name (alike(): another script, or a word of each alike, so a role such as "Nvidia's chief" never becomes a
    name); the others are dropped and stored with the record. There is no retry.
An event is tagged once, and again only when it has REDO times the headlines it was tagged with or the prompt
changes. A stored record is found by the headlines it shares with the event, since event ids change as the window
slides. A name keeps only the words its line writes (trim(): "Viktor Putin" from a line that writes "Putin" is
"Putin"), unless the line is in another script; index() then joins it to the only longer name ending in it. A name
not in Latin letters, or a country's (PLACES: Haiku now and then lists "Ukraine"), is left out (name()). Costs go to scores/costs.jsonl ("people"), under score.py's daily budget.

Outputs:
    stories/people/YYYY-MM.jsonl   every tagging, with its headlines, source lines, people and dropped names
                                   (committed; a record counts while it shares the most headlines with an event)
    site/people.json               written by stories.py from index(): {"updated", "days", "people": [{"name",
                                   "storylines", "events"}]}, each person's developing storylines (stories.json)
                                   and the events.json and ai.json events naming them outside those, most lines first
"""
import json
import os
import sys
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from difflib import SequenceMatcher

import summarize
from collect import ARCHIVE, ROOT, iso, read_archive
from country_codes import NAMES
from score import COSTS, DAILY_BUDGET, MODEL, WORKERS, InsufficientCredits, Meter, spent_today, title_key

PROMPT = "people_v1"
LINES = 12             # source lines an event's people are read from
MAX_PEOPLE = 6
REDO = 2               # an event is tagged again once it has this many times the headlines it was tagged with
RUN_BUDGET = 0.10      # USD per run; the first fill about $0.09 in batch, then about $0.01 a run
DAYS = 8               # archive days read: a developing storyline (7 days) holds older events
PEOPLE = ROOT / "stories" / "people"
# Countries the writer sometimes lists as people: EuroLens's 28 and those most in Europe's news
PLACES = {n.casefold() for n in NAMES.values()} | set(
    "ukraine russia belarus moldova serbia turkey türkiye georgia armenia azerbaijan albania kosovo montenegro bosnia "
    "norway switzerland iceland america china japan india iran israel gaza palestine syria lebanon egypt qatar cuba "
    "venezuela brazil canada mexico taiwan korea europe".split()) | {"united states", "united kingdom", "saudi arabia",
                                                                      "north macedonia", "north korea", "south korea"}


def fold(text):
    """Lower case, accents dropped, spaces collapsed: how names and lines are compared.

    >>> fold("  Viktor   ORBÁN ")
    'viktor orban'
    """
    s = unicodedata.normalize("NFD", text)
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).casefold().split())


def pick(ids, records):
    """Up to LINES of an event's headlines: those with an excerpt first, then the newest, an exact duplicate once."""
    seen, out = set(), []
    for r in sorted((records[m] for m in ids if m in records),
                    key=lambda r: (summarize.excerpt(r) is not None, summarize.when(r)), reverse=True):
        if title_key(r["title"]) not in seen and len(out) < LINES:
            seen.add(title_key(r["title"]))
            out.append(r)
    return out


def alike(name, written):
    """Whether a line's spelling of a name can be the name: in another script (transliterated), or with a word of
    each alike ("Selenskyj" is "Zelensky"); a role ("Nvidias vd") is not a name.

    >>> alike("Volodymyr Zelensky", "Selenskyj"), alike("Jensen Huang", "Nvidias vd"), alike("Lutnick", "Λάτνικ")
    (True, False, True)
    >>> alike("Xi Jinping", "Xi"), alike("Nicușor Dan", "Nicuşor Dan")
    (True, True)
    """
    return not latin(written) or bool(trim(name, written))


def latin(text):
    return not any(c.isalpha() and ord(c) >= 0x250 for c in fold(text))


def trim(name, written):
    """The name's words its line writes, spelt alike; the whole name when the line is in another script, where the
    English spelling is a transliteration.

    >>> trim("Viktor Putin", "Putin"), trim("Howard Lutnick", "Lutnick"), trim("Ursula von der Leyen", "Ursula von der Leyen")
    ('Putin', 'Lutnick', 'Ursula von der Leyen')
    >>> trim("Volodymyr Zelensky", "Zelenskis"), trim("Nikos Dendias", "Νίκου Δένδια")
    ('Zelensky', 'Nikos Dendias')
    """
    if not latin(written):
        return name
    ws = fold(written).split()
    return " ".join(w for w in name.split() if any(SequenceMatcher(None, fold(w), b).ratio() >= 0.6 for b in ws))


def name(p):
    """A stored person's name as people.json lists it, or None: trimmed to its line, Latin letters, not a country.

    >>> name({"name": "Viktor Putin", "as": "Putin"}), name({"name": "Ukraine", "as": "Ucraina"}), name({"name": "Λάτνικ", "as": "Λάτνικ"})
    ('Putin', None, None)
    """
    n = trim(p["name"], p["as"])
    return n if n and latin(n) and fold(n) not in PLACES else None


def usable(data):
    return data if isinstance(data, dict) and isinstance(data.get("people"), list) else None


def check(data, lines):
    """Writer output -> (people kept, people dropped). Sources are line numbers, from 1; a person named twice once.

    >>> lines = ["18 Dec 2026 | Spiegel (DE) | Lutnick unter Druck", "18 Dec 2026 | ERT (EL) | Ο Λάτνικ στο Κογκρέσο"]
    >>> kept, dropped = check({"people": [{"name": "Lutnick", "as": "Λάτνικ", "sources": [2]},
    ...                                   {"name": "Lutnick", "as": "Lutnick", "sources": [1]},
    ...                                   {"name": "Jensen Huang", "as": "Huang", "sources": [1, 9]},
    ...                                   {"name": "Jensen Huang", "as": "unter Druck", "sources": [1]}, "x"]}, lines)
    >>> kept
    [{'name': 'Lutnick', 'as': 'Λάτνικ', 'sources': [2]}]
    >>> dropped
    [{'name': 'Jensen Huang', 'as': 'Huang', 'sources': [1], 'why': 'not in the lines cited'}, {'name': 'Jensen Huang', 'as': 'unter Druck', 'sources': [1], 'why': 'not spelt like the name'}]
    """
    kept, dropped, seen = [], [], set()
    for p in data["people"]:
        if not isinstance(p, dict) or not all(isinstance(p.get(k), str) and p[k].strip() for k in ("name", "as")):
            continue
        name, written = " ".join(p["name"].split()), " ".join(p["as"].split())
        src = sorted({n for n in p.get("sources") or [] if isinstance(n, int) and 1 <= n <= len(lines)})
        if not any(fold(written) in fold(lines[n - 1]) for n in src):
            dropped.append({"name": name, "as": written, "sources": src, "why": "not in the lines cited"})
        elif not alike(name, written):
            dropped.append({"name": name, "as": written, "sources": src, "why": "not spelt like the name"})
        elif fold(name) not in seen:
            seen.add(fold(name))
            kept.append({"name": name, "as": written, "sources": src})
    return kept[:MAX_PEOPLE], dropped


def write(unit, records, meter, now):
    """Tag one event; the record stored for it, or None if the writer's answer was unusable twice (asked again next
    run). `unit` is {"key", "title", "ids"}."""
    rs = pick(unit["ids"], records)
    lines = [summarize.source_line(r) for r in rs]
    kept, dropped = [], []
    if lines:
        system = (ROOT / "prompts" / f"{PROMPT}.txt").read_text(encoding="utf-8")
        data = summarize.ask(system, f"TITLE: {unit['title']}\n\n{summarize.numbered(lines)}", 300, meter, usable)
        if data is None:
            return None
        kept, dropped = check(data, lines)
    cite = lambda p: {**p, "sources": [rs[n - 1]["id"] for n in p["sources"]]}
    return {"key": unit["key"], "at": iso(now), "model": MODEL, "prompt": PROMPT, "members": sorted(unit["ids"]),
            "lines": [r["id"] for r in rs], "people": [cite(p) for p in kept],
            **({"dropped": [cite(p) for p in dropped]} if dropped else {})}


def load(now):
    """Stored records, oldest first, from last month's file and this month's."""
    out = []
    for d in (now.replace(day=1) - timedelta(days=1), now):
        path = PEOPLE / f"{d:%Y-%m}.jsonl"
        if path.exists():
            with path.open(encoding="utf-8") as f:
                out += [json.loads(line) for line in f if line.strip()]
    return out


def best(ids, by_member):
    """The index of the stored record sharing most headlines with an event (the newer on a tie), or None.

    >>> best(["a", "b"], {"a": [0, 1], "b": [1], "c": [2]}), best(["z"], {"a": [0]})
    (1, None)
    """
    shared = Counter(i for m in ids for i in by_member.get(m, ()))
    return max(shared, key=lambda i: (shared[i], i), default=None)


def update(now, units):
    """Tag the events in `units` ({"key", "title", "ids"}) that have no current record, store them, and return
    {key: [names]} for every unit with one. The largest events go first; one that shares headlines with an event
    tagged in this run waits for that record."""
    stored = load(now)
    by_member = defaultdict(list)

    def remember(i, rec):
        for m in rec["members"]:
            by_member[m].append(i)

    for i, rec in enumerate(stored):
        remember(i, rec)

    def current(u):
        i = best(u["ids"], by_member)
        rec = stored[i] if i is not None else None
        return rec if rec and rec["prompt"] == PROMPT and len(u["ids"]) < REDO * len(rec["members"]) else None

    todo, claimed = [], set()
    for u in sorted(units, key=lambda u: -len(u["ids"])):
        if current(u) is None and not claimed & set(u["ids"]):
            todo.append(u)
            claimed |= set(u["ids"])
    records = {r["id"]: r for r in read_archive(now, DAYS, ARCHIVE)}
    budget = min(RUN_BUDGET, DAILY_BUDGET - spent_today(now.strftime("%Y-%m-%d")))
    meter = Meter(max(budget, 0) if os.environ.get("OPENROUTER_API_KEY") else 0)   # no key: stored ones only

    def one(u):
        if meter.exhausted():
            return None
        try:
            return write(u, records, meter, now)
        except (InsufficientCredits, RuntimeError) as e:
            print(f"people: {u['key']} failed ({e})", file=sys.stderr)
            return None

    with ThreadPoolExecutor(WORKERS) as pool:
        written = [w for w in pool.map(one, todo if not meter.exhausted() else []) if w]
    if written:
        PEOPLE.mkdir(parents=True, exist_ok=True)
        with (PEOPLE / f"{now:%Y-%m}.jsonl").open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(w, ensure_ascii=False) + "\n" for w in written)
        for w in written:
            stored.append(w)
            remember(len(stored) - 1, w)
    if meter.calls:
        with COSTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"date": now.strftime("%Y-%m-%d"), "run_at": iso(now), "job": "people",
                                "cost": round(meter.spent, 6), "calls": meter.calls}) + "\n")
    print(f"people: {len(written)} events tagged of {len(todo)} due, {sum(len(w['people']) for w in written)} names "
          f"kept, {sum(len(w.get('dropped', [])) for w in written)} dropped, ${meter.spent:.4f} for {meter.calls} calls")
    return {u["key"]: [n for p in rec["people"] if (n := name(p))] for u in units if (rec := current(u))}


def index(found):
    """[(name, "storylines" | "events", id)] -> people.json's list. Names that fold alike are one person, written as
    most often; a one-word name joins the only longer name ending in it; most lines first.

    >>> for p in index([("Howard Lutnick", "events", "e1"), ("Lutnick", "storylines", "s1"), ("Lutnick", "events", "e1"),
    ...                 ("Huang", "events", "e2"), ("Jensen Huang", "events", "e2"), ("Alice Huang", "events", "e3")]):
    ...     print(p)
    {'name': 'Howard Lutnick', 'storylines': ['s1'], 'events': ['e1']}
    {'name': 'Alice Huang', 'storylines': [], 'events': ['e3']}
    {'name': 'Huang', 'storylines': [], 'events': ['e2']}
    {'name': 'Jensen Huang', 'storylines': [], 'events': ['e2']}
    """
    spelt = defaultdict(Counter)
    for name, _, _ in found:
        spelt[fold(name)][name] += 1
    longer = defaultdict(set)
    for k in spelt:
        if " " in k:
            longer[k.split()[-1]].add(k)
    one = lambda k: next(iter(longer[k])) if " " not in k and len(longer[k]) == 1 else k
    lines = defaultdict(lambda: {"storylines": set(), "events": set()})
    for name, kind, i in found:
        lines[one(fold(name))][kind].add(i)
    out = [{"name": spelt[k].most_common(1)[0][0], "storylines": sorted(v["storylines"]), "events": sorted(v["events"])}
           for k, v in lines.items()]
    return sorted(out, key=lambda p: (-(len(p["storylines"]) + len(p["events"])), p["name"]))
