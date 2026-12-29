"""run_script: the model chains its tool calls in one restricted-Python
script, branching on their results; only the script's `result` goes back.

Code mode (SV_AI_CODE=0 turns it off). The source passes an AST whitelist, then runs
in-process on the event loop. Budgets are counts, never wall clock. Values
can't be changed once built (no item stores, no methods), so a size check
where a value is built bounds everything done with it later.
"""
from __future__ import annotations

import ast
import functools
import inspect
import json
import operator
import re
import textwrap
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable

from ..config import (
    _DEFAULT_AI_CODE_MAX_CALLS,
    _DEFAULT_AI_CODE_MAX_SIZE,
    _DEFAULT_AI_CODE_MAX_STEPS,
)
from ..env_utils import env_bool, env_int
from ..error_detail import ERROR_KEY
from ..llm.tools import DETAIL_KEY, ToolSpec, object_schema, string_prop
from .tools_engine import MOVE_NOTATION_CONSTRAINT, must_read

SCRIPT_TOOL_NAME = "run_script"
CODE_MODE_ENABLED = env_bool("SV_AI_CODE", True)
MAX_CALLS = env_int("SV_AI_CODE_MAX_CALLS", _DEFAULT_AI_CODE_MAX_CALLS, min_value=1)
MAX_STEPS = env_int("SV_AI_CODE_MAX_STEPS", _DEFAULT_AI_CODE_MAX_STEPS, min_value=1)
MAX_SIZE = env_int("SV_AI_CODE_MAX_SIZE", _DEFAULT_AI_CODE_MAX_SIZE, min_value=1000)

CODE_KEY = "code"
RESULT_KEY = "result"
CALLS_KEY = "calls"
FLAGGED_KEY = "flagged"
LINE_NO_KEY = "line"
OUTPUTS_KEY = "outputs"
_NOTE_KEY = "note"
_TO_RESULT = "assign what comes back to `result`"
# what tools_engine.must_read catches
_MUST_READ = "errored, failed, was refuted, was cut short (`truncated`, `cancelled`) or carries a `note`"
_NO_RESULT_NOTE = f"nothing returned: {_TO_RESULT}"
# code mode: a script's function called directly
SCRIPT_ONLY_DETAIL = f"{{name}} is a {SCRIPT_TOOL_NAME} function: call it from a script"
_NOT_PLAIN_DETAIL = "result must be plain data: numbers, strings, lists, dicts"

SCRIPT_REJECTED_ERROR = "script_rejected"
SCRIPT_FAILED_ERROR = "script_failed"
SCRIPT_BUDGET_ERROR = "script_budget"

_FILENAME = "<script>"
# a ```python fence around the source; the opening one keeps its line so
# errors name the script's own lines
_OPEN_FENCE_RE = re.compile(r"^\s*```[a-z]*[ \t]*(?=\n)")
_CLOSE_FENCE_RE = re.compile(r"\n\s*```\s*$")
_SOURCE_MAX_CHARS = 4000
_INT_MAX_BITS = 256
_FSTRING_MAX_FIELDS = 20
_ROUND_MAX_DIGITS = 20

_TICK = "__tick"
_BINOP = "__binop"
_CHECK = "__check"

_BINOPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
}
_BINOP_NAMES = {op: op.__name__ for op in _BINOPS}
_BINOP_BY_NAME = {name: _BINOPS[op] for op, name in _BINOP_NAMES.items()}

