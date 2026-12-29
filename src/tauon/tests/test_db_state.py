# Copyright © 2026, Tauon contributors
"""State snapshots retain referential integrity and the v80 repair is repeatable."""

import ast
import functools
import pickle
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_db_migrate import database_migrate
from tauon.t_modules.t_db_state import (
	DATABASE_LOCK,
	allocate_track_id,
	backup_state_before_repair,
	snapshot_database,
	validate_and_repair_database,
)
from tauon.t_modules.t_extra import TauonQueueItem
from tauon.t_modules.t_playlist_folders import PlaylistFolders


class Track:
	__slots__ = ("fullpath", "genres", "index", "parent_folder_name", "parent_folder_path", "title")

	def __init__(self, index: int) -> None:
		self.index = index
		self.title = f"Track {index}"
		self.genres = ["Rock"]
		self.fullpath = "/unavailable/track.flac"
		self.parent_folder_path = "/unavailable"
		self.parent_folder_name = "unavailable"


@dataclass
class Playlist:
	uuid_int: int
	playlist_ids: list[int]
	selected: int = 0
	position: int = 0


def make_player() -> SimpleNamespace:
	playlist = Playlist(100, [1, 2, 1, 3])
	return SimpleNamespace(
		master_library={1: Track(1), 2: Track(2), 3: Track(3)},
		master_count=4,
		multi_playlist=[playlist],
		radio_playlists=[],
		radio_playlist_viewing=0,
		track_queue=[1, 2, 3],
		queue_step=2,
		force_queue=[],
		default_playlist=playlist.playlist_ids,
		active_playlist_viewing=0,
		active_playlist_playing=0,
		selected_in_playlist=3,
		playlist_view_position=0,
		playlist_playing_position=3,
		prefs=SimpleNamespace(reload_state=(1, 25), sync_lyrics_time_offset=0),
		shuffle_pools={100: [1, 2, 3]},
		album_dex=[0, 3],
		queue_box=SimpleNamespace(auto_queue_position=(100, 3), auto_queue_playing=(100, 3, 2)),
	)


def queue_item(track_id: int, position: int = 0, tracks: list | None = None) -> TauonQueueItem:
	return TauonQueueItem(track_id, position, 100, 0, 0, track_id, False, tracks=tracks)


def test_snapshot_detaches_playlists_history_and_mutable_metadata() -> None:
	pctl = make_player()
	pctl.force_queue = [queue_item(1, tracks=[queue_item(2)])]
	box = SimpleNamespace(auto_queue_lock=RLock(), auto_queue_state=lambda: {"enabled": True})
	snapshot, auto_queue = snapshot_database(pctl, box)
	pctl.multi_playlist[0].playlist_ids.append(4)
	pctl.track_queue.append(4)
	pctl.force_queue[0].tracks.clear()
	pctl.master_library[1].genres.append("Pop")
	assert snapshot[5][0]["playlist_ids"] == [1, 2, 1, 3]
	assert snapshot[7] == [1, 2, 3]
	assert snapshot[90][0]["tracks"][0]["track_id"] == 2
	assert snapshot[162][0]["genres"] == ["Rock"]
	assert auto_queue == {"enabled": True}


def test_atomic_import_during_snapshot_cannot_publish_a_dangling_id() -> None:
	pctl = make_player()

	def import_track() -> dict:
		pctl.master_library[4] = Track(4)
		pctl.multi_playlist[0].playlist_ids.append(4)
		pctl.track_queue.append(4)
		pctl.master_count = 5
		return {}

	box = SimpleNamespace(auto_queue_lock=RLock(), auto_queue_state=import_track)
	snapshot, auto_queue = snapshot_database(pctl, box)
	ids = {track["index"] for track in snapshot[162]}
	assert all(track_id in ids for playlist in snapshot[5] for track_id in playlist["playlist_ids"])
	assert all(track_id in ids for track_id in snapshot[7])
	assert snapshot[5][0]["playlist_ids"] == [1, 2, 1, 3]
	assert 4 in ids
	assert snapshot[1] == 5
	assert auto_queue == {}


