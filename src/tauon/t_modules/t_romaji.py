"""Romaji conversion for Japanese lyrics.

Uses Janome (IPADIC) for kanji readings, particle overrides, and word spacing,
then converts kana to Hepburn romaji in the style lyric sites use: "ou" for long
vowels, n before b/p (senpai), the copula as its own word (kirei na), te-forms
joined (kaite), Latin punctuation, and other text kept as written. Janome is
optional: without it, only lines written entirely in kana get romaji.
"""
from __future__ import annotations

import logging
import re
import threading
import unicodedata
from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
	from tauon.t_modules.t_lyric_variants import LrcLine

_TOKENIZER_LOCK = threading.Lock()
_TOKENIZER: Any = None
_TOKENIZER_INIT_DONE = False

_MULTI_SPACE_RE = re.compile(r"\s+")
# Full-width Latin letters/digits and half-width Katakana runs (normalized via NFKC)
_NORM_RUN_RE = re.compile(r"[\uff10-\uff19\uff21-\uff3a\uff41-\uff5a\uff65-\uff9f]+")
# Contiguous Hiragana/Katakana/prolonged-sound runs; text outside them is kept as written
_KANA_RUN_RE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30fc]+")

# Digraph Katakana -> Hepburn romaji (checked before single-char table)
_KATA_DIGRAPHS: dict[str, str] = {
	"キャ": "kya", "キュ": "kyu", "キョ": "kyo",
	"シャ": "sha", "シュ": "shu", "シェ": "she", "ショ": "sho",
	"チャ": "cha", "チュ": "chu", "チェ": "che", "チョ": "cho",
	"ニャ": "nya", "ニュ": "nyu", "ニョ": "nyo",
	"ヒャ": "hya", "ヒュ": "hyu", "ヒョ": "hyo",
	"ミャ": "mya", "ミュ": "myu", "ミョ": "myo",
	"リャ": "rya", "リュ": "ryu", "リョ": "ryo",
	"ギャ": "gya", "ギュ": "gyu", "ギョ": "gyo",
	"ジャ": "ja", "ジュ": "ju", "ジェ": "je", "ジョ": "jo",
	"ヂャ": "ja", "ヂュ": "ju", "ヂョ": "jo",
	"ビャ": "bya", "ビュ": "byu", "ビョ": "byo",
	"ピャ": "pya", "ピュ": "pyu", "ピョ": "pyo",
	# Extended katakana combinations
	"ウィ": "wi", "ウェ": "we", "ウォ": "wo",
	"ヴァ": "va", "ヴィ": "vi", "ヴェ": "ve", "ヴォ": "vo", "ヴュ": "vyu",
	"ファ": "fa", "フィ": "fi", "フェ": "fe", "フォ": "fo", "フュ": "fyu",
	"ティ": "ti", "トゥ": "tu", "テュ": "tyu",
	"ディ": "di", "ドゥ": "du", "デュ": "dyu",
	"ツァ": "tsa", "ツィ": "tsi", "ツェ": "tse", "ツォ": "tso",
	"イェ": "ye",
	"クァ": "kwa", "クィ": "kwi", "クェ": "kwe", "クォ": "kwo",
	"グァ": "gwa",
	"スィ": "si", "ズィ": "zi",
}

# Single Katakana -> Hepburn romaji
_KATA_SINGLE: dict[str, str] = {
	"ア": "a", "イ": "i", "ウ": "u", "エ": "e", "オ": "o",
	"カ": "ka", "キ": "ki", "ク": "ku", "ケ": "ke", "コ": "ko",
	"サ": "sa", "シ": "shi", "ス": "su", "セ": "se", "ソ": "so",
	"タ": "ta", "チ": "chi", "ツ": "tsu", "テ": "te", "ト": "to",
	"ナ": "na", "ニ": "ni", "ヌ": "nu", "ネ": "ne", "ノ": "no",
	"ハ": "ha", "ヒ": "hi", "フ": "fu", "ヘ": "he", "ホ": "ho",
	"マ": "ma", "ミ": "mi", "ム": "mu", "メ": "me", "モ": "mo",
	"ヤ": "ya", "ユ": "yu", "ヨ": "yo",
	"ラ": "ra", "リ": "ri", "ル": "ru", "レ": "re", "ロ": "ro",
	"ワ": "wa", "ヰ": "i", "ヱ": "e", "ヲ": "o", "ン": "n",
	"ガ": "ga", "ギ": "gi", "グ": "gu", "ゲ": "ge", "ゴ": "go",
	"ザ": "za", "ジ": "ji", "ズ": "zu", "ゼ": "ze", "ゾ": "zo",
	"ダ": "da", "ヂ": "ji", "ヅ": "zu", "デ": "de", "ド": "do",
	"バ": "ba", "ビ": "bi", "ブ": "bu", "ベ": "be", "ボ": "bo",
	"パ": "pa", "ピ": "pi", "プ": "pu", "ペ": "pe", "ポ": "po",
	"ヴ": "vu",
	"ァ": "a", "ィ": "i", "ゥ": "u", "ェ": "e", "ォ": "o",
	"ャ": "ya", "ュ": "yu", "ョ": "yo", "ヮ": "wa",
	"ヵ": "ka", "ヶ": "ke",
}

