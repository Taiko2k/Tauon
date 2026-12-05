from __future__ import annotations

from types import SimpleNamespace

import pytest
from mutagen.id3 import ID3, SYLT, USLT

from tauon.t_modules.t_lyric_variants import (
	LyricVariant,
	choose_variant,
	id3_lyric_variants,
	merge_variants,
	normalize_lang,
	parse_lrc,
	scan_sidecar_variants,
	sidecar_qualifier,
	structured_lyric_variants,
)
from tauon.t_modules.t_subsonic import SubsonicService

LRC = "[00:01.00]one\n[00:02.00]two\n"
PLAIN = "one\ntwo\nthree"


# normalize_lang

@pytest.mark.parametrize(("code", "expected"), [
	("eng", "en"), ("EN", "en"), ("jpn", "ja"), ("chi", "zh"), ("zho", "zh"),
	("ja-Latn", "ja-latn"), ("ja_JP", "ja-jp"), ("fre", "fr"), ("fra", "fr"), (" en ", "en"),
	("und", ""), ("xxx", ""), ("zxx", ""), ("mul", ""), ("mis", ""), ("unk", ""), ("", ""), (None, ""),
])
def test_normalize_lang(code: str | None, expected: str) -> None:
	assert normalize_lang(code) == expected


# LyricVariant

def test_variant_key_and_label() -> None:
	assert LyricVariant(True, "x").key == ""
	assert LyricVariant(True, "x").label == ""
	assert LyricVariant(True, "x", "en").key == "en"
	assert LyricVariant(True, "x", "en").label == "EN"
	v = LyricVariant(True, "x", "ja", "romaji")
	assert v.key == "ja.romaji"
	assert v.label == "JA·romaji"
	assert LyricVariant(True, "x", "", "karaoke").key == "karaoke"
	assert LyricVariant(True, "x", "", "karaoke").label == "Karaoke"
	assert LyricVariant(True, "x", "ja", "longertagname").label == "JA·longer"


# sidecar_qualifier

@pytest.mark.parametrize(("name", "expected"), [
	("Song.lrc", ("", "", ".lrc")),
	("Song.txt", ("", "", ".txt")),
	("Song.LRC", ("", "", ".lrc")),
	("Song.en.lrc", ("en", "", ".lrc")),
	("Song.jpn.lrc", ("ja", "", ".lrc")),
	("Song.en.forced.lrc", ("en", "", ".lrc")),
	("Song.forced.en.lrc", ("en", "", ".lrc")),
	("Song.ja.romaji.txt", ("ja", "romaji", ".txt")),
	("Song.default.lrc", ("", "", ".lrc")),
	("Song.sdh.lrc", ("", "", ".lrc")),
])
def test_sidecar_qualifier_accepts(name: str, expected: tuple[str, str, str]) -> None:
	assert sidecar_qualifier("Song", name) == expected


@pytest.mark.parametrize("name", [
	"Song (live).lrc", "Song.mp3", "Song.en.srt", "Other.lrc", "Songs.lrc", "Song.lrc.bak",
])
def test_sidecar_qualifier_rejects(name: str) -> None:
	assert sidecar_qualifier("Song", name) is None


# scan_sidecar_variants

def _read(path):
	return path.read_text(encoding="utf-8")


def _touch(folder, name, text="x"):
	(folder / name).write_text(text, encoding="utf-8")


def test_scan_finds_languages(tmp_path) -> None:
	_touch(tmp_path, "Song.mp3")
	_touch(tmp_path, "Song.lrc", LRC)
	_touch(tmp_path, "Song.en.lrc", "[00:01.00]hello\n")
	_touch(tmp_path, "Song.jpn.lrc", "[00:01.00]konnichiwa\n")
	found = scan_sidecar_variants(str(tmp_path), "Song.mp3", _read)
	assert sorted(v.lang for v in found) == ["", "en", "ja"]
	assert all(v.synced and v.source == "file" for v in found)


def test_scan_skips_other_track_sidecar(tmp_path) -> None:
	_touch(tmp_path, "Song.mp3")
	_touch(tmp_path, "Song.remix.flac")
	_touch(tmp_path, "Song.remix.lrc", LRC)
	_touch(tmp_path, "Song.lrc", LRC)
	found = scan_sidecar_variants(str(tmp_path), "Song.mp3", _read)
	assert len(found) == 1
	assert found[0].lang == "" and found[0].tag == ""


