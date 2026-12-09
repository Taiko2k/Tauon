# Copyright © 2026, Tauon contributors

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

from tauon.t_modules import t_romaji

if TYPE_CHECKING:
	from collections.abc import Iterator


class StubWord(NamedTuple):
	start: float
	end: float | None
	first: int
	last: int


class StubLrcLine(NamedTuple):
	time: float
	text: str
	words: list[StubWord]


@pytest.fixture(autouse=True)
def _clear_romaji_caches() -> Iterator[None]:
	t_romaji.romanize_japanese.cache_clear()
	t_romaji.kana_reading.cache_clear()
	t_romaji.furigana.cache_clear()
	t_romaji.reading_plain_entries.cache_clear()
	t_romaji.reading_plain_lyrics.cache_clear()
	t_romaji.plain_furigana.cache_clear()
	yield
	t_romaji.romanize_japanese.cache_clear()
	t_romaji.kana_reading.cache_clear()
	t_romaji.furigana.cache_clear()
	t_romaji.reading_plain_entries.cache_clear()
	t_romaji.reading_plain_lyrics.cache_clear()
	t_romaji.plain_furigana.cache_clear()


@pytest.mark.parametrize(("text", "expected"), [
	("こんにちは", True),
	("カタカナ", True),
	("ｱﾉｫ", True),
	("ﾁｮ", True),
	("世界とあなた", True),
	("世界", False),
	("你好世界", False),
	("约翰・史密斯", False),
	("A・B", False),
	("Hello world", False),
	("Kimi no na wa", False),
	("", False),
])
def test_has_japanese_kana(text: str, expected: bool) -> None:
	assert t_romaji.has_japanese_kana(text) is expected


def test_is_japanese_distinguishes_chinese_from_kanji_in_japanese_song() -> None:
	assert t_romaji.is_japanese("永遠の夜") is True
	assert t_romaji.is_japanese("永遠の夜", entire_lyrics_has_kana=False) is True
	assert t_romaji.is_japanese("永遠") is False
	assert t_romaji.is_japanese("永遠", entire_lyrics_has_kana=True) is True
	assert t_romaji.is_japanese("你好世界", entire_lyrics_has_kana=False) is False
	assert t_romaji.is_japanese("Hello world", entire_lyrics_has_kana=True) is False


@pytest.mark.parametrize(("kana", "expected"), [
	("カタカナ", "katakana"),
	("ひらがな", "hiragana"),
	("シチツフジヂヅヲ", "shichitsufujijizuo"),
	("キャシャチャジャビョ", "kyashachajabyo"),
	("ウィヴァファティディトゥドゥツァイェスィ", "wivafatiditudutsayesi"),
	("ガッコウ", "gakkou"),
	("マッチ", "matchi"),
	("キャッチ", "kyatchi"),
	("ラーメン", "raamen"),
	("アーー", "aaa"),
	("カンオケ", "kan'oke"),
	("ボンヨウ", "bon'you"),
	("レンアイ", "ren'ai"),
	("シンヤ", "shin'ya"),
	("ｱﾉｫ", "anoo"),
	("ｶﾞｷﾞｸﾞ", "gagigu"),
	("ﾊﾟﾋﾟﾌﾟ", "papipu"),
	("ﾁｮ", "cho"),
])
def test_katakana_to_hepburn(kana: str, expected: str) -> None:
	assert t_romaji.katakana_to_hepburn(kana) == expected


@pytest.mark.parametrize(("text", "expected"), [
	("一人", "hitori"),
	("二人", "futari"),
	("一人と二人", "hitori to futari"),
	("今日", "kyou"),
	("明日", "ashita"),
	("昨日", "kinou"),
	("今日と明日と昨日", "kyou to ashita to kinou"),
])
def test_irregular_compounds(text: str, expected: str) -> None:
	assert t_romaji.romanize_japanese(text) == expected


def test_particle_reading_overrides() -> None:
	assert t_romaji.romanize_japanese("私は学校へ本を読む") == "watashi wa gakkou e hon o yomu"


def test_no_space_morphological_rules() -> None:
	assert t_romaji.romanize_japanese("待った") == "matta"
	assert t_romaji.romanize_japanese("綺麗な花") == "kirei na hana"
	assert t_romaji.romanize_japanese("私たちは走っている") == "watashitachi wa hashitte iru"
	assert t_romaji.romanize_japanese("新時代はこの未来だ") == "shin jidai wa kono mirai da"


