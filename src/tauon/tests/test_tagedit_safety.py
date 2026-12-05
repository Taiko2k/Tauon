# Copyright © 2026, Tauon contributors
# ruff: noqa: TRY003

import base64
import copy
import errno
import os
import shutil
import struct
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import mutagen
import pytest
from mutagen.apev2 import APEBinaryValue
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ASPI, CHAP, COMM, ID3, PRIV, TIT2, UFID
from mutagen.mp4 import MP4Cover, MP4FreeForm

from tauon.t_modules import t_tagedit
from tauon.t_modules.t_tagedit import TagChanges, TagDocument, TagEditSession
from tauon.tests import test_tagedit as fixtures

make_audio = fixtures.make_audio
FORMATS = ("mp3", "wav", "aiff", "flac", "ogg", "opus", "m4a", "wv")


@pytest.fixture(scope="module")
def audio_files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("ffmpeg is needed to generate real audio containers")
	folder = tmp_path_factory.mktemp("tag-safety-audio")
	files = {}
	for extension in FORMATS:
		path = folder / f"tone.{extension}"
		codec = ["-c:a", "vorbis", "-strict", "experimental"] if extension == "ogg" else []
		subprocess.run(
			[
				ffmpeg,
				"-v",
				"error",
				"-f",
				"lavfi",
				"-i",
				"sine=frequency=997:sample_rate=48000",
				"-ac",
				"2",
				"-t",
				"0.25",
				*codec,
				str(path),
			],
			check=True,
		)
		files[extension] = path
	return files


def audio_hash(path: Path, *, decode: bool) -> str:
	ffmpeg = shutil.which("ffmpeg")
	assert ffmpeg is not None
	result = subprocess.run(
		[
			ffmpeg,
			"-v",
			"error",
			"-xerror",
			"-i",
			str(path),
			"-map",
			"0:a:0",
			"-c:a",
			"pcm_s32le" if decode else "copy",
			"-f",
			"hash",
			"-hash",
			"sha256",
			"-",
		],
		capture_output=True,
		check=True,
	)
	return result.stdout.decode().strip()


@pytest.mark.parametrize("extension", FORMATS)
def test_edits_and_deletions_preserve_audio(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension, "音楽 with spaces")
	before = (audio_hash(path, decode=False), audio_hash(path, decode=True))
	session = TagEditSession([str(path)])
	session.edit_values("title", ["Björk 日本語 🎵"], main=True)
	values = ["one\nline", "duplicate", "duplicate", "large 日本語" * 4500]
	session.edit_values("custom note", values)
	session.stage_tracks({path: TagChanges(art_changed=True, art_data=fixtures.cover())})
	assert session.write() == 1
	doc = TagDocument(path)
	assert doc.text_values(doc.resolve_key("custom note")) == values
	assert (audio_hash(path, decode=False), audio_hash(path, decode=True)) == before
	session = TagEditSession([str(path)])
	session.edit_values("title", [], main=True)
	session.edit_values("custom note", [])
	session.stage_tracks({path: TagChanges(art_changed=True)})
	session.write()
	assert (audio_hash(path, decode=False), audio_hash(path, decode=True)) == before


