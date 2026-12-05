# Copyright © 2026, Tauon contributors
"""DAC pre-roll preserves track audio and listening time at the output rate."""

from __future__ import annotations

import ast
import ctypes
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_enums import Backend
from tauon.t_modules.t_main import load_prefs, save_prefs
from tauon.tests.test_phazor_multichannel import LAYOUTS, decode, encode, render, reset
from tauon.tests.test_phazor_multichannel import capture as capture_fixture
from tauon.tests.test_playback_speed_persistence import make_bag
from tauon.tests.test_settings_layout import settings as settings_fixture

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Over

capture = capture_fixture
settings = settings_fixture


@pytest.mark.parametrize("rate", [44100, 48000, 96000, 192000])
@pytest.mark.parametrize("duration", [100, 1500, 10000])
def test_silence_at_output_rate_preserves_first_samples_and_position(
	capture: ctypes.CDLL,
	tmp_path: Path,
	rate: int,
	duration: int,
) -> None:
	reset(capture, LAYOUTS[2], rate)
	samples = [1048576, -2097152] * 128
	decode(capture, encode(capture, tmp_path, 2, samples, rate=rate))
	capture.config_set_pre_roll(duration)
	capture.capture_pre_roll(rate)
	frames = rate * duration // 1000
	assert capture.is_pre_roll()
	assert render(capture, frames - 7, 2) == [0.0] * ((frames - 7) * 2)
	assert capture.get_position_ms() == 0
	actual = render(capture, 7 + 128, 2)
	assert actual[:14] == [0.0] * 14
	assert actual[14:] == pytest.approx([value / 8388608 for value in samples])
	assert not capture.is_pre_roll()
	assert capture.get_position_ms() == 128 * 1000 // rate


