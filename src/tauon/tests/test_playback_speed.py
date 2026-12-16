# Copyright © 2026, Tauon contributors
"""Playback speed changes pitch and source position independently of listening time."""

from __future__ import annotations

import ast
import ctypes
import math
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from tauon.tests.test_phazor_multichannel import LAYOUTS, decode, encode, render, reset
from tauon.tests.test_phazor_multichannel import capture as capture_fixture

if TYPE_CHECKING:
	from collections.abc import Generator

capture = capture_fixture


@pytest.fixture
def speed_capture(capture: ctypes.CDLL) -> Generator[ctypes.CDLL, None, None]:
	capture.set_playback_speed.argtypes = [ctypes.c_float]
	assert capture.set_playback_speed(1.0)
	yield capture
	assert capture.set_playback_speed(1.0)


def tone(aud: ctypes.CDLL, tmp_path: Path, rate: int, channels: int = 2) -> Path:
	samples = [
		int(8388608 * 0.1 * math.sin(2 * math.pi * (channel + 1) * 440 * frame / rate))
		for frame in range(rate // 3)
		for channel in range(channels)
	]
	return encode(aud, tmp_path, channels, samples, rate=rate)


@pytest.mark.parametrize("speed", [0.1, 0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0])
@pytest.mark.parametrize(("source_rate", "output_rate"), [(44100, 44100), (44100, 48000), (96000, 96000)])
def test_speed_pitch_and_position_across_sample_rates(
	speed_capture: ctypes.CDLL, tmp_path: Path, speed: float, source_rate: int, output_rate: int,
) -> None:
	reset(speed_capture, LAYOUTS[2], output_rate)
	decode(speed_capture, tone(speed_capture, tmp_path, source_rate))
	assert speed_capture.set_playback_speed(speed)
	actual = render(speed_capture, output_rate // 10, 2)[::2]
	assert speed_capture.get_position_ms() == pytest.approx(100 * speed, abs=2)
	crossings = [index for index in range(200, len(actual) - 1) if actual[index] <= 0 < actual[index + 1]]
	frequency = (len(crossings) - 1) * output_rate / (crossings[-1] - crossings[0])
	assert frequency == pytest.approx(440 * speed, rel=0.002)


def test_live_speed_reset_pause_and_seek(speed_capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(speed_capture, LAYOUTS[2])
	decode(speed_capture, tone(speed_capture, tmp_path, 48000))
	render(speed_capture, 2400, 2)
	assert speed_capture.set_playback_speed(0.5)
	render(speed_capture, 2400, 2)
	assert speed_capture.get_position_ms() == pytest.approx(75, abs=2)
	assert speed_capture.set_playback_speed(2.0)
	render(speed_capture, 2400, 2)
	assert speed_capture.get_position_ms() == pytest.approx(175, abs=2)
	assert speed_capture.set_playback_speed(1.0)
	render(speed_capture, 2400, 2)
	assert speed_capture.get_position_ms() == pytest.approx(225, abs=2)
	speed_capture.capture_state(1)
	position = speed_capture.get_position_ms()
	assert render(speed_capture, 2400, 2) == [0.0] * 4800
	assert speed_capture.get_position_ms() == position
	speed_capture.capture_seek(50)
	assert speed_capture.get_position_ms() == 50
	speed_capture.capture_state(0)
	speed_capture.capture_step()
	assert speed_capture.set_playback_speed(0.5)
	render(speed_capture, 2400, 2)
	assert speed_capture.get_position_ms() == pytest.approx(75, abs=2)


@pytest.mark.parametrize("speed", [0.1, 0.5, 2.0, 2.5, 3.0])
def test_resampler_tail_drains_at_end(speed_capture: ctypes.CDLL, tmp_path: Path, speed: float) -> None:
	reset(speed_capture, LAYOUTS[2])
	frames = decode(speed_capture, tone(speed_capture, tmp_path, 48000))
	assert speed_capture.set_playback_speed(speed)
	actual = render(speed_capture, int(frames / speed) + 256, 2)[::2]
	assert any(abs(value) > 0.01 for value in actual[-512:-256])
	assert actual[-128:] == [0.0] * 128
	assert speed_capture.pending_output_fill() == 0
	assert speed_capture.get_position_ms() == pytest.approx(frames / 48, abs=1)


def test_speed_preserves_surround_channels(speed_capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(speed_capture, LAYOUTS[8])
	decode(speed_capture, tone(speed_capture, tmp_path, 48000, 8))
	assert speed_capture.set_playback_speed(1.5)
	actual = render(speed_capture, 2400, 8)
	for channel in range(8):
		samples = actual[channel::8]
		assert max(samples[200:]) == pytest.approx(0.1, abs=0.002)


@pytest.mark.parametrize("speed", [0.5, 1.0, 2.0])
@pytest.mark.parametrize("correction", [-0.05, 0.0, 0.05])
def test_listening_time_uses_wall_clock_during_position_correction(speed: float, correction: float) -> None:
	from tauon.t_modules.t_phazor import SYNC_GAIN, ClockFollow
	path = Path(__file__).resolve().parents[1] / "t_modules/t_phazor.py"
	tree = ast.parse(path.read_text())
	track = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "track")
	module = ast.Module(body=[track], type_ignores=[])
	pctl = SimpleNamespace(
		total_playtime=0.0, playing_time=10.0, decode_time=10.0, output_latency=0.0,
		a_time=0.0, track_queue=[42], queue_step=0, test_progress=Mock(),
	)
	tauon = SimpleNamespace(lfm_scrobbler=SimpleNamespace(update=Mock()), star_store=SimpleNamespace(add=Mock()))
	# The backend is a little ahead of or behind where the wall clock lands
	clock = 10 + 0.5 * speed
	context = {
		"pctl": pctl, "tauon": tauon, "loaded_track": None, "loaded_track_streamed": False,
		"loaded_track_growing": False, "player_timer": SimpleNamespace(hit=lambda: 0.5), "applied_rate": speed,
		"aud": SimpleNamespace(), "get_latency": None, "clock_follow": ClockFollow(),
		"backend_position": lambda: clock + correction, "backend_finished": lambda: False,
	}
	exec(compile(module, str(path), "exec"), context)  # noqa: S102
	context["track"](end=False)
	# Listening time is wall time, whatever the speed or correction
	assert pctl.total_playtime == pctl.a_time == 0.5
	tauon.lfm_scrobbler.update.assert_called_once_with(0.5)
	tauon.star_store.add.assert_called_once_with(42, 0.5)
	assert pctl.playing_time == pytest.approx(clock + correction * SYNC_GAIN)
	assert pctl.decode_time == pctl.playing_time


@pytest.mark.parametrize("speed", [0.1, 0.5, 2.0, 2.5, 3.0])
def test_gapless_speed_survives_rate_and_layout_changes(speed_capture: ctypes.CDLL, tmp_path: Path, speed: float) -> None:
	reset(speed_capture, LAYOUTS[8])
	old = encode(speed_capture, tmp_path, 6, [1048576] * (4410 * 6), rate=44100, name="old.flac")
	new = encode(speed_capture, tmp_path, 4, [2097152] * (9600 * 4), rate=96000, name="new.flac")
	assert speed_capture.set_playback_speed(speed)
	assert speed_capture.capture_load(bytes(old), 0)
	speed_capture.capture_queue(bytes(new))
	frames = speed_capture.capture_decode()
	actual = render(speed_capture, int(frames / speed) + 128, 8)
	before = int(2400 / speed) * 8
	after = int(7200 / speed) * 8
	assert actual[before:before + 8] == pytest.approx([0.125] * 6 + [0, 0], abs=1e-5)
	assert actual[after:after + 8] == pytest.approx([0.25, 0.25, 0, 0, 0.25, 0.25, 0, 0], abs=1e-5)
	assert speed_capture.get_position_ms() == pytest.approx(100, abs=2)
	assert speed_capture.pending_output_fill() == 0


def test_late_gapless_queue_during_speed_tail(speed_capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(speed_capture, LAYOUTS[2])
	old = encode(speed_capture, tmp_path, 2, [1048576] * 4800, name="old.flac")
	new = encode(speed_capture, tmp_path, 2, [2097152] * 4800, name="new.flac")
	assert speed_capture.set_playback_speed(2.0)
	decode(speed_capture, old)
	render(speed_capture, 1199, 2)
	speed_capture.capture_queue(bytes(new))
	speed_capture.capture_state(0)
	speed_capture.capture_step()
	actual = render(speed_capture, 1000, 2)
	assert actual[400:800] == pytest.approx([0.25] * 400, abs=1e-5)


def test_speed_filter_released_at_normal_speed(speed_capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(speed_capture, LAYOUTS[2])
	decode(speed_capture, tone(speed_capture, tmp_path, 48000))
	engaged = ctypes.c_bool.in_dll(speed_capture, "speed_engaged")
	assert speed_capture.set_playback_speed(0.5)
	render(speed_capture, 2400, 2)
	assert engaged.value
	# Gapless advances never reset the ring, so returning to 1.0 alone must drop the filter
	assert speed_capture.set_playback_speed(1.0)
	actual = render(speed_capture, 4800, 2)[::2]
	assert not engaged.value
	assert speed_capture.get_position_ms() == pytest.approx(125, abs=2)
	quiet = longest = 0
	for value in actual:
		quiet = quiet + 1 if abs(value) < 1e-3 else 0
		longest = max(longest, quiet)
	assert longest < 4
	crossings = [index for index in range(2400, len(actual) - 1) if actual[index] <= 0 < actual[index + 1]]
	frequency = (len(crossings) - 1) * 48000 / (crossings[-1] - crossings[0])
	assert frequency == pytest.approx(440, rel=0.002)