_ALLOWED_NODES = frozenset({
    ast.Module, ast.Expr, ast.Assign, ast.AugAssign, ast.If, ast.For,
    ast.Break, ast.Continue, ast.Pass,
    ast.Compare, ast.BoolOp, ast.UnaryOp, ast.BinOp, ast.IfExp, ast.Call,
    ast.keyword, ast.Name, ast.Constant, ast.List, ast.Tuple, ast.Dict,
    ast.Subscript, ast.Slice, ast.ListComp, ast.DictComp, ast.comprehension,
    ast.JoinedStr, ast.FormattedValue,
    ast.Load, ast.Store, ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
    ast.Is, ast.IsNot,
    *_BINOPS,
})
_CONSTANT_TYPES = (str, int, float, bool, type(None))
_ATTRIBUTE_HINT = (
    "attributes and methods are not allowed: use the helpers, e.g. get(d, k), "
    "and xs = xs + [x] for append"
)
_REJECTION_HINTS = {
    ast.GeneratorExp: "generator expressions are not allowed: use a list comprehension [...]",
    ast.Attribute: _ATTRIBUTE_HINT,
    ast.Return: f"return is not allowed: {_TO_RESULT}",
    ast.FunctionDef: "def is not allowed: write the steps at the top level",
    ast.SetComp: "sets are not allowed: use a list or dict",
    ast.Set: "sets are not allowed: use a list or dict",
}


# chains, tries follow-ups until one is kept, returns only the fields
# the model reads
NARRATOR_EXAMPLE = """\
Example:
t = top_moves(moves=['Rxh7', 'Qh3', 'Bd3'])
ranked = [[c['move_san'], c['score_text']] for c in get(t, 'candidates', [])]
follow = {'Rxh7': ['Qh5+', 'Qh6', 'Bd3'], 'Qh3': ['Rxh7', 'Qh6']}
tried = []
for c in get(t, 'candidates', [])[:2]:
    m = c['move_san']
    idea = m + ' attack'
    r = play_out(idea=idea, move=m)
    if not get(r, 'failed') and not get(r, 'error'):
        for nxt in get(follow, m, []):
            step = play_out(idea=idea, move=nxt)
            if not get(step, 'failed') and not get(step, 'error'):
                r = step
                break
    after = get(r, 'eval_after', {})
    tried = tried + [{'line': get(r, 'line'), 'score': get(after, 'score_text'),
                      'failed': get(r, 'failed'), 'best': get(r, 'engine_best')}]
result = {'ranked': ranked, 'tried': tried}"""


# the verifier's: tests the best reply and others, stops at a refutation
VERIFIER_EXAMPLE = """\
Example (fen: the position after the move under test):
best = get(analyze(fen='6k1/5ppp/2n5/8/8/8/5PPP/3R2K1 w - - 0 1'), 'bestmove')
tests = []
for reply in [best, 'Kf1']:
    r = test_aim(reply=reply)
    tests = tests + [{'reply': get(r, 'reply'), 'sound': get(r, 'sound'),
                      'refuted': get(r, 'refuted'), 'line': get(r, 'line'),
                      'reason': get(r, 'reason')}]
    if get(r, 'refuted') or get(r, 'error'):
        break
result = tests"""


def script_api(apis: Iterable[ToolSpec], example: str) -> str:
    """The functions only a script can call, for the system prompt: args,
    result shape and usage notes up front, since no card follows a
    script's calls."""
    lines = ["run_script functions:", f"Moves:{MOVE_NOTATION_CONSTRAINT}", example]
    for spec in apis:
        schema = spec.wire_schema()
        props = schema.get("properties", {})
        required = set(schema.get("required", ()))
        summary = spec.script_description or spec.description
        lines.append(f"- {spec.name}({', '.join(props)}): {summary}")
        for arg, prop in props.items():
            kind = prop.get("type", "")
            if kind == "array":
                kind = f"list of {prop.get('items', {}).get('type', 'value')}"
            optional = "" if arg in required else ", optional"
            about = prop.get("description", "").replace(MOVE_NOTATION_CONSTRAINT, "")
            lines.append(f"    {arg} ({kind}{optional}): {about}")
        if spec.returns:
            lines.append(f"    returns: {spec.returns}")
        if note := spec.card if spec.script_note is None else spec.script_note:
            lines.append(f"    notes: {note}")
    return "\n".join(lines)


async def unreachable(input_: dict, *, cancel_token: Any = None) -> dict:
    """run_script's registry entry: the agent loop runs scripts itself"""
    raise RuntimeError(f"{SCRIPT_TOOL_NAME} runs only in the agent loop")