@pytest.mark.parametrize(("text", "expected"), [
	# Copula is its own word
	("君が好きだから", "kimi ga suki da kara"),
	("綺麗だった", "kirei datta"),
	("そうでしょう", "sou deshou"),
	# Te-forms and conditionals join the verb
	("もっと書いて", "motto kaite"),
	("読んで", "yonde"),
	("行けば", "ikeba"),
	("負けないで", "makenaide"),
	# Helper verbs after a te-form stay apart; chau joins
	("食べてしまった", "tabete shimatta"),
	("見てほしい", "mite hoshii"),
	("抱きしめてくれた", "dakishimete kureta"),
	("食べちゃう", "tabechau"),
	# Dependent nouns stay apart, explanatory n joins
	("君のことが好きなのは", "kimi no koto ga suki na no wa"),
	("行くんだ", "ikun da"),
	# Adverbs ending in ni
	("既についに", "sude ni tsui ni"),
	# Inflections join
	("止まらない", "tomaranai"),
	("知らんけど", "shiran kedo"),
])
def test_lyric_site_word_spacing(text: str, expected: str) -> None:
	assert t_romaji.romanize_japanese(text) == expected


def test_prolonged_sound_and_small_vowel_kana_after_hiragana() -> None:
	assert t_romaji.romanize_japanese("いっせーのーせで") == "issee noo se de"
	assert t_romaji.romanize_japanese("うっせぇうっせぇうっせぇわ") == "usseeusseeusseewa"
	assert t_romaji.romanize_japanese("クソだりぃな") == "kuso dariina"


@pytest.mark.parametrize(("text", "expected"), [
	("本当に?", "hontou ni?"),
	("行くぞ!", "iku zo!"),
	("さぁ one, two, three", "saa one, two, three"),
	("ああ.そうだ", "aa. sou da"),
	("前途洋々だし...", "zento youyou da shi..."),
	("本当に？", "hontou ni?"),
	("行くぞ！", "iku zo!"),
	("ありがとう、さよなら。", "arigatou, sayonara."),
	("こんなわたしじゃ……", "konna watashi ja..."),
	("100%は分からない", "100% wa wakaranai"),
	("(Question 大胆に演じて)", "(Question daitan ni enjite)"),
	("[Chorus] 歌おう", "[Chorus] utaou"),
	("{Echo} 響く", "{Echo} hibiku"),
	("「さよならだ」", "\"sayonara da\""),
	("『夢の中』", "\"yume no naka\""),
	("（クラクラ）", "(kurakura)"),
	("等身大の「私」で", "toushindai no \"watashi\" de"),
	("挑むよ「Who am I?」に", "idomu yo \"Who am I?\" ni"),
	("「もっと書いて」「もっと歌って」", "\"motto kaite\" \"motto utatte\""),
	("ロック・ン・ロール", "rokku n rooru"),
	("(ムリムリ！)ようこそ「ここ」へ…", "(muri muri!) you koso \"koko\" e..."),
	("こんなドキドキ今しかっ(ムリムリ！)", "konna dokidoki ima shika (muri muri!)"),
	("ヤバ まさか赤点(red point)！？", "yaba masaka akaten (red point)!?"),
	("トラップ＆ヘイト", "torappu & heito"),
])
def test_punctuation_brackets_and_middle_dot_spacing(text: str, expected: str) -> None:
	assert t_romaji.romanize_japanese(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
	("それは自供か？ \"口ばっか\"か？", "sore wa jikyou ka? \"guchi bakka\" ka?"),
	("\"暇で空っぽ\"なだけだろ", "\"hima de karappo\" na dake daro"),
	("Please don't say \"You are lazy\"", "Please don't say \"You are lazy\""),
	("時が引き裂く mm, yeah-yeah-yeah", "toki ga hikisaku mm, yeah-yeah-yeah"),
	("(Tu-tu-tu-ru, tu-tu) 超 cute", "(Tu-tu-tu-ru, tu-tu) chou cute"),
	("3.14と4:00と1,000円", "3.14 to 4:00 to 1,000en"),
])
def test_quotes_hyphens_and_numeric_punctuation(text: str, expected: str) -> None:
	assert t_romaji.romanize_japanese(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
	("I'm ここにいるよ", "I'm koko ni iru yo"),
	("愛 don't KNOW 革命?", "ai don't KNOW kakumei?"),
	("Don't stop 止まらない", "Don't stop tomaranai"),
	("won't let go 離さない", "won't let go hanasanai"),
	("跳ね返ったアマチュアにどうぞ it's real", "hanekaetta amachua ni douzo it's real"),
	("'cause 君が好きだから", "'cause kimi ga suki da kara"),
	("Don't stop beating 'em up 進め", "Don't stop beating 'em up susume"),
	("I don't stop beatin', 響け", "I don't stop beatin', hibike"),
	("rock'n'roll が鳴り響く", "rock'n'roll ga narihibiku"),
	("I’m don’t ’cause 君と", "I’m don’t ’cause kimi to"),
])
def test_english_contractions_in_mixed_lines(text: str, expected: str) -> None:
	assert t_romaji.romanize_japanese(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
	("全部", "zenbu"),
	("先輩", "senpai"),
	("半端なく", "hanpa naku"),
	("蛍光ランプ", "keikou ranpu"),
	("頑張った", "ganbatta"),
	("rainbow の空", "rainbow no sora"),
	("unbelievable な世界", "unbelievable na sekai"),
	("input するだけ", "input suru dake"),
	("rainbow unbelievable input 全部 先輩", "rainbow unbelievable input zenbu senpai"),
	("unbroken pinpoint 完璧", "unbroken pinpoint kanpeki"),
])
def test_n_before_b_and_p_stays_n_and_english_is_untouched(text: str, expected: str) -> None:
	assert t_romaji.romanize_japanese(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
	("ＮＧ ワード", "NG waado"),
	("Ａ ランク", "A ranku"),
	("１ 番目", "1 banme"),
	("ＮＧ・Ａ・１ テスト", "NG A 1 tesuto"),
	("Ｉｎｐｕｔ 全部", "Input zenbu"),
	("ｱ、ｱﾉｫ…最近ここで見た", "a, anoo... saikin koko de mita"),
	("ﾁｮ、ちょっとまって", "cho, chotto matte"),
])
def test_fullwidth_alnum_and_halfwidth_katakana(text: str, expected: str) -> None:
	assert t_romaji.romanize_japanese(text) == expected


