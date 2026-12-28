"""Background playlist rebuilds only land between frames (#2530)."""

# Copyright © 2026, Tauon contributors

from __future__ import annotations

import threading
import time
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

from tauon.t_modules import t_main


def make_tauon() -> t_main.Tauon:
	tauon = t_main.Tauon.__new__(t_main.Tauon)
	tauon.pctl = t_main.PlayerCtl.__new__(t_main.PlayerCtl)
	tauon.pctl.frame_jobs = deque()
	tauon.pctl.running = True
	tauon.wake = Mock()
	return tauon


def start_swap(tauon: t_main.Tauon, ids: list[int], tracks: list[int]) -> threading.Thread:
	thread = threading.Thread(target=tauon.swap_playlist_ids, args=(ids, tracks), daemon=True)
	thread.start()
	deadline = time.monotonic() + 5
	while not tauon.pctl.frame_jobs and time.monotonic() < deadline:
		time.sleep(0.001)
	return thread


def test_a_worker_swap_waits_for_the_main_thread() -> None:
	tauon = make_tauon()
	ids = [1, 2, 3, 4]
	thread = start_swap(tauon, ids, [1])
	assert ids == [1, 2, 3, 4]
	assert thread.is_alive()
	tauon.wake.assert_called_once()

	tauon.pctl.run_frame_jobs()
	thread.join(5)
	assert not thread.is_alive()
	assert ids == [1]


def test_the_main_thread_swaps_at_once() -> None:
	tauon = make_tauon()
	ids = [1, 2]
	tauon.swap_playlist_ids(ids, [2])
	assert ids == [2]
	assert not tauon.pctl.frame_jobs


def test_a_waiting_swap_ends_when_the_app_closes() -> None:
	tauon = make_tauon()
	ids = [1, 2]
	thread = start_swap(tauon, ids, [2])
	tauon.pctl.running = False
	thread.join(5)
	assert not thread.is_alive()
	assert ids == [2]


def test_a_failing_change_still_releases_the_worker() -> None:
	tauon = make_tauon()
	done = threading.Event()
	tauon.pctl.frame_jobs.append((Mock(side_effect=RuntimeError), done))
	tauon.pctl.run_frame_jobs()
	assert done.is_set()


def test_cleaned_tracks_leave_every_playlist_at_once() -> None:
	pctl = make_tauon().pctl
	pctl.album_dex = [0, 2]
	lists = [[1, 2, 3, 2], [4], []]
	pctl.multi_playlist = [SimpleNamespace(playlist_ids=ids) for ids in lists]
	pctl.remove_from_playlists({2, 3})
	# In place, as the viewed playlist is held elsewhere too
	assert lists == [[1], [4], []]
	assert pctl.album_dex == []
