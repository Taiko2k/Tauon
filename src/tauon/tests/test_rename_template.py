# Copyright © 2026, Tauon contributors

import pytest

from tauon.t_modules import t_main


@pytest.fixture
def track() -> t_main.TrackClass:
	track = t_main.TrackClass()
	track.artist = "Artist"
	track.title = "Song"
	track.album = "Album"
	track.track_number = "3"
	track.format = "FLAC"
	track.fullpath = "/m/a.flac"
	return track


def name(template: str, track: t_main.TrackClass, strict: bool = True) -> str:
	return t_main.parse_template2(template, track, strict=strict, filename=True)


@pytest.mark.parametrize(("template", "expected"), [
	("<tn>. <artist> - <title>.<ext>", "03. Artist - Song.flac"),
	("%n. %a - %t%x", "03. Artist - Song.flac"),
	("%n <title>.<ext>", "03 Song.flac"),
	("%n %t%x%u", "03_Song.flac"),
	("<title> 100%", "Song 100%"),
	(" - <title> - ", "Song"),
	("<title> <artist", "Song"),
])
def test_words_and_percent_codes_are_filled_in(track: t_main.TrackClass, template: str, expected: str) -> None:
	assert name(template, track) == expected


@pytest.mark.parametrize("template", ["<title>.<ext>", "%t%x"])
@pytest.mark.parametrize("title", ["100%true", "50%", "%n", "100%unreal song"])
def test_percent_signs_in_tags_are_kept(track: t_main.TrackClass, template: str, title: str) -> None:
	track.title = title
	assert name(template, track) == f"{title}.flac"


@pytest.mark.parametrize("template", ["<genre>", "%c"])
def test_a_missing_tag_is_an_error_only_when_strict(track: t_main.TrackClass, template: str) -> None:
	with pytest.raises(AssertionError):
		name(template, track)
	assert name(template, track, strict=False) == ""


@pytest.mark.parametrize(("disc", "plain", "padded"), [
	("1", "1", "01"),
	("1/2", "1", "01"),
	("02", "02", "02"),
	("12", "12", "12"),
	(1, "1", "01"),
	("A", "A", "A"),
])
def test_disc_number(track: t_main.TrackClass, disc: str | int, plain: str, padded: str) -> None:
	track.disc_number = disc
	assert name("<disc>-<tn> <title>.<ext>", track) == f"{plain}-03 Song.flac"
	assert name("<discnumber>-<tn> <title>.<ext>", track) == f"{plain}-03 Song.flac"
	assert name("<dn>-<tn> <title>.<ext>", track) == f"{padded}-03 Song.flac"


@pytest.mark.parametrize("disc", ["", "0", 0, "/2"])
@pytest.mark.parametrize("word", ["<disc>", "<dn>"])
def test_no_disc_number_counts_as_missing(track: t_main.TrackClass, disc: str | int, word: str) -> None:
	track.disc_number = disc
	with pytest.raises(AssertionError):
		name(f"{word}-<title>", track)
