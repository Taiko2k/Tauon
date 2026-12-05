# Copyright © 2026, Taiko2k captain(dot)gxj(at)gmail.com
"""Capture decoded multichannel output without opening a physical audio device."""

from __future__ import annotations

import ctypes
import hashlib
import math
import os
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
	from collections.abc import Generator

ROOT = Path(__file__).resolve().parents[3]
FL, FR, FC, LFE, RL, RR, SL, SR, RC = range(9)
LAYOUTS = {
	1: [10],
	2: [FL, FR],
	3: [FL, FR, FC],
	4: [FL, FR, RL, RR],
	5: [FL, FR, FC, RL, RR],
	6: [FL, FR, FC, LFE, RL, RR],
	7: [FL, FR, FC, LFE, RC, SL, SR],
	8: [FL, FR, FC, LFE, RL, RR, SL, SR],
}
VORBIS_LAYOUTS = {
	1: [10],
	2: [FL, FR],
	3: [FL, FC, FR],
	4: [FL, FR, RL, RR],
	5: [FL, FC, FR, RL, RR],
	6: [FL, FC, FR, RL, RR, LFE],
	7: [FL, FC, FR, SL, SR, RC, LFE],
	8: [FL, FC, FR, SL, SR, RL, RR, LFE],
}


_LIB: ctypes.CDLL | None = None


def _build() -> Path:
	"""Compile the capture bridge, reusing a build of the same sources from an earlier run"""
	cc = shutil.which(os.environ.get("CC", "cc"))
	pkg_config = shutil.which("pkg-config")
	if cc is None or pkg_config is None or sys.platform == "win32":
		pytest.skip("native capture requires a C compiler and pkg-config")
	packages = [
		"flac",
		"libopenmpt",
		"libmpg123",
		"opusfile",
		"wavpack",
		"samplerate",
		"vorbisfile",
		"vorbisenc",
		"ogg",
		"libgme",
	]
	deps = subprocess.run([pkg_config, "--cflags", "--libs", *packages], capture_output=True, text=True, check=False)
	if deps.returncode:
		pytest.skip("Phazor development libraries are unavailable")
	sources = [
		ROOT / "src/phazor/tests/pcm_capture.c",
		ROOT / "src/phazor/kissfft/kiss_fft.c",
		ROOT / "src/phazor/kissfft/kiss_fftr.c",
	]
	digest = hashlib.sha256(cc.encode() + deps.stdout.encode())
	for path in [*sources, ROOT / "src/phazor/phazor.c"]:
		digest.update(path.read_bytes())
	suffix = ".dylib" if sys.platform == "darwin" else ".so"
	folder = Path(tempfile.gettempdir()) / "phazor-capture-cache"
	output = folder / f"capture-{digest.hexdigest()[:16]}{suffix}"
	if output.is_file():
		return output
	folder.mkdir(exist_ok=True)
	partial = folder / f"{output.name}.{os.getpid()}.tmp"
	cmd = [cc, "-std=c17", "-shared", "-fPIC", "-O1", "-DMINI", f"-I{sysconfig.get_paths()['include']}"]
	if sys.platform == "darwin":
		cmd += [
			"-I/opt/homebrew/include",
			"-undefined",
			"dynamic_lookup",
			"-framework",
			"CoreAudio",
			"-framework",
			"AudioToolbox",
			"-framework",
			"CoreFoundation",
		]
	else:
		cmd += ["-pthread", "-ldl", "-lm"]
	cmd += [*map(str, sources), *shlex.split(deps.stdout), "-o", str(partial)]
	try:
		subprocess.run(cmd, check=True, capture_output=True, text=True)
	except subprocess.CalledProcessError as e:
		pytest.skip(f"native capture does not build here: {e.stderr[-300:]}")
	partial.replace(output)
	return output


@pytest.fixture(scope="module")
def capture() -> Generator[ctypes.CDLL, None, None]:
	global _LIB  # noqa: PLW0603
	if _LIB is None:
		_LIB = _load(_build())
	yield _LIB


