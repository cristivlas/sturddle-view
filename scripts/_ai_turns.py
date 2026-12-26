"""shared parsing for the AI transcript tools (ai_index.py, ai_turn_stats.py).

transcript format: llm/transcript.py; log format: logging_setup.py.
"""
from __future__ import annotations

import bisect
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "server"))

from sturddle_view import APP_NAME, INSTANCE_ENV, app_data_dir, app_log_dir  # noqa: E402
from sturddle_view.llm.prompts import HARNESS_TAG  # noqa: E402
from sturddle_view.llm.transcript import TRANSCRIPT_FILENAME, TURN_SEPARATOR  # noqa: E402
from sturddle_view.logging_setup import _LOG_FILENAME as LOG_FILENAME  # noqa: E402

MAIN = "main"
HEADER_RE = re.compile(r"^\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00)\] \[([^\]]+)\]$")
ROUND_RE = re.compile(r"^round (\d+) (\w+)$")
LOG_LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\w+)\s+([\w.]+): (.*)$")
# the AI pipeline's loggers; the rest (app startup, tournaments, pytest runs
# sharing the log file) is noise for a turn
AI_LOGGERS = ("sturddle_view.llm", "sturddle_view.play.ai_analysis", "sturddle_view.play.tools_engine",
              "sturddle_view.play.opening_reply", "sturddle_view.api._ai", "chess.engine", "asyncio")
# once per round, same as the turn's config
ROUND_NOISE_RE = re.compile(r"^anthropic stream: model=")
SETTLE_RE = re.compile(r"^settle watch: depth (\d+) (\S+) (-?[\d.]+) ahead of (\S+)(?: \((\S+) (\S+)\))?$")


# ---------------------------------------------------------------- instances

def instance_paths(label: str) -> tuple[Path, Path]:
    """(transcript, log dir) of an instance; label "main" or an --instance tag."""
    saved = os.environ.get(INSTANCE_ENV)
    os.environ[INSTANCE_ENV] = "" if label == MAIN else label
    try:
        return app_data_dir() / TRANSCRIPT_FILENAME, app_log_dir()
    finally:
        if saved is None:
            del os.environ[INSTANCE_ENV]
        else:
            os.environ[INSTANCE_ENV] = saved


def live_log(logdir: Path) -> Path:
    return logdir / LOG_FILENAME


def log_files(logdir: Path) -> list[Path]:
    """the live log and its rotated copies."""
    return sorted(logdir.glob(LOG_FILENAME + "*"))


def live_instances() -> list[str]:
    """main plus every tagged instance that has an AI transcript."""
    out = [MAIN]
    parent = instance_paths(MAIN)[0].parent.parent
    for d in sorted(parent.glob(f"{APP_NAME}-*")):
        tag = d.name[len(APP_NAME) + 1:]
        if instance_paths(tag)[0].exists():
            out.append(tag)
    return out


# ---------------------------------------------------------------- transcript

def parse_blocks(lines):
    """(ts, label, body) for each block; separators dropped."""
    ts = label = None
    body: list[str] = []
    for line in lines:
        line = line.rstrip("\n")
        m = HEADER_RE.match(line) if line[:1] == "[" else None
        if m or line == TURN_SEPARATOR:
            if label is not None:
                yield ts, label, "\n".join(body).rstrip("\n")
            ts, label, body = (m.group(1), m.group(2), []) if m else (None, None, [])
            continue
        if label is not None:
            body.append(line)
    if label is not None:
        yield ts, label, "\n".join(body).rstrip("\n")


def is_verifier_start(body: str) -> bool:
    return "delegated_question" in (loads(body) or {})


def split_turns(blocks):
    """top-level turns as lists of raw blocks, verifier sub-runs nested in
    their parent's. yields (blocks, finished): False = cut by the next turn,
    None = trailing, maybe still running."""
    current: list | None = None
    depth = 0
    for blk in blocks:
        label = blk[1]
        if label == "turn_start":
            # a top-level start ends any turn left open (server restart)
            if depth == 0 or not is_verifier_start(blk[2]):
                if current is not None:
                    yield current, False
                current = []
                depth = 0
            depth += 1
        if current is None:
            continue
        current.append(blk)
        if label == "turn_end":
            depth -= 1
            if depth == 0:
                yield current, True
                current = None
    if current is not None:
        yield current, None


