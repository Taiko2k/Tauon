# Copyright © 2026, Taiko2k captain(dot)gxj(at)gmail.com
"""PCM leaves PHAzOR as decoded when nothing processes it, and get_bit_perfect() says why when it doesn't."""

from __future__ import annotations

import ctypes
import io
import os
import random
import struct
import types
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tauon.tests.test_phazor_multichannel import (  # noqa: F401
	LAYOUTS,
	capture,
	decode,
	encode,
	encode_ogg,
	render,
	reset,
)

if TYPE_CHECKING:
	from collections.abc import Generator

BP_IDLE = 1 << 0
BP_VOLUME = 1 << 1
BP_GAIN = 1 << 2
BP_EQ = 1 << 3
BP_TEMPO = 1 << 5
BP_RESAMPLE = 1 << 6
BP_MIX = 1 << 8
BP_DEPTH = 1 << 9
BP_UNVERIFIED = 1 << 17  # the capture rig is a miniaudio build, so nothing past PHAzOR is seen
BP_NO_SOURCE = 1 << 18
BP_SPEED = 1 << 19

FRAMES = 4096


def noise(channels: int, depth: int, frames: int = FRAMES) -> list[int]:
	"""Full scale noise, both extremes included, so every bit gets used"""
	rng = random.Random(depth * 10 + channels)
	top = (1 << (depth - 1)) - 1
	samples = [rng.randint(-top - 1, top) for _ in range(frames * channels)]
	samples[0], samples[1] = -top - 1, top
	return samples


def play(capture: ctypes.CDLL, path: Path, channels: int) -> tuple[list[float], int]:
	"""Render the first half, read the status mid track, then render the rest"""
	assert decode(capture, path) == FRAMES
	half = FRAMES // 2
	out = render(capture, half, channels)
	status = capture.get_bit_perfect()
	out += render(capture, FRAMES - half, channels)
	assert status & BP_UNVERIFIED
	return out, status & ~BP_UNVERIFIED


@pytest.mark.parametrize("depth", [16, 24])
def test_untouched_output_is_bit_exact(capture: ctypes.CDLL, tmp_path: Path, depth: int) -> None:
	reset(capture, LAYOUTS[2])
	samples = noise(2, depth)
	out, status = play(capture, encode(capture, tmp_path, 2, samples, depth=depth), 2)
	assert status == 0
	scale = 1 << (depth - 1)
	# Back to integers the way a sink converting F32 would, with no tolerance
	assert [round(v * scale) for v in out] == samples
	assert [v * scale for v in out] == [float(s) for s in samples]


def test_stereo_on_surround_device_is_bit_exact(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[6])
	samples = noise(2, 24)
	out, status = play(capture, encode(capture, tmp_path, 2, samples), 6)
	assert status == 0
	scale = 1 << 23
	assert [round(out[i * 6 + c] * scale) for i in range(FRAMES) for c in range(2)] == samples
	assert all(out[i * 6 + c] == 0.0 for i in range(FRAMES) for c in range(2, 6))


