# Copyright © 2026, Tauon contributors

import base64
import ctypes
import os
import shutil
import subprocess
import threading
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_chromaprint as native
from tauon.t_modules.t_musicbrainz_lookup import MusicBrainzLookup

# Exercise native pointer ownership, failure paths, and the real decoding pipeline.
# ruff: noqa: SLF001


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> native.Chromaprint:
	lib = Mock()
	lib.chromaprint_new.return_value = 0x123456789
	for name in ("start", "feed", "finish"):
		getattr(lib, f"chromaprint_{name}").return_value = 1

	def size(_context: int, output: object) -> int:
		ctypes.cast(output, ctypes.POINTER(ctypes.c_int))[0] = 5
		return 1

	allocation = ctypes.create_string_buffer(b"AQAAAA-fingerprint")

	def fingerprint(_context: int, output: object) -> int:
		ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(allocation)
		return 1

	lib.chromaprint_get_raw_fingerprint_size.side_effect = size
	lib.chromaprint_get_fingerprint.side_effect = fingerprint
	monkeypatch.setattr(native.ctypes, "CDLL", Mock(return_value=lib))
	return native.Chromaprint("test-library")


def test_native_samples_and_pointer_ownership(engine: native.Chromaprint) -> None:
	samples = []

	def feed(context: int, data: ctypes.Array[ctypes.c_int16], count: int) -> int:
		assert context == 0x123456789
		samples.extend(data[index] for index in range(count))
		return 1

	engine.lib.chromaprint_feed.side_effect = feed
	assert engine.fingerprint(b"\xff\x7f\x00\x80\x01\x00" * 20000, threading.Event()) == "AQAAAA-fingerprint"
	assert samples == [32767, -32768, 1] * 20000
	engine.lib.chromaprint_new.assert_called_once_with(1)
	engine.lib.chromaprint_start.assert_called_once_with(0x123456789, 11025, 1)
	assert engine.lib.chromaprint_new.restype is ctypes.c_void_p
	assert engine.lib.chromaprint_get_fingerprint.argtypes[-1] == ctypes.POINTER(ctypes.c_void_p)
	engine.lib.chromaprint_dealloc.assert_called_once()
	assert engine.lib.chromaprint_dealloc.call_args.args[0].value
	engine.lib.chromaprint_free.assert_called_once_with(0x123456789)


@pytest.mark.parametrize("step", ["new", "start", "feed", "finish", "size", "fingerprint"])
def test_native_failure_frees_context_and_output(engine: native.Chromaprint, step: str) -> None:
	name = {"size": "get_raw_fingerprint_size", "fingerprint": "get_fingerprint"}.get(step, step)
	function = getattr(engine.lib, f"chromaprint_{name}")
	function.return_value = 0
	if function.side_effect:
		original = function.side_effect

		def fail_after_allocation(context: int, output: object) -> int:
			original(context, output)
			return 0

		function.side_effect = fail_after_allocation
	with pytest.raises(native.ChromaprintError):
		engine.fingerprint(b"\x00\x00" * 100, threading.Event())
	assert engine.lib.chromaprint_free.call_count == (0 if step == "new" else 1)
	assert engine.lib.chromaprint_dealloc.call_count == (1 if step == "fingerprint" else 0)
	assert native._CONTEXT_LOCK.acquire(blocking=False)
	native._CONTEXT_LOCK.release()


@pytest.mark.parametrize("pcm", [b"", b"\x00"])
def test_empty_and_truncated_decode(engine: native.Chromaprint, pcm: bytes) -> None:
	with pytest.raises(native.ChromaprintError, match="PCM"):
		engine.fingerprint(pcm, threading.Event())
	engine.lib.chromaprint_new.assert_not_called()


def test_cancel_during_feed_releases_native_resources(engine: native.Chromaprint) -> None:
	cancel = threading.Event()

	def feed(_context: int, _data: ctypes.Array[ctypes.c_int16], _count: int) -> int:
		cancel.set()
		return 1

	engine.lib.chromaprint_feed.side_effect = feed
	with pytest.raises(native.ChromaprintCancelledError):
		engine.fingerprint(b"\x00\x00" * 40000, cancel)
	engine.lib.chromaprint_feed.assert_called_once()
	engine.lib.chromaprint_free.assert_called_once()
	engine.lib.chromaprint_get_fingerprint.assert_not_called()


