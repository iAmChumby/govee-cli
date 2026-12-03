"""The ``tplink-cloud`` driver: Kasa plugs through TP-Link's cloud.

Ported from pop-os's ``candle-warmer`` (2026-07-20), which is the behavioural
reference: it controls an HS103 on an apartment Wi-Fi that no govee-cli host can
reach, so the cloud is the only path. The wire protocol is TP-Link's, not
Govee's:

1. ``POST https://wap.tplinkcloud.com`` with ``{"method": "login", ...}`` and
   ``appType: "Kasa_Android"`` returns a token;
2. ``...?token=...`` with ``{"method": "getDeviceList"}`` returns every device
   on the account, each with a ``deviceId``, an ``alias``, a ``status`` (1 =
   online) and the ``appServerUrl`` that actually reaches it;
3. ``passthrough`` to that server with ``deviceId`` and a **JSON-string**
   ``requestData`` returns a **JSON-string** ``responseData`` holding the
   device's own reply.

Four properties carry real weight here:

- **A device is found by its stored ``cloud_device_id``, never by alias.** The
  alias is a convenience for ``plug scan``; a user renaming the plug in the
  Kasa app must not move which device a configured plug controls.
- **Offline is unknown, not off.** ``status != 1`` means the cloud cannot see
  the plug, and :class:`PlugState` reports ``on=None`` with ``online=False``.
- **The token is cached in the driver's own ``state_dir``**, written 0600 via a
  temp file and ``os.replace``, so the CLI, the sidecar and a scheduler firing
  share one login. An expired token is refreshed **once** under a lock; two
  threads that both hit the expired token produce exactly one re-login,
  because the second sees the first's fresh token.
- **A password or token never appears in an exception or a log.** The login
  body carries one and every post-login URL carries the other, so error text
  names the host only and failures are re-raised with the original suppressed.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from govee_cli.plugs.driver import (
    DiscoveredPlug,
    DriverContext,
    DriverError,
    PlugRef,
    PlugState,
)
from govee_cli.plugs.secrets import env_var_name

CLOUD_URL = "https://wap.tplinkcloud.com"

#: TP-Link's cloud distinguishes clients by app; the Kasa Android app is the
#: one the reference script used and the one this driver reproduces.
APP_TYPE = "Kasa_Android"

#: Caches live in ``ctx.state_dir``. The token file is a secret in everything
#: but name; the terminal UUID is merely a stable per-install identity.
TOKEN_FILE = "token.json"
TERMINAL_UUID_FILE = "terminal_uuid"

#: TP-Link's tokens last a day (the reference script's number). Refresh a
#: little early so a token cannot expire between the check and the request.
TOKEN_TTL_S = 86400.0
TOKEN_REFRESH_MARGIN_S = 300.0

DEFAULT_TIMEOUT_S = 10.0

#: Error codes the cloud returns for a stale token. ``-20675`` is reported for
#: some accounts instead of ``-20651``; any message mentioning a token counts
#: too, because the codes are not documented.
TOKEN_EXPIRED_CODES = frozenset({-20651, -20675})

#: ``relay_state`` in ``get_sysinfo``. The cloud returns ints, but an unknown
#: shape must stay unknown rather than becoming ``False``.
_RELAY_ON = 1
_RELAY_OFF = 0


def _safe_url(url: str) -> str:
    """``url`` without its query string, which carries the token.

    Error messages may name the host and path; they may never quote a URL that
    has ``?token=...`` on it, and a requests exception's own message often does.
    """
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically, with mode 0600.

    The file is created by :func:`os.open` so it is never world-readable, even
    briefly, and ``os.replace`` means a concurrent reader sees the old complete
    file or the new one. A crash leaves the temp file, which is unlinked.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
        if os.name == "posix":
            # os.open's mode is filtered by umask; pin 0600 regardless.
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


# Locks are per state_dir and process-wide, not per instance: the sidecar can
# hold several PlugService instances (console toggle, scheduler firing), each
# with its own driver instance, and the one-re-login guarantee must hold across
# all of them. The token itself lives in state_dir/token.json, which every
# instance reads inside the lock.
_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, tuple[threading.Lock, threading.Lock]] = {}


def _locks_for(state_dir: Path) -> tuple[threading.Lock, threading.Lock]:
    key = str(state_dir.resolve())
    with _LOCKS_GUARD:
        if key not in _LOCKS:
            _LOCKS[key] = (threading.Lock(), threading.Lock())
        return _LOCKS[key]


class TplinkCloudDriver:
    """Control Kasa plugs through TP-Link's cloud.

    Instances may be created more than once per process; the token lock is
    shared through :func:`_locks_for`, so every instance on the same state_dir
    serialises its re-logins. Per-plug configuration arrives on the
    :class:`PlugRef`, never through the constructor.
    """

    name = "tplink-cloud"
    api_version = 1

    def __init__(self, ctx: DriverContext) -> None:
        self._ctx = ctx
        self._state_dir = Path(ctx.state_dir)
        self._timeout_s = self._option_timeout(ctx.options)
        # Serialises "the cache is stale, log in". The comparison that decides
        # whether a re-login is still needed happens *inside* the lock, against
        # the token the caller failed with.
        self._token_lock, self._terminal_uuid_lock = _locks_for(self._state_dir)

    # -- configuration -----------------------------------------------------

    @staticmethod
    def _option_timeout(options: Mapping[str, Any]) -> float:
        raw = options.get("timeout_s", DEFAULT_TIMEOUT_S)
        try:
            timeout = float(raw)
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT_S
        return timeout if timeout > 0 else DEFAULT_TIMEOUT_S

    def _credentials(self) -> tuple[str, str]:
        """The account email and password, or a DriverError naming the fix.

        The message carries the exact command that sets the missing secret and
        the environment override's name. It never carries the other credential:
        a user pasting the error into a chat must not leak their password.
        """
        email = self._ctx.secrets.get("email")
        if not email:
            raise DriverError(
                "TP-Link account email is not set; run "
                f"`govee-cli plug secret set {self.name} email` "
                f"(or set {env_var_name(self.name, 'email')})"
            )
        password = self._ctx.secrets.get("password")
        if not password:
            raise DriverError(
                "TP-Link account password is not set; run "
                f"`govee-cli plug secret set {self.name} password` "
                f"(or set {env_var_name(self.name, 'password')})"
            )
        return email, password

    def _terminal_uuid(self) -> str:
        """This install's terminal UUID, generated once and persisted.

        TP-Link ties a token to the terminal that asked for it. A new UUID on
        every login is what the reference script did, but it makes the cached
        token harder to reason about and hides duplicate logins from the
        account's own device list; a stable identity is cheaper and honest.
        """
        path = self._state_dir / TERMINAL_UUID_FILE
        try:
            existing = path.read_text(encoding="utf-8").strip()
        except (FileNotFoundError, OSError):
            existing = ""
        if existing:
            return existing
        with self._terminal_uuid_lock:
            try:
                existing = path.read_text(encoding="utf-8").strip()
            except (FileNotFoundError, OSError):
                existing = ""
            if existing:
                return existing
            value = str(uuid.uuid4())
            try:
                _atomic_write(path, value + "\n")
            except OSError as exc:
                # The identity still works for this process; not persisting it
                # only means the next process logs in with a new one.
                self._ctx.log.warning("tplink-cloud.terminal_uuid.not_saved: %s", exc)
            return value

    # -- the one network seam ---------------------------------------------

    def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST ``body`` as JSON to ``url`` and return the decoded JSON object.

        This is the driver's **only** network call, and tests patch it. Every
        failure becomes :class:`DriverError`: a timeout must not escape as a
        raw ``requests`` exception, and the original is suppressed so a token
        in its message cannot leak through the exception chain.
        """
        try:
            response = requests.post(url, json=body, timeout=self._timeout_s)
            response.raise_for_status()
            payload = response.json()
        except requests.exceptions.JSONDecodeError:
            raise DriverError("TP-Link cloud returned a response that is not JSON") from None
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            detail = f"HTTP {status}" if status is not None else "HTTP error"
            raise DriverError(
                f"TP-Link cloud request to {_safe_url(url)} failed: {detail}"
            ) from None
        except requests.RequestException as exc:
            raise DriverError(
                f"TP-Link cloud request to {_safe_url(url)} failed: "
                f"{type(exc).__name__}"
            ) from None
        except ValueError:
            raise DriverError("TP-Link cloud returned a response that is not JSON") from None
        if not isinstance(payload, dict):
            raise DriverError("TP-Link cloud returned an unexpected response")
        return payload

    # -- envelope handling -------------------------------------------------

    @staticmethod
    def _cloud_error(payload: Any) -> tuple[Any, str] | None:
        """``(code, msg)`` when the envelope reports an error, else ``None``."""
        if not isinstance(payload, dict):
            return None
        code = payload.get("error_code")
        if code is None or code == 0:
            return None
        msg = payload.get("msg")
        return code, str(msg) if msg else ""

    @classmethod
    def _is_token_error(cls, payload: Any) -> bool:
        error = cls._cloud_error(payload)
        if error is None:
            return False
        code, msg = error
        expired_codes = {str(expired) for expired in TOKEN_EXPIRED_CODES}
        return str(code) in expired_codes or "token" in msg.lower()

    @classmethod
    def _raise_cloud_error(cls, payload: Any, action: str) -> None:
        error = cls._cloud_error(payload)
        if error is None:
            return
        code, msg = error
        suffix = f": {msg}" if msg else ""
        raise DriverError(f"TP-Link cloud {action} failed: error_code {code}{suffix}")

    def _with_token(self, action: str, request: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
        """Run ``request(token)``, refreshing an expired token once and retrying.

        A token can go stale between the cache check and the call (the account
        logged in elsewhere), so the reply — not the clock — is the authority.
        """
        token = self._current_token()
        payload = request(token)
        if self._is_token_error(payload):
            token = self._refresh_token(token)
            payload = request(token)
            action = f"{action} (after refreshing the token)"
        self._raise_cloud_error(payload, action)
        return payload

    # -- token cache -------------------------------------------------------

    def _read_cached_token(self) -> tuple[str, float] | None:
        """``(token, expiry)`` from the cache, or ``None`` when unusable."""
        path = self._state_dir / TOKEN_FILE
        try:
            with open(path, encoding="utf-8") as handle:
                cached = json.load(handle)
        except (FileNotFoundError, OSError, ValueError):
            return None
        if not isinstance(cached, dict):
            return None
        token = cached.get("token")
        expiry = cached.get("expiry")
        if not isinstance(token, str) or not token:
            return None
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
            return None
        return token, float(expiry)

    def _fresh_cached_token(self) -> str | None:
        cached = self._read_cached_token()
        if cached is None:
            return None
        token, expiry = cached
        if time.time() < expiry - TOKEN_REFRESH_MARGIN_S:
            return token
        return None

    def _current_token(self) -> str:
        """A cached unexpired token, or a fresh login."""
        token = self._fresh_cached_token()
        if token is not None:
            return token
        with self._token_lock:
            # Another thread may have logged in while this one waited.
            token = self._fresh_cached_token()
            if token is not None:
                return token
            return self._login()

    def _refresh_token(self, failed_token: str) -> str:
        """Lock, then log in only if nobody has replaced ``failed_token``.

        This comparison is the whole concurrency guarantee: two threads that
        both failed with the same token enter here, the first logs in, and the
        second finds a different token in the cache and uses it without a
        second login.
        """
        with self._token_lock:
            cached = self._read_cached_token()
            if cached is not None and cached[0] != failed_token:
                return cached[0]
            return self._login()

    def _login(self) -> str:
        """Log in and cache the token. Caller holds ``_token_lock``."""
        email, password = self._credentials()
        payload = self._post(
            CLOUD_URL,
            {
                "method": "login",
                "params": {
                    "appType": APP_TYPE,
                    "cloudUserName": email,
                    "cloudPassword": password,
                    "terminalUUID": self._terminal_uuid(),
                },
            },
        )
        try:
            self._raise_cloud_error(payload, "login")
        except DriverError as exc:
            # Wrong credentials are the common cause; name the fix, never the values.
            raise DriverError(
                f"{exc} — check the account with `govee-cli plug secret set "
                "tplink-cloud email` and `govee-cli plug secret set tplink-cloud password`"
            ) from None
        result = payload.get("result")
        token = result.get("token") if isinstance(result, dict) else None
        if not isinstance(token, str) or not token:
            raise DriverError("TP-Link login response did not include a token")
        expiry = time.time() + TOKEN_TTL_S
        try:
            _atomic_write(
                self._state_dir / TOKEN_FILE,
                json.dumps({"token": token, "expiry": expiry}),
            )
        except OSError as exc:
            # A token that cannot be cached still works for this call; failing
            # the command would turn a working plug into an error.
            self._ctx.log.warning("tplink-cloud.token.not_saved: %s", exc)
        return token

    # -- account and device ------------------------------------------------

    def _device_list(self) -> list[dict[str, Any]]:
        payload = self._with_token(
            "getDeviceList",
            lambda token: self._post(
                f"{CLOUD_URL}?token={token}", {"method": "getDeviceList"}
            ),
        )
        result = payload.get("result")
        devices = result.get("deviceList") if isinstance(result, dict) else None
        if not isinstance(devices, list):
            raise DriverError("TP-Link cloud getDeviceList returned no device list")
        return [device for device in devices if isinstance(device, dict)]

    def _cloud_device_id(self, plug: PlugRef) -> str:
        """The configured TP-Link device id, or a DriverError naming the option."""
        options = plug.options or {}
        cloud_device_id = options.get("cloud_device_id")
        if not isinstance(cloud_device_id, str) or not cloud_device_id.strip():
            label = plug.name or plug.device_id
            raise DriverError(
                f"plug '{label}' has no 'cloud_device_id' driver option; run "
                "`govee-cli plug scan` to find the id, then set it in the plug's "
                "driver_options"
            )
        return cloud_device_id.strip()

    def _device(self, plug: PlugRef) -> dict[str, Any]:
        """The account's entry for ``plug``, located by stored device id."""
        cloud_device_id = self._cloud_device_id(plug)
        for device in self._device_list():
            if str(device.get("deviceId", "")) == cloud_device_id:
                return device
        raise DriverError(
            f"device '{cloud_device_id}' is not on the TP-Link account; run "
            "`govee-cli plug scan` to see the devices that are"
        )

    def _passthrough(
        self, device: dict[str, Any], request_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Send one device-level request and return its decoded ``responseData``."""
        device_id = device.get("deviceId")
        server = device.get("appServerUrl")
        if not isinstance(server, str) or not server:
            raise DriverError(
                f"TP-Link cloud did not report an appServerUrl for device "
                f"'{device_id}'; run `govee-cli plug scan`"
            )
        payload = self._with_token(
            "passthrough",
            lambda token: self._post(
                f"{server}?token={token}",
                {
                    "method": "passthrough",
                    "params": {
                        "deviceId": device_id,
                        "requestData": json.dumps(request_data),
                    },
                },
            ),
        )
        result = payload.get("result")
        raw = result.get("responseData") if isinstance(result, dict) else None
        if not isinstance(raw, str):
            raise DriverError("TP-Link device returned no responseData")
        try:
            data = json.loads(raw)
        except ValueError:
            raise DriverError("TP-Link device returned unreadable responseData") from None
        if not isinstance(data, dict):
            raise DriverError("TP-Link device returned an unexpected responseData")
        return data

    # -- driver interface --------------------------------------------------

    def turn_on(self, plug: PlugRef) -> None:
        self._set_relay(plug, 1)

    def turn_off(self, plug: PlugRef) -> None:
        self._set_relay(plug, 0)

    def _set_relay(self, plug: PlugRef, want: int) -> None:
        device = self._device(plug)
        if device.get("status") != 1:
            label = plug.name or plug.device_id
            raise DriverError(
                f"plug '{label}' is offline per TP-Link cloud (check its power "
                "and Wi-Fi)"
            )
        data = self._passthrough(device, {"system": {"set_relay_state": {"state": want}}})
        system = data.get("system")
        result = system.get("set_relay_state") if isinstance(system, dict) else None
        if not isinstance(result, dict):
            raise DriverError("TP-Link did not confirm the relay command")
        err_code = result.get("err_code")
        if err_code != 0:
            raise DriverError(f"TP-Link rejected the relay command (err_code {err_code!r})")

    def get_state(self, plug: PlugRef) -> PlugState:
        device = self._device(plug)
        if device.get("status") != 1:
            return PlugState(
                on=None,
                online=False,
                detail="offline per TP-Link cloud (check its power and Wi-Fi)",
            )

        data = self._passthrough(device, {"system": {"get_sysinfo": {}}})
        system = data.get("system")
        info = system.get("get_sysinfo") if isinstance(system, dict) else None
        if not isinstance(info, dict):
            return PlugState(on=None, online=True, detail="TP-Link returned no sysinfo")

        relay = info.get("relay_state")
        if isinstance(relay, bool):
            on: bool | None = None
        elif relay == _RELAY_ON:
            on = True
        elif relay == _RELAY_OFF:
            on = False
        else:
            on = None

        detail: str | None = None
        rssi = info.get("rssi")
        if isinstance(rssi, bool):
            rssi = None
        if isinstance(rssi, (int, float)):
            detail = f"rssi {int(rssi)}dBm"
        elif isinstance(rssi, str):
            try:
                detail = f"rssi {int(rssi)}dBm"
            except ValueError:
                detail = None

        return PlugState(on=on, online=True, detail=detail)

    def discover(self) -> list[DiscoveredPlug]:
        """Every device on the account, with the id ``plug add`` should store."""
        found: list[DiscoveredPlug] = []
        for device in self._device_list():
            device_id = device.get("deviceId")
            if not isinstance(device_id, str) or not device_id:
                # Without a device id there is nothing a configured plug could
                # later be matched to, so it is not a candidate.
                continue
            alias = device.get("alias")
            model = device.get("deviceModel")
            found.append(
                DiscoveredPlug(
                    device_id=f"{self.name}:{device_id}",
                    name=alias if isinstance(alias, str) and alias else None,
                    model=model if isinstance(model, str) else "",
                    options={"cloud_device_id": device_id},
                )
            )
        return found
