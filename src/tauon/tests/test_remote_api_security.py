# Copyright © 2026, Tauon contributors
"""Remote metadata paths must not be opened as local API audio sources."""

from __future__ import annotations

import io
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import wave
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
import requests

from tauon.t_modules import t_webserve

if TYPE_CHECKING:
	from http.server import BaseHTTPRequestHandler
	from pathlib import Path


@pytest.fixture(params=[False, True], ids=["remote-control", "limited-cast"])
def remote_api(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	url = "https://provider.example/audio"
	params = {"api_key": "provider-secret"}
	player = SimpleNamespace(
		master_library={}, get_url=Mock(return_value=(url, params)), playing_object=Mock(return_value=None)
	)
	cache = Mock(error=None)
	cache.get_local_instant.return_value = None
	cache.get_file.return_value = (2, None)
	tauon = SimpleNamespace(
		pctl=player,
		cachement=cache,
		remote_limited=request.param,
		chrome_mode=request.param,
		wake=Mock(),
		get_ffmpeg=Mock(return_value="ffmpeg"),
	)
	server = Mock()
	monkeypatch.setattr(t_webserve, "ThreadedHTTPServer", server)
	monkeypatch.setattr(t_webserve, "RemoteAPIZeroconfPublisher", Mock())
	t_webserve.webserve2(player, Mock(), tauon)
	return SimpleNamespace(
		handler_class=server.call_args.args[1], player=player, tauon=tauon, cache=cache, url=url, params=params
	)


def request_audio(handler_class: type, path: str, headers: dict[str, str] | None = None) -> BaseHTTPRequestHandler:
	handler = object.__new__(handler_class)
	handler.path = path
	handler.headers = headers or {}
	handler.wfile = io.BytesIO()
	handler.send_response = Mock()
	handler.send_header = Mock()
	handler.end_headers = Mock()
	handler.send_error = Mock()
	handler.do_GET()
	return handler


def command_source(popen: Mock) -> str:
	"""The path the mocked ffmpeg was pointed at."""
	command = popen.call_args.args[0]
	return command[command.index("-i") + 1]


@pytest.mark.parametrize("provider", ["TAU", "JELY", "SUB", "PLEX", "TIDAL"])
@pytest.mark.parametrize("endpoint", ["/api1/file/1", "/api1/fileopus/1?download=1"])
def test_network_track_cannot_expose_host_file(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	provider: str,
	endpoint: str,
) -> None:
	secret = tmp_path / "private-settings.txt"
	secret.write_bytes(b"host secret")
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=True, is_cue=False, fullpath=str(secret), file_ext=provider
	)
	remote_api.player.get_url.return_value = (None, None)
	isfile = Mock(wraps=t_webserve.os.path.isfile)
	send_file = Mock()
	transcode = Mock()
	monkeypatch.setattr(t_webserve.os.path, "isfile", isfile)
	monkeypatch.setattr(t_webserve, "send_file", send_file)
	monkeypatch.setattr(remote_api.handler_class, "stream_opus_file", transcode)

	handler = request_audio(remote_api.handler_class, endpoint)

	handler.send_error.assert_called_once_with(502)
	assert b"host secret" not in handler.wfile.getvalue()
	isfile.assert_not_called()
	send_file.assert_not_called()
	transcode.assert_not_called()