def test_multi_step_removal_and_snapshot_share_lock() -> None:
	pctl = make_player()
	entered = Event()
	release = Event()
	snapshot_started = Event()

	def remove() -> None:
		t_main.PlayerCtl.purge_track(pctl, 2)

	class PausingLibrary(dict):
		def __delitem__(self, key: int) -> None:
			entered.set()
			assert release.wait(3)
			super().__delitem__(key)

	pctl.master_library = PausingLibrary(pctl.master_library)

	def capture() -> dict:
		snapshot_started.set()
		box = SimpleNamespace(auto_queue_lock=RLock(), auto_queue_state=dict)
		return snapshot_database(pctl, box)[0]

	with ThreadPoolExecutor(max_workers=2) as executor:
		removal = executor.submit(remove)
		assert entered.wait(3)
		future = executor.submit(capture)
		assert snapshot_started.wait(3)
		assert not future.done()
		release.set()
		removal.result(timeout=3)
		snapshot = future.result(timeout=3)
	assert snapshot[5][0]["playlist_ids"] == [1, 1, 3]
	assert {track["index"] for track in snapshot[162]} == {1, 3}


def test_id_reservations_are_unique_and_share_snapshot_lock() -> None:
	pctl = make_player()
	started = Event()
	with ThreadPoolExecutor(max_workers=4) as executor:
		with DATABASE_LOCK:

			def reserve() -> int:
				started.set()
				return allocate_track_id(pctl)

			future = executor.submit(reserve)
			assert started.wait(3)
			assert not future.done()
		first = future.result(timeout=3)
		ids = list(executor.map(lambda _attempt: allocate_track_id(pctl), range(100)))
	assert first == 4
	assert len(set(ids)) == 100
	assert pctl.master_count == 105


def test_repair_preserves_duplicates_offline_tracks_and_selected_occurrence() -> None:
	pctl = make_player()
	del pctl.master_library[2]
	pctl.force_queue = [queue_item(2), queue_item(2, tracks=[queue_item(2), queue_item(3, 3)])]
	pctl.master_count = 1
	assert validate_and_repair_database(pctl) == 4
	assert pctl.default_playlist == [1, 1, 3]
	assert pctl.default_playlist is pctl.multi_playlist[0].playlist_ids
	assert pctl.selected_in_playlist == 2
	assert pctl.playlist_playing_position == 2
	assert pctl.track_queue == [1, 3]
	assert pctl.queue_step == 1
	assert pctl.prefs.reload_state == (1, 25)
	assert pctl.force_queue[0].track_id == 3
	assert pctl.force_queue[0].tracks[0].position == 2
	assert pctl.master_count == 4
	assert not pctl.album_dex
	assert not pctl.shuffle_pools
	assert validate_and_repair_database(pctl) == 0


def test_repair_disables_resume_when_current_track_was_missing() -> None:
	pctl = make_player()
	pctl.queue_step = 1
	del pctl.master_library[2]
	validate_and_repair_database(pctl)
	assert pctl.track_queue == [1, 3]
	assert pctl.prefs.reload_state is None


def test_repair_handles_empty_library_and_empty_expanded_album() -> None:
	pctl = make_player()
	pctl.master_library.clear()
	pctl.force_queue = [queue_item(1, tracks=[])]
	validate_and_repair_database(pctl)
	assert not pctl.default_playlist
	assert not pctl.track_queue
	assert not pctl.force_queue
	assert pctl.queue_step == 0
	assert pctl.selected_in_playlist == -1


def migrate(tmp_path: Path, pctl: SimpleNamespace, version: int) -> None:
	database_migrate(
		tauon=SimpleNamespace(pctl=pctl),
		db_version=version,
		master_library=pctl.master_library,
		legacy_track_misc={},
		install_mode=False,
		multi_playlist=pctl.multi_playlist,
		a_cache_dir="",
		cache_directory=tmp_path,
		config_directory=tmp_path,
		install_directory=tmp_path,
		user_directory=tmp_path,
		gui=SimpleNamespace(),
		gen_codes={},
		prefs=pctl.prefs,
		radio_playlists=[],
		theme=0,
		p_force_queue=pctl.force_queue,
	)


def test_migration_repairs_v79_and_leaves_v80_alone(tmp_path: Path) -> None:
	pctl = make_player()
	del pctl.master_library[2]
	migrate(tmp_path, pctl, 79)
	assert pctl.default_playlist == [1, 1, 3]
	pctl.default_playlist.append(999)
	migrate(tmp_path, pctl, 80)
	assert pctl.default_playlist[-1] == 999


