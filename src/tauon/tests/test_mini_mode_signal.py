# Copyright © 2026, Tauon contributors

"""Signal mini mode lists titles from the playlist that is playing, not the one being viewed."""

from types import SimpleNamespace

from tauon.t_modules.t_main import MiniModeSignal, PlayerCtl
from tauon.t_modules.t_enums import PlayingState


def make_signal(playing: bool = True) -> MiniModeSignal:
	pctl = PlayerCtl.__new__(PlayerCtl)
	pctl.multi_playlist = [
		SimpleNamespace(uuid_int=100, playlist_ids=[1, 2, 3]),
		SimpleNamespace(uuid_int=200, playlist_ids=[4, 5, 6, 7]),
	]
	pctl.master_library = {i: SimpleNamespace(index=i) for i in range(1, 8)}
	pctl.active_playlist_playing = 1
	pctl.active_playlist_viewing = 0
	pctl.default_playlist = pctl.multi_playlist[0].playlist_ids
	pctl.selected_in_playlist = 2
	pctl.playlist_playing_position = 1 if playing else -1
	pctl.playing_state = PlayingState.PLAYING if playing else PlayingState.STOPPED
	pctl.track_queue = [5] if playing else []
	pctl.queue_step = 0
	signal = MiniModeSignal.__new__(MiniModeSignal)
	signal.pctl = pctl
	signal.focus_ready = False
	signal.focus_playlist = -1
	signal.focus_position = 0.0
	signal.motion_timer = SimpleNamespace(force_set=lambda _t: None, hit=lambda: 0.01)
	return signal


def test_highlighted_title_is_the_playing_track() -> None:
	signal = make_signal()
	playlist = signal.playlist().playlist_ids
	assert playlist[signal._current_playlist_position()] == signal.pctl.playing_object().index


def test_viewed_playlist_is_listed_when_nothing_plays() -> None:
	signal = make_signal(playing=False)
	assert signal.playlist().uuid_int == 100
	assert signal._current_playlist_position() == 2


def test_list_snaps_when_the_playlist_changes_and_glides_within_it() -> None:
	signal = make_signal()
	signal._update_focus_position(1)
	assert signal.focus_position == 1
	signal._update_focus_position(3)
	assert 1 < signal.focus_position < 3
	signal.pctl.active_playlist_playing = 0
	signal._update_focus_position(2)
	assert signal.focus_position == 2


def test_clicked_title_keeps_its_playlist_playing() -> None:
	signal = make_signal()
	pctl = signal.pctl

	def jump(index: int, pl_position: int) -> None:
		pctl.active_playlist_playing = pctl.active_playlist_viewing
		pctl.track_queue = [index]
		pctl.playlist_playing_position = pl_position

	pctl.jump = jump
	signal.pending_track_jump = (7, 3, 200)
	signal._jump_pending()
	assert signal.pending_track_jump is None
	assert (pctl.active_playlist_playing, pctl.active_playlist_viewing) == (1, 0)
	assert signal.playlist().playlist_ids[signal._current_playlist_position()] == 7
