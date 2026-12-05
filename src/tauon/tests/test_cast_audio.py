# Copyright © 2026, Tauon contributors
# ruff: noqa: ANN001, SLF001
"""Cast local audio with native AAC or a seekable lossless conversion."""

from __future__ import annotations

import builtins
import io
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from mutagen.flac import FLAC

from tauon.t_modules import t_cast_audio, t_webserve
from tauon.t_modules.t_cast_audio import CastAudioCache, native_cast_mime_type

if TYPE_CHECKING:
	from http.server import BaseHTTPRequestHandler

	from tauon.t_modules.t_chrome import Chrome


@pytest.fixture
def ffmpeg() -> Path:
	path = shutil.which("ffmpeg")
	if path is None:
		pytest.skip("FFmpeg unavailable")
	return Path(path)


def make_track(path: Path, index: int = 1) -> SimpleNamespace:
	return SimpleNamespace(
		index=index,
		fullpath=str(path),
		file_ext=path.suffix[1:].upper(),
		samplerate=44100,
		bit_depth=16,
		track_number="1",
		title="Test",
		artist="Artist",
		album="Album",
		album_artist="Artist",
		date="2026",
		length=0.25,
		start_time=0,
		is_cue=False,
	)


def generate_audio(ffmpeg: Path, path: Path, codec: str) -> None:
	subprocess.run(
		[
			str(ffmpeg),
			"-nostdin",
			"-v",
			"error",
			"-f",
			"lavfi",
			"-i",
			"sine=frequency=440:sample_rate=44100:duration=0.25",
			"-ac",
			"2",
			"-c:a",
			codec,
			str(path),
		],
		check=True,
		capture_output=True,
	)


def decoded_audio(ffmpeg: Path, path: Path) -> bytes:
	return subprocess.run(
		[
			str(ffmpeg),
			"-nostdin",
			"-v",
			"error",
			"-i",
			str(path),
			"-f",
			"s32le",
			"-",
		],
		check=True,
		capture_output=True,
	).stdout


@pytest.mark.parametrize(
	("extension", "codec", "mime"),
	[
		("m4a", "aac", "audio/mp4"),
		("m4a", "alac", None),
		("aiff", "pcm_s16be", None),
		("wav", "pcm_s16le", "audio/wav"),
		("wav", "pcm_f32le", None),
	],
)
def test_codec_selection(ffmpeg: Path, tmp_path: Path, extension: str, codec: str, mime: str | None) -> None:
	path = tmp_path / f"input.{extension}"
	generate_audio(ffmpeg, path, codec)
	assert native_cast_mime_type(make_track(path)) == mime


@pytest.mark.parametrize(("extension", "codec"), [("aiff", "pcm_s16be"), ("m4a", "alac")])
def test_conversion_is_lossless_and_reused(ffmpeg: Path, tmp_path: Path, extension: str, codec: str) -> None:
	source = tmp_path / f"input.{extension}"
	generate_audio(ffmpeg, source, codec)
	track = make_track(source)
	track.start_time = 0.1
	cache = CastAudioCache()
	converted = cache.prepare(track, ffmpeg)
	info = FLAC(converted).info
	assert info.sample_rate == 44100
	assert info.bits_per_sample == 24
	assert decoded_audio(ffmpeg, source) == decoded_audio(ffmpeg, converted)
	assert cache.prepare(track, None) == converted
	assert cache.get(track.index) == converted
	assert source.read_bytes() != converted.read_bytes()


@pytest.mark.parametrize("extension", ["mp3", "ogg", "opus", "oga", "flac"])
def test_native_formats_need_no_ffmpeg(extension: str) -> None:
	track = make_track(Path(f"input.{extension}"))
	assert native_cast_mime_type(track) is not None


def test_high_resolution_flac_requires_conversion() -> None:
	track = make_track(Path("input.flac"))
	track.samplerate = 192000
	assert native_cast_mime_type(track) is None
	track.samplerate = 44100
	track.bit_depth = 32
	assert native_cast_mime_type(track) is None


def test_conversion_failure_does_not_publish_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	source = tmp_path / "input.aiff"
	source.write_bytes(b"audio")
	cache = CastAudioCache()

	def fail_conversion(command: list[str], **options: object) -> None:  # noqa: ARG001
		Path(command[-1]).write_bytes(b"partial")
		raise subprocess.CalledProcessError(1, command)

	monkeypatch.setattr(t_cast_audio.subprocess, "run", fail_conversion)
	with pytest.raises(subprocess.CalledProcessError):
		cache.prepare(make_track(source), Path("ffmpeg"))
	assert cache.get(1) is None
	assert cache.directory is not None
	assert not list(Path(cache.directory.name).iterdir())


def test_cache_is_bounded_and_invalidated_by_source_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	cache = CastAudioCache()

	def convert(command: list[str], **options: object) -> None:  # noqa: ARG001
		Path(command[-1]).write_bytes(Path(command[command.index("-i") + 1]).read_bytes())

	run = Mock(side_effect=convert)
	monkeypatch.setattr(t_cast_audio.subprocess, "run", run)
	for index in range(1, 5):
		source = tmp_path / f"{index}.aiff"
		source.write_bytes(b"original")
		cache.prepare(make_track(source, index), Path("ffmpeg"))
	assert len(cache.files) == 3
	assert cache.get(1) is None
	assert cache.directory is not None
	assert not (Path(cache.directory.name) / "1.flac").exists()
	source.write_bytes(b"updated audio")
	path = cache.prepare(make_track(source, 4), Path("ffmpeg"))
	assert path.read_bytes() == b"updated audio"
	assert run.call_count == 5


