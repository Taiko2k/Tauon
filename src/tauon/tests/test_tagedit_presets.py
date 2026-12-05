# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import Mock

import mutagen
import pytest

from tauon.t_modules.t_tagedit import TagDocument, TagEditSession
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio
editor = fixtures.editor

PRESETS = {
	"comment": ("COMM::eng", "comment", "Comment", "©cmt"),
	"bpm": ("TBPM", "bpm", "BPM", "tmpo"),
	"copyright": ("TCOP", "copyright", "Copyright", "cprt"),
	"isrc": ("TSRC", "isrc", "ISRC", "----:com.apple.iTunes:ISRC"),
	"language": ("TLAN", "language", "Language", "----:com.apple.iTunes:LANGUAGE"),
	"conductor": ("TPE3", "conductor", "Conductor", "----:com.apple.iTunes:CONDUCTOR"),
	"originalartist": ("TOPE", "originalartist", "Original Artist", "----:com.apple.iTunes:ORIGINALARTIST"),
	"remixer": ("TPE4", "remixer", "MixArtist", "----:com.apple.iTunes:REMIXER"),
	"lyricist": ("TEXT", "lyricist", "Lyricist", "----:com.apple.iTunes:LYRICIST"),
	"encodedby": ("TENC", "encodedby", "EncodedBy", "©too"),
	"artistsort": ("TSOP", "artistsort", "Artistsort", "soar"),
	"albumsort": ("TSOA", "albumsort", "Albumsort", "soal"),
	"titlesort": ("TSOT", "titlesort", "Titlesort", "sonm"),
	"grouping": ("TIT1", "grouping", "Grouping", "©grp"),
	"subtitle": ("TIT3", "subtitle", "Subtitle", "----:com.apple.iTunes:SUBTITLE"),
	"unsyncedlyrics": ("USLT::eng", "unsyncedlyrics", "unsyncedlyrics", "©lyr"),
	"syncedlyrics": ("SYLT::eng", "syncedlyrics", "syncedlyrics", "----:com.apple.iTunes:SYNCEDLYRICS"),
}
FAMILIES = ("ID3", "Vorbis", "APE", "MP4")