@pytest.mark.parametrize("provider", ["TAU", "JELY", "SUB", "PLEX", "TIDAL"])
def test_network_audio_is_proxied_with_ranges_and_no_credentials(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	provider: str,
) -> None:
	secret = tmp_path / "private-settings.txt"
	secret.write_bytes(b"host secret")
	track = SimpleNamespace(is_network=True, is_cue=False, fullpath=str(secret), file_ext=provider, container="FLAC")
	remote_api.player.master_library[1] = track
	if provider == "TIDAL":
		remote_api.player.get_url.return_value = ([remote_api.url], None)
	response = Mock(status_code=206)
	response.headers = {
		"Content-Type": "audio/flac",
		"Content-Length": "5",
		"Content-Range": "bytes 4-8/20",
		"Accept-Ranges": "bytes",
		"Location": "https://provider.example/audio?api_key=provider-secret",
		"Set-Cookie": "provider-secret",
		"Authorization": "provider-secret",
	}
	response.raw.stream.return_value = iter((b"audio",))
	response.__enter__ = Mock(return_value=response)
	response.__exit__ = Mock(return_value=False)
	get = Mock(return_value=response)
	monkeypatch.setattr(t_webserve.requests, "get", get)

	handler = request_audio(
		remote_api.handler_class, "/api1/file/1", {"Range": "bytes=4-8", "Authorization": "client-secret"}
	)

	handler.send_response.assert_called_once_with(206)
	assert handler.wfile.getvalue() == b"audio"
	handler.send_header.assert_any_call("Content-Range", "bytes 4-8/20")
	get.assert_called_once_with(
		remote_api.url,
		params=None if provider == "TIDAL" else remote_api.params,
		headers={"Accept-Encoding": "identity", "Range": "bytes=4-8"},
		stream=True,
		timeout=(5, 30),
	)
	assert all(
		call.args[0] not in ("Location", "Set-Cookie", "Authorization") for call in handler.send_header.call_args_list
	)
	response.__exit__.assert_called_once()
	remote_api.player.playing_object.assert_not_called()


def test_network_audio_uses_complete_cache_with_ranges(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	path = tmp_path / "cached-audio"
	path.write_bytes(b"fLaC0123456789")
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=True, is_cue=False, fullpath="/private/settings", file_ext="JELY"
	)
	remote_api.cache.get_local_instant.return_value = str(path)
	monkeypatch.setattr(t_webserve, "cached_audio_mime_type", Mock(return_value="audio/flac"))

	handler = request_audio(remote_api.handler_class, "/api1/file/1", {"Range": "bytes=4-7"})

	handler.send_response.assert_called_once_with(206)
	assert handler.wfile.getvalue() == b"0123"
	remote_api.player.get_url.assert_not_called()


def test_multipart_network_audio_proxies_remuxed_cache(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	path = tmp_path / "remuxed-audio"
	path.write_bytes(b"fLaC0123456789")
	track = SimpleNamespace(is_network=True, is_cue=False, fullpath="/private/settings", file_ext="TIDAL")
	remote_api.player.master_library[1] = track
	remote_api.player.get_url.return_value = (["https://provider.example/init", "https://provider.example/part"], None)
	remote_api.cache.get_file.return_value = (0, str(path))
	monkeypatch.setattr(t_webserve, "cached_audio_mime_type", Mock(return_value="audio/flac"))

	handler = request_audio(remote_api.handler_class, "/api1/file/1", {"Range": "bytes=4-7"})

	handler.send_response.assert_called_once_with(206)
	assert handler.wfile.getvalue() == b"0123"
	remote_api.cache.get_file.assert_called_once_with(track)
	remote_api.player.playing_object.assert_not_called()


def test_network_opus_response_contains_encoded_audio(remote_api: SimpleNamespace, tmp_path: Path) -> None:
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("FFmpeg unavailable")
	path = tmp_path / "cached-audio.wav"
	with wave.open(str(path), "wb") as audio:
		audio.setnchannels(1)
		audio.setsampwidth(2)
		audio.setframerate(8000)
		audio.writeframes(b"\x00\x00" * 800)
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=True,
		is_cue=False,
		fullpath="/private/settings",
		file_ext="TAU",
		start_time=0,
		length=0.1,
	)
	remote_api.cache.get_local_instant.return_value = str(path)
	remote_api.tauon.get_ffmpeg.return_value = ffmpeg

	handler = request_audio(remote_api.handler_class, "/api1/fileopus/1")

	handler.send_response.assert_called_once_with(200)
	assert handler.wfile.getvalue().startswith(b"OggS")
	assert b"OpusHead" in handler.wfile.getvalue()


