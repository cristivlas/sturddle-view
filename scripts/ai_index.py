#!/usr/bin/env python3
"""Archive and index AI-analysis turns, cross-referenced with the server log.

Rerun any time (idempotent):
  1. each finished turn of every instance's ai-transcript.log goes verbatim
     to raw/<inst>/turns/<turn-id>.txt.gz (survives transcript trims)
  2. the instance's server logs go to raw/<inst>/logs/<first-ts>.log.gz
  3. from the archive: index/turns.jsonl|tsv (one row per turn),
     index/calls.jsonl (one row per tool call, verifiers' included), prompts/
     (distinct system prompts) and turns/<inst>/<id>_<provider>_<model>.md,
     the readable turn with its AI-pipeline log lines

Usage:
  python scripts/ai_index.py [--out DIR]
  python scripts/ai_index.py --nuke TAG [--no-index]   (see nukelogs.sh)
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
from pathlib import Path

from _ai_turns import (
    LOG_LINE_RE, MAIN, TURN_SEPARATOR, Turn, build_turn, dup_ids, first_request,
    instance_paths, live_instances, live_log, loads, log_files, local, logs_between, model_of, new_nudges, parse_blocks,
    parse_log, provider_name, result_error, round_text, rounds, split_turns, thinking_config, tool_calls,
    turn_id, script_calls, script_ids, script_inner_ids, script_parent,
)

DEFAULT_OUT = Path.home() / "Projects" / "sturddle-view-research"
RESULT_CAP = 1200
INPUT_CAP = 600
CALL_RESULT_CAP = 600
REASONING_TOKENS_RE = re.compile(r'"(?:reasoning_tokens|thoughts_token_count|thoughtsTokenCount)":\s*(\d+)')
TSV_COLS = ["inst", "id", "mode", "provider", "model", "under_review", "last_move", "final_move", "rounds",
            "tool_calls", "tool_errors", "dup_calls", "rec_rejects", "play_out_fail", "nudges", "truncated",
            "verifier_runs", "thinking_chars", "final_text_chars", "elapsed_s", "out_tok", "verifier_out_tok",
            "log_warnings", "error", "config"]


# ---------------------------------------------------------------- archive

def render_raw(blocks) -> str:
    out = []
    for ts, label, body in blocks:
        if label == "turn_start":
            out.append(TURN_SEPARATOR)
        out.append(f"[{ts}] [{label}]")
        if body:
            out.append(body)
        out.append("")
    return "\n".join(out) + "\n"


def archive_turns(out: Path, inst: str, transcript: Path) -> None:
    if not transcript.exists():
        return
    dest = out / "raw" / inst / "turns"
    dest.mkdir(parents=True, exist_ok=True)
    with open(transcript, errors="replace") as fh:
        for blocks, finished in split_turns(parse_blocks(fh)):
            if finished is None:
                continue  # maybe still running: next run
            target = dest / f"{turn_id(blocks[0][0])}.txt.gz"
            if not target.exists():
                with gzip.open(target, "wt") as gz:
                    gz.write(render_raw(blocks))


def log_key(text: str) -> str | None:
    """first entry's timestamp, as a file name."""
    for line in text.splitlines():
        if m := LOG_LINE_RE.match(line):
            return m.group(1).replace(" ", "_").replace(":", "-")
    return None


def archive_logs(out: Path, inst: str, logdir: Path) -> list[Path]:
    dest = out / "raw" / inst / "logs"
    if logdir.is_dir():
        for p in log_files(logdir):
            text = p.read_text(errors="replace")
            if not (key := log_key(text)):
                continue
            dest.mkdir(parents=True, exist_ok=True)
            # the live log grows: same first entry -> keep the longer copy
            target = dest / f"{key}.log.gz"
            if target.exists():
                with gzip.open(target, "rt", errors="replace") as gz:
                    if len(gz.read()) >= len(text):
                        continue
            with gzip.open(target, "wt") as gz:
                gz.write(text)
    return sorted(dest.glob("*.log.gz")) if dest.is_dir() else []


def load_logs(paths: list[Path]):
    entries = []
    for p in paths:
        with gzip.open(p, "rt", errors="replace") as fh:
            entries.extend(parse_log(fh))
    entries.sort(key=lambda e: e[0])
    return entries, [e[0] for e in entries]


# ---------------------------------------------------------------- summary

def usage_totals(t: Turn) -> dict:
    tot: dict[str, int] = {}
    for chunks in t.chunks.values():
        for c in chunks:
            if c.get("kind") == "usage":
                for k, v in (c.get("usage") or {}).items():
                    if isinstance(v, int):
                        tot[k] = tot.get(k, 0) + v
    return tot


def verifiers(t: Turn) -> list[Turn]:
    out = []
    for child in [c for cs in t.children.values() for c in cs] + t.orphans:
        out.append(child)
        out.extend(verifiers(child))
    return out


