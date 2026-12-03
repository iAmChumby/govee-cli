"""Finding plug drivers: entry points, and drop-in files.

There is one mechanism for everyone. govee-cli's own drivers are registered in
``pyproject.toml`` under the group :data:`ENTRY_POINT_GROUP`, a pip-installed
package registers its own there, and a file in ``~/.config/govee-cli/drivers``
is imported directly. Keeping the built-ins on the same path means the
extension path is proven on every run: if entry-point loading breaks, Govee
plugs stop working too, which is the loud failure we want.

Three properties are deliberate:

- **Isolation.** A module that raises on import, a class declaring an API
  version this core does not speak, or a driver whose constructor blows up is
  recorded with its reason and skipped. Everything else still loads.
- **No silent second claimant.** A name claimed by two sources is refused for
  both, with an error naming both: the loader cannot know which one the user
  meant, so the only honest answer is to load neither and say why.
- **Drop-in files are code.** On POSIX a directory or file that is group- or
  world-writable, or not owned by the user, is refused before it is imported.
  The check runs against an injectable ``stat`` so it is testable off POSIX;
  the decision itself reads ``os.name`` at call time for the same reason.

Paths are read through :mod:`govee_cli.plugs.secrets` at call time, never
captured at import, so the test harness and the demo sidecar can repoint them.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import logging
import os
import pathlib
import re
import sys
import threading
import types
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from govee_cli.plugs import secrets as secrets_mod
from govee_cli.plugs.driver import DriverContext, DriverError, PlugDriver

if TYPE_CHECKING:  # pragma: no cover - imports only for annotations
    from govee_cli.config import GoveeConfig

ENTRY_POINT_GROUP = "govee_cli.plug_drivers"

# The interface versions this core speaks. A driver declaring anything else is
# refused rather than imported and called with a shape it does not know.
SUPPORTED_API_VERSIONS = frozenset({1})

# The private module name a drop-in is imported under. The stem is sanitised
# (a filename may contain ``-`` or start with a digit), and the prefix keeps a
# drop-in from shadowing a real module.
_DROPIN_MODULE_PREFIX = "govee_cli_dropin_"

_REQUIRED_METHODS = ("turn_on", "turn_off", "get_state")


@dataclass(frozen=True)
class LoadedDriver:
    """A driver that can be constructed.

    Attributes:
        name: The name it declared, which is also its registry key.
        cls: The class, not an instance: drivers are constructed once per name
            by :func:`instantiate`, after config and secrets are available.
        source: Where it came from — a path for a drop-in, a named entry point
            for an installed package. Shown by ``plug drivers`` so a user can
            tell two claimants apart.
    """

    name: str
    cls: type
    source: str

    @property
    def api_version(self) -> int:
        return int(cast(type[PlugDriver], self.cls).api_version)


@dataclass(frozen=True)
class FailedDriver:
    """A source that did not produce a usable driver, and why.

    ``name`` is set whenever the source got far enough to claim one, so
    :func:`instantiate` can answer "driver 'x' is not loaded: <reason>" instead
    of losing the reason at the top of a list.
    """

    source: str
    error: str
    name: str | None = None


@dataclass
class DriverRegistry:
    """The outcome of one discovery pass.

    Both halves are reported: a failure never disappears because something
    else loaded. ``loaded`` is keyed by driver name; order is discovery order.
    """

    loaded: dict[str, LoadedDriver] = field(default_factory=dict)
    failed: list[FailedDriver] = field(default_factory=list)


_REGISTRY: DriverRegistry | None = None
# Discovery imports code. Two threads racing it would import a drop-in twice
# (and could see a half-populated ``sys.modules``), so the cache is filled
# under a lock. The lock is never held by anything a driver calls.
_LOCK = threading.RLock()  # a drop-in calling get_registry() at import must not deadlock


def _entry_point_source(ep: importlib.metadata.EntryPoint) -> str:
    return f"entry point '{ENTRY_POINT_GROUP}':{ep.name} ({ep.value})"


def _module_name(stem: str) -> str:
    safe = re.sub(r"[^0-9A-Za-z_]", "_", stem)
    if not safe or safe[0].isdigit():
        safe = f"_{safe}"
    return f"{_DROPIN_MODULE_PREFIX}{safe}"


def _is_posix() -> bool:
    """Whether this platform can answer the permission questions the gate asks.

    A function rather than an inline ``os.name`` read so a test can exercise
    the POSIX branch on Windows without patching ``os.name`` globally — pathlib
    branches on that attribute at call time, and a whole test session that
    flipped it would break pytest's own path handling.
    """
    return os.name == "posix"


def _permission_problem(
    path: pathlib.Path, stat_fn: Callable[[pathlib.Path], os.stat_result]
) -> str | None:
    """Why ``path`` must not be imported, or ``None`` when it is fine.

    Reads :func:`_is_posix` at call time (not import time) and takes ``stat`` as
    a parameter, both so the POSIX branch is testable on a machine that does not
    have POSIX permissions. ``st_uid`` exists on Windows too (always 0), which
    is why the ownership comparison only runs when ``os.getuid`` does.
    """
    if not _is_posix():
        return None
    try:
        info = stat_fn(path)
    except OSError as exc:
        return f"could not be inspected ({exc})"
    if info.st_mode & 0o022:
        return "is group- or world-writable"
    owner = getattr(info, "st_uid", None)
    getuid = getattr(os, "getuid", None)
    if owner is not None and getuid is not None and owner != getuid():
        return f"is not owned by the current user (uid {owner} != {getuid()})"
    return None


def _driver_problem(cls: type) -> str | None:
    """Why ``cls`` is not a usable driver shape, or ``None`` when it is.

    A class is only considered a driver at all when it declares a string
    ``name``; classes without one are ordinary helpers in a module and are
    ignored. An ``api_version`` that is not an integer is reported rather than
    skipped: it is almost certainly a typo in something meant to be a driver.
    """
    # ``getattr`` is deliberate: ``cls`` is any class found in a module, so the
    # attribute may genuinely be absent. The Protocol cast below covers the
    # attributes the checks have already proved exist.
    name = getattr(cls, "name", None)
    if not isinstance(name, str) or not name:
        return None
    if not hasattr(cls, "api_version"):
        return None
    missing = [method for method in _REQUIRED_METHODS if not callable(getattr(cls, method, None))]
    if missing:
        return f"driver '{name}' is missing {', '.join(f'{m}()' for m in missing)}"
    version = cast(type[PlugDriver], cls).api_version
    if not isinstance(version, int) or isinstance(version, bool):
        return f"api_version {version!r} is not an integer"
    if version not in SUPPORTED_API_VERSIONS:
        return f"api_version {version} not supported"
    return None


def _consider(
    cls: type,
    source: str,
    failed: list[FailedDriver],
    candidates: list[tuple[str, type, str]],
) -> None:
    problem = _driver_problem(cls)
    if problem is None:
        candidates.append((cast(type[PlugDriver], cls).name, cls, source))
    else:
        failed.append(FailedDriver(source=source, error=problem, name=getattr(cls, "name", None)))


def _load_dropin_module(path: pathlib.Path, module_name: str) -> types.ModuleType:
    """Import ``path`` under ``module_name``.

    The module is put in ``sys.modules`` before execution (dataclasses,
    annotations and pickling all look the module up there) and removed again if
    execution raises, so a half-imported module never lingers under a name a
    later drop-in might reuse.
    """
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"could not build an import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _drivers_defined_in(module: types.ModuleType) -> list[type]:
    """Classes the module itself defines, once each, in definition order.

    ``cls.__module__`` is the guard that keeps an imported class from being
    registered again here: a drop-in that does ``from elsewhere import Driver``
    must not make that driver appear to come from this file. Identity de-dupes
    an alias (``Alias = Driver``) inside one module, which would otherwise
    look like two claimants of one name.
    """
    seen: set[int] = set()
    classes: list[type] = []
    for value in vars(module).values():
        if not isinstance(value, type) or value.__module__ != module.__name__:
            continue
        if id(value) in seen:
            continue
        seen.add(id(value))
        classes.append(value)
    return classes


def _discover_dropins(
    dropin_dir: pathlib.Path,
    stat_fn: Callable[[pathlib.Path], os.stat_result],
    failed: list[FailedDriver],
    candidates: list[tuple[str, type, str]],
) -> None:
    if not dropin_dir.is_dir():
        # First run, or a deliberate "no drop-ins". Not an error.
        return
    problem = _permission_problem(dropin_dir, stat_fn)
    if problem is not None:
        failed.append(
            FailedDriver(
                source=str(dropin_dir),
                error=f"refused driver directory: it {problem}",
                name=None,
            )
        )
        return
    for path in sorted(dropin_dir.glob("*.py")):
        if not path.is_file():
            continue
        problem = _permission_problem(path, stat_fn)
        if problem is not None:
            failed.append(
                # name = the stem, as for import failures, so a plug whose
                # driver lives in this file reports why it is not loaded.
                FailedDriver(
                    source=str(path),
                    error=f"refused drop-in: it {problem}",
                    name=path.stem,
                )
            )
            continue
        try:
            module = _load_dropin_module(path, _module_name(path.stem))
        except Exception as exc:
            failed.append(
                FailedDriver(
                    source=str(path),
                    error=f"{type(exc).__name__}: {exc}",
                    name=path.stem,
                )
            )
            continue
        for cls in _drivers_defined_in(module):
            _consider(cls, str(path), failed, candidates)


def _resolve_duplicates(
    candidates: list[tuple[str, type, str]], failed: list[FailedDriver]
) -> dict[str, LoadedDriver]:
    """Register sole claimants; refuse every claimant of a shared name.

    The refusal is per *name*, not per source: whichever one the user meant,
    the loader cannot know, so neither is loaded and the error names every
    source that claimed it.
    """
    by_name: dict[str, list[tuple[type, str]]] = {}
    for name, cls, source in candidates:
        by_name.setdefault(name, []).append((cls, source))

    loaded: dict[str, LoadedDriver] = {}
    for name, entries in by_name.items():
        if len(entries) == 1:
            cls, source = entries[0]
            loaded[name] = LoadedDriver(name=name, cls=cls, source=source)
            continue
        sources: list[str] = []
        for _, source in entries:
            if source not in sources:
                sources.append(source)
        claimed_by = " and ".join(sources) if len(sources) > 1 else sources[0] + " (twice)"
        error = f"driver name '{name}' is claimed more than once: {claimed_by}"
        for _, source in entries:
            failed.append(FailedDriver(source=source, error=error, name=name))
    return loaded


def discover_drivers(
    *,
    eps: Iterable[importlib.metadata.EntryPoint] | None = None,
    dropin_dir: pathlib.Path | None = None,
    stat: Callable[[pathlib.Path], os.stat_result] = os.stat,
) -> DriverRegistry:
    """Load every driver visible to this process.

    Args:
        eps: Entry points to load. ``None`` reads the installed metadata for
            :data:`ENTRY_POINT_GROUP`, at call time, so a package installed
            after this process started is still found.
        dropin_dir: Where drop-in ``*.py`` files live. ``None`` reads
            :attr:`govee_cli.plugs.secrets.DROPIN_DIR` at call time. A missing
            directory simply means there are no drop-ins.
        stat: The stat callable used by the POSIX permission gate, injectable
            so the check is testable on a machine without POSIX permissions.

    Returns:
        A registry holding what loaded and what did not, with reasons.
    """
    if eps is None:
        eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    if dropin_dir is None:
        dropin_dir = secrets_mod.DROPIN_DIR

    failed: list[FailedDriver] = []
    candidates: list[tuple[str, type, str]] = []

    for ep in eps:
        source = _entry_point_source(ep)
        try:
            obj = ep.load()
        except Exception as exc:
            failed.append(
                FailedDriver(source=source, error=f"{type(exc).__name__}: {exc}", name=ep.name)
            )
            continue
        if not isinstance(obj, type):
            failed.append(
                FailedDriver(
                    source=source,
                    error=f"entry point did not resolve to a class (got {type(obj).__name__})",
                    name=ep.name,
                )
            )
            continue
        _consider(obj, source, failed, candidates)

    _discover_dropins(pathlib.Path(dropin_dir), stat, failed, candidates)
    loaded = _resolve_duplicates(candidates, failed)
    return DriverRegistry(loaded=loaded, failed=failed)


def get_registry() -> DriverRegistry:
    """The process-wide registry, discovered once.

    Drivers are imported code; discovery is cheap but not free, and the set of
    installed packages does not change under a running process. Call
    :func:`reset_registry` to pick up a newly installed driver or a new
    drop-in file (the CLI, which is short-lived, gets a fresh view per run).
    """
    global _REGISTRY
    with _LOCK:
        if _REGISTRY is None:
            _REGISTRY = discover_drivers()
        return _REGISTRY


def reset_registry() -> None:
    """Forget the cached registry. The next :func:`get_registry` rediscovers."""
    global _REGISTRY
    with _LOCK:
        _REGISTRY = None


def instantiate(
    name: str, cfg: GoveeConfig, *, registry: DriverRegistry | None = None
) -> PlugDriver:
    """Construct the driver called ``name`` for this process.

    The context carries the driver's options from ``cfg.plug_drivers``, its
    read-only secrets, a per-driver state directory created on demand, and its
    logger. Construction failure is wrapped in :class:`DriverError` naming the
    driver: the caller is a CLI command or a sidecar route that can only show
    a message, and "driver 'tplink-cloud' could not be constructed: ..." is
    actionable where a bare traceback is not.

    Args:
        name: The driver name it declared.
        cfg: The loaded config, for driver options.
        registry: The discovery result to construct from. ``None`` reads the
            process-wide :func:`get_registry`; a caller that holds its own
            registry (e.g. a test, or a service given one) passes it so the
            driver comes from that registry rather than the global cache.

    Raises:
        DriverError: when no driver by that name loaded, or it failed to load
            (the load error is carried through), or its constructor raised.
    """
    if registry is None:
        registry = get_registry()
    loaded = registry.loaded.get(name)
    if loaded is None:
        reason = "no such driver"
        for entry in registry.failed:
            if entry.name == name:
                reason = entry.error
                break
        raise DriverError(f"driver '{name}' is not loaded: {reason}")

    options = dict((cfg.plug_drivers or {}).get(name) or {})
    state_dir = secrets_mod.DRIVER_STATE_DIR / name
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        ctx = DriverContext(
            options=options,
            secrets=secrets_mod.secrets_for(name),
            state_dir=state_dir,
            log=logging.getLogger(f"govee_cli.plugs.{name}"),
        )
        return cast(PlugDriver, loaded.cls(ctx))
    except Exception as exc:
        raise DriverError(f"driver '{name}' could not be constructed: {exc}") from exc
