"""Clean Database! must not drop the current track or break the history position (#2418)."""

from types import SimpleNamespace
from unittest.mock import Mock

from tauon.t_modules import t_main
from tauon.tests.test_db_state import Playlist, Track, make_player, queue_item


def stopped_player() -> SimpleNamespace:
	pctl = make_player()
	pctl.playing_state = t_main.PlayingState.STOPPED
	pctl.purge_track = lambda track_id, fast=False: t_main.PlayerCtl.purge_track(pctl, track_id, fast)
	return pctl


def test_purge_after_current_keeps_queue_step() -> None:
	pctl = stopped_player()
	pctl.track_queue = [1, 2, 2]
	pctl.queue_step = 0
	t_main.PlayerCtl.purge_track(pctl, 2)
	assert pctl.track_queue == [1]
	assert pctl.queue_step == 0


def test_purge_before_current_shifts_queue_step() -> None:
	pctl = stopped_player()
	pctl.track_queue = [2, 1, 2, 3]
	pctl.queue_step = 3
	t_main.PlayerCtl.purge_track(pctl, 2)
	assert pctl.track_queue == [1, 3]
	assert pctl.track_queue[pctl.queue_step] == 3


def test_purge_last_history_entry_leaves_valid_step() -> None:
	pctl = stopped_player()
	pctl.track_queue = [3]
	pctl.queue_step = 0
	t_main.PlayerCtl.purge_track(pctl, 3)
	assert pctl.track_queue == []
	assert pctl.queue_step == 0


def run_clean(pctl: SimpleNamespace) -> SimpleNamespace:
	tauon = SimpleNamespace(pctl=pctl, show_message=Mock(), gui=SimpleNamespace(suggest_clean_db=True))
	t_main.Tauon.clean_db_fast(tauon)
	return tauon


def test_clean_keeps_current_and_queued_tracks() -> None:
	pctl = stopped_player()
	pctl.master_library.update({4: Track(4), 5: Track(5), 6: Track(6), 7: Track(7)})
	pctl.master_count = 8
	# 4 is current, 5 and 6 are queued, 7 is orphaned
	pctl.track_queue = [1, 4]
	pctl.queue_step = 1
	pctl.force_queue = [queue_item(5), queue_item(6, tracks=[queue_item(6)])]

	run_clean(pctl)

	assert set(pctl.master_library) == {1, 2, 3, 4, 5, 6}
	assert pctl.track_queue[pctl.queue_step] == 4
	assert t_main.PlayerCtl.playing_object(pctl) is pctl.master_library[4]


def test_clean_removes_orphaned_history_without_losing_current() -> None:
	pctl = stopped_player()
	pctl.master_library[4] = Track(4)
	pctl.master_count = 5
	pctl.multi_playlist = [Playlist(100, [1, 2, 3])]
	pctl.default_playlist = pctl.multi_playlist[0].playlist_ids
	# Went back in history: current is 1, orphan 4 sits after it
	pctl.track_queue = [1, 4]
	pctl.queue_step = 0

	run_clean(pctl)

	assert 4 not in pctl.master_library
	assert pctl.track_queue == [1]
	assert t_main.PlayerCtl.playing_object(pctl) is pctl.master_library[1]
