# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

import copy
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import mutagen
import pytest
from mutagen.id3 import APIC, CHAP, COMM, TDAT, TDRC, TIME, TORY, TPE1, TSIZ, TYER, USLT

from tauon.t_modules import t_tagedit_ui
from tauon.t_modules.t_tagedit import TagChanges, TagDocument, TagEditSession, TagEntry
from tauon.tests import test_tagedit as tag_fixtures

audio_files = tag_fixtures.audio_files
make_audio = tag_fixtures.make_audio
editor = tag_fixtures.editor


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
def test_value_lists_roundtrip_without_delimiter_parsing(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	session = TagEditSession([str(path)])
	values = ["Artist; Name", "Line one\nLine two", "Guest", "Guest"]
	session.edit_values("artist", values, main=True)
	session.edit_values("custom note", values)
	session.write()
	doc = TagDocument(path)
	assert doc.text_values(doc.key_for("artist")) == values
	assert doc.text_values(doc.resolve_key("custom note")) == values


def test_bulk_append_remove_and_empty_replace_preserve_individual_lists(make_audio: Callable) -> None:
	paths = [make_audio("ogg", "one"), make_audio("flac", "two")]
	for path, values in zip(paths, (["A", "A", "B"], ["B", "C"]), strict=True):
		doc = TagDocument(path)
		doc.set_main("artist", values)
		doc.save()
	session = TagEditSession(list(map(str, paths)))
	assert session.common_values("artist", main=True) is None
	session.edit_values("artist", ["D", "D"], main=True, mode="append")
	session.edit_values("artist", ["B"], main=True, mode="remove")
	assert session.effective_document(session.documents[0]).text_values("artist") == ["A", "A", "D", "D"]
	assert session.effective_document(session.documents[1]).text_values("artist") == ["C", "D", "D"]
	session.write()
	session = TagEditSession(list(map(str, paths)))
	session.edit_values("artist", [], main=True)
	session.write()
	assert all("artist" not in TagDocument(path).tags for path in paths)


def test_lists_with_identical_flat_display_are_still_mixed(make_audio: Callable) -> None:
	paths = [make_audio("ogg", "one"), make_audio("ogg", "two")]
	for path, values in zip(paths, (["A; B", "C"], ["A", "B; C"]), strict=True):
		doc = TagDocument(path)
		doc.set_main("artist", values)
		doc.save()
	session = TagEditSession(list(map(str, paths)))
	assert session.documents[0].main_value("artist") == session.documents[1].main_value("artist")
	assert session.common_main("artist") is None


@pytest.mark.parametrize("extension", ["mp3", "flac", "m4a", "wv"])
@pytest.mark.parametrize("main", [True, False])
def test_manual_artist_edit_preserves_artist_ids_and_credits(make_audio: Callable, extension: str, main: bool) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.set_main("artist", ["A", "B"])
	for key in (
		"musicbrainz_artistid",
		"artist_credit",
		"musicbrainz_albumartistid",
		"albumartist_credit",
		"musicbrainz_albumid",
	):
		doc.set_entry(key, ["existing"])
	doc.save()
	session = TagEditSession([str(path)])
	session.edit_values("artist", ["Corrected"], main=main)
	session.write()
	after = TagDocument(path)
	assert after.text_values(after.key_for("artist")) == ["Corrected"]
	assert all(
		after.text_values(after.resolve_key(key)) == ["existing"]
		for key in (
			"musicbrainz_artistid",
			"artist_credit",
			"musicbrainz_albumartistid",
			"albumartist_credit",
			"musicbrainz_albumid",
		)
	)


def test_main_and_native_edits_respect_latest_change(make_audio: Callable) -> None:
	path = make_audio("flac")
	session = TagEditSession([str(path)])
	session.stage_tracks({path: TagChanges(entries={"artist": ["Old native"]})})
	session.edit_values("artist", ["Main change"], main=True)
	assert session.common_values("artist", main=True) == ["Main change"]
	session.edit_values("artist", ["New native"])
	assert session.common_values("artist", main=True) == ["New native"]


@pytest.mark.parametrize("extension", ["mp3", "wav", "aiff"])
def test_id3_upgrade_is_staged_and_preserves_native_frames(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	audio = mutagen.File(path)
	if audio.tags is None:
		audio.add_tags()
	frames = [
		TPE1(encoding=1, text=["One", "Two"]),
		COMM(encoding=1, desc="review", lang="fra", text=["Keep"]),
		USLT(encoding=1, desc="translation", lang="fra", text="Lyrics\nline"),
		APIC(mime="image/png", type=3, data=tag_fixtures.cover()),
	]
	for frame in frames:
		audio.tags.add(frame)
	audio.tags.add(TYER(encoding=1, text=["2024"]))
	audio.tags.add(TDAT(encoding=1, text=["2312"]))
	audio.tags.add(TIME(encoding=1, text=["1430"]))
	audio.tags.add(TORY(encoding=1, text=["1999"]))
	audio.save(v2_version=3, v23_sep=None)
	before = path.read_bytes()
	session = TagEditSession([str(path)])
	assert session.upgrade_id3() == (1, 0)
	assert path.read_bytes() == before
	assert session.common_main("date") == "2024-12-23 14:30:00"
	session.edit_values("artist", ["One", "Two", "Three"], main=True)
	session.write()
	doc = TagDocument(path)
	assert doc.tags.version == (2, 4, 0)
	assert str(doc.tags["TDOR"]) == "1999"
	assert doc.tags["TPE1"].text == ["One", "Two", "Three"]
	assert all(doc.tags[frame.HashKey] == frame for frame in frames[1:])


def test_id3_upgrade_skips_native_formats_and_already_v24(make_audio: Callable) -> None:
	paths = [make_audio("mp3"), make_audio("flac"), make_audio("ogg"), make_audio("m4a")]
	session = TagEditSession(list(map(str, paths)))
	assert session.upgrade_id3() == (0, 3)
	assert not session.changed


@pytest.mark.parametrize("unsafe", ["discarded", "unknown", "date-conflict", "orphan-time", "chapter"])
def test_unsafe_upgrade_keeps_entire_batch_unchanged(make_audio: Callable, unsafe: str) -> None:
	paths = [make_audio("mp3", "safe"), make_audio("mp3", "unsafe")]
	for path in paths:
		audio = mutagen.File(path)
		audio.save(v2_version=3)
	session = TagEditSession(list(map(str, paths)))
	tags = session.documents[1].tags
	if unsafe == "unknown":
		tags.unknown_frames.append(b"ZZZZ\x00\x00\x00\x05\x00\x00hello")
	elif unsafe == "date-conflict":
		tags.add(TYER(text=["2024"]))
		tags.add(TDAT(text=["2312"]))
		tags.add(TDRC(text=["2024-01-01"]))
	elif unsafe == "orphan-time":
		tags.add(TYER(text=["2024"]))
		tags.add(TIME(text=["1430"]))
	elif unsafe == "chapter":
		tags.add(CHAP(element_id="chapter", start_time=0, end_time=100, sub_frames=[TSIZ(text=["123"])]))
	else:
		tags.add(TSIZ(text=["123"]))
	before = copy.deepcopy(session.pending)
	files = [path.read_bytes() for path in paths]
	with pytest.raises(ValueError, match=r"discard|conflict|translate|unknown"):
		session.upgrade_id3()
	assert session.pending == before
	assert [path.read_bytes() for path in paths] == files


def test_write_collects_main_and_multiline_misc_drafts(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, track = editor
	box.boxes["artist"].set_text("Artist; literal name")
	box._select_row(TagEntry("custom", ""))
	box.row_box.set_text("First\nsecond")
	box.boxes["title"].set_text("New title")
	monkeypatch.setattr(t_tagedit_ui, "shooter", lambda operation: operation())
	box.write()
	assert box.write_result == (1, None)
	doc = TagDocument(Path(track.fullpath))
	assert doc.text_values("artist") == ["Artist; literal name"]
	assert doc.text_values("custom") == ["First\nsecond"]
	assert doc.main_value("title") == "New title"
	assert track.title == "Stale database title"


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
def test_misc_repeated_key_appends_and_edits_individual_values(
	editor: tuple, make_audio: Callable, extension: str
) -> None:
	box, _track = editor
	path = make_audio(extension, "multiple-custom")
	box.session = TagEditSession([str(path)])
	box.tab = 1
	box._load_fields()
	for text in ("First\nline", "Guest", "Guest"):
		box._add_misc_key("custom note")
		box.row_box.set_text(text)
		assert box._flush_fields()
		assert len([row for row in box._misc_rows() if row.value_index == -1]) == 1
		assert len([row for row in box._misc_rows() if "custom note" in row.key]) == (
			len(box.session.common_values(box.row_key))
		)
		box.row_key = None
	rows = [row for row in box._misc_rows() if "custom note" in row.key]
	assert [row.value for row in rows] == ["First\nline", "Guest", "Guest"]
	box._select_row(rows[1])
	box.row_box.set_text("Changed")
	assert box._flush_fields()
	box.row_box.set_text("")
	assert box._flush_fields()
	box.row_box.set_text("Reinserted")
	assert box._flush_fields()
	doc = box.session.effective_document(box.session.documents[0])
	assert doc.text_values(doc.resolve_key("custom note")) == ["First\nline", "Reinserted", "Guest"]
	assert box.session.write() == 1
	doc = TagDocument(path)
	assert doc.text_values(doc.resolve_key("custom note")) == ["First\nline", "Reinserted", "Guest"]


def test_misc_append_preserves_each_files_existing_list(editor: tuple, make_audio: Callable) -> None:
	box, _track = editor
	paths = [make_audio("flac", name) for name in ("one-custom", "two-custom")]
	for path, values in zip(paths, (["A", "A", "B"], ["X"]), strict=True):
		doc = TagDocument(path)
		doc.set_entry("custom", values)
		doc.save()
	box.session = TagEditSession(list(map(str, paths)))
	box.tab = 1
	box._load_fields()
	box._add_misc_key("CUSTOM")
	box.row_box.set_text("Added")
	assert box._flush_fields()
	box.row_box.set_text("Edited addition")
	assert box._flush_fields()
	assert [row.value for row in box._misc_rows() if row.key == "custom"] == ["Edited addition"]
	box.row_key = None
	assert [row.value for row in box._misc_rows() if row.key == "custom"] == ["<Multiple values>"]
	assert box.session.effective_document(box.session.documents[0]).text_values("custom") == [
		"A",
		"A",
		"B",
		"Edited addition",
	]
	assert box.session.effective_document(box.session.documents[1]).text_values("custom") == ["X", "Edited addition"]
	assert TagDocument(paths[0]).text_values("custom") == ["A", "A", "B"]


def test_misc_edit_leaves_files_without_matching_value_untouched(editor: tuple, make_audio: Callable) -> None:
	box, _track = editor
	paths = [make_audio("flac", name) for name in ("with-custom", "without-custom")]
	doc = TagDocument(paths[0])
	doc.set_entry("custom", ["One", "Two"])
	doc.save()
	box.session = TagEditSession(list(map(str, paths)))
	box.tab = 1
	box._load_fields()
	box._select_row(next(row for row in box._misc_rows() if row.key == "custom" and row.value_index == 1))
	box.row_box.set_text("First edit")
	assert box._flush_fields()
	box.row_box.set_text("Second edit")
	assert box._flush_fields()
	assert box.session.effective_document(box.session.documents[0]).text_values("custom") == ["One", "Second edit"]
	assert box.session.effective_document(box.session.documents[1]).text_values("custom") is None


def test_misc_selecting_later_row_after_deletion_keeps_selected_value(editor: tuple) -> None:
	box, _track = editor
	box.tab = 1
	box.session.edit_values("custom", ["One", "Two", "Three"])
	rows = box._misc_rows()
	box._select_row(next(row for row in rows if row.key == "custom" and row.value_index == 0))
	box.row_box.set_text("")
	box._select_row(next(row for row in rows if row.key == "custom" and row.value_index == 2))
	assert box.row_box.text == "Three"
	box.row_box.set_text("Changed third")
	assert box._flush_fields()
	assert box.session.common_values("custom") == ["Two", "Changed third"]


def test_misc_has_no_value_button_and_adding_structured_key_edits_whole_value(
	editor: tuple, make_audio: Callable
) -> None:
	box, _track = editor
	path = make_audio("m4a", "structured-custom")
	doc = TagDocument(path)
	doc.set_entry("tmpo", "120")
	doc.save()
	box.session = TagEditSession([str(path)])
	box.tab = 1
	box._load_fields()
	box._add_misc_key("tmpo")
	assert box.row_value_slots is None
	assert box.row_box.text == "[120]"
	box.draw.button.reset_mock()
	box.render()
	assert not any(call.args[0] == "+1" for call in box.draw.button.call_args_list)
	box._add_misc_key("custom text")
	box.row_box.set_text("Value")
	box.draw.button.reset_mock()
	box.render()
	assert not any(call.args[0] == "+1" for call in box.draw.button.call_args_list)


def test_misc_add_single_value_id3_frame_keeps_whole_value(editor: tuple, make_audio: Callable) -> None:
	box, _track = editor
	path = make_audio("mp3", "url-frame")
	doc = TagDocument(path)
	doc.set_entry("WXXX:website", "https://example.com/artist")
	doc.save()
	box.session = TagEditSession([str(path)])
	box.tab = 1
	box._load_fields()
	box._add_misc_key("WXXX:website")
	assert box.row_value_index is None
	assert box.row_box.text == "https://example.com/artist"
	assert "one value" in box.notice
	assert not box.session.changed


def test_untouched_mixed_fields_stay_mixed_after_collecting_another_field(editor: tuple, make_audio: Callable) -> None:
	box, track = editor
	other = make_audio("flac", "other")
	box.session = TagEditSession([track.fullpath, str(other)])
	box._load_fields()
	box.boxes["album"].set_text("Shared")
	assert box._flush_fields()
	assert box.effective["title"] is None
	assert box.boxes["title"].text == ""
	box.select_track(0)
	assert box.boxes["title"].text == "File title"


def test_rating_widget_only_changes_editor_draft(editor: tuple) -> None:
	from tauon.t_modules import t_main  # noqa: PLC0415

	box, track = editor
	owner = box.tauon
	owner.gui.star_row_icon = SimpleNamespace(w=14, render=Mock(), render_run=Mock())
	owner.gui.star_half_row_icon = SimpleNamespace(render=Mock())
	owner.coll = lambda _rect: True
	owner.inp.mouse_position = [149, 100]
	owner.inp.mouse_click = True
	changed = Mock()
	t_main.Tauon.draw_rating_widget(owner, 100, 100, track, rating=2, on_change=changed)
	changed.assert_called_once_with(7)
	owner.star_store.get_rating.assert_not_called()
	owner.star_store.set_rating.assert_not_called()
	owner.bg_save.assert_not_called()


@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
def test_native_tools_menu_opens_inline_and_closes_global_menu_state(
	editor: tuple, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], scale: int
) -> None:
	from tauon.t_modules import t_main  # noqa: PLC0415

	box, _track = editor
	box.window_size[:] = size
	box.gui.scale = scale
	box.tauon.bag = SimpleNamespace(loaded_asset_dc={})
	box.gui.panelY = 0
	box.inp.to_screen = lambda x, y: (x, y)
	monkeypatch.setattr(t_main, "asset_loader", Mock(return_value=None))
	monkeypatch.setattr(t_main.Menu, "instances", [])
	monkeypatch.setattr(t_main.Menu, "active", False)
	box.open_tools(size[0] - 20, 90 * scale)
	assert box.tools_menu.active
	assert t_main.Menu.active
	assert not box.tools_menu.use_popup
	box.inp.key_esc_press = True
	box.render()
	assert box.active
	assert not box.tools_menu.active
	assert not t_main.Menu.active


@pytest.mark.parametrize(("size", "scale"), [((560, 330), 1), ((1120, 660), 2)])
@pytest.mark.parametrize("lyrics", [False, True])
def test_small_window_row_editor_does_not_overlap_footer(
	editor: tuple, size: tuple[int, int], scale: int, lyrics: bool
) -> None:
	box, _track = editor
	box.window_size[:] = size
	box.gui.scale = scale
	box.tab = 1
	box._select_row(TagEntry("unsyncedlyrics" if lyrics else "custom", "", lyrics=lyrics))
	box.render()
	call = box.row_box.draw.call_args
	assert call.args[1] + call.kwargs["height"] < box.editor_bottom - 54 * scale
	assert call.kwargs["height"] >= 14 * scale


@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
def test_popovers_fit_and_block_underlying_fields(editor: tuple, size: tuple[int, int], scale: int) -> None:
	box, _track = editor
	box.window_size[:] = size
	box.gui.scale = scale
	box.scope_open = True
	box.render()
	assert not box.input_enabled
	for call in box.boxes["title"].draw.call_args_list:
		assert not call.kwargs["active"]
	for call in box.fields.add.call_args_list:
		x, y, width, height = call.args[0]
		assert 0 <= x <= x + width <= size[0]
		assert 0 <= y <= y + height <= size[1]
	for call in box.draw.button.call_args_list:
		label, x, y = call.args[:3]
		assert x + call.kwargs.get("w", 20 * scale) <= size[0], label
		assert y + call.kwargs.get("h", 23 * scale) <= box.editor_bottom, label
	box.inp.key_esc_press = True
	box.render()
	assert box.active
	assert not box.scope_open