@pytest.mark.parametrize("version", [85, 86])
def test_v87_fills_in_missing_folder_names(tmp_path: Path, version: int) -> None:
	pctl = make_player()
	for track_id, folder in ((1, "."), (2, "Music")):
		track = pctl.master_library[track_id]
		track.parent_folder_path = folder
		track.parent_folder_name = None
	migrate(tmp_path, pctl, version)
	assert [pctl.master_library[i].parent_folder_name for i in (1, 2, 3)] == [".", "Music", "unavailable"]


def test_recovery_backups_preserve_both_original_files(tmp_path: Path) -> None:
	(tmp_path / "state.p").write_bytes(b"original primary")
	(tmp_path / "state.p.backup").write_bytes(b"original backup")
	backup_state_before_repair(tmp_path)
	(tmp_path / "state.p").write_bytes(b"repaired")
	backup_state_before_repair(tmp_path)
	assert (tmp_path / "state.p.bak80").read_bytes() == b"original primary"
	assert (tmp_path / "state.p.backup.bak80").read_bytes() == b"original backup"


def test_full_save_does_not_capture_an_import_after_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	class Defaults(SimpleNamespace):
		def __getattr__(self, name: str) -> None:
			return None

	pctl = Defaults(**vars(make_player()), stop_mode=0)
	pctl.multi_playlist[0].auto_export = False
	pctl.pl_to_id = lambda index: pctl.multi_playlist[index].uuid_int
	pctl.playlist_folders = PlaylistFolders()

	class ImportAfterSnapshot:
		def preset_columns_snapshot(self) -> dict:
			track_id = allocate_track_id(pctl)
			pctl.master_library[track_id] = Track(track_id)
			pctl.default_playlist.append(track_id)
			pctl.track_queue.append(track_id)
			pctl.queue_step += 1
			return {"pl_st": [], "set_bar": False, "set_mode": False, "pl_st_left": 0}

	box = SimpleNamespace(auto_queue_lock=RLock(), auto_queue_state=dict)
	tauon = Defaults(
		pctl=pctl,
		gui=Defaults(custom_mode=False),
		prefs=Defaults(view_prefs={}, lyrics_subs={}, banned_folders=set()),
		bag=SimpleNamespace(should_save_state=True),
		queue_box=box,
		custom=ImportAfterSnapshot(),
		lb=Defaults(),
		rename_files=Defaults(),
		rename_folder=Defaults(),
		top_panel=Defaults(),
		playlist_box=Defaults(),
		litterbox=SimpleNamespace(save=Mock()),
		import_resorts=[],
		user_directory=tmp_path,
		latest_db_version=80,
		show_message=Mock(),
	)
	monkeypatch.setattr(t_main, "save_prefs", Mock())
	t_main.Tauon.save_state(tauon)
	primary = (tmp_path / "state.p").read_bytes()
	assert primary == (tmp_path / "state.p.backup").read_bytes()
	state = pickle.loads(primary)
	assert state[1] == 4
	assert state[5][0]["playlist_ids"] == [1, 2, 1, 3]
	assert state[7] == [1, 2, 3]
	assert state[8] == 2
	assert {record["index"] for record in state[162]} == {1, 2, 3}
	assert pctl.default_playlist[-1] == 4


def test_repair_allows_album_indexing_of_previously_broken_playlist() -> None:
	pctl = make_player()
	pctl.multi_playlist[0].playlist_ids[:] = [36456, 1, 1]
	pctl.default_playlist = pctl.multi_playlist[0].playlist_ids
	track = t_main.TrackClass()
	track.index = 1
	pctl.master_library = {1: track}
	tauon = SimpleNamespace(cm_clean_db=False, pctl=pctl, prefs=SimpleNamespace(gallery_combine_disc=False))
	with pytest.raises(KeyError, match="36456"):
		t_main.Tauon.reload_albums(tauon, quiet=True, custom_list=pctl.default_playlist)
	validate_and_repair_database(pctl)
	assert pctl.default_playlist == [1, 1]
	assert t_main.Tauon.reload_albums(tauon, quiet=True, custom_list=pctl.default_playlist) == [0]


@functools.cache
def main_tree() -> ast.Module:
	"""t_main parsed once; it is large"""
	return ast.parse(Path(t_main.__file__).read_text())


