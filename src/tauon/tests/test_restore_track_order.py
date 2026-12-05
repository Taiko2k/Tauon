import os

os.environ["SDL_DISABLE_METADATA"] = "1" # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0" # Disable doc generation

from tauon.t_modules.t_extra import TauonPlaylist, restore_track_order


def test_restores_saved_order() -> None:
	assert restore_track_order([3, 1, 2], [1, 2, 3]) == [3, 1, 2]


def test_new_tracks_go_to_end_in_current_order() -> None:
	assert restore_track_order([3, 1, 2], [5, 1, 2, 3, 4]) == [3, 1, 2, 5, 4]


def test_removed_tracks_stay_removed() -> None:
	assert restore_track_order([3, 1, 2], [2, 3]) == [3, 2]


def test_duplicates_are_counted() -> None:
	assert restore_track_order([1, 2, 1], [1, 1, 2]) == [1, 2, 1]
	assert restore_track_order([1, 2, 1], [2, 1]) == [1, 2]
	assert restore_track_order([1, 2], [2, 1, 1]) == [1, 2, 1]


def test_old_saved_playlists_load_without_snapshot() -> None:
	playlist = TauonPlaylist(
		title="a", playing=0, playlist_ids=[1], position=0, hide_title=False, selected=0,
		uuid_int=1, last_folder=[], hidden=False, locked=False, parent_playlist_id=0,
		persist_time_positioning=False)
	assert playlist.pre_sort_ids == []
	assert TauonPlaylist(**playlist.__dict__).pre_sort_ids == []
