# Copyright © 2026, Tauon contributors
"""#1448: Next/Previous and the arrow keys move through radio stations."""

from types import SimpleNamespace
from unittest.mock import Mock

from tauon.t_modules.t_enums import PlayingState
from tauon.t_modules.t_extra import RadioPlaylist, RadioStation
from tauon.t_modules.t_main import PlayerCtl, RadioBox, RadioView

STATIONS = [RadioStation(title=name, stream_url=f"http://{name}") for name in "abc"]


def make_radio(playing: RadioStation | None, state: PlayingState = PlayingState.URL_STREAM) -> PlayerCtl:
	pctl = PlayerCtl.__new__(PlayerCtl)
	pctl.playing_state = state
	pctl.radio_playlists = [RadioPlaylist(name="Default", uid=1, stations=list(STATIONS))]
	pctl.radio_playlist_viewing = 0
	box = RadioBox.__new__(RadioBox)
	box.pctl = pctl
	box.temp_list = []
	box.loaded_station = playing
	box.load_connecting = False
	box.start = Mock(side_effect=lambda station: setattr(box, "loaded_station", station))
	pctl.radiobox = box
	pctl.queue_box = None  # advance() must not reach the tracklist
	return pctl


def test_next_previous_step_through_stations_and_wrap() -> None:
	pctl = make_radio(STATIONS[2])
	pctl.advance()
	assert pctl.radiobox.loaded_station is STATIONS[0]
	pctl.back()
	pctl.back()
	assert pctl.radiobox.loaded_station is STATIONS[1]


def test_stopped_radio_still_steps_stations() -> None:
	pctl = make_radio(STATIONS[0], PlayingState.STOPPED)
	pctl.advance()
	assert pctl.radiobox.loaded_station is STATIONS[1]


def test_station_matched_by_url_and_from_discover() -> None:
	pctl = make_radio(RadioStation(title="copy", stream_url="http://b"))
	assert pctl.radiobox.find_station(pctl.radiobox.loaded_station)[1] == 1
	found = RadioStation(title="x", stream_url="http://x")
	pctl.radiobox.temp_list = [found, STATIONS[0]]
	pctl.radiobox.loaded_station = found
	pctl.advance()
	assert pctl.radiobox.loaded_station is STATIONS[0]


def test_track_playback_is_not_radio() -> None:
	assert not make_radio(None).radiobox.is_source()
	assert not make_radio(STATIONS[0], PlayingState.PLAYING).radiobox.is_source()


def test_pause_stops_radio() -> None:
	pctl = make_radio(STATIONS[0])
	pctl.stop = Mock()
	pctl.pause_only()
	pctl.stop.assert_called_once()


def make_view(pctl: PlayerCtl, *keys: str) -> RadioView:
	view = RadioView.__new__(RadioView)
	view.pctl = pctl
	view.radiobox = pctl.radiobox
	view.radiobox.tab = 0
	view.filter_open = False
	view.selected = None
	view.visible_rows = 2
	view.interaction_allowed = lambda: True
	view.inp = SimpleNamespace(key_return_press=False)
	view.gui = SimpleNamespace(request_frame=Mock(), keymaps=SimpleNamespace(test=lambda name: name in keys))
	return view


def test_arrows_select_from_playing_station_and_scroll() -> None:
	pctl = make_radio(STATIONS[1])
	view = make_view(pctl, "select-down")
	view.handle_keys()
	assert view.selected is STATIONS[1]
	view.handle_keys()
	assert view.selected is STATIONS[2]
	assert pctl.radio_playlists[0].scroll == 1
	view.handle_keys()
	assert view.selected is STATIONS[2]


def test_enter_plays_selected_station() -> None:
	pctl = make_radio(None, PlayingState.STOPPED)
	view = make_view(pctl, "select-up")
	view.handle_keys()
	assert view.selected is STATIONS[2]
	view.gui.keymaps.test = Mock(return_value=False)
	view.inp.key_return_press = True
	view.handle_keys()
	pctl.radiobox.start.assert_called_once_with(STATIONS[2])
	assert not view.inp.key_return_press
