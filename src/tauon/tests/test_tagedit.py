# Copyright © 2026, Tauon contributors

import io
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import mutagen
import pytest
from mutagen.id3 import APIC, COMM, POPM, SYLT, TPE1, TXXX, USLT
from PIL import Image

from tauon.t_modules import t_tagedit
from tauon.t_modules.t_tagedit import TagDocument, TagEditSession


@pytest.fixture(scope="module")
def audio_files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("ffmpeg is needed to generate real audio containers")
	folder = tmp_path_factory.mktemp("audio")
	files = {}
	for extension in ("mp3", "flac", "ogg", "opus", "m4a", "wv", "wav", "aiff"):
		path = folder / f"sample.{extension}"
		codec = ["-c:a", "vorbis", "-strict", "experimental"] if extension == "ogg" else []
		subprocess.run(
			[
				ffmpeg,
				"-loglevel",
				"error",
				"-f",
				"lavfi",
				"-i",
				"anullsrc=r=44100:cl=stereo",
				"-t",
				"0.1",
				"-y",
				*codec,
				str(path),
			],
			check=True,
		)
		files[extension] = path
	return files


@pytest.fixture
def make_audio(audio_files: dict[str, Path], tmp_path: Path):
	def make(extension: str, name: str = "track") -> Path:
		path = tmp_path / f"{name}.{extension}"
		shutil.copy2(audio_files[extension], path)
		return path

	return make


def cover(colour: str = "red") -> bytes:
	output = io.BytesIO()
	Image.new("RGB", (8, 8), colour).save(output, "PNG")
	return output.getvalue()


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv", "wav", "aiff"])
def test_actual_container_roundtrip_and_delete(make_audio, extension: str) -> None:
	path = make_audio(extension)
	session = TagEditSession([str(path)])
	session.main_changes = {
		"title": "Title",
		"artist": "Artist",
		"albumartist": "Album Artist",
		"album": "Album",
		"date": "2024",
		"originaldate": "1999",
		"tracknumber": "3/12",
		"discnumber": "2/3",
		"genre": "Rock",
		"rating": "7",
	}
	unsynced, synced = session.documents[0].lyric_defaults()
	session.entry_changes = {
		"custom note": "one\ntwo",
		unsynced: "Verse one\nVerse two",
		synced: "[00:01.230]Hello\n[00:02.000]World",
	}
	session.art_changed, session.art_data = True, cover()
	assert session.write() == 1
	doc = TagDocument(path)
	for field, value in session.main_changes.items():
		assert doc.main_value(field) == value
	assert doc.entries()[doc.resolve_key("custom note")].value == "one\ntwo"
	assert doc.entries()[unsynced].value == "Verse one\nVerse two"
	assert doc.entries()[synced].value == "[00:01.230]Hello\n[00:02.000]World"
	assert doc.artwork() == [cover()]
	session = TagEditSession([str(path)])
	session.main_changes = dict.fromkeys(t_tagedit.MAIN_FIELDS, "")
	session.entry_changes = {"custom note": "", unsynced: "", synced: ""}
	session.art_changed, session.art_data = True, None
	session.write()
	doc = TagDocument(path)
	assert all(doc.key_for(field) not in doc.tags for field in t_tagedit.MAIN_FIELDS)
	assert doc.resolve_key("custom note") not in doc.tags
	assert unsynced not in doc.tags
	assert synced not in doc.tags
	assert doc.artwork() == []


def test_selection_preserves_different_unedited_values(make_audio) -> None:
	paths = [make_audio("mp3", "one"), make_audio("flac", "two"), make_audio("m4a", "three")]
	for index, path in enumerate(paths):
		doc = TagDocument(path)
		doc.set_main("title", str(index))
		doc.set_main("tracknumber", f"{index + 1}/12")
		doc.set_entry("custom note", f"note {index}")
		doc.save()
	session = TagEditSession(list(map(str, paths)))
	assert session.common_main("title") is None
	session.main_changes = {"album": "Shared", "genre": ""}
	session.entry_changes = {"TXXX:custom note": "shared note", "SYLT::eng": "[00:00.000]Line"}
	session.write()
	for index, path in enumerate(paths):
		doc = TagDocument(path)
		assert doc.main_value("title") == str(index)
		assert doc.main_value("tracknumber") == f"{index + 1}/12"
		assert doc.main_value("album") == "Shared"
		assert doc.entries()[doc.resolve_key("custom note")].value == "shared note"
		assert doc.entries()[doc.lyric_defaults()[1]].value == "[00:00.000]Line"