class ScriptError(Exception):
    def __init__(self, kind: str, detail: str, line: int | None = None) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.line = line


class _HarnessError(Exception):
    """a failure in the harness under a tool call: not the script's"""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


def _rejected(node: ast.AST, detail: str, line: int | None = None) -> ScriptError:
    return ScriptError(SCRIPT_REJECTED_ERROR, detail, getattr(node, "lineno", line))


def _budget(detail: str) -> ScriptError:
    return ScriptError(SCRIPT_BUDGET_ERROR, detail)


_CONTAINERS = (list, tuple, dict)
_TOO_LARGE = f"value too large (over {MAX_SIZE} items/characters)"
# the memo keeps every container measured alive: cap their items run-wide
_RUN_MAX_ITEMS = 10 * MAX_SIZE
_RUN_TOO_LARGE = f"the script built too much (over {_RUN_MAX_ITEMS} items in all)"


@dataclass(slots=True)
class _Sizes:
    """container id -> (container, expanded size) for the running script;
    holding the container keeps its id unique. Script values never change
    once built, so a size measured once stays true and each new value costs
    only its own items."""
    memo: dict[int, tuple[Any, int]] = field(default_factory=dict)
    items: int = 0


_SIZES: ContextVar[_Sizes | None] = ContextVar("script_sizes", default=None)
# what the running script printed: it stands in for an unset `result`
_PRINTED: ContextVar[list | None] = ContextVar("script_printed", default=None)


def _print(*args: Any) -> None:
    printed = _PRINTED.get()
    if printed is not None:
        printed.append(_check_size(list(args)) if len(args) != 1 else args[0])


def _leaf_size(v: Any) -> int:
    if isinstance(v, str):
        return 1 + len(v)
    if isinstance(v, int) and v.bit_length() > _INT_MAX_BITS:
        raise _budget(f"number too large (over {_INT_MAX_BITS} bits)")
    return 1


def _items(v: Any) -> list:
    return [*v.keys(), *v.values()] if isinstance(v, dict) else list(v)


def _size(value: Any) -> int:
    """`value`'s expanded size, shared parts counted each time; raises once
    over MAX_SIZE."""
    if not isinstance(value, _CONTAINERS):
        size = _leaf_size(value)
        if size > MAX_SIZE:
            raise _budget(_TOO_LARGE)
        return size
    sizes = _SIZES.get() or _Sizes()
    memo = sizes.memo
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        v, items_done = stack.pop()
        if id(v) in memo:
            continue
        items = _items(v)
        if not items_done:
            # post-order: its items are measured before it
            stack.append((v, True))
            stack.extend((c, False) for c in items if isinstance(c, _CONTAINERS))
            continue
        sizes.items += len(items)
        if sizes.items > _RUN_MAX_ITEMS:
            raise _budget(_RUN_TOO_LARGE)
        total = 1
        for c in items:
            total += memo[id(c)][1] if isinstance(c, _CONTAINERS) else _leaf_size(c)
            if total > MAX_SIZE:
                raise _budget(_TOO_LARGE)
        memo[id(v)] = (v, total)
    return memo[id(value)][1]


def _check_size(value: Any) -> Any:
    _size(value)
    return value


def _binop(name: str, a: Any, b: Any) -> Any:
    if name == "Mod" and isinstance(a, str):
        raise ScriptError(SCRIPT_FAILED_ERROR, "% formatting is not available: use an f-string")
    if name == "Mult":
        seqs = (str, list, tuple)
        seq, n = (a, b) if isinstance(a, seqs) else (b, a)
        if isinstance(seq, seqs) and isinstance(n, int) and n > 0 and _size(seq) * n > MAX_SIZE:
            raise _budget(_TOO_LARGE)
    return _check_size(_BINOP_BY_NAME[name](a, b))


def _plain(value: Any, *, allow_nan: bool) -> Any:
    """A deep copy of `value` as JSON data; raises on anything else."""
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=allow_nan))