_VOWELS = frozenset("aeiou")
# Copula stays its own word: "kirei na", "mirai da", "sou deshou"
_COPULA_BASES = frozenset(("だ", "です"))
# Conjunctive particles that join the verb or adjective before them: "kaite", "yonde", "ikeba"
_JOINED_CONJUNCTIVES = frozenset(("て", "で", "ば", "ちゃ", "じゃ", "たり", "だり"))
_INFLECTING_POS = frozenset(("動詞", "形容詞", "助動詞"))
# Japanese punctuation as written in Latin lyrics
_LATIN_PUNCT = str.maketrans({
	"、": ",", "。": ".", "，": ",", "．": ".", "！": "!", "？": "?", "：": ":", "；": ";",
	"「": "\"", "」": "\"", "『": "\"", "』": "\"", "（": "(", "）": ")", "【": "[", "】": "]",
	"《": "\"", "》": "\"", "〈": "\"", "〉": "\"", "～": "~", "〜": "~", "‥": "..",
	"・": " ", "＆": "&", "％": "%", "＋": "+", "＝": "=",
})
_ELLIPSIS_RE = re.compile(r"…+")
_PARTICLE_MAP = {"は": "ワ", "へ": "エ", "を": "オ"}
_SINGLE_IRREGULARS = {
	"一人": "ヒトリ",
	"二人": "フタリ",
	"今日": "キョウ",
	"明日": "アシタ",
	"昨日": "キノウ",
}
_OPENING_BRACKETS = frozenset("([{「『（【《〈“‘")
_CLOSING_PUNCT = frozenset("?!,.;:)]}」』）】》〉”’、。！？…・%～〜")
_APOSTROPHES = frozenset("'’")
_INFIX_JOINERS = frozenset("-/")
_SPACED_SYMBOLS = frozenset("&＆+＋=")
_NUMERIC_JOINERS = frozenset(".,:")
_ATTACH_PRECEDING_KANA = frozenset("ーぁぃぅぇぉゃゅょァィゥェォャュョ")


def _get_tokenizer() -> Any:
	"""Lazily initialize the Janome IPADIC tokenizer."""
	global _TOKENIZER, _TOKENIZER_INIT_DONE
	if _TOKENIZER_INIT_DONE:
		return _TOKENIZER
	with _TOKENIZER_LOCK:
		if _TOKENIZER_INIT_DONE:
			return _TOKENIZER
		try:
			from janome.tokenizer import Tokenizer  # noqa: PLC0415
			_TOKENIZER = Tokenizer()
		except ImportError:
			logging.debug("janome not installed; romaji will convert kana only")
			_TOKENIZER = None
		except Exception:
			logging.exception("Failed to initialize Janome tokenizer")
			_TOKENIZER = None
		_TOKENIZER_INIT_DONE = True
		return _TOKENIZER


def _is_ascii_alnum(ch: str) -> bool:
	return ch.isascii() and ch.isalnum()


def _is_kana_char(ch: str) -> bool:
	return "\u3041" <= ch <= "\u3096" or "\u30a1" <= ch <= "\u30fa" or ch == "\u30fc"


def _normalize_input(text: str) -> str:
	"""Normalize full-width ASCII and half-width katakana, keeping Japanese punctuation intact."""
	return _NORM_RUN_RE.sub(lambda match: unicodedata.normalize("NFKC", match.group(0)), text)


def has_japanese_kana(text: str) -> bool:
	"""Return True if text contains hiragana or katakana (full- or half-width)."""
	return any(
		"\u3041" <= ch <= "\u3096"
		or "\u30a1" <= ch <= "\u30fa"
		or "\uff66" <= ch <= "\uff9d"
		for ch in text
	)