def turn_id(ts: str) -> str:
    return ts.replace("+00:00", "Z").replace(":", "-")


def loads(body):
    try:
        return json.loads(body)
    except (ValueError, TypeError):
        return None


class Turn:
    def __init__(self, ts, meta):
        self.start = ts
        self.end = None
        self.last = ts  # last block's time: the end of a turn cut short
        self.meta = meta or {}
        self.system = ""
        self.user = ""
        self.requests: dict[int, dict] = {}
        self.request_ts: dict[int, str] = {}
        self.chunks: dict[int, list] = {}
        self.results: dict[str, object] = {}
        self.wire: dict[int, list[str]] = {}
        self.end_payload: dict = {}
        self.children: dict[str, list[Turn]] = {}  # delegate tool_use_id -> verifier turns
        self.orphans: list[Turn] = []

    @property
    def id(self) -> str:
        return turn_id(self.start)


def build_turn(blocks) -> Turn | None:
    stack: list[Turn] = []
    root = None
    for ts, label, body in blocks:
        if label == "turn_start":
            t = Turn(ts, loads(body))
            if stack:
                parent = stack[-1]
                pending = [c for _, c in tool_calls(parent)
                           if c.get("tool_name") == "delegate" and c.get("tool_use_id") not in parent.results]
                key = pending[-1]["tool_use_id"] if pending else None
                (parent.children.setdefault(key, []) if key else parent.orphans).append(t)
            else:
                root = t
            stack.append(t)
            continue
        if not stack:
            continue
        t = stack[-1]
        for open_turn in stack:
            open_turn.last = ts
        if label == "system":
            t.system = body
        elif label == "user":
            t.user = body
        elif label == "turn_end":
            t.end = ts
            t.end_payload = loads(body) or {}
            stack.pop()
        elif m := ROUND_RE.match(label):
            rnd, what = int(m.group(1)), m.group(2)
            if what == "request":
                t.requests[rnd] = loads(body) or {}
                t.request_ts[rnd] = ts
            elif what == "chunk":
                if c := loads(body):
                    t.chunks.setdefault(rnd, []).append(c)
            elif what == "tool_result":
                r = loads(body) or {}
                t.results[r.get("tool_use_id", "")] = r.get("result")
            elif what == "wire":
                t.wire.setdefault(rnd, []).append(body)
    return root


def rounds(t: Turn) -> list[int]:
    return sorted(set(t.requests) | set(t.chunks))


def round_text(chunks, kind) -> str:
    return "".join(c.get("text") or "" for c in chunks if c.get("kind") == kind)


def tool_calls(t: Turn):
    for rnd in sorted(t.chunks):
        for c in t.chunks[rnd]:
            if c.get("kind") == "tool_use":
                yield rnd, c


SCRIPT_TOOL = "run_script"


def script_ids(t: Turn) -> set[str]:
    return {c.get("tool_use_id") for _, c in tool_calls(t) if c.get("tool_name") == SCRIPT_TOOL}


def script_parent(c: dict, scripts: set[str]) -> str | None:
    """the run_script call (of `scripts`) an inner call of its script
    belongs to: inner ids are `<script id>.<n>`"""
    parent, sep, n = (c.get("tool_use_id") or "").rpartition(".")
    return parent if sep and n.isdigit() and parent in scripts else None


def script_calls(t: Turn) -> dict[str, list[dict]]:
    """run_script id -> its inner calls, in order"""
    scripts = script_ids(t)
    out: dict[str, list[dict]] = {}
    for _, c in tool_calls(t):
        if (parent := script_parent(c, scripts)) is not None:
            out.setdefault(parent, []).append(c)
    return out


def script_inner_ids(scripts: dict[str, list[dict]]) -> set[str]:
    return {c.get("tool_use_id") for cs in scripts.values() for c in cs}


def call_sig(c: dict) -> str:
    return c.get("tool_name", "") + json.dumps(c.get("tool_input"), sort_keys=True)


def dup_ids(t: Turn) -> set[str]:
    """tool_use ids repeating an earlier call's name and input."""
    seen, out = set(), set()
    for _, c in tool_calls(t):
        sig = call_sig(c)
        if sig in seen:
            out.add(c.get("tool_use_id"))
        seen.add(sig)
    return out


