"""Local config file for govee-cli.

Config lives at ~/.config/govee-cli/config.json
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

_DEFAULT_ADAPTER = "hci0" if sys.platform == "linux" else None

# Config version for migration support
CONFIG_VERSION = 2

# MAC address validation regex
_MAC_PATTERN = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
# Govee's HTTP API identifies devices by an 8-octet MAC-style ID
# (e.g. 82:1F:5C:E7:53:69:87:FA) — distinct from 6-octet BLE MACs.
_HTTP_ID_PATTERN = re.compile(r"^([0-9A-Fa-f]{2}:){7}[0-9A-Fa-f]{2}$")
# Plugs reached through a third-party driver are keyed by driver name and the
# driver's own device id, e.g. ``tplink-cloud:8006ABCD``. Matching is
# case-insensitive because the stored key is case-preserved and a user may
# type it in any case; Govee plugs instead use their 8-octet cloud id.
_PLUG_KEY_PATTERN = re.compile(r"^[a-z0-9-]+:.+$")


def _migrate_v1_to_v2(raw: dict) -> dict:
    """Migrate v1 config (no devices registry) to v2 format.

    v1 format had: default_mac, default_adapter, default_timeout,
                   default_brightness, default_color, groups

    v2 adds: version, devices dict
    """
    # Try to detect model from default_mac if it exists
    devices = {}
    if raw.get("default_mac"):
        mac = raw["default_mac"]
        # Default to H6056 for backward compatibility (existing users likely have this)
        devices[mac] = {
            "model": "H6056",
            "name": None,
            "static_mac": None,
        }

    return {
        "version": 2,
        "default_mac": raw.get("default_mac"),
        "default_adapter": raw.get("default_adapter"),
        "default_timeout": raw.get("default_timeout", 10.0),
        "default_brightness": raw.get("default_brightness"),
        "default_color": raw.get("default_color"),
        "devices": devices,
        "groups": raw.get("groups", {}),
    }


@dataclass
class SegmentCalibration:
    """A device's user-confirmed segment-to-matrix mapping (WEBUI_V3_SPEC.md §5.3).

    The paint studio's default boundary algorithm (equal-ish contiguous runs
    over raster LED order) is a defensible hypothesis, not a verified fact —
    the segment-to-matrix interpolation is undocumented firmware behavior.
    This record is what turns that hypothesis into an honest, persisted
    ground truth: a human ran the calibration wizard, watched the physical
    hardware light up, and confirmed (or reordered) what they actually saw.

    Attributes:
        boundaries: LED index boundaries, one more entry than segment count —
            segment i covers ``canvas`` LED indices ``[boundaries[i], boundaries[i+1])``.
        permutation: Segment index reordering confirmed against the physical
            device (e.g. segment 3 actually lights up where segment 1 was
            guessed to be).
        calibrated_at: ISO 8601 timestamp of when this calibration was saved.
    """

    boundaries: list[int]
    permutation: list[int]
    calibrated_at: str


@dataclass
class DeviceConfig:
    """Per-device configuration.

    Attributes:
        model: Device model (e.g., "H6056", "H6008")
        name: Optional human-readable name for the device
        static_mac: Optional static MAC address if different from connection MAC
        segment_calibration: User-confirmed segment->matrix mapping for the
            matrix paint studio, if this device has ever been calibrated.
            ``None`` means "never calibrated" — the studio falls back to the
            default boundary algorithm and shows its honesty banner.
        kind: ``"light"`` (every device before smart plugs existed, and the
            default) or ``"plug"``. Resolution branches on this before any
            transport or BLE logic, so a plug can never reach the light path.
        driver: Plug driver name, required when ``kind == "plug"``.
        driver_options: The plug driver's own configuration for this device,
            opaque to the core.
    """

    model: str
    name: str | None = None
    static_mac: str | None = None
    segment_calibration: SegmentCalibration | None = None
    kind: Literal["light", "plug"] = "light"
    driver: str | None = None
    driver_options: dict[str, Any] = field(default_factory=dict)


@dataclass
class GoveeConfig:
    """govee-cli configuration."""

    api_key: str | None = None
    default_mac: str | None = None
    default_adapter: str | None = _DEFAULT_ADAPTER
    default_timeout: float = 10.0
    default_brightness: int | None = None
    default_color: str | None = None  # RRGGGGBB hex
    # Opt-in soft target for the request meter's status-strip band (WEBUI_V3_SPEC.md
    # §10.2). None means "unset" — the meter then shows measured counts and no band
    # at all, never a percentage of a limit we invented. When set, the percentage
    # shown is explicitly against *this* number, labelled as the user's own.
    request_budget_per_day: int | None = None
    groups: dict[str, list[str]] = field(default_factory=dict)  # group_name -> [mac, ...]
    devices: dict[str, DeviceConfig] = field(default_factory=dict)  # mac -> DeviceConfig
    # Issue #2: where sun-relative schedule times are computed. No defaults —
    # an unset location means sun rules have no next run, never a guessed one.
    # timezone None means "the host's zone", labelled as such wherever shown.
    latitude: float | None = None
    longitude: float | None = None
    timezone: str | None = None
    # Human label for where latitude/longitude came from when picked by city,
    # e.g. "Rochester, New York, United States". None when entered as coordinates.
    location_name: str | None = None
    # Driver-level options, keyed by driver name (e.g. {"tplink-cloud": {...}}).
    # Opaque to the core; passed to the driver when it is instantiated.
    plug_drivers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Device entries that could not be loaded (a plug with no driver, an
    # unknown kind, a malformed plug key), kept verbatim so a save writes them
    # back untouched. load_config runs on every command, wake-ramp's included:
    # one bad entry must cost that entry, never every command.
    unloadable_devices: dict[str, dict[str, Any]] = field(default_factory=dict)


_CONFIG_PATH = pathlib.Path.home() / ".config" / "govee-cli" / "config.json"


def _validate_mac(mac: str) -> None:
    """Validate MAC address format XX:XX:XX:XX:XX:XX.

    Args:
        mac: MAC address string to validate

    Raises:
        InvalidMACAddress: If the MAC format is invalid
    """
    from govee_cli.exceptions import InvalidMACAddress

    if not _MAC_PATTERN.match(mac):
        raise InvalidMACAddress(
            f"Invalid MAC address format: {mac}. Expected format: XX:XX:XX:XX:XX:XX"
        )


def _validate_device_id(device_id: str) -> None:
    """Accept either a 6-octet BLE MAC or Govee's 8-octet cloud device id.

    Args:
        device_id: Identifier to validate.

    Raises:
        InvalidMACAddress: If it matches neither form.
    """
    from govee_cli.exceptions import InvalidMACAddress

    if not (_MAC_PATTERN.match(device_id) or _HTTP_ID_PATTERN.match(device_id)):
        raise InvalidMACAddress(
            f"Invalid device id: {device_id}. Expected a 6-octet Bluetooth MAC "
            f"(XX:XX:XX:XX:XX:XX) or an 8-octet Govee cloud id."
        )


def _validate_plug_key(key: str) -> None:
    """A plug's config key is a Govee cloud id or ``driver:device-id``.

    Non-Govee drivers namespace their keys (``tplink-cloud:8006ABCD``) so two
    drivers can never claim the same id. The provider half is matched
    case-insensitively because keys are stored case-preserved; the device half
    is opaque to the core and may contain colons (a Govee cloud id does).

    Raises:
        InvalidMACAddress: If the key is neither form.
    """
    from govee_cli.exceptions import InvalidMACAddress

    if _HTTP_ID_PATTERN.match(key) or _PLUG_KEY_PATTERN.match(key.lower()):
        return
    raise InvalidMACAddress(
        f"Invalid plug key: {key}. Expected a driver-namespaced id "
        f"(e.g. tplink-cloud:8006ABCD) or an 8-octet Govee cloud id."
    )


def _validate_device_name(name: str, existing_devices: dict[str, DeviceConfig]) -> None:
    """Ensure device name is unique (case-insensitive).

    Args:
        name: Device name to validate
        existing_devices: Current devices dictionary

    Raises:
        DuplicateDeviceName: If the name is already in use
    """
    from govee_cli.exceptions import DuplicateDeviceName

    name_lower = name.lower()
    for device in existing_devices.values():
        if device.name and device.name.lower() == name_lower:
            raise DuplicateDeviceName(f"Device name '{name}' is already in use")


def _validate_model(model: str) -> None:
    """Validate model is in SUPPORTED_DEVICES.

    Args:
        model: Device model to validate

    Raises:
        UnsupportedDevice: If the model is not supported
    """
    from govee_cli.devices import SUPPORTED_DEVICES
    from govee_cli.exceptions import UnsupportedDevice

    if model.upper() not in SUPPORTED_DEVICES:
        supported = ", ".join(SUPPORTED_DEVICES.keys())
        raise UnsupportedDevice(f"Unsupported device model: {model}. Supported: {supported}")


def get_device_by_mac(config: GoveeConfig, mac: str) -> DeviceConfig | None:
    """Get device config by MAC address.

    Args:
        config: GoveeConfig instance
        mac: MAC address to look up

    Returns:
        DeviceConfig if found, None otherwise
    """
    return config.devices.get(mac.upper())


def get_device_by_name(config: GoveeConfig, name: str) -> tuple[str, DeviceConfig] | None:
    """Get (mac, config) by device name. Case-insensitive.

    Args:
        config: GoveeConfig instance
        name: Device name to look up

    Returns:
        Tuple of (mac, DeviceConfig) if found, None otherwise
    """
    name_lower = name.lower()
    for mac, device in config.devices.items():
        if device.name and device.name.lower() == name_lower:
            return mac, device
    return None


def _parse_segment_calibration(raw: dict | None) -> SegmentCalibration | None:
    """Parse a device's ``segment_calibration`` block, tolerating its absence.

    Absent for every device in a pre-v3 config (the field didn't exist before
    this change) as well as any device that has simply never been calibrated
    — both cases must load as ``None``, not raise, so an existing
    ``~/.config/govee-cli/config.json`` keeps loading exactly as it did
    before this field was added.
    """
    if not raw:
        return None
    return SegmentCalibration(
        boundaries=list(raw.get("boundaries", [])),
        permutation=list(raw.get("permutation", [])),
        calibrated_at=raw.get("calibrated_at", ""),
    )


def resolve_device_ref(config: GoveeConfig, ref: str) -> tuple[str, DeviceConfig]:
    """Resolve a device reference (name or MAC) to (mac, config).

    Args:
        config: GoveeConfig instance
        ref: Device reference - either a name or MAC address

    Returns:
        Tuple of (mac, DeviceConfig)

    Raises:
        DeviceNotConfigured: If the device is not found in config
        InvalidMACAddress: If ref looks like a MAC but is malformed
    """
    from govee_cli.exceptions import DeviceNotConfigured

    # An exact key wins and is returned verbatim: non-Govee plug keys are
    # stored case-preserved, so rewriting the case would make the ledger and
    # every stored reference disagree with the registry.
    if ref in config.devices:
        return ref, config.devices[ref]

    # Try as MAC / HTTP device ID (case-insensitive, as before)
    if _MAC_PATTERN.match(ref) or _HTTP_ID_PATTERN.match(ref):
        mac = ref.upper()
        device = get_device_by_mac(config, mac)
        if device:
            return mac, device
        raise DeviceNotConfigured(f"Device with MAC {ref} is not configured")

    # Driver-namespaced key in another case (e.g. TPLINK-CLOUD:8006ABCD).
    ref_lower = ref.lower()
    for key, device in config.devices.items():
        if key.lower() == ref_lower:
            return key, device

    # Try as name (case-insensitive)
    result = get_device_by_name(config, ref)
    if result:
        return result

    raise DeviceNotConfigured(f"Device '{ref}' not found in configuration")


def load_config() -> GoveeConfig:
    """Load config from ~/.config/govee-cli/config.json."""
    if not _CONFIG_PATH.exists():
        return GoveeConfig()

    with open(_CONFIG_PATH) as f:
        raw = json.load(f)

    # Migration: detect legacy format (no 'version' field)
    if "version" not in raw:
        raw = _migrate_v1_to_v2(raw)
        # Create config from migrated data and save immediately
        config = GoveeConfig(
            default_mac=raw.get("default_mac"),
            default_adapter=raw.get("default_adapter", _DEFAULT_ADAPTER),
            default_timeout=raw.get("default_timeout", 10.0),
            default_brightness=raw.get("default_brightness"),
            default_color=raw.get("default_color"),
            request_budget_per_day=raw.get("request_budget_per_day"),
        latitude=raw.get("latitude"),
        longitude=raw.get("longitude"),
        timezone=raw.get("timezone"),
        location_name=raw.get("location_name"),
            groups=raw.get("groups", {}),
            devices={
                mac.upper(): DeviceConfig(
                    model=device_data.get("model", ""),
                    name=device_data.get("name"),
                    static_mac=device_data.get("static_mac"),
                )
                for mac, device_data in raw.get("devices", {}).items()
            },
        )
        save_config(config)
        return config

    # Parse devices dict
    raw_devices = raw.get("devices", {})
    devices: dict[str, DeviceConfig] = {}
    unloadable: dict[str, dict[str, Any]] = {}
    for key, device_data in raw_devices.items():
        problem = _unloadable_reason(key, device_data)
        if problem is not None:
            print(
                f"govee-cli: warning: skipping device '{key}' in {_CONFIG_PATH}: {problem}",
                file=sys.stderr,
            )
            unloadable[key] = device_data
            continue
        raw_kind = device_data.get("kind", "light")
        kind: Literal["light", "plug"] = "plug" if raw_kind == "plug" else "light"

        model = device_data.get("model", "")
        if kind == "plug":
            # A plug's key is either a Govee cloud id or driver-namespaced,
            # and its SKU (HS103, H5083, ...) is not a light model — model
            # validation is for lights only.
            _validate_plug_key(key)
            driver = device_data.get("driver")
            if not driver:
                raise ValueError(f"plug '{key}' has no driver")
            driver_options = dict(device_data.get("driver_options") or {})
        else:
            # Light keys are not validated at load: base main never did, and a
            # stricter load would turn one odd key into a CLI-wide outage
            # (wake-ramp included). Writers validate instead.
            driver = None
            driver_options = {}
            if model:  # Only validate if model is provided
                _validate_model(model)

        # Govee-shaped ids are canonical uppercase like every light key;
        # non-Govee plug keys are case-preserved, and resolution compares
        # case-insensitively so a typed reference still finds them.
        if kind == "light" or _MAC_PATTERN.match(key) or _HTTP_ID_PATTERN.match(key):
            stored_key = key.upper()
        else:
            stored_key = key

        devices[stored_key] = DeviceConfig(
            model=model,
            name=device_data.get("name"),
            static_mac=device_data.get("static_mac"),
            segment_calibration=_parse_segment_calibration(
                device_data.get("segment_calibration")
            ),
            kind=kind,
            driver=driver,
            driver_options=driver_options,
        )

    return GoveeConfig(
        api_key=raw.get("api_key"),
        default_mac=raw.get("default_mac"),
        default_adapter=raw.get("default_adapter", _DEFAULT_ADAPTER),
        default_timeout=raw.get("default_timeout", 10.0),
        default_brightness=raw.get("default_brightness"),
        default_color=raw.get("default_color"),
        request_budget_per_day=raw.get("request_budget_per_day"),
        latitude=raw.get("latitude"),
        longitude=raw.get("longitude"),
        timezone=raw.get("timezone"),
        location_name=raw.get("location_name"),
        groups=raw.get("groups", {}),
        devices=devices,
        plug_drivers=dict(raw.get("plug_drivers") or {}),
        unloadable_devices=unloadable,
    )


def _unloadable_reason(key: str, device_data: Any) -> str | None:
    """Why a raw device entry cannot be loaded, or None if it can.

    Only the plug-era shapes are judged here; light entries load exactly as
    they did before plugs existed.
    """
    if not isinstance(device_data, dict):
        return "entry is not an object"
    raw_kind = device_data.get("kind", "light")
    if raw_kind not in ("light", "plug"):
        return f"unknown kind {raw_kind!r}; expected 'light' or 'plug'"
    if raw_kind == "plug":
        if not device_data.get("driver"):
            return f"plug '{key}' has no driver"
        try:
            _validate_plug_key(key)
        except Exception as exc:  # InvalidMACAddress
            return str(exc)
    return None


def backup_path() -> pathlib.Path:
    """The previous config file, kept beside the live one.

    Computed from ``_CONFIG_PATH`` at call time rather than import time, so
    anything that redirects the config (``tests/conftest.py``,
    ``webui/api/mock.py``) redirects its backup too, and a backup can never
    land in the developer's real ``~/.config/govee-cli/``.
    """
    return _CONFIG_PATH.with_name("config.json.bak")


def save_config(config: GoveeConfig) -> None:
    """Save config to ~/.config/govee-cli/config.json.

    The registry holds state the cloud cannot reproduce — segment calibrations,
    static MACs, groups, device names — so a bad or interrupted save must be
    recoverable:

    * the current file is copied to ``backup_path()`` first, when it exists.
      One rolling backup (the most recent previous version), overwritten each
      save, not an accumulating pile.
    * the new file is written to a sibling temp path and moved into place with
      ``os.replace``, so a failure mid-serialization leaves the old config
      intact instead of truncated to nothing.
    """
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Convert devices to serializable dict. The kind/driver fields are written
    # only for plugs: a light entry must re-save byte-identically to what the
    # previous release wrote.
    devices_data = {}
    for key, device in config.devices.items():
        entry = {
            "model": device.model,
            "name": device.name,
            "static_mac": device.static_mac,
            "segment_calibration": (
                asdict(device.segment_calibration)
                if device.segment_calibration
                else None
            ),
        }
        if device.kind == "plug":
            if not device.driver:
                # load_config refuses a driverless plug, and it runs on every
                # command: never write a file it cannot read back.
                raise ValueError(f"plug '{key}' has no driver")
            entry["kind"] = "plug"
            entry["driver"] = device.driver
            if device.driver_options:
                entry["driver_options"] = dict(device.driver_options)
        devices_data[key] = {
            k: v
            for k, v in entry.items()
            if v is not None and v != ""
        }

    for key, raw_entry in config.unloadable_devices.items():
        # Written back verbatim; a loaded device of the same key wins.
        devices_data.setdefault(key, raw_entry)

    data = {
        "version": CONFIG_VERSION,
        "api_key": config.api_key,
        "default_mac": config.default_mac,
        "default_adapter": config.default_adapter,
        "default_timeout": config.default_timeout,
        "default_brightness": config.default_brightness,
        "default_color": config.default_color,
        "request_budget_per_day": config.request_budget_per_day,
        "latitude": config.latitude,
        "longitude": config.longitude,
        "timezone": config.timezone,
        "location_name": config.location_name,
        "groups": config.groups,
        "devices": devices_data,
        "plug_drivers": config.plug_drivers or None,
    }
    # Remove None values for cleanliness
    data = {k: v for k, v in data.items() if v is not None and v != ""}

    # Keep the version we are about to replace before overwriting it. Copy
    # rather than rename: a rename would leave no config at all if the write
    # below failed, and the backup is a recovery point, not a handoff.
    if _CONFIG_PATH.exists():
        shutil.copy2(_CONFIG_PATH, backup_path())

    tmp_path = _CONFIG_PATH.with_name(_CONFIG_PATH.name + ".tmp")
    try:
        with open(tmp_path, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, _CONFIG_PATH)  # atomic: never a half-written config
    except Exception:
        # Serialization failed; the config on disk is still the good one.
        tmp_path.unlink(missing_ok=True)
        raise


def get_default_mac() -> str | None:
    """Return the default MAC from config, if set."""
    return load_config().default_mac
