"""Engine registry: persistent list of UCI engines the user has registered.

Storage: a single JSON file under the per-instance user config dir
(see ``app_config_dir``).

The registry is in-memory once loaded; mutations are written back atomically.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

import chess.engine

from . import app_config_dir, is_windows
from ._atomic import atomic_write_json
from .engine_tmp import cleanup_spawn_dir, temp_env, try_create_spawn_dir
from .env_utils import env_float, env_path
from .error_detail import CODE_KEY, MESSAGE_KEY, error_detail

log = logging.getLogger(__name__)

_REGISTRY_FILENAME = "engines.json"
_REGISTRY_JSON_INDENT = 2
_KEY_ENGINES = "engines"
_KEY_SELECTED_ID = "selected_id"
_ENGINE_ID_HEX_CHARS = 12
# Numbering for a deduplicated name: "Name", then "Name (2)", "Name (3)", ...
_FIRST_DUP_SUFFIX = 2


def default_registry_path() -> Path:
    """Path to the persisted engine registry.

    ``SV_ENGINE_REGISTRY_PATH`` overrides the default (tests, isolated
    deployments). Defaults to platform user-config dir."""
    return env_path("SV_ENGINE_REGISTRY_PATH", app_config_dir() / _REGISTRY_FILENAME)


# UCI option names the app sets itself (engine defaults, tournaments).
UCI_OPT_THREADS = "Threads"
UCI_OPT_HASH = "Hash"
UCI_OPT_SYZYGY_PATH = "SyzygyPath"
UCI_OPT_PONDER = "Ponder"
UCI_OPT_OWNBOOK = "OwnBook"
UCI_OPT_MULTIPV = "MultiPV"

# UCI options the engine manages itself; rendering them in our dialog is
# either pointless or actively harmful. Lower-case for case-insensitive match.
# MultiPV is managed too, but the probe reports it for pop_multipv_max.
_HIDDEN_OPTIONS = {UCI_OPT_PONDER.lower(), "uci_chess960", "uci_variant", "uci_analysemode"}

_DEFAULT_PROBE_TIMEOUT_SEC = 10.0
_MIN_PROBE_TIMEOUT_SEC = 0.05
_PROBE_TIMEOUT_ENV = "SV_ENGINE_PROBE_TIMEOUT_SEC"

# Probe error codes (``error_detail`` shape).
_ERR_NOT_UCI = "engine_not_uci"
_ERR_PROBE_FAILED = "engine_probe_failed"

_NUL = "\x00"


def _probe_timeout_sec() -> float:
    # Read per call so tests can shorten it via the env.
    return env_float(
        _PROBE_TIMEOUT_ENV, _DEFAULT_PROBE_TIMEOUT_SEC, min_value=_MIN_PROBE_TIMEOUT_SEC,
    )


def _popen_kwargs(env: dict[str, str] | None, tmp_dir: Path | None = None) -> dict:
    """Build popen kwargs shared by probe_engine and EngineSupervisor.spawn.

    Overlays *env* on the parent process environment (never wipes it);
    points TMP/TEMP/TMPDIR at *tmp_dir* (user *env* wins on conflict);
    adds CREATE_NO_WINDOW on Windows so the engine subprocess does not
    flash a console window.
    """
    out: dict = {}
    merged: dict[str, str] = {}
    if tmp_dir is not None:
        merged.update(temp_env(tmp_dir))
    if env:
        merged.update(env)
    if merged:
        out["env"] = {**os.environ, **merged}
    if is_windows():
        out["creationflags"] = subprocess.CREATE_NO_WINDOW
    return out


def _classify_probe_exception(exc: BaseException) -> dict:
    """Map a spawn/handshake exception to a {code, message} pair, cross-platform.

    Classification is by exception type so the caller never has to parse
    platform-specific text like "WinError 193" or "Exec format error" --
    both reach us as plain OSError.
    """
    if isinstance(exc, FileNotFoundError):
        return error_detail("engine_path_not_found", "Engine file not found.")
    if isinstance(exc, PermissionError):
        return error_detail("engine_permission_denied", "Permission denied launching the engine.")
    if isinstance(exc, chess.engine.EngineError):
        return error_detail(_ERR_NOT_UCI, "Engine did not respond as a UCI engine.")
    if isinstance(exc, OSError):
        return error_detail(
            "engine_not_launchable",
            "Could not launch engine (file is not a runnable program for this system).",
        )
    return error_detail(_ERR_PROBE_FAILED, "Could not probe engine.")


async def probe_engine(
    engine_path: str,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str | None, dict[str, dict], dict | None]:
    """Briefly spawn the engine; return (uci_id_name, option_schema, error).

    `args` and `env` mirror the launch settings stored on the engine -- we
    probe with the same launch profile that will run the engine in earnest,
    so option discovery reflects flags / env vars that gate UCI options.
    `env` is overlaid on top of the parent process environment (the user
    can override or add, never wipe inherited vars).

    `option_schema` is a {name: {type, default, min?, max?, vars?}} dict,
    skipping engine-managed options (ponder, etc.) except MultiPV, which
    callers split off with pop_multipv_max. `uci_id_name`
    is what the engine announces via UCI `id name`; "" when the handshake
    succeeded but the engine announced no name, None only on probe failure.
    `error` is None on success, or a structured ``{code, message}`` dict
    with a short user-facing reason -- callers surface ``message`` to the
    UI directly. Classification is by exception type, not platform text.
    Best-effort: on any failure logs and returns (None, {}, error).
    """
    command: str | list[str] = [engine_path, *args] if args else engine_path
    # Probe never raises: a filesystem hiccup here must not fail the
    # endpoint -- degrade to no temp-dir injection instead.
    tmp_dir = try_create_spawn_dir("probe")
    popen_kwargs = _popen_kwargs(env, tmp_dir)
    timeout = _probe_timeout_sec()
    try:
        transport, engine = await asyncio.wait_for(
            chess.engine.popen_uci(command, **popen_kwargs), timeout=timeout,
        )
    except asyncio.TimeoutError:
        cleanup_spawn_dir(tmp_dir)
        # Process spawned but never completed the UCI handshake. wait_for
        # has already cancelled the inner task; python-chess kills the
        # subprocess on cancellation. Return a friendly classification
        # instead of hanging the caller.
        log.warning("probe handshake timed out for %s (%.2fs)", engine_path, timeout)
        return None, {}, error_detail(
            _ERR_NOT_UCI, "Engine did not respond to UCI handshake (timeout).",
        )
    except Exception as e:
        cleanup_spawn_dir(tmp_dir)
        err = _classify_probe_exception(e)
        # Classified failures are routine: legacy broken entries get re-probed
        # on every GET /engines, full tracebacks just spam the log. Unknown
        # exception types stay at ERROR -- those are real bug signals.
        if err[CODE_KEY] == _ERR_PROBE_FAILED:
            log.error("could not spawn %s for probe", engine_path, exc_info=True)
        else:
            log.warning("probe failed for %s: %s", engine_path, err[MESSAGE_KEY])
        return None, {}, err
    try:
        uci_name = engine.id.get("name") or ""
        schema: dict[str, dict] = {}
        for name, opt in engine.options.items():
            if name.lower() in _HIDDEN_OPTIONS:
                continue
            entry: dict = {"type": opt.type, "default": opt.default}
            if opt.min is not None:
                entry["min"] = opt.min
            if opt.max is not None:
                entry["max"] = opt.max
            if opt.var:
                entry["vars"] = list(opt.var)
            schema[name] = entry
        return uci_name, schema, None
    finally:
        try:
            await engine.quit()
        except (chess.engine.EngineTerminatedError, RuntimeError, BrokenPipeError):
            pass
        transport.close()
        cleanup_spawn_dir(tmp_dir)


@dataclass
class Engine:
    id: str
    name: str
    path: str
    # UCI `id name` captured at last successful probe; "" if the engine
    # announced none, None if never probed. Backs the dialog's Reset.
    uci_name: str | None = None
    # User-overridden UCI options. Only entries that differ from the engine's
    # advertised default are stored, so the per-engine dialog's "Defaults"
    # button can be honored unambiguously.
    options: dict[str, str | int | bool] = field(default_factory=dict)
    # Cached UCI option list captured at registration. Schema entries:
    #   {name: {type, default, min?, max?, vars?}}
    # type: "spin" | "combo" | "check" | "string" | "button"
    option_schema: dict[str, dict] = field(default_factory=dict)
    # Max MultiPV lines from the last probe; 0 = no MultiPV, None = not
    # probed for it yet (entries that predate it, or a new binary).
    multipv_max: int | None = None
    # Extra command-line argv passed to the engine on launch. One literal
    # argv element per list entry -- no shell parsing.
    args: list[str] = field(default_factory=list)
    # Per-engine environment overrides. Overlaid on top of the parent
    # process env at spawn time (parent env is always inherited).
    env: dict[str, str] = field(default_factory=dict)
    # Approximate logistic Elo (e.g. from CCRL/CEGT). Display-only:
    # anchors tournament ordo fits; never affects play or drift checks.
    rating: int | None = None

    @staticmethod
    def new(
        name: str,
        path: str,
        options: dict | None = None,
        option_schema: dict | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        uci_name: str | None = None,
        rating: int | None = None,
        multipv_max: int | None = None,
    ) -> Engine:
        return Engine(
            id=uuid.uuid4().hex[:_ENGINE_ID_HEX_CHARS],
            name=name,
            path=path,
            uci_name=uci_name,
            options=options or {},
            option_schema=option_schema or {},
            multipv_max=multipv_max,
            args=list(args or []),
            env=dict(env or {}),
            rating=rating,
        )


def multipv_cap(engine, want: int) -> int:
    """`want` lines capped by the engine's MultiPV max; 0 when it has no
    MultiPV option or the cap leaves a single line."""
    opt = engine.options.get(UCI_OPT_MULTIPV)
    if opt is None:
        return 0
    lines = want if opt.max is None else min(want, opt.max)
    return lines if lines > 1 else 0


# MultiPV declared without a max: no cap, as analysis treats it.
MULTIPV_UNBOUNDED = 2**31 - 1


def pop_multipv_max(schema: dict[str, dict]) -> int:
    """Take the probe's MultiPV entry out of `schema` (engine-managed, so
    never a dialog option) and return its max lines; 0 when it has none."""
    for name in list(schema):
        if name.lower() == UCI_OPT_MULTIPV.lower():
            top = schema.pop(name).get("max")
            return MULTIPV_UNBOUNDED if top is None else int(top)
    return 0


# Sentinel for update() kwargs where None is a meaningful value
# (e.g. rating=None clears the rating; UNSET leaves it untouched).
UNSET: object = object()


class EngineNotFoundError(KeyError):
    pass


class DuplicateEngineError(ValueError):
    pass


class InvalidLaunchProfileError(ValueError):
    """Raised when ``args``/``env`` would be unspawnable (NUL bytes, blank
    or ``=``-bearing env keys, non-string values).

    Enforced at the registry boundary so a hand-edited ``engines.json``
    can't ship malformed values that only blow up at probe/spawn time.
    """


_ENV_KEY_FORBIDDEN_CHARS = ("=", _NUL, "\n", "\r")


def validate_launch_profile(
    args: list[str] | None, env: dict[str, str] | None,
) -> None:
    """Raise ``InvalidLaunchProfileError`` if args/env are unspawnable.

    Same checks as the API layer, hoisted here so direct registry use
    (CLI, tests, manual edits via ``add``/``update``) can't bypass them.
    """
    if args is not None:
        for a in args:
            if not isinstance(a, str):
                raise InvalidLaunchProfileError("each arg must be a string")
            if _NUL in a:
                raise InvalidLaunchProfileError("arg contains NUL")
    if env is not None:
        for k, v in env.items():
            if not isinstance(k, str) or not k:
                raise InvalidLaunchProfileError(
                    "env key must be a non-empty string",
                )
            if any(c in k for c in _ENV_KEY_FORBIDDEN_CHARS):
                raise InvalidLaunchProfileError(
                    f"env key contains forbidden character: {k!r}",
                )
            if not isinstance(v, str):
                raise InvalidLaunchProfileError(
                    f"env value must be a string: {k}",
                )
            if _NUL in v:
                raise InvalidLaunchProfileError(f"env value contains NUL: {k}")


class EngineRegistry:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or default_registry_path()
        self._engines: dict[str, Engine] = {}
        self._selected_id: str | None = None
        self._loaded = False
        # Launch profiles whose probe failed this run (never persisted): the
        # lazy list probe skips them; an edited profile or a restart retries.
        self._failed_probes: set[tuple] = set()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def selected_id(self) -> str | None:
        self._ensure_loaded()
        # Stale id (engine removed externally) -> clear it.
        if self._selected_id and self._selected_id not in self._engines:
            self._selected_id = None
        return self._selected_id

    def select(self, engine_id: str | None) -> None:
        self._ensure_loaded()
        if engine_id is not None and engine_id not in self._engines:
            raise EngineNotFoundError(engine_id)
        self._selected_id = engine_id
        self._save()

    def load(self) -> None:
        if not self._path.exists():
            self._engines = {}
            self._selected_id = None
            self._loaded = True
            return
        with self._path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        engines: dict[str, Engine] = {}
        seen: set[str] = set()
        mutated = False
        for entry in data.get(_KEY_ENGINES, []):
            name = entry["name"]
            unique = self._dedup_name(name, seen)
            if unique != name:
                mutated = True
            seen.add(unique.casefold())
            args = list(entry.get("args", []) or [])
            env = dict(entry.get("env", {}) or {})
            engine_id = entry["id"]
            try:
                validate_launch_profile(args, env)
            except InvalidLaunchProfileError:
                # Don't refuse to load the whole registry over a bad
                # entry -- drop the launch profile and keep the engine
                # otherwise usable. The user can re-edit via the dialog.
                log.warning(
                    "engine %s: invalid launch profile in registry; dropping args/env",
                    engine_id,
                )
                args, env = [], {}
                mutated = True
            e = Engine(
                id=engine_id,
                name=unique,
                path=entry["path"],
                uci_name=entry.get("uci_name"),
                options=entry.get("options", {}),
                option_schema=entry.get("option_schema", {}),
                multipv_max=entry.get("multipv_max"),
                args=args,
                env=env,
                rating=entry.get("rating"),
            )
            engines[e.id] = e
        self._engines = engines
        self._selected_id = data.get(_KEY_SELECTED_ID)
        if self._selected_id and self._selected_id not in self._engines:
            self._selected_id = None
        self._loaded = True
        if mutated:
            self._save()

    @staticmethod
    def _dedup_name(desired: str, taken: set[str]) -> str:
        if desired.casefold() not in taken:
            return desired
        n = _FIRST_DUP_SUFFIX
        while f"{desired} ({n})".casefold() in taken:
            n += 1
        return f"{desired} ({n})"

    def _unique_name(self, desired: str, exclude_id: str | None = None) -> str:
        taken = {
            e.name.casefold()
            for eid, e in self._engines.items()
            if eid != exclude_id
        }
        return self._dedup_name(desired, taken)

    def _name_in_use(self, name: str, exclude_id: str | None = None) -> bool:
        cf = name.casefold()
        return any(
            e.name.casefold() == cf
            for eid, e in self._engines.items()
            if eid != exclude_id
        )

    def _save(self) -> None:
        payload = {
            _KEY_ENGINES: [asdict(e) for e in self._engines.values()],
            _KEY_SELECTED_ID: self._selected_id,
        }
        atomic_write_json(self._path, payload, indent=_REGISTRY_JSON_INDENT)

    def list(self) -> list[Engine]:
        self._ensure_loaded()
        return list(self._engines.values())

    def get(self, engine_id: str) -> Engine:
        self._ensure_loaded()
        try:
            return self._engines[engine_id]
        except KeyError as e:
            raise EngineNotFoundError(engine_id) from e

    def add(
        self,
        name: str,
        path: str,
        options: dict | None = None,
        option_schema: dict | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        auto_suffix: bool = False,
        uci_name: str | None = None,
        rating: int | None = None,
        multipv_max: int | None = None,
    ) -> Engine:
        self._ensure_loaded()
        validate_launch_profile(args, env)
        # Names are unique (case-insensitive). When the caller derived the
        # name (UCI id / basename), auto-suffix on collision; when the user
        # supplied it, raise so they can pick a different one.
        if self._name_in_use(name):
            if not auto_suffix:
                raise DuplicateEngineError(f"engine name already in use: {name}")
            name = self._unique_name(name)
        engine = Engine.new(
            name=name,
            path=path,
            options=options,
            option_schema=option_schema,
            args=args,
            env=env,
            uci_name=uci_name,
            rating=rating,
            multipv_max=multipv_max,
        )
        self._engines[engine.id] = engine
        self._save()
        return engine

    def update(
        self,
        engine_id: str,
        *,
        name: str | None = None,
        path: str | None = None,
        options: dict | None = None,
        option_schema: dict | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        uci_name: str | None = None,
        auto_suffix: bool = False,
        rating: int | None | object = UNSET,
        multipv_max: int | None | object = UNSET,
    ) -> Engine:
        self._ensure_loaded()
        validate_launch_profile(args, env)
        engine = self.get(engine_id)
        launch_changed = (
            (path is not None and path != engine.path)
            or (args is not None and list(args) != engine.args)
            or (env is not None and dict(env) != engine.env)
        )
        if name is not None:
            if name != engine.name and self._name_in_use(name, exclude_id=engine_id):
                if not auto_suffix:
                    raise DuplicateEngineError(f"engine name already in use: {name}")
                name = self._unique_name(name, exclude_id=engine_id)
            engine.name = name
        if path is not None:
            if path != engine.path and uci_name is None:
                # New binary: the cached UCI identity is stale; None makes
                # the client re-probe on next dialog open.
                engine.uci_name = None
            engine.path = path
        if options is not None:
            engine.options = options
        if option_schema is not None:
            engine.option_schema = option_schema
        if args is not None:
            engine.args = list(args)
        if env is not None:
            engine.env = dict(env)
        if uci_name is not None:
            engine.uci_name = uci_name
        if rating is not UNSET:
            engine.rating = rating
        if multipv_max is not UNSET:
            engine.multipv_max = multipv_max
        elif launch_changed:
            # A new launch profile's MultiPV support is unknown until the
            # next list probe.
            engine.multipv_max = None
        self._save()
        return engine

    @staticmethod
    def _launch_key(e: Engine) -> tuple:
        return (e.path, tuple(e.args), tuple(sorted(e.env.items())))

    def probe_failed(self, e: Engine) -> bool:
        """True when `e`'s current launch profile already failed a probe."""
        return self._launch_key(e) in self._failed_probes

    def mark_probe_failed(self, e: Engine) -> None:
        self._failed_probes.add(self._launch_key(e))

    def remove(self, engine_id: str) -> None:
        self._ensure_loaded()
        if engine_id not in self._engines:
            raise EngineNotFoundError(engine_id)
        del self._engines[engine_id]
        if self._selected_id == engine_id:
            self._selected_id = next(iter(self._engines), None)
        self._save()

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()