def test_pause_and_seek_do_not_restart_or_skip_the_delay(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	decode(capture, encode(capture, tmp_path, 2, [1048576, -1048576] * 12000))
	capture.config_set_pre_roll(100)
	capture.capture_pre_roll(48000)
	render(capture, 2400, 2)
	capture.capture_state(1)
	assert render(capture, 4800, 2) == [0.0] * 9600
	capture.capture_seek(50)
	assert capture.get_position_ms() == 50
	capture.capture_state(0)
	assert render(capture, 2400, 2) == [0.0] * 4800
	assert not capture.is_pre_roll()
	assert render(capture, 1, 2) == pytest.approx([0.125, -0.125])


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_cue_start_offset_is_preserved_during_pre_roll(capture: ctypes.CDLL, tmp_path: Path, rate: int) -> None:
	reset(capture, LAYOUTS[2], rate)
	samples = [-2097152, -2097152] * rate + [1048576, -1048576] * 128
	path = encode(capture, tmp_path, 2, samples, rate=rate)
	assert decode(capture, path, seek_ms=1000) == 128
	capture.config_set_pre_roll(1500)
	capture.capture_pre_roll(rate)
	assert render(capture, rate * 1500 // 1000, 2) == [0.0] * (rate * 3)
	assert render(capture, 128, 2) == pytest.approx([0.125, -0.125] * 128)
	assert capture.get_position_ms() == 1000 + 128 * 1000 // rate


def test_disable_and_stop_cancel_active_pre_roll(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	decode(capture, encode(capture, tmp_path, 2, [1048576, -1048576] * 128))
	capture.config_set_pre_roll(1500)
	capture.capture_pre_roll(48000)
	capture.config_set_pre_roll(0)
	assert not capture.is_pre_roll()
	assert render(capture, 1, 2) == pytest.approx([0.125, -0.125])
	capture.config_set_pre_roll(1500)
	capture.capture_pre_roll(48000)
	capture.end()
	assert not capture.is_pre_roll()
	assert capture.get_status() == 2


def test_pause_responds_when_short_track_is_fully_decoded_during_silence(
	capture: ctypes.CDLL,
	tmp_path: Path,
) -> None:
	reset(capture, LAYOUTS[2])
	decode(capture, encode(capture, tmp_path, 2, [1048576, -1048576] * 128))
	capture.config_set_pre_roll(1500)
	capture.capture_pre_roll(48000)
	assert capture.capture_pause() == 3
	assert render(capture, 4800, 2) == [0.0] * 9600
	assert capture.get_position_ms() == 0
	assert capture.is_pre_roll()
	capture.end()


def test_waits_for_format_before_counting_silence(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	decode(capture, encode(capture, tmp_path, 2, [1048576, -1048576] * 128))
	capture.config_set_pre_roll(100)
	capture.capture_wait_format(1)
	assert render(capture, 6000, 2) == [0.0] * 12000
	assert capture.get_position_ms() == 0
	capture.capture_pre_roll(48000)
	capture.capture_wait_format(0)
	assert render(capture, 4800, 2) == [0.0] * 9600
	assert render(capture, 1, 2) == pytest.approx([0.125, -0.125])


def test_same_rate_gapless_queue_has_no_extra_silence(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	capture.config_set_pre_roll(1500)
	first = encode(capture, tmp_path, 2, [1048576, -1048576] * 128, name="first.flac")
	second = encode(capture, tmp_path, 2, [2097152, -2097152] * 128, name="second.flac")
	assert capture.capture_load(bytes(first), 0)
	capture.capture_queue(bytes(second))
	assert capture.capture_decode() == 256
	actual = render(capture, 256, 2)
	assert actual == pytest.approx([0.125, -0.125] * 128 + [0.25, -0.25] * 128)
	assert not capture.is_pre_roll()


@pytest.mark.parametrize("group", [1, 2, 4, -4])
def test_direct_dsd_uses_silence_pattern_without_advancing_position(capture: ctypes.CDLL, group: int) -> None:
	reset(capture, LAYOUTS[2])
	capture.config_set_pre_roll(100)
	capture.capture_dsd_pre_roll(352800, 2)
	data = (ctypes.c_ubyte * (35280 * 2))()
	assert capture.get_dsd_audio(len(data), data, group, 0) == len(data)
	assert bytes(data) == b"\x69" * len(data)
	assert not capture.is_pre_roll()
	assert capture.get_position_ms() == 0


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("duration", [100, 1500, 10000])
def test_preferences_survive_restart(tmp_path: Path, enabled: bool, duration: int) -> None:
	bag = make_bag(tmp_path)
	load_prefs(bag)
	bag.prefs.use_pre_roll = enabled
	bag.prefs.pre_roll_time = duration
	save_prefs(bag)
	restarted = make_bag(tmp_path)
	load_prefs(restarted)
	assert restarted.prefs.use_pre_roll is enabled
	assert restarted.prefs.pre_roll_time == duration


@pytest.mark.parametrize(("stored", "expected"), [("-1", 100), ("20000", 10000), ("invalid", 1500)])
def test_duration_is_validated(tmp_path: Path, stored: str, expected: int) -> None:
	(tmp_path / "tauon.conf").write_text(f"[audio]\npre-roll-time = {stored}\n")
	bag = make_bag(tmp_path)
	load_prefs(bag)
	assert bag.prefs.pre_roll_time == expected
	assert not bag.prefs.use_pre_roll


@pytest.mark.parametrize("is_cue", [False, True])
def test_silence_does_not_count_as_listening_time_or_trigger_position_correction(is_cue: bool) -> None:
	path = Path(__file__).resolve().parents[1] / "t_modules/t_phazor.py"
	tree = ast.parse(path.read_text())
	track = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "track")
	module = ast.Module(body=[track], type_ignores=[])
	pctl = SimpleNamespace(
		total_playtime=0.0,
		playing_time=10.0,
		decode_time=10.0,
		output_latency=0.0,
		a_time=0.0,
		track_queue=[42],
		queue_step=0,
		test_progress=Mock(),
	)
	tauon = SimpleNamespace(lfm_scrobbler=SimpleNamespace(update=Mock()), star_store=SimpleNamespace(add=Mock()))
	aud = SimpleNamespace(is_pre_roll=lambda: True, get_position_ms=Mock(return_value=400000 if is_cue else 11000))
	backend_position = Mock(return_value=400.0 if is_cue else 11.0)
	context = {
		"pctl": pctl,
		"tauon": tauon,
		"loaded_track": SimpleNamespace(is_cue=is_cue, is_network=False),
		"loaded_track_streamed": False,
		"loaded_track_growing": False,
		"player_timer": SimpleNamespace(hit=lambda: 0.5),
		"applied_rate": 2.0,
		"get_latency": None,
		"clock_follow": Mock(),
		"backend_position": backend_position,
		"aud": aud,
	}
	exec(compile(module, str(path), "exec"), context)  # noqa: S102
	context["track"](end=False)
	assert pctl.playing_time == pctl.decode_time == 10.0
	assert pctl.total_playtime == pctl.a_time == 0.0
	backend_position.assert_not_called()
	aud.get_position_ms.assert_not_called()
	tauon.lfm_scrobbler.update.assert_called_once_with(0)
	tauon.star_store.add.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_audio_settings_apply_pre_roll_changes(settings: Over, tmp_path: Path, enabled: bool) -> None:
	settings.prefs = make_bag(tmp_path).prefs
	settings.phazor_found = True
	settings.platform_system = "Darwin"
	settings.prefs.backend = Backend.PHAZOR
	settings.prefs.phazor_devices = []
	settings.tauon = SimpleNamespace(
		dsd_direct_supported=lambda: False, aero=SimpleNamespace(active=False), trunc_line=lambda text, *_args: text,
	)
	settings.pctl = SimpleNamespace(
		playing_state=0,
		replaygain_applied=False,
		output_compression_active=False,
		output_compression_enabled=False,
		playerCommand="",
		playerCommandReady=False,
	)
	settings.settings_track = Mock()
	rows = Mock()
	rows.y = 0
	rows.switch.side_effect = lambda value, title, *_args, **_kwargs: (
		enabled if title == "Pre-roll silence" else value if isinstance(value, bool) else False
	)
	rows.slider.side_effect = lambda title, value, *_args, **_kwargs: 1600 if title == "Pre-roll duration" else value
	settings.settings_body_output(rows)
	sliders = [call for call in rows.slider.call_args_list if call.args[0] == "Pre-roll duration"]
	assert bool(sliders) is enabled
	if enabled:
		assert sliders[0].args[-1](1500) == "1.5 s"
	assert settings.prefs.use_pre_roll is enabled
	assert settings.prefs.pre_roll_time == (1600 if enabled else 1500)
	assert settings.pctl.playerCommandReady is enabled
	if enabled:
		assert settings.pctl.playerCommand == "reload"