def _has_kanji(text: str) -> bool:
	return any(
		"\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf" or "\uf900" <= ch <= "\ufaff"
		for ch in text
	)


def is_japanese(text: str, entire_lyrics_has_kana: bool = False) -> bool:
	"""Detect whether a lyric line is Japanese.

	Kanji-only lines count as Japanese only when the rest of the lyrics contain kana.
	"""
	if has_japanese_kana(text):
		return True
	return entire_lyrics_has_kana and _has_kanji(text)


def _hiragana_to_katakana(text: str) -> str:
	out: list[str] = []
	for ch in text:
		code = ord(ch)
		if 0x3041 <= code <= 0x3096:
			out.append(chr(code + 0x60))
		else:
			out.append(ch)
	return "".join(out)


def katakana_to_hepburn(text: str) -> str:
	"""Transliterate Katakana (and any remaining Hiragana) to lowercase Hepburn romaji."""
	kata = _hiragana_to_katakana(_normalize_input(text))
	out: list[str] = []
	n = len(kata)
	i = 0

	while i < n:
		ch = kata[i]

		# Sokuon (ッ): geminate the following consonant
		if ch == "ッ":
			if i + 1 < n:
				nxt = _KATA_DIGRAPHS.get(kata[i + 1:i + 3]) or _KATA_SINGLE.get(kata[i + 1], "")
				if nxt and nxt[0].isalpha() and nxt[0] not in _VOWELS:
					out.append("t" if nxt.startswith("ch") else nxt[0])
			i += 1
			continue

		# Long vowel mark (ー): repeat the preceding vowel
		if ch == "ー":
			if out:
				prev = out[-1]
				if prev and prev[-1] in _VOWELS:
					out.append(prev[-1])
			i += 1
			continue

		# Digraph match
		if i + 1 < n:
			di = _KATA_DIGRAPHS.get(kata[i:i + 2])
			if di is not None:
				out.append(di)
				i += 2
				continue

		# Syllabic ん/ン before vowel or y -> n' to avoid ambiguity
		if ch == "ン":
			nxt_rom = ""
			if i + 1 < n:
				nxt_rom = _KATA_DIGRAPHS.get(kata[i + 1:i + 3]) or _KATA_SINGLE.get(kata[i + 1], "")
			out.append("n'" if nxt_rom and (nxt_rom[0] in _VOWELS or nxt_rom[0] == "y") else "n")
			i += 1
			continue

		single = _KATA_SINGLE.get(ch)
		if single is not None:
			out.append(single)
		else:
			out.append(ch)
		i += 1

	return "".join(out)


def _transliterate(text: str) -> str:
	"""Convert kana runs to romaji and Japanese punctuation to Latin, keeping other text as written."""
	latin = _KANA_RUN_RE.sub(lambda match: katakana_to_hepburn(match.group(0)), text)
	latin = _ELLIPSIS_RE.sub("...", latin).translate(_LATIN_PUNCT)
	return _MULTI_SPACE_RE.sub(" ", latin).strip()


def _attaches(pos_parts: list[str], base_form: str, surface: str, prev: tuple[str, str] | None) -> bool:
	"""Whether a token joins the word before it, as lyric romaji is usually spaced.

	prev is the (pos1, surface) of the previous token, if any.
	"""
	pos1 = pos_parts[0] if pos_parts else ""
	pos2 = pos_parts[1] if len(pos_parts) > 1 else ""
	prev_pos1, prev_surface = prev or ("", "")
	if pos1 == "記号":
		return True
	if pos1 == "助動詞":
		# Inflections join (matta, tomaranai, utaou); the copula doesn't (mirai da)
		return base_form not in _COPULA_BASES
	if pos1 == "助詞":
		return pos2 == "接続助詞" and surface in _JOINED_CONJUNCTIVES and prev_pos1 in _INFLECTING_POS
	if pos2 == "接尾":
		return True
	if pos2 == "非自立":
		if pos1 == "名詞":
			# Explanatory ん joins (ikun da); koto, mono, no stay apart
			return surface == "ん"
		# Helper verbs after a te-form stay apart (hashitte iru); chau joins (tabechau)
		return not (prev_pos1 == "助詞" and prev_surface in _JOINED_CONJUNCTIVES)
	return False


