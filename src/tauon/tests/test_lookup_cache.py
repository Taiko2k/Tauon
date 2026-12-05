# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_musicbrainz_lookup, t_tagedit_ui
from tauon.t_modules.t_lookup_cache import CACHE_LIMIT, LookupCache, cache_key
from tauon.tests import test_musicbrainz_lookup as lookup_fixtures

client = lookup_fixtures.client
editor = lookup_fixtures.editor
make_audio = lookup_fixtures.make_audio
audio_files = lookup_fixtures.audio_files


@pytest.fixture
def cache() -> LookupCache:
	return LookupCache()


@pytest.fixture
def cached_client(
	client: t_musicbrainz_lookup.MusicBrainzLookup, cache: LookupCache, monkeypatch: pytest.MonkeyPatch
) -> t_musicbrainz_lookup.MusicBrainzLookup:
	client.cache = cache

	@contextmanager
	def slot(_service: str, _cancel: threading.Event) -> Iterator[None]:
		yield

	monkeypatch.setattr(t_musicbrainz_lookup, "request_slot", slot)
	return client


def test_capacity_is_300_per_cache_and_recent_hits_are_kept(cache: LookupCache) -> None:
	for index in range(CACHE_LIMIT):
		cache.put("fingerprint", str(index), f"fp-{index}")
		cache.put("request", str(index), {"id": index})
	assert cache.get("fingerprint", "0") == "fp-0"
	assert cache.get("request", "0") == {"id": 0}
	cache.put("fingerprint", "new", "fp-new")
	cache.put("request", "new", {"id": "new"})
	assert cache.get("fingerprint", "1") is None
	assert cache.get("request", "1") is None
	assert cache.get("fingerprint", "0") == "fp-0"
	assert cache.get("request", "0") == {"id": 0}
	assert {kind: len(values) for kind, values in cache.values.items()} == {"fingerprint": 300, "request": 300}


def test_cache_is_session_only_and_returns_independent_values(cache: LookupCache) -> None:
	original = {"tracks": [{"title": "Original"}]}
	cache.put("request", "album", original)
	original["tracks"][0]["title"] = "Changed input"
	response = cache.get("request", "album")
	response["tracks"][0]["title"] = "Edited result"
	assert cache.get("request", "album") == {"tracks": [{"title": "Original"}]}
	assert LookupCache().get("request", "album") is None


def test_cache_handles_concurrent_workers_and_keeps_limit(cache: LookupCache) -> None:
	def worker(index: int) -> None:
		cache.put("request", str(index), {"id": index})
		value = cache.get("request", str(index))
		assert value is None or value == {"id": index}

	with ThreadPoolExecutor(max_workers=4) as executor:
		list(executor.map(worker, range(340)))
	assert len(cache.values["request"]) == CACHE_LIMIT


@pytest.mark.parametrize("service", ["acoustid", "musicbrainz"])
def test_cached_requests_skip_network_and_rate_limit(
	cached_client: t_musicbrainz_lookup.MusicBrainzLookup, service: str, monkeypatch: pytest.MonkeyPatch
) -> None:
	response = {"status": "ok", "results": []} if service == "acoustid" else {"releases": []}
	method = cached_client.http.post if service == "acoustid" else cached_client.http.get
	method.return_value = SimpleNamespace(status_code=200, json=lambda: response)
	assert cached_client._request(service, "lookup", {"b": 2, "a": 1}) == response
	slot = Mock(side_effect=AssertionError("Cache hits must not consume rate-limit slots"))
	monkeypatch.setattr(t_musicbrainz_lookup, "request_slot", slot)
	assert cached_client._request(service, "lookup", {"a": 1, "b": 2}) == response
	method.assert_called_once()
	slot.assert_not_called()


def test_request_cache_distinguishes_page_parameters_and_application_keys(
	cached_client: t_musicbrainz_lookup.MusicBrainzLookup,
) -> None:
	cached_client.http.post.return_value = SimpleNamespace(
		status_code=200, json=lambda: {"status": "ok", "results": []}
	)
	for key in ("first-client", "second-client", "first-client"):
		cached_client.api_key = key
		assert cached_client._recordings(100, "fingerprint") == {}
	assert cached_client.http.post.call_count == 2
	cached_client.http.get.return_value = SimpleNamespace(status_code=200, json=dict)
	for offset in (0, 100, 0):
		assert cached_client._request("musicbrainz", "release", {"offset": offset}) == {}
	assert cached_client.http.get.call_count == 2
	assert all(
		"first-client" not in key and "second-client" not in key for key in cached_client.cache.values["request"]
	)


@pytest.mark.parametrize(
	("service", "status", "data"),
	[
		("acoustid", 400, {"status": "error"}),
		("acoustid", 200, {"status": "error"}),
		("musicbrainz", 200, {"error": "bad"}),
		("musicbrainz", 500, {}),
		("musicbrainz", 200, []),
	],
)
def test_failed_requests_are_not_cached(
	cached_client: t_musicbrainz_lookup.MusicBrainzLookup, service: str, status: int, data: dict | list
) -> None:
	method = cached_client.http.post if service == "acoustid" else cached_client.http.get
	method.return_value = SimpleNamespace(status_code=status, json=lambda: data)
	for _attempt in range(2):
		with suppress(t_musicbrainz_lookup.MusicBrainzLookupError):
			cached_client._request(service, "lookup", {})
	assert method.call_count == 2
	assert not any(cached_client.cache.values.values())


