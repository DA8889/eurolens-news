"""Batch mode for the news AI steps: with NEWS_BATCH=1, every score.chat() call goes into an OpenRouter
batch at half the price. For bulk runs by hand and the daily brief (owner 2026-12-18); collect.yml's
every-30-minute steps never set it and stay live.

    NEWS_BATCH=1 NEWS_BATCH_BUDGET=1.50 python score.py --days 2

How: chat() hands its request to the collector and waits. When no new request has come for QUIET
seconds (a step's thread pool has queued its whole fan-out: score.WORKERS is raised in batch mode),
the collector sends what is waiting as batches of at most SIZE requests, polls them, and gives each
caller back (content, finish_reason, usage) as a live call would, usage["cost"] at the batch price.
Callers parse, retry and meter as they do live. A batch takes minutes to an hour, so a step with
dependent calls (a retry, a checker after a writer) waits one batch per round.

Never paying twice: a request's custom_id is a hash of its model, its body and how many times this
process asked that same body before (pairs.py asks each chunk twice on purpose; summarize.ask asks
again after an unusable answer). Every answer is kept in .batch/<script>-results.jsonl, and a batch's
id is written to .batch/<script>-state.json before it is polled. Rerunning the same command after a crash polls the
open batches and takes answered requests from the file; only requests never sent are sent.

Spending: before each send, the requests are estimated (characters / 3.5 as input tokens, max_tokens
as output, at the batch price) and sent only while the run's estimates stay within NEWS_BATCH_BUDGET
(USD, default 1.00). A request over it gets no answer, which callers treat as unanswered (retried on a
later run, never filled in). The scripts' own --budget meters count actual costs afterwards.

Transport: OpenRouter's batch API, as in eurolens/scripts/or_batch.py (see its notes: the submit
body's key order, the id saved before polling, per-request failures inside a completed batch, the
404 right after submitting).
"""
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parent
DIR = ROOT / ".batch"
# One state and results file per script, so two bulk runs side by side (tag.py and pairs.py) never overwrite
# each other's batch ids
NAME = Path(sys.argv[0]).stem or "batch"
RESULTS = DIR / f"{NAME}-results.jsonl"
STATE = DIR / f"{NAME}-state.json"
API_ROOT = "https://openrouter.ai/api/beta/batches"
TERMINAL = {"completed", "failed", "expired", "cancelled"}
RETRY_STATUS = {429, 500, 502, 503, 504}
QUIET = 3.0            # seconds without a new request before a send
SIZE = 100             # requests per batch, as the policy runs use
POLL = 30              # seconds between status checks
# Batch prices, USD a token (input, output): eurolens/scripts/or_cost.py's ":batch" rows, half the live price
PRICES = {"anthropic/claude-haiku-5.5": (0.05e-6, 0.25e-6),
          "anthropic/claude-sonnet-5.5": (1e-6, 5e-6)}


class BatchError(RuntimeError):
    pass


def enabled():
    return os.environ.get("NEWS_BATCH") == "1"


