# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import SimpleNamespace

from tauon.t_modules.t_extra import ColourRGBA
from tauon.t_modules.t_main import LyricRuby, LyricSwitcher

WHITE = ColourRGBA(255, 255, 255, 255)
BLACK = ColourRGBA(0, 0, 0, 255)


class FakeDraw:
	scale = 1.0

	def __init__(self) -> None:
		self.f_dict = {20: ("Sans 14.0", 0, 14.0)}
		self.texts: list[tuple] = []
		self.colours: list[ColourRGBA] = []
		self.rects: list[tuple] = []
		self.geometry_calls: list[tuple] = []

	def prime_font(self, name: str, size: float, handle: int) -> None:
		self.f_dict[handle] = (f"{name} {size}", 0, size)

	def get_text_wh(self, text: str, font: int, max_x: int, wrap: bool = False, line_gap: int = 0) -> tuple[int, int]:
		return 10 * len(text), 12

	def get_text_w(self, text: str, font: int) -> int:
		return 10 * len(text)

	def get_y_offset(self, text: str, font: int, max_x: int) -> int:
		return 3

	def wrapped_text_geometry(self, text, font, max_w, centre, offsets, line_gap=0):
		self.geometry_calls.append((text, max_w, centre, line_gap))
		# Two rows; the second starts at character 5
		rows = [(0, 20, 0, 100), (20 + line_gap, 40 + line_gap, 0, 100)]
		return rows, [(0 if o < 5 else 1, 10.0 * (o % 5)) for o in offsets]

	def text(self, location, text, colour, font, max_w=4000, bg=None, line_gap=0):
		self.texts.append((tuple(location), text, font))
		self.colours.append(colour)

	def rect(self, rect, colour) -> None:
		self.rects.append(rect)


def make_ruby() -> tuple[LyricRuby, FakeDraw]:
	ddt = FakeDraw()
	ruby = LyricRuby.__new__(LyricRuby)
	ruby.ddt = ddt
	ruby.gui = SimpleNamespace(scale=1.0, request_frame=lambda: None)
	ruby.fonts = {}
	ruby.metrics = {}
	ruby.offsets = {}
	ruby.geometry = {}
	ruby.window_size = [800, 600]
	ruby.group_layouts = {}
	return ruby, ddt


def test_static_groups_are_spaced_apart_and_blank_lines_keep_a_row() -> None:
	ruby, ddt = make_ruby()
	groups = ("空\nそら", "", "海\nうみ")
	heights, total, gap, row_h = ruby.group_layout(groups, 20, 200)
	# Fake rows are 12px; the gap is 60% of a row
	assert (heights, gap, row_h) == ([12, 12, 12], 7, 12)
	assert total == 12 * 3 + 7 * 2
	ruby.draw_groups((10, 100, 4, 200), groups, 20, WHITE, BLACK, 200)
	# The blank group draws nothing but keeps its space
	assert [(location, text) for location, text, _font in ddt.texts] == [
		((10, 100, 4, 200), "空\nそら"),
		((10, 100 + 12 + 7 + 12 + 7, 4, 200), "海\nうみ"),
	]


def test_reading_font_is_two_thirds_size_and_gap_fits_it() -> None:
	ruby, ddt = make_ruby()
	handle = ruby.font(20)
	assert handle != 20
	assert ddt.f_dict[handle][2] == 14.0 * LyricRuby.SIZE
	# Height 12 less 2px of overlap, plus 1px of padding
	assert ruby.gap(20) == 11
	assert ruby.font(20) == handle


def test_readings_sit_centred_above_their_kanji_on_each_row() -> None:
	ruby, ddt = make_ruby()
	gap = ruby.gap(20)
	# 空 at 0-1 on row 0, 海 at 6-7 on row 1
	ruby.draw((100, 50, 4, 200), "空と青い海と", 20, ((0, 1, "そら"), (6, 7, "うみ")), WHITE, BLACK, gap)
	assert ddt.geometry_calls == [("空と青い海と", 200, False, gap)]
	(first, first_text, _f1), (second, second_text, _f2) = ddt.texts
	assert first_text == "そら"
	assert second_text == "うみ"
	# Centred between the span edges, gap above the row top, plus the font's y offset
	assert first == (105, 50 + 0 - gap + 3, 2)
	assert second == (100 + 15, 50 + 20 + gap - gap + 3, 2)


def test_no_readings_without_a_gap_or_spans() -> None:
	ruby, ddt = make_ruby()
	ruby.draw((0, 0, 4, 100), "空", 20, ((0, 1, "そら"),), WHITE, BLACK, 0)
	ruby.draw((0, 0, 4, 100), "空", 20, (), WHITE, BLACK, 10)
	assert ddt.texts == []


def test_row_readings_only_cover_the_part_of_a_span_on_that_row() -> None:
	ruby, ddt = make_ruby()
	# Row holds the entry's text from offset 2: "青い海"
	ruby.draw_row(10, 40, "青い海", 2, ((0, 1, "そら"), (2, 3, "あお"), (4, 5, "うみ")), 20, WHITE, BLACK)
	readings = [(location, text) for location, text, _font in ddt.texts]
	gap = ruby.gap(20)
	assert readings == [
		((15, 40 - 3 - gap + 3, 2), "あお"),
		((35, 40 - 3 - gap + 3, 2), "うみ"),
	]


