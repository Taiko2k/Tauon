# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main


@pytest.fixture
def player() -> t_main.PlayerCtl:
	player = object.__new__(t_main.PlayerCtl)
	player.playing_state = t_main.PlayingState.PLAYING
	player.queue_step = 0
	player.track_queue = [1]
	player.master_library = {1: t_main.TrackClass()}
	player.tag_meta = ""
	return player


@pytest.fixture
def tauon(player: t_main.PlayerCtl, monkeypatch: pytest.MonkeyPatch) -> t_main.Tauon:
	tauon = object.__new__(t_main.Tauon)
	tauon.pctl = player
	tauon.show_message = Mock()
	monkeypatch.setattr(t_main, "copy_to_clipboard", Mock())
	return tauon


@pytest.mark.parametrize(("artist", "title", "expected"), [
	("Artist", "Title", "Artist - Title"),
	("Artist", "", "Artist"),
	("", "Title", "Title"),
	("-Artist", "Title-", "-Artist - Title-"),
	("", "-Title-", "-Title-"),
	("", "", "01 - 日本語.flac"),
])
def test_copy_track_metadata_or_filename(tauon: t_main.Tauon, artist: str, title: str, expected: str) -> None:
	track = tauon.pctl.master_library[1]
	track.artist = artist
	track.title = title
	track.filename = "01 - 日本語.flac"
	tauon.pctl.tag_meta = "Stale radio metadata"

	tauon.copy_bb_metadata()

	t_main.copy_to_clipboard.assert_called_once_with(expected)
	tauon.show_message.assert_not_called()


@pytest.mark.parametrize(("tag_meta", "found_tags", "expected"), [
	("Artist - Title", {}, "Artist - Title"),
	("Artist - Title - Live", {}, "Artist - Title - Live"),
	("Live broadcast: Guest DJ", {}, "Live broadcast: Guest DJ"),
	("Raw stream title", {"artist": "Artist", "title": "Title - Live"}, "Artist - Title - Live"),
	("Raw stream title", {"title": "Title"}, "Title"),
])
def test_copy_radio_metadata_from_icy_or_structured_source(
	tauon: t_main.Tauon, tag_meta: str, found_tags: dict[str, str], expected: str,
) -> None:
	player = tauon.pctl
	player.playing_state = t_main.PlayingState.URL_STREAM
	player.radiobox = SimpleNamespace(
		dummy_track=t_main.TrackClass(), loaded_url="https://radio.example/stream",
		websocket_source_urls=[], clear_artwork=Mock(),
	)
	player.tag_meta = tag_meta
	player.found_tags = found_tags
	player.radio_meta_on = ""
	player.radio_rate_timer = SimpleNamespace(get=lambda: 8, set=Mock())
	player.radio_scrobble_timer = SimpleNamespace(get=lambda: 0)
	player.update_tag_history = Mock()
	player.refresh_now_playing = Mock()
	player.mpris = None
	player.lfm_scrobbler = SimpleNamespace(listen_track=Mock(), start_queue=Mock())
	player.tauon = SimpleNamespace(get_radio_art=Mock())
	player.radio_progress()

	tauon.copy_bb_metadata()

	t_main.copy_to_clipboard.assert_called_once_with(expected)
	tauon.show_message.assert_not_called()


@pytest.mark.parametrize("radio", [False, True])
def test_no_metadata_keeps_clipboard_and_reports_unavailable(tauon: t_main.Tauon, radio: bool) -> None:
	if radio:
		tauon.pctl.playing_state = t_main.PlayingState.URL_STREAM
		tauon.pctl.radiobox = SimpleNamespace(dummy_track=t_main.TrackClass())

	tauon.copy_bb_metadata()

	t_main.copy_to_clipboard.assert_not_called()
	tauon.show_message.assert_called_once_with("No metadata available to copy")


def test_no_playing_track_keeps_clipboard(tauon: t_main.Tauon) -> None:
	tauon.pctl.track_queue = []

	tauon.copy_bb_metadata()

	t_main.copy_to_clipboard.assert_not_called()
	tauon.show_message.assert_not_called()