def custom_id(model, body, n=0):
    """The request's id: the same model, body and repeat number give the same id on every run.

    >>> custom_id("m", {"a": 1, "b": 2}) == custom_id("m", {"b": 2, "a": 1})
    True
    >>> custom_id("m", {"a": 1}) == custom_id("m", {"a": 1}, 1)
    False
    >>> len(custom_id("m", {}))
    32
    """
    key = json.dumps([model, body, n], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def estimate(model, body):
    """Upper estimate of a request's cost before it is sent: characters / 3.5 as input tokens, all of
    max_tokens as output.

    >>> round(estimate("anthropic/claude-haiku-5.5",
    ...                {"messages": [{"role": "user", "content": "x" * 350}], "max_tokens": 1000}), 8)
    0.000255
    """
    pin, pout = PRICES[model]
    return sum(len(m["content"]) for m in body["messages"]) / 3.5 * pin + body["max_tokens"] * pout


def cost_of(model, usage):
    """A request's cost from its tokens at the batch price.

    >>> round(cost_of("anthropic/claude-sonnet-5.5", {"prompt_tokens": 1000, "completion_tokens": 200}), 6)
    0.002
    """
    pin, pout = PRICES[model]
    return (usage.get("prompt_tokens") or 0) * pin + (usage.get("completion_tokens") or 0) * pout


# Transport, as eurolens/scripts/or_batch.py

def _request(method, url, data=None, max_retries=5, timeout=180):
    headers = {"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}", "Content-Type": "application/json"}
    last = None
    for attempt in range(max_retries):
        try:
            resp = requests.request(method, url, headers=headers, data=data, timeout=timeout)
        except requests.RequestException as exc:
            last = exc
            time.sleep(min(2 ** attempt, 30))
            continue
        if resp.status_code in RETRY_STATUS:
            last = BatchError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            time.sleep(min(int(resp.headers.get("Retry-After", 2 ** attempt)), 60))
            continue
        if resp.status_code >= 400:
            raise BatchError(f"HTTP {resp.status_code}: {resp.text[:600]}")
        return resp.json()
    raise BatchError(f"exhausted retries for {method} {url}: {last}")


def read_state():
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"batches": []}


def write_state(state):
    DIR.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def submit(model, payload):
    """Send one batch; its id is in STATE before this returns. `payload`: [{"custom_id", "body"}]."""
    body = json.dumps({"endpoint": "/v1/chat/completions", "model": f"{model}:batch", "requests": payload})
    batch_id = _request("POST", API_ROOT, data=body).get("id")
    if not batch_id:
        raise BatchError("no batch id in the response")
    state = read_state()
    state["batches"].append({"id": batch_id, "model": model, "submitted_at": time.time(),
                             "custom_ids": [p["custom_id"] for p in payload]})
    write_state(state)
    return batch_id


def poll(batch_id, grace=180):
    """Wait for a terminal status. A batch 404s for a short while after it is submitted; that is
    tolerated for `grace` seconds, never read as "gone, send again"."""
    started = time.time()
    while True:
        try:
            info = _request("GET", f"{API_ROOT}/{batch_id}")
        except BatchError as exc:
            if "404" in str(exc) and time.time() - started < grace:
                time.sleep(10)
                continue
            raise
        print(f"  batch {batch_id} [{time.time() - started:5.0f}s] {info.get('status')} "
              f"{info.get('request_counts')}", flush=True)
        if info.get("status") in TERMINAL:
            return info
        time.sleep(POLL)


def results(batch_id, info):
    """Every result of a terminal batch: the status's own list when complete, else every page."""
    inline = info.get("results") or []
    if inline and len(inline) >= (info.get("request_counts") or {}).get("total", 0):
        return inline
    items, cursor = [], None
    while True:
        page = _request("GET", f"{API_ROOT}/{batch_id}/results?limit=1000"
                        + (f"&cursor={quote(cursor)}" if cursor else ""))
        items += page.get("data") or []
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            return items


def answer_of(item):
    """A batch result -> (content, finish_reason, usage), or None if the request failed.

    >>> answer_of({"custom_id": "a", "response": {"status_code": 200, "body": {"choices": [
    ...     {"message": {"content": "{}"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 9}}}})
    ('{}', 'stop', {'prompt_tokens': 9})
    >>> answer_of({"custom_id": "a", "error": {"message": "x"}}) is None
    True
    """
    resp = item.get("response") or {}
    body = resp.get("body") if not item.get("error") and resp.get("status_code") == 200 else None
    if not body:
        return None
    choice = (body.get("choices") or [{}])[0]
    return (choice.get("message") or {}).get("content"), choice.get("finish_reason"), body.get("usage") or {}