def _get(container: Any, key: Any, default: Any = None) -> Any:
    if isinstance(container, dict):
        return container.get(key, default) if _hashable(key) else default
    if isinstance(container, (list, tuple, str)) and isinstance(key, int):
        return container[key] if -len(container) <= key < len(container) else default
    return default


def _hashable(key: Any) -> bool:
    try:
        hash(key)
    except TypeError:
        return False
    return True


def _range(*args: int) -> range:
    # no loop runs longer: a longer range only builds what can't be used
    r = range(*args)
    if len(r) > MAX_STEPS:
        raise _budget(f"range too long (over {MAX_STEPS})")
    return r


def _round(x: Any, ndigits: int | None = None) -> Any:
    if ndigits is not None and isinstance(ndigits, int) and abs(ndigits) > _ROUND_MAX_DIGITS:
        raise ScriptError(SCRIPT_FAILED_ERROR, f"round: ndigits must be within -{_ROUND_MAX_DIGITS}..{_ROUND_MAX_DIGITS}")
    return round(x) if ndigits is None else round(x, ndigits)


def _checked(fn: Callable[..., Any], *, one_arg: bool = False) -> Callable[..., Any]:
    """`fn` with its result size-checked; `one_arg`: no base, start, etc."""
    @functools.wraps(fn, updated=())
    def call(*args: Any, **kwargs: Any) -> Any:
        if one_arg and (len(args) != 1 or kwargs):
            raise TypeError(f"{fn.__name__}() takes exactly one argument")
        return _check_size(fn(*args, **kwargs))
    return call


_NO_KEYWORDS: frozenset[str] = frozenset()
# name -> (function, the keywords a call may pass)
_HELPERS: dict[str, tuple[Callable[..., Any], frozenset[str]]] = {
    "len": (len, _NO_KEYWORDS),
    "min": (_checked(min), frozenset({"default"})),
    "max": (_checked(max), frozenset({"default"})),
    "abs": (abs, _NO_KEYWORDS),
    "round": (_round, _NO_KEYWORDS),
    "int": (_checked(int, one_arg=True), _NO_KEYWORDS),
    "float": (_checked(float, one_arg=True), _NO_KEYWORDS),
    "str": (_checked(str, one_arg=True), _NO_KEYWORDS),
    "bool": (bool, _NO_KEYWORDS),
    "list": (_checked(list), _NO_KEYWORDS),
    "dict": (_checked(dict), _NO_KEYWORDS),
    "sorted": (_checked(sorted), frozenset({"reverse"})),
    "sum": (_checked(sum, one_arg=True), _NO_KEYWORDS),
    "any": (any, _NO_KEYWORDS),
    "all": (all, _NO_KEYWORDS),
    "range": (_range, _NO_KEYWORDS),
    "enumerate": (enumerate, _NO_KEYWORDS),
    "zip": (zip, _NO_KEYWORDS),
    "get": (_get, frozenset({"default"})),
    "print": (_print, _NO_KEYWORDS),
}


_SCRIPT_TOOL_CARD = (
    "The result carries `result`, `calls` (tool calls made) and `flagged`: "
    f"every call that {_MUST_READ}, with its reason. A script error "
    "names its line and carries `outputs`, every call made before it: "
    "those calls stand."
)