def _join_readings(readings: list[tuple[str, bool, bool]]) -> str:
	"""Join token readings with spacing and punctuation rules."""
	kata_parts: list[str] = []
	num_readings = len(readings)
	prev_suppresses_next_space = False
	prev_was_closing_punct_or_quote = False
	in_double_quote = False

	for idx, (kata, attaches, had_space_before) in enumerate(readings):
		prev_kata = readings[idx - 1][0] if idx > 0 else ""
		nxt_kata = readings[idx + 1][0] if idx + 1 < num_readings else ""
		nxt_had_space = readings[idx + 1][2] if idx + 1 < num_readings else True

		starts_open_dquote = False
		starts_close_dquote = False
		ends_open_dquote = False
		ends_close_dquote = False
		for pos_ch, ch in enumerate(kata):
			if ch == "\"":
				if not in_double_quote:
					is_opening = not (
						pos_ch == 0
						and not had_space_before
						and idx > 0
						and (idx + 1 == num_readings or nxt_had_space)
					)
				else:
					is_opening = False
				in_double_quote = is_opening
				if pos_ch == 0:
					if is_opening:
						starts_open_dquote = True
					else:
						starts_close_dquote = True
				if pos_ch == len(kata) - 1:
					if is_opening:
						ends_open_dquote = True
					else:
						ends_close_dquote = True

		prev_ends_ascii_alnum = bool(prev_kata) and _is_ascii_alnum(prev_kata[-1])
		nxt_starts_ascii_alnum = bool(nxt_kata) and _is_ascii_alnum(nxt_kata[0])

		is_medial_apos = (
			kata in _APOSTROPHES
			and not had_space_before
			and prev_ends_ascii_alnum
			and not nxt_had_space
			and nxt_starts_ascii_alnum
		)
		is_leading_apos = (
			kata in _APOSTROPHES
			and not is_medial_apos
			and not nxt_had_space
			and nxt_starts_ascii_alnum
			and (idx == 0 or had_space_before or not prev_ends_ascii_alnum)
		)
		is_trailing_apos = (
			kata[0] in _APOSTROPHES
			and not is_medial_apos
			and not had_space_before
			and prev_ends_ascii_alnum
		)

		is_attached_infix = (
			kata in _INFIX_JOINERS
			and not had_space_before
			and idx > 0
			and not nxt_had_space
			and bool(nxt_kata)
		)
		is_numeric_joiner = (
			kata in _NUMERIC_JOINERS
			and not had_space_before
			and bool(prev_kata)
			and prev_kata[-1].isdigit()
			and not nxt_had_space
			and bool(nxt_kata)
			and nxt_kata[0].isdigit()
		)

		starts_open = kata[0] in _OPENING_BRACKETS or starts_open_dquote or is_leading_apos
		starts_close = (
			(kata[0] in _CLOSING_PUNCT and not is_leading_apos)
			or starts_close_dquote
			or is_trailing_apos
		)
		is_spaced_symbol = kata in _SPACED_SYMBOLS
		attaches_to_prev_kana = (
			not had_space_before
			and bool(prev_kata)
			and _is_kana_char(prev_kata[-1])
			and kata[0] in _ATTACH_PRECEDING_KANA
		)
		prev_ends_sokuon = (
			not had_space_before
			and prev_kata.endswith(("ッ", "っ"))
			and _is_kana_char(kata[0])
		)
		prev_ends_ascii_alpha = bool(prev_kata) and prev_kata[-1].isascii() and prev_kata[-1].isalpha()
		is_japanese_pos_attach = (
			not had_space_before
			and attaches
			and not starts_open
			and not is_spaced_symbol
			and not prev_was_closing_punct_or_quote
			and not (prev_ends_ascii_alpha and _is_kana_char(kata[0]))
		)

		no_space = (
			idx == 0
			or prev_suppresses_next_space
			or prev_ends_sokuon
			or starts_close
			or is_medial_apos
			or is_attached_infix
			or is_numeric_joiner
			or attaches_to_prev_kana
			or is_japanese_pos_attach
		)
		if not no_space:
			kata_parts.append(" ")
		kata_parts.append(kata)

		ends_open = kata[-1] in _OPENING_BRACKETS or ends_open_dquote or is_leading_apos
		prev_suppresses_next_space = (
			ends_open
			or kata.endswith("・")
			or is_medial_apos
			or is_attached_infix
			or is_numeric_joiner
		)
		prev_was_closing_punct_or_quote = (
			(kata[-1] in _CLOSING_PUNCT and not kata.endswith("・") and not is_leading_apos)
			or ends_close_dquote
			or is_trailing_apos
		)

	return _MULTI_SPACE_RE.sub(" ", "".join(kata_parts)).strip()