def test_short_audio_does_not_send_header_only_fingerprint(engine: native.Chromaprint) -> None:
	def empty(_context: int, output: object) -> int:
		ctypes.cast(output, ctypes.POINTER(ctypes.c_int))[0] = 0
		return 1

	engine.lib.chromaprint_get_raw_fingerprint_size.side_effect = empty
	with pytest.raises(native.ChromaprintError, match="too short"):
		engine.fingerprint(b"\x00\x00" * 100, threading.Event())
	engine.lib.chromaprint_get_fingerprint.assert_not_called()


def test_explicit_library_failure_does_not_silently_load_another(monkeypatch: pytest.MonkeyPatch) -> None:
	loader = Mock(side_effect=OSError("wrong architecture"))
	monkeypatch.setattr(native.ctypes, "CDLL", loader)
	with pytest.raises(native.ChromaprintError, match="architecture"):
		native.Chromaprint("/chosen/libchromaprint.so")
	loader.assert_called_once_with("/chosen/libchromaprint.so")


def test_discovery_checks_supplied_bundle_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
	filename = (
		"libchromaprint.dll"
		if native.sys.platform == "win32"
		else ("libchromaprint.1.dylib" if native.sys.platform == "darwin" else "libchromaprint.so.1")
	)
	(tmp_path / filename).touch()
	loader = Mock(return_value=Mock())
	monkeypatch.setattr(native.ctypes, "CDLL", loader)
	monkeypatch.setattr(native.ctypes.util, "find_library", lambda _name: None)
	if native.sys.platform == "win32":
		monkeypatch.setattr(native.os, "add_dll_directory", lambda _path: nullcontext())
	native.Chromaprint(directories=[tmp_path])
	loader.assert_called_once_with(str(tmp_path / filename))


@pytest.fixture
def real_engine() -> native.Chromaprint:
	try:
		return native.Chromaprint(os.environ.get("TAUON_TEST_CHROMAPRINT_LIBRARY", ""))
	except native.ChromaprintError as error:
		pytest.skip(str(error))


@pytest.mark.parametrize(("codec", "extension"), [("flac", "flac"), ("aac", "m4a"), ("libopus", "opus")])
def test_real_ffmpeg_and_chromaprint(
	real_engine: native.Chromaprint, tmp_path: Path, codec: str, extension: str, monkeypatch: pytest.MonkeyPatch
) -> None:
	ffmpeg = shutil.which("ffmpeg")
	if not ffmpeg:
		pytest.skip("FFmpeg is required")
	path = tmp_path / f"音楽 with spaces.{extension}"
	subprocess.run(
		[
			ffmpeg,
			"-v",
			"error",
			"-f",
			"lavfi",
			"-i",
			"sine=frequency=523:duration=8:sample_rate=48000",
			"-ac",
			"2",
			"-c:a",
			codec,
			str(path),
		],
		check=True,
		capture_output=True,
	)
	before = path.read_bytes()
	monkeypatch.setattr("tauon.t_modules.t_musicbrainz_lookup.Chromaprint", Mock(return_value=real_engine))
	client = MusicBrainzLookup("test-key", "", "test", threading.Event(), Mock(), ffmpeg=ffmpeg)
	try:
		encoded = client.fingerprint(path)
	finally:
		client.http.close()
	raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
	assert raw[0] == 1  # AcoustID default algorithm.
	assert int.from_bytes(raw[1:4], "big") > 0
	assert path.read_bytes() == before


def test_real_decode_limits_long_tracks_to_120_seconds(
	real_engine: native.Chromaprint, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	ffmpeg = shutil.which("ffmpeg")
	if not ffmpeg:
		pytest.skip("FFmpeg is required")
	path = tmp_path / "long.flac"
	subprocess.run(
		[ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=duration=122", "-c:a", "flac", str(path)],
		check=True,
		capture_output=True,
	)
	monkeypatch.setattr("tauon.t_modules.t_musicbrainz_lookup.Chromaprint", Mock(return_value=real_engine))
	fingerprint = Mock(wraps=real_engine.fingerprint)
	monkeypatch.setattr(real_engine, "fingerprint", fingerprint)
	client = MusicBrainzLookup("test-key", "", "test", threading.Event(), Mock(), ffmpeg=ffmpeg)
	try:
		assert client.fingerprint(path)
	finally:
		client.http.close()
	assert len(fingerprint.call_args.args[0]) == 120 * 11025 * 2