SCRIPT_TOOL_SPEC = ToolSpec(
    name=SCRIPT_TOOL_NAME,
    description=(
        "Run a short Python script (at most "
        f"{_SOURCE_MAX_CHARS} characters) that calls the run_script functions "
        "listed in the system prompt and branches on their results, all in "
        "one step; they are reachable only from a script. Call one by name "
        "with keyword args; it returns a dict (any call may instead return "
        "{error, detail}). What you assign to `result` comes back, with the "
        f"call count and every call that {_MUST_READ}. "
        f"Helpers: {', '.join(_HELPERS)}; get(d, key, default) reads a "
        "key or index that may be missing. The Python subset: assignment, "
        "if/elif/else, for, list and dict comprehensions, f-strings, "
        "+ - * / // %, comparisons, d['key'] reads. No attributes or methods "
        "(get(d, k), not d.get(k)), imports, def, lambda, while, try, "
        "generator expressions, key=, return, or item assignment: "
        "build a new list or dict instead (xs = xs + [x]), and don't reuse a "
        "function's name as a variable. Write the steps at the top level, "
        "never inside a def, and never write comments. At most "
        f"{MAX_CALLS} tool calls and {MAX_STEPS} loop steps per script."
    ),
    input_schema=object_schema(
        {CODE_KEY: string_prop("The script's Python source.")},
        required=[CODE_KEY],
    ),
    card=_SCRIPT_TOOL_CARD,
)


class _Validator(ast.NodeVisitor):
    """Default deny: every node type must be whitelisted, plus per-field
    rules the node types alone don't cover."""

    def __init__(self, tool_names: frozenset[str]) -> None:
        self._tools = tool_names
        self._reserved = tool_names | _HELPERS.keys()
        # Name nodes standing as a call's function: the only place a
        # reserved name may appear
        self._callees: set[int] = set()
        # operator nodes carry no line: they report their expression's
        self._line: int | None = None

    def generic_visit(self, node: ast.AST) -> None:
        if type(node) not in _ALLOWED_NODES:
            name = type(node).__name__
            detail = _REJECTION_HINTS.get(type(node), f"{name} is not allowed")
            raise _rejected(node, detail, self._line)
        line = self._line
        self._line = getattr(node, "lineno", line)
        super().generic_visit(node)
        self._line = line

    def visit_Name(self, node: ast.Name) -> None:
        if node.id.startswith("_") and node.id != "_":
            raise _rejected(node, f"names can't start with '_': {node.id}")
        if node.id in self._reserved and id(node) not in self._callees:
            raise _rejected(node, f"{node.id} can only be called")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if not isinstance(node.value, _CONSTANT_TYPES):
            raise _rejected(node, f"{type(node.value).__name__} constants are not allowed")
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._check_target(target)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if not isinstance(node.target, ast.Name):
            raise _rejected(node, "only a plain name can be updated in place")
        self._check_target(node.target)
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self._check_target(node.target)
        self.generic_visit(node)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        if node.is_async:
            raise _rejected(node.target, "async comprehensions are not allowed")
        self._check_target(node.target)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if not isinstance(node.ctx, ast.Load):
            raise _rejected(node, "item assignment is not allowed: build a new list or dict")
        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        fields = [v for v in node.values if isinstance(v, ast.FormattedValue)]
        if len(fields) > _FSTRING_MAX_FIELDS:
            raise _rejected(node, f"at most {_FSTRING_MAX_FIELDS} fields per f-string")
        self.generic_visit(node)

    def visit_FormattedValue(self, node: ast.FormattedValue) -> None:
        if node.format_spec is not None:
            raise _rejected(node, "f-string format specs are not allowed")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute):
            raise _rejected(node, _ATTRIBUTE_HINT)
        if isinstance(func, ast.Name) and func.id not in self._reserved:
            raise _rejected(node, (
                f"{func.id} is not a script function: call your other tools "
                "directly, outside the script; a script calls only the listed "
                "functions and helpers"
            ))
        if not isinstance(func, ast.Name):
            raise _rejected(node, "only the listed functions and helpers can be called")
        self._callees.add(id(func))
        if any(kw.arg is None for kw in node.keywords):
            raise _rejected(node, "** arguments are not allowed")
        if func.id in self._tools:
            if node.args:
                raise _rejected(node, f"{func.id}: pass its args as keywords")
        else:
            bad = [kw.arg for kw in node.keywords if kw.arg not in _HELPERS[func.id][1]]
            if bad:
                raise _rejected(node, f"{func.id}: keyword not allowed: {bad[0]}")
        self.generic_visit(node)

    def _check_target(self, target: ast.AST) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._check_target(elt)
        elif not isinstance(target, ast.Name):
            raise _rejected(target, "assign to plain names only")
        elif target.id in self._reserved:
            raise _rejected(target, f"{target.id} is a function's name: use another name")


