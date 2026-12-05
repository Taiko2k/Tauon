"""Per-word synced lyrics: enhanced LRC parsing, estimates and the step/sweep split."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_extra import ColourRGBA
from tauon.t_modules.t_lyric_variants import (
	LyricWord,
	estimate_words,
	merge_variants,
	parse_lrc,
	parse_lrc_lines,
	split_word_stamps,
)
from tauon.t_modules.t_main import TimedLyricsRen, strip_lrc_formatting


def spans(text: str, words: list[LyricWord]) -> list[str]:
	return [text[w.first:w.last] for w in words]


# Parsing

def test_split_word_stamps_basic() -> None:
	text, words = split_word_stamps("<00:01.00>In <00:01.50>case <00:02.00>home <00:04.00>", 1.0)
	assert text == "In case home"
	assert spans(text, words) == ["In", "case", "home"]
	assert [(w.start, w.end) for w in words] == [(1.0, 1.5), (1.5, 2.0), (2.0, 4.0)]


def test_split_word_stamps_lead_text_uses_line_time() -> None:
	text, words = split_word_stamps("lead <00:03.00>word", 2.0)
	assert text == "lead word"
	assert [(w.start, w.end) for w in words] == [(2.0, 3.0), (3.0, None)]


def test_split_word_stamps_syllables() -> None:
	text, words = split_word_stamps("<00:01.00>Hel<00:01.20>lo <00:01.60>you", 1.0)
	assert text == "Hello you"
	assert spans(text, words) == ["Hel", "lo", "you"]


def test_split_word_stamps_none() -> None:
	assert split_word_stamps("plain line", 1.0) == ("plain line", [])


def test_split_word_stamps_backwards_dropped() -> None:
	assert split_word_stamps("<00:02.00>a <00:01.00>b", 2.0) == ("a b", [])


def test_parse_lrc_strips_word_stamps() -> None:
	assert parse_lrc(["[00:01.00]<00:01.00>a <00:01.50>b"]) == [(1.0, "a b")]


def test_parse_lrc_lines_words_and_translation() -> None:
	out = parse_lrc_lines([
		"[00:01.00]<00:01.00>one <00:01.40>two",
		"[00:01.00]translation",
		"[00:05.00]plain",
	])
	assert out[0].text == "one two\ntranslation"
	assert spans(out[0].text, out[0].words) == ["one", "two"]
	assert out[1].words == []


def test_last_word_end_capped_by_next_line() -> None:
	out = parse_lrc_lines(["[00:01.00]<00:01.00>a <00:01.50>b", "[00:02.00]next"])
	assert out[0].words[-1].end == 2.0


def test_last_word_end_estimated_without_next_line() -> None:
	out = parse_lrc_lines(["[00:01.00]<00:01.00>a <00:01.50>b"])
	# Twice the average of the other words, at least 0.6 s
	assert out[0].words[-1].end == pytest.approx(2.5)


def test_repeated_line_stamp_shifts_words() -> None:
	out = parse_lrc_lines(["[00:10.00][00:20.00]<00:10.00>a <00:10.50>b <00:11.00>"])
	assert [w.start for w in out[1].words] == [20.0, 20.5]


def test_untimed_continuation_stamps_stripped() -> None:
	out = parse_lrc_lines(["[00:01.00]a", "<00:01.50>b"])
	assert out[0].text == "a\nb"


def test_word_timed_variant_not_merged_into_line_timed() -> None:
	from tauon.t_modules.t_lyric_variants import LyricVariant
	words = "[00:01.00]<00:01.00>a <00:01.50>b"
	out = merge_variants("[00:01.00]a b", "", [LyricVariant(True, words, "", "", "sidecar")])
	assert len([v for v in out if v.synced]) == 2


def test_strip_lrc_formatting_removes_word_stamps() -> None:
	assert strip_lrc_formatting("[00:01.00]<00:01.00>a <00:01.50>b") == "a b\n"


# Estimates

def test_estimate_words_by_length() -> None:
	words = estimate_words("aa bbbb\ntranslation", 10.0, 20.0)
	assert spans("aa bbbb", words) == ["aa", "bbbb"]
	assert words[0].start == 10.0
	assert words[1].start == words[0].end
	# Shorter word, shorter time; capped by singing pace, not the 10 s gap
	assert words[0].end - words[0].start < words[1].end - words[1].start
	assert words[-1].end < 12.0


def test_estimate_words_unspaced_script() -> None:
	assert len(estimate_words("夜が来る", 0.0, 2.0)) == 4


def test_estimate_words_blank() -> None:
	assert estimate_words("", 0.0, 2.0) == []


# TimedLyricsRen

def make_ren(style: str = "step", estimate: bool = False) -> TimedLyricsRen:
	ren = TimedLyricsRen.__new__(TimedLyricsRen)
	ren.prefs = SimpleNamespace(lyrics_word_style=style, lyrics_word_estimate=estimate, lyrics_centre=False)
	ren.ready = True
	ren.data = [(1.0, "one two"), (5.0, "three")]
	ren.words = [[LyricWord(1.0, 1.5, 0, 3), LyricWord(1.5, 2.0, 4, 7)], []]
	ren.estimated = {}
	ren.word_spans = {}
	return ren


def test_line_words_by_line_style() -> None:
	assert make_ren("line").line_words(0) == []


def test_line_words_falls_back_without_estimate() -> None:
	ren = make_ren("step")
	assert len(ren.line_words(0)) == 2
	assert ren.line_words(1) == []
	assert not ren.falls_back_to_lines()


def test_line_words_estimates_when_enabled() -> None:
	assert spans("three", make_ren("sweep", estimate=True).line_words(1)) == ["three"]


def test_falls_back_to_lines() -> None:
	ren = make_ren("step")
	ren.words = [[], []]
	assert ren.falls_back_to_lines()
	ren.prefs.lyrics_word_estimate = True
	assert not ren.falls_back_to_lines()


class FakeDraw:
	"""One row from x=0 to 100; "one" at 0-30, "two" at 40-70."""

	def __init__(self) -> None:
		self.draws: list[tuple[tuple[int, int, int, int], ColourRGBA]] = []
		self.clip = None

	def wrapped_text_geometry(self, text, font, max_w, centre, offsets, line_gap=0):
		xs = {0: 0.0, 3: 30.0, 4: 40.0, 7: 70.0}
		return [(0, 20, 0, 100)], [(0, xs[o]) for o in offsets]

	def text(self, location, text, colour, font, max_w, bg, line_gap=0):
		self.draws.append(((self.clip.x, self.clip.y, self.clip.w, self.clip.h), colour))


@pytest.fixture
def drawing(monkeypatch):
	ddt = FakeDraw()
	monkeypatch.setattr(t_main.sdl3, "get_render_clip_rect", lambda _r: None)

	def set_clip(_r, rect):
		ddt.clip = rect
	monkeypatch.setattr(t_main.sdl3, "set_render_clip_rect", set_clip)
	return ddt


def split_x(ren: TimedLyricsRen, ddt: FakeDraw, t: float) -> float:
	ren.ddt = ddt
	ren.tauon = SimpleNamespace(renderer=None)
	ren.window_size = (500, 500)
	ren.colours = SimpleNamespace(lyrics=ColourRGBA(100, 100, 100, 255), active_lyric=ColourRGBA(255, 255, 255, 255))
	ddt.draws.clear()
	assert ren.draw_word_line([10, 50, 4, 100], "one two", ren.words[0], 0, t, 1, 112, ColourRGBA(0, 0, 0, 255))
	sung = [rect for rect, colour in ddt.draws if colour == ren.colours.active_lyric]
	return sung[0][0] + sung[0][2] - 10


def test_step_split_covers_whole_current_word(drawing) -> None:
	ren = make_ren("step")
	# Halfway into the space after "one"
	assert split_x(ren, drawing, 1.2) == 35
	# Last word reaches the row's right edge
	assert split_x(ren, drawing, 1.6) == 100


def test_sweep_split_moves_through_word(drawing) -> None:
	ren = make_ren("sweep")
	# "two" spans 35-100 and is halfway sung
	assert split_x(ren, drawing, 1.75) == pytest.approx(67.5, abs=1)


def test_before_first_word_nothing_sung(drawing) -> None:
	# The sung clip stops at the first glyph
	assert split_x(make_ren("step"), drawing, 0.5) <= 0
