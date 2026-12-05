# Copyright © 2026, Tauon contributors

from collections.abc import Callable
from unittest.mock import Mock

from tauon.t_modules.t_tagedit import TagDocument, TagEditSession
from tauon.tests import test_tagedit as tag_fixtures

audio_files = tag_fixtures.audio_files
make_audio = tag_fixtures.make_audio
editor = tag_fixtures.editor

# ruff: noqa: SLF001


def open_files(box: object, paths: list) -> None:
	box.session = TagEditSession(list(map(str, paths)))
	box.tab = 1
	box._load_fields()


def tag(path: object, values: list[str], key: str = "custom") -> None:
	doc = TagDocument(path)
	doc.set_entry(key, values)
	doc.save()


def test_trash_removes_collapsed_key_from_every_format(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [make_audio(extension, name) for extension, name in (("flac", "a"), ("mp3", "b"), ("m4a", "c"))]
	for path, values in zip(paths, (["One"], ["Two"], ["Three", "Four"]), strict=True):
		tag(path, values)
	open_files(box, paths)
	[row] = [row for row in box._misc_rows() if "custom" in row.key.lower()]
	assert row.value == "<Multiple values>"
	box._select_row(row)
	box._delete_row(row)
	assert box.row_key is None
	# The emptied row stays, marked edited, so it can be selected and restored
	[row] = [row for row in box._misc_rows() if "custom" in row.key.lower()]
	assert row.value == ""
	assert box._entry_edited(row.key)
	assert not box._entry_present(row)
	assert box.session.write() == 3
	for path in paths:
		doc = TagDocument(path)
		assert doc.portable_key("custom") not in doc.tags


def test_trash_on_value_row_removes_only_that_occurrence(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [make_audio("flac", "a"), make_audio("flac", "b")]
	for path in paths:
		tag(path, ["A", "B", "A"])
	open_files(box, paths)
	rows = [row for row in box._misc_rows() if row.key == "custom"]
	box._delete_row(next(row for row in rows if row.value_match == "A" and row.value_occurrence == 1))
	box.session.write()
	assert [TagDocument(path).text_values("custom") for path in paths] == [["A", "B"]] * 2


def test_trash_skips_files_without_the_key(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [make_audio("flac", "with"), make_audio("flac", "without")]
	tag(paths[0], ["Only here"])
	before = paths[1].read_bytes()
	open_files(box, paths)
	box._delete_row(next(row for row in box._misc_rows() if row.key == "custom"))
	assert box.session.write() == 1
	assert TagDocument(paths[0]).text_values("custom") is None
	assert paths[1].read_bytes() == before


def test_trash_click_deletes_without_selecting(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	path = make_audio("flac", "click")
	tag(path, ["Gone"])
	open_files(box, [path])
	box.coll = lambda rect: rect[2] == round(24 * box.gui.scale)  # only the trash cell is hit
	box.inp.mouse_click = True
	box.editor_bottom = 590
	box.label_colour = box.input_colour = box.colours.box_text_label
	box._field = Mock()
	box.draw.dropdown.return_value = False
	box._table(16, 140, 700, 390)
	assert box.row_key is None
	assert "custom" not in box.session.effective_document(box.session.documents[0]).tags


def test_right_click_is_kept_from_panels_behind_the_editor(editor: tuple) -> None:
	box = editor[0]
	box.inp.right_click = True
	box.inp.level_2_right_click = False
	box.capture_wheel()
	assert not box.inp.right_click
	assert not box.inp.level_2_right_click
	seen = []
	box._render = lambda: seen.append((box.inp.right_click, box.inp.level_2_right_click))
	box.tauon.aero = type("Aero", (), {"active": False})()
	box.render()
	assert seen == [(True, True)]
	assert not box.inp.right_click
	assert not box.inp.level_2_right_click
	box.render()
	assert seen[-1] == (False, False)


def test_rollback_restores_a_trashed_entry(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [make_audio("flac", "a"), make_audio("flac", "b")]
	for path, values in zip(paths, (["One"], ["Two"]), strict=True):
		tag(path, values)
	open_files(box, paths)
	box._delete_row(next(row for row in box._misc_rows() if row.key == "custom"))
	box._rollback_field("custom")
	assert not box.session.changed
	assert [row.value for row in box._misc_rows() if row.key == "custom"] == ["<Multiple values>"]
