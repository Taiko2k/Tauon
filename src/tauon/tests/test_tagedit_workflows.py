# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

import base64
import copy
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mutagen.id3 import APIC
from mutagen.mp4 import MP4Cover

from tauon.t_modules.t_tagedit import TagDocument, TagEditSession
from tauon.tests import test_tagedit as fixtures
from tauon.tests import test_tagedit_mojibake as menu_fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio
editor = fixtures.editor
tools_menu = menu_fixtures.tools_menu
FORMATS = ("mp3", "wav", "aiff", "flac", "ogg", "opus", "m4a", "wv")


def pictures(path: Path) -> None:
	doc = TagDocument(path)
	doc.set_artwork(fixtures.cover(), picture_type=3)
	if doc.family == "MP4":
		doc.tags["covr"].append(MP4Cover(fixtures.cover("blue"), imageformat=MP4Cover.FORMAT_PNG))
	else:
		doc.set_artwork(fixtures.cover("blue"), picture_type=4)
	doc.save()


@pytest.mark.parametrize("extension", FORMATS)
def test_targeted_front_cover_preserves_other_images(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	pictures(path)
	doc = TagDocument(path)
	before = copy.deepcopy(doc.artwork_items())
	session = TagEditSession([str(path)])
	session.stage_artwork(fixtures.cover("green"))
	assert TagDocument(path).artwork_items() == before
	session.write()
	after = TagDocument(path).artwork_items()
	assert sorted(item.data for item in after) == sorted([fixtures.cover("green"), fixtures.cover("blue")])
	assert next(item for item in after if item.data == fixtures.cover("blue")) == next(
		item for item in before if item.data == fixtures.cover("blue")
	)
	session = TagEditSession([str(path)])
	session.stage_artwork(None)
	session.write()
	assert TagDocument(path).artwork() == [fixtures.cover("blue")]


@pytest.mark.parametrize("extension", FORMATS)
def test_individual_image_replacement_and_removal(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	pictures(path)
	session = TagEditSession([str(path)])
	index = next(
		index for index, item in enumerate(session.documents[0].artwork_items()) if item.data == fixtures.cover("blue")
	)
	session.stage_artwork(fixtures.cover("green"), index=index)
	session.write()
	doc = TagDocument(path)
	assert sorted(doc.artwork()) == sorted([fixtures.cover(), fixtures.cover("green")])
	session = TagEditSession([str(path)])
	index = next(
		index for index, item in enumerate(session.documents[0].artwork_items()) if item.data == fixtures.cover("green")
	)
	session.stage_artwork(None, index=index)
	session.write()
	assert TagDocument(path).artwork() == [fixtures.cover()]


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "wv"])
def test_back_cover_can_be_added_without_front_cover_loss(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.set_artwork(fixtures.cover())
	doc.save()
	session = TagEditSession([str(path)])
	session.stage_artwork(fixtures.cover("blue"), picture_type=4)
	session.stage_artwork(fixtures.cover("green"), picture_type=4)
	session.write()
	items = TagDocument(path).artwork_items()
	assert [(item.picture_type, item.data) for item in items if item.picture_type == 3] == [(3, fixtures.cover())]
	assert [(item.picture_type, item.data) for item in items if item.picture_type == 4] == [
		(4, fixtures.cover("green"))
	]


def test_duplicate_front_covers_are_preserved_when_first_is_replaced(make_audio: Callable) -> None:
	path = make_audio("mp3")
	doc = TagDocument(path)
	doc.tags.add(APIC(mime="image/png", type=3, desc="one", data=fixtures.cover()))
	doc.tags.add(APIC(mime="image/png", type=3, desc="two", data=fixtures.cover("blue")))
	doc.save()
	session = TagEditSession([str(path)])
	before = session.documents[0].artwork_items()
	session.stage_artwork(fixtures.cover("green"), picture_type=3)
	session.write()
	assert sorted(item.data for item in TagDocument(path).artwork_items()) == sorted(
		[fixtures.cover("green"), before[1].data]
	)


def test_artwork_batch_validation_and_scoped_rollback(make_audio: Callable) -> None:
	paths = [make_audio("flac", "first"), make_audio("m4a", "second")]
	for path in paths:
		pictures(path)
	session = TagEditSession(list(map(str, paths)))
	with pytest.raises(ValueError, match="MP4 artwork has no picture types"):
		session.stage_artwork(fixtures.cover("green"), picture_type=4)
	assert not session.changed
	with pytest.raises(ValueError, match="single file"):
		session.stage_artwork(None, index=0)
	assert not session.changed
	session.stage_artwork(fixtures.cover("green"))
	session.selected_document = 0
	session.art_changed = False
	assert not session.art_changed
	session.selected_document = None
	assert session.art_changed
	assert session.write() == 1
	assert fixtures.cover() in TagDocument(paths[0]).artwork()
	assert fixtures.cover("green") in TagDocument(paths[1]).artwork()


def test_all_images_is_an_explicit_destructive_target(make_audio: Callable) -> None:
	path = make_audio("flac")
	pictures(path)
	session = TagEditSession([str(path)])
	session.stage_artwork(None, picture_type=None)
	session.write()
	assert not TagDocument(path).artwork()


def test_misc_collapses_differing_values_and_edits_only_holders(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [
		make_audio(extension, name)
		for extension, name in (("flac", "first"), ("mp3", "second"), ("m4a", "third"), ("flac", "fourth"))
	]
	for path, values in zip(paths, (["A", "B", "A"], ["B", "A"], ["Unrelated"], None), strict=True):
		if values:
			doc = TagDocument(path)
			doc.set_entry("custom note", values)
			doc.save()
	before = [path.read_bytes() for path in paths]
	box.session = TagEditSession(list(map(str, paths)))
	box.tab = 1
	box._load_fields()
	rows = [row for row in box._misc_rows() if "custom note" in row.key]
	assert [row.value for row in rows] == ["<Multiple values>"]
	box._select_row(rows[0])
	assert box.row_box.text == ""
	box.row_box.set_text("Final")
	assert box._flush_fields()
	assert [path.read_bytes() for path in paths] == before
	assert box.session.write() == 3
	assert [TagDocument(path).text_values(TagDocument(path).resolve_key("custom note")) for path in paths] == [
		["Final"],
		["Final"],
		["Final"],
		None,
	]


def test_misc_identical_lists_keep_per_value_rows(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [make_audio("flac", name) for name in ("first", "second")]
	for path in paths:
		doc = TagDocument(path)
		doc.set_entry("custom", ["A", "A", "B"])
		doc.save()
	box.session = TagEditSession(list(map(str, paths)))
	box.tab = 1
	box._load_fields()
	rows = [row for row in box._misc_rows() if row.key == "custom"]
	assert [(row.value_match, row.value_occurrence) for row in rows] == [("A", 0), ("A", 1), ("B", 0)]
	box._select_row(rows[1])
	box.row_box.set_text("Restored")
	assert box._flush_fields()
	box.session.write()
	assert [TagDocument(path).text_values("custom") for path in paths] == [["A", "Restored", "B"]] * 2


@pytest.mark.parametrize("replacement", ["", "Different"])
def test_misc_clicking_cached_duplicate_after_edit_keeps_target(editor: tuple, replacement: str) -> None:
	box, track = editor
	doc = TagDocument(track.fullpath)
	doc.set_entry("custom", ["A", "A", "B"])
	doc.save()
	box.session = TagEditSession([track.fullpath])
	box.tab = 1
	box._load_fields()
	rows = [row for row in box._misc_rows() if row.key == "custom"]
	box._select_row(rows[0])
	box.row_box.set_text(replacement)
	box._select_row(rows[1])
	assert box.row_box.text == "A"
	box.row_box.set_text("Second")
	assert box._flush_fields()
	box.session.write()
	assert TagDocument(track.fullpath).text_values("custom") == ([replacement] if replacement else []) + ["Second", "B"]


def test_clicking_current_misc_row_retains_edited_membership(editor: tuple) -> None:
	box, track = editor
	doc = TagDocument(track.fullpath)
	doc.set_entry("custom", ["A", "B"])
	doc.save()
	box.session = TagEditSession([track.fullpath])
	box.tab = 1
	box._load_fields()
	row = next(row for row in box._misc_rows() if row.key == "custom" and row.value_match == "A")
	box._select_row(row)
	box.row_box.set_text("Changed")
	box._select_row(row)
	assert box.row_box.text == "Changed"
	box.row_box.set_text("Final")
	assert box._flush_fields()
	box.session.write()
	assert TagDocument(track.fullpath).text_values("custom") == ["Final", "B"]


def test_misc_rollback_restores_collapsed_row(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [make_audio("flac", "first"), make_audio("flac", "second")]
	for path, values in zip(paths, (["A", "B"], ["B", "A"]), strict=True):
		doc = TagDocument(path)
		doc.set_entry("custom", values)
		doc.save()
	box.session = TagEditSession(list(map(str, paths)))
	box.tab = 1
	box._load_fields()
	box._select_row(next(row for row in box._misc_rows() if row.key == "custom"))
	box.row_box.set_text("Draft")
	assert box._flush_fields()
	box._rollback_field("custom")
	assert not box.session.changed
	assert [row.value for row in box._misc_rows() if row.key == "custom"] == ["<Multiple values>"]


@pytest.mark.parametrize("extension", ["ogg", "opus"])
def test_legacy_vorbis_artwork_preserves_other_image_and_mime(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.tags["coverart"] = [
		base64.b64encode(fixtures.cover()).decode(),
		base64.b64encode(fixtures.cover("blue")).decode(),
	]
	doc.tags["coverartmime"] = ["image/png", "image/jpeg"]
	doc.save()
	session = TagEditSession([str(path)])
	session.stage_artwork(fixtures.cover("green"), index=0)
	session.write()
	doc = TagDocument(path)
	assert doc.tags["coverartmime"] == ["image/jpeg"]
	assert doc.tags["coverart"] == [base64.b64encode(fixtures.cover("blue")).decode()]
	assert sorted(doc.artwork()) == sorted([fixtures.cover("green"), fixtures.cover("blue")])


@pytest.mark.parametrize("extension", ["mp3", "wv"])
def test_repeated_image_replacements_keep_selected_index(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	pictures(path)
	session = TagEditSession([str(path)])
	index = next(index for index, item in enumerate(session.documents[0].artwork_items()) if item.picture_type == 3)
	session.stage_artwork(fixtures.cover("green"), index=index)
	session.stage_artwork(fixtures.cover("yellow"), index=index)
	session.write()
	assert sorted(TagDocument(path).artwork()) == sorted([fixtures.cover("yellow"), fixtures.cover("blue")])


def test_replacing_legacy_image_retains_ui_target(
	editor: tuple, make_audio: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	box = editor[0]
	monkeypatch.setattr(box, "_preview", Mock())
	path = make_audio("ogg")
	doc = TagDocument(path)
	doc.tags["coverart"] = [
		base64.b64encode(fixtures.cover("blue")).decode(),
		base64.b64encode(fixtures.cover()).decode(),
	]
	doc.save()
	box.session = TagEditSession([str(path)])
	box._load_fields()
	box.select_artwork(3, 1)
	box.coll = lambda _rect: True
	image = tmp_path / "replacement.png"
	for colour in ("green", "yellow"):
		image.write_bytes(fixtures.cover(colour))
		assert box.accept_image_drop(str(image))
		assert not box.show_message.called
		assert box.session.effective_document(box.session.documents[0]).artwork_items()[
			box.art_index
		].data == fixtures.cover(colour)
	box.session.write()
	assert sorted(TagDocument(path).artwork()) == sorted([fixtures.cover("yellow"), fixtures.cover("blue")])


def test_artwork_scope_change_resets_image_index_and_unsupported_type(
	editor: tuple, make_audio: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
	box = editor[0]
	monkeypatch.setattr(box, "_preview", Mock())
	paths = [make_audio("flac", "first"), make_audio("m4a", "second")]
	for path in paths:
		pictures(path)
	box.session = TagEditSession(list(map(str, paths)))
	box._load_fields()
	box.select_track(0)
	box.select_artwork(4, 1)
	box.select_track(1)
	assert box.art_index is None
	assert box.art_type == 3


def test_artist_rollback_preserves_explicit_id_edits(make_audio: Callable) -> None:
	path = make_audio("flac")
	session = TagEditSession([str(path)])
	session.edit_values("artist", ["Artist"], main=True)
	session.edit_values("musicbrainz_artistid", ["Explicit ID"])
	session.rollback_field("artist", main=True)
	session.write()
	assert TagDocument(path).text_values("musicbrainz_artistid") == ["Explicit ID"]


def test_discard_label_tracks_drafts_staged_artwork_and_rollback(editor: tuple) -> None:
	box = editor[0]
	box.render()
	assert "Close" in [call.args[0] for call in box.draw.button.call_args_list]
	box.draw.button.reset_mock()
	box.boxes["title"].set_text("Draft")
	box.render()
	assert "Discard" in [call.args[0] for call in box.draw.button.call_args_list]
	box._rollback_field("title", main=True)
	box.session.stage_artwork(fixtures.cover())
	box.draw.button.reset_mock()
	box.render()
	assert "Discard" in [call.args[0] for call in box.draw.button.call_args_list]
	box.session.art_changed = False
	box.draw.button.reset_mock()
	box.render()
	assert "Close" in [call.args[0] for call in box.draw.button.call_args_list]


def test_artwork_dropdown_preserves_selection_and_escape(
	editor: tuple, tools_menu: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
	box, track = editor
	monkeypatch.setattr(box, "_preview", Mock())
	pictures(Path(track.fullpath))
	box.session = TagEditSession([track.fullpath])
	box._load_fields()
	box.open_artwork(600, 250)
	assert {item.title for item in tools_menu.items} >= {
		"Front cover",
		"Back cover",
		"All images",
		"Image 1: Front cover",
		"Image 2: Back cover",
	}
	assert {item.title for item in tools_menu.items if item.check_secondary_test()} == {
		"Front cover",
		"Back cover",
		"All images",
		"Image 1: Front cover",
		"Image 2: Back cover",
	}
	next(item for item in tools_menu.items if item.title == "Back cover").func()
	assert box.art_type == 4
	assert not tools_menu.active
	box.select_artwork(3)
	box.open_artwork(600, 250)
	box.inp.key_esc_press = True
	box.render()
	assert box.active
	assert not tools_menu.active
	assert box.art_type == 3


@pytest.mark.parametrize("batch", [False, True])
def test_artwork_presence_markers_follow_scope_and_pending_changes(
	editor: tuple, make_audio: Callable, tools_menu: Mock, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
	box = editor[0]
	monkeypatch.setattr(box, "_preview", Mock())
	paths = [make_audio("flac", "first"), make_audio("flac", "second")]
	doc = TagDocument(paths[1])
	doc.set_artwork(fixtures.cover("blue"), picture_type=4)
	doc.save()
	before = [path.read_bytes() for path in paths]
	box.session = TagEditSession(list(map(str, paths)))
	box.session.selected_document = None if batch else 0
	box._load_fields()
	box.open_artwork(600, 250)
	marked = {item.title for item in tools_menu.items if item.check_secondary_test()}
	assert marked == ({"Back cover", "All images"} if batch else set())
	box.select_artwork(3)
	box.session.stage_artwork(fixtures.cover())
	box.open_artwork(600, 250)
	assert next(item for item in tools_menu.items if item.title == "Front cover").check_secondary_test()
	box.select_artwork(3)
	box.session.art_changed = False
	box.open_artwork(600, 250)
	assert not next(item for item in tools_menu.items if item.title == "Front cover").check_secondary_test()
	if batch:
		box.select_artwork(4)
		box.session.stage_artwork(None, picture_type=4)
		box.open_artwork(600, 250)
		assert not any(item.check_secondary_test() for item in tools_menu.items)
	assert [path.read_bytes() for path in paths] == before


def test_artwork_drop_uses_selected_type_and_retains_front_cover(
	editor: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	box, track = editor
	monkeypatch.setattr(box, "_preview", Mock())
	pictures(Path(track.fullpath))
	box.session = TagEditSession([track.fullpath])
	box._load_fields()
	box.select_artwork(4)
	image = tmp_path / "green.png"
	image.write_bytes(fixtures.cover("green"))
	box.coll = lambda _rect: True
	assert box.accept_image_drop(str(image))
	assert not box.show_message.called
	box.session.write()
	assert sorted(TagDocument(track.fullpath).artwork()) == sorted([fixtures.cover(), fixtures.cover("green")])


def test_slash_toggle_is_checked_and_updates_preferences(editor: tuple, tools_menu: Mock) -> None:
	box = editor[0]
	box.tauon.prefs = SimpleNamespace(tag_editor_auto_slashes=True)
	box.open_tools(500, 100)
	item = next(item for item in tools_menu.items if item.title == "Automatically split slashes")
	assert item.check_test()
	item.func()
	assert not item.check_test()
	assert not box.tauon.prefs.tag_editor_auto_slashes
	box.boxes["artist"].set_text("One / Two")
	assert box._flush_fields()
	assert box.session.common_values("artist", main=True) == ["One / Two"]
	item.func()
	assert item.check_test()
	box.boxes["artist"].text += " / Three"
	assert box._flush_fields()
	assert box.session.common_values("artist", main=True) == ["One / Two", "Three"]


@pytest.mark.parametrize("extension", FORMATS)
def test_spaced_slash_values_roundtrip_and_artist_ids_survive(
	editor: tuple, make_audio: Callable, extension: str
) -> None:
	box = editor[0]
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.set_entry("musicbrainz_artistid", ["Original ID"])
	doc.save()
	box.session = TagEditSession([str(path)])
	box._load_fields()
	box.boxes["artist"].set_text("AC/DC / Guest/ Another /Another")
	assert box._flush_fields()
	box.session.write()
	doc = TagDocument(path)
	assert doc.text_values(doc.key_for("artist")) == ["AC/DC", "Guest", "Another", "Another"]
	assert doc.text_values(doc.resolve_key("musicbrainz_artistid")) == ["Original ID"]
