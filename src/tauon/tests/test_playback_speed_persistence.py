# Copyright © 2026, Tauon contributors

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_config import Config
from tauon.t_modules.t_main import PlayerCtl, load_prefs, save_prefs
from tauon.t_modules.t_prefs import Prefs


def make_bag(directory: Path) -> SimpleNamespace:
	prefs = Prefs(
		view_prefs={}, encoder_output=directory, window_opacity=1.0, ui_scale=1.0,
		power_save=False, discord_allow=False, left_window_control=False, macstyle=False,
		macos=False, phone=False, force_subpixel_text=False, desktop="",
	)
	return SimpleNamespace(
		cf=Config(), prefs=prefs, dirs=SimpleNamespace(config_directory=directory),
		windows=False, formats=SimpleNamespace(VID=set(), DA=set()), download_directories=[],
	)


def make_player(prefs: Prefs) -> PlayerCtl:
	player = PlayerCtl.__new__(PlayerCtl)
	player.prefs = prefs
	player.tauon = SimpleNamespace(gui=SimpleNamespace(request_frame=Mock()))
	return player


@pytest.mark.parametrize("speed", [0.1, 0.75, 1.0, 1.15, 3.0])
def test_slider_setting_survives_save_and_restart(tmp_path: Path, speed: float) -> None:
	bag = make_bag(tmp_path)
	load_prefs(bag)
	player = make_player(bag.prefs)
	player.set_playback_speed(speed)
	save_prefs(bag)

	restarted = make_bag(tmp_path)
	load_prefs(restarted)
	assert make_player(restarted.prefs).playback_speed == speed
	assert f"playback-speed = {speed}" in (tmp_path / "tauon.conf").read_text()


def test_existing_config_defaults_to_normal_speed(tmp_path: Path) -> None:
	(tmp_path / "tauon.conf").write_text("[audio]\nseek-interval = 20\n")
	bag = make_bag(tmp_path)
	load_prefs(bag)
	assert make_player(bag.prefs).playback_speed == 1.0


@pytest.mark.parametrize(("stored", "expected"), [
	("nan", 1.0), ("inf", 1.0), ("invalid", 1.0), ("-2.0", 0.1), ("5.0", 3.0),
])
def test_invalid_saved_speed_is_normalized(tmp_path: Path, stored: str, expected: float) -> None:
	(tmp_path / "tauon.conf").write_text(f"[audio]\nplayback-speed = {stored}\n")
	bag = make_bag(tmp_path)
	load_prefs(bag)
	assert make_player(bag.prefs).playback_speed == expected


def test_config_reload_updates_the_existing_player(tmp_path: Path) -> None:
	bag = make_bag(tmp_path)
	load_prefs(bag)
	player = make_player(bag.prefs)
	player.set_playback_speed(1.15)
	(tmp_path / "tauon.conf").write_text("[audio]\nplayback-speed = 0.87\n")
	load_prefs(bag)
	assert player.playback_speed == 0.87