def test_spinner_draws_a_ring_and_asks_for_frames() -> None:
	ruby, ddt = make_ruby()
	frames: list[int] = []
	ruby.gui.request_frame = lambda: frames.append(1)
	ruby.spinner(50, 50, WHITE, BLACK)
	assert len(ddt.rects) == 8
	assert frames


def make_switcher(readings: bool, mode: str = "original", variants: list | None = None) -> tuple[LyricSwitcher, list]:
	chosen: list[str] = []
	ddt = FakeDraw()
	switcher = LyricSwitcher.__new__(LyricSwitcher)
	switcher.tauon = SimpleNamespace(
		lyric_variants=SimpleNamespace(
			variants=lambda track: variants or [],
			offers_readings=lambda track, synced: readings,
			reading_mode=lambda: mode,
			select=lambda variant: None,
		),
		prefs=SimpleNamespace(lyrics_language=""),
		set_lyrics_reading=chosen.append,
	)
	switcher.ddt = ddt
	switcher.gui = SimpleNamespace(scale=1.0, request_frame=lambda: None)
	switcher.inp = SimpleNamespace(mouse_click=False)
	switcher.coll = lambda rect: False
	switcher.fields = SimpleNamespace(add=lambda rect: None)
	switcher.colours = SimpleNamespace(lyrics=WHITE, active_lyric=WHITE)
	switcher.font = 211
	switcher.layout = []
	switcher.bg = None
	switcher.icons_only = False
	return switcher, chosen


def test_reading_row_shows_only_for_japanese_lyrics() -> None:
	switcher, _chosen = make_switcher(readings=False)
	assert switcher.begin(object(), (0, 0, 600, 400), False, BLACK) == 0
	assert switcher.layout == []


def test_reading_row_lists_the_modes_left_to_right_and_marks_the_current_one() -> None:
	switcher, _chosen = make_switcher(readings=True, mode="kana")
	reserved = switcher.begin(object(), (0, 0, 600, 400), False, BLACK)
	assert reserved > 0
	items = sorted(((seg[0], item, selected) for seg, item, selected in switcher.layout), key=lambda entry: entry[0])
	assert [item for _x, item, _selected in items] == ["original", "furigana", "kana", "romaji"]
	assert [item for _x, item, selected in items if selected] == ["kana"]
	assert {seg[1] for seg, _item, _selected in switcher.layout} == {8}


def test_reading_row_goes_below_the_variant_chips() -> None:
	variant = SimpleNamespace(label="ja", synced=False, key="ja", lang="ja", tag="", base=True)
	other = SimpleNamespace(label="en", synced=False, key="en", lang="en", tag="", base=False)
	switcher, _chosen = make_switcher(readings=True, variants=[variant, other])
	switcher.begin(object(), (0, 0, 600, 400), False, BLACK)
	rows = {item if isinstance(item, str) else "variant": seg[1] for seg, item, _selected in switcher.layout}
	assert rows["variant"] < rows["original"] == rows["romaji"]


def test_clicking_a_reading_chip_picks_that_mode() -> None:
	switcher, chosen = make_switcher(readings=True, mode="original")
	switcher.begin(object(), (0, 0, 600, 400), False, BLACK)
	target = next(seg for seg, item, _selected in switcher.layout if item == "romaji")
	switcher.inp.mouse_click = True
	switcher.coll = lambda rect: rect == target
	switcher.begin(object(), (0, 0, 600, 400), False, BLACK)
	assert chosen == ["romaji"]
	assert switcher.inp.mouse_click is False


def test_kana_groups_draw_the_original_smaller_above_full_size_kana() -> None:
	ruby, ddt = make_ruby()
	small = ruby.original_font(20)
	assert ddt.f_dict[small][2] == 14.0 * LyricRuby.KANA_ORIGINAL
	assert ruby.split_original("空\nそら", 20, True) == [("空", small), ("そら", 20)]
	# Lines without a kana line keep their size, and so does everything outside kana mode
	assert ruby.split_original("ありがとう", 20, True) == [("ありがとう", 20)]
	assert ruby.split_original("空\nsora", 20, False) == [("空\nsora", 20)]

	ruby.draw_groups((10, 100, 4, 200), ("空\nそら",), 20, WHITE, BLACK, 200, small=True)
	assert [(location, text, font) for location, text, font in ddt.texts] == [
		((10, 100, 4, 200), "空", small),
		# 12px row plus 2px between the original and its kana
		((10, 114, 4, 200), "そら", 20),
	]
	# The original is dimmed towards the background, the kana keeps the lyrics colour
	assert ddt.colours == [ColourRGBA(170, 170, 170, 255), WHITE]
	heights, _total, _gap, _row_h = ruby.group_layout(("空\nそら",), 20, 200, small=True)
	assert heights == [26]
