"""Basic behaviour of the small pure helpers in t_extra and the Config file round trip."""

# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from tauon.t_modules.t_config import Config
from tauon.t_modules.t_extra import (
	ColourRGBA,
	TauonPlaylist,
	TauonQueueItem,
	alpha_blend,
	alpha_mod,
	atomic_save,
	clean_string,
	coll_rect,
	colour_value,
	commonprefix,
	contrast_ratio,
	decode_playlist_text,
	display_path,
	ensure_contrast,
	filename_safe,
	filename_to_metadata,
	fit_box,
	genre_correct,
	get_clock_time,
	get_display_time,
	get_dsd_rate_name,
	get_filesize_string,
	get_filesize_string_rounded,
	get_first_artist,
	get_hms_time,
	get_samplerate_string,
	get_samplerate_string_short,
	get_split_artists,
	grow_rect,
	hex_to_rgb,
	hms_to_seconds,
	is_http_url,
	is_ignorable_file,
	is_light,
	is_music_related,
	is_stream_url,
	normalise_stream_url,
	point_distance,
	rm_16,
	search_magic,
	search_magic_any,
	seconds_to_day_hms,
	tryint,
	uri_parse,
	with_url_scheme,
)

if TYPE_CHECKING:
	from pathlib import Path

BLACK = ColourRGBA(0, 0, 0, 255)
WHITE = ColourRGBA(255, 255, 255, 255)


# Time, size and rate formatting


@pytest.mark.parametrize(
	("seconds", "expected"),
	[(0, "00:00"), (59.9, "00:59"), (61, "01:01"), (3599, "59:59"), (8000, "2h 13"), (float("inf"), "??:??"), (float("nan"), "??:??")],
)
def test_get_display_time(seconds: float, expected: str) -> None:
	assert get_display_time(seconds) == expected


@pytest.mark.parametrize(
	("seconds", "hours", "expected"),
	[(0, False, "00:00"), (75, False, "01:15"), (3600, False, "1:00:00"), (3725, False, "1:02:05"), (75, True, "0:01:15"), (-5, False, "00:00"), (float("inf"), False, "??:??")],
)
def test_get_clock_time(seconds: float, hours: bool, expected: str) -> None:
	assert get_clock_time(seconds, hours) == expected


@pytest.mark.parametrize(("seconds", "expected"), [(0, "00:00"), (59.6, "01:00"), (3725, "1:02:05")])
def test_get_hms_time(seconds: float, expected: str) -> None:
	assert get_hms_time(seconds) == expected


@pytest.mark.parametrize(("text", "expected"), [("45", 45), ("01:30", 90), ("1:02:03", 3723), ("0:00", 0)])
def test_hms_to_seconds(text: str, expected: int) -> None:
	assert hms_to_seconds(text) == expected


@pytest.mark.parametrize("seconds", [0, 5, 59, 60, 3599, 3600, 86399])
def test_hms_round_trip(seconds: int) -> None:
	assert hms_to_seconds(get_hms_time(seconds)) == seconds


@pytest.mark.parametrize(
	("size", "expected"),
	[(0, "0"), (999, "999 B"), (1500, "1.5 KB"), (2_500_000, "2.5 MB")],
)
def test_get_filesize_string(size: int, expected: str) -> None:
	assert get_filesize_string(size) == expected


def test_get_filesize_string_gigabytes() -> None:
	assert get_filesize_string(3_200_000_000).endswith(" GB")


@pytest.mark.parametrize(
	("size", "expected"),
	[(0, "0"), (999, "999 B"), (1500, "2 KB"), (2_500_000, "2.5 MB")],
)
def test_get_filesize_string_rounded(size: int, expected: str) -> None:
	assert get_filesize_string_rounded(size) == expected


@pytest.mark.parametrize(
	("rate", "expected"),
	[(2822400, "DSD64"), (5644800, "DSD128"), (3072000, "DSD64"), (44100, None), (768000, None), (0, None), (-44100, None)],
)
def test_get_dsd_rate_name(rate: int, expected: str | None) -> None:
	assert get_dsd_rate_name(rate) == expected


