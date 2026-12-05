# Copyright © 2026, Tauon contributors

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_db_migrate import database_migrate
from tauon.t_modules.t_prefs import Prefs


def make_prefs(directory: Path) -> Prefs:
	return Prefs(
		view_prefs={}, encoder_output=directory, window_opacity=1.0, ui_scale=1.0,
		power_save=False, discord_allow=False, left_window_control=False, macstyle=False,
		macos=False, phone=False, force_subpixel_text=False, desktop="",
	)


def migrate(tmp_path: Path, prefs: Prefs, *, legacy_use_libre_fm: bool) -> None:
	database_migrate(
		tauon=SimpleNamespace(), db_version=80, master_library={}, legacy_track_misc={},
		legacy_use_libre_fm=legacy_use_libre_fm, install_mode=False, multi_playlist=[], a_cache_dir="",
		cache_directory=tmp_path, config_directory=tmp_path, install_directory=tmp_path, user_directory=tmp_path,
		gui=SimpleNamespace(), gen_codes={}, prefs=prefs, radio_playlists=[], theme=0, p_force_queue=[],
	)


@pytest.mark.parametrize("legacy_use_libre_fm", [True, False])
def test_v81_moves_libre_account_out_of_lastfm_slot(tmp_path: Path, legacy_use_libre_fm: bool) -> None:
	prefs = make_prefs(tmp_path)
	prefs.last_fm_token = "key"
	prefs.last_fm_username = "someone"
	prefs.auto_lfm = True
	migrate(tmp_path, prefs, legacy_use_libre_fm=legacy_use_libre_fm)

	moved = ("key", "someone", True)
	empty = (None, "", False)
	libre = (prefs.libre_fm_token, prefs.libre_fm_username, prefs.auto_libre_fm)
	lastfm = (prefs.last_fm_token, prefs.last_fm_username, prefs.auto_lfm)
	assert (libre, lastfm) == ((moved, empty) if legacy_use_libre_fm else (empty, moved))


def test_services_keep_separate_accounts(tmp_path: Path) -> None:
	prefs = make_prefs(tmp_path)
	tauon = SimpleNamespace(bag=SimpleNamespace(last_fm_enable=True), gui=None, prefs=prefs, show_message=Mock())
	pctl = SimpleNamespace(star_store=None)
	lastfm = t_main.LastFMapi(tauon, pctl)
	librefm = t_main.LastFMapi(tauon, pctl, libre=True)

	librefm.token = "libre-key"
	librefm.username = "libre-user"
	librefm.toggle_enabled()
	assert (prefs.libre_fm_token, prefs.libre_fm_username, prefs.auto_libre_fm) == ("libre-key", "libre-user", True)
	assert (lastfm.token, lastfm.username, lastfm.enabled) == (None, "", False)
	assert librefm.get_network() is t_main.pylast.LibreFMNetwork
	assert lastfm.get_network() is t_main.pylast.LastFMNetwork


def test_scrobbles_go_to_both_services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	prefs = make_prefs(tmp_path)
	lastfm = SimpleNamespace(enabled=True, connected=True, update=Mock())
	librefm = SimpleNamespace(enabled=True, connected=True, update=Mock())
	lb = SimpleNamespace(enable=False)
	tauon = SimpleNamespace(
		prefs=prefs, lastfm=lastfm, librefm=librefm, lb=lb, user_directory=tmp_path,
		gui=SimpleNamespace(request_tracklist_redraw=Mock(), request_frame=Mock()),
	)
	scrobbler = t_main.LastScrob(tauon, SimpleNamespace(lastfm=lastfm, is_private=lambda _track: False))
	track = t_main.TrackClass()
	track.artist, track.title, track.file_ext = "Artist", "Title", "FLAC"

	def immediate_thread(target: Callable[[SimpleNamespace], None], args: list[SimpleNamespace]) -> SimpleNamespace:
		return SimpleNamespace(start=lambda: target(*args))

	monkeypatch.setattr(t_main.threading, "Thread", immediate_thread)
	scrobbler.listen_track(track)
	scrobbler.scrob_full_track(track)

	lastfm.update.assert_called_once_with(track)
	librefm.update.assert_called_once_with(track)
	assert [item.service for item in scrobbler.queue] == ["lfm", "libre"]