@dataclass
class ResolvedLaunch:
    """Launch profile for the active engine.

    `name` and `options` are None when resolved via the legacy
    ``settings.engine_path`` fallback (no registry entry). `path` is
    None when no engine is configured at all.
    """
    path: str | None
    name: str | None
    options: dict | None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    # Registry entry's probed MultiPV max (Engine.multipv_max semantics).
    multipv_max: int | None = None


def _launch_for(e: Engine) -> ResolvedLaunch:
    return ResolvedLaunch(
        path=e.path,
        name=e.name,
        options=dict(e.options or {}),
        args=list(e.args or []),
        env=dict(e.env or {}),
        multipv_max=e.multipv_max,
    )


def resolve_analysis(
    registry: EngineRegistry, settings,
) -> ResolvedLaunch:
    """Launch profile for the analysis engine.

    Prefers settings.analysis_engine_id when set; falls back to
    resolve_selected() (active HvE engine).
    """
    if settings.analysis_engine_id:
        try:
            return _launch_for(registry.get(settings.analysis_engine_id))
        except EngineNotFoundError:
            pass
    return resolve_selected(registry, settings)


def resolve_selected(
    registry: EngineRegistry, settings,
) -> ResolvedLaunch:
    """Launch profile for the active engine.

    Tries the registry's selected entry first; falls back to
    `settings.engine_path` (the legacy --engine flag). Returns an empty
    profile when nothing is configured.
    """
    if registry.selected_id:
        try:
            return _launch_for(registry.get(registry.selected_id))
        except EngineNotFoundError:
            pass
    if settings.engine_path:
        return ResolvedLaunch(path=str(settings.engine_path), name=None, options=None)
    return ResolvedLaunch(path=None, name=None, options=None)