def hidden_reasoning(t: Turn) -> dict:
    """reasoning the provider produced but returned no text for."""
    out = {"reasoning_items": 0, "reasoning_items_empty": 0, "reasoning_tokens": 0}
    for chunks in t.chunks.values():
        for c in chunks:
            po = c.get("provider_output")
            if c.get("kind") != "provider_output" or not po:
                continue
            if isinstance(po, str):
                po = loads(po)
            if isinstance(po, dict):
                items = [x for v in po.values() if isinstance(v, list) for x in v]
            else:
                items = po if isinstance(po, list) else []
            for it in items:
                if not isinstance(it, dict):
                    continue
                if it.get("type") == "reasoning":
                    out["reasoning_items"] += 1
                    out["reasoning_items_empty"] += not it.get("summary")
                elif it.get("type") in ("thinking", "redacted_thinking"):
                    blk = it.get("block") or it
                    out["reasoning_items"] += 1
                    out["reasoning_items_empty"] += not (blk.get("thinking") or "").strip()
    for lines in t.wire.values():
        for line in lines:
            out["reasoning_tokens"] += sum(int(n) for n in REASONING_TOKENS_RE.findall(line))
    return out


def user_fields(text: str) -> dict:
    f = {}
    for key, pat in (
        ("fen", r"^Current position \(FEN\): (.+)$"),
        ("side", r"^Side to move: (\w+)"),
        ("under_review", r"^Position under review: (.+)$"),
        ("opening", r"^Opening: (.+)$"),
        ("engine", r"^Engine: (.+)$"),
    ):
        if m := re.search(pat, text, re.M):
            f[key] = m.group(1).strip()
    if m := re.search(r"Game moves: (.+)$", text, re.M):
        f["last_move"] = m.group(1).split()[-1]
    return f


def same_move(rec: dict) -> bool:
    """the accepted move is the one the model asked for (SAN or UCI)."""
    asked = str(rec["move"] or "").split(".")[-1].rstrip("+#!?")
    return asked in (rec["san"].rstrip("+#"), rec["uci"])


def summarize(t: Turn, inst: str, logs: list[str]) -> dict:
    calls = list(tool_calls(t))
    counts: dict[str, int] = {}
    errors: dict[str, int] = {}
    recs, delegates = [], []
    for _, c in calls:
        name = c["tool_name"]
        res = t.results.get(c["tool_use_id"])
        counts[name] = counts.get(name, 0) + 1
        if result_error(res):
            errors[name] = errors.get(name, 0) + 1
        r = res if isinstance(res, dict) else {}
        if name == "recommend_move":
            recs.append({
                "move": (c.get("tool_input") or {}).get("move"),
                "ok": not r.get("error"),
                "error": r.get("error"),
                "reason": (r.get("reason") or "")[:160],
                "san": r.get("san") or r.get("move_san"),
                "uci": r.get("uci"),
                "note": (r.get("note") or "")[:160],
            })
        elif name == "delegate":
            delegates.append({"move": (c.get("tool_input") or {}).get("move"),
                              "verdict": (r.get("verdict") or r.get("error") or "")[:120]})
    accepted = [r for r in recs if r["ok"]]
    final_text = round_text(t.chunks[max(t.chunks)], "text") if t.chunks else ""
    nudges = [n[:100] for ns in new_nudges(t).values() for n in ns]
    vs = verifiers(t)
    verifier_usage: dict[str, int] = {}
    for v in vs:
        for k, n in usage_totals(v).items():
            verifier_usage[k] = verifier_usage.get(k, 0) + n
    return {
        "id": t.id,
        "inst": inst,
        "start": t.start,
        "end": t.end,
        "mode": t.meta.get("mode"),
        "provider": provider_name(t),
        "model": model_of(t),
        "config": thinking_config(first_request(t)),
        **user_fields(t.system + "\n" + t.user),
        "rounds": len(t.requests),
        "tools": counts,
        "tool_calls": len(calls),
        "tool_errors": errors,
        "dup_calls": len(dup_ids(t)),
        "rec_rejects": len(recs) - len(accepted),
        "play_out_fail": errors.get("play_out", 0),
        "recommends": recs,
        "final_move": (accepted[-1]["san"] or accepted[-1]["move"]) if accepted else None,
        "swapped": bool(accepted and accepted[-1]["san"] and not same_move(accepted[-1])),
        "delegates": delegates,
        "verifier_runs": len(vs),
        "nudges": nudges,
        "truncated": sum(any(c.get("kind") == "truncated" for c in ch) for ch in t.chunks.values()),
        "thinking_chars": sum(len(round_text(ch, "thinking")) for ch in t.chunks.values()),
        "text_chars": sum(len(round_text(ch, "text")) for ch in t.chunks.values()),
        "final_text_chars": len(final_text),
        "usage": usage_totals(t),
        "verifier_usage": verifier_usage,
        "hidden": hidden_reasoning(t),
        "log_warnings": sum(1 for ln in logs if ln.split(" ", 2)[1] in ("WARNING", "ERROR", "CRITICAL")),
        "end_payload": t.end_payload,
    }