def run_state_loader(directory: Path, latest_db_version: int = 80) -> dict:
	"""Exercise the startup load and failure guard without starting SDL."""
	tree = main_tree()
	main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
	start = next(
		index
		for index, node in enumerate(main.body)
		if isinstance(node, ast.Assign)
		and any(isinstance(target, ast.Name) and target.id == "state_loaded" for target in node.targets)
	)
	body = main.body[start : start + 4]
	context = dict(vars(t_main))
	context.update(
		state_path1=directory / "state.p",
		state_path2=directory / "state.p.backup",
		user_directory=directory,
		latest_db_version=latest_db_version,
		db_version=0,
		legacy_track_misc={},
		bag=SimpleNamespace(master_library={}, p_force_queue=[]),
		prefs=SimpleNamespace(),
		gui=SimpleNamespace(),
	)
	exec(compile(ast.Module(body=body, type_ignores=[]), "<state loader regression>", "exec"), context)  # noqa: S102
	return context


def loader_state() -> list:
	state = [None] * 166
	state[1] = 2
	state[3] = 0
	state[5] = [
		{
			"title": "Test",
			"uuid_int": 100,
			"playlist_ids": [1],
			"playing": False,
			"hide_title": False,
			"last_folder": [],
			"hidden": False,
			"locked": False,
			"parent_playlist_id": None,
			"persist_time_positioning": False,
			"position": 0,
			"selected": 0,
		}
	]
	state[7] = [1]
	state[8] = 0
	state[17] = 79
	state[18] = {}
	state[19] = [1000, 700]
	state[162] = [{"index": 1}]
	return state


@pytest.mark.parametrize("truncated", [False, True])
def test_failed_primary_library_is_not_merged_into_backup(tmp_path: Path, truncated: bool) -> None:
	primary = loader_state()
	primary[162] = [{"index": 999}]
	primary[165] = [{"invalid_field": True}]
	if truncated:
		primary = primary[:18]
	(tmp_path / "state.p").write_bytes(pickle.dumps(primary))
	(tmp_path / "state.p.backup").write_bytes(pickle.dumps(loader_state()))
	loaded = run_state_loader(tmp_path)
	assert loaded["state_loaded"]
	assert set(loaded["bag"].master_library) == {1}
	assert (tmp_path / "state.p.bak80").read_bytes() == pickle.dumps(primary)


@pytest.mark.parametrize(("version", "key"), [(79, "file_ext"), (84, "file_ext"), (85, "format")])
def test_track_formats_load_across_the_v85_rename(tmp_path: Path, version: int, key: str) -> None:
	state = loader_state()
	state[17] = version
	state[162] = [{"index": 1, key: "JELY"}, {"index": 2, key: "FLAC"}]
	(tmp_path / "state.p").write_bytes(pickle.dumps(state))
	library = run_state_loader(tmp_path, latest_db_version=85)["bag"].master_library
	assert [library[index].format for index in (1, 2)] == ["JELY", "FLAC"]


@pytest.mark.parametrize(("path", "name"), [
	("./song.mp3", "."),
	("Music/song.mp3", "Music"),
	("song.mp3", ""),
	("/home/me/Music/song.mp3", "Music"),
	("Artist\\Album\\song.mp3", "Album"),
	("/song.mp3", "/"),
])
def test_set_path_always_gives_a_folder_name(path: str, name: str) -> None:
	track = t_main.TrackClass()
	t_main.set_path(track, path)
	assert track.parent_folder_name == name


def test_failed_loads_cannot_repair_or_overwrite_state(tmp_path: Path) -> None:
	original = pickle.dumps([None] * 10)
	(tmp_path / "state.p").write_bytes(original)
	(tmp_path / "state.p.backup").write_bytes(original)
	with pytest.raises(SystemExit, match="42"):
		run_state_loader(tmp_path)
	assert (tmp_path / "state.p").read_bytes() == original
	assert not (tmp_path / "state.p.bak80").exists()


def test_save_request_during_disk_write_is_not_lost() -> None:
	tree = main_tree()
	worker = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "worker1")
	save_block = next(
		node
		for node in ast.walk(worker)
		if isinstance(node, ast.If)
		and any(isinstance(part, ast.Attribute) and part.attr == "worker_save_state" for part in ast.walk(node.test))
		and any(
			isinstance(statement, ast.Expr)
			and isinstance(statement.value, ast.Call)
			and isinstance(statement.value.func, ast.Attribute)
			and statement.value.func.attr == "save_state"
			for statement in node.body
		)
	)
	tauon = SimpleNamespace(
		worker_save_state=True,
		state_save_generation=0,
		thread_manager=SimpleNamespace(ready=Mock()),
	)
	tauon.save_state = lambda: t_main.Tauon.bg_save(tauon)
	context = {"tauon": tauon, "bag": SimpleNamespace(cue_list=[]), "DATABASE_LOCK": DATABASE_LOCK}
	code = compile(ast.Module(body=save_block.body, type_ignores=[]), "<background save regression>", "exec")
	exec(code, context)  # noqa: S102
	assert tauon.worker_save_state
	tauon.save_state = Mock()
	exec(code, context)  # noqa: S102
	assert not tauon.worker_save_state


