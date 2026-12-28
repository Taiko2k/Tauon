# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_tagedit_ui
from tauon.t_modules.t_tagedit import TagDocument, TagEditSession
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio
editor = fixtures.editor


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
def test_inline_values_roundtrip_and_unspaced_slashes_remain_literal(
	editor: tuple, make_audio: Callable, extension: str
) -> None:
	box = editor[0]
	path = make_audio(extension, "inline-values")
	box.session = TagEditSession([str(path)])
	box.session.edit_values("artist", ["AC/DC", "Guest", "Guest", "Private \ue000\ntext"], main=True)
	box._load_fields()
	text = box.boxes["artist"]
	assert text.separator != "\ue000"
	assert text.values() == ["AC/DC", "Guest", "Guest", "Private \ue000\ntext"]
	text.cursor_position = 0
	text.selection = 0
	text.insert_separator()
	text.text += "Another / literal"
	assert box._flush_fields()
	box.session.write()
	doc = TagDocument(path)
	assert doc.text_values(doc.key_for("artist")) == [
		"AC/DC",
		"Guest",
		"Guest",
		"Private \ue000\ntext",
		"Another",
		"literal",
	]


def test_inline_mixed_values_are_preserved_until_edited(editor: tuple, make_audio: Callable) -> None:
	box, track = editor
	other = make_audio("flac", "mixed-inline")
	paths = [Path(track.fullpath), other]
	for path, values in zip(paths, (["A", "B"], ["A", "C"]), strict=True):
		doc = TagDocument(path)
		doc.set_main("artist", values)
		doc.save()
	box.session = TagEditSession(list(map(str, paths)))
	box._load_fields()
	assert box.boxes["artist"].text == ""
	box.boxes["album"].set_text("New album")
	assert box._flush_fields()
	assert [box.session.effective_document(doc).text_values("artist") for doc in box.session.documents] == [
		["A", "B"],
		["A", "C"],
	]
	box.boxes["artist"].set_values(["Shared", "Guest"])
	assert box._flush_fields()
	assert box.session.common_values("artist", main=True) == ["Shared", "Guest"]
	box._rollback_field("artist", main=True)
	assert box.boxes["artist"].text == ""
	assert box.session.common_values("artist", main=True) is None


def test_separator_button_inserts_at_caret_and_moves_beside_undo(editor: tuple) -> None:
	box = editor[0]
	text = box.boxes["artist"]
	text.set_text("OneTwo")
	text.cursor_position = text.selection = 3
	box.inp.mouse_click = True
	# Only the dialog itself is under the pointer; a click outside would close it
	box.coll = lambda rect: rect[2] > 600
	box.draw.button.side_effect = lambda label, *_args, **kwargs: label == "/" and kwargs.get("press", False)
	box.render()
	assert text.values() == ["One", "Two"]
	assert not box.inp.mouse_click
	calls = box.draw.button.call_args_list
	undo = next(call for call in calls if call.args[0] == "")
	separator = next(call for call in calls if call.args[0] == "/")
	assert undo.args[1] + undo.kwargs["w"] < separator.args[1]
	assert not any(call.args[0] in ("+1", "Clear") for call in calls)


@pytest.mark.parametrize("field", ["title", "album"])
def test_title_and_album_keep_slashes_literal(editor: tuple, make_audio: Callable, field: str) -> None:
	box = editor[0]
	path = make_audio("flac", "slash")
	box.session = TagEditSession([str(path)])
	box._load_fields()
	box.toggle_auto_slashes()
	box.toggle_auto_slashes()
	assert box.auto_slashes
	name = "Just a Gigolo / I Ain't Got Nobody"
	box.boxes[field].set_text(name)
	box.boxes["artist"].set_text("One / Two")
	assert box._flush_fields()
	box.session.write()
	tags = TagDocument(path).tags
	assert tags[field] == [name]
	assert tags["artist"] == ["One", "Two"]


@pytest.mark.parametrize("field", ["title", "album"])
def test_misc_tab_can_add_a_second_title_or_album(editor: tuple, make_audio: Callable, field: str) -> None:
	box = editor[0]
	path = make_audio("flac", "misc")
	doc = TagDocument(path)
	doc.set_main(field, "One")
	doc.save()
	box.session = TagEditSession([str(path)])
	box._load_fields()
	box._add_misc_key(field)
	box.row_box.set_text("Two")
	assert box._flush_fields()
	box.session.write()
	assert TagDocument(path).tags[field] == ["One", "Two"]
	# Editing on the main tab keeps the values apart
	box.session = TagEditSession([str(path)])
	box.row_key = None
	box._load_fields()
	box.boxes[field].set_text(box.boxes[field].text + "!")
	assert box._flush_fields()
	box.session.write()
	assert TagDocument(path).tags[field] == ["One", "Two!"]