def test_id3_v23_preserves_unedited_frames_and_language(make_audio) -> None:
	path = make_audio("mp3")
	audio = mutagen.File(path)
	audio.tags.add(TPE1(encoding=1, text=["One", "Two"]))
	audio.tags.add(COMM(encoding=1, desc="review", lang="fra", text=["Unchanged"]))
	audio.tags.add(USLT(encoding=1, desc="translation", lang="fra", text="Before"))
	audio.tags.add(TXXX(encoding=1, desc="Private", text=["Original"]))
	audio.tags.add(APIC(mime="image/png", type=3, data=cover()))
	audio.save(v2_version=3, v23_sep=None)
	doc = TagDocument(path)
	session = TagEditSession([str(path)])
	session.main_changes = {"title": "New", "date": "2024", "originaldate": "1999"}
	session.entry_changes = {"USLT:translation:fra": "After"}
	session.write()
	after = TagDocument(path)
	assert after.tags.version == (2, 3, 0)
	assert after.tags["TYER"].text == ["2024"]
	assert after.tags["TORY"].text == ["1999"]
	assert after.tags["USLT:translation:fra"].text == "After"
	assert after.tags["USLT:translation:fra"].lang == "fra"
	assert after.tags["COMM:review:fra"] == doc.tags["COMM:review:fra"]
	assert after.tags["APIC:"] == doc.tags["APIC:"]
	assert after.tags["TXXX:Private"] == doc.tags["TXXX:Private"]
	assert after.tags["TPE1"].text == doc.tags["TPE1"].text


def test_changed_file_aborts_all_writes(make_audio) -> None:
	paths = [make_audio("flac", "one"), make_audio("flac", "two")]
	session = TagEditSession(list(map(str, paths)))
	session.main_changes = {"title": "Changed"}
	doc = TagDocument(paths[1])
	doc.set_main("album", "External edit")
	doc.save()
	before = [path.read_bytes() for path in paths]
	with pytest.raises(ValueError, match="changed since opening"):
		session.write()
	assert [path.read_bytes() for path in paths] == before
	assert not list(paths[0].parent.glob(".tauon-*"))


def test_commit_failure_restores_original_files(make_audio, monkeypatch: pytest.MonkeyPatch) -> None:
	paths = [make_audio("flac", "one"), make_audio("flac", "two")]
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.main_changes = {"title": "Changed"}
	replace = t_tagedit.os.replace

	def fail_second(source, destination):
		if destination == paths[1] and Path(source).name.startswith(".tauon-tags-"):
			raise OSError("Simulated commit error")
		return replace(source, destination)

	monkeypatch.setattr(t_tagedit.os, "replace", fail_second)
	with pytest.raises(OSError, match="Simulated"):
		session.write()
	assert [path.read_bytes() for path in paths] == before
	assert not list(paths[0].parent.glob(".tauon-*"))


def test_invalid_batch_value_leaves_every_file_untouched(make_audio) -> None:
	paths = [make_audio("flac", "one"), make_audio("mp3", "two")]
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.main_changes = {"tracknumber": "bad"}
	with pytest.raises(ValueError, match="Track and disc"):
		session.write()
	assert [path.read_bytes() for path in paths] == before


def test_rating_clear_removes_popm_and_fmps(make_audio) -> None:
	path = make_audio("mp3")
	doc = TagDocument(path)
	doc.tags.add(POPM(email="user", rating=196, count=12))
	doc.save()
	session = TagEditSession([str(path)])
	assert session.common_main("rating") == "8"
	session.main_changes = {"rating": ""}
	session.write()
	assert not TagDocument(path).tags.getall("POPM")