# ---------------------------------------------------------------- markdown

def compact(obj, cap=RESULT_CAP) -> str:
    def scrub(o):
        if isinstance(o, dict):
            return {k: (f"<{len(v)} chars>" if k in ("encrypted_content", "signature") and isinstance(v, str)
                        else scrub(v)) for k, v in o.items()}
        if isinstance(o, list):
            return [scrub(x) for x in o]
        return o
    s = json.dumps(scrub(obj), ensure_ascii=False, separators=(",", ":"))
    return s if len(s) <= cap else s[:cap] + f"…(+{len(s) - cap})"


def md_turn(t: Turn, row: dict | None, logs: list[str], indent: int = 0) -> list[str]:
    pre = "    " * indent
    out = [f"{pre}{'#' * min(2 + indent, 6)} {t.meta.get('mode')} · {provider_name(t)} · {model_of(t)}",
           f"{pre}- start {local(t.start)} (local) · end {local(t.end)} · {compact(t.end_payload, 400)}",
           f"{pre}- config: {thinking_config(first_request(t))}"]
    if row:
        out.append(f"{pre}- raw: {row['raw']} · system prompt: prompts/{row['system_prompt']}.txt")
        out.append(f"{pre}- position: {row.get('under_review')} · side {row.get('side')} · last move {row.get('last_move')}")
        out.append(f"{pre}- FEN: `{row.get('fen')}`")
        out.append(f"{pre}- opening: {row.get('opening')}")
        out.append(f"{pre}- usage, own rounds (end payload: whole turn): {compact(row['usage'])}")
        if any(row["hidden"].values()):
            out.append(f"{pre}- hidden reasoning: {compact(row['hidden'])}")
    else:
        out.append(f"{pre}- question: {t.user[:INPUT_CAP]!r}")
    nudges = new_nudges(t)
    dups = dup_ids(t)
    inner = script_calls(t)
    inner_ids = script_inner_ids(inner)

    def call_lines(c: dict, label: str) -> tuple[str, str]:
        tid = c.get("tool_use_id")
        dup = "DUP " if tid in dups else ""
        return (
            f"- {dup}{label} {c.get('tool_name')} {compact(c.get('tool_input'), INPUT_CAP)}",
            f"    → {compact(t.results.get(tid, '(no result)'))}",
        )

    for rnd in rounds(t):
        chunks = t.chunks.get(rnd, [])
        usage = [c.get("usage") for c in chunks if c.get("kind") == "usage"]
        u = usage[-1] if usage else {}
        cut = " · TRUNCATED" if any(c.get("kind") == "truncated" for c in chunks) else ""
        out.append("")
        out.append(f"{pre}**round {rnd}** · in {u.get('input_tokens')} out {u.get('output_tokens')} "
                   f"cache_read {u.get('cache_read_input_tokens')}{cut}")
        for n in nudges.get(rnd, []):
            out.append(f"{pre}> NUDGE: {n}")
        for kind in ("thinking", "text"):
            if txt := round_text(chunks, kind).strip():
                out.append(f"{pre}{kind.upper()}" + (f" ({len(txt)} chars):" if kind == "thinking" else ":"))
                out.extend(pre + "    " + ln for ln in txt.splitlines())
        for c in chunks:
            if c.get("kind") != "tool_use" or c.get("tool_use_id") in inner_ids:
                continue
            tid = c.get("tool_use_id")
            call, result = call_lines(c, "TOOL")
            out.append(pre + call)
            for ic in inner.get(tid, []):
                out.extend(f"{pre}    {ln}" for ln in call_lines(ic, "SCRIPT CALL"))
            out.append(pre + result)
            for child in t.children.get(tid, []):
                out.extend(md_turn(child, None, [], indent + 1))
    for child in t.orphans:
        out.append(f"{pre}(verifier run not tied to a delegate call)")
        out.extend(md_turn(child, None, [], indent + 1))
    if logs:
        out.append("")
        out.append(f"{pre}### server log (AI pipeline, INFO+)")
        out.extend(pre + "    " + ln for ln in logs)
    return out


# ---------------------------------------------------------------- main

