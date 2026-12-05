# Copyright © 2026, Tauon contributors

import copy
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest
from mutagen.id3 import SYLT

from tauon.t_modules.t_tagedit import TagDocument, TagEditSession, TagEntry, repair_mojibake_text
from tauon.tests import test_tagedit as tag_fixtures

audio_files = tag_fixtures.audio_files
make_audio = tag_fixtures.make_audio
editor = tag_fixtures.editor

# The UI tests inspect pending state and exercise the modal's controls.
# ruff: noqa: SLF001


def garble(text: str, encoding: str = "utf-8", source: str = "latin-1") -> str:
	return text.encode(encoding).decode(source)


@pytest.mark.parametrize(
	("encoding", "text"),
	[
		("utf-8", "Beyoncé"),
		("cp932", "こんにちは"),
		("big5hkscs", "臺灣音樂"),
		("gbk", "中文音乐"),
	],
)
def test_repair_supported_encodings(encoding: str, text: str) -> None:
	assert repair_mojibake_text(garble(text, encoding), encoding) == text


def test_repair_keeps_valid_unicode_and_handles_windows_punctuation() -> None:
	assert repair_mojibake_text("日本語 — Beyoncé", "utf-8") == "日本語 — Beyoncé"
	assert repair_mojibake_text("Café", "utf-8") == "Café"
	assert repair_mojibake_text(garble("It\u2019s music", source="cp1252"), "utf-8") == "It\u2019s music"


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv"])
def test_fix_stages_all_text_preserves_duplicates_and_only_writes_on_save(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.set_main("title", garble("Été"))
	doc.set_main("artist", [garble("Beyoncé"), "日本語", garble("Beyoncé")])
	doc.set_entry("comment", [garble("Crème\nBrûlée"), "", garble("Crème\nBrûlée")])
	unsynced, synced = doc.lyric_defaults()
	doc.set_entry(unsynced, garble("Déjà\nvu"))
	doc.set_entry(synced, garble("[00:01.000]Été\n[00:02.000]Déjà"))
	doc.save()
	before = path.read_bytes()
	session = TagEditSession([str(path)])
	fields, files, undetected = session.fix_mojibake()
	assert fields == 5
	assert files == 1
	assert undetected == 0
	assert path.read_bytes() == before
	assert session.common_main("title") == "Été"
	assert session.pending[path].main["artist"] == ["Beyoncé", "日本語", "Beyoncé"]
	pending = copy.deepcopy(session.pending)
	assert session.fix_mojibake()[:2] == (0, 0)
	assert session.pending == pending
	session.write()
	after = TagDocument(path)
	assert after.text_values(after.key_for("artist")) == ["Beyoncé", "日本語", "Beyoncé"]
	assert after.text_values(after.resolve_key("comment")) == ["Crème\nBrûlée", "", "Crème\nBrûlée"]
	assert after.entries()[unsynced].value == "Déjà\nvu"
	assert after.entries()[synced].value == "[00:01.000]Été\n[00:02.000]Déjà"


def test_auto_detects_japanese_and_chinese_from_folder_names(make_audio: Callable) -> None:
	for encoding, name in (("cp932", "こんにちは"), ("big5hkscs", "臺灣音樂"), ("gbk", "中文音乐")):
		path = make_audio("flac", encoding)
		folder = path.parent / name
		folder.mkdir()
		path = path.rename(folder / path.name)
		doc = TagDocument(path)
		doc.set_main("artist", garble(name, encoding))
		doc.set_main("title", garble(name, encoding))
		doc.save()
		session = TagEditSession([str(path)])
		assert session.fix_mojibake()[:2] == (2, 1)
		assert session.common_main("title") == name


def test_scope_and_existing_pending_edits_are_respected(make_audio: Callable) -> None:
	paths = [make_audio("flac", name) for name in ("one", "two")]
	for path in paths:
		doc = TagDocument(path)
		doc.set_main("title", garble("Été"))
		doc.save()
	session = TagEditSession(list(map(str, paths)))
	session.selected_document = 0
	session.main_changes["album"] = "Manual album"
	session.entry_changes["title"] = garble("Crème")
	assert session.fix_mojibake()[:2] == (1, 1)
	assert session.common_main("title") == "Crème"
	assert session.common_main("album") == "Manual album"
	assert "title" not in session.pending[paths[0]].entries
	assert not session.pending[paths[1]].changed
	session.selected_document = None
	assert session.fix_mojibake()[:2] == (1, 1)
	session.write()
	assert TagDocument(paths[0]).main_value("title") == "Crème"
	assert TagDocument(paths[1]).main_value("title") == "Été"


def test_fix_preserves_repeated_lyrics_and_opaque_tags(make_audio: Callable) -> None:
	path = make_audio("opus")
	doc = TagDocument(path)
	doc.tags["lyrics"] = [garble("Déjà\nvu"), garble("Été"), garble("Été")]
	doc.save()
	session = TagEditSession([str(path)])
	assert session.fix_mojibake()[:2] == (1, 1)
	session.write()
	assert TagDocument(path).tags["lyrics"] == ["Déjà\nvu", "Été", "Été"]
	path = make_audio("mp3")
	doc = TagDocument(path)
	doc.set_main("title", garble("Été"))
	doc.tags.add(SYLT(desc="opaque", lang="eng", format=1, text=[(garble("Déjà"), 10)]))
	doc.save()
	session = TagEditSession([str(path)])
	session.fix_mojibake()
	session.write()
	assert TagDocument(path).tags["SYLT:opaque:eng"].text == [(garble("Déjà"), 10)]


def test_fix_preserves_repeated_title_values(make_audio: Callable) -> None:
	path = make_audio("ogg")
	doc = TagDocument(path)
	doc.tags["title"] = [garble("Été"), garble("Été")]
	doc.save()
	session = TagEditSession([str(path)])
	assert session.fix_mojibake()[:2] == (1, 1)
	session.stage_main("title", session.common_main("title"))
	session.write()
	assert TagDocument(path).tags["title"] == ["Été", "Été"]


def test_ui_fix_is_pending_reviewable_and_preserves_library(editor: tuple) -> None:
	box, track = editor
	box.boxes["title"].set_text(garble("Été"))
	assert box._flush_fields()
	box.session.entry_changes["custom"] = [garble("Crème\nBrûlée"), ""]
	before = Path(track.fullpath).read_bytes()
	box.fix_mojibake()
	assert box.boxes["title"].text == "Été"
	assert track.title == "Stale database title"
	assert Path(track.fullpath).read_bytes() == before
	assert box._flush_fields()
	entry = next(entry for entry in box.session.entries(False) if entry.key == "custom")
	box._select_row(entry)
	assert box.row_values == ["Crème\nBrûlée", ""]
	assert not box._row_dirty()
	box.tauon.bg_save.assert_not_called()


def test_ui_fix_collects_draft_text_and_refuses_busy_sessions(editor: tuple) -> None:
	box, _track = editor
	box.boxes["title"].set_text("Still typing")
	box.fix_mojibake()
	assert box.boxes["title"].text == "Still typing"
	assert box.session.common_main("title") == "Still typing"
	box.session.fix_mojibake = Mock()
	box.gui.write_tag_in_progress = True
	box.fix_mojibake()
	box.session.fix_mojibake.assert_not_called()
	box.gui.write_tag_in_progress = False
	box.lookup_running = True
	box.fix_mojibake()
	box.session.fix_mojibake.assert_not_called()


@pytest.fixture
def tools_menu(monkeypatch: pytest.MonkeyPatch) -> Mock:
	from tauon.t_modules import t_main  # noqa: PLC0415

	menu = Mock()
	menu.active = False
	menu.popup_size.return_value = (310, 200)
	menu.items = []
	menu.add.side_effect = menu.items.append

	def activate(*, position: list[int]) -> None:
		menu.active = True
		menu.position = position

	menu.activate.side_effect = activate
	factory = Mock(return_value=menu)
	factory.instances = [menu]
	monkeypatch.setattr(t_main, "Menu", factory)
	return menu


@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
def test_tools_menu_overlays_editor_and_escape_only_closes_menu(
	editor: tuple, tools_menu: Mock, size: tuple[int, int], scale: int
) -> None:
	box, _track = editor
	box.window_size[:] = size
	box.gui.scale = scale
	box.open_tools(size[0] - 20, 80)
	box.render()
	assert tools_menu.active
	assert any(item.title == "Fix Mojibake" for item in tools_menu.items)
	assert any(call.args[0] == "Write tags" for call in box.draw.button.call_args_list)
	x, y = tools_menu.position
	assert 0 <= x <= size[0] - 310
	assert 0 <= y <= size[1] - 200
	box.inp.key_esc_press = True
	box.render()
	assert not tools_menu.active
	assert box.active


def test_tools_menu_invokes_staged_auto_fix(editor: tuple, tools_menu: Mock) -> None:
	box, _track = editor
	box.fix_mojibake = Mock()
	box.open_tools(500, 80)
	next(item for item in tools_menu.items if item.title == "Fix Mojibake").func()
	box.fix_mojibake.assert_called_once_with()


@pytest.mark.parametrize("tab", [0, 1])
@pytest.mark.parametrize("error", [None, ValueError("Cannot repair these tags")])
def test_fix_message_keeps_editor_visible_and_blocks_input(
	editor: tuple, tools_menu: Mock, tab: int, error: Exception | None
) -> None:
	box, track = editor
	box.boxes["title"].set_text("Pending title")
	assert box._flush_fields()
	before = Path(track.fullpath).read_bytes()
	box.session.fix_mojibake = Mock(return_value=(0, 0, 1), side_effect=error)
	box.show_message.side_effect = lambda *_args, **_kwargs: setattr(box.gui, "message_box", True)
	box.open_tools(500, 80)
	next(item for item in tools_menu.items if item.title == "Fix Mojibake").func()
	box.session.fix_mojibake.assert_called_once_with()
	assert box.gui.message_box
	assert not tools_menu.active
	assert "choose an encoding" not in box.show_message.call_args.args[0]
	box.tab = tab
	if tab == 1:
		box._select_row(TagEntry("custom note", ""))
		box.row_box.set_text("Unstaged draft")
	pending = copy.deepcopy(box.session.pending)
	box.inp.mouse_click = True
	box.inp.right_click = True
	box.inp.mouse_wheel = 3
	box.inp.key_esc_press = True
	box.inp.key_tab_press = True
	box.draw.button.side_effect = lambda *_args, **_kwargs: box.inp.mouse_click
	box.render()
	assert box.active
	assert box.gui.box_over
	assert not box.input_enabled
	assert any(call.args[1] == "Tag editor" for call in box.ddt.text.call_args_list)
	assert any(call.args[0] == "Write tags" for call in box.draw.button.call_args_list)
	assert box.inp.mouse_click
	# The editor consumes right-clicks so panels behind never see them
	assert not box.inp.right_click
	assert box.inp.key_esc_press
	assert box.inp.key_tab_press
	assert box.inp.mouse_wheel == 0
	assert box.session.pending == pending
	assert Path(track.fullpath).read_bytes() == before
	if tab == 0:
		assert not box.boxes["title"].draw.call_args.kwargs["active"]
		assert not box.tauon.draw_rating_widget.call_args.kwargs["allow_input"]
	else:
		assert not box.row_box.draw.call_args.kwargs["active"]
		assert box.row_box.text == "Unstaged draft"
	box.gui.message_box = False
	box.inp.mouse_click = box.inp.right_click = box.inp.key_esc_press = box.inp.key_tab_press = False
	box.inp.mouse_wheel = 0
	box.render()
	assert box.active
	assert box.input_enabled


def test_failed_detection_leaves_pending_edits_untouched(make_audio: Callable) -> None:
	path = make_audio("flac")
	session = TagEditSession([str(path)])
	session.main_changes["title"] = "日本語 — Café"
	before = copy.deepcopy(session.pending)
	assert session.fix_mojibake() == (0, 0, 1)
	assert session.pending == before


def test_invalid_batch_does_not_stage_partial_repairs(make_audio: Callable) -> None:
	paths = [make_audio("flac", "one"), make_audio("mp3", "two")]
	for path in paths:
		doc = TagDocument(path)
		doc.set_main("title", garble("Été"))
		doc.save()
	session = TagEditSession(list(map(str, paths)))
	session.documents[1].legacy_opaque = True
	before = copy.deepcopy(session.pending)
	with pytest.raises(ValueError, match="Cannot safely upgrade"):
		session.fix_mojibake()
	assert session.pending == before