def test_network_opus_uses_complete_cached_audio(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	secret = tmp_path / "private-settings.txt"
	secret.write_bytes(b"host secret")
	path = tmp_path / "cached-audio"
	path.write_bytes(b"fLaC0123456789")
	track = SimpleNamespace(is_network=True, is_cue=False, fullpath=str(secret), file_ext="TAU", start_time=0, length=1)
	remote_api.player.master_library[1] = track
	remote_api.cache.get_local_instant.return_value = str(path)
	encoder = Mock(stdout=io.BytesIO(b"OggS encoded audio"))
	encoder.poll.return_value = 0
	popen = Mock(return_value=encoder)
	monkeypatch.setattr(t_webserve.subprocess, "Popen", popen)
	get = Mock()
	monkeypatch.setattr(t_webserve.requests, "get", get)

	handler = request_audio(remote_api.handler_class, "/api1/fileopus/1")

	handler.send_response.assert_called_once_with(200)
	handler.send_header.assert_any_call("Content-type", "audio/ogg")
	assert handler.wfile.getvalue() == b"OggS encoded audio"
	command = popen.call_args.args[0]
	assert command[command.index("-i") + 1] == str(path)
	assert str(secret) not in command
	# Nothing to fetch, so nothing is asked of the provider or the cache's
	# downloader.
	get.assert_not_called()
	remote_api.cache.get_file.assert_not_called()
	remote_api.player.playing_object.assert_not_called()


def test_network_opus_stages_its_own_download(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""A download fetches its own copy rather than queueing behind the player.

	The playback cache holds one track at a time, so routing API downloads
	through it made every request after the first wait out the deadline for a
	file nothing was fetching.
	"""
	secret = tmp_path / "private-settings.txt"
	secret.write_bytes(b"host secret")
	track = SimpleNamespace(is_network=True, is_cue=False, fullpath=str(secret), file_ext="SUB", start_time=0, length=1)
	remote_api.player.master_library[1] = track
	response = Mock(status_code=200)
	response.headers = {"Content-Type": "audio/flac"}
	response.raw.stream.return_value = iter((b"fLaC", b"0123456789"))
	response.__enter__ = Mock(return_value=response)
	response.__exit__ = Mock(return_value=False)
	get = Mock(return_value=response)
	monkeypatch.setattr(t_webserve.requests, "get", get)
	encoder = Mock(stdout=io.BytesIO(b"OggS encoded audio"))
	encoder.poll.return_value = 0
	popen = Mock(return_value=encoder)
	monkeypatch.setattr(t_webserve.subprocess, "Popen", popen)

	handler = request_audio(remote_api.handler_class, "/api1/fileopus/1")

	handler.send_response.assert_called_once_with(200)
	assert handler.wfile.getvalue() == b"OggS encoded audio"
	get.assert_called_once_with(
		remote_api.url,
		params=remote_api.params,
		headers={"Accept-Encoding": "identity"},
		stream=True,
		timeout=(5, 30),
	)
	staged = command_source(popen)
	assert staged != str(secret)
	assert str(secret) not in popen.call_args.args[0]
	# What ffmpeg read held the provider's bytes, and it is gone afterwards.
	assert os.path.basename(staged).startswith("tauon-remote-")
	assert not os.path.exists(staged)
	remote_api.cache.get_file.assert_not_called()
	remote_api.player.playing_object.assert_not_called()


def test_network_opus_staged_download_is_really_transcoded(
	remote_api: SimpleNamespace,
	tmp_path: Path,
) -> None:
	"""End to end: a provider over HTTP, a staged copy, real ffmpeg, real Opus."""
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("FFmpeg unavailable")
	audio = tmp_path / "audio.wav"
	with wave.open(str(audio), "wb") as handle:
		handle.setnchannels(1)
		handle.setsampwidth(2)
		handle.setframerate(8000)
		handle.writeframes(b"\x00\x00" * 8000)

	class Handler(SimpleHTTPRequestHandler):
		def __init__(self, *args: object, **kwargs: object) -> None:
			super().__init__(*args, directory=str(tmp_path), **kwargs)

		def log_message(self, format: str, *args: object) -> None:  # noqa: A002
			pass

	server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
	thread = threading.Thread(target=server.serve_forever, daemon=True)
	thread.start()
	try:
		remote_api.player.master_library[1] = SimpleNamespace(
			is_network=True,
			is_cue=False,
			fullpath="/private/settings",
			file_ext="SUB",
			start_time=0,
			length=1,
		)
		remote_api.player.get_url.return_value = (
			f"http://127.0.0.1:{server.server_port}/{audio.name}",
			None,
		)
		remote_api.tauon.get_ffmpeg.return_value = ffmpeg

		handler = request_audio(remote_api.handler_class, "/api1/fileopus/1?bitrate=128")
	finally:
		server.shutdown()
		server.server_close()

	handler.send_response.assert_called_once_with(200)
	assert handler.wfile.getvalue().startswith(b"OggS")
	assert b"OpusHead" in handler.wfile.getvalue()
	# Nothing of the staging is left behind.
	assert not [name for name in os.listdir(tempfile.gettempdir()) if name.startswith("tauon-remote-")]


def test_multipart_network_opus_still_uses_the_cache(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""Only the cache can remux a multipart stream, so that route stays."""
	path = tmp_path / "remuxed-audio"
	path.write_bytes(b"fLaC0123456789")
	track = SimpleNamespace(is_network=True, is_cue=False, fullpath="/private/settings", file_ext="TIDAL")
	remote_api.player.master_library[1] = track
	remote_api.player.get_url.return_value = (["https://provider.example/init", "https://provider.example/part"], None)
	remote_api.cache.get_file.return_value = (0, str(path))
	transcode = Mock()
	monkeypatch.setattr(remote_api.handler_class, "stream_transcoded_file", transcode)

	request_audio(remote_api.handler_class, "/api1/fileopus/1")

	remote_api.cache.get_file.assert_called_once_with(track)
	transcode.assert_called_once_with(track, str(path), bitrate=None)


@pytest.mark.parametrize("failure", ["connection", "http-error", "empty", "no-url"])
def test_network_opus_download_failure_never_uses_metadata_path(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	failure: str,
) -> None:
	secret = tmp_path / "private-settings.txt"
	secret.write_bytes(b"host secret")
	track = SimpleNamespace(is_network=True, is_cue=False, fullpath=str(secret), file_ext="SUB", start_time=0, length=1)
	remote_api.player.master_library[1] = track
	if failure == "no-url":
		remote_api.player.get_url.return_value = (None, None)
		get = Mock()
	else:
		response = Mock(status_code=500 if failure == "http-error" else 200)
		response.headers = {}
		response.raw.stream.return_value = iter(() if failure == "empty" else (b"audio",))
		response.__enter__ = Mock(return_value=response)
		response.__exit__ = Mock(return_value=False)
		get = Mock(
			side_effect=requests.ConnectionError("offline") if failure == "connection" else None,
			return_value=response,
		)
	monkeypatch.setattr(t_webserve.requests, "get", get)
	isfile = Mock(wraps=t_webserve.os.path.isfile)
	monkeypatch.setattr(t_webserve.os.path, "isfile", isfile)
	transcode = Mock()
	monkeypatch.setattr(remote_api.handler_class, "stream_opus_file", transcode)

	handler = request_audio(remote_api.handler_class, "/api1/fileopus/1")

	handler.send_error.assert_called_once_with(502)
	assert b"host secret" not in handler.wfile.getvalue()
	transcode.assert_not_called()
	isfile.assert_not_called()
	remote_api.cache.get_file.assert_not_called()
def test_provider_connection_failure_does_not_fall_back_to_host_path(
	remote_api: SimpleNamespace,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=True, is_cue=False, fullpath="/private/settings", file_ext="TAU"
	)
	monkeypatch.setattr(t_webserve.requests, "get", Mock(side_effect=requests.ConnectionError("offline")))
	send_file = Mock()
	monkeypatch.setattr(t_webserve, "send_file", send_file)

	handler = request_audio(remote_api.handler_class, "/api1/file/1")

	handler.send_error.assert_called_once_with(502)
	send_file.assert_not_called()


def test_local_audio_download_preserves_ranges(remote_api: SimpleNamespace, tmp_path: Path) -> None:
	audio = tmp_path / "audio.flac"
	audio.write_bytes(b"fLaC0123456789")
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=False,
		is_cue=False,
		fullpath=str(audio),
		file_ext="FLAC",
	)

	handler = request_audio(remote_api.handler_class, "/api1/file/1", {"Range": "bytes=4-7"})

	handler.send_response.assert_called_once_with(206)
	handler.send_header.assert_any_call("Content-Type", "audio/flac")
	assert handler.wfile.getvalue() == b"0123"


@pytest.mark.parametrize("is_cue", [False, True])
def test_local_audio_can_still_be_transcoded(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	is_cue: bool,
) -> None:
	audio = tmp_path / "audio.flac"
	audio.write_bytes(b"fLaC0123456789")
	track = SimpleNamespace(is_network=False, is_cue=is_cue, fullpath=str(audio), file_ext="FLAC")
	remote_api.player.master_library[1] = track
	transcode = Mock()
	monkeypatch.setattr(remote_api.handler_class, "stream_opus_file", transcode)

	request_audio(remote_api.handler_class, "/api1/fileopus/1")

	transcode.assert_called_once_with(track, bitrate=None)


@pytest.mark.parametrize(
	("query", "expected"),
	[
		("", "84k"),
		("?bitrate=192", "192k"),
		("?bitrate=64", "64k"),
		# Anything that is not a plain number leaves the default in place, so a
		# client that predates the parameter — or garbles it — still gets audio.
		("?bitrate=", "84k"),
		("?bitrate=abc", "84k"),
		("?bitrate=-5", "84k"),
		("?bitrate=192k", "84k"),
		("?bitrate=192;rm -rf /", "84k"),
		("?download=1", "84k"),
		# Out of range values are clamped rather than honoured.
		("?bitrate=0", "32k"),
		("?bitrate=99999", "256k"),
	],
)
def test_local_opus_bitrate_follows_request(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	query: str,
	expected: str,
) -> None:
	audio = tmp_path / "audio.flac"
	audio.write_bytes(b"fLaC0123456789")
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=False, is_cue=False, fullpath=str(audio), file_ext="FLAC", start_time=0, length=1
	)
	encoder = Mock(stdout=io.BytesIO(b"OggS encoded audio"))
	encoder.poll.return_value = 0
	popen = Mock(return_value=encoder)
	monkeypatch.setattr(t_webserve.subprocess, "Popen", popen)

	handler = request_audio(remote_api.handler_class, f"/api1/fileopus/1{query}")

	handler.send_response.assert_called_once_with(200)
	command = popen.call_args.args[0]
	assert command[command.index("-b:a") + 1] == expected
	assert not any(";" in str(argument) for argument in command)