def make_chrome(track: SimpleNamespace, ffmpeg: Path | None) -> Chrome:
	chrome_module = pytest.importorskip("tauon.t_modules.t_chrome")
	tauon = SimpleNamespace(
		pctl=SimpleNamespace(get_track=Mock(return_value=track)),
		get_ffmpeg=Mock(return_value=ffmpeg),
		show_message=Mock(),
	)
	chrome = chrome_module.Chrome(tauon)
	chrome.cast = Mock()
	chrome.media_controller = Mock()
	chrome.ip = "192.168.1.2"
	return chrome


def test_chrome_loads_conversion_with_correct_mime_and_time(ffmpeg: Path, tmp_path: Path) -> None:
	source = tmp_path / "input.aiff"
	generate_audio(ffmpeg, source, "pcm_s16be")
	chrome = make_chrome(make_track(source), ffmpeg)
	assert chrome.start(1, enqueue=True, t=0.1)
	args, kwargs = chrome.media_controller.play_media.call_args
	assert args == ("http://192.168.1.2:7814/api1/cast/1", "audio/flac")
	assert kwargs["current_time"] == 0.1
	assert kwargs["enqueue"] is True
	assert kwargs["media_info"]["customData"] == {"id": "1"}
	cache = chrome.audio_cache
	converted = cache.get(1)
	assert converted is not None
	assert converted.is_file()
	chrome._release_connection()
	assert chrome.audio_cache.get(1) is None
	del cache
	assert not converted.exists()


def test_chrome_keeps_aac_native(ffmpeg: Path, tmp_path: Path) -> None:
	source = tmp_path / "input.m4a"
	generate_audio(ffmpeg, source, "aac")
	chrome = make_chrome(make_track(source), None)
	assert chrome.start(1)
	assert chrome.media_controller.play_media.call_args.args == (
		"http://192.168.1.2:7814/api1/file/1",
		"audio/mp4",
	)
	chrome.tauon.get_ffmpeg.assert_not_called()


def test_chrome_cue_keeps_album_audio_and_seek_offset(ffmpeg: Path, tmp_path: Path) -> None:
	source = tmp_path / "album.wav"
	generate_audio(ffmpeg, source, "pcm_s16le")
	track = make_track(source)
	track.is_cue = True
	track.start_time = 0.05
	track.length = 0.1
	chrome = make_chrome(track, ffmpeg)

	assert chrome.start(1, t=track.start_time)
	args, kwargs = chrome.media_controller.play_media.call_args
	assert args == ("http://192.168.1.2:7814/api1/cast/1", "audio/flac")
	assert kwargs["current_time"] == track.start_time
	converted = chrome.audio_cache.get(1)
	assert converted is not None
	assert decoded_audio(ffmpeg, converted) == decoded_audio(ffmpeg, source)


def test_missing_ffmpeg_reports_error_without_loading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(builtins, "_", lambda message: message, raising=False)
	source = tmp_path / "input.aiff"
	source.write_bytes(b"audio")
	chrome = make_chrome(make_track(source), None)
	assert not chrome.start(1)
	chrome.media_controller.play_media.assert_not_called()
	chrome.tauon.show_message.assert_called_once()


def test_external_url_is_preserved() -> None:
	chrome = make_chrome(make_track(Path("input.m4a")), None)
	assert chrome.start(1, url="http://localhost:1234/audio")
	assert chrome.media_controller.play_media.call_args.args == (
		"http://192.168.1.2:1234/audio",
		"audio/mp4",
	)
	chrome.tauon.get_ffmpeg.assert_not_called()


@pytest.fixture
def cast_handler(monkeypatch: pytest.MonkeyPatch) -> tuple[type, SimpleNamespace]:
	tauon = SimpleNamespace(
		remote_limited=True, chrome_mode=True, chrome=SimpleNamespace(audio_cache=CastAudioCache()), wake=Mock()
	)
	server = Mock()
	monkeypatch.setattr(t_webserve, "ThreadedHTTPServer", server)
	monkeypatch.setattr(t_webserve, "RemoteAPIZeroconfPublisher", Mock())
	t_webserve.webserve2(SimpleNamespace(), Mock(), tauon)
	return server.call_args.args[1], tauon


def request_file(handler_class: type, path: str, range_header: str | None = None) -> BaseHTTPRequestHandler:
	handler = object.__new__(handler_class)
	handler.path = path
	handler.headers = {"Range": range_header} if range_header else {}
	handler.wfile = io.BytesIO()
	handler.send_response = Mock()
	handler.send_header = Mock()
	handler.end_headers = Mock()
	handler.do_GET()
	return handler


def test_cast_endpoint_serves_ranges_in_limited_mode(cast_handler, tmp_path: Path) -> None:
	handler_class, tauon = cast_handler
	path = tmp_path / "cast.flac"
	path.write_bytes(b"fLaC0123456789")
	tauon.chrome.audio_cache.files[1] = (("source", 0, 0), path)
	handler = request_file(handler_class, "/api1/cast/1", "bytes=4-7")
	handler.send_response.assert_called_once_with(206)
	handler.send_header.assert_any_call("Content-Type", "audio/flac")
	handler.send_header.assert_any_call("Content-Range", "bytes 4-7/14")
	assert handler.wfile.getvalue() == b"0123"


@pytest.mark.parametrize("path", ["/api1/cast/1", "/api1/cast/invalid", "/api1/cast/../../etc/passwd"])
def test_cast_endpoint_rejects_unprepared_files(cast_handler, path: str) -> None:
	handler_class, tauon = cast_handler
	handler = request_file(handler_class, path)
	handler.send_response.assert_called_once_with(404)
	tauon.chrome_mode = False
	handler = request_file(handler_class, path)
	handler.send_response.assert_called_once_with(404)