def _call(name: str, *args: ast.expr) -> ast.Call:
    return ast.Call(func=ast.Name(id=name, ctx=ast.Load()), args=list(args), keywords=[])


class _MethodGet(ast.NodeTransformer):
    """Runs before the validator: d.get(k), the form models reach for,
    becomes the helper's get(d, k)."""

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "get":
            return node
        helper = ast.copy_location(ast.Name(id="get", ctx=ast.Load()), func)
        return ast.copy_location(
            ast.Call(func=helper, args=[func.value, *node.args], keywords=node.keywords), node,
        )


class _Rewriter(ast.NodeTransformer):
    """Runs after the validator: awaits tool calls, routes arithmetic and
    new values through the size check, ticks every loop step."""

    def __init__(self, tool_names: frozenset[str]) -> None:
        self._tools = tool_names

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id in self._tools:
            return ast.copy_location(ast.Await(value=node), node)
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        op = ast.Constant(_BINOP_NAMES[type(node.op)])
        return ast.copy_location(_call(_BINOP, op, node.left, node.right), node)

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        self.generic_visit(node)
        name = node.target.id  # validator: a plain name
        op = ast.Constant(_BINOP_NAMES[type(node.op)])
        value = _call(_BINOP, op, ast.Name(id=name, ctx=ast.Load()), node.value)
        assign = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=value)
        return ast.copy_location(assign, node)

    def _checked(self, node: ast.expr) -> ast.AST:
        self.generic_visit(node)
        return ast.copy_location(_call(_CHECK, node), node)

    def _checked_if_built(self, node: ast.List | ast.Tuple) -> ast.AST:
        # a target (`a, b = ...`) builds nothing
        return self._checked(node) if isinstance(node.ctx, ast.Load) else self.generic_visit(node)

    visit_List = visit_Tuple = _checked_if_built
    visit_Dict = visit_ListComp = visit_DictComp = visit_JoinedStr = _checked

    def visit_comprehension(self, node: ast.comprehension) -> ast.AST:
        self.generic_visit(node)
        node.ifs.insert(0, _call(_TICK))
        return node

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, ast.Expr(_call(_TICK)))
        return node


def compile_script(source: Any, tool_names: frozenset[str]):
    """The script's code object; raises ScriptError(script_rejected)."""
    if not isinstance(source, str) or not source.strip():
        raise ScriptError(SCRIPT_REJECTED_ERROR, f"{CODE_KEY} must be non-empty Python source")
    if len(source) > _SOURCE_MAX_CHARS:
        raise ScriptError(SCRIPT_REJECTED_ERROR, f"script too long (over {_SOURCE_MAX_CHARS} characters)")
    try:
        unfenced = _CLOSE_FENCE_RE.sub("", _OPEN_FENCE_RE.sub("", source))
        tree = _MethodGet().visit(ast.parse(textwrap.dedent(unfenced), _FILENAME))
        _Validator(tool_names).visit(tree)
        tree = ast.fix_missing_locations(_Rewriter(tool_names).visit(tree))
        return compile(
            tree, _FILENAME, "exec",
            flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, dont_inherit=True,
        )
    except SyntaxError as exc:
        raise ScriptError(SCRIPT_REJECTED_ERROR, f"syntax error: {exc.msg}", exc.lineno) from None
    except (RecursionError, MemoryError):
        raise ScriptError(SCRIPT_REJECTED_ERROR, "script too deeply nested") from None
    except ValueError as exc:
        raise ScriptError(SCRIPT_REJECTED_ERROR, f"invalid script: {exc}") from None


# (tool name, kwargs) -> the tool's result, through the loop's per-call path
CallTool = Callable[[str, dict], Awaitable[dict]]


