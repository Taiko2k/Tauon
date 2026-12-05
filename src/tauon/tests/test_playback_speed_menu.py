# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_main import ColourRGBA, Menu, MenuItem, PlayerCtl
from tauon.tests.test_menu_width import make_menu


def speed_menu(monkeypatch: pytest.MonkeyPatch, scale: float = 1.0) -> tuple[Menu, PlayerCtl]:
	menu = make_menu()
	menu.gui.scale = scale
	menu.gui.request_frame = Mock()
	menu.gui.frame_callback_list = []
	menu.window_size = [1200, 1000]
	menu.ddt = Mock()
	menu.ddt.get_text_w = lambda text, _font, *_args, **_kwargs: len(text) * 10
	menu.slider_held = None
	menu.slider_tip_item = menu.slider_value_item = menu.slider_edit_item = None
	menu.slider_tip_timer = menu.slider_value_timer = SimpleNamespace(set=lambda: None, get=lambda: 99)
	menu.slider_value_hold = 1.0
	menu.slider_edit_text, menu.slider_edit_selected = "", False
	menu.pos = [0, 0]
	menu.tauon = SimpleNamespace(chrome_mode=False, aero=SimpleNamespace(active=False), active_pointer_window=None)
	menu.colours = SimpleNamespace(
		menu_text=ColourRGBA(240, 240, 240, 255), menu_text_disabled=ColourRGBA(100, 100, 100, 255),
		menu_background=ColourRGBA(30, 30, 30, 255), menu_highlight_background=ColourRGBA(40, 40, 40, 255),
		menu_tab=ColourRGBA(80, 80, 80, 255), menu_icons=ColourRGBA(200, 200, 200, 255),
		box_button_background=ColourRGBA(50, 50, 50, 255),
	)
	menu.fields = SimpleNamespace(add=Mock())
	menu.inp.mouse_down = True
	menu.inp.right_down = False
	menu.inp.key_esc_press = False
	menu.inp.last_click_location = [0, 0]
	menu.close_next_frame = False
	menu.can_be_spring_clicked = False
	menu.spring_loading_timer.get = lambda: 0
	pctl = PlayerCtl.__new__(PlayerCtl)
	pctl.prefs = SimpleNamespace(playback_speed=1.7)
	pctl.playback_speed_supported = True
	pctl.tauon = SimpleNamespace(gui=menu.gui)
	menu.add_slider(
		"Speed", SimpleNamespace(w=16, h=16, render=Mock()), lambda: pctl.playback_speed, pctl.set_playback_speed,
		0.1, 3.0, lambda: not pctl.playback_speed_supported or menu.tauon.chrome_mode)
	menu.activate(position=[0, 0])
	monkeypatch.setattr(Menu, "switch", menu.id)
	return menu, pctl


def track_geometry(menu: Menu) -> tuple[float, float]:
	"""Left edge and width of the slider track, read from an idle draw."""
	menu.inp.mouse_down = False
	menu.inp.mouse_position = [-1000, -1000]
	menu.clicked = False
	menu.ddt.rect.reset_mock()
	menu.render()
	track = menu.ddt.rect.call_args_list[0].args[0]
	menu.ddt.rect.reset_mock()
	menu.inp.mouse_down = True
	return track[0], track[2]


def expected_speed(portion: float) -> float:
	"""Each half of the track is exponential, so the midpoint is 1.0 and the ends are 0.1 and 3.0."""
	distance = abs(2 * portion - 1) ** 3
	return round(0.1 ** distance if portion <= 0.5 else 3.0 ** distance, 2)


def test_drag_follows_pointer_and_does_not_activate_other_rows(monkeypatch: pytest.MonkeyPatch) -> None:
	menu, pctl = speed_menu(monkeypatch)
	other = Mock()
	menu.add(MenuItem("Other action", other))
	menu.activate(position=[0, 0])
	start_x, slider_w = track_geometry(menu)
	menu.inp.mouse_position = [start_x, 10]
	menu.clicked = True
	menu.render()
	assert pctl.playback_speed == 0.1
	menu.inp.mouse_position = [start_x + slider_w, 35]
	menu.render()
	assert pctl.playback_speed == 3.0
	assert menu.active
	other.assert_not_called()
	menu.inp.mouse_down = False
	menu.render()
	assert menu.slider_held is None


@pytest.mark.parametrize("casting", [False, True])
def test_unavailable_speed_control_is_inert(monkeypatch: pytest.MonkeyPatch, casting: bool) -> None:
	menu, pctl = speed_menu(monkeypatch)
	menu.tauon.chrome_mode = casting
	pctl.playback_speed_supported = casting
	menu.inp.mouse_position = [int(menu.w - menu.h / 2), 10]
	menu.clicked = True
	menu.render()
	assert pctl.playback_speed == 1.7
	assert menu.active


def test_popup_slider_uses_popup_pointer_coordinates(monkeypatch: pytest.MonkeyPatch) -> None:
	menu, pctl = speed_menu(monkeypatch)
	slider_x, slider_w = track_geometry(menu)
	unity_x = slider_x + slider_w / 2
	popup = SimpleNamespace(ddt=menu.ddt, last_local=[unity_x, 10])
	menu.popup_window = popup
	menu.tauon.active_pointer_window = popup
	menu.inp.mouse_position = [-1000, -1000]
	menu.clicked = True
	menu.render()
	assert pctl.playback_speed == 1.0
	assert menu.active


@pytest.mark.parametrize(("portion", "expected"), [
	(0.0, 0.1), (0.25, 0.75), (0.4, 0.98), (0.5, 1.0), (0.6, 1.01), (0.75, 1.15), (1.0, 3.0),
])
def test_speed_is_nonlinear_on_each_side_of_the_midpoint(
	monkeypatch: pytest.MonkeyPatch, portion: float, expected: float,
) -> None:
	menu, pctl = speed_menu(monkeypatch)
	slider_x, slider_w = track_geometry(menu)
	menu.inp.mouse_position = [slider_x + slider_w * portion, 10]
	menu.clicked = True
	menu.render()
	assert pctl.playback_speed == pytest.approx(expected_speed(portion), abs=0.011)
	assert pctl.playback_speed == pytest.approx(expected, abs=0.011)
	filled_track = menu.ddt.rect.call_args_list[1].args[0]
	assert filled_track[2] == pytest.approx(slider_w * portion, abs=1)
	centre_notch = menu.ddt.rect.call_args_list[2].args[0]
	assert centre_notch[0] == slider_x + round(slider_w / 2)
