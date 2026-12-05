# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_custom, t_main


def make_visualizer_tauon(search_active: bool = False) -> SimpleNamespace:
	return SimpleNamespace(
		gui=SimpleNamespace(
			draw_vis4_top=True, vis=4, message_box=False,
			spec4_rec=SimpleNamespace(x=0, y=0, w=322, h=100),
		),
		prefs=SimpleNamespace(backend=t_main.Backend.PHAZOR),
		search_over=SimpleNamespace(active=search_active),
		is_level_zero=Mock(return_value=True),
		showcase=SimpleNamespace(render_vis=Mock()),
	)


def test_custom_bars_hide_during_search_and_resume_after_close() -> None:
	tauon = make_visualizer_tauon(search_active=True)
	widget = t_custom.SticksVisWidget()

	widget.draw(tauon, 100, 200, 400, 120)

	assert not tauon.gui.draw_vis4_top
	tauon.showcase.render_vis.assert_not_called()

	tauon.search_over.active = False
	widget.draw(tauon, 100, 200, 400, 120)

	assert tauon.gui.draw_vis4_top
	assert tauon.gui.vis4_clip == (100, 200, 400, 120)


def test_custom_bars_render_below_dialog_without_leaving_deferred_draw() -> None:
	tauon = make_visualizer_tauon()
	tauon.gui.message_box = True

	t_custom.SticksVisWidget().draw(tauon, 100, 200, 400, 120)

	tauon.showcase.render_vis.assert_called_once_with()
	assert not tauon.gui.draw_vis4_top


def test_deferred_bars_skip_search_opened_after_layout_draw(monkeypatch: pytest.MonkeyPatch) -> None:
	showcase = object.__new__(t_main.Showcase)
	showcase.gui = SimpleNamespace(draw_vis4_top=True)
	showcase.tauon = SimpleNamespace(search_over=SimpleNamespace(active=True))
	set_target = Mock()
	monkeypatch.setattr(t_main.sdl3, "set_render_target", set_target)

	showcase.render_vis(top=True)

	assert not showcase.gui.draw_vis4_top
	set_target.assert_not_called()


@pytest.mark.parametrize("synced", [False, True])
def test_custom_lyrics_auto_fetch_without_preset_panels(synced: bool) -> None:
	track = SimpleNamespace(index=1, lyrics="", synced="")
	check_timer = Mock()
	check_timer.get.return_value = 0
	tauon = SimpleNamespace(
		pctl=SimpleNamespace(show_object=lambda: track, playing_time=2),
		prefs=SimpleNamespace(
			auto_lyrics=True, auto_lyrics_checked=[], prefer_synced_lyrics=synced,
			show_lyrics_side=False, show_lyrics_showcase=False,
		),
		gui=SimpleNamespace(scale=1, rsp_x=500, rspw=300, panelY=30, panelBY=51),
		window_size=[400, 300],
		inp=SimpleNamespace(right_click=False),
		lyrics_check_timer=check_timer,
		auto_lyrics_retry={},
		check_lyric_txt=lambda tr: None,
		meta_box=SimpleNamespace(lyrics=Mock()),
		timed_lyrics_ren=SimpleNamespace(generate=lambda tr: bool(tr.synced), render=Mock()),
	)

	tauon.lyric_variants = SimpleNamespace(shows_synced=lambda tr: bool(
		(tauon.prefs.prefer_synced_lyrics or not tr.lyrics) and tauon.timed_lyrics_ren.generate(tr)))

	def fetch_lyrics(tr: SimpleNamespace) -> None:
		if synced:
			tr.synced = "[00:01.00]Fetched lyrics"
		else:
			tr.lyrics = "Fetched lyrics"

	tauon.get_lyric_wiki_silent = Mock(side_effect=fetch_lyrics)
	tauon.test_auto_lyrics = MethodType(t_main.Tauon.test_auto_lyrics, tauon)
	widget = t_custom.LyricsWidget()
	widget.draw(tauon, 0, 0, 400, 300)
	tauon.get_lyric_wiki_silent.assert_not_called()

	check_timer.get.return_value = 6
	widget.draw(tauon, 0, 0, 400, 300)
	widget.draw(tauon, 0, 0, 400, 300)

	tauon.get_lyric_wiki_silent.assert_called_once_with(track)
	assert tauon.prefs.auto_lyrics_checked == [1]
	if synced:
		tauon.timed_lyrics_ren.render.assert_called_with(1, 9, 0, side_panel=True, w=400, h=300)
	else:
		tauon.meta_box.lyrics.assert_called_with(0, 0, 400, 300, track)
	assert (tauon.gui.rsp_x, tauon.gui.rspw, tauon.gui.panelY, tauon.gui.panelBY) == (500, 300, 30, 51)
