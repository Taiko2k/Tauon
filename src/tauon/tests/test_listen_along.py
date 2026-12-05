# Copyright © 2026, Tauon contributors
# ruff: noqa: ANN001
"""Listen Along serves artwork and seekable audio from every remote provider."""

from __future__ import annotations

import io
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
import requests
from urllib3.exceptions import ProtocolError

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

from tauon.t_modules import t_webserve
from tauon.t_modules.t_jellyfin import Jellyfin
from tauon.t_modules.t_main import PlayerCtl

if TYPE_CHECKING:
	from pathlib import Path

PROVIDERS = ("JELY", "SUB", "PLEX", "TIDAL", "TAU")
FLAC_STREAM_INFO = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
FLAC_HEADER = b"fLaC\x80\x00\x00\x22\x10\x00\x10\x00" + bytes(6) + FLAC_STREAM_INFO.to_bytes(8, "big") + bytes(16)


@pytest.fixture(params=PROVIDERS)
def listen_along(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	track = SimpleNamespace(
		index=1,
		title="Song",
		artist="Artist",
		length=180,
		is_network=True,
		file_ext=request.param,
		container="FLAC",
		fullpath="",
		url_key="song",
		art_url_key="cover",
	)
	url = "https://provider.example/audio"
	params = {"api_key": "secret"}
	provider = Mock()
	provider.resolve_stream.return_value = {
		"JELY": (url, params),
		"SUB": (url, params),
		"PLEX": url,
		"TIDAL": [url],
		"TAU": url,
	}[request.param]
	player = object.__new__(PlayerCtl)
	player.playing_object = Mock(return_value=track)
	player.playing_state = 1
	player.playing_time = 20
	cache = Mock(error=None)
	cache.get_local_instant.return_value = None
	tauon = SimpleNamespace(
		pctl=player,
		cachement=cache,
		listen_alongers={},
		synced_to_static_lyrics=Mock(),
		jellyfin=provider,
		subsonic=provider,
		plex=provider,
		tidal=provider,
		tau=provider,
	)
	player.tauon = tauon
	tauon.synced_to_static_lyrics.get.return_value = "Line <one>\nLine two"
	art = Mock()
	art.get_base64.return_value = b"Y292ZXI="
	server = Mock()
	monkeypatch.setattr(t_webserve, "ThreadedHTTPServer", server)
	t_webserve.webserve(
		player,
		SimpleNamespace(enable_web=True, metadata_page_port=0),
		SimpleNamespace(),
		art,
		"",
		None,
		tauon,
	)
	return SimpleNamespace(
		track=track,
		player=player,
		tauon=tauon,
		cache=cache,
		art=art,
		provider=provider,
		handler_class=server.call_args.args[1],
		url=url,
		params=params if request.param in ("JELY", "SUB") else None,
	)


def make_handler(context: SimpleNamespace, route: str, range_header: str | None = None) -> object:
	handler = object.__new__(context.handler_class)
	handler.path = route
	handler.headers = {"Range": range_header} if range_header else {}
	handler.client_address = ("127.0.0.1", 1000)
	handler.wfile = io.BytesIO()
	handler.send_response = Mock()
	handler.send_header = Mock()
	handler.end_headers = Mock()
	handler.send_error = Mock()
	return handler


def audio_request(context: SimpleNamespace, range_header: str | None = None) -> object:
	handler = make_handler(context, "", range_header)
	handler.path = "/llapi/audiofile/" + handler.get_track_id(context.track)
	return handler


def upstream_response(monkeypatch: pytest.MonkeyPatch, status: int = 206, data: bytes = b"audio") -> tuple[Mock, Mock]:
	response = Mock(status_code=status)
	response.headers = {
		"Content-Type": "audio/flac",
		"Content-Length": str(len(data)),
		"Content-Range": "bytes 4-8/20",
		"Accept-Ranges": "bytes",
		"Location": "https://provider.example/secret",
		"Set-Cookie": "secret",
	}
	response.raw.stream.return_value = iter((data,))
	response.__enter__ = Mock(return_value=response)
	response.__exit__ = Mock(return_value=False)
	get = Mock(return_value=response)
	monkeypatch.setattr(t_webserve.requests, "get", get)
	return response, get


def test_remote_audio_proxies_seek_and_keeps_credentials_on_host(listen_along, monkeypatch: pytest.MonkeyPatch) -> None:
	response, get = upstream_response(monkeypatch)
	handler = audio_request(listen_along, "bytes=4-8")
	handler.do_GET()
	handler.send_response.assert_called_once_with(206)
	handler.send_header.assert_any_call("Content-Type", "audio/flac")
	handler.send_header.assert_any_call("Content-Range", "bytes 4-8/20")
	assert handler.wfile.getvalue() == b"audio"
	get.assert_called_once_with(
		listen_along.url,
		params=listen_along.params,
		headers={"Accept-Encoding": "identity", "Range": "bytes=4-8"},
		stream=True,
		timeout=(5, 30),
	)
	assert all(call.args[0] not in ("Location", "Set-Cookie") for call in handler.send_header.call_args_list)
	response.__exit__.assert_called_once()
	listen_along.cache.get_file.assert_not_called()


def test_remote_artwork_and_lyrics(listen_along) -> None:
	handler = make_handler(listen_along, "")
	handler.path = "/llapi/picture/" + handler.get_track_id(listen_along.track)
	handler.do_GET()
	handler.send_response.assert_called_once_with(200)
	listen_along.art.get_base64.assert_called_once_with(listen_along.track, (300, 300))
	assert b'"image_data": "Y292ZXI="' in handler.wfile.getvalue()
	assert b"Line &lt;one&gt;<br>Line two" in handler.wfile.getvalue()


@pytest.mark.parametrize("route", ["audiofile", "picture"])
def test_stale_track_id_is_rejected(listen_along, route: str) -> None:
	handler = make_handler(listen_along, f"/llapi/{route}/stale")
	handler.do_GET()
	handler.send_response.assert_called_once_with(403)
	listen_along.provider.resolve_stream.assert_not_called()
	listen_along.art.get_base64.assert_not_called()


def test_complete_cache_is_seekable_and_needs_no_provider(listen_along, tmp_path: Path) -> None:
	path = tmp_path / "extensionless-cache"
	# A FLAC stream header sufficient for Mutagen to identify its MIME type.
	path.write_bytes(FLAC_HEADER)
	listen_along.track.container = "MP4"
	listen_along.cache.get_local_instant.return_value = str(path)
	handler = audio_request(listen_along, "bytes=0-3")
	handler.do_GET()
	handler.send_response.assert_called_once_with(206)
	handler.send_header.assert_any_call("Content-Type", "audio/flac")
	assert handler.wfile.getvalue() == b"fLaC"
	listen_along.provider.resolve_stream.assert_not_called()


def test_provider_failure_returns_gateway_error(listen_along, monkeypatch: pytest.MonkeyPatch) -> None:
	get = Mock(side_effect=requests.ConnectionError("unavailable"))
	monkeypatch.setattr(t_webserve.requests, "get", get)
	handler = audio_request(listen_along)
	handler.do_GET()
	handler.send_error.assert_called_once_with(502)
	handler.send_response.assert_not_called()


@pytest.mark.parametrize("status", [200, 416, 404, 401, 500])
def test_upstream_status_is_handled(listen_along, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
	upstream_response(monkeypatch, status)
	handler = audio_request(listen_along)
	handler.do_GET()
	if status in (200, 416):
		handler.send_response.assert_called_once_with(status)
	else:
		handler.send_error.assert_called_once_with(404 if status == 404 else 502)


def test_stream_failure_does_not_send_a_second_response(listen_along, monkeypatch: pytest.MonkeyPatch) -> None:
	response, get_request = upstream_response(monkeypatch)
	response.raw.stream.side_effect = ProtocolError("interrupted")
	handler = audio_request(listen_along)
	handler.do_GET()
	handler.send_response.assert_called_once_with(206)
	handler.send_error.assert_not_called()
	assert handler.close_connection
	response.__exit__.assert_called_once()
	get_request.assert_called_once()


def test_range_error_body_cannot_expose_credentials(listen_along, monkeypatch: pytest.MonkeyPatch) -> None:
	response, get_request = upstream_response(monkeypatch, 416, b"Request failed: api_key=secret")
	response.headers["Content-Range"] = "bytes */20"
	handler = audio_request(listen_along, "bytes=20-")
	handler.do_GET()
	handler.send_response.assert_called_once_with(416)
	handler.send_header.assert_any_call("Content-Range", "bytes */20")
	handler.send_header.assert_any_call("Content-Length", "0")
	assert handler.wfile.getvalue() == b""
	response.raw.stream.assert_not_called()
	response.__exit__.assert_called_once()
	get_request.assert_called_once()


def test_track_change_during_resolution_is_rejected(listen_along) -> None:
	listen_along.player.playing_object.side_effect = [listen_along.track, None]
	handler = audio_request(listen_along)
	handler.do_GET()
	handler.send_error.assert_called_once_with(403)


def test_local_audio_still_serves_ranges(listen_along, tmp_path: Path) -> None:
	path = tmp_path / "local.mp3"
	path.write_bytes(b"0123456789")
	listen_along.track.is_network = False
	listen_along.track.file_ext = "MP3"
	listen_along.track.fullpath = str(path)
	handler = audio_request(listen_along, "bytes=3-5")
	handler.do_GET()
	handler.send_response.assert_called_once_with(206)
	assert handler.wfile.getvalue() == b"345"
	listen_along.provider.resolve_stream.assert_not_called()


@pytest.mark.parametrize("listen_along", ["TIDAL"], indirect=True)
def test_multipart_tidal_waits_for_complete_remux(
	listen_along, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	path = tmp_path / "remuxed"
	path.write_bytes(FLAC_HEADER)
	listen_along.provider.resolve_stream.return_value = [
		"https://provider.example/init",
		"https://provider.example/part",
	]
	listen_along.cache.get_file.return_value = (1, str(path))
	listen_along.cache.get_local_instant.side_effect = [None, None, str(path)]
	monkeypatch.setattr(t_webserve.time, "sleep", Mock())
	handler = audio_request(listen_along, "bytes=0-3")
	handler.do_GET()
	handler.send_response.assert_called_once_with(206)
	assert handler.wfile.getvalue() == b"fLaC"
	listen_along.cache.get_file.assert_called_once_with(listen_along.track)


@pytest.mark.parametrize("listen_along", ["TIDAL"], indirect=True)
@pytest.mark.parametrize("failure", ["download", "timeout", "track_change"])
def test_multipart_failure_is_bounded(listen_along, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
	listen_along.provider.resolve_stream.return_value = [
		"https://provider.example/init",
		"https://provider.example/part",
	]
	listen_along.cache.get_file.return_value = (1, "/partial")
	if failure == "download":
		listen_along.cache.error = listen_along.track
	elif failure == "timeout":
		monkeypatch.setattr(t_webserve.time, "monotonic", Mock(side_effect=[0, 121]))
	else:
		listen_along.player.playing_object.side_effect = [listen_along.track, listen_along.track, None]
	handler = audio_request(listen_along)
	handler.do_GET()
	handler.send_error.assert_called_once_with({"download": 502, "timeout": 503, "track_change": 403}[failure])
	handler.send_response.assert_not_called()


def test_jellyfin_stream_url_includes_authentication() -> None:
	jellyfin = object.__new__(Jellyfin)
	jellyfin.connected = True
	jellyfin.accessToken = "secret"
	jellyfin.userId = "user"
	jellyfin.prefs = SimpleNamespace(jelly_server_url="https://jellyfin.example/")
	jellyfin.session_thread_active = True
	url, params = jellyfin.resolve_stream("song")
	assert url == "https://jellyfin.example/Audio/song/stream"
	assert params == {"UserId": "user", "static": "true", "api_key": "secret"}