def _load(output: Path) -> ctypes.CDLL:
	lib = ctypes.CDLL(str(output))
	lib.capture_reset.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
	lib.capture_encode.argtypes = [ctypes.c_char_p, *([ctypes.c_int] * 4), ctypes.POINTER(ctypes.c_int32)]
	lib.capture_encode_vorbis.argtypes = [ctypes.c_char_p, *([ctypes.c_int] * 3), ctypes.POINTER(ctypes.c_int32)]
	lib.capture_ogg_reference.argtypes = [ctypes.c_char_p, *([ctypes.c_int] * 3), ctypes.POINTER(ctypes.c_float)]
	lib.capture_load.argtypes = [ctypes.c_char_p, ctypes.c_int]
	lib.get_audio.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_float)]
	lib.capture_gain.argtypes = [ctypes.c_float]
	lib.capture_rg.argtypes = [ctypes.c_float]
	lib.capture_eq.argtypes = [ctypes.c_float]
	lib.capture_output.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
	lib.capture_queue.argtypes = [ctypes.c_char_p]
	lib.capture_rg_boundary.argtypes = [ctypes.c_float]
	lib.capture_stereo.argtypes = [ctypes.c_float, ctypes.c_float, ctypes.c_int]
	lib.replaygain_set_live.argtypes = [ctypes.c_float]
	lib.get_level_peak_l.restype = ctypes.c_float
	lib.get_level_peak_r.restype = ctypes.c_float
	assert lib.capture_init()
	return lib
	lib.capture_cleanup()


def reset(capture: ctypes.CDLL, layout: list[int], rate: int = 48000) -> None:
	capture.capture_reset(rate, len(layout), (ctypes.c_int * len(layout))(*layout))