def test_empty_and_whitespace_return_none() -> None:
	assert t_romaji.romanize_japanese("") is None
	assert t_romaji.romanize_japanese("   \t\n  ") is None


def test_kana_only_fallback_when_janome_missing(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_romaji, "_TOKENIZER", None)
	monkeypatch.setattr(t_romaji, "_TOKENIZER_INIT_DONE", True)

	assert t_romaji.romanize_japanese("ありがとう") == "arigatou"
	assert t_romaji.romanize_japanese("せんぱい ぜんぶ") == "senpai zenbu"
	assert t_romaji.romanize_japanese("rainbow unbelievable input せんぱい") == "rainbow unbelievable input senpai"
	assert t_romaji.romanize_japanese("ＮＧ ｱﾉｫ") == "NG anoo"
	assert t_romaji.romanize_japanese("世界") is None
	# Lines with kanji are skipped rather than half converted
	assert t_romaji.romanize_japanese("二人だけの空") is None
	assert t_romaji.reading_plain_lyrics("二人だけの空\nありがとう", "romaji") == "二人だけの空\nありがとう\narigatou"


def test_romanize_plain_lyrics_interleaves_japanese_and_skips_other_languages() -> None:
	jp_lyrics = "二人だけの空\n永遠\nDon't stop me now"
	result = t_romaji.reading_plain_lyrics(jp_lyrics, "romaji")
	assert result == "二人だけの空\nfutari dake no sora\n永遠\neien\nDon't stop me now"

	english = "Hello from the other side\nI must have called a thousand times"
	assert t_romaji.reading_plain_lyrics(english, "romaji") == english

	chinese = "夜空中最亮的星\n能否听清"
	assert t_romaji.reading_plain_lyrics(chinese, "romaji") == chinese

	already_romaji = "Itsuka bokura no ue wo\nSuresure ni toorisugite"
	assert t_romaji.reading_plain_lyrics(already_romaji, "romaji") == already_romaji


