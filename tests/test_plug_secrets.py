"""The plug driver contract and per-driver secrets.

Two rules from the design carry most of the weight here:

- ``PlugState.on`` has **no default**. A driver that cannot tell reports unknown
  (``None``); it never gets to omit the field and accidentally read as ``off``.
  This is the same honesty axis as the light ledger's ``unknown`` mode.
- Secrets live in one file keyed by driver name, are read at call time (so a
  redirect or a later write is always visible), and an environment variable
  beats the file. A missing or unreadable file means "no secret", never a
  traceback — a plug driver has to be able to say "secret not set" cleanly.

Path redirection is asserted, not assumed: ``SECRETS_PATH`` / ``DROPIN_DIR`` /
``DRIVER_STATE_DIR`` must be module-level attributes that the test harness can
repoint, because tests must never write the real ``~/.config/govee-cli``.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import pathlib
import stat

import pytest

from govee_cli.plugs import secrets as secrets_mod
from govee_cli.plugs.driver import (
    API_VERSION,
    DiscoveredPlug,
    DriverContext,
    DriverError,
    PlugRef,
    PlugState,
)
from govee_cli.plugs.secrets import env_var_name, secrets_for, set_secret

# --------------------------------------------------------------------------
# driver.py shapes
# --------------------------------------------------------------------------


def test_plug_state_requires_on():
    """``on`` is never defaulted: omitting it is a programming error, not "off"."""
    with pytest.raises(TypeError):
        PlugState()  # type: ignore[call-arg]


def test_plug_state_defaults_to_unknown():
    state = PlugState(on=None)
    assert (state.on, state.online, state.detail) == (None, None, None)
    assert PlugState(on=False, online=True) == PlugState(on=False, online=True)


def test_plug_ref_carries_model_and_options():
    ref = PlugRef(
        device_id="tplink-cloud:8006ABCD",
        name="Candle Warmer",
        model="HS103",
        options={"cloud_device_id": "8006ABCD"},
    )
    assert (ref.device_id, ref.name, ref.model) == (
        "tplink-cloud:8006ABCD",
        "Candle Warmer",
        "HS103",
    )
    assert ref.options["cloud_device_id"] == "8006ABCD"
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.name = "other"  # type: ignore[misc]


def test_discovered_plug_options_are_a_plain_dict():
    found = DiscoveredPlug("8006ABCD", "Candle Warmer", "HS103", {})
    assert found.options == {}
    found.options["cloud_device_id"] = "8006ABCD"
    assert found.options == {"cloud_device_id": "8006ABCD"}


def test_driver_context_carries_the_four_fields(tmp_path):
    log = logging.getLogger("govee_cli.plugs.test")
    ctx = DriverContext(
        options={"region": "eu"},
        secrets=secrets_for("mine"),
        state_dir=tmp_path,
        log=log,
    )
    assert ctx.options == {"region": "eu"}
    assert ctx.secrets.get("k") is None
    assert ctx.state_dir == tmp_path
    assert ctx.log is log


def test_driver_error_is_an_exception():
    assert issubclass(DriverError, Exception)


def test_api_version_is_one():
    """The loader refuses unknown versions; 1 is the only one this core speaks."""
    assert API_VERSION == 1


# --------------------------------------------------------------------------
# secrets.py
# --------------------------------------------------------------------------


def test_set_secret_creates_0600_file():
    set_secret("tplink-cloud", "email", "a@b.c")
    assert secrets_for("tplink-cloud").get("email") == "a@b.c"
    if os.name == "posix":
        mode = stat.S_IMODE(secrets_mod.SECRETS_PATH.stat().st_mode)
        assert mode == 0o600


def test_env_overrides_file(monkeypatch):
    set_secret("tplink-cloud", "email", "file@x")
    monkeypatch.setenv("GOVEE_CLI_SECRET_TPLINK_CLOUD_EMAIL", "env@x")
    assert secrets_for("tplink-cloud").get("email") == "env@x"


def test_env_var_name_upper_cases_and_flattens_dashes():
    assert (
        env_var_name("tplink-cloud", "password")
        == "GOVEE_CLI_SECRET_TPLINK_CLOUD_PASSWORD"
    )


def test_secrets_are_scoped_per_driver():
    set_secret("a", "k", "1")
    assert secrets_for("b").get("k") is None
    assert secrets_for("a").get("k") == "1"


def test_set_secret_keeps_other_drivers_and_keys():
    set_secret("a", "k1", "v1")
    set_secret("a", "k2", "v2")
    set_secret("b", "k1", "v3")
    assert secrets_for("a").get("k1") == "v1"
    assert secrets_for("a").get("k2") == "v2"
    assert secrets_for("b").get("k1") == "v3"


def test_missing_file_means_no_secret():
    assert not secrets_mod.SECRETS_PATH.exists()
    assert secrets_for("tplink-cloud").get("email") is None


def test_corrupt_file_means_no_secret_never_a_traceback():
    secrets_mod.SECRETS_PATH.write_text("{not json")
    assert secrets_for("tplink-cloud").get("email") is None


def test_absurd_file_shape_means_no_secret():
    secrets_mod.SECRETS_PATH.write_text('{"tplink-cloud": "not a mapping"}')
    assert secrets_for("tplink-cloud").get("email") is None


def test_set_secret_never_clobbers_an_unreadable_file():
    """A merge-write from "corrupt = empty" would drop every other credential."""
    secrets_mod.SECRETS_PATH.write_text("{not json")
    with pytest.raises(ValueError, match="nothing was written"):
        set_secret("tplink-cloud", "email", "a@b.c")
    assert secrets_mod.SECRETS_PATH.read_text() == "{not json"


def test_set_secret_refuses_a_non_object_file():
    secrets_mod.SECRETS_PATH.write_text("[]")
    with pytest.raises(ValueError, match="does not hold a JSON object"):
        set_secret("tplink-cloud", "email", "a@b.c")


def test_secrets_are_read_at_call_time():
    """An accessor made before the write still sees it: the file is read per get()."""
    accessor = secrets_for("tplink-cloud")
    set_secret("tplink-cloud", "email", "later@x")
    assert accessor.get("email") == "later@x"


def test_repr_never_leaks_a_value():
    set_secret("tplink-cloud", "password", "hunter2")
    accessor = secrets_for("tplink-cloud")
    assert "hunter2" not in repr(accessor)
    assert "tplink-cloud" in repr(accessor)


def test_conftest_redirects_state_paths_under_tmp_home():
    tmp_home = pathlib.Path(os.environ["HOME"])
    for path in (
        secrets_mod.SECRETS_PATH,
        secrets_mod.DROPIN_DIR,
        secrets_mod.DRIVER_STATE_DIR,
    ):
        assert str(path).startswith(str(tmp_home)), path


def test_non_utf8_secrets_file_reads_as_none() -> None:
    """A corrupt (non-UTF-8) file is "no secret", never a traceback."""
    from govee_cli.plugs import secrets as secrets_mod

    secrets_mod.SECRETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    secrets_mod.SECRETS_PATH.write_bytes(b"\xff\xfe\x00garbage")
    assert secrets_mod.secrets_for("tplink-cloud").get("email") is None
