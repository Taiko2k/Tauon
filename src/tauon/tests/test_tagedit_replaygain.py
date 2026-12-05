# Copyright © 2026, Tauon contributors

import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mutagen.id3 import ID3, TXXX

from tauon.t_modules import t_tagedit_ui
from tauon.t_modules.t_rgscan import Measurement, _native_key, integrated_loudness, replaygain_entries
from tauon.t_modules.t_tagedit import TagChanges, TagDocument, TagEditSession
from tauon.tests import test_tagedit as tag_fixtures

audio_files = tag_fixtures.audio_files
make_audio = tag_fixtures.make_audio
editor = tag_fixtures.editor

# ruff: noqa: SLF001


def test_gating_drops_silence_and_quiet_blocks() -> None:
	assert integrated_loudness([-120.0, -80.0]) is None
	assert integrated_loudness([-20.0, -20.0, -120.0]) == pytest.approx(-20.0)
	# -40 is more than 10 LU below the ungated mean, so the relative gate removes it
	assert integrated_loudness([-20.0, -20.0, -40.0]) == pytest.approx(-20.0)


@pytest.mark.parametrize("extension", ["mp3", "flac", "m4a", "wv"])
def test_entries_roundtrip_and_repeat_scan_is_clean(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	track, other = Measurement([-12.0] * 10, 1.2), Measurement([-6.0] * 10, 0.9)
	session = TagEditSession([str(path)])
	doc = session.documents[0]
	session.stage_tracks({doc.path: TagChanges(entries=replaygain_entries(doc, track, [track, other]))})
	session.write()
	written = TagDocument(path)
	values = {
		name: written.text_values(written.portable_key(_native_key(written, name)))
		for name in ("REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_TRACK_PEAK", "REPLAYGAIN_ALBUM_PEAK")
	}
	assert values == {
		"REPLAYGAIN_TRACK_GAIN": ["-6.00 dB"],
		"REPLAYGAIN_TRACK_PEAK": ["1.200000"],
		"REPLAYGAIN_ALBUM_PEAK": ["1.200000"],
	}
	assert replaygain_entries(written, track, [track, other]) == {}


def test_id3_lower_case_variant_is_replaced(make_audio: Callable) -> None:
	path = make_audio("mp3")
	tags = ID3(path)
	tags.add(TXXX(encoding=3, desc="replaygain_track_gain", text=["+9.00 dB"]))
	tags.save()
	doc = TagDocument(path)
	entries = replaygain_entries(doc, Measurement([-18.0], 0.5), [Measurement([-18.0], 0.5)])
	assert entries["TXXX:replaygain_track_gain"] == ""
	assert entries["TXXX:REPLAYGAIN_TRACK_GAIN"] == "0.00 dB"


def test_opus_gets_r128_and_loses_stale_replaygain(make_audio: Callable) -> None:
	path = make_audio("opus")
	doc = TagDocument(path)
	doc.set_entry("REPLAYGAIN_TRACK_GAIN", "+9.00 dB")
	doc.save()
	doc = TagDocument(path)
	entries = replaygain_entries(doc, Measurement([-20.0], 1.0), [Measurement([-20.0], 1.0)])
	assert entries["R128_TRACK_GAIN"] == str(-3 * 256)
	assert entries["R128_ALBUM_GAIN"] == str(-3 * 256)
	assert any(key.lower() == "replaygain_track_gain" and value == "" for key, value in entries.items())


@pytest.fixture
def rg_editor(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> tuple:
	box, track = editor
	box.tauon.test_ffmpeg = Mock(return_value=True)
	box.tauon.get_ffmpeg = Mock(return_value=Path("ffmpeg"))
	box.pctl.master_library = {1: track}

	def fake_measure(_ffmpeg: str, paths: list[Path], _cancel: object, progress: Callable) -> dict:
		for index, path in enumerate(paths, 1):
			progress(index, path)
		return {path: Measurement([-14.0] * 5, 0.8) for path in paths}

	monkeypatch.setattr(t_tagedit_ui, "measure_all", fake_measure)
	return box, track


def finish_scan(box: t_tagedit_ui.TransEditBox) -> None:
	deadline = time.monotonic() + 5
	while box.rg_result is None and time.monotonic() < deadline:
		time.sleep(0.01)
	box._finish_replaygain()


def test_missing_ffmpeg_stops_before_scanning(rg_editor: tuple) -> None:
	box, _track = rg_editor
	box.tauon.test_ffmpeg.return_value = False
	box.replaygain_scan()
	assert not box.rg_running


def test_scan_stages_pending_tags_without_writing(rg_editor: tuple) -> None:
	box, track = rg_editor
	before = Path(track.fullpath).read_bytes()
	box.replaygain_scan()
	assert box.rg_running
	finish_scan(box)
	assert not box.rg_running
	assert box.session.changed
	assert Path(track.fullpath).read_bytes() == before
	doc = box.session.effective_document(box.session.documents[0])
	assert doc.text_values(doc.portable_key("REPLAYGAIN_TRACK_GAIN")) == ["-4.00 dB"]
	assert "Write tags" in box.notice


def test_single_track_with_album_siblings_asks_first(rg_editor: tuple, make_audio: Callable) -> None:
	box, track = rg_editor
	box.session.stage_main("album", "Shared")
	sibling = SimpleNamespace(
		album="Shared", is_network=False, fullpath=str(make_audio("flac", "sibling"))
	)
	elsewhere = SimpleNamespace(album="Shared", is_network=False, fullpath="/elsewhere/track.flac")
	box.pctl.master_library = {1: track, 2: sibling, 3: elsewhere}
	box.replaygain_scan()
	assert not box.rg_running
	assert box.show_message.call_args.kwargs["mode"] == "confirm"
	assert "1 more tracks" in box.show_message.call_args.args[1]
	box.gui.message_box_confirm_callback(*box.gui.message_box_confirm_reference)
	assert box.rg_running
	finish_scan(box)


@pytest.fixture
def mixed_albums(rg_editor: tuple, make_audio: Callable) -> t_tagedit_ui.TransEditBox:
	box, _track = rg_editor
	second = make_audio("flac", "second")
	box.session = TagEditSession([*(str(doc.path) for doc in box.session.documents), str(second)])
	box.session.pending[box.session.documents[0].path] = TagChanges(main={"album": "One"})
	box._load_fields()
	box.tauon.show_choice = Mock()
	box.replaygain_scan()
	assert not box.rg_running
	return box


def test_mixed_albums_offer_three_choices(mixed_albums: t_tagedit_ui.TransEditBox) -> None:
	question, _detail, choices = mixed_albums.tauon.show_choice.call_args.args
	assert "different album" in question
	assert [label for label, _callback in choices] == ["Analyse as one album", "Track gain only", "Cancel"]
	assert choices[2][1] is None


@pytest.mark.parametrize(("choice", "album_tags"), [(0, True), (1, False)])
def test_mixed_album_choice_controls_album_tags(
	mixed_albums: t_tagedit_ui.TransEditBox, choice: int, album_tags: bool
) -> None:
	box = mixed_albums
	box.tauon.show_choice.call_args.args[2][choice][1]()
	finish_scan(box)
	for source in box.session.documents:
		doc = box.session.effective_document(source)
		assert doc.text_values(doc.portable_key("REPLAYGAIN_TRACK_GAIN")) == ["-4.00 dB"]
		assert (doc.text_values(doc.portable_key("REPLAYGAIN_ALBUM_GAIN")) is not None) == album_tags
	assert box.notice.startswith("ReplayGain" if album_tags else "Track ReplayGain")


def test_track_only_keeps_existing_album_tags(make_audio: Callable) -> None:
	path = make_audio("opus")
	doc = TagDocument(path)
	doc.set_entry("REPLAYGAIN_TRACK_GAIN", "+9.00 dB")
	doc.set_entry("REPLAYGAIN_ALBUM_GAIN", "+1.00 dB")
	doc.save()
	entries = replaygain_entries(TagDocument(path), Measurement([-20.0], 1.0), None)
	assert entries["R128_TRACK_GAIN"] == str(-3 * 256)
	assert "R128_ALBUM_GAIN" not in entries
	assert {key.lower(): value for key, value in entries.items() if value == ""} == {"replaygain_track_gain": ""}


def test_closing_cancels_a_running_scan(rg_editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, _track = rg_editor
	monkeypatch.setattr(t_tagedit_ui, "measure_all", lambda *_args: time.sleep(0.2) or {})
	box.replaygain_scan()
	cancel = box.rg_cancel
	box._close()
	assert cancel.is_set()
	assert not box.rg_running
	time.sleep(0.3)
	assert box.rg_result is None
