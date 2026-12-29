# Copyright © 2026, Tauon contributors

from collections.abc import Callable

import mutagen
import pytest
from mutagen.apev2 import APEv2
from mutagen.asf import ASFDWordAttribute, ASFTags
from mutagen.id3 import ID3, POPM, TCON, TDAT, TIME, TYER
from mutagen.mp4 import MP4FreeForm

from tauon.t_modules.t_tagedit import TagDocument, TagEditSession
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio


@pytest.mark.parametrize("extension", ["mp3", "wav", "aiff", "flac", "ogg", "opus", "m4a", "wv"])
def test_main_fields_write_common_native_keys(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	values = {
		"title": ["Title"],
		"album": ["Album"],
		"artist": ["AC/DC", "Guest", "Guest"],
		"albumartist": ["Band"],
		"date": "2024",
		"originaldate": "1999",
		"tracknumber": "3/12",
		"discnumber": "2/3",
		"genre": ["Rock", "Folk"],
		"rating": "8",
	}
	for field, value in values.items():
		doc.set_main(field, value)
	doc.save()
	tags = mutagen.File(path).tags
	if extension in ("mp3", "wav", "aiff"):
		assert list(map(str, tags["TIT2"].text)) == ["Title"]
		assert tags["TALB"].text == ["Album"]
		assert list(map(str, tags["TPE1"].text)) == ["AC/DC", "Guest", "Guest"]
		assert tags["TPE2"].text == ["Band"]
		assert str(tags["TDRC"]) == "2024"
		assert str(tags["TDOR"]) == "1999"
		assert tags["TRCK"].text == ["3/12"]
		assert tags["TPOS"].text == ["2/3"]
		assert tags["TCON"].genres == ["Rock", "Folk"]
		assert tags.getall("POPM")[0].rating == 196
	elif extension == "m4a":
		assert tags["©nam"] == ["Title"]
		assert tags["©alb"] == ["Album"]
		assert tags["©ART"] == ["AC/DC", "Guest", "Guest"]
		assert tags["aART"] == ["Band"]
		assert tags["©day"] == ["2024"]
		assert tags["trkn"] == [(3, 12)]
		assert tags["disk"] == [(2, 3)]
		assert tags["©gen"] == ["Rock", "Folk"]
	elif extension == "wv":
		assert {"Title", "Album", "Artist", "Album Artist", "Year", "Track", "Disc", "Genre"} <= set(tags)
		assert list(tags["Artist"]) == ["AC/DC", "Guest", "Guest"]
		assert list(tags["Title"]) == ["Title"]
		assert list(tags["Album"]) == ["Album"]
		assert list(tags["Album Artist"]) == ["Band"]
		assert list(tags["Year"]) == ["2024"]
		assert list(tags["Genre"]) == ["Rock", "Folk"]
		assert list(tags["Track"]) == ["3/12"]
		assert list(tags["Disc"]) == ["2/3"]
		assert list(tags["Originalyear"]) == ["1999"]
	else:
		assert tags["TITLE"] == ["Title"]
		assert tags["ALBUM"] == ["Album"]
		assert tags["ARTIST"] == ["AC/DC", "Guest", "Guest"]
		assert tags["ALBUMARTIST"] == ["Band"]
		assert tags["DATE"] == ["2024"]
		assert tags["ORIGINALDATE"] == ["1999"]
		assert tags["TRACKNUMBER"] == ["3"]
		assert tags["TRACKTOTAL"] == ["12"]
		assert tags["DISCNUMBER"] == ["2"]
		assert tags["DISCTOTAL"] == ["3"]
		assert tags["GENRE"] == ["Rock", "Folk"]
	assert TagDocument(path).main_value("rating") == "8"


def test_mp4_originalyear_is_visible_and_full_date_keeps_year_in_sync(make_audio: Callable) -> None:
	path = make_audio("m4a")
	audio = mutagen.File(path)
	audio.tags["----:com.apple.iTunes:ORIGINALYEAR"] = [MP4FreeForm(b"1999")]
	audio.save()
	doc = TagDocument(path)
	assert doc.main_value("originaldate") == "1999"
	doc.set_main("originaldate", "2000-03-04")
	doc.save()
	tags = mutagen.File(path).tags
	assert tags["----:com.apple.iTunes:ORIGINALDATE"] == [b"2000-03-04"]
	assert tags["----:com.apple.iTunes:ORIGINALYEAR"] == [b"2000"]


@pytest.mark.parametrize("extension", ["flac", "ogg", "opus", "wv", "m4a"])
def test_clearing_originaldate_removes_year_alias_as_well(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	audio = mutagen.File(path)
	date, year = (
		("----:com.apple.iTunes:ORIGINALDATE", "----:com.apple.iTunes:ORIGINALYEAR")
		if extension == "m4a"
		else ("Originaldate", "Originalyear")
	)
	audio.tags[date] = [MP4FreeForm(b"2000-01-02")] if extension == "m4a" else ["2000-01-02"]
	audio.tags[year] = [MP4FreeForm(b"1999")] if extension == "m4a" else ["1999"]
	audio.save()
	session = TagEditSession([str(path)])
	session.stage_main("originaldate", "")
	session.write()
	assert TagDocument(path).main_value("originaldate") == ""
	tags = mutagen.File(path).tags
	assert date not in tags
	assert year not in tags


@pytest.mark.parametrize("version", [3, 4])
def test_numeric_id3_genre_is_decoded_without_rewriting_untouched_frame(make_audio: Callable, version: int) -> None:
	path = make_audio("mp3")
	tags = ID3(path)
	tags.add(TCON(encoding=1, text=["(17)"]))
	tags.save(v2_version=version)
	session = TagEditSession([str(path)])
	assert session.common_values("genre", main=True) == ["Rock"]
	session.stage_main("title", "Unrelated edit")
	session.write()
	assert ID3(path, translate=False)["TCON"].text == ["(17)"]


@pytest.mark.parametrize("year", ["2024", ""])
def test_v23_year_edit_removes_obsolete_day_and_time(make_audio: Callable, year: str) -> None:
	path = make_audio("mp3")
	tags = ID3(path)
	tags.add(TYER(encoding=1, text=["2001"]))
	tags.add(TDAT(encoding=1, text=["1207"]))
	tags.add(TIME(encoding=1, text=["1345"]))
	tags.save(v2_version=3)
	session = TagEditSession([str(path)])
	session.stage_main("date", year)
	session.write()
	tags = ID3(path, translate=False)
	assert "TDAT" not in tags
	assert "TIME" not in tags
	assert TagDocument(path).main_value("date") == year


@pytest.mark.parametrize(("native", "expected"), [(1, "2"), (64, "4"), (128, "6"), (196, "8"), (255, "10")])
def test_popm_uses_same_star_convention_as_library_import(make_audio: Callable, native: int, expected: str) -> None:
	path = make_audio("mp3")
	tags = ID3(path)
	tags.add(POPM(email="existing", rating=native, count=42))
	tags.save()
	doc = TagDocument(path)
	assert doc.main_value("rating") == expected
	doc.set_main("rating", expected)
	doc.save()
	frame = ID3(path)["POPM:existing"]
	assert frame.rating == native
	assert frame.count == 42


@pytest.mark.parametrize("keep_id3", [False, True])
def test_ape_mp3_is_not_mistaken_for_exclusively_id3(make_audio: Callable, keep_id3: bool) -> None:
	path = make_audio("mp3")
	if not keep_id3:
		ID3(path).delete()
	tags = APEv2()
	tags["Title"] = "APE title"
	tags.save(path)
	before = path.read_bytes()
	with pytest.raises(ValueError, match=r"APEv2.*MP3"):
		TagDocument(path)
	assert path.read_bytes() == before


@pytest.mark.parametrize("extension", ["flac", "ogg", "opus", "wv"])
def test_full_originaldate_keeps_originalyear_separate(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	audio = mutagen.File(path)
	audio.tags["Originalyear"] = ["1999"]
	audio.save()
	session = TagEditSession([str(path)])
	session.stage_main("originaldate", "2000-03-04")
	session.write()
	tags = mutagen.File(path).tags
	assert list(tags["Originaldate"]) == ["2000-03-04"]
	assert list(tags["Originalyear"]) == ["2000"]
	doc = TagDocument(path)
	doc.set_entry("Originalyear", ["1980"])
	doc.save()
	tags = mutagen.File(path).tags
	assert list(tags["Originaldate"]) == ["2000-03-04"]
	assert list(tags["Originalyear"]) == ["1980"]


@pytest.mark.parametrize("extension", ["flac", "ogg", "opus", "wv"])
@pytest.mark.parametrize("values", [[], ["Band", "Guest", "Guest"]])
def test_albumartist_aliases_are_updated_or_cleared_together(
	make_audio: Callable, extension: str, values: list[str]
) -> None:
	path = make_audio(extension)
	audio = mutagen.File(path)
	audio.tags["Albumartist"] = ["One"]
	audio.tags["Album Artist"] = ["Two"]
	audio.save()
	session = TagEditSession([str(path)])
	session.stage_main("albumartist", values)
	session.write()
	tags = mutagen.File(path).tags
	if values:
		assert list(tags["Albumartist"]) == values
		assert list(tags["Album Artist"]) == values
	else:
		assert "Albumartist" not in tags
		assert "Album Artist" not in tags
		assert TagDocument(path).main_value("albumartist") == ""


def test_lowercase_mp4_originalyear_is_visible_after_library_rescan(make_audio: Callable) -> None:
	from tauon.t_modules.t_main import TrackClass  # noqa: PLC0415
	from tauon.t_modules.t_tagscan import read_mp4_tags  # noqa: PLC0415

	path = make_audio("m4a")
	audio = mutagen.File(path)
	audio.tags["----:com.apple.iTunes:originalyear"] = [MP4FreeForm(b"1999")]
	audio.save()
	doc = TagDocument(path)
	assert doc.main_value("originaldate") == "1999"
	doc.set_main("originaldate", "2001")
	doc.save()
	track = TrackClass()
	read_mp4_tags(mutagen.File(path).tags, track)
	assert track.date == "2001"


@pytest.mark.parametrize("extension", ["flac", "wv", "m4a"])
def test_reverting_secondary_year_alias_restores_main_date_edit(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	year = "----:com.apple.iTunes:ORIGINALYEAR" if extension == "m4a" else "Originalyear"
	doc.set_entry(year, "1999")
	doc.save()
	session = TagEditSession([str(path)])
	session.stage_main("originaldate", "2001-02-03")
	assert session.field_edited(year)
	session.rollback_field(year)
	assert not session.changed
	assert session.common_main("originaldate") == "1999"


@pytest.mark.parametrize("extension", ["mp3", "wav", "aiff", "flac", "ogg", "opus", "wv"])
@pytest.mark.parametrize("disc", ["A", "B/2", "Side 1"])
def test_discs_can_be_lettered(make_audio: Callable, extension: str, disc: str) -> None:
	path = make_audio(extension)
	session = TagEditSession([str(path)])
	session.main_changes = {"discnumber": disc}
	assert session.write() == 1
	assert TagDocument(path).main_value("discnumber") == disc


def test_mp4_discs_must_be_numbers(make_audio: Callable) -> None:
	paths = [make_audio("flac"), make_audio("m4a")]
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.main_changes = {"discnumber": "A"}
	with pytest.raises(ValueError, match="MP4 disc numbers"):
		session.write()
	assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize(("field", "value"), [
	("tracknumber", "A"), ("tracknumber", "70000"), ("discnumber", "70000"), ("discnumber", " "),
	("discnumber", "A/B"), ("discnumber", "A/"), ("discnumber", "/2"), ("discnumber", "1/2/3"),
])
def test_bad_track_and_disc_numbers_are_refused(make_audio: Callable, field: str, value: str) -> None:
	doc = TagDocument(make_audio("flac"))
	with pytest.raises(ValueError, match="numbers must be"):
		doc.set_main(field, value)


@pytest.mark.parametrize("disc", ["A", "A/2"])
def test_asf_integer_disc_becomes_text(disc: str) -> None:
	doc = object.__new__(TagDocument)
	doc.family = "ASF"
	doc.tags = ASFTags()
	doc.tags["WM/PartOfSet"] = [ASFDWordAttribute(1)]
	doc.set_main("discnumber", disc)
	assert list(map(str, doc.tags["WM/PartOfSet"])) == [disc]
