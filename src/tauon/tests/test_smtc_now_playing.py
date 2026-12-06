# Copyright © 2026, Tauon contributors

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from tauon.t_modules.t_enums import PlayingState
from tauon.t_modules.t_main import PlayerCtl


def make_player() -> tuple[PlayerCtl, threading.Event, list[int]]:
	gate = threading.Event()
	resolved: list[int] = []

	def thumb_path(track: SimpleNamespace) -> str:
		gate.wait(5)
		resolved.append(track.index)
		return f"C:/cache/{track.index}.jpg"

	player = PlayerCtl.__new__(PlayerCtl)
	player.tauon = SimpleNamespace(
		tray_releases=0,
		tray_lock=threading.Lock(),
		bag=SimpleNamespace(nowplaying_helper=None),
		thumb_tracks=SimpleNamespace(path=thumb_path),
	)
	player.prefs = SimpleNamespace(art_bg=False)
	player.gui = SimpleNamespace(mode=None)
	player.mpris = None
	player.windows_progress = Mock()
	player.smtc = True
	player.sm = Mock()
	player.smtc_lock = threading.Lock()
	player.nowplaying_art_generation = 0
	player.nowplaying_art_track_index = -1
	player.nowplaying_art_path = ""
	player.nowplaying_art_ready = False
	player.playing_state = PlayingState.PLAYING
	player.current = SimpleNamespace(index=1, title="Title", artist="Artist")
	player.playing_object = lambda: player.current
	return player, gate, resolved


def sent_thumbs(player: PlayerCtl) -> list[str]:
	thumbs = []
	for call in player.sm.update.call_args_list:
		data, length = call.args[5], call.args[6]
		thumbs.append(data[2:2 + length * 2].decode("utf-16-le"))
	return thumbs


def wait_for_updates(player: PlayerCtl, count: int) -> None:
	deadline = time.monotonic() + 5
	while player.sm.update.call_count < count and time.monotonic() < deadline:
		time.sleep(0.01)


def test_refresh_does_not_wait_for_the_cover() -> None:
	player, gate, _ = make_player()
	player.refresh_now_playing()

	assert sent_thumbs(player) == [""]

	gate.set()
	wait_for_updates(player, 2)
	assert sent_thumbs(player) == ["", "C:\\cache\\1.jpg"]


def test_same_track_reuses_the_cover() -> None:
	player, gate, resolved = make_player()
	gate.set()
	player.refresh_now_playing()
	wait_for_updates(player, 2)

	player.playing_state = PlayingState.PAUSED
	player.refresh_now_playing()

	assert resolved == [1]
	assert sent_thumbs(player)[-1] == "C:\\cache\\1.jpg"
	assert player.sm.update.call_args.args[0] == 2


def test_cover_for_a_skipped_track_is_dropped() -> None:
	player, gate, resolved = make_player()
	player.refresh_now_playing()
	player.current = SimpleNamespace(index=2, title="Next", artist="Artist")
	player.refresh_now_playing()

	gate.set()
	wait_for_updates(player, 3)
	time.sleep(0.05)

	assert "C:\\cache\\1.jpg" not in sent_thumbs(player)
	assert sent_thumbs(player)[-1] == "C:\\cache\\2.jpg"


def test_lengths_count_utf16_units() -> None:
	player, _, _ = make_player()
	player.current = SimpleNamespace(index=1, title="a\U0001f600", artist="")
	player.update_smtc(player.current)

	args = player.sm.update.call_args.args
	assert args[2] == 3
	assert args[1][2:].decode("utf-16-le") == "a\U0001f600"
	assert args[4] == 0
