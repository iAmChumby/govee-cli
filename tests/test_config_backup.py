"""``save_config`` keeps the file it is about to overwrite, and never tears one.

``config.json`` is the registry every device command routes through, and the
only place segment calibrations and groups live — none of which the cloud can
reproduce. A sync that wrote the wrong thing, or a save interrupted halfway,
used to be unrecoverable.

Two guarantees, and the tests below are shaped to fail without each of them:

* Before the new file is written, the current one is copied to
  ``config.json.bak`` (one rolling backup: the most recent previous version).
* The new file is written to a temp path and moved into place, so a failure
  during serialization leaves the existing config exactly as it was.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from govee_cli import config as config_mod
from govee_cli.config import CONFIG_VERSION, DeviceConfig, GoveeConfig, save_config


@pytest.fixture
def tmp_config(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Point the config (and therefore its backup) at tmp_path."""
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "_CONFIG_PATH", path)
    return path


class TestBackupPath:
    def test_sits_beside_the_config(self, tmp_config: pathlib.Path) -> None:
        assert config_mod.backup_path() == tmp_config.with_name("config.json.bak")

    def test_is_computed_at_call_time(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Existing test redirects patch ``_CONFIG_PATH``; the backup must follow
        them rather than a path captured at import."""
        other = tmp_path / "elsewhere" / "config.json"
        monkeypatch.setattr(config_mod, "_CONFIG_PATH", other)

        assert config_mod.backup_path() == other.with_name("config.json.bak")


class TestSaveConfigBackup:
    def test_second_save_backs_up_the_first(self, tmp_config: pathlib.Path) -> None:
        save_config(GoveeConfig(default_mac="AA:BB:CC:DD:EE:FF"))
        first = tmp_config.read_bytes()

        save_config(GoveeConfig(default_mac="11:22:33:44:55:66"))

        backup = config_mod.backup_path()
        assert backup.exists()
        assert backup.read_bytes() == first

    def test_first_save_creates_no_backup(self, tmp_config: pathlib.Path) -> None:
        assert not tmp_config.exists()

        save_config(GoveeConfig(default_mac="AA:BB:CC:DD:EE:FF"))

        assert tmp_config.exists()
        assert not config_mod.backup_path().exists()

    def test_backup_holds_previous_config_as_json(self, tmp_config: pathlib.Path) -> None:
        save_config(
            GoveeConfig(
                default_mac="AA:BB:CC:DD:EE:FF",
                devices={
                    "AA:BB:CC:DD:EE:FF": DeviceConfig(model="H6056", name="Light Bars")
                },
            )
        )
        save_config(GoveeConfig(default_mac="11:22:33:44:55:66"))

        data = json.loads(config_mod.backup_path().read_text())
        assert data["version"] == CONFIG_VERSION
        assert data["default_mac"] == "AA:BB:CC:DD:EE:FF"
        assert data["devices"]["AA:BB:CC:DD:EE:FF"]["name"] == "Light Bars"

    def test_backup_is_rolling_not_append_only(
        self, tmp_config: pathlib.Path
    ) -> None:
        save_config(GoveeConfig(default_mac="AA:BB:CC:DD:EE:FF"))
        save_config(GoveeConfig(default_mac="11:22:33:44:55:66"))
        second = tmp_config.read_bytes()

        save_config(GoveeConfig(default_mac="99:88:77:66:55:44"))

        assert config_mod.backup_path().read_bytes() == second
        assert json.loads(tmp_config.read_text())["default_mac"] == "99:88:77:66:55:44"


class TestSaveConfigIsAtomic:
    def test_successful_save_leaves_no_temp_file(self, tmp_config: pathlib.Path) -> None:
        save_config(GoveeConfig(default_mac="AA:BB:CC:DD:EE:FF"))

        leftovers = sorted(p.name for p in tmp_config.parent.iterdir())
        assert leftovers == ["config.json"]

    def test_failed_save_leaves_previous_config_intact(
        self, tmp_config: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write that dies mid-serialization must not truncate a good config.

        With a direct ``open(path, "w")`` the file is emptied before the
        failure, which is exactly the way a registry gets lost; tmp+replace
        keeps the old bytes on disk.
        """
        save_config(GoveeConfig(default_mac="AA:BB:CC:DD:EE:FF"))
        good = tmp_config.read_bytes()

        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("disk full")

        monkeypatch.setattr(config_mod.json, "dump", boom)
        with pytest.raises(RuntimeError, match="disk full"):
            save_config(GoveeConfig(default_mac="11:22:33:44:55:66"))

        assert tmp_config.read_bytes() == good
        assert sorted(p.name for p in tmp_config.parent.iterdir()) == [
            "config.json",
            "config.json.bak",
        ]