@pytest.mark.parametrize("extension", ["flac", "ogg", "opus", "m4a", "wv"])
def test_lyrics_repeated_entries_can_be_added_and_edited_individually(
	editor: tuple, make_audio: Callable, extension: str
) -> None:
	box = editor[0]
	path = make_audio(extension, "lyrics-values")
	box.session = TagEditSession([str(path)])
	box.tab = 1
	box._load_fields()
	key = box.session.documents[0].lyric_defaults()[0]
	for verse in ("First\nverse", "Second\nverse"):
		box._add_misc_key(key)
		box.row_box.set_text(verse)
		assert box._flush_fields()
	box.row_key = None
	rows = [row for row in box._misc_rows(True) if row.key == key]
	assert [row.value for row in rows] == ["First\nverse", "Second\nverse"]
	box._select_row(rows[0])
	box.row_box.set_text("")
	assert box._flush_fields()
	assert box.session.common_values(key) == ["Second\nverse"]
	box.render()
	assert not any(call.args[0] == "+1" for call in box.draw.button.call_args_list)


def test_id3_lyrics_need_distinct_descriptions_instead_of_duplicate_frames(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	path = make_audio("mp3", "described-lyrics")
	box.session = TagEditSession([str(path)])
	box.tab = 1
	box._load_fields()
	for key, verse in (("USLT::eng", "First\nverse"), ("USLT:alternate:eng", "Alternate\nverse")):
		box._add_misc_key(key)
		box.row_box.set_text(verse)
		assert box._flush_fields()
	box._add_misc_key("USLT::eng")
	assert box.row_box.text == "First\nverse"
	assert "one value" in box.notice
	box.session.write()
	doc = TagDocument(path)
	assert doc.text_values("USLT::eng") == ["First\nverse"]
	assert doc.text_values("USLT:alternate:eng") == ["Alternate\nverse"]


def test_loading_opens_immediately_and_close_drops_late_result(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box = editor[0]
	started, release = threading.Event(), threading.Event()

	def slow_read(paths: list[str], **_kwargs: object) -> TagEditSession:
		started.set()
		assert release.wait(timeout=5)
		return TagEditSession(paths)

	monkeypatch.setattr(t_tagedit_ui, "TagEditSession", slow_read)
	box.activate()
	worker = box.load_thread
	assert started.wait(timeout=1)
	try:
		assert box.active
		assert box.loading
		assert box.session is None
		box.render()
		assert any("Reading tags" in call.args[1] for call in box.ddt.text.call_args_list)
		box.inp.key_esc_press = True
		box.render()
		assert not box.active
	finally:
		release.set()
		worker.join(timeout=5)
	assert box.load_result is None
	assert box.session is None


def test_loading_reads_on_worker_and_builds_widgets_on_ui_thread(
	editor: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
	box = editor[0]
	thread_ids = []

	def read(paths: list[str], **kwargs: object) -> TagEditSession:
		thread_ids.append(threading.get_ident())
		return TagEditSession(paths, **kwargs)

	monkeypatch.setattr(t_tagedit_ui, "TagEditSession", read)
	box._load_fields = Mock(wraps=box._load_fields)
	box.activate()
	box.load_thread.join(timeout=5)
	box._load_fields.assert_not_called()
	assert thread_ids != [threading.get_ident()]
	assert box.load_done == 1
	box.render()
	assert box.active
	assert not box.loading
	box._load_fields.assert_called_once()


def test_loading_failure_closes_editor_and_reports_error(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box = editor[0]
	monkeypatch.setattr(t_tagedit_ui, "TagEditSession", Mock(side_effect=ValueError("Cannot read file")))
	box.activate()
	box.load_thread.join(timeout=5)
	box.render()
	assert not box.active
	assert not box.gui.box_over
	box.show_message.assert_called_once_with("Cannot open tag editor", "Cannot read file", mode="error")


def test_reopening_loading_editor_ignores_previous_worker(editor: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box = editor[0]
	started, release = threading.Event(), threading.Event()
	sessions = []

	def read(paths: list[str], **kwargs: object) -> TagEditSession:
		if not started.is_set():
			started.set()
			assert release.wait(timeout=5)
			return TagEditSession(paths)
		session = TagEditSession(paths, **kwargs)
		sessions.append(session)
		return session

	monkeypatch.setattr(t_tagedit_ui, "TagEditSession", read)
	box.activate()
	first_worker = box.load_thread
	assert started.wait(timeout=1)
	try:
		box.activate()
		box.load_thread.join(timeout=5)
		box.render()
		assert box.session is sessions[0]
	finally:
		release.set()
		first_worker.join(timeout=5)
	assert box.load_result is None
	assert box.session is sessions[0]


def test_unified_misc_accepts_lyrics_and_custom_keys(editor: tuple) -> None:
	box = editor[0]
	box.tab = 1
	box._add_misc_key("custom note")
	box.show_message.assert_not_called()
	assert box.row_key == "custom note"
	assert not box.session.changed


def test_read_progress_reports_each_file_in_order(make_audio: Callable) -> None:
	paths = [make_audio("flac", f"progress-{index}") for index in range(3)]
	progress = Mock()
	TagEditSession(list(map(str, paths)), progress=progress)
	assert [call.args for call in progress.call_args_list] == [
		(done, 3, path) for index, path in enumerate(paths) for done in (index, index + 1)
	]
