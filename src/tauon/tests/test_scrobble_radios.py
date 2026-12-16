# Copyright © 2026, Tauon contributors

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_config import Config
from tauon.t_modules.t_prefs import Prefs


def make_bag(directory: Path) -> SimpleNamespace:
	prefs = Prefs(
		view_prefs={}, encoder_output=directory, window_opacity=1.0, ui_scale=1.0,
		power_save=False, discord_allow=False, left_window_control=False, macstyle=False,
		macos=False, phone=False, force_subpixel_text=False, desktop="",
	)
	return SimpleNamespace(
		cf=Config(), prefs=prefs, dirs=SimpleNamespace(config_directory=directory),
		windows=False, formats=SimpleNamespace(VID=set(), DA=set()), download_directories=[],
	)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("track_format", ["RADIO", "FLAC", "JELY"])
def test_radio_setting_controls_scrobbles_and_now_playing(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool, track_format: str,
) -> None:
	prefs = make_bag(tmp_path).prefs
	prefs.scrobble_radios = enabled
	prefs.auto_lfm = True
	prefs.maloja_enable = True
	prefs.maloja_url = "https://maloja.example"
	lastfm = SimpleNamespace(enabled=True, connected=True, update=Mock())
	librefm = SimpleNamespace(enabled=False, connected=False, details_ready=lambda: False, update=Mock())
	lb = SimpleNamespace(enable=True, listen_playing=Mock())
	tauon = SimpleNamespace(
		prefs=prefs, lastfm=lastfm, librefm=librefm, lb=lb, user_directory=tmp_path,
		gui=SimpleNamespace(request_tracklist_redraw=Mock(), request_frame=Mock()),
	)
	scrobbler = t_main.LastScrob(tauon, SimpleNamespace(lastfm=lastfm, is_private=lambda _track: False))
	track = t_main.TrackClass()
	track.artist, track.title, track.format, track.is_network = "Artist", "Title", track_format, track_format != "FLAC"

	def immediate_thread(target: Callable[[SimpleNamespace], None], args: list[SimpleNamespace]) -> SimpleNamespace:
		return SimpleNamespace(start=lambda: target(*args))

	monkeypatch.setattr(t_main.threading, "Thread", immediate_thread)
	scrobbler.listen_track(track)
	scrobbler.scrob_full_track(track)

	if enabled or track_format != "RADIO":
		lastfm.update.assert_called_once_with(track)
		lb.listen_playing.assert_called_once_with(track)
		# Jellyfin tracks also count a play on the server
		server = ["jelly"] if track_format == "JELY" else []
		assert [item.service for item in scrobbler.queue] == [*server, "lfm", "lb", "maloja"]
	else:
		lastfm.update.assert_not_called()
		lb.listen_playing.assert_not_called()
		assert not scrobbler.queue


@pytest.mark.parametrize("enabled", [True, False])
def test_radio_setting_survives_restart(tmp_path: Path, enabled: bool) -> None:
	bag = make_bag(tmp_path)
	t_main.load_prefs(bag)
	bag.prefs.scrobble_radios = enabled
	t_main.save_prefs(bag)

	restarted = make_bag(tmp_path)
	t_main.load_prefs(restarted)
	assert restarted.prefs.scrobble_radios is enabled


def test_existing_config_keeps_radio_scrobbling_enabled(tmp_path: Path) -> None:
	(tmp_path / "tauon.conf").write_text("[scrobbling]\nscrobble-jellyfin = false\n")
	bag = make_bag(tmp_path)
	t_main.load_prefs(bag)
	assert bag.prefs.scrobble_radios is True
