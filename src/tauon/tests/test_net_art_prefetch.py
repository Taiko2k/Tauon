# Copyright © 2026, Tauon contributors

from __future__ import annotations

import os
import threading
import time
from collections import Counter
from types import SimpleNamespace
from typing import TYPE_CHECKING

import requests

from tauon.t_modules.t_net_art import PENDING, FetchCancelled, NetArtFetcher

if TYPE_CHECKING:
	from collections.abc import Callable
	from pathlib import Path
	from typing import Any

WAIT = 2.0


def track(key: str, ext: str = "SUB") -> SimpleNamespace:
	return SimpleNamespace(art_url_key=key, file_ext=ext, is_network=True, title=key)


def until(cond: Callable[[], bool], timeout: float = WAIT) -> bool:
	end = time.monotonic() + timeout
	while time.monotonic() < end:
		if cond():
			return True
		time.sleep(0.005)
	return cond()


def idle(f: NetArtFetcher) -> bool:
	return until(lambda: not f.jobs and f.prefetch_job is None)


class Rig:
	"""Fetcher with a fake download whose per-key behaviour tests control"""

	def __init__(self, tmp_path: Path, on_ready: Callable[[], None] | None = None) -> None:
		self.calls: Counter[str] = Counter()
		self.started: dict[str, threading.Event] = {}
		self.release: dict[str, threading.Event] = {}
		self.cancel_seen: dict[str, bool] = {}
		self.behaviour: dict[str, Callable[[Any, Callable[[], bool]], bytes | None]] = {}
		self.fetcher = NetArtFetcher(str(tmp_path), self._download, on_ready=on_ready)

	def ev(self, d: dict[str, threading.Event], key: str) -> threading.Event:
		return d.setdefault(key, threading.Event())

	def _download(self, t: Any, cancelled: Callable[[], bool]) -> bytes | None:
		key = t.art_url_key
		self.calls[key] += 1
		self.ev(self.started, key).set()
		if key in self.behaviour:
			return self.behaviour[key](t, cancelled)
		return self.gated(t, cancelled)

	def gated(self, t: Any, cancelled: Callable[[], bool]) -> bytes | None:
		"""Read 'chunks' until released, checking cancelled between them"""
		key = t.art_url_key
		release = self.ev(self.release, key)
		end = time.monotonic() + 5
		while not release.is_set():
			if cancelled():
				self.cancel_seen[key] = True
				raise FetchCancelled
			if time.monotonic() > end:
				raise AssertionError("download never released")
			time.sleep(0.005)
		return b"img-" + key.encode()


def in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
	out: list[Any] = []
	th = threading.Thread(target=lambda: out.append(fn()), daemon=True)
	th.start()
	return th, out