def call_rows(t: Turn, row: dict, verifier: bool = False):
    """one row per tool call, the verifier runs' after their delegate call."""
    dups = dup_ids(t)
    scripts = script_ids(t)
    for rnd, c in tool_calls(t):
        tid = c.get("tool_use_id")
        res = t.results.get(tid)
        yield {"inst": row["inst"], "turn": row["id"], "round": rnd, "verifier": verifier,
               "provider": row["provider"], "model": model_of(t) or row["model"], "mode": row["mode"],
               "tool": c.get("tool_name"), "input": c.get("tool_input"), "dup": tid in dups,
               "script": script_parent(c, scripts),
               "error": result_error(res), "result": compact(res, CALL_RESULT_CAP)}
        for child in t.children.get(tid, []):
            yield from call_rows(child, row, True)
    for child in t.orphans:
        yield from call_rows(child, row, True)


def index_instance(out: Path, inst: str, rows: list[dict], calls: list[dict]) -> None:
    transcript, logdir = instance_paths(inst)
    archive_turns(out, inst, transcript)
    entries, keys = load_logs(archive_logs(out, inst, logdir))
    raw_dir = out / "raw" / inst / "turns"
    md_dir = out / "turns" / inst
    written = set()
    for raw in sorted(raw_dir.glob("*.txt.gz")) if raw_dir.is_dir() else []:
        with gzip.open(raw, "rt", errors="replace") as fh:
            t = build_turn(list(parse_blocks(fh)))
        if t is None:
            continue
        logs = logs_between(entries, keys, t.start, t.end or t.last)
        row = summarize(t, inst, logs)
        row["system_prompt"] = sp = hashlib.sha1(t.system.encode()).hexdigest()[:8]
        prompt = out / "prompts" / f"{sp}.txt"
        if not prompt.exists():
            prompt.write_text(t.system)
        name = f"{row['id']}_{row['provider']}_{row['model']}.md".replace("/", "_")
        row["raw"] = str(raw.relative_to(out))
        row["md"] = str((md_dir / name).relative_to(out))
        md_dir.mkdir(parents=True, exist_ok=True)
        (md_dir / name).write_text("\n".join(md_turn(t, row, logs)) + "\n")
        written.add(name)
        rows.append(row)
        calls.extend(call_rows(t, row))
    for stale in md_dir.glob("*.md"):
        if stale.name not in written:
            stale.unlink()


def write_jsonl(path: Path, rows: list[dict]) -> None:
    with open(path, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_index(out: Path, rows: list[dict], calls: list[dict]) -> None:
    idx = out / "index"
    idx.mkdir(exist_ok=True)
    write_jsonl(idx / "turns.jsonl", rows)
    write_jsonl(idx / "calls.jsonl", calls)
    with open(idx / "turns.tsv", "w") as fh:
        fh.write("\t".join(TSV_COLS) + "\n")
        for r in rows:
            vals = dict(r)
            vals["tool_errors"] = sum(r["tool_errors"].values())
            vals["nudges"] = len(r["nudges"])
            vals["elapsed_s"] = round((r["end_payload"].get("elapsed_ms") or 0) / 1000)
            vals["out_tok"] = r["usage"].get("output_tokens")
            vals["verifier_out_tok"] = r["verifier_usage"].get("output_tokens", 0)
            vals["error"] = r["end_payload"].get("error") or ("no_response" if r["end_payload"].get("no_response") else "")
            fh.write("\t".join(str(vals.get(c, "")) for c in TSV_COLS) + "\n")


def nuke(label: str) -> str:
    """truncate an instance's live log and transcript, drop its rotated logs."""
    transcript, logdir = instance_paths(label)
    if not transcript.exists() and not logdir.is_dir():
        return f"{label}: no such instance"
    status = "cleared"
    if transcript.exists():
        with open(transcript, errors="replace") as fh:
            running = any(finished is None for _, finished in split_turns(parse_blocks(fh)))
        if running:
            status = "log cleared; a turn is in progress, transcript kept"
        else:
            transcript.write_text("")
    log = live_log(logdir)
    for p in log_files(logdir):
        if p == log:
            p.write_text("")  # the server keeps it open in append mode
        else:
            p.unlink()
    return f"{label}: {status}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="archive dir (default: %(default)s)")
    ap.add_argument("--nuke", metavar="TAG", help=f"then truncate instance TAG's log and transcript ({MAIN}: no tag)")
    ap.add_argument("--no-index", action="store_true", help="skip archiving and indexing")
    args = ap.parse_args()
    if not args.no_index:
        out = args.out.expanduser()
        (out / "prompts").mkdir(parents=True, exist_ok=True)
        rows: list[dict] = []
        calls: list[dict] = []
        insts = live_instances()
        insts += [d.name for d in sorted((out / "raw").glob("*/")) if d.name not in insts]
        for inst in insts:
            index_instance(out, inst, rows, calls)
        write_index(out, rows, calls)
        print(f"{len(rows)} turns indexed")
    if args.nuke:
        print(nuke(args.nuke))
    return 0


if __name__ == "__main__":
    sys.exit(main())