def test_romanize_lrc_lines_appends_subline_and_preserves_word_offsets() -> None:
	words = [StubWord(1.0, 1.5, 0, 2), StubWord(1.5, 2.0, 2, 5)]
	lines: list[Any] = [
		StubLrcLine(1.0, "二人だけの空", words),
		StubLrcLine(3.0, "永遠", []),
		StubLrcLine(5.0, "Don't stop the music", []),
		StubLrcLine(7.0, "今日の世界\nToday's world", []),
		StubLrcLine(9.0, "明日へ\nashita e", []),
	]

	out = t_romaji.reading_lrc_lines(lines, "romaji")

	assert out[0].text == "二人だけの空\nfutari dake no sora"
	assert out[0].words == words
	assert out[0].text[out[0].words[0].first:out[0].words[0].last] == "二人"
	assert out[1].text == "永遠\neien"
	assert out[2].text == "Don't stop the music"
	assert out[3].text == "今日の世界\nkyou no sekai\nToday's world"
	# Already has matching romaji sub-line -> not duplicated
	assert out[4].text == "明日へ\nashita e"


@pytest.mark.parametrize("lines", [
	[StubLrcLine(1.0, "Now he's thinkin' 'bout me", []), StubLrcLine(3.0, "Every night, oh", [])],
	[StubLrcLine(1.0, "Katarenai nemurenai toroimerai", []), StubLrcLine(3.0, "Anata no miteru shoutai", [])],
	[StubLrcLine(1.0, "夜空中最亮的星", []), StubLrcLine(3.0, "能否听清", [])],
	[],
])
def test_romanize_lrc_lines_leaves_non_japanese_and_empty_untouched(lines: list[Any]) -> None:
	assert t_romaji.reading_lrc_lines(lines, "romaji") == lines