@pytest.mark.parametrize("extension", FORMATS)
def test_individual_artwork_edits_preserve_audio(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	before = (audio_hash(path, decode=False), audio_hash(path, decode=True))
	doc = TagDocument(path)
	doc.set_artwork(fixtures.cover(), picture_type=3)
	if doc.family == "MP4":
		doc.tags["covr"].append(MP4Cover(fixtures.cover("blue"), imageformat=MP4Cover.FORMAT_PNG))
	else:
		doc.set_artwork(fixtures.cover("blue"), picture_type=4)
	doc.save()
	session = TagEditSession([str(path)])
	session.stage_artwork(fixtures.cover("green"), picture_type=3)
	session.write()
	assert (audio_hash(path, decode=False), audio_hash(path, decode=True)) == before
	session = TagEditSession([str(path)])
	index = next(
		index for index, item in enumerate(session.documents[0].artwork_items()) if item.data == fixtures.cover("blue")
	)
	session.stage_artwork(None, index=index)
	session.write()
	assert TagDocument(path).artwork() == [fixtures.cover("green")]
	assert (audio_hash(path, decode=False), audio_hash(path, decode=True)) == before


@pytest.mark.parametrize("extension", FORMATS)
def test_unrelated_edit_preserves_rich_metadata(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	doc = TagDocument(path)
	doc.set_main("artist", ["AC/DC", "Björk", "Björk"])
	doc.set_entry("replaygain_track_gain", ["-7.42 dB"])
	doc.set_entry("private note", ["first\nsecond", "duplicate", "duplicate"])
	doc.set_entry(doc.lyric_defaults()[0], ["Verse\n\n日本語"])
	if doc.family == "ID3":
		for index, data in enumerate((fixtures.cover(), fixtures.cover("blue"))):
			doc.tags.add(APIC(mime="image/png", type=3 + index, desc=str(index), data=data))
		doc.tags.add(PRIV(owner="private-owner", data=b"\x00\xff\x01opaque"))
		doc.tags.add(COMM(desc="review", lang="fra", text=["Keep\nthis"]))
		doc.tags.add(
			CHAP(
				element_id="chapter",
				start_time=0,
				end_time=100,
				start_offset=0xFFFFFFFF,
				end_offset=0xFFFFFFFF,
				sub_frames=[TIT2(text=["Chapter"])],
			)
		)
	elif doc.family == "MP4":
		doc.tags["covr"] = [
			MP4Cover(data, imageformat=MP4Cover.FORMAT_PNG) for data in (fixtures.cover(), fixtures.cover("blue"))
		]
		doc.tags["----:private:binary"] = [MP4FreeForm(b"\x00\xffopaque", dataformat=0)]
		doc.tags["rtng"] = [1]
		doc.tags["cpil"] = True
		doc.tags["trkn"] = [(3, 12)]
	elif doc.family == "APE":
		doc.tags["Private binary"] = APEBinaryValue(b"\x00\xffopaque")
		for name, data in (("Front", fixtures.cover()), ("Back", fixtures.cover("blue"))):
			doc.tags[f"Cover Art ({name})"] = APEBinaryValue(b"cover.png\x00" + data)
	else:
		for index, data in enumerate((fixtures.cover(), fixtures.cover("blue"))):
			picture = Picture()
			picture.type, picture.mime, picture.desc, picture.data = 3 + index, "image/png", str(index), data
			if isinstance(doc.audio, FLAC):
				doc.audio.add_picture(picture)
			else:
				doc.tags.setdefault("metadata_block_picture", []).append(base64.b64encode(picture.write()).decode())
	doc.save()
	before = TagDocument(path)
	snapshot = copy.deepcopy(dict(before.tags.items()))
	artwork = before.artwork()
	session = TagEditSession([str(path)])
	session.edit_values("title", ["Only the title changes"], main=True)
	session.write()
	after = TagDocument(path)
	assert after.artwork() == artwork
	for key, value in snapshot.items():
		if key != before.key_for("title"):
			assert after.tags[key] == value, key


@pytest.mark.parametrize("extension", FORMATS)
def test_open_draft_and_noop_write_are_byte_identical(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	before = path.read_bytes()
	session = TagEditSession([str(path)])
	assert session.write() == 0
	session.edit_values("title", ["Unsaved"], main=True)
	session.effective_document(session.documents[0])
	assert path.read_bytes() == before
	assert not list(path.parent.glob(".tauon-*"))


@pytest.mark.parametrize("operation", ["staged_copy", "backup_copy", "save", "verify", "backup_create"])
def test_preparation_failure_preserves_entire_batch(
	make_audio: Callable,
	monkeypatch: pytest.MonkeyPatch,
	operation: str,
) -> None:
	paths = [make_audio("flac", "first"), make_audio("m4a", "second")]
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.edit_values("title", ["Pending"], main=True)
	copy_file, save, init, mkstemp = shutil.copy2, TagDocument.save, TagDocument.__init__, t_tagedit.tempfile.mkstemp

	def fail_copy(source: Path, destination: Path) -> Path:
		prefix = ".tauon-tags-" if operation == "staged_copy" else ".tauon-backup-"
		if Path(source) == paths[1] and Path(destination).name.startswith(prefix):
			raise OSError(errno.ENOSPC, "Injected disk full")
		return copy_file(source, destination)

	def fail_save(doc: TagDocument) -> None:
		save(doc)
		if doc.path.suffix == ".m4a":
			raise OSError(errno.ENOSPC, "Injected disk full")

	reads = 0

	def fail_verify(doc: TagDocument, path: Path) -> None:
		nonlocal reads
		init(doc, path)
		if doc.path.name.startswith(".tauon-tags-") and doc.path.suffix == ".m4a":
			reads += 1
			if reads == 2:
				raise OSError("Injected verification failure")

	def fail_mkstemp(*, prefix: str, suffix: str, dir: Path) -> tuple[int, str]:  # noqa: A002
		if prefix == ".tauon-backup-":
			raise OSError(errno.ENOSPC, "Injected disk full")
		return mkstemp(prefix=prefix, suffix=suffix, dir=dir)

	if operation in ("staged_copy", "backup_copy"):
		monkeypatch.setattr(shutil, "copy2", fail_copy)
	elif operation == "save":
		monkeypatch.setattr(TagDocument, "save", fail_save)
	elif operation == "verify":
		monkeypatch.setattr(TagDocument, "__init__", fail_verify)
	else:
		monkeypatch.setattr(t_tagedit.tempfile, "mkstemp", fail_mkstemp)
	with pytest.raises(OSError, match="Injected"):
		session.write()
	assert [path.read_bytes() for path in paths] == before
	assert session.changed
	assert not list(paths[0].parent.glob(".tauon-*"))


def test_failed_rollback_retains_and_reports_backup(make_audio: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
	paths = [make_audio("flac", "first"), make_audio("flac", "second")]
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.edit_values("title", ["Pending"], main=True)
	replace = os.replace

	def fail_replace(source: Path, destination: Path) -> None:
		if Path(destination) == paths[1] or Path(source).name.startswith(".tauon-backup-"):
			raise OSError("Injected replacement failure")
		return replace(source, destination)

	monkeypatch.setattr(os, "replace", fail_replace)
	with pytest.raises(OSError, match="retained backups") as error:
		session.write()
	backups = list(paths[0].parent.glob(".tauon-backup-*"))
	assert len(backups) == 1
	assert str(backups[0]) in str(error.value)
	assert backups[0].read_bytes() == before[0]
	assert paths[1].read_bytes() == before[1]
	assert not list(paths[0].parent.glob(".tauon-tags-*"))


def test_symlink_selection_edits_target_and_deduplicates(make_audio: Callable) -> None:
	path = make_audio("flac")
	link = path.with_name("linked.flac")
	link.symlink_to(path.name)
	session = TagEditSession([str(link), str(path), str(link)])
	assert len(session.documents) == 1
	session.edit_values("title", ["Updated"], main=True)
	assert session.write() == 1
	assert link.is_symlink()
	assert TagDocument(link).main_value("title") == "Updated"


def test_hardlinked_files_are_rejected_before_any_replacement(make_audio: Callable) -> None:
	paths = [make_audio("flac", "first"), make_audio("flac", "second")]
	link = paths[1].with_name("hardlink.flac")
	os.link(paths[1], link)
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.edit_values("title", ["Updated"], main=True)
	with pytest.raises(ValueError, match="hard link"):
		session.write()
	assert [path.read_bytes() for path in paths] == before
	assert link.samefile(paths[1])
	assert not list(paths[0].parent.glob(".tauon-*"))


@pytest.mark.parametrize("extension", FORMATS)
def test_nul_in_text_cannot_silently_split_or_truncate_values(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	before = path.read_bytes()
	session = TagEditSession([str(path)])
	with pytest.raises(ValueError, match="NUL"):
		session.edit_values("title", ["Before\x00After"], main=True)
	assert not session.changed
	assert path.read_bytes() == before


def test_non_ascii_musicbrainz_identifier_is_opaque_and_preserved(make_audio: Callable) -> None:
	path = make_audio("mp3")
	tags = ID3(path)
	tags.add(UFID(owner="http://musicbrainz.org", data=b"\xffopaque"))
	tags.save()
	session = TagEditSession([str(path)])
	entry = session.documents[0].entries()["UFID:http://musicbrainz.org"]
	assert not entry.editable
	session.edit_values("title", ["Updated"], main=True)
	session.write()
	assert ID3(path)["UFID:http://musicbrainz.org"].data == b"\xffopaque"


def test_rollback_never_overwrites_new_external_edit(make_audio: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
	paths = [make_audio("flac", "first"), make_audio("flac", "second")]
	before = paths[0].read_bytes()
	session = TagEditSession(list(map(str, paths)))
	session.edit_values("title", ["Pending"], main=True)
	replace = os.replace
	external_bytes = b""

	def fail_after_external_edit(source: Path, destination: Path) -> None:
		nonlocal external_bytes
		if Path(destination) == paths[1] and Path(source).name.startswith(".tauon-tags-"):
			doc = TagDocument(paths[0])
			doc.set_main("album", ["External update"])
			doc.save()
			external_bytes = paths[0].read_bytes()
			raise OSError("Injected replacement failure")
		return replace(source, destination)

	monkeypatch.setattr(os, "replace", fail_after_external_edit)
	with pytest.raises(OSError, match="retained backups") as error:
		session.write()
	assert paths[0].read_bytes() == external_bytes
	backups = list(paths[0].parent.glob(".tauon-backup-*"))
	assert len(backups) == 1
	assert backups[0].read_bytes() == before
	assert str(backups[0]) in str(error.value)


@pytest.mark.parametrize("existing", [None, True, False])
@pytest.mark.parametrize("value", [True, False])
def test_mp4_compilation_boolean_roundtrip(make_audio: Callable, existing: bool | None, value: bool) -> None:
	path = make_audio("m4a")
	if existing is not None:
		doc = TagDocument(path)
		doc.tags["cpil"] = existing
		doc.save()
	session = TagEditSession([str(path)])
	session.stage_tracks({path: TagChanges(entries={"cpil": str(value).lower()})})
	session.write()
	assert TagDocument(path).tags["cpil"] is value


@pytest.mark.parametrize("extension", FORMATS)
@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_readonly_file_is_not_replaced(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	before = path.read_bytes()
	path.chmod(0o444)
	if os.access(path, os.W_OK):
		path.chmod(0o644)
		pytest.skip("Current user can bypass read-only permissions")
	session = TagEditSession([str(path)])
	session.edit_values("title", ["Pending"], main=True)
	try:
		with pytest.raises((PermissionError, mutagen.MutagenError), match="Permission denied"):
			session.write()
		assert path.read_bytes() == before
		assert path.stat().st_mode & 0o777 == 0o444
		assert not list(path.parent.glob(".tauon-*"))
	finally:
		path.chmod(0o644)


@pytest.mark.parametrize("extension", ["wav", "aiff"])
def test_unrelated_container_chunks_survive_tag_growth(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	data = path.read_bytes()
	payload = b"opaque-container-data\x00\xff"
	byte_order = "<" if extension == "wav" else ">"
	chunk = b"JUNK" + struct.pack(byte_order + "I", len(payload)) + payload
	if len(payload) % 2:
		chunk += b"\x00"
	data = data[:4] + struct.pack(byte_order + "I", len(data) + len(chunk) - 8) + data[8:] + chunk
	path.write_bytes(data)
	before = audio_hash(path, decode=True)
	session = TagEditSession([str(path)])
	session.edit_values("custom", ["大きなタグ" * 20000])
	session.write()
	assert chunk in path.read_bytes()
	assert audio_hash(path, decode=True) == before


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Finder metadata")
def test_macos_extended_attributes_survive_replacement(make_audio: Callable) -> None:
	path = make_audio("flac")
	attribute = "com.tauon.tag-editor-test"
	subprocess.run(["/usr/bin/xattr", "-w", attribute, "preserved", str(path)], check=True)
	session = TagEditSession([str(path)])
	session.edit_values("title", ["Updated"], main=True)
	session.write()
	result = subprocess.run(["/usr/bin/xattr", "-p", attribute, str(path)], check=True, capture_output=True)
	assert result.stdout.strip() == b"preserved"


@pytest.mark.parametrize("value", ["not a date", "2024-02-30", "2024-01-02T25:00", "2024-01-02junk"])
def test_invalid_native_id3_timestamp_is_rejected(make_audio: Callable, value: str) -> None:
	path = make_audio("mp3")
	session = TagEditSession([str(path)])
	with pytest.raises(ValueError, match=r"timestamp|day|hour"):
		session.stage_tracks({path: TagChanges(entries={"TDRC": [value]})})
	assert not session.changed


@pytest.mark.parametrize("value", ["2024", "2024-02", "2024-02-29", "2024-02-29T23:59:59"])
def test_valid_native_id3_timestamp_roundtrip(make_audio: Callable, value: str) -> None:
	path = make_audio("mp3")
	session = TagEditSession([str(path)])
	session.stage_tracks({path: TagChanges(entries={"TDRC": [value]})})
	session.write()
	assert str(ID3(path)["TDRC"]) == value.replace("T", " ")


@pytest.mark.parametrize("extension", FORMATS)
def test_invalid_artwork_aborts_mixed_batch(make_audio: Callable, extension: str) -> None:
	paths = [make_audio("mp3", "first"), make_audio(extension, "second")]
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	session.edit_values("title", ["Pending"], main=True)
	session.pending[paths[1]].art_changed = True
	session.pending[paths[1]].art_data = b"not an image"
	with pytest.raises(OSError, match="cannot identify image"):
		session.write()
	assert [path.read_bytes() for path in paths] == before
	assert not list(paths[0].parent.glob(".tauon-*"))


@pytest.mark.parametrize("extension", FORMATS)
def test_tagless_files_get_native_tags_and_keep_audio(make_audio: Callable, extension: str) -> None:
	path = make_audio(extension)
	audio = mutagen.File(path)
	audio.delete()
	before = audio_hash(path, decode=False)
	session = TagEditSession([str(path)])
	session.edit_values("artist", ["First artist", "Second artist"], main=True)
	session.write()
	doc = TagDocument(path)
	assert doc.text_values(doc.key_for("artist")) == ["First artist", "Second artist"]
	assert audio_hash(path, decode=False) == before


@pytest.mark.parametrize(
	("name", "options"),
	[
		("alac.m4a", ["-c:a", "alac", "-movflags", "+faststart"]),
		("surround.flac", ["-ac", "6", "-c:a", "flac", "-sample_fmt", "s32"]),
		("oggflac.oga", ["-c:a", "flac", "-f", "ogg"]),
		("trueaudio.tta", ["-c:a", "tta"]),
	],
)
def test_additional_codec_and_container_variants(tmp_path: Path, name: str, options: list[str]) -> None:
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("ffmpeg is needed to generate real audio containers")
	path = tmp_path / name
	subprocess.run(
		[
			ffmpeg,
			"-v",
			"error",
			"-f",
			"lavfi",
			"-i",
			"sine=frequency=997:sample_rate=48000",
			"-t",
			"0.25",
			*options,
			str(path),
		],
		check=True,
	)
	before = (audio_hash(path, decode=False), audio_hash(path, decode=True))
	session = TagEditSession([str(path)])
	session.edit_values("title", ["Unicode 日本語"], main=True)
	session.edit_values("artist", ["Artist", "Guest", "Guest"], main=True)
	session.stage_tracks({path: TagChanges(art_changed=True, art_data=fixtures.cover())})
	session.write()
	doc = TagDocument(path)
	assert doc.main_value("title") == "Unicode 日本語"
	assert doc.text_values(doc.key_for("artist")) == ["Artist", "Guest", "Guest"]
	assert doc.artwork() == [fixtures.cover()]
	assert (audio_hash(path, decode=False), audio_hash(path, decode=True)) == before


@pytest.mark.parametrize("name", ["unsupported.aac"])
def test_unsupported_container_rejected_without_changing_files(make_audio: Callable, tmp_path: Path, name: str) -> None:
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("ffmpeg is needed to generate real audio containers")
	path = tmp_path / name
	subprocess.run(
		[
			ffmpeg,
			"-v",
			"error",
			"-f",
			"lavfi",
			"-i",
			"sine=frequency=997:sample_rate=48000",
			"-t",
			"0.25",
			str(path),
		],
		check=True,
	)
	supported = make_audio("mp3")
	before = [track.read_bytes() for track in (supported, path)]
	with pytest.raises((TypeError, mutagen.MutagenError), match=r"Unsupported tag container|doesn't support tags"):
		TagEditSession([str(supported), str(path)])
	assert [track.read_bytes() for track in (supported, path)] == before
	assert not list(tmp_path.glob(".tauon-*"))


def test_process_exit_during_commit_leaves_recoverable_originals(make_audio: Callable) -> None:
	paths = [make_audio("flac", name) for name in ("first", "second", "third")]
	for path in paths:
		doc = TagDocument(path)
		doc.set_main("title", [path.stem])
		doc.save()
	before = [path.read_bytes() for path in paths]
	code = """
import os
import sys
from pathlib import Path
from tauon.t_modules.t_tagedit import TagEditSession

session = TagEditSession(sys.argv[1:])
session.edit_values("title", ["Changed before exit"], main=True)
replace = os.replace
def exit_after_replace(source, destination):
    replace(source, destination)
    if Path(source).name.startswith(".tauon-tags-"):
        os._exit(23)
os.replace = exit_after_replace
session.write()
"""
	environment = os.environ.copy()
	environment["PYTHONPATH"] = str(Path(t_tagedit.__file__).parents[2])
	result = subprocess.run([sys.executable, "-c", code, *map(str, paths)], env=environment, check=False)
	assert result.returncode == 23
	assert paths[1].read_bytes() == before[1]
	assert paths[2].read_bytes() == before[2]
	assert TagDocument(paths[0]).main_value("title") == "Changed before exit"
	assert audio_hash(paths[0], decode=True) == audio_hash(paths[1], decode=True)
	backups = list(paths[0].parent.glob(".tauon-backup-*"))
	assert len(backups) == 3
	assert {backup.read_bytes() for backup in backups} == set(before)


@pytest.mark.parametrize("frame", ["chapter", "seek_index"])
def test_absolute_id3_offsets_abort_entire_batch(make_audio: Callable, frame: str) -> None:
	paths = [make_audio("flac", "first"), make_audio("mp3", "second")]
	tags = ID3(paths[1])
	if frame == "chapter":
		tags.add(CHAP(element_id="offset-chapter", start_time=0, end_time=100, start_offset=100, end_offset=200))
	else:
		tags.add(ASPI(S=100, L=200, N=2, b=8, Fi=[0, 128]))
	tags.save()
	before = [path.read_bytes() for path in paths]
	session = TagEditSession(list(map(str, paths)))
	with pytest.raises(ValueError, match="byte offsets"):
		session.edit_values("title", ["Tag growth" * 10000], main=True)
	assert not session.changed
	assert [path.read_bytes() for path in paths] == before
