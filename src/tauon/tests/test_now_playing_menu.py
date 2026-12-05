# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

from tauon.t_modules.t_enums import PlayingState
from tauon.t_modules.t_main import MenuTrackRef, Tauon


def make_tauon(playlists: list[list[int]], playing: int, position: int, track_id: int, *, state=PlayingState.PLAYING):
	multi = [SimpleNamespace(playlist_ids=list(ids), uuid_int=100 + i) for i, ids in enumerate(playlists)]

	def id_to_pl(pl_id: int) -> int | None:
		return next((i for i, p in enumerate(multi) if p.uuid_int == pl_id), None)

	pctl = SimpleNamespace(
		playing_state=state,
		track_queue=[track_id],
		queue_step=0,
		master_library={t: SimpleNamespace(index=t, is_cue=False, fullpath=f"{t}.flac") for ids in playlists for t in ids} | {track_id: SimpleNamespace(index=track_id, is_cue=False, fullpath=f"{track_id}.flac")},
		multi_playlist=multi,
		active_playlist_playing=playing,
		active_playlist_viewing=playing,
		playlist_playing_position=position,
		selected_in_playlist=0,
		pl_to_id=lambda pl: multi[pl].uuid_int,
		id_to_pl=id_to_pl,
		notify_database_changed=Mock(),
	)
	pctl.default_playlist = multi[playing].playlist_ids
	pctl.playing_playlist = lambda: multi[pctl.active_playlist_playing].playlist_ids
	pctl.get_track = lambda t: pctl.master_library[t]
	tauon = SimpleNamespace(
		pctl=pctl,
		gui=SimpleNamespace(shift_selection=[], request_tracklist_redraw=Mock()),
		undo=SimpleNamespace(bk_tracks=Mock()),
		reload=Mock(),
		tree_view_box=SimpleNamespace(clear_target_pl=Mock()),
	)
	for name in ("now_playing_ref", "now_playing_in_playlist", "repair_playing_position_after_removals", "ref_playlist", "cue_split_by"):
		setattr(tauon, name, getattr(Tauon, name).__get__(tauon))
	return tauon


def test_ref_uses_playing_position() -> None:
	# The same track twice: the playing copy is the one referenced
	tauon = make_tauon([[1, 2, 1]], playing=0, position=2, track_id=1)
	assert tauon.now_playing_ref() == MenuTrackRef(1, 2, 100)


def test_ref_falls_back_to_index_then_other_playlists() -> None:
	tauon = make_tauon([[1, 2, 3]], playing=0, position=0, track_id=3)
	assert tauon.now_playing_ref() == MenuTrackRef(3, 2, 100)

	tauon = make_tauon([[1, 2], [5, 3]], playing=0, position=0, track_id=3)
	assert tauon.now_playing_ref() == MenuTrackRef(3, 1, 101)


def test_ref_for_track_in_no_playlist() -> None:
	tauon = make_tauon([[1, 2]], playing=0, position=0, track_id=9)
	ref = tauon.now_playing_ref()
	assert ref == MenuTrackRef(9, -1, 100)
	assert not tauon.now_playing_in_playlist(ref)


def test_radio_has_no_ref() -> None:
	tauon = make_tauon([[1, 2]], playing=0, position=0, track_id=1, state=PlayingState.URL_STREAM)
	assert tauon.now_playing_ref() is None
	assert not tauon.now_playing_in_playlist(None)


def test_remove_takes_out_the_playing_copy() -> None:
	tauon = make_tauon([[1, 2, 1, 4]], playing=0, position=2, track_id=1)
	tauon.gui.shift_selection = [3]
	tauon.pctl.selected_in_playlist = 3
	ref = tauon.now_playing_ref()
	Tauon.now_playing_remove(tauon, ref)
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1, 2, 4]
	assert tauon.gui.shift_selection == [2]
	assert tauon.pctl.selected_in_playlist == 2
	tauon.undo.bk_tracks.assert_called_once_with(0, [(2, 1)])
	# A stale reference does nothing
	Tauon.now_playing_remove(tauon, ref)
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1, 2, 4]


def test_cue_check_reads_the_reference_playlist() -> None:
	tauon = make_tauon([[1], [2, 3]], playing=0, position=0, track_id=1)
	for t in (2, 3):
		tauon.pctl.master_library[t].is_cue = True
		tauon.pctl.master_library[t].fullpath = "album.flac"
	ref = MenuTrackRef(2, 0, 101)
	# The viewed playlist doesn't have the other subtrack, the reference's does
	assert not tauon.cue_split_by([2])
	assert tauon.cue_split_by([2], tauon.ref_playlist(ref))