def test_unknown_id3_frames_are_visible_and_preserved(make_audio) -> None:
	path = make_audio("mp3")
	doc = TagDocument(path)
	frame = b"ZZZZ\x00\x00\x00\x05\x00\x00hello"
	doc.tags.unknown_frames.append(frame)
	doc.save()
	session = TagEditSession([str(path)])
	entries = session.entries(False)
	assert any(entry.key.startswith("Unknown frame ZZZZ") and not entry.editable for entry in entries)
	session.main_changes = {"title": "Changed"}
	session.write()
	assert TagDocument(path).tags.unknown_frames == [frame]


def test_ape_long_custom_keys_and_multiple_artists_rescan_correctly(make_audio) -> None:
	from tauon.t_modules.t_tagscan import Ape

	path = make_audio("wv")
	session = TagEditSession([str(path)])
	session.main_changes = {"artist": "One; Two", "albumartist": "Band; Guest", "genre": "Rock; Folk", "title": "Title"}
	session.entry_changes = {"x" * 200: "value"}
	session.write()
	with Ape(str(path)) as audio:
		audio.read()
		assert audio.artist == "One; Two"
		assert audio.artists == ["One", "Two"]
		assert audio.album_artist == "Band; Guest"
		assert audio.album_artists == ["Band", "Guest"]
		assert audio.genres == ["Rock", "Folk"]
		assert audio.title == "Title"


def test_frame_timed_lyrics_and_binary_tags_are_read_only(make_audio) -> None:
	path = make_audio("mp3")
	doc = TagDocument(path)
	doc.tags.add(SYLT(lang="eng", desc="frames", format=1, text=[("Line", 10)]))
	doc.tags.add(APIC(mime="image/png", data=cover()))
	doc.save()
	doc = TagDocument(path)
	assert not doc.entries()["SYLT:frames:eng"].editable
	assert not doc.entries()["APIC:"].editable
	with pytest.raises(ValueError, match="binary or structured"):
		doc.set_entry("SYLT:frames:eng", "[00:01.000]Line")


