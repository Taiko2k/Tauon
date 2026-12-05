# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_custom, t_main

COMMENT = "Free download at https://example.bandcamp.com/album/x now\nSecond line"


def make_track(**kw) -> SimpleNamespace:
	fields = dict(
		title="Song", artist="Artist", album="", album_artist="", composer="", date="", genre="",
		track_number="", track_total="", disc_number="", disc_total="", length=0, file_ext="FLAC",
		bitrate=0, samplerate=0, bit_depth=0, comment=COMMENT,
	)
	fields.update(kw)
	return SimpleNamespace(**fields)


class FakeDDT:
	def __init__(self) -> None:
		self.text_background_colour = None
		self.calls: list[tuple] = []
		self.rects: list[tuple] = []

	def rect(self, rect, colour) -> None:
		self.rects.append((tuple(rect), colour.a))

	def text(self, location, text, colour, font, max_w=4000) -> int:
		self.calls.append((tuple(location), text, max_w))
		return 0

	def get_text_w(self, text: str, font: int) -> int:
		return len(text) * 6


def make_tauon(track, right_click=False, mouse_click=False, mouse=(0, 0)) -> SimpleNamespace:
	colour = t_custom.ColourRGBA(200, 200, 200, 255)
	tauon = SimpleNamespace(
		gui=SimpleNamespace(scale=1, cursor_want=0, request_frame=Mock()),
		ddt=FakeDDT(),
		inp=SimpleNamespace(mouse_position=mouse, mouse_wheel=0, right_click=right_click, mouse_click=mouse_click),
		colours=SimpleNamespace(
			side_panel_background=colour, lm=False, side_bar_line1=colour, side_bar_line2=colour,
			link_text=colour),
		pctl=SimpleNamespace(show_object=lambda: track),
		details_menu=SimpleNamespace(activate=Mock(), active=False, reference=None),
		fields=SimpleNamespace(add=Mock()),
		is_level_zero=Mock(return_value=True),
	)
	tauon.coll = lambda r: r[0] <= mouse[0] < r[0] + r[2] and r[1] <= mouse[1] < r[1] + r[3]
	# Real link drawing against the fake ddt.
	tauon.draw_linked_text = lambda *a, **k: t_main.Tauon.draw_linked_text(tauon, *a, **k)
	return tauon


def test_field_value_keeps_full_comment_but_row_shows_first_line() -> None:
	track = make_track()
	assert t_custom.DetailsWidget.field_value(track, "Comment") == COMMENT
	rows = t_custom.DetailsWidget._rows(track)
	assert ("Comment", "Comment", COMMENT.splitlines()[0]) in rows
	assert [key for key, _label, _value in rows] == ["Title", "Artist", "Codec", "Comment"]


def test_right_click_opens_copy_menu_for_clicked_row() -> None:
	track = make_track()
	# Rows start at y=2 and are 22 high: Title, Artist, Codec, Comment.
	tauon = make_tauon(track, right_click=True, mouse=(50, 2 + 2 * 22 + 5))
	t_custom.DetailsWidget().draw(tauon, 0, 0, 400, 200)
	tauon.details_menu.activate.assert_called_once_with((track, "Codec"))
	assert tauon.inp.right_click is False


def test_open_menu_highlights_its_row_in_that_widget_only() -> None:
	track = make_track()
	tauon = make_tauon(track, right_click=True, mouse=(50, 2 + 22 + 5))
	widget, other = t_custom.DetailsWidget(), t_custom.DetailsWidget()
	widget.draw(tauon, 0, 0, 400, 200)
	ref = tauon.details_menu.activate.call_args.args[0]
	assert ref == (track, "Artist")
	tauon.details_menu.active, tauon.details_menu.reference = True, ref

	def highlights() -> list[tuple]:
		return [r for r, a in tauon.ddt.rects if a == 22]

	tauon.ddt.rects.clear()
	widget.draw(tauon, 0, 0, 400, 200)
	assert highlights() == [(0, 2 + 22, 400, 22)]

	tauon.ddt.rects.clear()
	other.draw(tauon, 0, 0, 400, 200)
	assert highlights() == []

	tauon.details_menu.active = False
	tauon.ddt.rects.clear()
	widget.draw(tauon, 0, 0, 400, 200)
	assert highlights() == []


def test_right_click_below_rows_opens_nothing() -> None:
	tauon = make_tauon(make_track(), right_click=True, mouse=(50, 150))
	t_custom.DetailsWidget().draw(tauon, 0, 0, 400, 200)
	tauon.details_menu.activate.assert_not_called()


def test_right_click_ignored_without_track() -> None:
	tauon = make_tauon(None, right_click=True, mouse=(50, 50))
	t_custom.DetailsWidget().draw(tauon, 0, 0, 400, 200)
	tauon.details_menu.activate.assert_not_called()


def test_comment_link_click_opens_browser(monkeypatch: pytest.MonkeyPatch) -> None:
	opened = Mock()
	monkeypatch.setattr(t_custom.webbrowser, "open", opened)
	# Comment is the 4th row: ry = 2 + 3 * 22. Label column is 110 wide, pad 10.
	link_x = 110 + 10 + len("Free download at ") * 6 + 5
	tauon = make_tauon(make_track(), mouse_click=True, mouse=(link_x, 2 + 3 * 22 + 5))
	t_custom.DetailsWidget().draw(tauon, 0, 0, 1000, 200)
	opened.assert_called_once_with("https://example.bandcamp.com/album/x", new=2, autoraise=True)
	assert tauon.gui.cursor_want == 3
	assert tauon.inp.mouse_click is False
	assert "Free download at " in [text for _loc, text, _w in tauon.ddt.calls]


def test_linked_text_clips_to_max_w() -> None:
	tauon = make_tauon(None)
	left, width, target = t_main.Tauon.draw_linked_text(
		tauon, (0, 0), "see https://example.com tail", None, 212, max_w=60)
	assert target == "https://example.com"
	assert left == 24
	assert width == 36  # clipped at max_w
	texts = [text for _loc, text, _w in tauon.ddt.calls]
	assert " tail" not in texts  # rest starts beyond max_w

