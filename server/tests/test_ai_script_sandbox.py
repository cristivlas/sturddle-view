"""run_script's sandbox: what it refuses, the budgets that stop a runaway
script, and how a script's calls and result come back."""
from __future__ import annotations

import pytest

from sturddle_view.play.tools_script import (
    NARRATOR_EXAMPLE,
    SCRIPT_BUDGET_ERROR,
    SCRIPT_FAILED_ERROR,
    SCRIPT_REJECTED_ERROR,
    execute_script,
)

_TOOLS = frozenset({"play_out", "top_moves"})


async def _run(code: str, outputs: dict | None = None) -> tuple[dict, list]:
    calls = []

    async def call_tool(name: str, args: dict) -> dict:
        calls.append((name, args))
        return (outputs or {}).get(args.get("move")) or {"move": args.get("move")}

    return await execute_script(code, call_tool, _TOOLS), calls


@pytest.mark.parametrize("code", [
    "result = ''.__class__",
    "result = __builtins__",
    "import os",
    "f = lambda: 1",
    "while True: pass",
    "result = 2 ** 8",
    "result = any(x for x in [1])",
    "w = 3\nresult = f'{w:>99999}'",
    "d = {}\nd['k'] = 1",
    "await play_out(idea='a', move='e4')",
    "play_out('a', 'e4')",
    "f = play_out",
    "len = 3",
    "result = sorted([1], key=len)",
    "result = b'x'",
    "result = {1, 2}",
    "xs = []\nxs.append(1)",
    "return 1",
    "def f():\n    result = 1",
])
async def test_rejected_before_running(code):
    out, calls = await _run(code)
    assert out["error"] == SCRIPT_REJECTED_ERROR
    assert calls == []


@pytest.mark.parametrize("code, budget", [
    ("for i in range(100000):\n    pass", "range too long"),
    ("for i in range(100):\n    for j in range(100):\n        pass", "loop steps"),
    ("x = [[0 for j in range(100)] for i in range(100)]", "loop steps"),
    ("for i in range(20):\n    play_out(idea='a', move='e4')", "tool calls"),
    ("s = 'ab'\nfor i in range(100):\n    s = s + s", "value too large"),
    ("x = 3\nfor i in range(100):\n    x = x * x", "number too large"),
    ("d = [1]\nfor i in range(60):\n    d = [d, d]", "value too large"),
    ("result = 'a' * 10000000", "value too large"),
    ("d = ['x' * 100]\nresult = d * 100000", "value too large"),
    ("xs = [0] * 20000\nfor i in range(100):\n    x = xs + [1]", "built too much"),
])
async def test_runaway_stops_on_a_budget(code, budget):
    out, _calls = await _run(code)
    assert out["error"] == SCRIPT_BUDGET_ERROR
    assert budget in out["detail"]
    assert "line" in out


async def test_a_chain_branches_on_results():
    out, calls = await _run(
        "t = top_moves(moves=['e4', 'd4'])\n"
        "picked = [m for m in ['e4', 'd4'] if not get(play_out(idea=m, move=m), 'failed')]\n"
        "r = play_out(idea=picked[0], move='Nf3') if picked else None\n"
        "result = {'picked': picked, 'next': get(r, 'move')}",
        outputs={"d4": {"move": "d4", "failed": True}},
    )
    assert out["result"] == {"picked": ["e4"], "next": "Nf3"}
    assert [c[0] for c in calls] == ["top_moves", "play_out", "play_out", "play_out"]
    # a failed step reaches the model whatever the script returns
    assert [f["input"]["move"] for f in out["flagged"]] == ["d4"]


async def test_code_fence_and_get_default():
    out, _calls = await _run("```python\nx = get({}, 'k', default=0)\nresult = x / 0\n```")
    # the fence keeps the script's own line numbers
    assert out["line"] == 3


async def test_method_get_reads_like_the_helper():
    # the form models reach for; any other method stays rejected
    out, _calls = await _run(
        "d = {'k': 1}\nresult = [d.get('k'), d.get('z'), d.get('z', 2), d.get('z', default=3)]"
    )
    assert out["result"] == [1, None, 2, 3]