@pytest.mark.parametrize(
	("raw", "expected"),
	[
		(None, None),
		("", None),
		("abc", None),
		("128.5", None),
		(" 128", None),
		("128", 128),
		("0", t_webserve.OPUS_MIN_BITRATE_KBPS),
		("1000", t_webserve.OPUS_MAX_BITRATE_KBPS),
	],
)
def test_parse_opus_bitrate(raw: str | None, expected: int | None) -> None:
	assert t_webserve.parse_opus_bitrate(raw) == expected


@pytest.mark.parametrize("start_time", [0, 0.5, 1])
@pytest.mark.parametrize("endpoint", ["/api1/file/1", "/api1/fileopus/1"])
def test_cue_transcode_extracts_only_selected_track(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	start_time: float,
	endpoint: str,
) -> None:
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("FFmpeg unavailable")
	path = tmp_path / "album.wav"
	segments = [struct.pack("<h", level) * 4000 for level in (1000, 2000, 3000)]
	with wave.open(str(path), "wb") as audio:
		audio.setnchannels(1)
		audio.setsampwidth(2)
		audio.setframerate(8000)
		audio.writeframes(b"".join(segments))
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=False,
		is_cue=True,
		fullpath=str(path),
		file_ext="WAV",
		start_time=start_time,
		length=0.5,
	)
	remote_api.tauon.get_ffmpeg.return_value = ffmpeg

	handler = request_audio(remote_api.handler_class, endpoint)

	handler.send_response.assert_called_once_with(200)
	encoded = handler.wfile.getvalue()
	decoded = subprocess.run(
		[ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ar", "8000", "pipe:1"],
		input=encoded,
		capture_output=True,
		check=True,
	).stdout
	assert len(decoded) == 8000
	if endpoint == "/api1/file/1":
		handler.send_header.assert_any_call("Content-type", "audio/flac")
		handler.send_header.assert_any_call("Content-Disposition", 'attachment; filename="track.flac"')
		assert encoded.startswith(b"fLaC")
		assert decoded == segments[int(start_time * 2)]
	else:
		handler.send_header.assert_any_call("Content-type", "audio/ogg")
		assert encoded.startswith(b"OggS")
		assert b"OpusHead" in encoded


@pytest.mark.parametrize("length", [0, -1])
@pytest.mark.parametrize("endpoint", ["/api1/file/1", "/api1/fileopus/1"])
def test_cue_without_duration_cannot_download_whole_album(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	length: float,
	endpoint: str,
) -> None:
	path = tmp_path / "album.flac"
	path.write_bytes(b"fLaC album audio")
	remote_api.player.master_library[1] = SimpleNamespace(
		is_network=False,
		is_cue=True,
		fullpath=str(path),
		file_ext="FLAC",
		start_time=0,
		length=length,
	)

	handler = request_audio(remote_api.handler_class, endpoint)

	handler.send_error.assert_called_once_with(422)
	assert handler.wfile.getvalue() == b""
	remote_api.tauon.get_ffmpeg.assert_not_called()


def test_network_cue_download_uses_cache_and_transcodes(
	remote_api: SimpleNamespace,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	path = tmp_path / "cached-album"
	path.write_bytes(b"fLaC album audio")
	track = SimpleNamespace(is_network=True, is_cue=True, fullpath="/private/settings", file_ext="TAU")
	remote_api.player.master_library[1] = track
	remote_api.cache.get_local_instant.return_value = str(path)
	transcode = Mock()
	monkeypatch.setattr(remote_api.handler_class, "stream_transcoded_file", transcode)

	request_audio(remote_api.handler_class, "/api1/file/1")

	transcode.assert_called_once_with(track, str(path), lossless=True)


@pytest.mark.parametrize(("length", "downloadable"), [(0.5, True), (0, False)])
def test_cue_download_metadata_reflects_track_duration(
	remote_api: SimpleNamespace,
	length: float,
	downloadable: bool,
) -> None:
	track = SimpleNamespace(
		title="Cue track",
		artist="Artist",
		album="Album",
		album_artist="Artist",
		length=length,
		index=1,
		fullpath="/music/album.flac",
		lyrics="",
		track_number="1",
		is_cue=True,
	)
	handler = object.__new__(remote_api.handler_class)

	assert handler.get_track(0, track=track)["can_download"] is downloadable