def test_scan_same_stem_other_format_keeps_plain_sidecar(tmp_path) -> None:
	_touch(tmp_path, "Song.mp3")
	_touch(tmp_path, "Song.flac")
	_touch(tmp_path, "Song.lrc", LRC)
	assert len(scan_sidecar_variants(str(tmp_path), "Song.mp3", _read)) == 1


def test_scan_keeps_qualifier_when_no_owner(tmp_path) -> None:
	_touch(tmp_path, "Song.mp3")
	_touch(tmp_path, "Song.ja.romaji.txt", PLAIN)
	found = scan_sidecar_variants(str(tmp_path), "Song.mp3", _read)
	assert [(v.lang, v.tag, v.synced) for v in found] == [("ja", "romaji", False)]


def test_scan_sync_detection_by_content(tmp_path) -> None:
	_touch(tmp_path, "Song.mp3")
	_touch(tmp_path, "Song.txt", LRC)
	_touch(tmp_path, "Song.en.lrc", PLAIN)
	found = {v.lang: v for v in scan_sidecar_variants(str(tmp_path), "Song.mp3", _read)}
	assert found[""].synced is True
	assert found["en"].synced is False


def test_scan_ignores_empty_and_unreadable(tmp_path) -> None:
	_touch(tmp_path, "Song.mp3")
	_touch(tmp_path, "Song.lrc", "  \n")
	_touch(tmp_path, "Song.en.lrc", LRC)
	found = scan_sidecar_variants(str(tmp_path), "Song.mp3", lambda p: None if p.name == "Song.en.lrc" else _read(p))
	assert found == []


def test_scan_missing_folder(tmp_path) -> None:
	assert scan_sidecar_variants(str(tmp_path / "nope"), "Song.mp3", _read) == []


# id3_lyric_variants

def test_id3_uslt_and_sylt() -> None:
	tags = ID3()
	tags.add(USLT(encoding=3, lang="eng", desc="", text=PLAIN))
	tags.add(USLT(encoding=3, lang="jpn", desc="Romaji", text="ichi\nni\nsan"))
	tags.add(SYLT(encoding=3, lang="jpn", format=2, type=1, desc="", text=[("line", 1000), ("two", 65500)]))
	found = id3_lyric_variants(tags)
	by_key = {(v.key, v.synced): v for v in found}
	assert ("en", False) in by_key
	assert ("ja.romaji", False) in by_key
	sylt = by_key[("ja", True)]
	assert sylt.text.splitlines()[0] == "[00:01.000]line"
	assert sylt.text.splitlines()[1] == "[01:05.500]two"
	assert all(v.source == "tags" for v in found)


def test_id3_skips_mpeg_frame_sylt_and_junk() -> None:
	tags = ID3()
	tags.add(SYLT(encoding=3, lang="eng", format=1, type=1, desc="", text=[("a", 1)]))
	tags.add(USLT(encoding=3, lang="eng", desc="", text="visit www.example.com"))
	tags.add(USLT(encoding=3, lang="eng", desc="b", text="Lyrics unavailable"))
	tags.add(USLT(encoding=3, lang="eng", desc="c", text="   "))
	assert id3_lyric_variants(tags) == []


def test_id3_no_getall() -> None:
	assert id3_lyric_variants(object()) == []


def test_id3_uslt_with_timestamps_is_synced() -> None:
	tags = ID3()
	tags.add(USLT(encoding=3, lang="eng", desc="", text=LRC))
	assert id3_lyric_variants(tags)[0].synced is True


# structured_lyric_variants

def test_structured_variants() -> None:
	entries = [
		{"lang": "jpn", "kind": "main", "synced": True},
		{"lang": "eng", "kind": "translation", "synced": True},
		{"lang": "ja-Latn", "kind": "pronunciation", "synced": False},
		"junk",
	]
	out = structured_lyric_variants(entries, lambda e: "plain", lambda e: "[00:01.00]lrc")
	assert [(v.lang, v.tag, v.synced, v.source) for v in out] == [
		("ja", "", True, "server"), ("en", "", True, "server"), ("ja-latn", "pron", False, "server"),
	]


def test_structured_synced_without_lrc_falls_back_to_plain() -> None:
	out = structured_lyric_variants([{"lang": "en", "synced": True}], lambda e: "plain", lambda e: "")
	assert [(v.synced, v.text) for v in out] == [(False, "plain")]


