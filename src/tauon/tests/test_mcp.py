# Copyright © 2026, Tauon contributors
"""The built-in MCP server: protocol, access checks, and what its tools may touch."""

from __future__ import annotations

import builtins
import http.client
import json
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

builtins.__dict__.setdefault("_", lambda text: text)

from tauon.t_modules import t_generator as gen  # noqa: E402
from tauon.t_modules import t_main, t_mcp  # noqa: E402
from tauon.t_modules.t_enums import PlayingState  # noqa: E402
from tauon.t_modules.t_extra import StarRecord  # noqa: E402

if TYPE_CHECKING:
	from collections.abc import Iterator

TOKEN = "0123456789abcdef"


def make_track(index: int, title: str, artist: str, date: str, genre: str, **extra: Any) -> t_main.TrackClass:
	track = t_main.TrackClass()
	track.index = index
	track.title = title
	track.artist = artist
	track.date = date
	track.genre = genre
	track.filename = f"{index}.flac"
	track.length = 200
	for name, value in extra.items():
		setattr(track, name, value)
	return track


class Player:
	"""Just enough of Tauon, using its real playlist and generator code where it matters."""

	def __init__(self) -> None:
		tracks = [
			make_track(1, "Sun", "Ada", "1969", "Jazz"),
			make_track(2, "Moon", "Bea", "1995-02-01", "Rock"),
			make_track(3, "Star", "Ada", "2010", "Rock"),
			make_track(4, "Secret", "Cy", "2011", "Rock", private=True),
			make_track(5, "Hidden", "Cy", "2012", "Rock"),
		]
		tauon = self.tauon = MagicMock()
		pctl = self.pctl = tauon.pctl
		tauon.n_version = "1.2.3"
		tauon.column_names = ("Artist", "Title")
		pctl.tauon = tauon
		pctl.gui = tauon.gui
		tauon.gall_pl_switch_timer.get.return_value = 0
		pctl.master_library = {t.index: t for t in tracks}
		pctl.star_store.object_key = lambda t: t.index
		pctl.star_store.db = {
			1: StarRecord(playtime=1000, rating=4, loved=True),
			2: StarRecord(playtime=400, rating=10),
		}
		tauon.pl_gen = lambda **kw: t_main.Tauon.pl_gen(SimpleNamespace(pctl=pctl), **kw)
		tauon.gen_unique_pl_title = lambda base: t_main.Tauon.gen_unique_pl_title(tauon, base)
		pctl.multi_playlist = [
			tauon.pl_gen(title="Library", playlist_ids=[1, 2, 3, 4]),
			tauon.pl_gen(title="Diary", playlist_ids=[5]),
		]
		pctl.multi_playlist[1].private = True
		pctl.gen_codes = {}
		pctl.force_queue = []
		pctl.shuffle_pools = {}
		pctl.active_playlist_viewing = pctl.active_playlist_playing = 0
		pctl.default_playlist = pctl.multi_playlist[0].playlist_ids
		pctl.regen_in_progress = False
		pctl.random_mode = pctl.album_shuffle_mode = pctl.repeat_mode = pctl.album_repeat_mode = False
		pctl.mpris = None
		pctl.playing_state = PlayingState.STOPPED
		pctl.playing_object.return_value = None
		pctl.switch_playlist = lambda number: t_main.PlayerCtl.switch_playlist(pctl, number)
		pctl.try_reload_playlist_from_file = MagicMock()
		tauon.prefs = SimpleNamespace(
			mcp_token=TOKEN, view_prefs={}, shuffle_lock=False, always_auto_update_playlists=False, album_mode=False,
			auto_goto_playing=False, stop_end_queue=False)
		pctl.prefs = tauon.prefs
		tauon.gui.radio_view = False
		tauon.gui.showcase_mode = False
		tauon.gui.rename_playlist_box = False
		tauon.gui.gallery_positions = {}
		pctl.queue_priority_position = lambda: t_main.PlayerCtl.queue_priority_position(pctl)
		pctl.add_to_queue = lambda item: t_main.PlayerCtl.add_to_queue(pctl, item)
		tauon.add_to_queue = lambda ref: t_main.Tauon.add_to_queue(tauon, ref)
		tauon.add_to_queue_next = lambda ref: t_main.Tauon.add_to_queue_next(tauon, ref)
		pctl.delete_playlist = lambda index, **kw: t_main.PlayerCtl.delete_playlist(pctl, index, **kw)
		pctl.delete_playlist_force = lambda index: t_main.PlayerCtl.delete_playlist_force(pctl, index)
		tauon.pl_is_locked = lambda index: pctl.multi_playlist[index].locked
		tauon.gui.regen_queue = []
		tauon.check_auto_update_okay.return_value = False
		for name in (
				"menu_shuffle_off", "menu_set_random", "menu_album_random", "menu_repeat_off", "menu_set_repeat",
				"menu_album_repeat"):
			setattr(tauon, name, lambda name=name: getattr(t_main.Tauon, name)(tauon))
		self.regenerated: list[str] = []
		tauon.regenerate_playlist = self.regenerate
		pctl.id_to_pl = lambda uid: t_main.PlayerCtl.id_to_pl(pctl, uid)
		pctl.playlist_view_position = pctl.selected_in_playlist = 0
		tauon.run_between_frames = lambda job: job()
		tauon.swap_playlist_ids = lambda ids, new: t_main.Tauon.swap_playlist_ids(tauon, ids, new)
		tauon.undo = t_main.Undo(tauon)
		self.server = t_mcp.MCPServer(tauon, port=0)
		self.server.poll_interval = 0.01
		self.tools = self.server.tools

	def regenerate(self, silent: bool, id: int) -> None:
		playlist = next(p for p in self.pctl.multi_playlist if p.uuid_int == id)
		self.regenerated.append(self.pctl.gen_codes[id])
		playlist.playlist_ids[:] = [3, 1]

	def call(self, tool: str, /, **args: Any) -> dict[str, Any]:
		return self.tools.call(tool, args)

	def playlist(self, playlist_id: int) -> t_main.TauonPlaylist:
		return next(p for p in self.pctl.multi_playlist if p.uuid_int == playlist_id)


