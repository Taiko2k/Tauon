"""Checks for the loopback MCP API (t_mcp)."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
from types import SimpleNamespace

# conftest mocks the native bridge, so the real module imports headless.
# Stubs mirror its API on purpose: these tests exist to catch drift between
# t_mcp and the PlayerCtl/StarStore surface it relies on.
from tauon.t_modules.t_main import PlayingState


def _free_port() -> int:
	with socket.socket() as sock:
		sock.bind(("127.0.0.1", 0))
		return sock.getsockname()[1]


def _track(index: int, title: str, artist: str, album: str, length: float) -> SimpleNamespace:
	return SimpleNamespace(index=index, title=title, artist=artist, album=album, length=length, filename=f"{index}.flac")


def _stubs() -> tuple[SimpleNamespace, SimpleNamespace]:
	library = {
		0: _track(0, "Sun", "A", "Album One", 200),
		1: _track(1, "Moon", "B", "Album Two", 300),
		2: _track(2, "Star", "C", "Album Three", 400),
	}
	star_store = SimpleNamespace(
		db={
			("A", "Sun", "0.flac"): SimpleNamespace(playtime=600.0, rating=10),  # 3 plays, loved
			("B", "Moon", "1.flac"): SimpleNamespace(playtime=300.0, rating=4),  # 1 play
			# track 2: unrated, never played
		},
		object_key=lambda t: (t.artist, t.title, t.filename),
		set_rating_calls=[],
	)
	star_store.set_rating_calls = []
	star_store.set_rating = lambda index, value, write=False, push=False: star_store.set_rating_calls.append((index, value))

	pctl = SimpleNamespace(
		master_library=library,
		star_store=star_store,
		playing_time=42.0,
		playing_state=PlayingState.PLAYING,
		random_mode=True,
		repeat_mode=False,
		track_queue=[0, 1],
		playing_object=lambda: library[0],
		multi_playlist=[],
		gen_codes={},
		_pl_counter=[9000],
		pl_gen=lambda title="Default": (
			pctl._pl_counter.__setitem__(0, pctl._pl_counter[0] + 1) or
			SimpleNamespace(title=title, playing=0, playlist_ids=[], position=0, uuid_int=pctl._pl_counter[0])
		),
		after_import_flag=False,
		notify_database_changed=lambda: None,
		update_shuffle_pool=lambda pl_id: None,
		pl_to_id=lambda pl: 100 + pl,
		switch_calls=[],
		play_calls=[],
	)
	pctl.switch_playlist = lambda pl: pctl.switch_calls.append(pl)
	pctl.play = lambda: pctl.play_calls.append(True)

	tauon = SimpleNamespace(
		pctl=pctl,
		gui=SimpleNamespace(regen_queue=[], request_frame=lambda: None),
		thread_manager=SimpleNamespace(ready=lambda worker: None),
		gen_unique_pl_title=lambda base, extra="", start=1: base,
		pl_gen=pctl.pl_gen,
		wake=lambda: None,
	)
	return pctl, tauon


def _start(port: int, pctl, tauon) -> None:
	from tauon.t_modules.t_mcp import mcpserve

	thread = threading.Thread(target=mcpserve, args=[pctl, tauon, port], daemon=True)
	thread.start()
	for _ in range(100):  # wait for the server thread to bind
		try:
			with socket.create_connection(("127.0.0.1", port), timeout=0.1):
				return
		except OSError:
				time.sleep(0.05)


def _get(url: str):
	with urllib.request.urlopen(url, timeout=5) as resp:
		return json.loads(resp.read())


def _post(url: str, payload: dict):
	req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
	with urllib.request.urlopen(req, timeout=5) as resp:
		return json.loads(resp.read())


def test_state() -> None:
	pctl, tauon = _stubs()
	port = _free_port()
	_start(port, pctl, tauon)

	state = _get(f"http://127.0.0.1:{port}/state")
	assert state["playing"] is True
	assert state["position"] == 42
	assert state["shuffle"] is True
	assert state["queue_length"] == 2
	assert state["track"]["title"] == "Sun"
	assert state["track"]["rating"] == 10

	# Paused: playing False, position still reported (the old stub invented
	# pctl.position and masked a real attribute error)
	pctl.playing_state = PlayingState.PAUSED
	pctl.playing_time = 17.0
	state = _get(f"http://127.0.0.1:{port}/state")
	assert state["playing"] is False
	assert state["position"] == 17


def test_library_filter_and_sort() -> None:
	pctl, tauon = _stubs()
	port = _free_port()
	_start(port, pctl, tauon)

	base = f"http://127.0.0.1:{port}/library"

	all_tracks = _get(base)["tracks"]
	assert [t["title"] for t in all_tracks] == ["Sun", "Moon", "Star"]  # sorted by plays desc
	assert all_tracks[0]["plays"] == 3

	loved = _get(base + "?min_rating=10&sort=rating")["tracks"]
	assert [t["title"] for t in loved] == ["Sun"]

	found = _get(base + "?q=moo")["tracks"]
	assert [t["title"] for t in found] == ["Moon"]

	limited = _get(base + "?limit=2")["tracks"]
	assert len(limited) == 2


def test_playlist_create_and_replace() -> None:
	pctl, tauon = _stubs()
	port = _free_port()
	_start(port, pctl, tauon)

	url = f"http://127.0.0.1:{port}/playlist"

	first = _post(url, {"name": "Chill", "ids": [0, 1]})
	assert first["okay"] is True and first["tracks"] == 2
	assert len(pctl.multi_playlist) == 1
	assert pctl.multi_playlist[0].playlist_ids == [0, 1]

	# Same name replaces contents instead of duplicating
	second = _post(url, {"name": "Chill", "ids": [2], "play": True})
	assert second["tracks"] == 1 and second["playing"] is True
	assert len(pctl.multi_playlist) == 1
	assert pctl.multi_playlist[0].playlist_ids == [2]
	assert pctl.play_calls

	# Unknown ids are dropped, not fatal
	partial = _post(url, {"name": "Mixed", "ids": [0, 999]})
	assert partial["tracks"] == 1 and partial["dropped"] == 1


def test_rating() -> None:
	pctl, tauon = _stubs()
	port = _free_port()
	_start(port, pctl, tauon)

	result = _post(f"http://127.0.0.1:{port}/rating", {"id": 2, "rating": 8})
	assert result["okay"] is True
	assert pctl.star_store.set_rating_calls == [(2, 8)]


def test_smart_playlist() -> None:
	import builtins
	builtins._ = lambda x: x  # t_generator uses the translation builtin

	pctl, tauon = _stubs()
	port = _free_port()
	_start(port, pctl, tauon)

	url = f"http://127.0.0.1:{port}/smart_playlist"

	# Unknown code is rejected with the generator's own message
	bad = _post(url, {"name": "Bad", "code": "wibble"})
	assert bad == {"okay": False, "error": "invalid generator code: Unknown code: wibble"}, bad

	# Valid code: take all, keep loved, shuffle; auto-update appended
	ok = _post(url, {"name": "Loved Mix", "code": "a l st"})
	assert ok["okay"] is True and ok["code"] == "a l st auto" and ok.get("auto_added"), ok
	(pl,) = pctl.multi_playlist
	assert pl.title == "Loved Mix"
	assert pctl.gen_codes[pl.uuid_int] == "a l st auto"
	assert pl.uuid_int in tauon.gui.regen_queue
	assert pctl.switch_calls == [0]  # selected in the UI

	# Same name replaces the code (idempotent regeneration)
	two = _post(url, {"name": "Loved Mix", "code": "a l rat>4 st"})
	assert len(pctl.multi_playlist) == 1 and pctl.gen_codes[pl.uuid_int] == "a l rat>4 st auto", two

	# A same-named normal playlist with content is left alone, a new one is made
	_post(f"http://127.0.0.1:{port}/playlist", {"name": "Full", "ids": [0]})
	three = _post(url, {"name": "Full", "code": "a l st"})
	assert len(pctl.multi_playlist) == 3 and three["okay"] is True, three

	# /smart lists generator playlists with their code
	listed = _get(f"http://127.0.0.1:{port}/smart")
	assert [p["title"] for p in listed["playlists"]] == ["Loved Mix", "Full"], listed
