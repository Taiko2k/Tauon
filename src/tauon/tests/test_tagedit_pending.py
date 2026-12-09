# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

from collections.abc import Callable
from pathlib import Path

import pytest

from tauon.t_modules import t_tagedit_ui
from tauon.t_modules.t_tagedit import TagChanges, TagDocument, TagEditSession, TagEntry
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio
editor = fixtures.editor


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
@pytest.mark.parametrize("main", [True, False])
def test_rollback_restores_each_files_duplicate_values_and_preserves_other_fields(
	make_audio: Callable, extension: str, main: bool
) -> None:
	paths = [make_audio(extension, name) for name in ("one", "two")]
	originals = [["One", "One", "Two"], ["Another; artist", "Line\nbreak"]]
	for path, values in zip(paths, originals, strict=True):
		doc = TagDocument(path)
		doc.set_main("artist", values)
		doc.set_entry("musicbrainz_artistid", ["Original ID"])
		doc.set_entry("artist_credit", ["Original credit"])
		doc.save()
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.edit_values("artist", ["New artist"], main=main)
	session.stage_main("album", "Keep album edit")
	assert session.field_edited("artist", main=True)
	assert session.field_edited("artist")
	session.selected_document = 0
	session.rollback_field("artist", main=main)
	assert session.common_values("artist", main=True) == originals[0]
	assert not session.field_edited("artist", main=True)
	assert session.field_edited("album", main=True)
	first = session.effective_document(session.documents[0])
	assert first.text_values(first.resolve_key("musicbrainz_artistid")) == ["Original ID"]
	assert first.text_values(first.resolve_key("artist_credit")) == ["Original credit"]
	session.selected_document = 1
	assert session.field_edited("artist", main=True)
	assert session.common_values("artist", main=True) == ["New artist"]
	session.selected_document = None
	session.rollback_field("artist", main=main)
	assert not session.field_edited("artist", main=True)
	assert session.common_values("artist", main=True) is None
	assert [path.read_bytes() for path in paths] == before
	assert session.write() == 2
	for path, values in zip(paths, originals, strict=True):
		after = TagDocument(path)
		assert after.text_values(after.key_for("artist")) == values
		assert after.main_value("album") == "Keep album edit"


def test_rollback_portable_lyrics_restores_mixed_originals(make_audio: Callable) -> None:
	paths = [make_audio(extension) for extension in ("mp3", "flac", "m4a")]
	for index, path in enumerate(paths):
		doc = TagDocument(path)
		doc.set_entry(doc.lyric_defaults()[0], f"Verse {index}\nSecond line")
		doc.save()
	session = TagEditSession(list(map(str, paths)))
	key = session.documents[0].lyric_defaults()[0]
	session.edit_values(key, [])
	assert session.field_edited(key)
	session.rollback_field(key)
	assert not session.changed
	for index, doc in enumerate(session.documents):
		assert session.effective_document(doc).entries()[doc.lyric_defaults()[0]].value == f"Verse {index}\nSecond line"


def test_pending_outline_and_arrow_appear_while_typing_and_rollback_leaves_other_drafts(editor: tuple) -> None:
	box, track = editor
	before = Path(track.fullpath).read_bytes()
	box.boxes["title"].set_text("Edited title")
	box.boxes["tracknumber"].set_text("unfinished / invalid")
	box.render()
	assert not box.session.changed
	assert box._field_edited("title")
	assert "Changes pending" in [call.args[1] for call in box.ddt.text.call_args_list]
	assert any(call.args[0] == "" and call.kwargs["w"] == call.kwargs["h"] for call in box.draw.button.call_args_list)
	assert any(call.args[1] == box.colours.level_green for call in box.ddt.rect.call_args_list)
	box._rollback_field("title", main=True)
	assert box.boxes["title"].text == "File title"
	assert box.boxes["tracknumber"].text == "unfinished / invalid"
	assert not box._field_edited("title")
	box._rollback_field("tracknumber", main=True)
	assert not box._changes_pending()
	box.ddt.text.reset_mock()
	box.render()
	assert "Changes pending" not in [call.args[1] for call in box.ddt.text.call_args_list]
	assert Path(track.fullpath).read_bytes() == before
	assert track.title == "Stale database title"
	box.show_message.assert_not_called()


def test_main_rollback_button_restores_staged_native_edit(editor: tuple) -> None:
	box, track = editor
	box.session.edit_values("title", ["Staged"], main=False)
	box._load_fields()
	box.render()
	box.draw.button.side_effect = lambda label, *_args, **_kwargs: label == ""
	box.render()
	assert box.boxes["title"].text == "File title"
	assert not box.session.changed
	assert not box._changes_pending()
	assert track.title == "Stale database title"


