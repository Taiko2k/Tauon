# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com
"""Settings controls, theme colours, and continuous document scrolling."""

from __future__ import annotations

from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_draw import TDraw
from tauon.t_modules.t_extra import ColourRGBA, contrast_ratio


@pytest.fixture
def settings() -> t_main.Over:
	owner = t_main.Over.__new__(t_main.Over)
	owner.gui = SimpleNamespace(scale=1.0, message_box=False)
	owner.ddt = TDraw(None)
	for handle, size in ((11, 8.5), (12, 9), (13, 10), (211, 8), (212, 9), (213, 10)):
		owner.ddt.prime_font("Sans", size, handle)
	owner.ddt.text = Mock()
	owner.ddt.rect = Mock()
	owner.ddt.rect_a = Mock()
	owner.ddt.bordered_rect = Mock()
	owner.colours = t_main.ColoursClass()
	owner.colours.post_config()
	owner.fields = SimpleNamespace(add=Mock())
	owner.inp = t_main.Input(owner.gui)
	owner.coll = lambda _rect: False
	owner.tauon = SimpleNamespace(
		colours=owner.colours, smooth_scroll=Mock(), aero=SimpleNamespace(active=False)
	)
	owner.tauon.smooth_scroll.enabled.return_value = False
	owner.tauon.smooth_scroll.active.return_value = False
	owner.settings_groups = [t_main.SettingsGroup("audio", "Audio", ColourRGBA(80, 160, 220, 255), [])]
	owner.settings_group_key = "audio"
	owner.settings_baseline = {}
	owner.settings_index = {}
	owner.settings_row_offsets = {}
	owner.settings_keywords = {}
	owner.settings_track_group = "audio"
	owner.settings_track_section = "Section"
	owner.settings_track_section_key = "section"
	owner.settings_doc_origin = 0
	owner.settings_flash_key = ""
	owner.font_list_rect = None
	owner.settings_flash_timer = SimpleNamespace(get=lambda: 99)
	owner.settings_surveying = False
	owner.settings_content_scroll = 0.0
	owner.settings_nav_scroll = 0.0
	owner.settings_content_scroll_bar = SimpleNamespace(
		held=False,
		slide_hold=False,
		draw=Mock(side_effect=lambda *args, **_kwargs: args[4]),
	)
	owner.settings_slider_held = None
	owner.settings_text_focus = None
	owner.settings_text_order = []
	owner.settings_text_seen = []
	owner.settings_text_hit = False
	owner.settings_scale_preview_value = None
	owner.lyrics_panel = False
	owner.click = False
	owner.scroll = 0
	owner.tab_active = 0
	owner.func_page = 0
	owner.tabs = ["General", "Connections", "Audio", "Theme"]
	owner.init2done = True
	owner.theme_editor_enabled = False
	owner.window_size = [1000, 800]
	owner.renderer = None
	owner.ensure_settings_texture = Mock(return_value=None)
	return owner


@pytest.mark.parametrize("width", [220, 1000])
def test_segments_fit_translated_labels_and_fill_available_width(settings: t_main.Over, width: int) -> None:
	options = (("Off", False, Mock()), ("Automatisch nach Albumlautstärke", True, Mock()), ("Album", False, Mock()))
	height = settings.settings_segmented_bar((10, 20), options, width=width)
	rects = [item.args[0] for item in settings.fields.add.call_args_list]
	assert len(rects) == len(options)
	assert rects[1][2] > rects[0][2]
	assert sum(rect[2] for rect in rects) >= width
	for (label, _active, _callback), rect in zip(options, rects, strict=True):
		assert settings.ddt.get_text_w(label, 212) < rect[2]
		assert rect[3] == height
	for previous, following in pairwise(rects):
		assert previous[0] + previous[2] == following[0]


def test_segments_only_activate_an_inactive_option(settings: t_main.Over) -> None:
	inactive, active = Mock(), Mock()
	settings.coll = lambda _rect: True
	settings.settings_segmented_bar((10, 20), (("Off", False, inactive), ("On", True, active)), click=True)
	inactive.assert_called_once_with()
	active.assert_not_called()
	assert settings.inp.global_clicked


@pytest.mark.parametrize(
	("disabled", "allow_disabled_click", "expected_calls"), [(False, False, 1), (True, False, 0), (True, True, 1)]
)
def test_switch_respects_disabled_controls(
	settings: t_main.Over, disabled: bool, allow_disabled_click: bool, expected_calls: int
) -> None:
	callback = Mock(return_value=False)
	settings.coll = lambda _rect: True
	settings.click = True
	settings.settings_switch_row(
		(10, 20, 400, 44),
		callback,
		"Setting",
		"Explanation",
		disabled=disabled,
		disabled_click=allow_disabled_click,
	)
	assert sum(not item.args for item in callback.call_args_list) == expected_calls
	settings.fields.add.assert_called_once_with((10, 20, 400, 44))


def test_switch_returns_updated_value(settings: t_main.Over) -> None:
	settings.coll = lambda _rect: True
	assert settings.settings_switch_row((10, 20, 400, 44), False, "Setting", click=True)
	assert not settings.settings_switch_row((10, 20, 400, 44), True, "Setting", click=True)


def test_scroll_clamps_to_the_current_document(settings: t_main.Over) -> None:
	settings.settings_content_scroll = 500
	assert settings.sync_settings_content_scroll((0, 0, 400, 300), 450) == 150
	assert settings.settings_content_scroll == 150
	assert settings.sync_settings_content_scroll((0, 0, 400, 300), 100) == 0
	assert settings.settings_content_scroll == 0


@pytest.mark.parametrize("background", [ColourRGBA(18, 20, 24, 255), ColourRGBA(244, 232, 216, 255)])
def test_palette_preserves_source_and_adapts_light_surfaces(settings: t_main.Over, background: ColourRGBA) -> None:
	source = settings.tauon.colours
	source.box_background = background
	original_text = source.box_text
	palette = settings.settings_render_colours()
	assert source.box_background == background
	assert source.box_text == original_text
	if settings.settings_background_is_light(background):
		assert palette is not source
		assert palette.box_background != background
		assert contrast_ratio(palette.box_text, palette.box_background) >= 5.5
	else:
		assert palette is source
	assert settings.settings_background_is_light(palette.sys_tab_bg) == settings.settings_background_is_light(
		background
	)
	settings.colours = palette
	assert contrast_ratio(settings.settings_page_accent(), palette.box_background) >= 3.0