@dataclass(slots=True)
class _Run:
    call_tool: CallTool
    calls: int = 0
    steps: int = 0
    # every call made: {tool, input, output}
    made: list[dict] = field(default_factory=list)

    def tick(self) -> bool:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise _budget(f"over {MAX_STEPS} loop steps")
        return True

    def tool(self, name: str) -> Callable[..., Awaitable[Any]]:
        async def call(**kwargs: Any) -> Any:
            if self.calls >= MAX_CALLS:
                raise _budget(f"over {MAX_CALLS} tool calls")
            self.calls += 1
            try:
                args = _plain(kwargs, allow_nan=False)
            except (TypeError, ValueError):
                raise ScriptError(SCRIPT_FAILED_ERROR, f"{name}: args must be plain values") from None
            try:
                output = await self.call_tool(name, args)
                # a deep copy: the loop keeps the original (dedup, replay)
                output = _plain(output, allow_nan=True)
            except Exception as exc:
                raise _HarnessError(exc) from exc
            self.made.append({"tool": name, "input": args, "output": output})
            return _check_size(output)
        return call

    def namespace(self, tool_names: frozenset[str]) -> dict[str, Any]:
        ns: dict[str, Any] = {"__builtins__": {}}
        ns.update({name: fn for name, (fn, _) in _HELPERS.items()})
        ns.update({_TICK: self.tick, _BINOP: _binop, _CHECK: _check_size})
        ns.update({name: self.tool(name) for name in tool_names})
        return ns


def _script_line(exc: BaseException) -> int | None:
    line = None
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == _FILENAME:
            line = tb.tb_lineno
        tb = tb.tb_next
    return line


_UNSET = object()


async def execute_script(source: Any, call_tool: CallTool, tool_names: frozenset[str]) -> dict:
    """Run `source`; returns what the model reads. Harness failures under
    a tool call (and cancellation) propagate as they would from the call."""
    try:
        code = compile_script(source, tool_names)
    except ScriptError as exc:
        return _error_payload(exc, exc.line, calls=0)
    run = _Run(call_tool)
    ns = run.namespace(tool_names)
    error: ScriptError | None = None
    line = None
    sizes = _SIZES.set(_Sizes())
    printed_token = _PRINTED.set(printed := [])
    try:
        pending = eval(code, ns)
        if inspect.iscoroutine(pending):
            await pending
    except _HarnessError as exc:
        raise exc.original from None
    except ScriptError as exc:
        error, line = exc, _script_line(exc)
    except Exception as exc:
        error = ScriptError(SCRIPT_FAILED_ERROR, f"{type(exc).__name__}: {exc}")
        line = _script_line(exc)
    finally:
        _SIZES.reset(sizes)
        _PRINTED.reset(printed_token)
    result = ns.get(RESULT_KEY, _UNSET)
    if result is _UNSET and printed:
        result = printed[0] if len(printed) == 1 else printed
    if result is not _UNSET:
        try:
            result = _plain(result, allow_nan=False)
        except (TypeError, ValueError):
            result = _UNSET
            if not error:
                error, line = ScriptError(SCRIPT_FAILED_ERROR, _NOT_PLAIN_DETAIL), None
    out = _error_payload(error, line, run.calls) if error else {CALLS_KEY: run.calls}
    if error:
        # the calls made before it stand: the model reads what they did
        if run.made:
            out[OUTPUTS_KEY] = run.made
    elif flagged := [
        {"tool": m["tool"], "input": m["input"], **report}
        for m in run.made if (report := must_read(m["output"])) is not None
    ]:
        out[FLAGGED_KEY] = flagged
    if result is not _UNSET:
        out[RESULT_KEY] = result
    elif not error:
        out[RESULT_KEY] = None
        out[_NOTE_KEY] = _NO_RESULT_NOTE
    return out


def _error_payload(error: ScriptError, line: int | None, calls: int) -> dict:
    out = {ERROR_KEY: error.kind, DETAIL_KEY: error.detail, CALLS_KEY: calls}
    if line is not None:
        out[LINE_NO_KEY] = line
    return out