@functools.cache
def importer_nodes() -> list[ast.FunctionDef]:
	"""The importer's functions out of the worker thread, parsed once"""
	tree = main_tree()
	worker = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "worker1")
	return [
		next(node for node in worker.body if isinstance(node, ast.FunctionDef) and node.name == name)
		for name in ("add_audio_file", "add_file")
	]


@pytest.fixture
def file_importer(tmp_path: Path) -> dict:
	"""Run the worker's importer without starting its background loop."""
	nodes = importer_nodes()
	pctl = SimpleNamespace(master_count=0, master_library={}, multi_playlist=[])
	pctl.jump = Mock(side_effect=lambda track_id: pctl.master_library[track_id])
	gui = SimpleNamespace(to_got=0, request_frame=Mock(), auto_play_import=True)
	tauon = SimpleNamespace(
		added=[],
		after_scan=[],
		tag_scan=Mock(side_effect=lambda track: track),
		thread_manager=SimpleNamespace(ready=Mock()),
	)
	context = dict(vars(t_main))
	context.update(
		pctl=pctl,
		gui=gui,
		tauon=tauon,
		loaded_paths_cache={},
		gme=None,
		prefs=SimpleNamespace(),
		bag=SimpleNamespace(cue_list=[], formats=SimpleNamespace(DA={"flac", "vgm"}, GME={"vgm"})),
	)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), "<file import regression>", "exec"), context)  # noqa: S102
	context["path"] = tmp_path / "track.flac"
	context["path"].write_bytes(b"audio")
	return context


def test_autoplay_uses_committed_id_after_another_reservation(file_importer: dict) -> None:
	pctl, tauon = file_importer["pctl"], file_importer["tauon"]
	tauon.tag_scan.side_effect = lambda _track: allocate_track_id(pctl)
	file_importer["add_file"](str(file_importer["path"]), force_scan=True)
	assert pctl.master_count == 2
	assert tauon.added == [0]
	pctl.jump.assert_called_once_with(0)
	assert not file_importer["gui"].auto_play_import


@pytest.mark.parametrize("subtracks", [None, 0, 2])
def test_autoplay_handles_failed_empty_and_successful_gme_imports(file_importer: dict, subtracks: int | None) -> None:
	pctl, tauon = file_importer["pctl"], file_importer["tauon"]
	path = file_importer["path"].with_suffix(".vgm")
	path.write_bytes(b"audio")
	gme = Mock()
	gme.gme_open_file.return_value = b"invalid file" if subtracks is None else None
	gme.gme_track_count.return_value = subtracks
	file_importer["gme"] = gme
	tauon.tag_scan.side_effect = lambda _track: allocate_track_id(pctl)
	file_importer["add_file"](str(path), force_scan=True)
	if subtracks:
		assert tauon.added == [1, 3]
		pctl.jump.assert_called_once_with(3)
		assert not file_importer["gui"].auto_play_import
	else:
		assert not pctl.master_library
		pctl.jump.assert_not_called()
		assert file_importer["gui"].auto_play_import


@pytest.mark.parametrize("subtracks", [0, 2])
def test_autoplay_uses_track_published_by_embedded_cue_import(file_importer: dict, subtracks: int) -> None:
	pctl, tauon = file_importer["pctl"], file_importer["tauon"]

	def set_cue_path(track: t_main.TrackClass, path: str) -> None:
		t_main.set_path(track, path)
		track.cue_sheet = "embedded cue"

	def scan_cue(_content: str, _source: t_main.TrackClass) -> None:
		ids = []
		for _subtrack in range(subtracks):
			track = t_main.TrackClass()
			track.index = allocate_track_id(pctl)
			pctl.master_library[track.index] = track
			ids.append(track.index)
		tauon.added.extend(reversed(ids))
		allocate_track_id(pctl)

	file_importer["set_path"] = set_cue_path
	tauon.cue_scan = scan_cue
	file_importer["add_file"](str(file_importer["path"]))
	if subtracks:
		pctl.jump.assert_called_once_with(2)
	else:
		pctl.jump.assert_not_called()