def test_structured_empty_skipped() -> None:
	assert structured_lyric_variants([{"lang": "en"}], lambda e: "", lambda e: "") == []


# merge_variants

def test_merge_dedupes_and_adopts_label() -> None:
	extras = [LyricVariant(True, "[00:01.00]one \n\n [00:02.00]two", "en", "", "file")]
	merged = merge_variants(LRC, "", extras)
	assert len(merged) == 1
	assert merged[0].base is True
	assert merged[0].lang == "en"


def test_merge_synced_and_plain_not_deduped_together() -> None:
	merged = merge_variants(LRC, PLAIN, [])
	assert [v.synced for v in merged] == [True, False]


def test_merge_disambiguates_colliding_keys() -> None:
	extras = [
		LyricVariant(True, "[00:01.00]a", "en", "", "file"),
		LyricVariant(True, "[00:01.00]b", "en", "", "tags"),
	]
	merged = merge_variants("", "", extras)
	keys = [v.key for v in merged]
	assert len(set(keys)) == 2
	assert "en" in keys
	assert any(k.startswith("en.") for k in keys)


def test_merge_groups_by_language_in_first_seen_order() -> None:
	extras = [
		LyricVariant(True, "[00:01.00]a", "ja", "", "file"),
		LyricVariant(True, "[00:01.00]b", "en", "", "file"),
		LyricVariant(False, "c", "ja", "", "file"),
	]
	merged = merge_variants(LRC, "", extras)
	assert [v.lang for v in merged] == ["", "ja", "ja", "en"]
	assert [v.synced for v in merged if v.lang == "ja"] == [True, False]


def test_merge_ignores_empty_text() -> None:
	assert merge_variants("", "", [LyricVariant(True, " \n ", "en")]) == []


# choose_variant

def test_choose_variant_order() -> None:
	base = LyricVariant(True, "b", "", base=True)
	en = LyricVariant(True, "e", "en")
	ja = LyricVariant(True, "j", "ja")
	jar = LyricVariant(True, "r", "ja", "romaji")
	plain = LyricVariant(False, "p", "en")
	vs = [en, ja, jar, base, plain]
	assert choose_variant(vs, True, "ja.romaji") is jar
	assert choose_variant(vs, True, "ja.other") is ja
	assert choose_variant(vs, True, "fr") is base
	assert choose_variant(vs, True, "") is base
	assert choose_variant([en, ja], True, "fr") is en
	assert choose_variant(vs, False, "ja") is plain
	assert choose_variant([en], False, "en") is None


# parse_lrc

def test_parse_lrc_basic_sorted() -> None:
	assert parse_lrc(["[00:02.50]b", "[00:01.00]a"]) == [(1.0, "a"), (2.5, "b")]


def test_parse_lrc_repeated_timestamp_merges() -> None:
	assert parse_lrc(["[00:01.00]orig", "[00:01.00]trans"]) == [(1.0, "orig\ntrans")]


def test_parse_lrc_multiple_stamps() -> None:
	assert parse_lrc(["[00:50.00][01:10.00]chorus"]) == [(50.0, "chorus"), (70.0, "chorus")]


@pytest.mark.parametrize(("line", "seconds"), [
	("[00:01.5]x", 1.5), ("[00:01.50]x", 1.5), ("[00:01.500]x", 1.5), ("[00:01]x", 1.0), ("[01:01.25]x", 61.25),
])
def test_parse_lrc_fractions(line: str, seconds: float) -> None:
	assert parse_lrc([line]) == [(seconds, "x")]


def test_parse_lrc_id_tags_and_blank_skipped() -> None:
	assert parse_lrc(["[ti:Title]", "[ar:Artist]", "", "[00:01.00]a"]) == [(1.0, "a")]


def test_parse_lrc_id_tag_ends_continuation() -> None:
	assert parse_lrc(["[00:01.00]a", "[ti:Title]", "stray"]) == [(1.0, "a")]


def test_parse_lrc_issue_567_example() -> None:
	text = """[00:00.00]

[00:29.61]หลายครั้งที่มองไปบนฟ้า

lai krung tee maung bpai bon fah

often I'm looking into the sky

[00:33.10]ทุกๆครั้งฉันเองก็เกิด คำถามขึ้นมาข้างใน

took took krung chun eng gor gert kum tahm keun mah kahng nai

and every time I'm asking myself
"""
	out = parse_lrc(text.splitlines())
	assert out[0] == (0.0, "")
	assert out[1] == (29.61, "หลายครั้งที่มองไปบนฟ้า\nlai krung tee maung bpai bon fah\noften I'm looking into the sky")
	assert out[2][0] == 33.10
	assert out[2][1].splitlines()[1:] == [
		"took took krung chun eng gor gert kum tahm keun mah kahng nai", "and every time I'm asking myself"]
	assert len(out) == 3


