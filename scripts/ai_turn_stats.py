#!/usr/bin/env python3
"""Per-round summary of AI turns in an instance's live transcript.

Usage: ai_turn_stats.py [-i TAG] [-n K | --all-turns N] [--think R] [--text R]
                        [--results] [--log] [--msgs R]
  -i TAG        instance (default main)
  -n K          K-th turn from the end (1 = latest, default)
  --all-turns N the last N turns
  --think R     round R's thinking ("all" for every round)
  --text R      round R's visible text ("all" for every round)
  --results     each tool result (truncated)
  --log         the server log's AI-pipeline lines for the turn
  --msgs R      roles/sizes of the messages sent in round R's request

Verifier runs show indented under the delegate call that started them.
"""
from __future__ import annotations

import argparse
import json
import sys

from _ai_turns import (
    MAIN, Turn, build_turn, dup_ids, instance_paths, live_instances, local, log_files, logs_between,
    new_nudges, parse_blocks, parse_log, provider_name, model_of, round_text, rounds, split_turns,
    thinking_config, message_texts, script_calls, script_inner_ids,
)


def print_round_msgs(req: dict, pad: str) -> None:
    msgs = req.get("messages") or req.get("input") or req.get("contents") or []
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        role = m.get("role") or m.get("type") or "?"
        size = sum(len(s) for s in message_texts(m))
        extra = " +thinking" if m.get("thinking") or m.get("reasoning_content") else ""
        extra += f" +{len(m['tool_calls'])} calls" if m.get("tool_calls") else ""
        head = next(iter(message_texts(m)), "")
        print(f"{pad}   msg{i} {role:<20} {size:>6}c{extra}  {head[:90]!r}")


def print_turn(t: Turn, args, depth: int = 0) -> None:
    pad = "    " * depth
    tag = "  VERIFIER" if depth else ""
    print(f"{pad}turn {local(t.start)}  {provider_name(t)} {model_of(t)}  mode={t.meta.get('mode')}{tag}")
    nudges = new_nudges(t)
    dups = dup_ids(t)
    inner = script_calls(t)
    inner_ids = script_inner_ids(inner)

    def call_names(cs):
        return ", ".join(("DUP " if c.get("tool_use_id") in dups else "") + c.get("tool_name", "?")
                         + json.dumps(c.get("tool_input"), separators=(",", ":"))[:80] for c in cs)

    config = None
    for k in rounds(t):
        if k in t.requests and (cur := thinking_config(t.requests[k])) != config:
            config = cur
            print(f"{pad}  config: {config}")
        chunks = t.chunks.get(k, [])
        think = round_text(chunks, "thinking")
        text = round_text(chunks, "text")
        n_think = sum(1 for c in chunks if c.get("kind") == "thinking")
        cut = " CUT" if any(c.get("kind") == "truncated" for c in chunks) else ""
        calls = [c for c in chunks if c.get("kind") == "tool_use" and c.get("tool_use_id") not in inner_ids]
        names = call_names(calls)
        for n in nudges.get(k, []):  # sent with this round's request
            print(f"{pad}       nudge: {n[:120]}")
        ts = local(t.request_ts.get(k))[11:]
        print(f"{pad}  r{k:<2} {ts} think {len(think):>6}c/{n_think:<5} "
              f"text {len(text):>5}{cut}  {names or '-'}")
        if args.msgs is not None and str(k) == str(args.msgs):
            print_round_msgs(t.requests.get(k, {}), pad)
        for c in calls:
            tid = c.get("tool_use_id")
            if tid in inner:
                print(f"{pad}       script: {call_names(inner[tid])}")
                if args.results:
                    for ic in inner[tid]:
                        print(f"{pad}         -> {json.dumps(t.results.get(ic.get('tool_use_id'), '(no result)'))[:300]}")
            if args.results:
                print(f"{pad}       -> {json.dumps(t.results.get(tid, '(no result)'))[:300]}")
            for child in t.children.get(tid, []):
                print_turn(child, args, depth + 1)
    for child in t.orphans:
        print_turn(child, args, depth + 1)
    for flag, kind in ((args.think, "thinking"), (args.text, "text")):
        if flag is None:
            continue
        for k in rounds(t):
            if flag == "all" or str(k) == flag:
                print(f"\n{pad}===== r{k} {kind} =====\n{round_text(t.chunks.get(k, []), kind)}")


def print_log(logdir, t: Turn) -> None:
    entries = []
    for log in log_files(logdir):  # the turn may straddle a rotation
        with open(log, errors="replace") as fh:
            entries.extend(parse_log(fh))
    entries.sort(key=lambda e: e[0])
    print("\n-- log --")
    for line in logs_between(entries, [e[0] for e in entries], t.start, t.end or t.last):
        print("  " + line[:220])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-i", default=MAIN, choices=live_instances())
    ap.add_argument("-n", type=int, default=1)
    ap.add_argument("--all-turns", type=int)
    ap.add_argument("--think")
    ap.add_argument("--text")
    ap.add_argument("--results", action="store_true")
    ap.add_argument("--log", action="store_true")
    ap.add_argument("--msgs")
    args = ap.parse_args()
    transcript, logdir = instance_paths(args.i)
    if not transcript.exists():
        print("no transcript")
        return 1
    with open(transcript, errors="replace") as fh:
        turns = [blocks for blocks, _ in split_turns(parse_blocks(fh))]
    if not turns or args.n > len(turns):
        print(f"only {len(turns)} turns")
        return 1
    picked = turns[-args.all_turns:] if args.all_turns else [turns[-args.n]]
    for blocks in picked:
        print_turn(build_turn(blocks), args)
    if args.log:
        print_log(logdir, build_turn(picked[-1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