class Collector:
    def __init__(self):
        self.lock = threading.Lock()
        self.answers = {}           # custom_id -> (content, finish_reason, usage), from RESULTS
        if RESULTS.exists():
            with RESULTS.open(encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        r = json.loads(line)
                        self.answers[r["custom_id"]] = (r["content"], r["finish_reason"], r["usage"])
        self.asked = {}             # (model, body) key -> times asked in this process
        self.waiting = {}           # custom_id -> {"model", "body", "event", "answer", "error"}
        self.last = 0.0
        self.committed = 0.0        # estimates of the requests sent by this process
        self.budget = float(os.environ.get("NEWS_BATCH_BUDGET", "1.00"))
        self.thread = None

    def ask(self, model, body):
        key = json.dumps([model, body], sort_keys=True, ensure_ascii=False)
        with self.lock:
            n = self.asked.get(key, 0)
            self.asked[key] = n + 1
            cid = custom_id(model, body, n)
            if cid in self.answers:
                return self.answers[cid]
            w = self.waiting.setdefault(cid, {"model": model, "body": body, "event": threading.Event(),
                                              "answer": None, "error": None})
            self.last = time.monotonic()
            if self.thread is None:
                self.thread = threading.Thread(target=self.loop, daemon=True)
                self.thread.start()
        w["event"].wait()
        if w["error"]:
            raise w["error"]
        return w["answer"]

    def loop(self):
        while True:
            time.sleep(0.5)
            with self.lock:
                if not self.waiting or time.monotonic() - self.last < QUIET:
                    continue
                todo, self.waiting = self.waiting, {}
            try:
                self.send(todo)
            except Exception as exc:          # the callers must not wait for ever
                print(f"batch: {exc}", flush=True)
                for w in todo.values():
                    w["error"] = exc
            for w in todo.values():
                w["event"].set()

    def send(self, todo):
        state = read_state()
        open_ids = {c: b["id"] for b in state["batches"] if not b.get("collected") for c in b["custom_ids"]}
        polls = {open_ids[c] for c in todo if c in open_ids}
        fresh = [c for c in todo if c not in open_ids]
        by_model = {}
        for c in fresh:
            est = estimate(todo[c]["model"], todo[c]["body"])
            if self.committed + est > self.budget:
                todo[c]["answer"] = (None, "budget", {})
                continue
            self.committed += est
            by_model.setdefault(todo[c]["model"], []).append(c)
        over = sum(1 for w in todo.values() if w["answer"])
        if over:
            print(f"batch: {over} requests over NEWS_BATCH_BUDGET ${self.budget:.2f}, left unanswered", flush=True)
        for model, ids in by_model.items():
            for i in range(0, len(ids), SIZE):
                chunk = ids[i:i + SIZE]
                bid = submit(model, [{"custom_id": c, "body": todo[c]["body"]} for c in chunk])
                print(f"batch: sent {len(chunk)} to {model}:batch as {bid} (estimate ${self.committed:.4f} "
                      f"so far)", flush=True)
                polls.add(bid)
        for bid in sorted(polls):
            self.collect(bid)
        for c, w in todo.items():
            if w["answer"] is None:
                w["answer"] = self.answers.get(c, (None, "error", {}))

    def collect(self, bid):
        info = poll(bid)
        state = read_state()
        entry = next(b for b in state["batches"] if b["id"] == bid)
        got, failed = [], 0
        for item in results(bid, info):
            a = answer_of(item)
            if a is None:
                failed += 1                  # not kept: a rerun asks again
                continue
            content, finish, usage = a
            usage = {**usage, "cost": cost_of(entry["model"], usage)}
            self.answers[item["custom_id"]] = (content, finish, usage)
            got.append({"custom_id": item["custom_id"], "content": content, "finish_reason": finish, "usage": usage})
        DIR.mkdir(exist_ok=True)
        with RESULTS.open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in got)
        entry["collected"] = True
        write_state(state)
        print(f"batch: {bid} {info.get('status')}: {len(got)} answers, {failed} failed", flush=True)


_collector = None
_init = threading.Lock()


def ask(model, body):
    """(content, finish_reason, usage) for one chat-completions body (no "model"), through a batch."""
    global _collector
    with _init:
        if _collector is None:
            _collector = Collector()
    return _collector.ask(model, body)
