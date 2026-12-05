# Copyright © 2026, Tauon contributors

import copy
import json
import subprocess
import threading
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
import requests
from mutagen._vorbis import VCommentDict

from tauon.t_modules import t_musicbrainz_lookup as lookup
from tauon.t_modules import t_tagedit_ui
from tauon.t_modules.t_enums import PlayingState
from tauon.t_modules.t_tagedit import MAIN_FIELDS, TagDocument, TagEditSession
from tauon.tests import test_tagedit as tag_fixtures

if TYPE_CHECKING:
	from tauon.t_modules.t_main import TrackClass

audio_files = tag_fixtures.audio_files
editor = tag_fixtures.editor
make_audio = tag_fixtures.make_audio

# These tests inspect the staged state and isolate HTTP/process boundaries.
# ruff: noqa: SLF001

REC1 = "00000000-0000-0000-0000-000000000001"
REC2 = "00000000-0000-0000-0000-000000000002"
RELEASE = "10000000-0000-0000-0000-000000000001"
GROUP = "20000000-0000-0000-0000-000000000001"
ARTIST = "30000000-0000-0000-0000-000000000001"
GUEST = "30000000-0000-0000-0000-000000000002"


def credit() -> list[dict]:
	return [
		{"artist": {"id": ARTIST, "name": "Artist"}, "name": "Artist; Name", "joinphrase": " feat. "},
		{"artist": {"id": GUEST, "name": "Guest"}, "name": "Guest", "joinphrase": ""},
	]


def release_data() -> dict:
	return {
		"id": RELEASE,
		"title": "Album edition",
		"date": "2024-06-01",
		"country": "NZ",
		"disambiguation": "Remastered",
		"artist-credit": credit(),
		"release-group": {"id": GROUP, "first-release-date": "1999-02"},
		"genres": [{"name": "rock", "count": 3}, {"name": "folk", "count": 1}, {"name": "bad", "count": -1}],
		"media": [
			{
				"position": 1,
				"format": "CD",
				"track-count": 2,
				"tracks": [
					{
						"id": "track-one",
						"position": 1,
						"recording": {"id": REC1, "title": "One", "artist-credit": credit()},
					},
					{
						"id": "track-two",
						"position": 2,
						"title": "Edition title",
						"recording": {"id": REC2, "title": "Two"},
					},
				],
			},
		],
	}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> lookup.MusicBrainzLookup:
	monkeypatch.setattr(lookup.shutil, "which", lambda _executable: "/tools/ffmpeg")
	monkeypatch.setattr(lookup, "Chromaprint", Mock())
	instance = lookup.MusicBrainzLookup("application-key", "", "1.0", threading.Event(), Mock())
	instance.http.close()
	instance.http = Mock()
	return instance


def test_parse_album_inherits_recording_title_and_preserves_artist_credit() -> None:
	album = lookup.parse_album(release_data())
	assert album.tracks[0].title == "One"
	assert album.tracks[1].title == "Edition title"
	assert album.artists == ["Artist; Name", "Guest"]
	assert album.credit == "Artist; Name feat. Guest"
	assert album.tracks[1].artists == album.artists
	assert album.genres == ["rock", "folk"]
	assert album.country == "NZ"
	assert album.format == "CD"


def test_match_tracks_ignores_selection_order_and_keeps_failures_visible(tmp_path: Path) -> None:
	album = lookup.parse_album(release_data())
	paths = [tmp_path / name for name in ("two", "one", "missing")]
	files = [
		lookup.FileMatch(paths[0], 100, recordings={REC2: 0.99}),
		lookup.FileMatch(paths[1], 100, recordings={REC1: 0.95}),
		lookup.FileMatch(paths[2], 100, error="Cannot decode"),
	]
	lookup.match_album(album, files)
	assert album.matches == {paths[0]: 1, paths[1]: 0}
	assert album.unmatched == {paths[2]: "Cannot decode"}


def test_repeated_recording_requires_position_or_distinct_duration(tmp_path: Path) -> None:
	data = release_data()
	data["media"][0]["tracks"][1]["recording"]["id"] = REC1
	album = lookup.parse_album(data)
	file = lookup.FileMatch(tmp_path / "repeat", 100, recordings={REC1: 1})
	lookup.match_album(album, [file])
	assert not album.matches
	assert "Ambiguous" in album.unmatched[file.path]
	album = lookup.parse_album(data)
	file.track_number = 2
	lookup.match_album(album, [file])
	assert album.matches == {file.path: 1}


def test_duration_mismatch_does_not_match(tmp_path: Path) -> None:
	data = release_data()
	data["media"][0]["tracks"][0]["length"] = 200000
	album = lookup.parse_album(data)
	file = lookup.FileMatch(tmp_path / "short", 50, recordings={REC1: 1})
	lookup.match_album(album, [file])
	assert not album.matches


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
def test_album_stage_and_save_preserves_lists_and_unmatched_files(make_audio: Callable, extension: str) -> None:
	paths = [make_audio(extension, name) for name in ("one", "two", "unmatched")]
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	album = lookup.parse_album(release_data())
	lookup.match_album(
		album,
		[
			lookup.FileMatch(paths[0], 0.1, recordings={REC1: 1}),
			lookup.FileMatch(paths[1], 0.1, recordings={REC2: 1}),
			lookup.FileMatch(paths[2], 0.1, error="No fingerprint"),
		],
	)
	assert lookup.stage_album(session, album) == 2
	assert [path.read_bytes() for path in paths] == before
	assert session.common_main("title") is None
	session.selected_document = 0
	assert session.common_main("title") == "One"
	session.selected_document = 1
	assert session.common_main("title") == "Edition title"
	assert session.write() == 2
	assert paths[2].read_bytes() == before[2]
	for index, path in enumerate(paths[:2]):
		doc = TagDocument(path)
		artist = doc.tags[doc.key_for("artist")]
		values = list(artist.text) if doc.family == "ID3" else list(artist)
		assert values == ["Artist; Name", "Guest"]
		keys = lookup._metadata_keys(doc)
		assert doc.entries()[keys["musicbrainz_albumid"]].value == RELEASE
		assert doc.entries()[keys["musicbrainz_trackid"]].value == (REC1 if index == 0 else REC2)
		assert doc.entries()[keys["musicbrainz_artistid"]].value.splitlines() == [ARTIST, GUEST]


def test_scope_edits_order_undo_and_no_rewrite_for_untouched_file(make_audio: Callable) -> None:
	paths = [make_audio("flac", name) for name in ("one", "two", "three")]
	before = paths[2].read_bytes()
	session = TagEditSession(list(map(str, paths)))
	session.main_changes["album"] = "All"
	session.selected_document = 1
	session.main_changes["title"] = "Second"
	session.main_changes["album"] = "Override"
	session.selected_document = None
	assert session.common_main("title") is None
	assert session.common_main("album") is None
	session.main_changes["album"] = "Later all"
	assert session.common_main("album") == "Later all"
	session.main_changes.pop("album")
	assert session.changed
	assert session.write() == 1
	assert TagDocument(paths[0]).main_value("title") == ""
	assert TagDocument(paths[1]).main_value("title") == "Second"
	assert paths[2].read_bytes() == before