def test_parse_lrc_untimed_before_any_stamp_ignored() -> None:
	assert parse_lrc(["orphan", "[00:01.00]a"]) == [(1.0, "a")]


# SubsonicService.get_lyric_variants

def _service(response):
	svc = object.__new__(SubsonicService)
	svc.r = lambda *a, **k: response
	return svc


def _response(entries):
	return {"subsonic-response": {"status": "ok", "lyricsList": {"structuredLyrics": entries}}}


def test_subsonic_get_lyric_variants() -> None:
	entries = [
		{"lang": "jpn", "kind": "main", "synced": True,
		 "line": [{"start": 1000, "value": "konnichiwa"}, {"start": 3500, "value": "sayonara"}]},
		{"lang": "eng", "kind": "translation", "synced": True,
		 "line": [{"start": 1000, "value": "hello"}, {"start": 3500, "value": "goodbye"}]},
		{"lang": "ja-Latn", "kind": "pronunciation", "synced": False,
		 "line": [{"value": "kon"}, {"value": "sa"}]},
	]
	track = SimpleNamespace(url_key="abc")
	out = _service(_response(entries)).get_lyric_variants(track)
	assert [(v.lang, v.tag, v.synced) for v in out] == [
		("ja", "", True), ("en", "", True), ("ja-latn", "pron", False)]
	assert out[0].text == "[00:01.000]konnichiwa\n[00:03.500]sayonara"
	assert out[1].text == "[00:01.000]hello\n[00:03.500]goodbye"
	assert out[2].text == "kon\nsa"


def test_subsonic_get_lyric_variants_single_dict_entry() -> None:
	entry = {"lang": "eng", "synced": False, "line": {"value": "solo"}}
	out = _service(_response(entry)).get_lyric_variants(SimpleNamespace(url_key="abc"))
	assert [(v.lang, v.text) for v in out] == [("en", "solo")]


def test_subsonic_get_lyric_variants_failures() -> None:
	assert _service(_response([])).get_lyric_variants(SimpleNamespace(url_key="")) == []
	assert _service(None).get_lyric_variants(SimpleNamespace(url_key="abc")) == []
	bad = {"subsonic-response": {"status": "failed"}}
	assert _service(bad).get_lyric_variants(SimpleNamespace(url_key="abc")) == []


# --- LyricVariantStore fallback between synced and plain ---

def _store(prefer_synced: bool, language: str = ""):
	import threading

	from tauon.t_modules.t_main import LyricVariantStore

	store = LyricVariantStore.__new__(LyricVariantStore)
	store.prefs = SimpleNamespace(prefer_synced_lyrics=prefer_synced, lyrics_language=language)
	store.lock = threading.Lock()
	store.extras = {}
	store.pending = set()
	store.merged = {}
	timed = SimpleNamespace(generate=lambda track: bool(track.synced))
	store.tauon = SimpleNamespace(timed_lyrics_ren=timed)
	return store


def _track(index: int, lyrics: str = "", synced: str = ""):
	from tauon.t_modules.t_main import TrackClass

	track = TrackClass()
	track.index = index
	track.lyrics = lyrics
	track.synced = synced
	return track


def test_plain_preference_falls_back_to_synced_only_track() -> None:
	"""Picking a plain chip on one track must not blank a synced-only track."""
	store = _store(prefer_synced=False, language="ja")
	track = _track(1, synced="[00:01.00]line")
	assert store.shows_synced(track)
	assert store.has_lyrics(track)


def test_plain_preference_shows_plain_when_available() -> None:
	store = _store(prefer_synced=False, language="ja")
	track = _track(2, lyrics="plain", synced="[00:01.00]line")
	assert not store.shows_synced(track)
	assert store.plain_text(track) == "plain"


def test_synced_preference_with_plain_only_track() -> None:
	store = _store(prefer_synced=True, language="ja")
	track = _track(3, lyrics="plain")
	assert not store.shows_synced(track)
	assert store.has_lyrics(track)