def test_integration_with_parse_lrc_lines_preserves_enhanced_word_stamps(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	try:
		variants = importlib.import_module("tauon.t_modules.t_lyric_variants")
	except ModuleNotFoundError:
		stub_tagscan = ModuleType("tauon.t_modules.t_tagscan")
		stub_tagscan.lyrics_are_synced = lambda _text: True  # type: ignore[attr-defined]
		monkeypatch.setitem(sys.modules, "tauon.t_modules.t_tagscan", stub_tagscan)
		monkeypatch.delitem(sys.modules, "tauon.t_modules.t_lyric_variants", raising=False)
		variants = importlib.import_module("tauon.t_modules.t_lyric_variants")

	raw_lrc = [
		"[ti:Sample]",
		"[00:01.00]<00:01.00>二人<00:01.50>だけの<00:02.00>空",
		"[00:04.00]I'm rainbow 全部",
		"[00:04.00]I'm a rainbow, all of it",
	]
	parsed = variants.parse_lrc_lines(raw_lrc)
	romanized = t_romaji.reading_lrc_lines(parsed, "romaji")

	assert len(romanized) == 2
	assert romanized[0].text == "二人だけの空\nfutari dake no sora"
	assert [romanized[0].text[w.first:w.last] for w in romanized[0].words] == ["二人", "だけの", "空"]
	assert romanized[1].text == "I'm rainbow 全部\nI'm rainbow zenbu\nI'm a rainbow, all of it"


def test_romanize_plain_entries_groups_romaji_per_line() -> None:
	text = "二人だけの空\n\nDon't stop"
	entries = t_romaji.reading_plain_entries(text, "romaji")
	assert entries == ("二人だけの空\nfutari dake no sora", "", "Don't stop")
	assert t_romaji.reading_plain_entries("Just English\nLyrics", "romaji") == ("Just English", "Lyrics")


def test_lrclib_falls_back_to_romanized_japanese_title(monkeypatch: pytest.MonkeyPatch) -> None:
	from http import HTTPStatus  # noqa: PLC0415
	from tauon.t_modules import t_lyrics  # noqa: PLC0415

	calls: list[tuple[str, dict[str, str]]] = []
	hit = {
		"trackName": "Yoru ni Kakeru", "artistName": "YOASOBI", "instrumental": False,
		"plainLyrics": "夜に駆ける", "syncedLyrics": "[00:01.00]夜に駆ける",
	}

	class FakeResponse:
		def __init__(self, status_code: int, payload: object) -> None:
			self.status_code = status_code
			self._payload = payload

		def json(self) -> object:
			return self._payload

	def fake_get(url: str, headers: dict[str, str], params: dict[str, str], timeout: int) -> FakeResponse:
		assert headers["User-Agent"] == "Tauon/Test"
		calls.append((url, dict(params)))
		if url.endswith("/api/search") and params["track_name"] == "yoru ni kakeru":
			assert timeout == 10
			return FakeResponse(HTTPStatus.OK, [hit])
		return FakeResponse(HTTPStatus.NOT_FOUND, {})  # Exact lookup and word-sync search miss

	monkeypatch.setattr(t_lyrics.requests, "get", fake_get)
	plain, synced = t_lyrics.lrclib("YOASOBI", "夜に駆ける", user_agent="Tauon/Test")
	assert plain == "夜に駆ける"
	assert synced == "[00:01.00]夜に駆ける"
	assert calls[0] == ("https://lrclib.net/api/get", {"track_name": "夜に駆ける", "artist_name": "YOASOBI"})
	assert calls[1] == ("https://lrclib.net/api/search", {"track_name": "yoru ni kakeru"})


def test_kana_reading_replaces_only_words_with_kanji() -> None:
	assert t_romaji.kana_reading("二人だけの空") == "ふたりだけのそら"
	assert t_romaji.kana_reading("君の名前を呼んだ") == "きみのなまえをよんだ"
	# Kana, katakana and English stay as written, particles keep their spelling
	assert t_romaji.kana_reading("私はロックが好き yeah") == "わたしはロックがすき yeah"
	assert t_romaji.kana_reading("ありがとう") is None


@pytest.mark.parametrize(("text", "expected"), [
	("二人だけの空", ((0, 2, "ふたり"), (5, 6, "そら"))),
	# Okurigana stays outside the reading
	("走っている", ((0, 1, "はし"),)),
	("夜空を見上げた", ((0, 2, "よぞら"), (3, 5, "みあ"))),
	# So does an honorific o-
	("お母さん", ((1, 2, "かあ"),)),
	("ありがとう", ()),
])
def test_furigana_spans_cover_kanji_only(text: str, expected: tuple) -> None:
	assert t_romaji.furigana(text) == expected


def test_plain_furigana_offsets_span_the_whole_block() -> None:
	text = "Hello\n空と海\nさよなら"
	spans = t_romaji.plain_furigana(text)
	assert [text[start:end] for start, end, _reading in spans] == ["空", "海"]
	assert [reading for _start, _end, reading in spans] == ["そら", "うみ"]
	assert t_romaji.plain_furigana("No Japanese here") == ()


def test_reading_modes_for_plain_and_synced_lyrics() -> None:
	text = "二人だけの空\nDon't stop"
	assert t_romaji.reading_plain_lyrics(text, "kana") == "二人だけの空\nふたりだけのそら\nDon't stop"
	assert t_romaji.reading_plain_lyrics(text, "furigana") == text
	assert t_romaji.reading_plain_lyrics(text, "original") == text

	lines: list[Any] = [StubLrcLine(1.0, "夜空を見上げた", []), StubLrcLine(2.0, "Hello", [])]
	assert t_romaji.reading_lrc_lines(lines, "kana")[0].text == "夜空を見上げた\nよぞらをみあげた"
	assert t_romaji.reading_lrc_lines(lines, "furigana") == lines
	assert t_romaji.lrc_furigana(lines) == [((0, 2, "よぞら"), (3, 5, "みあ")), ()]


def test_load_tokenizer_async_runs_once_and_reports_back(monkeypatch: pytest.MonkeyPatch) -> None:
	import threading  # noqa: PLC0415

	monkeypatch.setattr(t_romaji, "_TOKENIZER_INIT_DONE", False)
	monkeypatch.setattr(t_romaji, "_LOAD_STARTED", False)
	loaded = threading.Event()
	calls: list[int] = []

	def fake_get_tokenizer() -> None:
		calls.append(1)
		t_romaji._TOKENIZER_INIT_DONE = True

	monkeypatch.setattr(t_romaji, "_get_tokenizer", fake_get_tokenizer)
	t_romaji.load_tokenizer_async(loaded.set)
	t_romaji.load_tokenizer_async(loaded.set)
	assert loaded.wait(5)
	assert calls == [1]
	assert t_romaji.tokenizer_loaded()
