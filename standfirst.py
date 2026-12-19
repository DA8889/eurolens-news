"""Standfirsts for the News page's lines (owner 2026-12-19): one sentence or two short ones, about 25 words, under a
storyline's or a single event's title, saying what happened and the one fact that matters most, written only from
the line's own headlines and the outlets' RSS excerpts.

stories.py calls update() each run, after the summaries, for the lines the site lists: every developing storyline,
every shown event that stands alone in events.json, and the AI tab's events (site/ai.json).

AI only phrases (Haiku), and every standfirst is checked, as the summaries are (summarize.py):
  - the writer (prompts/standfirst_v2.txt) gets the line's title and up to LINES numbered source lines and cites
    the lines it used;
  - check() refuses one with no valid citation, a number in none of its lines, a judging word, a relative date,
    a mention of its lines or of what they leave out (META), or more than MAX_WORDS words, and the writer is asked
    again with the problems, up to TRIES times in all;
  - a second call (prompts/summary_check_v1.txt) drops one its lines do not support.
A line with no standfirst shows its headline. A standfirst is written once per line and lead event and kept until
the line's lead event or the prompt changes, or until a tightened rule refuses it (text_problems). Costs go to scores/costs.jsonl ("standfirsts"), under score.py's daily budget.

Outputs:
    stories/standfirsts/YYYY-MM.jsonl   every standfirst written, with its source lines and any problems
                                        (committed; the newest line per key counts)
"""
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import summarize
from collect import ARCHIVE, ROOT, iso, read_archive
from score import COSTS, DAILY_BUDGET, MODEL, WORKERS, InsufficientCredits, Meter, spent_today, strip_em_dashes, title_key

PROMPT = "standfirst_v2"   # v2 (owner 2026-12-19): 25 words, no talk of its lines
CHECK_PROMPT = summarize.CHECK_PROMPT
LINES = 12             # source lines a line's standfirst is written from
LEAD_LINES = 8         # of them, at most this many from the lead event
TARGET_WORDS = 25      # what the prompt asks for
MAX_WORDS = 30         # what check() allows: the writer runs a little over its target
TRIES = 3              # writer calls per standfirst, the problems listed after the first
RUN_BUDGET = 0.05      # USD per run; a first fill about $0.04, then about $0.01 a run
DAYS = 8               # archive days read: a developing storyline (7 days) may lead with an older event
STANDFIRSTS = ROOT / "stories" / "standfirsts"
JUDGING = re.compile(r"\b(landmark|historic|crucial|major|significant|dramatic|shock(ing)?|unprecedented|sweeping|"
                     r"controversial|slams?|slammed|blasts?|blasted)\b", re.I)
META = re.compile(r"\b(the|these|those|its|both|other) (lines?|headlines?|excerpts?)\b|\bno (further )?details?\b|"
                  r"\b(do|does|did) not (yet )?(say|give|specify|mention|report)\b|\bonly one (source|report|outlet)\b|"
                  r"\b(give|gives|gave|giving) no\b|\bwithout (giving|saying|naming)\b|\bdetails are\b", re.I)
RELATIVE = re.compile(r"\b(today|yesterday|tomorrow|tonight|this (week|morning|afternoon|evening|weekend))\b", re.I)


def lead_event(story):
    """A storyline's lead: its best current event, else its newest (as the app's newsModel.leadEvent)."""
    current = [e for e in story["events"] if e.get("current")]
    return max(current, key=lambda e: e["rank"]) if current else story["events"][0]


def pick(member_lists, records):
    """Up to LINES source records from lists of headline ids, the first list first (at most LEAD_LINES from it):
    those with an excerpt first, then the newest, an exact duplicate title once."""
    seen, out = set(), []
    for k, ids in enumerate(member_lists):
        mine = sorted((records[m] for m in ids if m in records),
                      key=lambda r: (summarize.excerpt(r) is not None, summarize.when(r)), reverse=True)
        cap = LEAD_LINES if k == 0 else LINES
        n = 0
        for r in mine:
            t = title_key(r["title"])
            if t not in seen and n < cap and len(out) < LINES:
                seen.add(t)
                out.append(r)
                n += 1
    return out


def check(data, lines):
    """Writer output -> ({"text", "sources"} or None, problems). Sources are line numbers, from 1.

    >>> lines = ["17 Dec 2026 | ORF (AT) | ECB raises rates to 2.75%", "17 Dec 2026 | BBC (GB) | Lagarde warns"]
    >>> check({"text": "The ECB raised its rate to 2.75% on 17 December — Lagarde warned.", "sources": [1, 2]}, lines)
    ({'text': 'The ECB raised its rate to 2.75% on 17 December, Lagarde warned.', 'sources': [1, 2]}, [])
    >>> check({"text": "A major rise to 3% is expected this week.", "sources": [1, 7]}, lines)[1]
    ['a number not in its lines', 'a judging word: major', 'a relative date: this week']
    >>> check({"text": "Rates rose.", "sources": []}, lines)[1]
    ['no valid line cited']
    >>> check({"text": "Lagarde warned. The lines give no further details.", "sources": [2]}, lines)[1]
    ['talks about its lines or what they leave out: The lines; say only what they report']
    """
    if not isinstance(data, dict) or not isinstance(data.get("text"), str) or not data["text"].strip():
        return None, ["no standfirst in the answer"]
    text = strip_em_dashes(" ".join(data["text"].split()))
    src = sorted({n for n in data.get("sources") or [] if isinstance(n, int) and 1 <= n <= len(lines)})
    problems = []
    if not src:
        problems.append("no valid line cited")
    elif not summarize.numbers(text) <= set().union(*(summarize.numbers(lines[n - 1]) for n in src)):
        problems.append("a number not in its lines")
    return ({"text": text, "sources": src}, problems + text_problems(text))