@pytest.mark.parametrize("code, expected", [
    ("t = {'k': 3}\nprint(t)", {"k": 3}),
    ("print(1)\nprint(2, 'x')", [1, [2, "x"]]),
    ("result = 5\nprint(9)", 5),
])
async def test_print_stands_in_for_an_unset_result(code, expected):
    # the form some models reach for: what they print is what they read
    out, _calls = await _run(code)
    assert out["result"] == expected and "note" not in out


async def test_prompt_example_runs():
    # every code-mode turn shows it: it must pass the validator and chain
    moves = []

    async def call_tool(name: str, args: dict) -> dict:
        if name == "top_moves":
            # a mate has no score_cp
            return {"candidates": [{"move_san": "Rxh7", "score_text": "+M3", "mate": 5},
                                   {"move_san": "Qh3", "score_text": "+0.50"}]}
        moves.append(args["move"])
        return {"move": args["move"], "reply": "Kxh7" if args["move"] == "Rxh7" else "Kg8"}

    out = await execute_script(NARRATOR_EXAMPLE.split("\n", 1)[1], call_tool, _TOOLS)
    assert "error" not in out
    assert moves == ["Rxh7", "Qh5+", "Qh3", "Rxh7"]
    assert out["result"]["ranked"][0] == ["Rxh7", "+M3"]


async def test_a_candidate_error_is_flagged():
    # a script that keeps only the ranking still hands back the bad candidate
    async def top_moves(name: str, args: dict) -> dict:
        return {"candidates": [{"move_san": "e4"}],
                "errors": [{"move_input": "Kz9", "error": "invalid_move"}]}

    out = await execute_script(
        "result = len(top_moves(moves=['e4', 'Kz9'])['candidates'])", top_moves, _TOOLS,
    )
    assert out["result"] == 1
    assert out["flagged"] == [{"tool": "top_moves", "input": {"moves": ["e4", "Kz9"]},
                               "errors": [{"move_input": "Kz9", "error": "invalid_move"}]}]


async def test_a_note_the_script_drops_still_comes_back():
    # play_out's sacrifice notes steer the verdict
    out, _calls = await _run(
        "result = play_out(idea='a', move='Rxh7')['move']",
        outputs={"Rxh7": {"move": "Rxh7", "line": "24.Rxh7", "note": "gives material up"}},
    )
    assert out["flagged"] == [{"tool": "play_out", "input": {"idea": "a", "move": "Rxh7"},
                               "note": "gives material up", "line": "24.Rxh7"}]


async def test_script_without_a_call():
    # no await in it: the code runs without a coroutine
    out, _calls = await _run("for _ in range(2):\n    pass\nx = 1\nx += 2\nresult = x")
    assert out == {"calls": 0, "result": 3}


async def test_unset_result_says_so():
    out, _calls = await _run("x = 1")
    assert out["result"] is None and "note" in out


@pytest.mark.parametrize("code", ["result = range(3)", "result = float('nan')"])
async def test_result_must_be_plain_data(code):
    out, _calls = await _run(code)
    assert out["error"] == SCRIPT_FAILED_ERROR


async def test_error_returns_the_calls_made():
    out, _calls = await _run("r = play_out(idea='a', move='e4')\nresult = r['missing']")
    assert out["error"] == SCRIPT_FAILED_ERROR
    assert out["line"] == 2
    assert out["outputs"] == [{"tool": "play_out", "input": {"idea": "a", "move": "e4"},
                               "output": {"move": "e4"}}]


async def test_harness_failure_is_not_a_script_error():
    async def broken(name: str, args: dict) -> dict:
        raise RuntimeError("bus down")

    with pytest.raises(RuntimeError, match="bus down"):
        await execute_script("play_out(idea='a', move='e4')", broken, _TOOLS)


async def test_a_direct_tool_in_a_script_says_to_call_it_directly():
    # a model that calls a direct tool (recommend_move) from a script is
    # told where it belongs, not just that it is unlisted
    out, calls = await _run("r = recommend_move(move='e4')\nresult = r")
    assert out["error"] == "script_rejected" and not calls
    assert "recommend_move" in out["detail"] and "directly" in out["detail"]