def encode(
	capture: ctypes.CDLL,
	tmp_path: Path,
	channels: int,
	samples: list[int],
	*,
	rate: int = 48000,
	depth: int = 24,
	name: str = "fixture.flac",
) -> Path:
	path = tmp_path / name
	values = (ctypes.c_int32 * len(samples))(*samples)
	assert capture.capture_encode(os.fsencode(path), channels, rate, depth, len(samples) // channels, values)
	return path


def decode(capture: ctypes.CDLL, path: Path, seek_ms: int = 0) -> int:
	assert capture.capture_load(os.fsencode(path), seek_ms)
	frames = capture.capture_decode()
	assert frames >= 0
	return frames


def render(capture: ctypes.CDLL, frames: int, channels: int) -> list[float]:
	data = (ctypes.c_float * (frames * channels))(*([123.0] * (frames * channels)))
	capture.get_audio(frames, data)
	return list(data)


@pytest.mark.parametrize("channels", range(1, 9))
@pytest.mark.parametrize("depth", [16, 24, 32])
def test_flac_speaker_routing_and_bit_depth(capture: ctypes.CDLL, tmp_path: Path, channels: int, depth: int) -> None:
	layout = LAYOUTS[channels]
	reset(capture, layout)
	frames = 128
	scale = 1 << (depth - 1)
	samples = [int(scale * ((c + 1) / 32)) for frame in range(frames) for c in range(channels)]
	path = encode(capture, tmp_path, channels, samples, depth=depth)
	assert decode(capture, path) == frames
	actual = render(capture, frames, channels)
	expected = [value / scale for value in samples]
	assert actual == pytest.approx(expected, abs=1e-7)
	assert capture.get_position_ms() == frames * 1000 // 48000


@pytest.mark.parametrize("channels", [4, 6, 8])
def test_output_reordering(capture: ctypes.CDLL, tmp_path: Path, channels: int) -> None:
	reset(capture, list(reversed(LAYOUTS[channels])))
	samples = [int((c + 1) * 65536) for frame in range(128) for c in range(channels)]
	path = encode(capture, tmp_path, channels, samples)
	decode(capture, path)
	assert render(capture, 1, channels) == pytest.approx([v / 8388608 for v in reversed(samples[:channels])])


@pytest.mark.parametrize("channels", [4, 6, 8])
def test_stereo_downmix_keeps_main_channels_and_reserves_headroom(
	capture: ctypes.CDLL, tmp_path: Path, channels: int
) -> None:
	reset(capture, LAYOUTS[2])
	scale = 1 << 23
	# Each speaker gets its own segment, followed by all speakers at full scale.
	samples = []
	for active in range(channels + 1):
		samples += [scale - 1 if active in (c, channels) else 0 for frame in range(64) for c in range(channels)]
	path = encode(capture, tmp_path, channels, samples)
	frames = decode(capture, path)
	actual = render(capture, frames, 2)
	for c, speaker in enumerate(LAYOUTS[channels]):
		left, right = actual[c * 128 : c * 128 + 2]
		if speaker == LFE:
			assert left == right == 0
		elif speaker in (FL, RL, SL):
			assert left > 0
			assert right == 0
		elif speaker in (FR, RR, SR):
			assert right > 0
			assert left == 0
		else:
			assert left > 0
			assert left == right
	assert max(abs(v) for v in actual) <= 1.0
	assert actual[-2:] == pytest.approx([1.0, 1.0], abs=1e-6)


@pytest.mark.parametrize(("source_rate", "output_rate"), [(44100, 48000), (48000, 96000), (96000, 44100)])
def test_resampling_preserves_all_channels_and_duration(
	capture: ctypes.CDLL, tmp_path: Path, source_rate: int, output_rate: int
) -> None:
	reset(capture, LAYOUTS[8], output_rate)
	frames = 4096
	samples = [
		int(8388608 * 0.1 * math.sin(2 * math.pi * (c + 1) * 100 * frame / source_rate))
		for frame in range(frames)
		for c in range(8)
	]
	path = encode(capture, tmp_path, 8, samples, rate=source_rate)
	count = decode(capture, path)
	assert abs(count - frames * output_rate / source_rate) <= 2
	actual = render(capture, count, 8)
	for c in range(8):
		error = [
			actual[f * 8 + c] - 0.1 * math.sin(2 * math.pi * (c + 1) * 100 * f / output_rate)
			for f in range(128, count - 128)
		]
		assert math.sqrt(sum(v * v for v in error) / len(error)) < 0.001


def test_mixed_layout_queue_and_stereo_decoder_clear_surround(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	for channels in [8, 2, 4, 6]:
		samples = [65536 * (c + 1) for frame in range(64) for c in range(channels)]
		path = encode(capture, tmp_path, channels, samples, name=f"{channels}.flac")
		decode(capture, path)
	actual = render(capture, 256, 8)
	for block, channels in enumerate([8, 2, 4, 6]):
		expected = [0.0] * 8
		for c, speaker in enumerate(LAYOUTS[channels]):
			expected[speaker] = (c + 1) / 128
		assert actual[block * 64 * 8 : (block * 64 + 1) * 8] == pytest.approx(expected)
	# Reuse the slots that held surround audio with a legacy stereo decoder.
	capture.buff_reset()
	capture.capture_stereo(0.25, 0.5, 64)
	assert render(capture, 1, 8) == pytest.approx([0.25, 0.5, 0, 0, 0, 0, 0, 0])


def test_pause_volume_replaygain_and_underrun(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	path = encode(capture, tmp_path, 8, [1048576] * (64 * 8))
	decode(capture, path)
	capture.capture_state(1)
	assert render(capture, 16, 8) == [0.0] * 128
	assert capture.get_position_ms() == 0
	capture.capture_state(0)
	capture.capture_gain(0.5)
	capture.capture_rg(0.5)
	actual = render(capture, 128, 8)
	assert actual[: 64 * 8] == pytest.approx([0.03125] * (64 * 8))
	assert actual[64 * 8 :] == [0.0] * (64 * 8)


def test_linked_compression_on_surround_peak(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	path = encode(capture, tmp_path, 8, [1048576 if c != 7 else 7340032 for frame in range(64) for c in range(8)])
	decode(capture, path)
	capture.capture_rg(2.0)
	capture.capture_compressor(1)
	frame = render(capture, 1, 8)
	assert frame[7] < 0.9
	assert frame[7] / frame[0] == pytest.approx(7.0)


def test_compressor_disable_waits_for_gain_ramp(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[2])
	samples = [round(4194304 * math.sin(2 * math.pi * 997 * i / 48000)) for i in range(24000) for _ in range(2)]
	decode(capture, encode(capture, tmp_path, 2, samples))
	enabled = ctypes.c_int.in_dll(capture, "rg_compressor_enabled")
	capture.replaygain_set_compressor(1)
	capture.replaygain_set_live(4.0)
	assert max(map(abs, render(capture, 4800, 2))) < 0.9
	# Same order as the player: lower the gain, then disable
	capture.replaygain_set_live(2.0)
	capture.replaygain_set_compressor(0)
	assert enabled.value == 1
	assert max(map(abs, render(capture, 2400, 2))) <= 1.0
	assert enabled.value == 0
	assert max(map(abs, render(capture, 4800, 2))) == pytest.approx(1.0, abs=0.001)


def test_eq_has_independent_surround_filter_state(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	samples = [1048576 if c == 7 and frame == 0 else 0 for frame in range(128) for c in range(8)]
	path = encode(capture, tmp_path, 8, samples)
	decode(capture, path)
	capture.capture_eq(6.0)
	actual = render(capture, 128, 8)
	assert any(abs(actual[f * 8 + 7]) > 1e-6 for f in range(1, 128))
	assert all(actual[f * 8 + c] == 0 for f in range(128) for c in range(7))


def test_crossfade_preserves_both_layouts(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	old = encode(capture, tmp_path, 4, [1048576] * (64 * 4), name="old.flac")
	new = encode(capture, tmp_path, 2, [2097152] * (64 * 2), name="new.flac")
	decode(capture, old)
	capture.capture_fade(64)
	decode(capture, new)
	actual = render(capture, 64, 8)
	for f in [0, 32, 63]:
		cross = f / 64
		assert actual[f * 8 : f * 8 + 8] == pytest.approx(
			[0.125 * (1 - cross) + 0.25 * cross] * 2 + [0, 0] + [0.125 * (1 - cross)] * 2 + [0, 0]
		)


@pytest.mark.parametrize("initial_seek", [False, True])
def test_seek_preserves_channel_mapping(capture: ctypes.CDLL, tmp_path: Path, initial_seek: bool) -> None:
	reset(capture, LAYOUTS[8])
	frames = 8192
	samples = [65536 * ((f // 1024) + c + 1) for f in range(frames) for c in range(8)]
	path = encode(capture, tmp_path, 8, samples)
	if initial_seek:
		count = decode(capture, path, seek_ms=50)
	else:
		decode(capture, path)
		capture.capture_seek(50)
		count = capture.capture_decode()
	assert count == frames - 2400
	assert render(capture, 1, 8) == pytest.approx([v / 8388608 for v in samples[2400 * 8 : 2401 * 8]])


def test_rear_channels_map_to_side_speakers(capture: ctypes.CDLL, tmp_path: Path) -> None:
	layout = [FL, FR, FC, LFE, SL, SR]
	reset(capture, layout)
	path = encode(capture, tmp_path, 6, [65536 * (c + 1) for f in range(64) for c in range(6)])
	decode(capture, path)
	assert render(capture, 1, 6) == pytest.approx([(c + 1) / 128 for c in range(6)])


def test_device_layout_change_preserves_buffered_frames(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	path = encode(capture, tmp_path, 8, [65536 * (c + 1) for f in range(64) for c in range(8)])
	decode(capture, path)
	layout = [FL, FR]
	capture.capture_output(2, (ctypes.c_int * 2)(*layout))
	frame = render(capture, 1, 2)
	assert all(v > 0 for v in frame)
	capture.capture_output(8, (ctypes.c_int * 8)(*LAYOUTS[8]))
	assert render(capture, 1, 8) == pytest.approx([(c + 1) / 128 for c in range(8)])


def test_gapless_handover_with_different_channel_counts(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	old = encode(capture, tmp_path, 6, [1048576] * (2048 * 6), name="old.flac")
	new = encode(capture, tmp_path, 4, [2097152] * (2048 * 4), name="new.flac")
	assert capture.capture_load(os.fsencode(old), 0)
	capture.capture_queue(os.fsencode(new))
	assert capture.capture_decode() == 4096
	actual = render(capture, 4096, 8)
	assert actual[:8] == pytest.approx([0.125] * 6 + [0, 0])
	assert actual[2048 * 8 : 2049 * 8] == pytest.approx([0.25, 0.25, 0, 0, 0.25, 0.25, 0, 0])


def test_ring_wraparound_keeps_channel_alignment(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	frames = 150000
	samples = [65536 * (c + 1 + f // 4096 % 8) for f in range(frames) for c in range(8)]
	path = encode(capture, tmp_path, 8, samples)
	assert capture.capture_load(os.fsencode(path), 0)
	played = 0
	while True:
		available = capture.capture_step()
		if available == 0:
			break
		count = min(available, 4096)
		actual = render(capture, count, 8)
		# Multiples of 65536 over 2**23 are exact in float32, so compare exactly
		expected = [value / 8388608 for value in samples[played * 8 : (played + count) * 8]]
		assert actual == expected
		played += count
	assert played == frames


def test_stop_ramp_applies_to_every_channel(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	path = encode(capture, tmp_path, 8, [1048576] * (1024 * 8))
	decode(capture, path)
	capture.capture_state(3)
	actual = render(capture, 512, 8)
	assert actual[:8] == pytest.approx([0.125 * (1 - 1 / 240)] * 8)
	assert actual[256 * 8 :] == [0.0] * (256 * 8)


def test_replaygain_boundary_updates_all_channels(capture: ctypes.CDLL) -> None:
	reset(capture, LAYOUTS[8])
	capture.capture_stereo(0.25, 0.25, 64)
	capture.capture_rg_boundary(0.5)
	capture.capture_stereo(0.25, 0.25, 64)
	actual = render(capture, 128, 8)
	assert actual[:8] == pytest.approx([0.25, 0.25] + [0.0] * 6)
	assert actual[64 * 8 : 65 * 8] == pytest.approx([0.125, 0.125] + [0.0] * 6)


def test_invalid_device_layout_falls_back_to_stereo(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, [FL, FL, FR, FR])
	assert capture.get_output_channels() == 2
	path = encode(capture, tmp_path, 4, [0, 0, 1048576, 1048576] * 64)
	decode(capture, path)
	assert all(value > 0 for value in render(capture, 1, 2))


def test_surround_only_audio_reaches_visualization(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	path = encode(capture, tmp_path, 8, [1048576 if c == 6 else 0 for f in range(64) for c in range(8)])
	decode(capture, path)
	render(capture, 64, 8)
	assert capture.get_level_peak_l() > 0
	assert capture.get_level_peak_r() == 0


def test_paused_seek_retains_target_block(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8])
	samples = [65536 * (f // 1024 + c + 1) for f in range(8192) for c in range(8)]
	path = encode(capture, tmp_path, 8, samples)
	decode(capture, path)
	capture.capture_state(1)
	capture.capture_seek(50)
	assert capture.get_status() == 1
	assert render(capture, 128, 8) == [0.0] * 1024
	capture.capture_state(0)
	assert capture.capture_decode() == 8192 - 2400
	assert render(capture, 1, 8) == pytest.approx([v / 8388608 for v in samples[2400 * 8 : 2401 * 8]])


def test_oversized_resampled_block_can_pause_and_resume(capture: ctypes.CDLL, tmp_path: Path) -> None:
	reset(capture, LAYOUTS[8], 192000)
	capture.capture_block(8192)
	samples = [65536 * (c + 1) for f in range(8192) for c in range(8)]
	path = encode(capture, tmp_path, 8, samples, rate=8000)
	assert capture.capture_load(os.fsencode(path), 0)
	assert capture.capture_step() > 100000
	capture.capture_state(1)
	assert render(capture, 128, 8) == [0.0] * 1024
	capture.capture_state(0)
	played = 0
	while True:
		available = capture.capture_step()
		if available == 0:
			break
		count = min(available, 4096)
		actual = render(capture, count, 8)
		if 4096 <= played < 180000:
			assert actual[:8] == pytest.approx([(c + 1) / 128 for c in range(8)], abs=1e-6)
		played += count
	assert abs(played - 8192 * 24) <= 1


@pytest.fixture(scope="module", params=["vorbis", "opus"])
def ogg_codec(request: pytest.FixtureRequest) -> str:
	codec = str(request.param)
	if codec == "vorbis":
		return codec
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("Ogg fixture encoding requires FFmpeg")
	encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, check=True)
	if f"lib{codec}" not in encoders.stdout:
		pytest.skip(f"FFmpeg lacks the lib{codec} encoder")
	return codec


def encode_ogg(
	capture: ctypes.CDLL,
	tmp_path: Path,
	codec: str,
	channels: int,
	*,
	rate: int = 48000,
	frames: int = 8192,
	name: str = "fixture",
	active: int | None = None,
	mapping_family: int = 1,
) -> Path:
	# Distinct low-frequency tones also fit Opus's band-limited LFE channel.
	samples = [
		int(8388608 * 0.15 * math.sin(2 * math.pi * (30 + c * 10) * f / rate)) if active is None or c == active else 0
		for f in range(frames)
		for c in range(channels)
	]
	path = tmp_path / f"{name}.{'ogg' if codec == 'vorbis' else 'opus'}"
	if codec == "vorbis":
		values = (ctypes.c_int32 * len(samples))(*samples)
		assert capture.capture_encode_vorbis(os.fsencode(path), channels, rate, frames, values)
		return path
	source = encode(capture, tmp_path, channels, samples, rate=rate, name=f"{name}.flac")
	options = ["-mapping_family", str(mapping_family), "-b:a", f"{channels * 96}k"]
	if channels in (5, 6):
		options += ["-af", f"channelmap=channel_layout={'5.0' if channels == 5 else '5.1'}"]
	subprocess.run(
		["ffmpeg", "-v", "error", "-y", "-i", str(source), "-c:a", f"lib{codec}", *options, str(path)],
		check=True,
		capture_output=True,
	)
	return path


def check_ogg_tones(actual: list[float], layout: list[int], source_channels: int, rate: int) -> None:
	frames = len(actual) // len(layout)
	for out, speaker in enumerate(layout):
		channel = (
			0
			if source_channels == 1 and speaker in (FL, FR)
			else (LAYOUTS[source_channels].index(speaker) if speaker in LAYOUTS[source_channels] else None)
		)
		values = actual[out :: len(layout)]
		if channel is None:
			assert max(abs(v) for v in values) < 1e-5
		else:
			error = [
				values[f] - 0.15 * math.sin(2 * math.pi * (30 + channel * 10) * f / rate)
				for f in range(512, frames - 512)
			]
			assert math.sqrt(sum(v * v for v in error) / len(error)) < 0.015


def ogg_reference(
	capture: ctypes.CDLL, path: Path, codec: str, channels: int, *, layout: list[int], frames: int, seek_ms: int = 0
) -> list[float]:
	data = (ctypes.c_float * (frames * channels))()
	assert capture.capture_ogg_reference(os.fsencode(path), codec == "opus", seek_ms, frames, data) == frames
	result = []
	for f in range(frames):
		for speaker in layout:
			if channels == 1:
				result.append(data[f] if speaker in (FL, FR) else 0)
			elif speaker in VORBIS_LAYOUTS[channels]:
				result.append(data[f * channels + VORBIS_LAYOUTS[channels].index(speaker)])
			else:
				result.append(0)
	return result


@pytest.mark.parametrize("channels", range(1, 9))
def test_ogg_speaker_routing(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str, channels: int) -> None:
	layout = LAYOUTS[8] if channels != 7 else LAYOUTS[7]
	reset(capture, layout)
	path = encode_ogg(capture, tmp_path, ogg_codec, channels)
	count = decode(capture, path)
	assert count == 8192
	expected = ogg_reference(capture, path, ogg_codec, channels, layout=layout, frames=count)
	assert render(capture, count, len(layout)) == pytest.approx(expected, abs=1e-6)


@pytest.mark.parametrize("output_rate", [44100, 96000])
def test_ogg_resampling(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str, output_rate: int) -> None:
	reset(capture, LAYOUTS[8], output_rate)
	path = encode_ogg(capture, tmp_path, ogg_codec, 8)
	count = decode(capture, path)
	assert abs(count - 8192 * output_rate / 48000) <= 2
	check_ogg_tones(render(capture, count, 8), LAYOUTS[8], 8, output_rate)


@pytest.mark.parametrize("active", [2, 3, 6])
def test_ogg_stereo_downmix(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str, active: int) -> None:
	path = encode_ogg(capture, tmp_path, ogg_codec, 8, active=active)
	reset(capture, LAYOUTS[8])
	count = decode(capture, path)
	surround = render(capture, count, 8)
	reset(capture, LAYOUTS[2])
	assert decode(capture, path) == count
	stereo = render(capture, count, 2)
	weight = math.sqrt(0.5)
	gain = 1 / (1 + 3 * weight)
	for f in range(count):
		fl, fr, centre, _lfe, rl, rr, sl, sr = surround[f * 8 : (f + 1) * 8]
		expected = [gain * (fl + weight * (centre + rl + sl)), gain * (fr + weight * (centre + rr + sr))]
		assert stereo[f * 2 : (f + 1) * 2] == pytest.approx(expected, abs=1e-6)
	assert max(abs(v) for v in stereo) < 0.15


def test_ogg_seek(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str) -> None:
	path = encode_ogg(capture, tmp_path, ogg_codec, 8, frames=16384)
	reset(capture, LAYOUTS[8])
	decode(capture, path)
	reset(capture, LAYOUTS[8])
	count = decode(capture, path, seek_ms=100)
	assert count == 16384 - 4800
	actual = render(capture, count, 8)
	expected = ogg_reference(capture, path, ogg_codec, 8, layout=LAYOUTS[8], frames=count, seek_ms=100)
	assert actual == pytest.approx(expected, abs=1e-6)
	capture.capture_seek(50)
	assert capture.capture_decode() == 16384 - 2400
	actual = render(capture, 16384 - 2400, 8)
	expected = ogg_reference(capture, path, ogg_codec, 8, layout=LAYOUTS[8], frames=16384 - 2400, seek_ms=50)
	assert actual == pytest.approx(expected, abs=1e-6)


def test_ogg_chained_layout_change(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str) -> None:
	paths = [encode_ogg(capture, tmp_path, ogg_codec, channels, name=f"link{channels}") for channels in (8, 2, 6)]
	chain = tmp_path / f"chain.{ogg_codec}"
	chain.write_bytes(b"".join(path.read_bytes() for path in paths))
	reset(capture, LAYOUTS[8], 44100)
	expected = []
	for path in paths:
		reset(capture, LAYOUTS[8], 44100)
		expected += render(capture, decode(capture, path), 8)
	reset(capture, LAYOUTS[8], 44100)
	count = decode(capture, chain)
	assert count == len(expected) // 8
	assert render(capture, count, 8) == pytest.approx(expected, abs=1e-6)


def test_ogg_gapless_handover(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str) -> None:
	paths = [encode_ogg(capture, tmp_path, ogg_codec, channels, name=f"track{channels}") for channels in (8, 2)]
	expected = []
	for path in paths:
		reset(capture, LAYOUTS[8], 44100)
		expected += render(capture, decode(capture, path), 8)
	reset(capture, LAYOUTS[8], 44100)
	assert capture.capture_load(os.fsencode(paths[0]), 0)
	capture.capture_queue(os.fsencode(paths[1]))
	count = capture.capture_decode()
	assert count == len(expected) // 8
	assert render(capture, count, 8) == pytest.approx(expected, abs=1e-6)


def test_vorbis_chained_sample_rate_change(capture: ctypes.CDLL, tmp_path: Path) -> None:
	paths = [
		encode_ogg(capture, tmp_path, "vorbis", 8, rate=rate, name=f"link{rate}") for rate in (32000, 44100, 48000)
	]
	chain = tmp_path / "rates.ogg"
	chain.write_bytes(b"".join(path.read_bytes() for path in paths))
	expected = []
	for path in paths:
		reset(capture, LAYOUTS[8], 96000)
		expected += render(capture, decode(capture, path), 8)
	remaining = []
	for path, seek_ms in [(paths[1], 44), (paths[2], 0)]:
		reset(capture, LAYOUTS[8], 96000)
		remaining += render(capture, decode(capture, path, seek_ms=seek_ms), 8)
	reset(capture, LAYOUTS[8], 96000)
	count = decode(capture, chain)
	assert count == len(expected) // 8
	assert render(capture, count, 8) == pytest.approx(expected, abs=1e-6)
	assert capture.get_length_ms() == int(sum(8192 / rate for rate in (32000, 44100, 48000)) * 1000)
	# 300 ms lies in the second link, whose rate differs from the first.
	capture.capture_seek(300)
	count = capture.capture_decode()
	actual = render(capture, count, 8)
	assert count == len(remaining) // 8
	assert actual == pytest.approx(remaining, abs=1e-6)


def test_ogg_pause_volume_and_replaygain(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str) -> None:
	reset(capture, LAYOUTS[8])
	path = encode_ogg(capture, tmp_path, ogg_codec, 8)
	count = decode(capture, path)
	expected = ogg_reference(capture, path, ogg_codec, 8, layout=LAYOUTS[8], frames=count)
	capture.capture_state(1)
	assert render(capture, count, 8) == [0.0] * (count * 8)
	capture.capture_gain(0.5)
	capture.capture_rg(0.5)
	capture.capture_state(0)
	assert render(capture, count, 8) == pytest.approx([v * 0.25 for v in expected], abs=1e-6)


def test_ogg_crossfade_from_flac(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str) -> None:
	reset(capture, LAYOUTS[8])
	old = encode(capture, tmp_path, 8, [1048576] * (8192 * 8), name="old.flac")
	new = encode_ogg(capture, tmp_path, ogg_codec, 8)
	decode(capture, old)
	capture.capture_fade(4096)
	count = decode(capture, new)
	expected = ogg_reference(capture, new, ogg_codec, 8, layout=LAYOUTS[8], frames=count)
	for f in range(4096):
		for c in range(8):
			expected[f * 8 + c] = expected[f * 8 + c] * f / 4096 + 0.125 * (1 - f / 4096)
	assert render(capture, count, 8) == pytest.approx(expected, abs=1e-6)


@pytest.mark.parametrize("ogg_codec", ["opus"], indirect=True)
def test_opus_unlabelled_channels_are_rejected(capture: ctypes.CDLL, tmp_path: Path, ogg_codec: str) -> None:
	reset(capture, LAYOUTS[8])
	path = encode_ogg(capture, tmp_path, ogg_codec, 4, mapping_family=255)
	assert capture.capture_load(os.fsencode(path), 0) == 0