def text_problems(text):
    """The rules a standfirst's own words must keep, whatever its lines: also how update() finds stored ones that a
    tightened rule now refuses.

    >>> text_problems("Only one source is given, and it gives no figures.")
    ['talks about its lines or what they leave out: Only one source; say only what they report']
    """
    problems = []
    if len(text.split()) > MAX_WORDS:
        problems.append(f"{len(text.split())} words: cut it to {TARGET_WORDS} or fewer, keeping the one fact that "
                        "matters most")
    if m := META.search(text):
        problems.append(f"talks about its lines or what they leave out: {m.group(0)}; say only what they report")
    if m := JUDGING.search(text):
        problems.append(f"a judging word: {m.group(0)}")
    if m := RELATIVE.search(text):
        problems.append(f"a relative date: {m.group(0)}")
    return problems


def write(line, records, meter, now):
    """Write and check one line's standfirst; returns the record stored for it. `line` is {"key", "title", "ids"}."""
    rs = pick(line["ids"], records)
    lines = [summarize.source_line(r) for r in rs]
    system = (ROOT / "prompts" / f"{PROMPT}.txt").read_text(encoding="utf-8")
    user = f"TITLE: {line['title']}\n\n{summarize.numbered(lines)}"
    got, problems = None, ["no source lines"] if not lines else []
    if lines:
        for attempt in range(TRIES):
            ask = user if attempt == 0 else (f"{user}\n\nYour last answer was {json.dumps(got, ensure_ascii=False)}, "
                                             f"which breaks these rules: {'; '.join(problems)}. Write it again.")
            data = summarize.ask(system, ask, 300, meter, lambda d: d if isinstance(d, dict) else None)
            got, problems = check(data, lines)
            if got and not problems:
                break
    if got and not problems:
        bad = summarize.unsupported([[got]], lines, meter)
        if bad is None:
            problems = ["checker answer unusable"]
        elif bad:
            problems = [f"not supported: {why}" for why in bad.values()]
    return {"key": line["key"], "at": iso(now), "model": MODEL, "prompt": PROMPT, "check": CHECK_PROMPT,
            "lines": [r["id"] for r in rs], "text": got["text"] if got and not problems else None,
            "sources": [rs[k - 1]["id"] for k in got["sources"]] if got and not problems else [],
            **({"problems": problems, "draft": got["text"] if got else None} if problems else {})}


def load_latest(now):
    """{key: its newest stored standfirst}, from last month's file and this month's."""
    out = {}
    for d in (now.replace(day=1) - timedelta(days=1), now):
        path = STANDFIRSTS / f"{d:%Y-%m}.jsonl"
        if path.exists():
            with path.open(encoding="utf-8") as f:
                out.update((s["key"], s) for s in map(json.loads, filter(str.strip, f)))
    return out


def story_line(s, name):
    """A storyline as a line: keyed by it and its lead event, its lead event's headlines first."""
    lead = lead_event(s)
    rest = [m for e in s["events"] if e is not lead and e.get("current") for m in e["member_ids"]]
    return {"key": f"{s['id']}:{lead['id']}", "title": name, "ids": [lead["member_ids"], rest]}


def event_line(e, title):
    return {"key": f"{e['id']}:{e['id']}", "title": title, "ids": [[m["id"] for m in e["members"]]]}


def update(now, lines):
    """Write the standfirsts not yet written for `lines` ({"key", "title", "ids"}, best first), store them, and
    return {key: text or None}."""
    latest = load_latest(now)
    todo = [ln for ln in lines if (got := latest.get(ln["key"], {})).get("prompt") != PROMPT
            or (got["text"] and text_problems(got["text"]))]
    records = {r["id"]: r for r in read_archive(now, DAYS, ARCHIVE)}
    budget = min(RUN_BUDGET, DAILY_BUDGET - spent_today(now.strftime("%Y-%m-%d")))
    meter = Meter(max(budget, 0) if os.environ.get("OPENROUTER_API_KEY") else 0)   # no key: stored ones only

    def one(ln):
        if meter.exhausted():
            return None
        try:
            return write(ln, records, meter, now)
        except (InsufficientCredits, RuntimeError) as e:
            print(f"standfirsts: {ln['key']} failed ({e})", file=sys.stderr)
            return None

    with ThreadPoolExecutor(WORKERS) as pool:
        written = [w for w in pool.map(one, todo if not meter.exhausted() else []) if w]
    if written:
        STANDFIRSTS.mkdir(parents=True, exist_ok=True)
        with (STANDFIRSTS / f"{now:%Y-%m}.jsonl").open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(w, ensure_ascii=False) + "\n" for w in written)
        latest.update((w["key"], w) for w in written)
    if meter.calls:
        with COSTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"date": now.strftime("%Y-%m-%d"), "run_at": iso(now), "job": "standfirsts",
                                "cost": round(meter.spent, 6), "calls": meter.calls}) + "\n")
    print(f"standfirsts: {len(written)} written ({sum(1 for w in written if w['text'])} kept) of {len(todo)} due, "
          f"{len(lines) - len(todo)} kept from earlier runs, ${meter.spent:.4f} for {meter.calls} calls")
    return {ln["key"]: (latest.get(ln["key"]) or {}).get("text") for ln in lines}