@pytest.fixture
def player() -> Player:
	return Player()


@pytest.fixture
def live(player: Player) -> Iterator[Player]:
	assert player.server.start()
	yield player
	player.server.stop()


def send(player: Player, message: object, method: str = "POST", path: str = "/mcp", **headers: str | None):
	connection = http.client.HTTPConnection("127.0.0.1", player.server.port, timeout=5)
	sent = {"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"}
	sent.update({k.replace("_", "-"): v for k, v in headers.items()})
	connection.request(
		method, path, message if isinstance(message, bytes) else json.dumps(message),
		{k: v for k, v in sent.items() if v is not None})
	response = connection.getresponse()
	body = response.read()
	connection.close()
	return response.status, json.loads(body) if body else None


def rpc(method: str, **params: Any) -> dict[str, Any]:
	return {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}


# Protocol ---------------------------------------------------------------------

def test_whole_exchange(live: Player) -> None:
	status, answer = send(live, rpc("initialize", protocolVersion="2025-06-18", capabilities={}))
	assert status == 200
	assert answer["id"] == 7
	assert answer["result"]["protocolVersion"] == "2025-06-18"
	assert answer["result"]["serverInfo"]["version"] == "1.2.3"

	assert send(live, {"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)

	_status, answer = send(live, rpc("tools/list"), MCP_Protocol_Version="2025-06-18")
	assert {t["name"] for t in answer["result"]["tools"]} == set(live.tools.tools)

	_status, answer = send(live, rpc("tools/call", name="search_library", arguments={"query": "moon"}))
	assert answer["result"]["isError"] is False
	assert [t["id"] for t in json.loads(answer["result"]["content"][0]["text"])["tracks"]] == [2]


def test_unknown_protocol_version_gets_the_latest(player: Player) -> None:
	answer = t_mcp.handle_message(player.tools, "1", rpc("initialize", protocolVersion="1999-01-01"))
	assert answer["result"]["protocolVersion"] == t_mcp.PROTOCOL_VERSIONS[-1]


def test_errors(live: Player) -> None:
	assert send(live, b"{nope")[1]["error"]["code"] == t_mcp.PARSE_ERROR
	assert send(live, [rpc("ping")])[0] == 400
	assert send(live, rpc("nope"))[1]["error"]["code"] == t_mcp.METHOD_NOT_FOUND
	assert send(live, rpc("tools/call", name="nope"))[1]["error"]["code"] == t_mcp.INVALID_PARAMS
	result = send(live, rpc("tools/call", name="control_playback", arguments={"action": "explode"}))[1]["result"]
	assert result["isError"]
	assert "must be one of" in result["content"][0]["text"]


def test_crash_in_a_tool_is_reported_without_details(player: Player) -> None:
	player.pctl.stop.side_effect = RuntimeError("/home/someone/secret")
	result = t_mcp.handle_message(
		player.tools, "1", rpc("tools/call", name="control_playback", arguments={"action": "stop"}))["result"]
	assert result["isError"]
	assert "secret" not in result["content"][0]["text"]


@pytest.mark.parametrize(("status", "options"), [
	(401, {"Authorization": None}),
	(401, {"Authorization": "Bearer wrong"}),
	(401, {"Authorization": f"Basic {TOKEN}"}),
	(403, {"Origin": "https://evil.example"}),
	(403, {"Origin": "null"}),
	(403, {"Host": "evil.example"}),
	(404, {"path": "/other"}),
	(405, {"method": "GET"}),
	(405, {"method": "DELETE"}),
	(415, {"Content_Type": "text/plain"}),
	(400, {"MCP_Protocol_Version": "1999-01-01"}),
])
def test_refusals(live: Player, status: int, options: dict[str, Any]) -> None:
	call = rpc("tools/call", name="control_playback", arguments={"action": "stop"})
	assert send(live, call, **options)[0] == status
	live.pctl.stop.assert_not_called()


def test_empty_token_never_matches(live: Player) -> None:
	live.tauon.prefs.mcp_token = ""
	assert send(live, rpc("ping"), Authorization="Bearer ")[0] == 401


def test_oversized_request(live: Player) -> None:
	assert send(live, b"", Content_Length=str(t_mcp.MAX_BODY + 1))[0] == 413


def test_stop_and_restart(live: Player) -> None:
	port = live.server.port
	live.server.stop()
	with pytest.raises(ConnectionRefusedError):
		send(live, rpc("ping"))
	assert live.server.start()
	assert live.server.port == port
	assert send(live, rpc("ping"))[0] == 200


def test_taken_port_is_reported(live: Player) -> None:
	other = t_mcp.MCPServer(live.tauon, port=live.server.port)
	assert not other.start()
	assert not other.running


# Reading ----------------------------------------------------------------------

@pytest.mark.parametrize(("filters", "ids"), [
	({}, [1, 2, 3]),
	({"loved": True}, [1]),
	({"loved": False}, [2, 3]),
	({"min_stars": 4.5}, [2]),
	({"max_plays": 0}, [3]),
	({"min_plays": 3}, [1]),
	({"genre": "rock", "year_from": 1990, "year_to": 1999}, [2]),
	({"query": "ada star"}, [3]),
	({"sort": "newest"}, [3, 2, 1]),
	({"sort": "stars", "limit": 1, "offset": 1}, [1]),
])
def test_search(player: Player, filters: dict[str, Any], ids: list[int]) -> None:
	assert [t["id"] for t in player.call("search_library", **filters)["tracks"]] == ids


def test_loved_is_not_a_rating(player: Player) -> None:
	tracks = {t["id"]: t for t in player.call("search_library")["tracks"]}
	assert (tracks[1]["loved"], tracks[1]["stars"], tracks[1]["plays"]) == (True, 2, 5)
	assert (tracks[2]["loved"], tracks[2]["stars"]) == (False, 5)


def test_private_things_stay_private(player: Player) -> None:
	assert [p["name"] for p in player.call("list_playlists")["playlists"]] == ["Library"]
	with pytest.raises(t_mcp.ToolError):
		player.call("create_playlist", name="X", track_ids=[4, 5])
	with pytest.raises(t_mcp.ToolError, match="no playlist named"):
		player.call("create_smart_playlist", name="X", rules='s"Diary" a')
	player.pctl.playing_state = PlayingState.PLAYING
	player.pctl.playing_object.return_value = player.pctl.master_library[4]
	player.pctl.is_private.return_value = True
	assert player.call("get_state")["track"] == "private"


def test_argument_types(player: Player) -> None:
	for args in ({"limit": True}, {"limit": 0}, {"limit": 1.5}, {"loved": "yes"}, {"nope": 1}):
		with pytest.raises(t_mcp.ToolError):
			player.call("search_library", **args)
	with pytest.raises(t_mcp.ToolError):
		player.call("create_playlist", name="X", track_ids=[1, "2"])


# Playback modes ---------------------------------------------------------------

def test_modes_are_set_not_toggled(player: Player) -> None:
	for _again in range(2):
		assert player.call("set_playback_modes", shuffle="tracks") == {"shuffle": "tracks", "repeat": "off"}
	assert player.call("set_playback_modes", repeat="album") == {"shuffle": "tracks", "repeat": "album"}
	assert player.call("set_playback_modes", shuffle="albums", repeat="track") == {"shuffle": "albums", "repeat": "track"}
	assert player.call("set_playback_modes", shuffle="off", repeat="off") == {"shuffle": "off", "repeat": "off"}


def test_lockdown_is_respected(player: Player) -> None:
	player.tauon.prefs.shuffle_lock = True
	with pytest.raises(t_mcp.ToolError, match="Lockdown"):
		player.call("set_playback_modes", shuffle="off")
	with pytest.raises(t_mcp.ToolError, match="Lockdown"):
		player.call("create_playlist", name="X", track_ids=[1], play=True)
	assert len(player.pctl.multi_playlist) == 2


# Playlists --------------------------------------------------------------------

def test_create_never_replaces(player: Player) -> None:
	made = player.call("create_playlist", name="Library", track_ids=[2, 1, 2, 99])
	assert made["name"] == "Library (2)"
	assert made["unknown_track_ids"] == [99]
	assert player.playlist(made["playlist_id"]).playlist_ids == [2, 1]
	assert player.pctl.multi_playlist[0].playlist_ids == [1, 2, 3, 4]


def test_play_jumps_to_the_new_playlist(player: Player) -> None:
	player.pctl.playing_state = PlayingState.PLAYING
	player.call("create_playlist", name="Mix", track_ids=[3, 1], play=True)
	assert player.pctl.active_playlist_viewing == 2
	player.pctl.jump.assert_called_once_with(3, 0)


@pytest.mark.parametrize(("args", "track", "playlist", "row"), [
	({"track_id": 2}, 2, 0, 1),
	({"track_id": 3, "playlist_id": "Mix"}, 3, 2, 0),
	({"playlist_id": "Mix", "position": 2}, 1, 2, 1),
	({"playlist_id": "Mix", "position": 3, "track_id": 3}, 3, 2, 2),
	({"playlist_id": "Mix"}, 3, 2, 0),
])
def test_play_track(player: Player, args: dict[str, Any], track: int, playlist: int, row: int) -> None:
	mix = player.tauon.pl_gen(title="Mix", playlist_ids=[3, 1, 3])
	player.pctl.multi_playlist.append(mix)
	if "playlist_id" in args:
		args = {**args, "playlist_id": mix.uuid_int}
	result = player.call("play_track", **args)
	assert (result["track"]["id"], result["position"]) == (track, row + 1)
	assert player.pctl.active_playlist_viewing == playlist
	player.pctl.jump.assert_called_once_with(track, row)
	assert len(player.pctl.multi_playlist) == 3


def test_play_track_prefers_the_playlist_in_view(player: Player) -> None:
	player.pctl.multi_playlist.append(player.tauon.pl_gen(title="Mix", playlist_ids=[3, 1]))
	player.pctl.switch_playlist(2)
	assert player.call("play_track", track_id=1)["playlist"] == "Mix"


def test_play_track_refusals(player: Player) -> None:
	library, diary = (p.uuid_int for p in player.pctl.multi_playlist)
	for args, message in (
		({}, "Give track_id"),
		({"track_id": 1, "position": 1}, "needs a playlist_id"),
		({"track_id": 99}, "No playlist has"),
		({"track_id": 4}, "No playlist has"),
		({"track_id": 5}, "No playlist has"),
		({"playlist_id": diary, "position": 1}, "No playlist has that id"),
		({"playlist_id": library, "position": 4}, "private"),
		({"playlist_id": library, "position": 5}, "only has"),
		({"playlist_id": library, "position": 1, "track_id": 2}, "different track"),
		({"playlist_id": library, "position": 0}, "at least 1"),
	):
		with pytest.raises(t_mcp.ToolError, match=message):
			player.call("play_track", **args)
	player.tauon.prefs.shuffle_lock = True
	with pytest.raises(t_mcp.ToolError, match="Lockdown"):
		player.call("play_track", track_id=1)
	player.pctl.jump.assert_not_called()


def test_add_to_queue(player: Player) -> None:
	queue = player.pctl.force_queue
	result = player.call("add_to_queue", track_ids=[1, 2, 99])
	assert (result["added"], result["unknown_track_ids"], result["state"]) == (2, [99], "stopped")
	assert [t["id"] for t in result["queue"]] == [1, 2]
	assert (queue[1].position, queue[1].playlist_id) == (1, player.pctl.multi_playlist[0].uuid_int)
	# Later additions go after these but ahead of automatic ones
	queue.append(t_main.queue_item_gen(3, 2, queue[0].playlist_id, auto_queued=True))
	player.call("add_to_queue", track_ids=[3])
	assert [i.track_id for i in queue] == [1, 2, 3, 3]
	assert [i.auto_queued for i in queue] == [False, False, False, True]
	player.call("add_to_queue", track_ids=[2, 1], next=True)
	assert [i.track_id for i in queue] == [2, 1, 1, 2, 3, 3]
	player.pctl.jump.assert_not_called()


def test_add_to_queue_refusals(player: Player) -> None:
	with pytest.raises(t_mcp.ToolError, match="None of those"):
		player.call("add_to_queue", track_ids=[4, 5, 99])
	player.tauon.prefs.shuffle_lock = True
	with pytest.raises(t_mcp.ToolError, match="Lockdown"):
		player.call("add_to_queue", track_ids=[1])
	assert player.pctl.force_queue == []


def test_update_survives_while_in_view(player: Player) -> None:
	"""The old list used to be written back when leaving a playlist that was replaced while in view."""
	made = player.call("create_playlist", name="Mix", track_ids=[1, 2], play=True)["playlist_id"]
	player.call("update_playlist", playlist_id=made, track_ids=[3])
	assert player.pctl.default_playlist == [3]
	player.pctl.switch_playlist(0)
	assert player.playlist(made).playlist_ids == [3]
	# It can be refreshed again
	player.call("update_playlist", playlist_id=made, track_ids=[1])


def test_any_playlist_can_change_and_be_undone(player: Player) -> None:
	library = player.pctl.multi_playlist[0]
	library.pre_sort_ids = [4, 3, 2, 1]
	# The private track is kept, and repeats are allowed
	changed = player.call("update_playlist", playlist_id=library.uuid_int, track_ids=[3, 1, 3])
	assert library.playlist_ids == [3, 1, 3, 4]
	assert changed["editable"]
	# Track 2 was in no other playlist
	assert changed["lost_from_library"] == 1
	player.pctl.multi_playlist.append(player.tauon.pl_gen(title="Other", playlist_ids=[2]))
	added = player.call("add_to_playlist", playlist_id=library.uuid_int, track_ids=[1, 2, 99])
	assert library.playlist_ids == [3, 1, 3, 4, 2]
	assert (added["added"], added["unknown_track_ids"]) == (1, [99])

	player.pctl.selected_in_playlist = player.pctl.playlist_view_position = 4
	player.tauon.undo.undo()
	assert library.playlist_ids == [3, 1, 3, 4]
	assert player.pctl.selected_in_playlist == player.pctl.playlist_view_position == 3
	player.tauon.undo.undo()
	assert library.playlist_ids == [1, 2, 3, 4]
	assert library.pre_sort_ids == [4, 3, 2, 1]
	assert player.pctl.default_playlist is library.playlist_ids


def test_adding_nothing_new_leaves_no_undo_step(player: Player) -> None:
	with pytest.raises(t_mcp.ToolError, match="already"):
		player.call("add_to_playlist", playlist_id=player.pctl.multi_playlist[0].uuid_int, track_ids=[1])
	assert player.tauon.undo.e == []


@pytest.mark.parametrize("tool", ["update_playlist", "add_to_playlist"])
def test_protected_playlists_stay_as_they_are(player: Player, tool: str) -> None:
	library, diary = player.pctl.multi_playlist
	library.locked = True
	with pytest.raises(t_mcp.ToolError, match="locked"):
		player.call(tool, playlist_id=library.uuid_int, track_ids=[3])
	library.locked = False
	player.pctl.gen_codes[library.uuid_int] = 'plex"1"'
	with pytest.raises(t_mcp.ToolError, match="tied to a server"):
		player.call(tool, playlist_id=library.uuid_int, track_ids=[3])
	with pytest.raises(t_mcp.ToolError, match="No playlist"):
		player.call(tool, playlist_id=diary.uuid_int, track_ids=[3])
	assert (library.playlist_ids, diary.playlist_ids) == ([1, 2, 3, 4], [5])
	assert player.tauon.undo.e == []


def test_changes_wait_for_the_main_thread_without_the_lock(player: Player) -> None:
	"""The main thread may want DATABASE_LOCK before it gets round to the change."""
	free: list[bool] = []

	def main_thread(job: Any) -> None:
		def run() -> None:
			free.append(t_mcp.DATABASE_LOCK.acquire(timeout=1))
			if free[-1]:
				job()
				t_mcp.DATABASE_LOCK.release()
		thread = threading.Thread(target=run)
		thread.start()
		thread.join()

	player.tauon.run_between_frames = main_thread
	library = player.pctl.multi_playlist[0]
	player.call("update_playlist", playlist_id=library.uuid_int, track_ids=[2])
	assert free == [True]
	assert library.playlist_ids == [2, 4]


@pytest.mark.parametrize("code", [None, "a l"])
def test_delete_and_undo(player: Player, code: str | None) -> None:
	mix = player.tauon.pl_gen(title="Mix", playlist_ids=[3, 1])
	player.pctl.multi_playlist.append(mix)
	if code:
		player.pctl.gen_codes[mix.uuid_int] = code
	result = player.call("delete_playlist", playlist_id=mix.uuid_int)
	assert result == {"deleted": "Mix", "tracks": 2, "lost_from_library": 0}
	assert [p.title for p in player.pctl.multi_playlist] == ["Library", "Diary"]
	assert mix.uuid_int not in player.pctl.gen_codes
	player.tauon.undo.undo()
	assert player.pctl.multi_playlist[2] is mix
	assert mix.playlist_ids == [3, 1]
	# The rules used to be lost
	assert player.pctl.gen_codes.get(mix.uuid_int) == code


def test_delete_counts_tracks_leaving_the_library(player: Player) -> None:
	result = player.call("delete_playlist", playlist_id=player.pctl.multi_playlist[0].uuid_int)
	assert result["lost_from_library"] == 3


def test_delete_refusals(player: Player) -> None:
	library, diary = player.pctl.multi_playlist
	with pytest.raises(t_mcp.ToolError, match="No playlist"):
		player.call("delete_playlist", playlist_id=diary.uuid_int)
	library.locked = True
	with pytest.raises(t_mcp.ToolError, match="locked"):
		player.call("delete_playlist", playlist_id=library.uuid_int)
	library.locked = False
	player.pctl.gen_codes[library.uuid_int] = "air"
	with pytest.raises(t_mcp.ToolError, match="tied"):
		player.call("delete_playlist", playlist_id=library.uuid_int)
	player.pctl.gen_codes.clear()
	player.tauon.gui.rename_playlist_box = True
	with pytest.raises(t_mcp.ToolError, match="renaming"):
		player.call("delete_playlist", playlist_id=library.uuid_int)
	assert len(player.pctl.multi_playlist) == 2
	assert player.tauon.undo.e == []


@pytest.mark.parametrize("leaves", [True, False])
def test_delete_spares_radio_stations(player: Player, leaves: bool) -> None:
	gui = player.tauon.gui
	gui.radio_view = True
	player.pctl.radio_playlists = ["Stations"]
	if leaves:
		player.tauon.exit_combo.side_effect = lambda: setattr(gui, "radio_view", False)
	library = player.pctl.multi_playlist[0]
	if leaves:
		player.call("delete_playlist", playlist_id=library.uuid_int)
	else:
		with pytest.raises(t_mcp.ToolError, match="radio view"):
			player.call("delete_playlist", playlist_id=library.uuid_int)
	assert (library in player.pctl.multi_playlist) is not leaves
	assert player.pctl.radio_playlists == ["Stations"]


def test_get_playlist(player: Player) -> None:
	library, diary = player.pctl.multi_playlist
	got = player.call("get_playlist", playlist_id=library.uuid_int, limit=2, offset=1)
	assert ([(t["position"], t["id"]) for t in got["contents"]], got["tracks"]) == ([(2, 2), (3, 3)], 3)
	with pytest.raises(t_mcp.ToolError):
		player.call("get_playlist", playlist_id=diary.uuid_int)


def test_smart_playlist_life(player: Player) -> None:
	made = player.call("create_smart_playlist", name="Loved", rules="a l st")
	made_id = made["playlist_id"]
	assert player.regenerated == ["a l st auto"]
	assert (made["tracks"], made["rules"], made["auto_update"], made["editable"]) == (2, "a l st", True, True)

	updated = player.call("update_smart_playlist", playlist_id=made_id, rules='g"rock" rat>3 n50')
	assert updated["rules"] == 'g"rock" rat>3 n50'
	assert updated["auto_update"] is True
	player.call("update_smart_playlist", playlist_id=made_id, rules="a st", auto_update=False)
	player.call("refresh_smart_playlist", playlist_id=made_id)
	assert player.regenerated[-2:] == ["a st", "a st"]

	with pytest.raises(t_mcp.ToolError, match="smart playlist"):
		player.call("update_playlist", playlist_id=made_id, track_ids=[1])


def test_rules_run_through_the_real_generator(player: Player) -> None:
	tauon = player.tauon
	tauon.gen_love = lambda *args: t_main.Tauon.gen_love(tauon, *args)
	tauon.get_love_index = lambda index: bool((s := player.pctl.star_store.db.get(index)) and s.loved)
	tauon.get_love_timestamp_index = lambda _index: 0
	tauon.generator_box.active = False
	player.pctl.get_track = player.pctl.master_library.__getitem__
	tauon.regenerate_playlist = lambda silent, id: t_main.Tauon._regenerate_playlist(tauon, -1, silent, id)

	made = player.call("create_smart_playlist", name="Loved", rules="a l")
	assert player.playlist(made["playlist_id"]).playlist_ids == [1]
	assert player.pctl.regen_in_progress is False
	player.call("update_smart_playlist", playlist_id=made["playlist_id"], rules='s"Library" a y>1990 n1')
	assert player.playlist(made["playlist_id"]).playlist_ids == [2]
	empty = player.call("update_smart_playlist", playlist_id=made["playlist_id"], rules="a y>2050")
	assert empty["note"] == "The rules match no tracks."


def test_user_smart_playlist_can_change_and_be_undone(player: Player) -> None:
	library = player.pctl.multi_playlist[0]
	player.pctl.gen_codes[library.uuid_int] = "a l"
	with pytest.raises(t_mcp.ToolError):
		player.call("update_smart_playlist", playlist_id=library.uuid_int, rules="wibble")
	assert player.tauon.undo.e == []
	player.call("update_smart_playlist", playlist_id=library.uuid_int, rules="a st")
	assert player.pctl.gen_codes[library.uuid_int] == "a st"
	player.tauon.undo.undo()
	assert player.pctl.gen_codes[library.uuid_int] == "a l"
	assert library.playlist_ids == [1, 2, 3, 4]


@pytest.mark.parametrize("code", ['jelly"x"', "self st"])
def test_tied_smart_playlists_are_left_alone(player: Player, code: str) -> None:
	library = player.pctl.multi_playlist[0]
	player.pctl.gen_codes[library.uuid_int] = code
	for tool, args in (("update_smart_playlist", {"rules": "a"}), ("refresh_smart_playlist", {})):
		with pytest.raises(t_mcp.ToolError, match="tied"):
			player.call(tool, playlist_id=library.uuid_int, **args)
	assert player.regenerated == []


@pytest.mark.parametrize("rules", [
	"", "auto", "l", "wibble", "f techno", 'a "Ada"', 'a"Ada', "self a", "clr a", "plex", 'jelly"x"', 'air"x"', "tft",
	's"Nope" a', "a jellyfav", 'a "Nope">',
])
def test_bad_rules_make_nothing(player: Player, rules: str) -> None:
	with pytest.raises(t_mcp.ToolError):
		player.call("create_smart_playlist", name="X", rules=rules)
	assert len(player.pctl.multi_playlist) == 2


def test_refresh_waits_its_turn(player: Player, monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_mcp, "REGEN_WAIT_S", 0.0)
	player.pctl.regen_in_progress = True
	made = player.call("create_smart_playlist", name="X", rules="a")
	assert player.regenerated == []
	assert player.tauon.gui.regen_queue == [made["playlist_id"]]


# Rules reference --------------------------------------------------------------

def test_every_documented_code_is_valid() -> None:
	codes = [line.split("`")[1] for line in gen.code_reference().splitlines() if line.startswith("- `")]
	assert len(codes) > 60
	for code in codes:
		real = code.replace("YYYY-MM-DD", "2024-01-01").replace("N", "5")
		step = gen.parse_step(real)
		assert step.known, code
		assert gen.is_local(step), code


def test_examples_in_the_help_are_accepted(player: Player) -> None:
	player.pctl.multi_playlist[0].title = "Party"
	examples = t_mcp.PlayerTools.rules_help().split("Examples: ")[1].split("`")[1::2]
	assert len(examples) == 3
	for rules in examples:
		player.tools.check_rules(rules, auto_update=False)
	assert player.tools.check_rules('a "artist">', auto_update=True) == 'a "artist"> auto'


# Settings ---------------------------------------------------------------------

def test_toggle_makes_a_token_once() -> None:
	tauon = MagicMock()
	tauon.prefs = SimpleNamespace(mcp_enabled=False, mcp_token="")
	t_main.Tauon.toggle_mcp(tauon)
	token = tauon.prefs.mcp_token
	assert tauon.prefs.mcp_enabled
	assert len(token) == 32
	tauon.start_mcp.assert_called_once()
	t_main.Tauon.toggle_mcp(tauon)
	assert not t_main.Tauon.toggle_mcp(tauon, 1)
	tauon.mcp_server.stop.assert_called_once()
	t_main.Tauon.toggle_mcp(tauon)
	assert tauon.prefs.mcp_token == token


@pytest.mark.parametrize("running", [True, False])
def test_settings_rows(running: bool, monkeypatch: pytest.MonkeyPatch) -> None:
	over = MagicMock()
	over.prefs = SimpleNamespace(
		enable_remote=False, discord_enable=False, discord_active=False, metadata_page_port=1, mcp_token=TOKEN)
	over.tauon.mcp_server.running = running
	copied = MagicMock()
	monkeypatch.setattr(t_main, "copy_to_clipboard", copied)
	rows = MagicMock()
	rows.switch.side_effect = lambda function, title, *_args, **_kw: title == "Enable MCP server"
	t_main.Over.settings_body_sharing(over, rows)
	if running:
		assert rows.action.call_args_list[0].kwargs["hint"] == t_mcp.MCP_URL
	else:
		rows.readout.assert_called_once_with("MCP address", "Not running")
	for call in rows.action.call_args_list:
		for _label, callback, _strong in call.args[1]:
			callback()
	texts = [c.args[0] for c in copied.call_args_list]
	if running:
		assert texts.pop(0) == t_mcp.MCP_URL
	config, command, token = texts
	assert json.loads(config)["mcpServers"]["tauon"]["headers"]["Authorization"] == f"Bearer {TOKEN}"
	assert TOKEN in command
	assert token == TOKEN
	over.replace_mcp_token.assert_called_once()


def test_calls_run_one_at_a_time(live: Player) -> None:
	busy: list[int] = []
	seen: list[int] = []

	def slow() -> None:
		busy.append(1)
		seen.append(len(busy))
		threading.Event().wait(0.02)
		busy.pop()

	live.pctl.stop.side_effect = slow
	call = rpc("tools/call", name="control_playback", arguments={"action": "stop"})
	threads = [threading.Thread(target=send, args=(live, call)) for _n in range(5)]
	for thread in threads:
		thread.start()
	for thread in threads:
		thread.join()
	assert seen == [1] * 5