@pytest.mark.parametrize("extension", ["ogg", "opus", "flac"])
def test_repeated_comment_keys_survive_unrelated_edits_and_unchanged_ready(
	make_audio: Callable, extension: str
) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	assert isinstance(doc.tags, VCommentDict)
	doc.tags.extend([("ARTIST", "One; Literal"), ("artist", "Two"), ("Artist", "Two")])
	doc.tags["custom"] = ["line\ninside one value", "", "repeated", "repeated"]
	doc.save()
	session = TagEditSession([str(path)])
	session.main_changes["title"] = "New title"
	session.stage_main("artist", session.common_main("artist"))
	assert session.pending[path].main["artist"] == ["One; Literal", "Two", "Two"]
	session.write()
	tags = TagDocument(path).tags
	assert tags["artist"] == ["One; Literal", "Two", "Two"]
	assert tags["custom"] == ["line\ninside one value", "", "repeated", "repeated"]


def test_staging_invalid_album_is_atomic(make_audio: Callable) -> None:
	paths = [make_audio("flac", "one"), make_audio("mp3", "two")]
	session = TagEditSession(list(map(str, paths)))
	session.main_changes["genre"] = "Prior edit"
	before = copy.deepcopy(session.pending)
	album = lookup.parse_album(release_data())
	album.matches = {paths[0]: 0, paths[1]: 1}
	album.tracks[1].number = 100000
	with pytest.raises(ValueError, match="Track and disc"):
		lookup.stage_album(session, album)
	assert session.pending == before


def test_worker_uses_fingerprints_and_browse_actual_page_lengths(
	client: lookup.MusicBrainzLookup, make_audio: Callable
) -> None:
	paths = [make_audio("flac", name) for name in ("one", "two", "failed")]
	documents = TagEditSession(list(map(str, paths))).documents

	def fingerprint(path: Path) -> str:
		if path == paths[2]:
			raise lookup.MusicBrainzLookupError("Decode failed")  # noqa: TRY003
		return "fingerprint-one" if path == paths[0] else "fingerprint-two"

	client.fingerprint = Mock(side_effect=fingerprint)
	calls = []

	def request(service: str, endpoint: str, params: dict) -> dict:
		calls.append((service, endpoint, params))
		if service == "acoustid":
			recording = REC1 if params["fingerprint"] == "fingerprint-one" else REC2
			return {"status": "ok", "results": [{"score": 0.99, "recordings": [{"id": recording}]}]}
		if endpoint == "release":
			if params["offset"] == 0:
				return {"release-count": 2, "releases": [{"id": RELEASE}]}
			return {"release-count": 2, "releases": [{"id": RELEASE}]}
		return release_data()

	client._request = request
	progress = []
	client.progress_fraction = progress.append
	result = client.run(documents)
	assert len(result.albums) == 1
	assert result.albums[0].supported_files == 2
	assert result.albums[0].preview_loaded
	assert len(result.albums[0].matches) == 2
	assert result.albums[0].unmatched == {paths[2]: "Decode failed"}
	assert result.files[2].error == "Decode failed"
	assert [params["offset"] for service, endpoint, params in calls if endpoint == "release"] == [0, 1, 0, 1]
	assert all(
		params["meta"] == "recordings releasegroups releases"
		for service, endpoint, params in calls
		if service == "acoustid"
	)
	assert [endpoint for service, endpoint, params in calls if endpoint.startswith("release/")] == [
		"release/" + RELEASE
	]
	assert not any("artist" in params or "album" in params for service, endpoint, params in calls)
	assert client.progress.call_count >= 7
	assert progress[0] == 0
	assert progress[-1] == 1
	assert all(0 <= value <= 1 for value in progress)
	assert all(first <= second for first, second in pairwise(progress))
	assert any(0 < value < 0.5 for value in progress)
	assert any(0.5 < value < 0.75 for value in progress)
	assert 0.75 in progress
	client.http.close.assert_called_once()
	client.progress_fraction = None
	preview = client.load_preview(result, RELEASE)
	assert len(preview.albums[0].matches) == 2
	assert preview.albums[0].unmatched == {paths[2]: "Decode failed"}
	assert result.albums[0].preview_loaded


def test_low_confidence_and_invalid_recording_ids_are_filtered(client: lookup.MusicBrainzLookup) -> None:
	client._request = Mock(
		return_value={
			"status": "ok",
			"results": [
				{"score": 0.99, "recordings": [{"id": REC1}, {"id": "invalid"}]},
				{"score": 0.83, "recordings": [{"id": REC2}]},
			],
		}
	)
	assert client._recordings(100, "fingerprint") == {REC1: 0.99}