def test_samplerate_strings() -> None:
	assert get_samplerate_string(44100) == "44100 Hz"
	assert get_samplerate_string(2822400) == "DSD64"
	assert get_samplerate_string_short(44100, 16) == "44.1|16"
	assert get_samplerate_string_short(48000, 24) == "48|24"
	assert get_samplerate_string_short(2822400, 1) == "DSD64"


def test_seconds_to_day_hms_plural() -> None:
	assert seconds_to_day_hms(2 * 86400 + 3700, "day", "days") == "2 days, 1:01:40"


def test_seconds_to_day_hms_singular_padding() -> None:
	assert seconds_to_day_hms(86400 + 3661, "day", "days") == "1 day, 1:01:01"


# Strings and paths


@pytest.mark.parametrize(
	("text", "expected"),
	[("AC/DC", "ACDC"), ('a:b"c|d?e*f', "abcdef"), ("name. ", "name"), ("plain", "plain")],
)
def test_filename_safe(text: str, expected: str) -> None:
	assert filename_safe(text) == expected


def test_filename_safe_substitute() -> None:
	assert filename_safe("a/b", "_") == "a_b"


@pytest.mark.parametrize(
	("filename", "expected"),
	[
		("Artist - Title.mp3", ("Artist", "Title")),
		("01 - Artist - Title.flac", ("Artist", "Title")),
		("07. Just A Title.ogg", ("", "Just A Title")),
		("A - B - C.mp3", ("A", "B - C")),
	],
)
def test_filename_to_metadata(filename: str, expected: tuple[str, str]) -> None:
	assert filename_to_metadata(filename) == expected


@pytest.mark.parametrize(
	("artist", "expected"),
	[
		("", ""),
		("Solo", "Solo"),
		("A feat. B", "A"),
		("A & B", "A"),
		("A, B", "A"),
		("A; B", "A"),
		("  Padded  ", "Padded"),
	],
)
def test_get_first_artist(artist: str, expected: str) -> None:
	assert get_first_artist(artist) == expected


def test_get_split_artists_prefers_artists_list() -> None:
	track = SimpleNamespace(artists=["X", "Y"], artist="ignored")
	assert get_split_artists(track) == ["X", "Y"]


@pytest.mark.parametrize(
	("artist", "expected"),
	[("Solo", ["Solo"]), ("A feat. B", ["A"]), ("A; B", ["A", "B"]), ("A, B", ["A", "B"])],
)
def test_get_split_artists_from_string(artist: str, expected: list[str]) -> None:
	assert get_split_artists(SimpleNamespace(artists=None, artist=artist)) == expected


def test_get_split_artists_ampersand_no_stray_space() -> None:
	assert get_split_artists(SimpleNamespace(artists=None, artist="A & B")) == ["A", "B"]


@pytest.mark.parametrize(
	("artist", "expected"),
	[
		("Defeater", ["Defeater"]),
		("Featherstone & Co", ["Featherstone", "Co"]),
		("A feat. B", ["A"]),
		("A Feat. B", ["A"]),
		("A (feat. B)", ["A"]),
		("A ft. B", ["A"]),
		("A featuring B", ["A"]),
		("", []),
	],
)
def test_get_split_artists_drops_featured_credit_only(artist: str, expected: list[str]) -> None:
	assert get_split_artists(SimpleNamespace(artists=None, artist=artist)) == expected


@pytest.mark.parametrize(
	("text", "expected"),
	[("hip hop", "Hip-Hop"), ("HIPHOP", "Hip-Hop"), ("j-pop", "J-Pop"), ("post rock", "Post-Rock"), ("  heavy METAL ", "Heavy Metal")],
)
def test_genre_correct(text: str, expected: str) -> None:
	assert genre_correct(text) == expected


def test_tryint() -> None:
	assert tryint("12") == 12
	assert tryint("abc") == "abc"
	assert tryint("") == ""


def test_clean_string_replaces_surrogates() -> None:
	cleaned = clean_string("a\ud800b")
	assert cleaned.startswith("a")
	assert cleaned.endswith("b")
	cleaned.encode("utf-8")  # must be encodable now
	assert clean_string("plain") == "plain"


def test_rm_16() -> None:
	assert rm_16("plain line") == "plain line"
	assert rm_16("ÿ þa\x00b\x00") == "ab"