def test_concurrent_fetches_of_one_key_download_once(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	t = track("a")
	th1, out1 = in_thread(lambda: f.fetch(t))
	assert rig.ev(rig.started, "a").wait(WAIT)
	th2, out2 = in_thread(lambda: f.fetch(t))
	assert until(lambda: f.jobs.get("a") is not None)
	time.sleep(0.05)
	rig.ev(rig.release, "a").set()
	th1.join(WAIT)
	th2.join(WAIT)
	assert rig.calls["a"] == 1
	assert out1 == out2 == [f.cache_path("a")]
	with open(f.cache_path("a"), "rb") as fh:
		assert fh.read() == b"img-a"


def test_display_fetch_joins_prefetch_in_flight(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	nxt = track("n")
	f.set_prefetch(nxt)
	f.open_gate()
	assert rig.ev(rig.started, "n").wait(WAIT)
	job = f.prefetch_job
	assert job is not None
	assert job.prefetch
	th, out = in_thread(lambda: f.fetch(nxt))
	assert until(lambda: not job.prefetch)
	# A display joined it, so changing the target must not stop it
	f.set_prefetch(track("other"))
	assert not job.cancel
	rig.ev(rig.release, "n").set()
	th.join(WAIT)
	assert out == [f.cache_path("n")]
	assert rig.calls["n"] == 1
	assert "n" not in f.failed
	assert not rig.cancel_seen.get("n")


def test_nothing_downloads_until_gate_opens(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	f.set_prefetch(track("n"))
	assert f.gate_waiting()
	time.sleep(0.05)
	assert rig.calls["n"] == 0
	rig.ev(rig.release, "n").set()
	f.open_gate()
	assert not f.gate_waiting()
	assert idle(f)
	assert rig.calls["n"] == 1
	assert os.path.isfile(f.cache_path("n"))


def test_display_fetch_of_other_key_cancels_prefetch_then_it_restarts(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	nxt, disp = track("n"), track("d")
	# First attempt of n waits to be cancelled; the second completes at once
	attempts: list[int] = []

	def n_behaviour(t: Any, cancelled: Callable[[], bool]) -> bytes | None:
		attempts.append(1)
		if len(attempts) == 1:
			return rig.gated(t, cancelled)
		return b"img-n"

	rig.behaviour["n"] = n_behaviour
	f.set_prefetch(nxt)
	f.open_gate()
	assert rig.ev(rig.started, "n").wait(WAIT)
	th, out = in_thread(lambda: f.fetch(disp))
	assert rig.ev(rig.started, "d").wait(WAIT)
	assert until(lambda: rig.cancel_seen.get("n", False))
	assert until(lambda: len(attempts) == 1 and "n" not in f.jobs)
	assert "n" not in f.failed
	assert not os.path.isfile(f.cache_path("n"))
	rig.ev(rig.release, "d").set()
	th.join(WAIT)
	assert out == [f.cache_path("d")]
	assert idle(f)
	assert rig.calls["n"] == 2
	assert os.path.isfile(f.cache_path("n"))
	assert "n" not in f.failed
	assert f.gate_open
	assert f.target is None  # cleared once the target is cached


def test_skipping_to_the_prefetched_track_keeps_download(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	nxt = track("n")
	f.set_prefetch(nxt)
	f.open_gate()
	assert rig.ev(rig.started, "n").wait(WAIT)
	f.set_prefetch(track("after"), needed=(nxt,))
	time.sleep(0.05)
	rig.ev(rig.release, "n").set()
	assert until(lambda: os.path.isfile(f.cache_path("n")))
	assert not rig.cancel_seen.get("n")
	assert "n" not in f.failed
	assert rig.calls["n"] == 1


def test_skipping_past_the_prefetched_track_cancels_it(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	f.set_prefetch(track("n"))
	f.open_gate()
	assert rig.ev(rig.started, "n").wait(WAIT)
	f.set_prefetch(track("other"), needed=(track("unrelated"),))
	assert until(lambda: rig.cancel_seen.get("n", False))
	assert idle(f)
	assert not os.path.isfile(f.cache_path("n"))
	assert "n" not in f.failed
	assert f.gate_waiting()
	assert rig.calls["other"] == 0


def test_failed_download_is_held_off(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	rig.behaviour["a"] = lambda _t, _c: None
	t = track("a")
	assert f.fetch(t) is None
	assert "a" in f.failed
	assert f.fetch(t) is None
	assert rig.calls["a"] == 1


def test_waiters_of_a_failed_download_get_none(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher

	def slow_none(_t: Any, _c: Callable[[], bool]) -> None:
		rig.ev(rig.release, "a").wait(WAIT)

	rig.behaviour["a"] = slow_none
	t = track("a")
	th1, out1 = in_thread(lambda: f.fetch(t))
	assert rig.ev(rig.started, "a").wait(WAIT)
	th2, out2 = in_thread(lambda: f.fetch(t))
	time.sleep(0.05)
	rig.ev(rig.release, "a").set()
	th1.join(WAIT)
	th2.join(WAIT)
	assert out1 == [None]
	assert out2 == [None]
	assert rig.calls["a"] == 1


def test_unreachable_server_holds_off_its_other_art_only(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher

	def down(_t: Any, _c: Callable[[], bool]) -> bytes:
		raise requests.ConnectionError("down")

	rig.behaviour["a"] = down
	rig.behaviour["b"] = lambda _t, _c: b"b"
	rig.behaviour["j"] = lambda _t, _c: b"j"
	assert f.fetch(track("a", "SUB")) is None
	assert "SUB" in f.server_failed
	assert f.fetch(track("b", "SUB")) is None
	assert rig.calls["b"] == 0
	assert f.fetch(track("j", "JELY")) == f.cache_path("j")
	assert rig.calls["j"] == 1


def test_file_is_written_atomically(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	seen: list[bool] = []

	def b(_t: Any, _c: Callable[[], bool]) -> bytes:
		seen.append(os.path.exists(f.cache_path("a")))
		return b"data"

	rig.behaviour["a"] = b
	path = f.fetch(track("a"))
	assert seen == [False]
	assert path is not None
	assert os.path.isfile(path)
	assert not [n for n in os.listdir(tmp_path) if n.endswith(".part")]


def test_non_blocking_fetch_returns_pending_then_path(tmp_path: Path) -> None:
	ready: list[int] = []
	rig = Rig(tmp_path, on_ready=lambda: ready.append(1))
	f = rig.fetcher
	t = track("a")
	assert f.fetch(t, block=False, grace=0.05) is PENDING
	assert rig.ev(rig.started, "a").wait(WAIT)
	start = time.monotonic()
	assert f.fetch(t, block=False, grace=0.05) is PENDING
	assert time.monotonic() - start < 0.04  # no grace wait when joining
	assert rig.calls["a"] == 1
	rig.ev(rig.release, "a").set()
	assert idle(f)
	assert f.fetch(t, block=False) == f.cache_path("a")
	assert rig.calls["a"] == 1
	assert until(lambda: len(ready) == 1)
	time.sleep(0.05)
	assert ready == [1]


def test_prefetch_of_cached_target_starts_nothing(tmp_path: Path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	with open(f.cache_path("n"), "wb") as fh:
		fh.write(b"x")
	f.set_prefetch(track("n"))
	f.open_gate()
	assert rig.calls["n"] == 0
	assert f.target is None


def test_fast_skipping_on_the_ui_thread_runs_at_most_two_downloads(tmp_path: Path) -> None:
	ready: list[int] = []
	rig = Rig(tmp_path, on_ready=lambda: ready.append(1))
	f = rig.fetcher
	assert f.fetch(track("a"), block=False) is PENDING
	assert f.fetch(track("b"), block=False) is PENDING
	assert rig.ev(rig.started, "a").wait(WAIT)
	assert rig.ev(rig.started, "b").wait(WAIT)
	# A third track skipped to waits rather than starting another download
	assert f.fetch(track("c"), block=False) is PENDING
	time.sleep(0.05)
	assert rig.calls["c"] == 0
	assert "c" not in f.jobs
	# A worker thread's blocking fetch isn't held back by the cap
	th, out = in_thread(lambda: f.fetch(track("w")))
	assert rig.ev(rig.started, "w").wait(WAIT)
	rig.ev(rig.release, "w").set()
	th.join(WAIT)
	assert out == [f.cache_path("w")]
	# Once one finishes, the next frame's request starts it
	rig.ev(rig.release, "a").set()
	assert until(lambda: "a" not in f.jobs)
	assert ready  # a frame is asked for, so the waiting view tries again
	assert f.fetch(track("c"), block=False) is PENDING
	assert rig.ev(rig.started, "c").wait(WAIT)
	rig.ev(rig.release, "b").set()
	rig.ev(rig.release, "c").set()
	assert idle(f)
	assert rig.calls == Counter({"a": 1, "b": 1, "c": 1, "w": 1})


def test_a_failed_ui_download_still_asks_for_a_frame(tmp_path: Path) -> None:
	ready: list[int] = []
	rig = Rig(tmp_path, on_ready=lambda: ready.append(1))
	rig.behaviour["x"] = lambda _t, _c: None
	assert rig.fetcher.fetch(track("x"), block=False) in (PENDING, None)
	assert idle(rig.fetcher)
	assert ready == [1]