@pytest.mark.parametrize("tab", [1, 2])
def test_misc_and_lyrics_rollback_discards_current_draft_and_staged_value(editor: tuple, tab: int) -> None:
	box, track = editor
	box.tab = 1
	key = "custom note" if tab == 1 else box.session.documents[0].lyric_defaults()[0]
	box.session.edit_values(key, ["Original staged text"])
	entry = next(row for row in box.session.entries(tab == 2) if row.key == box.session.documents[0].portable_key(key))
	box._select_row(entry)
	box.row_box.set_text("Draft text\nSecond line")
	box.render()
	assert box._entry_edited(entry.key)
	box.draw.button.side_effect = lambda label, *_args, **_kwargs: label == ""
	box.render()
	assert not box.session.changed
	assert not box._changes_pending()
	assert box.row_key is None
	assert track.title == "Stale database title"


def test_write_collects_lyrics_draft_without_ready_or_enter(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, track = editor
	box.tab = 1
	key = box.session.documents[0].lyric_defaults()[0]
	box._select_row(TagEntry(key, "", lyrics=True))
	box.row_box.set_text("Verse\nSecond line")
	monkeypatch.setattr(t_tagedit_ui, "shooter", lambda work: work())
	box.write()
	assert box.write_result == (1, None)
	assert TagDocument(Path(track.fullpath)).entries()[key].value == "Verse\nSecond line"
	box._finish_write()
	assert not box._changes_pending()


def test_rollback_native_field_in_mixed_formats_leaves_other_file_edits(make_audio: Callable) -> None:
	paths = [make_audio(extension) for extension in ("mp3", "flac")]
	session = TagEditSession(list(map(str, paths)))
	session.stage_tracks({paths[0]: TagChanges(entries={"TBPM": "120"}), paths[1]: TagChanges(main={"title": "Keep"})})
	assert session.field_edited("TBPM")
	session.rollback_field("TBPM")
	assert not session.field_edited("TBPM")
	assert not session.pending[paths[0]].changed
	assert session.pending[paths[1]].changed
	assert session.effective_document(session.documents[1]).main_value("title") == "Keep"


def test_rating_and_artwork_rollback_restore_originals_without_discarding_other_edits(editor: tuple) -> None:
	box, track = editor
	box.session.art_changed, box.session.art_data = True, fixtures.cover()
	box.boxes["rating"].set_text("8")
	box.boxes["album"].set_text("Keep this draft")
	box.render()
	buttons = [call for call in box.draw.button.call_args_list if call.args[0] == ""]
	targets = {call.args[1:3] for call in buttons[1:]}
	box.draw.button.side_effect = lambda label, x, y, **_kwargs: label == "" and (x, y) in targets
	box.render()
	assert not box.session.art_changed
	assert not box._field_edited("rating")
	assert box.boxes["rating"].text == box.session.common_main("rating", False)
	assert box._field_edited("album")
	assert box._changes_pending()
	assert track.title == "Stale database title"


@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
@pytest.mark.parametrize("tab", [0, 1, 2])
def test_edited_controls_fit_and_text_is_lowered(editor: tuple, size: tuple[int, int], scale: int, tab: int) -> None:
	box, track = editor
	box.window_size[:] = size
	box.gui.scale = scale
	box.tab = int(bool(tab))
	box.session.stage_tracks({Path(track.fullpath): TagChanges(main={"title": "Edited", "rating": "8"})})
	box._load_fields()
	if tab:
		key = "custom note" if tab == 1 else box.session.documents[0].lyric_defaults()[0]
		box.session.edit_values(key, ["Text"])
		entry = next(
			row for row in box.session.entries(tab == 2) if row.key == box.session.documents[0].portable_key(key)
		)
		box._select_row(entry)
		box.row_box.set_text("Draft")
	box.render()
	for call in box.draw.button.call_args_list:
		if call.args[0] == "":
			x, y = call.args[1:3]
			assert 0 <= x < x + call.kwargs["w"] <= size[0]
			assert 0 <= y < y + call.kwargs["h"] <= box.editor_bottom
	assert not any("Ready" in call.args[0] for call in box.draw.button.call_args_list)
	if tab == 0:
		field_rect = next(
			call.args[0] for call in box.ddt.bordered_rect.call_args_list if call.args[0][3] == round(23 * scale)
		)
		assert box.boxes["title"].draw.call_args.args[1] == field_rect[1] + field_rect[3] / 2
	else:
		box_rect = box.ddt.bordered_rect.call_args_list[-1].args[0]
		assert box.row_box.draw.call_args.args[1] == box_rect[1] + round(4 * scale)


@pytest.mark.parametrize("view", ["misc", "lyrics"])
def test_multiline_scroll_adjustments_accumulate_and_idle_frame_retains_scroll(editor: tuple, view: str) -> None:
	box = editor[0]
	box.tab = 1
	key = "custom note" if view == "misc" else box.session.documents[0].lyric_defaults()[0]
	box._select_row(TagEntry(key, "", lyrics=view == "lyrics"))
	textbox, scroll_attribute = box.row_box, "row_scroll"
	textbox.draw.side_effect = [30, 0, 5, 0]
	for expected_scroll in (30, 30, 35, 35):
		box.render()
		assert getattr(box, scroll_attribute) == expected_scroll
	assert [call.kwargs["scroll"] for call in textbox.draw.call_args_list] == [0, 30, 30, 35]
	assert all(call.kwargs["bounded"] for call in textbox.draw.call_args_list)