@pytest.mark.parametrize(
	("url", "expected"),
	[
		("http://x/y", True),
		("HTTPS://x", True),
		("icy://x", True),
		("rtmp://x", True),
		("ftp://x", False),
		("not a url", False),
		("/local/path.mp3", False),
	],
)
def test_is_stream_url(url: str, expected: bool) -> None:
	assert is_stream_url(url) is expected


@pytest.mark.parametrize(("url", "expected"), [("http://a", True), ("HTTPS://a", True), ("icy://a", False), ("a.com", False)])
def test_is_http_url(url: str, expected: bool) -> None:
	assert is_http_url(url) is expected


@pytest.mark.parametrize(
	("url", "port", "expected"),
	[
		("http://already", 1, "http://already"),
		("  ", 1, ""),
		("nas", 1, "http://nas"),
		("localhost:8080", 1, "http://localhost:8080"),
		("192.168.1.2", 1, "http://192.168.1.2"),
		("music.local", 1, "http://music.local"),
		("example.com:4533", 4533, "http://example.com:4533"),
		("example.com", 4533, "https://example.com"),
	],
)
def test_with_url_scheme(url: str, port: int, expected: str) -> None:
	assert with_url_scheme(url, port) == expected


@pytest.mark.parametrize(
	("url", "expected"),
	[("icy://host/s", "http://host/s"), ("mms://host/s", "mmsh://host/s"), ("MMS://host", "mmsh://host"), ("http://host", "http://host")],
)
def test_normalise_stream_url(url: str, expected: str) -> None:
	assert normalise_stream_url(url) == expected


def test_decode_playlist_text() -> None:
	assert decode_playlist_text("héllo".encode()) == "héllo"
	assert decode_playlist_text(b"\xef\xbb\xbfhello") == "hello"  # BOM stripped
	assert decode_playlist_text("café".encode("cp1252")) == "café"  # legacy fallback


@pytest.mark.parametrize(
	("name", "expected"),
	[("Thumbs.db", True), ("desktop.ini", True), (".DS_Store", True), ("info.nfo", True), ("app.log", True), ("song.mp3", False)],
)
def test_is_ignorable_file(name: str, expected: bool) -> None:
	assert is_ignorable_file(name) is expected


@pytest.mark.parametrize(
	("name", "expected"),
	[("folder.jpg", True), ("album.cue", True), ("list.m3u8", True), ("AlbumArtSmall.jpg", True), ("song.mp3", False)],
)
def test_is_music_related(name: str, expected: bool) -> None:
	assert is_music_related(name) is expected


def test_commonprefix() -> None:
	assert commonprefix(["/a/b/c", "/a/b/d"]) == "/a/b"
	assert commonprefix(["/a/b/c"]) == "/a/b/c"
	assert commonprefix(["/a/x", "/b/y"]) == ""


def test_uri_parse() -> None:
	assert uri_parse("file:///music/a%20b.mp3") == "/music/a b.mp3"
	assert uri_parse("/music/100%25.mp3") == "/music/100%25.mp3"  # plain paths are not decoded
	assert uri_parse("file:///a\r") == "/a"


def test_display_path_keeps_posix_paths() -> None:
	assert display_path("/a/b") in ("/a/b", "\\a\\b")  # backslashes on Windows only


# Colour


def test_hex_to_rgb() -> None:
	assert hex_to_rgb("#ff8000") == [255, 128, 0, 255]
	assert hex_to_rgb("000000") == [0, 0, 0, 255]


def test_alpha_blend() -> None:
	assert alpha_blend(ColourRGBA(255, 0, 0, 255), BLACK) == ColourRGBA(255, 0, 0, 255)
	assert alpha_blend(ColourRGBA(255, 0, 0, 0), BLUE := ColourRGBA(0, 0, 255, 255)) == BLUE
	assert alpha_blend(ColourRGBA(255, 0, 0, 128), BLUE) == ColourRGBA(128, 0, 127, 255)


def test_alpha_mod_changes_only_alpha() -> None:
	assert alpha_mod(ColourRGBA(1, 2, 3, 255), 10) == ColourRGBA(1, 2, 3, 10)