@lru_cache(maxsize=4096)
def romanize_japanese(japanese_text: str) -> str | None:
	"""Convert a Japanese line into Hepburn romaji, keeping non-Japanese text as written."""
	if not japanese_text or not japanese_text.strip():
		return None

	normalized = _normalize_input(japanese_text)
	tokenizer = _get_tokenizer()
	if tokenizer is None:
		# Without Janome only kana can be read; skip lines with kanji rather than half-convert them
		if not has_japanese_kana(normalized) or _has_kanji(normalized):
			return None
		return _transliterate(normalized) or None

	try:
		tokens = list(tokenizer.tokenize(normalized))

		# Resolve readings with compound and particle overrides
		readings: list[tuple[str, bool, bool]] = []
		prev: tuple[str, str] | None = None
		i = 0
		num_tokens = len(tokens)
		pending_space = False
		while i < num_tokens:
			token = tokens[i]
			surface: str = token.surface or ""
			if not surface or surface.isspace():
				if readings:
					pending_space = True
				i += 1
				continue

			had_space_before = pending_space
			pending_space = False
			nxt_surface: str = tokens[i + 1].surface if i + 1 < num_tokens else ""

			if surface in ("一", "二") and nxt_surface == "人":
				readings.append(("ヒトリ" if surface == "一" else "フタリ", False, had_space_before))
				prev = ("名詞", surface + nxt_surface)
				i += 2
				continue
			irregular = _SINGLE_IRREGULARS.get(surface)
			if irregular is not None:
				readings.append((irregular, False, had_space_before))
				prev = ("名詞", surface)
				i += 1
				continue

			pos_parts = (token.part_of_speech or "").split(",")
			pos1 = pos_parts[0]
			raw_reading = getattr(token, "reading", None)
			reading = raw_reading if raw_reading and raw_reading != "*" else None

			if pos1 == "助詞":
				kata = _PARTICLE_MAP.get(surface, reading or surface)
			elif pos1 == "記号":
				kata = surface
			else:
				kata = reading or surface

			if pos1 == "副詞" and len(kata) >= 3 and kata.endswith("ニ") and surface.endswith("に"):
				# Adverbs like 本当に, ついに read as "hontou ni", "tsui ni"
				readings.append((kata[:-1], False, had_space_before))
				readings.append(("ニ", False, False))
			else:
				attaches = _attaches(pos_parts, getattr(token, "base_form", "") or "", surface, prev)
				readings.append((kata, attaches, had_space_before))
			prev = (pos1, surface)
			i += 1

		return _transliterate(_join_readings(readings)) or None
	except Exception:
		logging.exception("Failed to romanize Japanese lyrics line")
		return None


@lru_cache(maxsize=64)
def romanize_plain_entries(text: str) -> tuple[str, ...]:
	"""Return one entry per plain lyric line, with romaji on a second line."""
	if not text:
		return ()
	raw_lines = text.splitlines()
	if not has_japanese_kana(text):
		return tuple(raw_lines)

	out: list[str] = []
	for line in raw_lines:
		if is_japanese(line, entire_lyrics_has_kana=True):
			romaji = romanize_japanese(line)
			if romaji and romaji.lower() != line.strip().lower():
				out.append(f"{line}\n{romaji}")
				continue
		out.append(line)
	return tuple(out)


@lru_cache(maxsize=64)
def romanize_plain_lyrics(text: str) -> str:
	"""Add romaji below each Japanese line in plain-text lyrics."""
	if not text or not has_japanese_kana(text):
		return text
	return "\n".join(romanize_plain_entries(text))


def romanize_lrc_lines(lines: list[LrcLine]) -> list[LrcLine]:
	"""Add romaji below each Japanese line in synced LRC entries.

	Keeps the original text on line 0 so enhanced LRC word offsets stay valid.
	"""
	if not lines or not any(has_japanese_kana(line.text) for line in lines):
		return lines

	result: list[LrcLine] = []
	for line in lines:
		parts = line.text.split("\n")
		primary = parts[0]
		if is_japanese(primary, entire_lyrics_has_kana=True):
			romaji = romanize_japanese(primary)
			existing_sub = {p.strip().lower() for p in parts[1:]}
			if romaji and romaji.lower() != primary.strip().lower() and romaji.lower() not in existing_sub:
				new_text = "\n".join([primary, romaji, *parts[1:]])
				result.append(line._replace(text=new_text))
				continue
		result.append(line)
	return result