def test_setup_missing_executable_fails_before_network(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(lookup.shutil, "which", lambda _executable: None)
	with pytest.raises(lookup.MusicBrainzLookupError, match="not found"):
		lookup.MusicBrainzLookup("application-key", "", "1", threading.Event(), Mock())


def test_http_posts_fingerprint_and_handles_invalid_application_key(client: lookup.MusicBrainzLookup) -> None:
	lookup._LAST_REQUEST.clear()
	client.http.post.return_value = SimpleNamespace(
		status_code=400, json=lambda: {"status": "error", "error": {"code": 4}}
	)
	with pytest.raises(lookup.MusicBrainzLookupError, match="rejected the application API key"):
		client._recordings(100, "fingerprint")
	call = client.http.post.call_args
	assert call.args[0] == "https://api.acoustid.org/v2/lookup"
	assert call.kwargs["data"]["client"] == "application-key"
	assert call.kwargs["data"]["fingerprint"] == "fingerprint"
	assert call.kwargs["timeout"] == (5, 20)


def test_rate_limit_retry_and_cancellation(client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch) -> None:
	lookup._LAST_REQUEST.clear()
	monkeypatch.setattr(lookup.time, "monotonic", lambda: 100)
	client.cancel = Mock()
	client.cancel.is_set.return_value = False
	client.cancel.wait.return_value = False
	client.http.get.side_effect = [
		SimpleNamespace(status_code=503),
		SimpleNamespace(status_code=200, json=lambda: {"id": RELEASE}),
	]
	assert client._request("musicbrainz", "release/" + RELEASE, {}) == {"id": RELEASE}
	assert client.cancel.wait.call_args_list[1].args[0] == 2
	assert client.cancel.wait.call_args_list[2].args[0] == pytest.approx(1.05)
	client.cancel.wait.return_value = True
	with pytest.raises(lookup.LookupCancelledError):
		client._request("musicbrainz", "release", {})
	assert client.http.get.call_count == 2


def test_network_error_does_not_expose_api_key(client: lookup.MusicBrainzLookup) -> None:
	lookup._LAST_REQUEST.clear()
	client.http.post.side_effect = requests.ConnectionError("application-key-sensitive-details")
	with pytest.raises(lookup.MusicBrainzLookupError) as failure:
		client._request("acoustid", "lookup", {})
	assert "application-key" not in str(failure.value)


def test_cancel_fingerprint_kills_child_process(
	client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
	process = Mock()

	def communicate(timeout: float | None = None) -> tuple[bytes, bytes]:
		if timeout is not None:
			client.cancel.set()
			raise subprocess.TimeoutExpired("", timeout)
		return b"", b""

	process.communicate.side_effect = communicate
	process.poll.return_value = None
	monkeypatch.setattr(lookup.subprocess, "Popen", Mock(return_value=process))
	with pytest.raises(lookup.LookupCancelledError):
		client.fingerprint(tmp_path / "song.flac")
	process.kill.assert_called_once()
	client.chromaprint.fingerprint.assert_not_called()


def test_ffmpeg_pcm_output_and_unicode_path(
	client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
	process = Mock()
	process.communicate.return_value = (b"\x00\x01" * 100, b"")
	process.poll.return_value = 0
	process.returncode = 0
	client.chromaprint.fingerprint.return_value = "fp"
	spawn = Mock(return_value=process)
	monkeypatch.setattr(lookup.subprocess, "Popen", spawn)
	path = tmp_path / "音楽 with spaces.flac"
	assert client.fingerprint(path) == "fp"
	arguments = spawn.call_args.args[0]
	assert arguments[0] == "/tools/ffmpeg"
	assert arguments[arguments.index("-i") + 1] == str(path)
	assert arguments[arguments.index("-t") + 1] == "120"
	assert arguments[arguments.index("-ar") + 1] == "11025"
	assert arguments[arguments.index("-ac") + 1] == "1"
	assert arguments[-3:] == ["-f", "s16le", "pipe:1"]
	assert "shell" not in spawn.call_args.kwargs
	client.chromaprint.fingerprint.assert_called_once_with(b"\x00\x01" * 100, client.cancel)


@pytest.mark.parametrize("outcome", ["decode-failure", "start-failure", "native-failure", "native-cancel"])
def test_decode_and_native_failures(
	client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
	process = Mock()
	process.communicate.return_value = (b"\x00\x01" * 100, b"")
	process.poll.return_value = 0
	process.returncode = 1 if outcome == "decode-failure" else 0
	spawn = Mock(return_value=process)
	if outcome == "start-failure":
		spawn.side_effect = OSError("missing decoder")
	elif outcome == "native-failure":
		client.chromaprint.fingerprint.side_effect = lookup.ChromaprintError("too short")
	elif outcome == "native-cancel":
		client.chromaprint.fingerprint.side_effect = lookup.ChromaprintCancelledError
	monkeypatch.setattr(lookup.subprocess, "Popen", spawn)
	error = lookup.LookupCancelledError if outcome == "native-cancel" else lookup.MusicBrainzLookupError
	with pytest.raises(error):
		client.fingerprint(tmp_path / "broken.flac")
	if outcome in ("decode-failure", "start-failure"):
		client.chromaprint.fingerprint.assert_not_called()


def test_lookup_result_fills_ui_without_touching_file_or_database(editor: tuple) -> None:
	box, track = editor
	before = Path(track.fullpath).read_bytes()
	album = lookup.parse_album(release_data())
	album.matches = {Path(track.fullpath): 0}
	box.lookup_results = lookup.LookupResult([], [album])
	box.lookup_open = True
	box.apply_lookup()
	assert box.tab == 0
	assert not box.lookup_open
	assert box.boxes["title"].text == "One"
	assert box.boxes["artist"].values() == ["Artist; Name", "Guest"]
	assert Path(track.fullpath).read_bytes() == before
	assert track.title == "Stale database title"
	box.tauon.bg_save.assert_not_called()
	assert box._flush_fields()
	box.boxes["title"].set_text("Manual correction")
	assert box._flush_fields()
	assert box.session.common_main("title") == "Manual correction"


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
@pytest.mark.parametrize("changed_title", [False, True])
def test_lookup_highlights_only_changed_main_values(
	editor: tuple, make_audio: Callable, extension: str, changed_title: bool
) -> None:
	box = editor[0]
	path = make_audio(extension, "lookup-highlights")
	doc = TagDocument(path)
	for field, value in {
		"title": "Before" if changed_title else "One",
		"album": "Album edition",
		"artist": ["Artist; Name", "Guest"],
		"albumartist": ["Artist; Name", "Guest"],
		"date": "2024-06-01",
		"originaldate": "1999-02",
		"tracknumber": "1/2",
		"discnumber": "1/1",
		"genre": ["rock", "folk"],
	}.items():
		doc.set_main(field, value)
	doc.save()
	before = path.read_bytes()
	box.session = TagEditSession([str(path)])
	box._load_fields()
	album = lookup.parse_album(release_data())
	album.matches = {path: 0}
	box.lookup_results = lookup.LookupResult([], [album])
	box.apply_lookup()
	assert {field for field in MAIN_FIELDS if box._field_edited(field)} == ({"title"} if changed_title else set())
	assert box._entry_edited(lookup._metadata_keys(box.session.documents[0])["musicbrainz_artistid"])
	assert box._changes_pending()
	box.render()
	assert sum(call.args[0] == "" for call in box.draw.button.call_args_list) == int(changed_title)
	assert path.read_bytes() == before
	if changed_title:
		box.boxes["title"].set_text("Before")
		assert not box._field_edited("title")
		assert box._flush_fields()
		assert not box._field_edited("title")
		assert box._changes_pending()


@pytest.mark.parametrize("changed_title", [False, True])
def test_lookup_highlights_batch_when_any_files_value_changes(
	editor: tuple, make_audio: Callable, changed_title: bool
) -> None:
	box = editor[0]
	paths = [make_audio("flac", name) for name in ("matching", "different")]
	for path, title in zip(paths, ["One", "Before" if changed_title else "Edition title"], strict=True):
		doc = TagDocument(path)
		doc.set_main("title", title)
		doc.save()
	box.session = TagEditSession(list(map(str, paths)))
	box._load_fields()
	album = lookup.parse_album(release_data())
	album.matches = {paths[0]: 0, paths[1]: 1}
	box.lookup_results = lookup.LookupResult([], [album])
	box.apply_lookup()
	assert box._field_edited("title") == changed_title
	box.session.selected_document = 0
	box._load_fields()
	assert not box._field_edited("title")
	box.session.selected_document = 1
	box._load_fields()
	assert box._field_edited("title") == changed_title


def test_lookup_cancel_drops_late_worker_result(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, _track = editor
	box.tauon.get_ffmpeg = Mock(return_value=Path("/tools/ffmpeg"))
	box.tauon.install_directory = Path("/app")
	box.tauon.user_directory = Path("/data")
	box.tauon.prefs = SimpleNamespace(acoustid_api_key="custom-application", chromaprint_library="/obsolete/path")
	pending_workers = []
	monkeypatch.setattr(t_tagedit_ui, "shooter", pending_workers.append)
	service = Mock()
	service.run.return_value = lookup.LookupResult([], [])
	factory = Mock(return_value=service)
	monkeypatch.setattr(t_tagedit_ui, "MusicBrainzLookup", factory)
	box.start_lookup()
	assert box.lookup_running
	assert box.lookup_open
	assert box.tab == 0
	box._close_lookup()
	assert not box.lookup_open
	assert box.active
	pending_workers[0]()
	assert factory.call_args.args[0] == "custom-application"
	assert factory.call_args.args[1] == ""
	assert box.tauon.prefs.acoustid_api_key == "custom-application"
	assert box.lookup_result is None
	assert not box.lookup_running


def test_draft_field_is_preserved_on_scope_switch(editor: tuple) -> None:
	box, _track = editor
	box.boxes["title"].set_text("Still typing")
	box.select_track(0)
	assert box.session.selected_document == 0
	assert box.boxes["title"].text == "Still typing"


@pytest.mark.parametrize("view", ["albums", "table", "no-albums", "dropdown", "running", "error", "overflow"])
@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
def test_lookup_views_fit_small_and_scaled_windows(editor: tuple, view: str, size: tuple[int, int], scale: int) -> None:
	box, track = editor
	box.window_size[:] = size
	box.gui.scale = scale
	box.lookup_open = True
	album = lookup.parse_album(release_data())
	album.matches = {Path(track.fullpath): 0}
	album.unmatched = {Path("missing.flac"): "Failed fingerprint"}
	box.lookup_results = lookup.LookupResult([lookup.FileMatch(Path(track.fullpath), 100)], [album], ["Search limited"])
	if view == "no-albums":
		box.lookup_results.albums = []
	elif view == "dropdown":
		box.lookup_open = False
		box.scope_open = True
	elif view == "running":
		box.lookup_running = True
		box.lookup_fraction = 0.37
	elif view == "error":
		box.lookup_error = "Service unavailable"
	elif view == "overflow":
		box.lookup_results.albums *= 30
	box.render()
	for call in box.fields.add.call_args_list:
		x, y, width, height = call.args[0]
		assert x >= 0
		assert x + width <= size[0]
		assert y >= 0
		assert y + height <= size[1]
	for call in box.draw.button.call_args_list:
		label, x, y = call.args[:3]
		assert 0 <= x < size[0], label
		assert 0 <= y < box.editor_bottom, label


def test_more_editions_does_not_scan_fingerprints_again(client: lookup.MusicBrainzLookup, tmp_path: Path) -> None:
	file = lookup.FileMatch(tmp_path / "one.flac", 100, recordings={REC1: 1})
	album = lookup.parse_album(release_data())
	album.preview_loaded = False
	previous = lookup.LookupResult([file], [], [], [RELEASE], [album])
	client._request = Mock(return_value=release_data())
	client.fingerprint = Mock()
	progress = []
	client.progress_fraction = progress.append
	result = client.load_more(previous)
	assert len(result.albums) == 1
	assert not result.albums[0].preview_loaded
	assert not result.albums[0].matches
	assert not result.remaining_releases
	assert previous.remaining_releases == [RELEASE]
	assert not previous.albums
	assert progress[0] == 0
	assert progress[-1] == 1
	assert all(first <= second for first, second in pairwise(progress))
	client.fingerprint.assert_not_called()
	client._request.assert_not_called()
	client.http.close.assert_called_once()


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
def test_json_editor_keeps_text_value_boundaries(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	key = doc.resolve_key("custom note")
	doc.set_entry(key, ["First\nsecond", "", "repeat", "repeat"])
	doc.save()
	session = TagEditSession([str(path)])
	entry = next(entry for entry in session.entries(False) if entry.key == key)
	assert entry.kind == "JSON text values"
	assert json.loads(entry.value) == ["First\nsecond", "", "repeat", "repeat"]
	session.entry_changes[key] = json.dumps(["Edited\nvalue", "", "repeat", "repeat"])
	session.write()
	after = TagDocument(path)
	assert json.loads(after.entries()[key].value) == ["Edited\nvalue", "", "repeat", "repeat"]


def test_per_track_ui_switch_and_bulk_edit_preserve_other_pending_tracks(editor: tuple, make_audio: Callable) -> None:
	box, track = editor
	other = make_audio("flac", "other")
	box.session = TagEditSession([track.fullpath, str(other)])
	box._load_fields()
	box.select_track(0)
	box.boxes["title"].set_text("First pending")
	assert box._flush_fields()
	box.select_track(1)
	box.boxes["title"].set_text("Second pending")
	assert box._flush_fields()
	box.select_track(None)
	assert box.boxes["title"].text == ""
	assert box._flush_fields()
	box.boxes["album"].set_text("Album for both")
	assert box._flush_fields()
	box.select_track(0)
	assert box.boxes["title"].text == "First pending"
	assert box.boxes["album"].text == "Album for both"
	box.select_track(1)
	assert box.boxes["title"].text == "Second pending"


def test_lookup_save_rescans_musicbrainz_ids_into_database(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, track = editor
	album = lookup.parse_album(release_data())
	album.matches = {Path(track.fullpath): 0}
	box.lookup_results = lookup.LookupResult([], [album])
	box.apply_lookup()
	monkeypatch.setattr(t_tagedit_ui, "shooter", lambda operation: operation())
	box.pctl.playing_state = PlayingState.STOPPED
	box.write()
	assert box.write_result == (1, None)
	assert track.title == "Stale database title"
	box.render()
	assert track.title == "One"
	assert track.musicbrainz_albumid == RELEASE
	assert track.musicbrainz_releasegroupid == GROUP
	assert track.musicbrainz_recordingid == REC1
	assert track.musicbrainz_trackid == "track-one"
	assert track.musicbrainz_artistids == [ARTIST, GUEST]
	assert not box.session.changed
	box.tauon.star_store.set_rating.assert_not_called()


def test_lookup_preserves_id3v23_and_uses_year_only(make_audio: Callable) -> None:
	path = make_audio("mp3")
	doc = TagDocument(path)
	doc.id3_version = 3
	doc.set_main("title", "Original")
	doc.save()
	session = TagEditSession([str(path)])
	album = lookup.parse_album(release_data())
	album.matches = {path: 0}
	lookup.stage_album(session, album)
	assert session.common_main("date") == "2024"
	assert session.common_main("originaldate") == "1999"
	session.write()
	after = TagDocument(path)
	assert after.id3_version == 3
	assert list(after.tags["TPE1"].text) == ["Artist; Name", "Guest"]
	assert after.tags["UFID:http://musicbrainz.org"].data.decode() == REC1


@pytest.mark.parametrize("service", ["musicbrainz", "acoustid"])
def test_prepared_requests_submit_tauon_user_agent(monkeypatch: pytest.MonkeyPatch, service: str) -> None:
	lookup._LAST_REQUEST.clear()
	monkeypatch.setattr(lookup.shutil, "which", lambda _executable: "/tools/ffmpeg")
	monkeypatch.setattr(lookup, "Chromaprint", Mock())
	instance = lookup.MusicBrainzLookup("application-key", "", "12.1.0", threading.Event(), Mock())
	send = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {"ok": True}))
	monkeypatch.setattr(instance.http, "send", send)
	try:
		assert instance._request(service, "lookup", {"example": "value"}) == {"ok": True}
	finally:
		instance.http.close()
	request = send.call_args.args[0]
	assert request.headers["User-Agent"] == "TauonMusicBox/12.1.0 (https://github.com/Taiko2k/Tauon)"
	assert request.method == ("POST" if service == "acoustid" else "GET")


@pytest.mark.parametrize(("service", "interval"), [("musicbrainz", 1.05), ("acoustid", 0.35)])
def test_pacing_across_clients_and_multiple_requests(
	client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch, service: str, interval: float
) -> None:
	lookup._LAST_REQUEST.clear()
	clock = [100.0]
	monkeypatch.setattr(lookup.time, "monotonic", lambda: clock[0])
	cancel = Mock()
	cancel.is_set.return_value = False

	def wait(seconds: float) -> bool:
		clock[0] += seconds
		return False

	cancel.wait.side_effect = wait
	other = copy.copy(client)
	client.cancel = other.cancel = cancel
	started = []

	def request(*_args: object, **_kwargs: object) -> SimpleNamespace:
		started.append(clock[0])
		clock[0] += 0.2  # Response latency also counts toward spacing.
		return SimpleNamespace(status_code=200, json=dict)

	method = client.http.post if service == "acoustid" else client.http.get
	method.side_effect = request
	for number in range(8):
		(client if number % 2 else other)._request(service, "lookup", {})
	assert len(started) == 8
	assert [later - earlier for earlier, later in pairwise(started)] == pytest.approx([interval] * 7)


def test_existing_musicbrainz_searches_share_lookup_limiter(
	client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch
) -> None:
	lookup._LAST_REQUEST.clear()
	clock = [100.0]
	monkeypatch.setattr(lookup.time, "monotonic", lambda: clock[0])

	class Event:
		def is_set(self) -> bool:
			return False

		def wait(self, seconds: float) -> bool:
			clock[0] += seconds
			return False

	monkeypatch.setattr(lookup.threading, "Event", Event)
	client.cancel = Event()
	started = []

	def existing_search(query: str, limit: int) -> dict:
		assert query == "Album"
		assert limit == 1
		started.append(clock[0])
		return {"release-list": []}

	def editor_request(*_args: object, **_kwargs: object) -> SimpleNamespace:
		started.append(clock[0])
		return SimpleNamespace(status_code=200, json=dict)

	client.http.get.side_effect = editor_request
	lookup.musicbrainz_call(existing_search, "Album", limit=1)
	client._request("musicbrainz", "release", {})
	lookup.musicbrainz_call(existing_search, "Album", limit=1)
	assert started == pytest.approx([100, 101.05, 102.1])


@pytest.mark.parametrize("header", ["12", "Thu, 01 Jan 1970 00:01:52 GMT"])
def test_retry_after_seconds_and_http_date(
	client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
	lookup._LAST_REQUEST.clear()
	monkeypatch.setattr(lookup.time, "monotonic", lambda: 100)
	monkeypatch.setattr(lookup.time, "time", lambda: 100)
	client.cancel = Mock()
	client.cancel.is_set.return_value = False
	client.cancel.wait.return_value = False
	client.http.get.side_effect = [
		SimpleNamespace(status_code=429, headers={"Retry-After": header}),
		SimpleNamespace(status_code=200, json=dict),
	]
	assert client._request("musicbrainz", "release", {}) == {}
	assert client.cancel.wait.call_args_list[1].args[0] == 12


@pytest.mark.parametrize("header", ["invalid", "-4", "0", "1", "Wed, 01 Jan 1969 00:00:00 GMT"])
def test_invalid_or_short_retry_after_keeps_backoff(header: str) -> None:
	response = SimpleNamespace(headers={"Retry-After": header})
	assert lookup.retry_delay(response, 1) == 4


def test_cancel_while_waiting_for_another_request_releases_worker(client: lookup.MusicBrainzLookup) -> None:
	lock = lookup._RATE_LOCKS["musicbrainz"]
	finished = threading.Event()
	failures = []

	def waiting_request() -> None:
		try:
			client._request("musicbrainz", "release", {})
		except lookup.LookupCancelledError:
			finished.set()
		except Exception as error:  # noqa: BLE001
			failures.append(error)

	lock.acquire()
	try:
		worker = threading.Thread(target=waiting_request)
		worker.start()
		client.cancel.set()
		assert finished.wait(timeout=1)
	finally:
		lock.release()
		worker.join(timeout=1)
	assert not failures
	assert not worker.is_alive()
	client.http.get.assert_not_called()


@pytest.mark.parametrize(
	("configured", "environment", "expected"),
	[
		(" custom-application ", None, "custom-application"),
		("custom-application", " environment-application ", "environment-application"),
		("custom-application", "   ", "custom-application"),
		("", "environment-application", "environment-application"),
	],
)
def test_application_key_overrides(
	monkeypatch: pytest.MonkeyPatch, configured: str, environment: str | None, expected: str
) -> None:
	if environment is None:
		monkeypatch.delenv("TAUON_ACOUSTID_API_KEY", raising=False)
	else:
		monkeypatch.setenv("TAUON_ACOUSTID_API_KEY", environment)
	assert lookup.acoustid_application_key(configured) == expected


@pytest.mark.parametrize("environment", [None, "", "   "])
def test_blank_setup_submits_bundled_application_key(monkeypatch: pytest.MonkeyPatch, environment: str | None) -> None:
	if environment is None:
		monkeypatch.delenv("TAUON_ACOUSTID_API_KEY", raising=False)
	else:
		monkeypatch.setenv("TAUON_ACOUSTID_API_KEY", environment)
	monkeypatch.setattr(lookup.shutil, "which", lambda _executable: "/tools/ffmpeg")
	monkeypatch.setattr(lookup, "Chromaprint", Mock())
	instance = lookup.MusicBrainzLookup("   ", "", "test", threading.Event(), Mock())
	instance.http.close()
	instance.http = Mock()
	instance.http.post.return_value = SimpleNamespace(status_code=200, json=lambda: {"status": "ok", "results": []})
	lookup._LAST_REQUEST.clear()
	assert instance._recordings(180, "fingerprint") == {}
	submitted = instance.http.post.call_args.kwargs["data"]["client"]
	assert len(submitted) == 10
	assert submitted.isascii()
	assert submitted.isalnum()


def test_main_lookup_button_starts_scan(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, _track = editor
	monkeypatch.delenv("TAUON_ACOUSTID_API_KEY", raising=False)
	box.start_lookup = Mock()
	box.draw.button.side_effect = lambda label, *_args, **_kwargs: label == "MusicBrainz Scan"
	box.render()
	box.start_lookup.assert_called_once_with()
	assert box.tab == 0


def setup_lookup_popover(box: t_tagedit_ui.TransEditBox, track: "TrackClass") -> lookup.AlbumCandidate:
	album = lookup.parse_album(release_data())
	album.matches = {Path(track.fullpath): 0}
	box.lookup_results = lookup.LookupResult([lookup.FileMatch(Path(track.fullpath), 100)], [album])
	box.lookup_open = True
	box.coll = lambda rect: (
		rect[0] <= box.inp.mouse_position[0] < rect[0] + rect[2]
		and rect[1] <= box.inp.mouse_position[1] < rect[1] + rect[3]
	)
	box.render()
	box.ddt.reset_mock()
	return album


def test_lookup_popover_has_only_editor_tabs_and_compact_actions(editor: tuple) -> None:
	box, track = editor
	setup_lookup_popover(box, track)
	box.draw.button.reset_mock()
	box.render()
	labels = [call.args[0] for call in box.draw.button.call_args_list]
	assert "Use this album" in labels
	assert not any(label in labels for label in ("Setup", "Scan all files", "Albums", "Track preview"))
	text = [call.args[1] for call in box.ddt.text.call_args_list]
	assert all(label in text for label in ("Main", "Misc"))
	assert "Lyrics" not in text
	assert "Lookup" not in text


def test_before_after_table_shows_number_artist_title_without_expansion(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	row = box._lookup_comparisons()[0]
	assert row.before == ("—", "", "File title")
	assert row.after == ("01", album.tracks[0].credit, "One")
	assert row.matched
	box._lookup_table(20, 40, 500, 200)
	text = [call.args[1] for call in box.ddt.text.call_args_list]
	assert all(value in text for value in ("Before", "After", "#", "Artist", "Title", "→", "01", "One", "File title"))
	assert album.tracks[0].credit in text
	assert track.filename not in text
	assert track.fullpath not in text
	assert not any(value.startswith(("▾", "▸")) for value in text)


def test_unmatched_comparison_keeps_original_tags_and_shows_failure(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	album.matches.clear()
	album.unmatched = {Path(track.fullpath): "No confident match"}
	row = box._lookup_comparisons()[0]
	assert not row.matched
	assert not row.pending
	assert row.before[2] == "File title"
	assert row.before[1] == box.session.documents[0].main_value("artist")
	assert row.after == ("—", "", "Unmatched · No confident match")
	assert track.filename not in row.after[2]


def test_comparison_table_scrolls_and_drag_reaches_end(editor: tuple) -> None:
	box, track = editor
	setup_lookup_popover(box, track)
	row = box._lookup_comparisons()[0]
	box._lookup_comparisons = Mock(return_value=[row] * 60)
	box.inp.mouse_position = [30, 90]
	box.inp.mouse_wheel = -2
	box._lookup_table(20, 40, 500, 200)
	assert box.lookup_scroll == 6
	assert box.inp.mouse_wheel == 0
	box.inp.mouse_position = [516, 224]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box._lookup_table(20, 40, 500, 200)
	assert box.lookup_scroll == 60 - (200 - 32) // 22
	assert box.lookup_dragging
	box.inp.mouse_down = False
	box._lookup_table(20, 40, 500, 200)
	assert not box.lookup_dragging


@pytest.mark.parametrize("exit_action", ["escape", "outside", "cancel"])
def test_closing_lookup_keeps_editor_and_pending_edits(editor: tuple, exit_action: str) -> None:
	box, track = editor
	setup_lookup_popover(box, track)
	box.session.main_changes["album"] = "Pending album"
	box.lookup_running = True
	before = Path(track.fullpath).read_bytes()
	if exit_action == "escape":
		box.inp.key_esc_press = True
	elif exit_action == "outside":
		box.inp.mouse_position = [15, 15]
		box.inp.mouse_click = True
	else:
		box.inp.mouse_position = [690, 530]
		box.inp.mouse_click = True
		box.draw.button.side_effect = lambda label, *_args, **_kwargs: box.inp.mouse_click and label == "Cancel"
	box.render()
	assert box.active
	assert not box.lookup_open
	assert not box.lookup_running
	assert box.lookup_cancel.is_set()
	assert box.session.main_changes["album"] == "Pending album"
	assert Path(track.fullpath).read_bytes() == before
	box.tauon.bg_save.assert_not_called()


def test_lookup_progress_draws_fraction_bar(editor: tuple) -> None:
	box, track = editor
	setup_lookup_popover(box, track)
	box.lookup_running = True
	box.lookup_fraction = 0.4
	box.render()
	bar = next(call.args[0] for call in box.ddt.bordered_rect.call_args_list if call.args[0][3] == 12)
	fill = next(
		call.args[0]
		for call in box.ddt.rect.call_args_list
		if call.args[1] == box.colours.level_green and call.args[0][3] == 8
	)
	assert fill == (bar[0] + 2, bar[1] + 2, round((bar[2] - 4) * 0.4), 8)
	assert "40%" in [call.args[1] for call in box.ddt.text.call_args_list]


def test_lookup_popover_blocks_underlying_fields_wheel_and_artwork(editor: tuple) -> None:
	box, track = editor
	setup_lookup_popover(box, track)
	box.inp.mouse_position = [200, 170]
	box.inp.mouse_wheel = -1
	box.boxes["title"].draw.side_effect = lambda *_args, **_kwargs: (
		pytest.fail("Wheel reached the underlying editor") if box.inp.mouse_wheel else None
	)
	box.render()
	assert not box.input_enabled
	assert box.accept_image_drop("/nonexistent.png")
	assert not box.session.art_changed
	assert not any(call.kwargs.get("active") for call in box.boxes["title"].draw.call_args_list)


def test_preview_updates_preserve_selected_album(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	other = copy.deepcopy(album)
	other.id = "another-edition"
	box.lookup_result = (lookup.LookupResult(box.lookup_results.files, [other, album]), None)
	box.render()
	assert box.lookup_album == 1
	assert box.lookup_fraction == 1


def acoustid_metadata(recording_id: str) -> dict:
	return {
		"status": "ok",
		"results": [
			{
				"score": 0.99,
				"recordings": [
					{
						"id": recording_id,
						"artists": [{"id": ARTIST, "name": "Artist"}],
						"releasegroups": [
							{
								"id": GROUP,
								"title": "Album",
								"releases": [
									{
										"id": RELEASE,
										"title": "Album edition",
										"date": {"year": 2024, "month": 6, "day": 1},
										"country": "NZ",
									}
								],
							}
						],
					}
				],
			}
		],
	}


def test_rich_acoustid_candidates_appear_before_automatic_track_requests(
	client: lookup.MusicBrainzLookup, make_audio: Callable
) -> None:
	paths = [make_audio("flac", name) for name in ("one", "two")]
	client.fingerprint = Mock(side_effect=str)

	def request(service: str, _endpoint: str, params: dict) -> dict:
		return (
			acoustid_metadata(REC1 if params["fingerprint"] == str(paths[0]) else REC2)
			if service == "acoustid"
			else release_data()
		)

	client._request = Mock(side_effect=request)
	updates = []
	client.results_ready = updates.append
	result = client.run(TagEditSession(list(map(str, paths))).documents)
	assert len(result.albums) == 1
	album = result.albums[0]
	assert (album.title, album.credit, album.date, album.country, album.release_group) == (
		"Album edition",
		"Artist; Name feat. Guest",
		"2024-06-01",
		"NZ",
		GROUP,
	)
	assert album.supported_files == 2
	assert album.preview_loaded
	assert len(album.matches) == 2
	assert [update.albums[0].supported_files for update in updates] == [1, 2, 2]
	assert [update.albums[0].preview_loaded for update in updates] == [False, False, True]
	assert updates[0].albums[0].credit == "Artist"
	assert not updates[0].files[1].recordings
	assert [call.args[0] for call in client._request.call_args_list] == ["acoustid", "acoustid", "musicbrainz"]
	assert client._request.call_args_list[-1].args[1] == "release/" + RELEASE


def test_only_missing_acoustid_release_metadata_uses_musicbrainz_browse(
	client: lookup.MusicBrainzLookup, make_audio: Callable
) -> None:
	paths = [make_audio("flac", name) for name in ("one", "two")]
	client.fingerprint = Mock(side_effect=str)

	def request(service: str, endpoint: str, params: dict) -> dict:
		if service == "acoustid":
			return (
				acoustid_metadata(REC1)
				if params["fingerprint"] == str(paths[0])
				else {"status": "ok", "results": [{"score": 1, "recordings": [{"id": REC2}]}]}
			)
		if endpoint.startswith("release/"):
			return release_data()
		assert params["recording"] == REC2
		return {"release-count": 1, "releases": [release_data()]}

	client._request = Mock(side_effect=request)
	result = client.run(TagEditSession(list(map(str, paths))).documents)
	assert result.albums[0].supported_files == 2
	assert [call.args[0] for call in client._request.call_args_list] == [
		"acoustid",
		"acoustid",
		"musicbrainz",
		"musicbrainz",
	]


def test_decode_workers_overlap_network_lookup(client: lookup.MusicBrainzLookup, make_audio: Callable) -> None:
	paths = [make_audio("flac", name) for name in ("one", "two")]
	started, release = threading.Event(), threading.Event()

	def fingerprint(path: Path) -> str:
		if path == paths[1]:
			started.set()
			assert release.wait(timeout=2)
		return str(path)

	def request(_service: str, _endpoint: str, params: dict) -> dict:
		if _service == "musicbrainz":
			return release_data()
		if params["fingerprint"] == str(paths[0]):
			assert started.wait(timeout=1)
			assert not release.is_set()
			release.set()
		return acoustid_metadata(REC1)

	client.fingerprint = Mock(side_effect=fingerprint)
	client._request = Mock(side_effect=request)
	try:
		result = client.run(TagEditSession(list(map(str, paths))).documents)
	finally:
		release.set()
	assert len(result.files) == 2
	assert not any(file.error for file in result.files)


def test_pipeline_cancellation_stops_remaining_decodes(client: lookup.MusicBrainzLookup, make_audio: Callable) -> None:
	paths = [make_audio("flac", name) for name in ("one", "two", "three")]

	def fingerprint(path: Path) -> str:
		if path != paths[0]:
			assert client.cancel.wait(timeout=2)
			raise lookup.LookupCancelledError
		return "fp"

	def request(*_args: object) -> dict:
		client.cancel.set()
		return acoustid_metadata(REC1)

	client.fingerprint = Mock(side_effect=fingerprint)
	client._request = Mock(side_effect=request)
	with pytest.raises(lookup.LookupCancelledError):
		client.run(TagEditSession(list(map(str, paths))).documents)
	client._request.assert_called_once()
	client.http.close.assert_called_once()


def test_preview_failure_can_retry_without_changing_candidates(
	client: lookup.MusicBrainzLookup, tmp_path: Path
) -> None:
	album = lookup.parse_album(release_data())
	album.preview_loaded = False
	file = lookup.FileMatch(tmp_path / "one.flac", 100, recordings={REC1: 1})
	previous = lookup.LookupResult([file], [album])
	client._request = Mock(side_effect=[lookup.MusicBrainzLookupError("Busy"), release_data()])
	failed = client.load_preview(previous, RELEASE)
	assert not failed.albums[0].preview_loaded
	assert failed.albums[0].preview_error == "Busy"
	assert not previous.albums[0].preview_error
	loaded = client.load_preview(failed, RELEASE)
	assert loaded.albums[0].preview_loaded
	assert loaded.albums[0].matches == {file.path: 0}
	assert not loaded.albums[0].preview_error
	client.load_preview(loaded, RELEASE)
	assert client._request.call_count == 2


def test_metadata_lookup_does_not_require_audio_tools(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(lookup.shutil, "which", lambda _executable: None)
	native = Mock(side_effect=lookup.ChromaprintError("Not installed"))
	monkeypatch.setattr(lookup, "Chromaprint", native)
	client = lookup.MusicBrainzLookup("application", "", "test", threading.Event(), Mock(), decode_audio=False)
	client.http.close()
	native.assert_not_called()


def test_summary_cannot_be_applied_without_matching_tracks(make_audio: Callable) -> None:
	session = TagEditSession([str(make_audio("flac"))])
	album = lookup.parse_album(release_data())
	album.preview_loaded = False
	with pytest.raises(lookup.MusicBrainzLookupError, match="preview"):
		lookup.stage_album(session, album)
	assert not session.changed


def test_partial_candidates_are_visible_with_progress_and_preserve_edits(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	album.preview_loaded = False
	album.supported_files = 1
	album.matches.clear()
	box.lookup_running = True
	box.lookup_fraction = 0.4
	box.lookup_update = lookup.LookupResult(box.lookup_results.files, [album])
	box.boxes["title"].set_text("Keep my draft")
	box.render()
	assert box.lookup_running
	assert box.lookup_fraction == 0.4
	assert box.lookup_update is None
	assert "Album edition" in " ".join(call.args[1] for call in box.ddt.text.call_args_list)
	assert box.boxes["title"].text == "Keep my draft"
	assert box._lookup_comparisons()[0].pending


def test_selecting_album_updates_comparison_without_fetching(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	other = copy.deepcopy(album)
	other.id = "another-album"
	other.tracks[0].title = "Alternative title"
	box.lookup_results.albums.append(other)
	box.start_lookup = Mock()
	box.lookup_scroll = 10
	box.inp.mouse_position = [30, 70]
	box.inp.mouse_click = True
	box._lookup_albums(20, 40, 500, 22)
	assert box.lookup_album == 1
	assert box.lookup_scroll == 0
	assert box._lookup_comparisons()[0].after[2] == "Alternative title"
	box.start_lookup.assert_not_called()


def test_use_summary_loads_tracks_before_staging(
	editor: tuple, client: lookup.MusicBrainzLookup, monkeypatch: pytest.MonkeyPatch
) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	album.preview_loaded = False
	box.lookup_results.files[0].recordings = {REC1: 1}
	before = Path(track.fullpath).read_bytes()
	box.tauon.get_ffmpeg = Mock(return_value=Path("/tools/ffmpeg"))
	box.tauon.install_directory = Path("/app")
	box.tauon.user_directory = Path("/data")
	client._request = Mock(return_value=release_data())
	factory = Mock(return_value=client)
	monkeypatch.setattr(t_tagedit_ui, "MusicBrainzLookup", factory)
	monkeypatch.setattr(t_tagedit_ui, "shooter", lambda operation: operation())
	box.apply_lookup()
	assert box.lookup_running
	assert not box.session.changed
	assert not factory.call_args.kwargs["decode_audio"]
	box.render()
	assert not box.lookup_running
	assert not box.lookup_open
	assert box.boxes["title"].text == "One"
	assert Path(track.fullpath).read_bytes() == before
	assert track.title == "Stale database title"


def test_progressive_results_keep_only_top_five_candidates(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	others = []
	for index in range(7):
		other = copy.deepcopy(album)
		other.id = f"other-{index}"
		other.title = f"Candidate {index}"
		others.append(other)
	box.lookup_update = lookup.LookupResult(box.lookup_results.files, others, [], [album.id], [album])
	box.render()
	assert len(box.lookup_results.albums) == 5
	assert box.lookup_album == 0
	text = " ".join(call.args[1] for call in box.ddt.text.call_args_list)
	assert "Candidate 4" in text
	assert "Candidate 5" not in text


def test_cancel_drops_late_partial_candidates(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, track = editor
	box.tauon.get_ffmpeg = Mock(return_value=Path("/tools/ffmpeg"))
	box.tauon.install_directory = Path("/app")
	box.tauon.user_directory = Path("/data")
	factory = Mock()
	monkeypatch.setattr(t_tagedit_ui, "MusicBrainzLookup", factory)
	workers = []
	monkeypatch.setattr(t_tagedit_ui, "shooter", workers.append)
	box.start_lookup()
	workers[0]()
	callback = factory.call_args.kwargs["results_ready"]
	box._close_lookup()
	callback(lookup.LookupResult([], [lookup.parse_album(release_data())]))
	assert box.lookup_update is None
	assert box.lookup_result is None
	assert not box.lookup_running
	assert track.title == "Stale database title"


def test_pending_selected_album_shows_loading_without_manual_fetch(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	album.preview_loaded = False
	box.lookup_running = True
	box.start_lookup = Mock()
	row = box._lookup_comparisons()[0]
	assert row.pending
	assert row.after[2] == "Loading tracks…"
	box.render()
	box.start_lookup.assert_not_called()


def test_failed_requested_preview_does_not_apply_or_retry_automatically(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	album.preview_loaded = False
	album.preview_error = "Service unavailable"
	box.lookup_apply_id = album.id
	box.lookup_running = True
	box.lookup_result = (box.lookup_results, None)
	box.start_lookup = Mock()
	box.render()
	box.render()
	assert box.lookup_open
	assert not box.lookup_running
	assert not box.session.changed
	box.start_lookup.assert_not_called()
	box.show_message.assert_called_once_with("Could not load album tracks", "Service unavailable", mode="error")


def test_redirected_preview_preserves_selection_and_applies_current_release_id(editor: tuple) -> None:
	box, track = editor
	album = setup_lookup_popover(box, track)
	box.lookup_apply_id = album.id
	loaded = copy.deepcopy(album)
	loaded.requested_id, loaded.id = album.id, "10000000-0000-0000-0000-000000000099"
	box.lookup_result = (lookup.LookupResult(box.lookup_results.files, [loaded]), None)
	box.render()
	assert not box.lookup_open
	assert box.session.common_values("musicbrainz_albumid") == [loaded.id]


@pytest.mark.parametrize("failed_preview", [None, 2])
def test_top_five_track_lists_load_automatically_and_publish_individually(
	client: lookup.MusicBrainzLookup, make_audio: Callable, failed_preview: int | None
) -> None:
	path = make_audio("flac")
	before = path.read_bytes()
	client.fingerprint = Mock(return_value="fingerprint")
	release_ids = [f"10000000-0000-0000-0000-{index + 10:012d}" for index in range(7)]
	updates = []
	client.results_ready = updates.append

	def request(service: str, endpoint: str, _params: dict) -> dict:
		if service == "acoustid":
			data = acoustid_metadata(REC1)
			data["results"][0]["recordings"][0]["releasegroups"][0]["releases"] = [
				{"id": release_id, "title": f"Edition {index}"} for index, release_id in enumerate(release_ids)
			]
			return data
		index = release_ids.index(endpoint.removeprefix("release/"))
		assert len(updates) == index + 1
		if index == failed_preview:
			raise lookup.MusicBrainzLookupError("Temporary overload")  # noqa: TRY003
		data = release_data()
		data["id"] = release_ids[index]
		return data

	client._request = Mock(side_effect=request)
	result = client.run(TagEditSession([str(path)]).documents)
	assert [album.id for album in result.albums] == release_ids[:5]
	assert len(result.remaining_albums) == 2
	assert not any(album.preview_loaded for album in updates[0].albums)
	assert all(album.preview_loaded for index, album in enumerate(result.albums) if index != failed_preview)
	if failed_preview is not None:
		assert result.albums[failed_preview].preview_error == "Temporary overload"
	assert [call.args[1] for call in client._request.call_args_list[1:]] == [
		"release/" + release_id for release_id in release_ids[:5]
	]
	assert path.read_bytes() == before
	client.fingerprint.assert_called_once()


def test_before_comparison_uses_current_pending_fields(editor: tuple) -> None:
	box, track = editor
	setup_lookup_popover(box, track)
	box.session.stage_main("title", "Pending title")
	box.session.stage_main("artist", "Pending artist")
	box.session.stage_main("tracknumber", "7/10")
	row = box._lookup_comparisons()[0]
	assert row.before == ("7", "Pending artist", "Pending title")
	assert row.after[0] == "01"
	assert row.after[2] == "One"
	assert box.session.documents[0].main_value("title") == "File title"
	assert track.title == "Stale database title"


def test_loaded_album_can_be_used_while_other_track_lists_are_loading(editor: tuple) -> None:
	box, track = editor
	setup_lookup_popover(box, track)
	box.lookup_running = True
	before = Path(track.fullpath).read_bytes()
	box.apply_lookup()
	assert not box.lookup_running
	assert box.lookup_cancel.is_set()
	assert not box.lookup_open
	assert box.boxes["title"].text == "One"
	assert Path(track.fullpath).read_bytes() == before