def test_colour_value_and_dataclass() -> None:
	colour = ColourRGBA(10, 20, 30, 40)
	assert colour_value(colour) == 60
	assert (colour.r, colour.g, colour.b, colour.a) == (10, 20, 30, 40)
	assert colour == ColourRGBA(10, 20, 30, 40)
	assert colour != ColourRGBA(10, 20, 30, 41)


def test_contrast_ratio() -> None:
	assert contrast_ratio(BLACK, WHITE) == pytest.approx(21)
	assert contrast_ratio(WHITE, BLACK) == pytest.approx(21)
	assert contrast_ratio(WHITE, WHITE) == pytest.approx(1)


@pytest.mark.parametrize("background", [BLACK, WHITE, ColourRGBA(120, 120, 120, 255), ColourRGBA(20, 40, 160, 255)])
def test_ensure_contrast_meets_minimum(background: ColourRGBA) -> None:
	result = ensure_contrast(ColourRGBA(130, 130, 130, 255), background, 4.5)
	assert contrast_ratio(result, background) >= 4.5


def test_ensure_contrast_keeps_readable_colour() -> None:
	assert ensure_contrast(WHITE, BLACK) == WHITE


def test_is_light() -> None:
	assert is_light(WHITE)
	assert not is_light(BLACK)


# Geometry


@pytest.mark.parametrize(
	("a", "b", "expected"),
	[
		([0, 0, 10, 10], [5, 5, 10, 10], True),
		([0, 0, 10, 10], [20, 20, 5, 5], False),
		([0, 0, 10, 10], [10, 10, 5, 5], True),  # touching counts
		([0, 0, 10, 10], [2, 2, 3, 3], True),  # contained
	],
)
def test_coll_rect(a: list[int], b: list[int], expected: bool) -> None:
	assert coll_rect(a, b) is expected


def test_grow_rect() -> None:
	assert grow_rect((10, 10, 20, 30), 2) == (8, 8, 24, 34)
	assert grow_rect((10, 10, 20, 30), 0) == (10, 10, 20, 30)


@pytest.mark.parametrize(
	("inner", "outer", "expected"),
	[((100, 50), (200, 200), (200, 100)), ((50, 100), (200, 200), (100, 200)), ((100, 100), (50, 50), (50, 50))],
)
def test_fit_box(inner: tuple[int, int], outer: tuple[int, int], expected: tuple[int, int]) -> None:
	assert fit_box(inner, outer) == expected


def test_point_distance() -> None:
	assert point_distance([0, 0], [3, 4]) == 5
	assert point_distance([2, 2], [2, 2]) == 0
	assert point_distance([-3, 0], [0, 4]) == 5


# Search


@pytest.mark.parametrize(
	("terms", "text", "expected"),
	[
		("foo bar", "foo and bar", True),
		("foo bar", "foo only", False),
		("bar foo", "foo bar", True),  # order does not matter
		("oba", "foobar", True),  # substring match
		("", "anything", True),
	],
)
def test_search_magic_requires_all_words(terms: str, text: str, expected: bool) -> None:
	assert search_magic(terms, text) is expected


@pytest.mark.parametrize(
	("terms", "text", "expected"),
	[("foo bar", "only foo", True), ("foo bar", "nothing", False), ("", "anything", False)],
)
def test_search_magic_any(terms: str, text: str, expected: bool) -> None:
	assert search_magic_any(terms, text) is expected


# Dataclasses


def test_tauon_playlist_defaults() -> None:
	pl = TauonPlaylist("Mix", 0, [1, 2], 0, False, 0, 42, [], False, False, 0, False)
	assert (pl.title, pl.playlist_ids, pl.uuid_int) == ("Mix", [1, 2], 42)
	assert pl.playlist_file == ""
	assert pl.export_type == "xspf"
	assert not (pl.auto_export or pl.auto_import or pl.relative_export or pl.auto_scan or pl.private)
	assert pl.pre_sort_ids == []
	assert pl.default_layout is None


def test_tauon_playlist_default_lists_not_shared() -> None:
	args = ("Mix", 0, [], 0, False, 0, 1, [], False, False, 0, False)
	a, b = TauonPlaylist(*args), TauonPlaylist(*args)
	a.pre_sort_ids.append(5)
	assert b.pre_sort_ids == []


