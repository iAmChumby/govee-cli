"""The plug driver interface.

A plug driver is the only code that talks to a plug. Core never runs commands
described in config — a driver is Python (a built-in, an entry point, or a
drop-in file), because "code can spawn subprocesses, not the other way around".

Three contract points carry real weight:

- :class:`PlugState` has **no default for ``on``**. A driver that cannot tell
  reports ``None`` (unknown) and must say so explicitly; it can never fall back
  to ``False`` and render as ``off``. That is the same honesty rule the light
  ledger follows, one device kind over.
- ``turn_on``/``turn_off`` returning normally means the driver believes the
  command landed. It does **not** mean the plug is now on: core reads
  ``get_state`` afterwards and shows "commanded on, state unread" when the
  answer is unknown.
- Failures raise :class:`DriverError` with a message a user can act on. Core
  never inspects exception types beyond that, so a driver's own errors must be
  translated before they escape.

A driver is constructed once per driver name (not per plug) so it can hold a
token cache or a shared HTTP session; per-plug configuration arrives on the
:class:`PlugRef`, never through the constructor.
"""

from __future__ import annotations

import logging
import pathlib
from dataclasses import dataclass, field
from typing import Any, ClassVar, Mapping, Protocol

from govee_cli.plugs.secrets import Secrets

# The only interface version this core speaks. The registry refuses a driver
# declaring anything else rather than guessing at a shape it does not know.
API_VERSION = 1


@dataclass(frozen=True)
class PlugRef:
    """One plug, as the core knows it.

    Attributes:
        device_id: The config key (e.g. ``tplink-cloud:8006ABCD``, or a Govee
            cloud id). This is the identity a driver must report state for.
        name: The user's label for the plug, when it has one. Presentational
            only — never the identity.
        model: The SKU. Drivers that need it (the Govee driver routes by SKU)
            read it here; it is the config's model, not "detected".
        options: The device's ``driver_options`` exactly as configured,
            opaque to core. A driver validates its own keys.
    """

    device_id: str
    name: str | None
    model: str
    options: Mapping[str, Any]


@dataclass(frozen=True)
class PlugState:
    """What a driver could learn about a plug right now.

    Attributes:
        on: ``True``/``False`` when the driver actually knows, ``None`` when it
            does not. Deliberately has no default: the unknown case is the
            important one and has to be written out.
        online: Whether the plug is reachable at all, when the driver can tell
            (e.g. a cloud device list status). ``None`` = no opinion.
        detail: Short human text worth showing next to the state, e.g.
            ``"rssi -52dBm"`` or ``"token expired"``. Never a secret value.
    """

    on: bool | None
    online: bool | None = None
    detail: str | None = None


@dataclass(frozen=True)
class DiscoveredPlug:
    """A plug a driver found on its own network/account.

    Not a config entry: discovery yields candidates, and only an explicit
    ``plug add``/``plug scan --sync`` turns one into a device. ``options`` is a
    plain dict so it can be written straight into ``driver_options``.
    """

    device_id: str
    name: str | None
    model: str
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DriverContext:
    """Everything a driver may use, handed over at construction.

    Attributes:
        options: Driver-level options from ``plug_drivers`` in the config
            (region, endpoint, timeout...). Opaque to core.
        secrets: Read-only accessor for this driver's credentials. There is no
            write method here on purpose: only the CLI's ``plug secret set``
            writes the store.
        state_dir: A per-driver directory for caches (e.g. a cloud token).
            Drivers create it on demand; core does not seed contents.
        log: The driver's logger. Drivers must never log secrets.
    """

    options: Mapping[str, Any]
    secrets: Secrets
    state_dir: pathlib.Path
    log: logging.Logger


class DriverError(Exception):
    """A driver could not do what it was asked, with a user-actionable message."""


class PlugDriver(Protocol):
    """The shape every plug driver implements.

    ``discover`` is optional: a driver that cannot enumerate its plugs simply
    does not define it, and ``plug scan`` reports that for the driver instead of
    pretending there is nothing there.
    """

    name: ClassVar[str]
    api_version: ClassVar[int]

    def __init__(self, ctx: DriverContext) -> None: ...

    def turn_on(self, plug: PlugRef) -> None:
        """Turn the plug on, or raise :class:`DriverError`."""

    def turn_off(self, plug: PlugRef) -> None:
        """Turn the plug off, or raise :class:`DriverError`."""

    def get_state(self, plug: PlugRef) -> PlugState:
        """Read the plug's state. Unreadable means ``PlugState(on=None)``."""

    # ``discover(self) -> list[DiscoveredPlug]`` is optional and deliberately
    # not a Protocol member: declaring it here would make every driver that
    # cannot enumerate its plugs fail to satisfy the type. Callers check with
    # ``getattr(driver, "discover", None)``.