def test_cancelled_response_is_not_cached(cached_client: t_musicbrainz_lookup.MusicBrainzLookup) -> None:
	def response() -> dict:
		cached_client.cancel.set()
		return {"releases": []}

	cached_client.http.get.return_value = SimpleNamespace(status_code=200, json=response)
	with pytest.raises(t_musicbrainz_lookup.LookupCancelledError):
		cached_client._request("musicbrainz", "release", {})
	assert not any(cached_client.cache.values.values())


def test_fingerprint_cache_skips_decode_and_invalidates_changed_files(
	cached_client: t_musicbrainz_lookup.MusicBrainzLookup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	path = tmp_path / "audio.flac"
	path.write_bytes(b"original audio")
	process = Mock(returncode=0)
	process.communicate.return_value = (b"\x00\x01" * 100, b"")
	process.poll.return_value = 0
	decode = Mock(return_value=process)
	monkeypatch.setattr(t_musicbrainz_lookup.subprocess, "Popen", decode)
	cached_client.chromaprint.fingerprint.return_value = "first-fingerprint"
	assert cached_client.fingerprint(path) == "first-fingerprint"
	assert cached_client.fingerprint(path) == "first-fingerprint"
	decode.assert_called_once()
	cached_client.chromaprint.fingerprint.assert_called_once()
	path.write_bytes(b"changed audio, different size")
	cached_client.chromaprint.fingerprint.return_value = "second-fingerprint"
	assert cached_client.fingerprint(path) == "second-fingerprint"
	assert decode.call_count == 2


def test_scan_changed_mid_decode_is_not_cached(
	cached_client: t_musicbrainz_lookup.MusicBrainzLookup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	path = tmp_path / "audio.flac"
	path.write_bytes(b"original audio")
	process = Mock(returncode=0)

	def decoded(*, timeout: float) -> tuple[bytes, bytes]:
		assert timeout == 0.25
		path.write_bytes(b"different audio")
		return b"\x00\x01" * 100, b""

	process.communicate.side_effect = decoded
	process.poll.return_value = 0
	monkeypatch.setattr(t_musicbrainz_lookup.subprocess, "Popen", Mock(return_value=process))
	cached_client.chromaprint.fingerprint.return_value = "fingerprint"
	with pytest.raises(t_musicbrainz_lookup.MusicBrainzLookupError, match="changed during fingerprint"):
		cached_client.fingerprint(path)
	assert not any(cached_client.cache.values.values())


def test_cancelled_cache_hits_still_cancel(cached_client: t_musicbrainz_lookup.MusicBrainzLookup) -> None:
	cached_client.cache.put("request", cache_key(["https://musicbrainz.org/ws/2/release", {}]), {})
	cached_client.cancel.set()
	with pytest.raises(t_musicbrainz_lookup.LookupCancelledError):
		cached_client._request("musicbrainz", "release", {})
	cached_client.http.get.assert_not_called()


@pytest.mark.parametrize("failure", ["decode", "native", "cancel"])
def test_unsuccessful_fingerprints_are_not_cached(
	cached_client: t_musicbrainz_lookup.MusicBrainzLookup,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	failure: str,
) -> None:
	path = tmp_path / "audio.flac"
	path.write_bytes(b"audio")
	process = Mock(returncode=1 if failure == "decode" else 0)
	process.communicate.return_value = (b"\x00\x01" * 100, b"")
	process.poll.return_value = 0
	monkeypatch.setattr(t_musicbrainz_lookup.subprocess, "Popen", Mock(return_value=process))
	if failure == "native":
		cached_client.chromaprint.fingerprint.side_effect = t_musicbrainz_lookup.ChromaprintError("failed")
	elif failure == "cancel":
		cached_client.chromaprint.fingerprint.side_effect = t_musicbrainz_lookup.ChromaprintCancelledError
	with pytest.raises((t_musicbrainz_lookup.MusicBrainzLookupError, t_musicbrainz_lookup.LookupCancelledError)):
		cached_client.fingerprint(path)
	assert not any(cached_client.cache.values.values())


def test_editor_reuses_cache_across_openings_without_writing_cache_files(
	editor: tuple,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	box, track = editor
	box.tauon.cache_directory = tmp_path / "unused-cache-folder"
	box.tauon.install_directory = Path("/app")
	box.tauon.user_directory = Path("/data")
	box.tauon.get_ffmpeg = Mock(return_value=Path("/tools/ffmpeg"))
	service = Mock()
	service.run.return_value = t_musicbrainz_lookup.LookupResult([], [])
	factory = Mock(return_value=service)
	monkeypatch.setattr(t_tagedit_ui, "MusicBrainzLookup", factory)
	monkeypatch.setattr(t_tagedit_ui, "shooter", lambda operation: operation())
	before = Path(track.fullpath).read_bytes()
	box.start_lookup()
	cache = factory.call_args.kwargs["cache"]
	cache.put("request", "known-album", {"id": "album"})
	box._close()
	box.activate()
	box.start_lookup()
	assert factory.call_args.kwargs["cache"] is cache
	assert cache.get("request", "known-album") == {"id": "album"}
	assert not box.tauon.cache_directory.exists()
	assert Path(track.fullpath).read_bytes() == before
	assert t_tagedit_ui.TransEditBox(box.tauon).lookup_cache.get("request", "known-album") is None