@pytest.mark.parametrize("extension", ["mp3", "flac", "wv", "m4a"])
def test_original_artist_alias_preserves_multiple_values_and_clears(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	key = PRESETS["originalartist"][FAMILIES.index(doc.family)]
	assert doc.resolve_key("Original artist") == key
	doc.set_entry("Original artist", ["Original performer", "Guest", "Guest"])
	doc.save()
	after = TagDocument(path)
	assert after.text_values(key) == ["Original performer", "Guest", "Guest"]
	after.set_entry("Original artist", "")
	after.save()
	assert key not in mutagen.File(path).tags


@pytest.mark.parametrize("extension", ["mp3", "wav", "aiff", "flac", "ogg", "opus", "m4a", "wv"])
def test_label_and_composer_round_trip_lists_and_clear(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	keys = {
		"ID3": ("TPUB", "TCOM"),
		"Vorbis": ("label", "composer"),
		"APE": ("Label", "Composer"),
		"MP4": ("----:com.apple.iTunes:LABEL", "©wrt"),
	}[doc.family]
	for field in ("label", "composer"):
		doc.set_main(field, ["One; Two", "Guest", "Guest"])
	doc.save()
	tags = mutagen.File(path).tags
	assert all(key in tags for key in keys)
	after = TagDocument(path)
	for field in ("label", "composer"):
		assert after.text_values(after.key_for(field)) == ["One; Two", "Guest", "Guest"]
		after.set_main(field, [])
	after.save()
	assert all(key not in mutagen.File(path).tags for key in keys)


@pytest.mark.parametrize("first", ["mp3", "flac", "wv", "m4a"])
@pytest.mark.parametrize("field", PRESETS)
def test_presets_use_native_keys_and_write_to_mixed_selection(
	editor: tuple, make_audio: Callable, first: str, field: str
) -> None:
	box = editor[0]
	extensions = [first, *(extension for extension in ("mp3", "flac", "wv", "m4a") if extension != first)]
	paths = [make_audio(extension, f"preset-{extension}") for extension in extensions]
	before = [path.read_bytes() for path in paths]
	box.session = TagEditSession(list(map(str, paths)))
	original = {
		doc.path: doc.text_values(PRESETS[field][FAMILIES.index(doc.family)]) or [] for doc in box.session.documents
	}
	box.tab = 1
	box._load_fields()
	box.add_preset(field)
	box.show_message.assert_not_called()
	first_doc = box.session.documents[0]
	assert box.row_key == PRESETS[field][FAMILIES.index(first_doc.family)]
	value = "120" if field == "bpm" else "[00:01.000]First\n[00:02.000]Second" if field == "syncedlyrics" else "Text"
	box.row_box.set_text(value)
	assert box._flush_fields()
	assert [path.read_bytes() for path in paths] == before
	assert box.session.write() == 4
	for path in paths:
		doc = TagDocument(path)
		key = PRESETS[field][FAMILIES.index(doc.family)]
		assert key in doc.tags
		if field == "bpm" and doc.family == "MP4":
			assert doc.tags[key] == [120]
		else:
			assert doc.text_values(key) == original[path] + [value]


def test_main_label_and_composer_drafts_rollback_in_mixed_scope(editor: tuple, make_audio: Callable) -> None:
	box = editor[0]
	paths = [make_audio(extension, f"main-{extension}") for extension in ("mp3", "flac", "m4a", "wv")]
	for index, path in enumerate(paths):
		doc = TagDocument(path)
		doc.set_main("label", [f"Label {index}", "Guest"])
		doc.set_main("composer", [f"Composer {index}"])
		doc.save()
	before = [path.read_bytes() for path in paths]
	box.session = TagEditSession(list(map(str, paths)))
	box._load_fields()
	assert box.value_lists["label"] is None
	for field in ("label", "composer"):
		box.boxes[field].set_values(["Shared", "Shared"])
	assert box._flush_fields()
	box._rollback_field("label", main=True)
	assert not box._field_edited("label")
	assert box._field_edited("composer")
	assert [path.read_bytes() for path in paths] == before
	box.session.write()
	for index, path in enumerate(paths):
		doc = TagDocument(path)
		assert doc.text_values(doc.key_for("label")) == [f"Label {index}", "Guest"]
		assert doc.text_values(doc.key_for("composer")) == ["Shared", "Shared"]


def test_unified_misc_only_shows_present_lyrics_and_keeps_other_tags(editor: tuple) -> None:
	box = editor[0]
	assert not any(row.lyrics for row in box._misc_rows())
	box.session.edit_values("comment", ["Comment"])
	for field, value in (("unsyncedlyrics", "Verse\nLine"), ("syncedlyrics", "[00:01.000]Verse")):
		box.add_preset(field)
		box.row_box.set_text(value)
		assert box._flush_fields()
	box.row_key = None
	rows = box._misc_rows()
	assert {row.key for row in rows} >= {"comment", "unsyncedlyrics", "syncedlyrics"}
	assert sum(row.lyrics for row in rows) == 2
	box.session.edit_values("label", ["Label"], main=True)
	box.session.edit_values("composer", ["Composer"], main=True)
	assert not {"label", "composer"} & {row.key for row in box._misc_rows()}
	box.tab = 1
	box.render()
	assert not any(call.args[1] == "Lyrics" for call in box.ddt.text.call_args_list)


@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
def test_presets_native_overlay_closes_with_escape(
	editor: tuple, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], scale: int
) -> None:
	from tauon.t_modules import t_main  # noqa: PLC0415

	box = editor[0]
	box.tab = 1
	box.window_size[:] = size
	box.gui.scale = scale
	box.tauon.bag = SimpleNamespace(loaded_asset_dc={})
	box.gui.panelY = 0
	box.inp.to_screen = lambda x, y: (x, y)
	monkeypatch.setattr(t_main, "asset_loader", Mock(return_value=None))
	monkeypatch.setattr(t_main.Menu, "instances", [])
	monkeypatch.setattr(t_main.Menu, "active", False)
	box.open_presets(size[0] - 20, size[1] - 100)
	menu = box.presets_menu
	assert menu.active
	assert t_main.Menu.active
	assert not menu.use_popup
	assert menu.pos[1] + menu.popup_size()[1] <= size[1]
	assert {item.title for item in menu.items} >= {"Unsynced lyrics", "Synced lyrics", "Comment"}
	assert {item.title for sub in menu.subs for item in sub} >= {"Original artist", "Conductor", "Remixer", "Artist"}
	box.inp.key_esc_press = True
	box.render()
	assert box.active
	assert not menu.active
	assert not t_main.Menu.active


def test_normal_window_shows_label_and_composer_without_paging(editor: tuple) -> None:
	box = editor[0]
	box._input = Mock()
	box.render()
	assert {call.args[0] for call in box._input.call_args_list} >= {"label", "composer", "title", "genre"}


def test_main_label_reads_and_clears_vorbis_publisher_aliases(make_audio: Callable) -> None:
	path = make_audio("flac")
	audio = mutagen.File(path)
	audio.tags["ORGANIZATION"] = ["Publisher", "Guest"]
	audio.tags["PUBLISHER"] = ["Publisher", "Guest"]
	audio.save()
	doc = TagDocument(path)
	assert doc.text_values(doc.key_for("label")) == ["Publisher", "Guest"]
	doc.set_main("label", ["New label"])
	doc.save()
	after = TagDocument(path)
	assert after.tags["ORGANIZATION"] == ["New label"]
	assert after.tags["PUBLISHER"] == ["New label"]
	after.set_main("label", [])
	after.save()
	assert not {"label", "organization", "publisher"} & set(mutagen.File(path).tags)


def test_label_main_mapping_preserves_id3_custom_label(make_audio: Callable) -> None:
	path = make_audio("mp3")
	doc = TagDocument(path)
	doc.set_entry("TXXX:label", "Custom value")
	doc.set_main("label", ["Record label"])
	doc.save()
	session = TagEditSession([str(path)])
	assert session.common_values("label", main=True) == ["Record label"]
	assert "TXXX:label" in {entry.key for entry in session.entries(None)}
	session.edit_values("label", [], main=True)
	session.write()
	after = TagDocument(path)
	assert "TPUB" not in after.tags
	assert after.text_values("TXXX:label") == ["Custom value"]
