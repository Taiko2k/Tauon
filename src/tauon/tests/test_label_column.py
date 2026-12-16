# Copyright © 2026, Tauon contributors

from collections.abc import Callable
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

import mutagen
import pytest
from mutagen.mp4 import MP4FreeForm

from tauon.t_modules import t_main
from tauon.t_modules.t_db_state import snapshot_database
from tauon.t_modules.t_tagedit import TagDocument
from tauon.tests import test_db_state, test_tagedit

audio_files = test_tagedit.audio_files
make_audio = test_tagedit.make_audio


def scanner() -> t_main.Tauon:
	owner = object.__new__(t_main.Tauon)
	owner.formats = SimpleNamespace(GME=[], MOD=[], VID=[])
	owner.gme, owner.mpt = None, None
	owner.pctl = SimpleNamespace(track_queue=[])
	owner.prefs = SimpleNamespace(artist_joiner="; ")
	return owner


@pytest.mark.parametrize("extension", ["mp3", "wav", "aiff", "flac", "ogg", "opus", "m4a", "wv"])
def test_label_scans_native_values_and_clears_after_removal(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.set_main("label", ["Été Records", "Guest Label", "Guest Label"])
	doc.save()
	owner = scanner()
	track = t_main.TrackClass()
	track.fullpath = str(path)
	owner.tag_scan(track)
	assert track.label == "Été Records; Guest Label; Guest Label"
	assert all(getattr(track, field) is not None for field in ("title", "album", "artist"))
	doc = TagDocument(path)
	doc.set_main("label", "")
	doc.save()
	owner.tag_scan(track)
	assert track.label == ""


@pytest.mark.parametrize("extension", ["flac", "ogg", "opus"])
@pytest.mark.parametrize("key", ["LABEL", "ORGANIZATION", "PUBLISHER"])
def test_vorbis_label_aliases_are_read(make_audio: Callable, extension: str, key: str) -> None:
	path = make_audio(extension)
	audio = mutagen.File(path)
	audio.tags[key] = ["First", "Second"]
	audio.save()
	track = t_main.TrackClass()
	track.fullpath = str(path)
	scanner().tag_scan(track)
	assert track.label == "First; Second"


@pytest.mark.parametrize("extension", ["flac", "ogg", "opus"])
@pytest.mark.parametrize("reverse", [False, True])
def test_vorbis_label_precedence_matches_editor(make_audio: Callable, extension: str, reverse: bool) -> None:
	path = make_audio(extension)
	audio = mutagen.File(path)
	keys = ["LABEL", "ORGANIZATION", "PUBLISHER"]
	for key in reversed(keys) if reverse else keys:
		audio.tags[key] = [key]
	audio.save()
	track = t_main.TrackClass()
	track.fullpath = str(path)
	owner = scanner()
	for expected in keys:
		owner.tag_scan(track)
		assert track.label == expected
		assert TagDocument(path).main_value("label") == expected
		audio = mutagen.File(path)
		del audio.tags[expected]
		audio.save()
	owner.tag_scan(track)
	assert track.label == ""


def test_mp4_label_key_is_case_insensitive(make_audio: Callable) -> None:
	path = make_audio("m4a")
	audio = mutagen.File(path)
	audio.tags["----:com.apple.iTunes:label"] = [MP4FreeForm("Été Records".encode())]
	audio.save()
	track = t_main.TrackClass()
	track.fullpath = str(path)
	scanner().tag_scan(track)
	assert track.label == "Été Records"


def test_label_column_can_be_added_removed_measured_and_sorted() -> None:
	owner = object.__new__(t_main.Tauon)
	owner.gui = SimpleNamespace(pl_st=[["Title", 220, False]], update_layout=False)
	owner.set_menu = Mock(reference=0)

	def add_item(item: t_main.MenuItem) -> None:
		owner.set_menu.items.append(item)

	owner.set_menu.add.side_effect = add_item
	owner.set_menu.add_sub.side_effect = lambda *_args: owner.set_menu.subs.append([])
	owner.set_menu.add_to_sub.side_effect = lambda index, item: owner.set_menu.subs[index].append(item)
	owner.sa_regen_menu()
	item = next(item for item in owner.set_menu.subs[0] if item.title == "Label")
	assert not item.check_test()
	item.func()
	assert owner.gui.pl_st == [["Title", 220, False], ["Label", 220, False]]
	item = next(item for item in owner.set_menu.subs[0] if item.title == "Label")
	assert item.check_test()
	item.func()
	assert owner.gui.pl_st == [["Title", 220, False]]
	tracks = {index: t_main.TrackClass() for index in range(3)}
	for track, label in zip(tracks.values(), ["Zoo", "alpha", ""], strict=True):
		track.label = label
	owner.pctl = SimpleNamespace(master_library=tracks)
	owner.use_natsort = False
	owner.reload = Mock()
	playlist = [0, 1, 2]
	owner.sort_ass(0, custom_list=playlist, custom_name="Label")
	assert playlist == [2, 1, 0]
	owner.sort_ass(0, invert=True, custom_list=playlist, custom_name="Label")
	assert playlist == [0, 1, 2]
	view = object.__new__(t_main.StandardPlaylist)
	view.pctl, view.prefs = owner.pctl, SimpleNamespace()
	assert view.get_column_text("Label", tracks[1], 1) == "alpha"
	assert view.get_column_text("Label", tracks[2], 2) == ""


def test_label_is_saved_in_library_and_old_records_default_to_empty() -> None:
	pctl = test_db_state.make_player()
	track = t_main.TrackClass()
	track.index = 1
	track.label = "Label Records"
	pctl.master_library[1] = track
	queue = SimpleNamespace(auto_queue_lock=RLock(), auto_queue_state=dict)
	state, auto_queue = snapshot_database(pctl, queue)
	assert auto_queue == {}
	record = next(record for record in state[162] if record["index"] == 1)
	loaded = t_main.TrackClass()
	for field, value in record.items():
		setattr(loaded, field, value)
	assert loaded.label == "Label Records"
	del record["label"]
	loaded = t_main.TrackClass()
	for field, value in record.items():
		setattr(loaded, field, value)
	assert loaded.label == ""
