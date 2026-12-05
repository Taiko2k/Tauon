# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_enums import PlayingState
from tauon.t_modules.t_main import PlayerCtl


def make_player(reload_state: tuple[int, float] | None, enabled: bool = True) -> PlayerCtl:
	player = PlayerCtl.__new__(PlayerCtl)
	player.prefs = SimpleNamespace(reload_play_state=enabled, reload_state=reload_state)
	player.tauon = SimpleNamespace(thread_manager=SimpleNamespace(ready_playback=Mock()), stream_proxy=None)
	player.radiobox = SimpleNamespace(loaded_station="station")
	player.master_library = {7: SimpleNamespace(index=7, fullpath="/music/a.flac", start_time=0, length=200.0, position=None)}
	player.multi_playlist = [SimpleNamespace(persist_time_positioning=False)]
	player.active_playlist_playing = 0
	player.track_queue = [7]
	player.queue_step = 0
	player.playing_state = PlayingState.STOPPED
	player.playing_time = 0.0
	player.decode_time = 0.0
	player.jump_time = 0.0
	player.playerCommand = ""
	player.playerCommandReady = False
	player.reset_ab_repeat_on_track_change = Mock()
	player.update_change = Mock()
	player.deduct_shuffle = Mock()
	player.refresh_now_playing = Mock()
	player.play = Mock()
	return player


def test_paused_state_restores_paused_without_opening() -> None:
	player = make_player((PlayingState.PAUSED, 83.5))
	player.restore_play_state()

	assert player.playing_state == PlayingState.PAUSED
	assert player.playing_time == 83.5
	assert player.decode_time == 83.5
	assert player.playing_length == 200.0
	assert player.target_object is player.master_library[7]
	assert player.radiobox.loaded_station is None
	assert not player.playerCommandReady
	player.play.assert_not_called()


def test_playing_state_resumes_playback() -> None:
	player = make_player((PlayingState.PLAYING, 42.0))
	player.restore_play_state()

	assert player.jump_time == 42.0
	player.play.assert_called_once()


@pytest.mark.parametrize(("state", "enabled", "queue"), [
	((PlayingState.PAUSED, 10.0), False, [7]),
	(None, True, [7]),
	((PlayingState.PAUSED, 10.0), True, []),
])
def test_nothing_restored(state: tuple[int, float] | None, enabled: bool, queue: list[int]) -> None:
	player = make_player(state, enabled)
	player.track_queue = queue
	player.restore_play_state()

	assert player.playing_state == PlayingState.STOPPED
	assert player.prefs.reload_state is None
	player.play.assert_not_called()