def result_error(res) -> str | None:
    if not isinstance(res, dict):
        return None
    if res.get("error"):
        return str(res.get("error"))
    if res.get("failed"):
        return "failed"
    return None


def model_of(t: Turn) -> str:
    for r in sorted(t.requests):
        if m := t.requests[r].get("model"):
            return m
    return ""


def provider_name(t: Turn) -> str:
    return (t.meta.get("provider") or "").replace("Provider", "").lower()


def thinking_config(req: dict) -> str:
    """the reasoning knobs of a request body."""
    parts = []
    for key in ("thinking", "output_config", "reasoning", "reasoning_effort", "extra_body", "think",
                "tool_choice", "max_tokens"):
        if key in req and req[key] not in (None, {}):
            v = req[key]
            parts.append(f"{key}=" + (json.dumps(v, separators=(",", ":")) if isinstance(v, (dict, list)) else str(v)))
    return " ".join(parts) or "(none)"


def first_request(t: Turn) -> dict:
    return t.requests[min(t.requests)] if t.requests else {}


def message_texts(node):
    """every string under a message's text/content/parts/output keys."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for x in node:
            yield from message_texts(x)
    elif isinstance(node, dict):
        for key in ("text", "content", "parts", "output"):
            if key in node:
                yield from message_texts(node[key])


def harness_messages(req: dict) -> list[str]:
    """harness-injected texts (they start with HARNESS_TAG) in a request."""
    msgs = req.get("messages") or req.get("input") or req.get("contents") or []
    return [s for s in message_texts(msgs) if s.lstrip().startswith(HARNESS_TAG)]


def new_nudges(t: Turn) -> dict[int, list[str]]:
    """round -> nudges first sent in that round (requests carry the history)."""
    seen: list[str] = []
    out: dict[int, list[str]] = {}
    for rnd in sorted(t.requests):
        cur = harness_messages(t.requests[rnd])
        pool = list(seen)
        fresh = []
        for m in cur:
            if m in pool:
                pool.remove(m)
            else:
                fresh.append(m)
        if fresh:
            out[rnd] = [m.replace(HARNESS_TAG, "", 1).strip() for m in fresh]
        seen = cur
    return out


# ---------------------------------------------------------------- logs

def parse_log(fh):
    """[utc datetime, level, logger, msg] of the AI pipeline's INFO+ entries;
    continuation lines (tracebacks) folded into their entry."""
    entries = []
    keep = False
    for line in fh:
        line = line.rstrip("\n")
        m = LOG_LINE_RE.match(line)
        if m:
            ts, level, logger, msg = m.groups()
            keep = level != "DEBUG" and logger.startswith(AI_LOGGERS) and not ROUND_NOISE_RE.match(msg)
            if keep:
                dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").astimezone().astimezone(timezone.utc)
                entries.append([dt, level, logger, msg])
        elif keep:
            entries[-1][3] += "\n" + line
    return entries


def collapse_settle(entries):
    """runs of per-depth settle-watch lines -> one line per leader."""
    out, run = [], []

    def flush():
        if not run:
            return
        depths = [int(m.group(1)) for _, m in run]
        gaps = [float(m.group(3)) for _, m in run]
        rivals = list(dict.fromkeys(m.group(4) for _, m in run))
        e = list(run[0][0])
        e[3] = (f"settle watch: d{depths[0]}-{depths[-1]} {run[0][1].group(2)} ahead by "
                f"{min(gaps):.2f}-{max(gaps):.2f} (of {', '.join(rivals)})")
        out.append(e)
        run.clear()

    for e in entries:
        m = SETTLE_RE.match(e[3])
        if m and run and m.group(2) != run[0][1].group(2):
            flush()
        if m:
            run.append((e, m))
        else:
            flush()
            out.append(e)
    flush()
    return out


def logs_between(entries, keys, start: str, end: str) -> list[str]:
    """formatted entries in [start, end]; entries sorted, keys their datetimes."""
    s = datetime.fromisoformat(start).replace(microsecond=0)
    e = datetime.fromisoformat(end)
    window = entries[bisect.bisect_left(keys, s):bisect.bisect_right(keys, e)]
    return [f"{dt.astimezone().strftime('%H:%M:%S')} {level} {logger.rsplit('.', 1)[-1]}: {msg}"
            for dt, level, logger, msg in collapse_settle(window)]


def local(ts: str | None) -> str:
    if not ts:
        return "?"
    return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")