def test_tauon_queue_item_defaults() -> None:
	item = TauonQueueItem(7, 0, 3, 0, 0, 99, False)
	assert (item.track_id, item.playlist_id, item.uuid_int) == (7, 3, 99)
	assert item.tracks is None
	assert item.auto_queued is False


def test_tauon_queue_item_restores_nested_dicts() -> None:
	inner = {"track_id": 1, "position": 0, "playlist_id": 3, "type": 0, "album_stage": 0, "uuid_int": 5, "auto_stop": False}
	item = TauonQueueItem(7, 0, 3, 1, 0, 99, False, tracks=[inner])
	assert isinstance(item.tracks[0], TauonQueueItem)
	assert item.tracks[0].track_id == 1


# atomic_save


def test_atomic_save_writes_file(tmp_path: Path) -> None:
	path = tmp_path / "data.bin"
	with atomic_save(path) as f:
		f.write(b"hello")
	assert path.read_bytes() == b"hello"
	assert not (tmp_path / "data.bin.tmp").exists()


def test_atomic_save_text_mode_replaces_existing(tmp_path: Path) -> None:
	path = tmp_path / "data.txt"
	path.write_text("old", encoding="utf-8")
	with atomic_save(path, "w") as f:
		f.write("new é")
	assert path.read_text(encoding="utf-8") == "new é"


def test_atomic_save_keeps_original_on_error(tmp_path: Path) -> None:
	path = tmp_path / "data.txt"
	path.write_text("original", encoding="utf-8")
	with pytest.raises(RuntimeError), atomic_save(path, "w") as f:
		f.write("partial")
		raise RuntimeError("boom")
	assert path.read_text(encoding="utf-8") == "original"
	assert not (tmp_path / "data.txt.tmp").exists()


# Config


def build(cf: Config) -> dict[str, object]:
	"""Register one of each type through sync_add, as the app does at startup."""
	return {
		"flag": cf.sync_add("bool", "flag", False, "a flag"),
		"count": cf.sync_add("int", "count", 3),
		"ratio": cf.sync_add("float", "ratio", 0.5),
		"name": cf.sync_add("string", "name", "default"),
	}


def test_config_defaults_without_file(tmp_path: Path) -> None:
	cf = Config()
	cf.load(str(tmp_path / "missing.conf"))
	assert build(cf) == {"flag": False, "count": 3, "ratio": 0.5, "name": "default"}


def test_config_round_trip(tmp_path: Path) -> None:
	path = str(tmp_path / "tauon.conf")
	first = Config()
	build(first)
	first.update_value("flag", True)
	first.update_value("count", -12)
	first.update_value("ratio", 2.25)
	first.update_value("name", "My Music = fun")
	first.dump(path)

	second = Config()
	second.load(path)
	assert build(second) == {"flag": True, "count": -12, "ratio": 2.25, "name": "My Music = fun"}


def test_config_comment_does_not_leak_into_value(tmp_path: Path) -> None:
	path = tmp_path / "tauon.conf"
	cf = Config()
	build(cf)
	cf.dump(str(path))
	assert "# a flag" in path.read_text(encoding="utf-8")
	again = Config()
	again.load(str(path))
	assert build(again)["flag"] is False


def test_config_malformed_values_fall_back_to_defaults(tmp_path: Path) -> None:
	path = tmp_path / "tauon.conf"
	path.write_text('garbage line\nflag = maybe\ncount = abc\nratio = x.y\nname = \n= no key\n', encoding="utf-8")
	cf = Config()
	cf.load(str(path))
	assert build(cf) == {"flag": False, "count": 3, "ratio": 0.5, "name": "default"}


def test_config_unknown_key_ignored(tmp_path: Path) -> None:
	path = tmp_path / "tauon.conf"
	path.write_text("mystery = 5\ncount = 9\n", encoding="utf-8")
	cf = Config()
	cf.load(str(path))
	assert build(cf)["count"] == 9


def test_config_unknown_type_raises() -> None:
	with pytest.raises(ValueError, match="unknown"):
		Config().sync_add("list", "k", [])