@pytest.mark.parametrize("extension", ["mp3", "flac", "m4a", "wv"])
def test_friendly_names_and_four_character_custom_fields(make_audio, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.set_entry("composer", "Composer")
	doc.set_entry("isrc", "GBABC2400001")
	doc.set_entry("bpm", "120")
	doc.set_entry("MOOD", "Calm")
	doc.save()
	after = TagDocument(path)
	for key, value in (("composer", "Composer"), ("isrc", "GBABC2400001"), ("MOOD", "Calm")):
		assert after.entries()[after.resolve_key(key)].value == value
	assert (
		after.tags[after.resolve_key("bpm")] == [120]
		if extension == "m4a"
		else after.entries()[after.resolve_key("bpm")].value == "120"
	)


def test_mixed_empty_value_can_be_left_unedited_or_explicitly_deleted(editor) -> None:
	box, track = editor
	from tauon.t_modules.t_tagedit import TagEntry

	box._select_row(TagEntry("custom note", "<Multiple values>"))
	assert not box._row_dirty()
	assert box._flush_fields()
	assert not box.session.changed
	box.session.edit_values("custom note", [])
	assert not box.session.changed


def test_misc_custom_fields_remain_in_the_table_after_staging(editor) -> None:
	box, track = editor
	from tauon.t_modules.t_tagedit import TagEntry

	box._select_row(TagEntry("custom note", ""))
	box.row_box.set_text("Custom value")
	assert box._flush_fields()
	assert any(entry.key == "custom note" and entry.value == "Custom value" for entry in box.session.entries(False))


@pytest.fixture
def editor(make_audio):
	from tauon.t_modules import t_main
	from tauon.t_modules.t_enums import PlayingState
	from tauon.t_modules.t_tagedit_ui import TransEditBox

	path = make_audio("flac")
	doc = TagDocument(path)
	doc.set_main("title", "File title")
	doc.set_main("date", "2024")
	doc.set_main("originaldate", "1999")
	doc.save()
	track = t_main.TrackClass()
	track.index = 1
	track.title = "Stale database title"
	track.fullpath, track.filename = str(path), path.name
	track.parent_folder_path = str(path.parent)
	track.format = "FLAC"
	gui = SimpleNamespace(
		scale=1,
		window_size=[780, 600],
		shift_selection=[],
		write_tag_in_progress=False,
		box_over=False,
		request_frame=Mock(),
		request_tracklist_redraw=Mock(),
		level_2_click=False,
		message_box=False,
		ext_drop_mode=False,
		album_artist_dict={},
		album_year_dict={},
	)
	inp = SimpleNamespace(
		mouse_click=False,
		key_return_press=False,
		key_tab_press=False,
		key_shift_down=False,
		key_shiftr_down=False,
		key_ctrl_down=False,
		key_rctrl_down=False,
		key_esc_press=False,
		mouse_position=[0, 0],
		view_window=None,
	)
	owner = object.__new__(t_main.Tauon)
	owner.gui, owner.inp = gui, inp
	owner.pctl = SimpleNamespace(
		default_playlist=[1],
		playing_state=PlayingState.STOPPED,
		queue_step=0,
		selected_in_playlist=0,
		selected_ready=lambda: True,
		get_track=lambda index: track,
		notify_database_changed=Mock(),
		track_queue=[],
	)
	owner.ddt = Mock()
	owner.ddt.get_text_w.return_value = 100
	owner.draw_rating_widget = Mock()
	owner.draw = Mock()
	owner.draw.button.return_value = False
	owner.draw.dropdown.return_value = False
	owner.bag = SimpleNamespace(loaded_asset_dc={"tag-undo.png": Mock(w=16, h=16), "tag-trash.png": Mock(w=16, h=16)})
	owner.colours = t_main.ColoursClass()
	owner.colours.post_config()
	owner.coll = lambda rect: False
	owner.fields = Mock()
	owner.window_size = gui.window_size
	owner.t_window = None
	owner.aero = SimpleNamespace(active=False)
	owner.prefs = SimpleNamespace(
		artist_joiner="; ",
		artist_split_separators=[";"],
		rename_tracks_template="<title>.<ext>",
		rating_whole_stars=False,
	)
	owner.rename_files = Mock(text="<title>.<ext>")
	owner.renderer = None
	owner.show_message = Mock()
	owner.bg_save = Mock()
	owner.star_store = Mock()
	owner.star_store.full_get.return_value = None
	owner.album_art_gen = Mock()
	owner.formats = SimpleNamespace(GME=[], MOD=[], VID=[], colours={})
	owner.gme, owner.mpt = None, None
	for cache in ("search_string_cache", "search_dia_string_cache", "search_field_cache", "search_dia_field_cache"):
		setattr(owner, cache, {1: "stale"})
	box = TransEditBox(owner)
	box.activate()
	box.load_thread.join(timeout=5)
	assert not box.load_thread.is_alive()
	box._finish_loading()
	for text_box in box.boxes.values():
		text_box.draw = Mock()
	box.new_key.draw = Mock()
	box.row_box.draw = Mock(return_value=0)
	box.scope_filter.draw = Mock()
	return box, track


def test_editor_ignores_database_and_reads_separate_dates(editor) -> None:
	box, track = editor
	assert box.active
	assert box.boxes["title"].text == "File title"
	assert box.boxes["date"].text == "2024"
	assert box.boxes["originaldate"].text == "1999"
	assert track.title == "Stale database title"
	box.show_message.assert_not_called()


def test_enter_does_not_stage_or_write_fields(editor) -> None:
	box, track = editor
	before = Path(track.fullpath).read_bytes()
	box.boxes["title"].set_text("Edited")
	box.boxes["album"].set_text("Still typing")
	box.inp.key_return_press = True
	box.render()
	assert not box.session.changed
	assert track.title == "Stale database title"
	assert Path(track.fullpath).read_bytes() == before
	assert box.inp.key_return_press
	assert not any("Ready" in call.args[0] for call in box.draw.button.call_args_list)


def test_successful_save_rescans_database_and_preserves_local_state(editor) -> None:
	box, track = editor
	track.skips, track.lfm_scrobbles, track.position = 3, 7, 14
	box.session.main_changes = {
		"title": "Written",
		"label": "Record Label",
		"date": "2025",
		"rating": "7",
		"tracknumber": "3/12",
		"discnumber": "2/3",
	}
	box.write_result = (box.session.write(), None)
	box._finish_write()
	assert track.title == "Written"
	assert track.label == "Record Label"
	assert track.date == "1999"
	assert track.rdat == "2025"
	assert track.track_number == "3"
	assert track.track_total == "12"
	assert track.disc_number == "2"
	assert track.disc_total == "3"
	assert track.FMPS_Rating == 0.7
	assert (track.skips, track.lfm_scrobbles, track.position) == (3, 7, 14)
	box.tauon.star_store.set_rating.assert_called_once_with(1, 7)
	box.tauon.bg_save.assert_called_once()
	assert not box.session.changed


def test_failed_save_never_updates_database_and_releases_lock(editor) -> None:
	box, track = editor
	box.gui.write_tag_in_progress = True
	box.write_result = (0, "Disk full")
	box._finish_write()
	assert track.title == "Stale database title"
	assert not box.gui.write_tag_in_progress
	box.tauon.bg_save.assert_not_called()
	box.show_message.assert_called_once_with("Could not write tags", "Disk full", mode="error")


@pytest.mark.parametrize("size", [(780, 600), (560, 330), (1120, 660)])
@pytest.mark.parametrize("tab", [0, 1, 2])
def test_editor_controls_fit_supported_window_sizes(editor, size: tuple[int, int], tab: int) -> None:
	box, track = editor
	box.window_size[:] = size
	box.tab = tab
	if size == (1120, 660):
		box.gui.scale = 2
	box.render()
	for call in box.fields.add.call_args_list:
		x, y, width, height = call.args[0]
		assert 0 <= x and x + width <= size[0]
		assert 0 <= y and y + height <= size[1]
	for call in box.draw.button.call_args_list:
		label, x, y = call.args[:3]
		assert 0 <= x < size[0], label
		assert 0 <= y < box.editor_bottom, label


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv", "wav", "aiff"])
def test_written_lyrics_and_rating_are_visible_to_library_scanner(make_audio, extension: str) -> None:
	from tauon.t_modules import t_main

	path = make_audio(extension)
	session = TagEditSession([str(path)])
	session.main_changes = {"date": "2024", "originaldate": "1999", "rating": "6"}
	unsynced, synced = session.documents[0].lyric_defaults()
	session.entry_changes = {unsynced: "First\nSecond", synced: "[00:01.000]First\n[00:02.000]Second"}
	session.write()
	owner = object.__new__(t_main.Tauon)
	owner.formats = SimpleNamespace(GME=[], MOD=[], VID=[])
	owner.gme, owner.mpt = None, None
	owner.prefs = SimpleNamespace(artist_joiner="; ", artist_split_separators=[";"])
	owner.star_store = Mock()
	owner.pctl = SimpleNamespace(track_queue=[])
	track = t_main.TrackClass()
	track.fullpath, track.filename, track.parent_folder_path = str(path), path.name, str(path.parent)
	owner.tag_scan(track)
	assert track.lyrics == "First\nSecond"
	assert track.synced == "[00:01.000]First\n[00:02.000]Second"
	assert track.FMPS_Rating == 0.6
	assert track.date == "1999"
	assert track.rdat == "2024"


@pytest.mark.parametrize("raw", [["N/A"], ["0.8", "0.6"], ["nan"], ["inf"], ["100"], ["-1"]])
def test_unreadable_fmps_rating_reads_as_empty(make_audio, raw: list[str]) -> None:
	path = make_audio("flac")
	audio = mutagen.File(path)
	audio["fmps_rating"] = raw
	audio.save()
	session = TagEditSession([str(path)])
	assert session.common_main("rating") == ""


def test_fmps_rating_with_a_decimal_comma_is_read(make_audio) -> None:
	path = make_audio("flac")
	audio = mutagen.File(path)
	audio["fmps_rating"] = "0,8"
	audio.save()
	assert TagEditSession([str(path)]).common_main("rating") == "8"


def test_editing_another_field_keeps_an_unreadable_rating(make_audio) -> None:
	path = make_audio("flac")
	audio = mutagen.File(path)
	audio["fmps_rating"] = "N/A"
	audio.save()
	session = TagEditSession([str(path)])
	session.main_changes = {"title": "New title"}
	session.write()
	saved = mutagen.File(path)
	assert saved["title"] == ["New title"]
	assert saved["fmps_rating"] == ["N/A"]