def test_volume_is_reported(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	samples = noise(2, 24)
	capture.capture_gain(0.9)
	out, status = play(capture, encode(capture, tmp_path, 2, samples), 2)
	assert status == BP_VOLUME
	assert [round(v * (1 << 23)) for v in out] != samples


def test_replaygain_is_reported(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	# As the app sets it for the next track: applied at decode
	capture.replaygain_set_pending.argtypes = [ctypes.c_float]
	capture.replaygain_set_pending(0.5)
	try:
		_, status = play(capture, encode(capture, tmp_path, 2, noise(2, 24)), 2)
	finally:
		capture.replaygain_set_pending(1.0)
	assert status == BP_GAIN


def test_eq_is_reported(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	capture.capture_eq(-3.0)
	_, status = play(capture, encode(capture, tmp_path, 2, noise(2, 24)), 2)
	assert status & BP_EQ


def test_resampling_is_reported(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2], rate=48000)
	path = encode(capture, tmp_path, 2, noise(2, 24), rate=44100)
	decode(capture, path)
	render(capture, 1024, 2)
	assert capture.get_bit_perfect() == BP_RESAMPLE | BP_UNVERIFIED


def test_downmix_is_reported(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	_, status = play(capture, encode(capture, tmp_path, 6, noise(6, 24)), 2)
	assert status == BP_MIX


def test_32_bit_source_is_reported(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	_, status = play(capture, encode(capture, tmp_path, 2, noise(2, 32), depth=32), 2)
	assert status == BP_DEPTH


def test_lossy_source_is_marked(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	path = encode_ogg(capture, tmp_path, "vorbis", 2)
	decode(capture, path)
	render(capture, 1024, 2)
	assert capture.get_bit_perfect() == BP_NO_SOURCE | BP_UNVERIFIED


def test_lossless_source_is_not_marked(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	_, status = play(capture, encode(capture, tmp_path, 2, noise(2, 16), depth=16), 2)
	assert not status & BP_NO_SOURCE


@pytest.mark.parametrize("control", ["tempo", "speed"])
def test_centred_speed_and_tempo_return_to_bit_perfect(capture: ctypes.CDLL, tmp_path: Path, control: str) -> None:
	reset(capture, LAYOUTS[2])
	frames = 32768
	samples = noise(2, 24, frames)
	setter = capture.set_playback_tempo if control == "tempo" else capture.set_playback_speed
	setter.argtypes = [ctypes.c_float]
	flag = BP_TEMPO if control == "tempo" else BP_SPEED
	assert decode(capture, encode(capture, tmp_path, 2, samples)) == frames
	try:
		assert setter(1.25)
		render(capture, 4096, 2)
		assert capture.get_bit_perfect() & ~BP_UNVERIFIED == flag
		assert setter(1.0)
		# Plays out what the stage still holds (~4500 frames for tempo), then the
		# ring carries on in the same call rather than leaving a gap
		assert capture.get_audio(8192, (ctypes.c_float * (8192 * 2))()) == 8192
		assert capture.get_bit_perfect() & ~BP_UNVERIFIED == 0
		out = [round(v * (1 << 23)) for v in render(capture, 1024, 2)]
	finally:
		setter(1.0)
	# Straight from the ring again: an unbroken run of the source, unchanged
	starts = [i for i in range(0, len(samples) - len(out), 2) if samples[i] == out[0] and samples[i + 1] == out[1]]
	assert any(samples[i:i + len(out)] == out for i in starts)


def test_stopped_is_idle(capture: ctypes.CDLL) -> None:
	reset(capture, LAYOUTS[2])
	capture.capture_state(2)  # STOPPED
	assert capture.get_bit_perfect() == BP_IDLE


def test_target_bit_perfect_fades_volume_to_unity(capture: ctypes.CDLL, tmp_path: Path) -> None:
	"""Switching it on fades up from the old volume, then plays bit exact"""
	reset(capture, LAYOUTS[2])
	samples = noise(2, 24)
	path = encode(capture, tmp_path, 2, samples)
	capture.capture_gain(0.5)
	capture.config_set_bit_perfect(1)
	try:
		# As the player does on reload: a short ramp, done well before mid track
		capture.ramp_volume(100, 20)
		assert decode(capture, path) == FRAMES
		half = FRAMES // 2
		out = render(capture, 64, 2)
		during = capture.get_bit_perfect()
		out += render(capture, half - 64, 2)
		after = capture.get_bit_perfect()
		out += render(capture, FRAMES - half, 2)
	finally:
		capture.config_set_bit_perfect(0)
		capture.capture_gain(1.0)
	assert during & BP_VOLUME
	assert after & ~BP_UNVERIFIED == 0
	scale = 1 << 23
	# Starts at the old volume rather than jumping to full
	assert abs(out[0] * scale) < abs(samples[0]) * 0.6
	assert [round(v * scale) for v in out[half * 2:]] == samples[half * 2:]


def to_int(capture: ctypes.CDLL, values: list[float], bytes_: int, *, miniaudio: bool = False) -> list[int]:
	"""Convert floats as the miniaudio output path does (or as miniaudio itself would)"""
	src = (ctypes.c_float * len(values))(*values)
	dst = (ctypes.c_ubyte * (len(values) * bytes_))()
	convert = capture.capture_ma_float_to_int if miniaudio else capture.capture_float_to_int
	convert(src, dst, len(values), bytes_)
	raw = bytes(dst)
	if bytes_ == 1:
		return [b - 128 for b in raw]
	return [int.from_bytes(raw[i:i + bytes_], "little", signed=True) for i in range(0, len(raw), bytes_)]


@pytest.mark.parametrize(("depth", "bytes_", "shift"), [(16, 2, 0), (24, 3, 0), (16, 4, 16), (24, 4, 8), (8, 1, 0)])
def test_integer_output_restores_the_decoded_integers(
	capture: ctypes.CDLL, depth: int, bytes_: int, shift: int,
) -> None:
	samples = noise(2, depth)
	floats = [v / (1 << (depth - 1)) for v in samples]
	assert to_int(capture, floats, bytes_) == [v << shift for v in samples]


def test_integer_output_clamps_full_scale(capture: ctypes.CDLL) -> None:
	assert to_int(capture, [1.0, -1.0, 2.0, float("nan")], 2) == [32767, -32768, 32767, 0]
	assert to_int(capture, [1.0, -1.0], 3) == [8388607, -8388608]
	assert to_int(capture, [1.0, -1.0], 4) == [2147483647, -2147483648]


def test_miniaudio_conversion_is_not_exact(capture: ctypes.CDLL) -> None:
	"""Why the miniaudio path converts itself: miniaudio's own s24 step loses the lowest bit"""
	samples = noise(2, 24)
	floats = [v / (1 << 23) for v in samples]
	theirs = to_int(capture, floats, 3, miniaudio=True)
	wrong = sum(a != b for a, b in zip(theirs, samples, strict=True))
	assert wrong > len(samples) * 0.9


BP_PENDING = 1 << 20

START = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_int)
READ = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
CLOSE = ctypes.CFUNCTYPE(None)


def float_wav(samples: list[int], depth: int, rate: int, channels: int = 2) -> bytes:
	"""The streamed float WAV FFmpeg sends PHAzOR"""
	fmt = struct.pack("<HHIIHH", 3, channels, rate, rate * channels * 4, channels * 4, 32)
	data = struct.pack(f"<{len(samples)}f", *(v / (1 << (depth - 1)) for v in samples))
	return b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt \
		+ b"data" + struct.pack("<I", 0xFFFFFFFF) + data


class FakeFFmpeg:
	"""Stands in for t_phazor's FFRun: records the rate PHAzOR asks for and serves a WAV"""

	def __init__(self, capture: ctypes.CDLL, data: bytes) -> None:
		self.data = data
		self.pos = 0
		self.rates: list[int] = []
		self.callbacks = (START(self.start), READ(self.read), CLOSE(lambda: None), CLOSE(lambda: None))
		capture.set_callbacks.argtypes = [ctypes.c_void_p] * 4
		capture.set_callbacks(*(ctypes.cast(cb, ctypes.c_void_p) for cb in self.callbacks))

	def start(self, _uri: bytes, _start_ms: int, rate: int) -> int:
		self.rates.append(rate)
		self.pos = 0
		return 0

	def read(self, buf: int, size: int) -> int:
		chunk = self.data[self.pos:self.pos + size]
		ctypes.memmove(buf, chunk, len(chunk))
		self.pos += len(chunk)
		return len(chunk)


@pytest.fixture
def ffmpeg_file(capture: ctypes.CDLL, tmp_path: Path) -> Generator[Path, None, None]:
	path = tmp_path / "fixture.tta"  # an extension PHAzOR hands to FFmpeg
	path.write_bytes(b"\0" * 64)
	capture.set_source_format.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
	yield path
	capture.config_set_resample(1)
	capture.set_callbacks(None, None, None, None)


def test_ffmpeg_keeps_the_source_rate_when_avoiding_resampling(
	capture: ctypes.CDLL, ffmpeg_file: Path,
) -> None:
	reset(capture, LAYOUTS[2], rate=44100)
	capture.config_set_resample(0)
	samples = noise(2, 24)
	fake = FakeFFmpeg(capture, float_wav(samples, 24, 44100))
	assert capture.capture_load(os.fsencode(ffmpeg_file), 0)
	assert fake.rates == [0]  # no -ar
	assert capture.capture_decode() == FRAMES
	capture.set_source_format(b"alac", b"stereo", 44100, 24, 0)
	half = FRAMES // 2
	out = render(capture, half, 2)
	assert capture.get_bit_perfect() == BP_UNVERIFIED
	out += render(capture, FRAMES - half, 2)
	assert [round(v * (1 << 23)) for v in out] == samples


def test_ffmpeg_rate_is_adopted_before_any_audio_is_queued(capture: ctypes.CDLL, ffmpeg_file: Path) -> None:
	reset(capture, LAYOUTS[2], rate=48000)
	capture.config_set_resample(0)
	source_rate = ctypes.c_int.in_dll(capture, "sample_rate_src")
	# As if the device had been asked for 44.1 kHz and refused, so the rig's
	# miniaudio build doesn't open a real device to re-clock
	requested = ctypes.c_int.in_dll(capture, "mini_requested_rate")
	requested.value = 44100
	try:
		FakeFFmpeg(capture, float_wav(noise(2, 24), 24, 44100))
		assert capture.capture_load(os.fsencode(ffmpeg_file), 0)
		capture.pump_decode()
		assert source_rate.value == 44100
		assert capture.get_buff_fill() == 0  # held back for the device to re-clock first
		capture.pump_decode()
		assert capture.get_buff_fill() > 0
		capture.set_source_format(b"alac", b"stereo", 44100, 24, 0)
		render(capture, 256, 2)
		# The device stayed at 48 kHz, so PHAzOR covers the gap, as for FLAC
		assert capture.get_bit_perfect() & ~BP_UNVERIFIED == BP_RESAMPLE
	finally:
		requested.value = 0


def test_ffmpeg_resamples_to_the_output_rate_otherwise(capture: ctypes.CDLL, ffmpeg_file: Path) -> None:
	reset(capture, LAYOUTS[2], rate=48000)
	fake = FakeFFmpeg(capture, float_wav(noise(2, 24), 24, 48000))
	assert capture.capture_load(os.fsencode(ffmpeg_file), 0)
	assert fake.rates == [48000]


@pytest.mark.parametrize(("codec", "layout", "rate", "bits", "expected"), [
	(None, None, 0, 0, BP_PENDING),
	(b"alac", b"stereo", 44100, 24, 0),
	(b"aac", b"stereo", 44100, 0, BP_NO_SOURCE),
	(b"dsd_lsbf_planar", b"stereo", 44100, 1, BP_NO_SOURCE),
	(b"flac", b"7.1(wide)", 44100, 24, BP_MIX),
	(b"alac", b"stereo", 96000, 24, BP_RESAMPLE),
])
def test_ffmpeg_source_report(
	capture: ctypes.CDLL, ffmpeg_file: Path,
	codec: bytes | None, layout: bytes | None, rate: int, bits: int, expected: int,
) -> None:
	reset(capture, LAYOUTS[2], rate=44100)
	FakeFFmpeg(capture, float_wav(noise(2, 16), 16, 44100))
	assert capture.capture_load(os.fsencode(ffmpeg_file), 0)
	capture.capture_decode()
	if codec is not None:
		capture.set_source_format(codec, layout, rate, bits, 0)
	render(capture, 1024, 2)
	assert capture.get_bit_perfect() & ~BP_UNVERIFIED == expected


def test_ffrun_leaves_out_the_rate_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
	from tauon.t_modules import t_phazor

	commands: list[list[str]] = []

	class Popen:
		def __init__(self, cmd: list[str], **_kwargs: object) -> None:
			commands.append(cmd)
			self.stderr = io.BytesIO()

	monkeypatch.setattr(t_phazor.subprocess, "Popen", Popen)
	tauon = types.SimpleNamespace(get_ffmpeg=lambda: Path("ffmpeg"))
	run = t_phazor.FFRun(tauon)
	run.start(b"track.m4a", 0, 0)
	run.decoder = None
	run.start(b"track.m4a", 0, 48000)
	run.decoder = None
	assert "-ar" not in commands[0]
	assert commands[1][commands[1].index("-ar") + 1] == "48000"
	assert commands[0][-1] == commands[1][-1] == "-"