class MenuOpenedError(Exception):
	"""Stop rendering once the title menu has opened."""


@pytest.mark.parametrize("state", [
	t_main.PlayingState.PLAYING, t_main.PlayingState.PAUSED, t_main.PlayingState.URL_STREAM,
])
def test_compact_title_menu_opens_for_tracks_and_radio(
	tauon: t_main.Tauon, monkeypatch: pytest.MonkeyPatch, state: t_main.PlayingState,
) -> None:
	player = tauon.pctl
	player.playing_state = state
	player.playing_time = 0
	player.playing_length = 0
	player.player_volume = 50
	player.active_replaygain = 0
	if state == t_main.PlayingState.URL_STREAM:
		player.track_queue = []
		player.radiobox = SimpleNamespace(dummy_track=t_main.TrackClass())
		player.tag_meta = "Live radio title"
	tauon.gui = SimpleNamespace(
		have_art_bg=True, backdrop=True, panelBY=51, scale=1, display_time_mode=0, seek_cur_show=False,
		buffering=False, buffering_visible=lambda: False, showed_title=False, fullscreen=False,
		bb_show_art=False, cur_time=0, mode=1, mode_toast_text="", panel=0, progress_bar_w=0, show_bottom_title=True,
		theme_name="", tool_tip_lock_off_b=False, tool_tip_lock_off_f=False, update_on_drag=False,
		seek_bar_rect=(0, 0, 0, 0), volume_bar_rect=(0, 0, 0, 0), request_frame=Mock(), delay_frame=Mock(),
	)
	tauon.prefs = SimpleNamespace(scrobble_mark=False, hide_bottom_title=False, volume_locked=True)
	tauon.inp = SimpleNamespace(
		mouse_click=False, right_click=True, mouse_position=(350, 685), mouse_up=False,
		mouse_down=False, mouse_wheel=0,
	)
	tauon.ddt = Mock()
	tauon.ddt.get_text_w = lambda text, _font: 6 * len(text)
	tauon.ddt.text.return_value = 200
	tauon.fonts = SimpleNamespace(panel_title=213, bottom_panel_time=212)
	tauon.radiobox = SimpleNamespace(load_connecting=False)
	tauon.mode_menu = SimpleNamespace(activate=Mock(side_effect=MenuOpenedError))
	tauon.activate_now_playing_menu = Mock(side_effect=MenuOpenedError)
	tauon.style_overlay = SimpleNamespace(tint_from_background=lambda colour, *_args, **_kwargs: colour)
	tauon.aero = SimpleNamespace(active=False)
	colour = t_main.ColourRGBA(40, 40, 40, 255)
	bar = object.__new__(t_main.BottomBarType1)
	bar.tauon = tauon
	for name in ("gui", "prefs", "inp", "ddt"):
		setattr(bar, name, getattr(tauon, name))
	bar.pctl = player
	bar.renderer = None
	bar.window_size = [1200, 700]
	bar.colours = SimpleNamespace(**dict.fromkeys((
		"bottom_panel_colour", "seek_bar_background", "seek_bar_fill", "volume_bar_background",
		"volume_bar_fill", "media_buttons_off", "media_buttons_active", "media_buttons_over",
		"mode_button_off", "mode_button_active", "mode_button_over", "bar_title_text",
		"time_playing",
	), colour))
	bar.seek_bar_position = [300, 649]
	bar.seek_bar_size = [900, 15]
	bar.volume_bar_position = [1000, 675]
	bar.volume_bar_size = [100, 14]
	bar.control_line_bottom = 35
	bar.seek_down = False
	bar.seek_hit = False
	bar.volume_bar_being_dragged = False
	bar.fields = Mock()
	bar.coll = lambda rect: t_main.coll_point(tauon.inp.mouse_position, rect)
	monkeypatch.setattr(t_main.sdl3, "set_render_draw_blend_mode", Mock())

	with pytest.raises(MenuOpenedError):
		bar.render()

	# Right-click on the title opens the track's menu, not the mode menu
	tauon.activate_now_playing_menu.assert_called_once_with()
	tauon.mode_menu.activate.assert_not_called()
