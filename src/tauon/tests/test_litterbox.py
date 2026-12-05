# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import io
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

from PIL import Image

from tauon.t_modules import t_litterbox
from tauon.t_modules.t_litterbox import (
	RETENTION_S,
	LitterboxCache,
	file_is_safe_to_upload,
)

if TYPE_CHECKING:
	from pathlib import Path

	import pytest


def _track(album: str = "Homework", artist: str = "Daft Punk") -> SimpleNamespace:
	return SimpleNamespace(album=album, artist=artist, album_artist=artist)


# --- filename and location safety ---

def test_accepts_conventional_cover_filenames(tmp_path: Path) -> None:
	for name in ("cover.jpg", "front.png", "folder.jpg", "AlbumArt.jpg", "Cover Art.png"):
		path = tmp_path / name
		path.touch()
		allowed, reason = file_is_safe_to_upload(str(path), _track())
		assert allowed, f"{name} should be allowed ({reason})"


def test_accepts_filename_containing_album_or_artist(tmp_path: Path) -> None:
	for name in ("Homework.jpg", "Daft Punk - Homework.jpeg"):
		path = tmp_path / name
		path.touch()
		allowed, _reason = file_is_safe_to_upload(str(path), _track())
		assert allowed, f"{name} should be allowed"


def test_rejects_unrelated_filenames(tmp_path: Path) -> None:
	for name in ("IMG_4021.jpg", "scan001.png", "passport.jpg", "me.png"):
		path = tmp_path / name
		path.touch()
		allowed, _reason = file_is_safe_to_upload(str(path), _track())
		assert not allowed, f"{name} should be rejected"


def test_rejects_short_album_name_matching_anything(tmp_path: Path) -> None:
	# A two character album name would otherwise match huge numbers of files
	path = tmp_path / "ab_holiday_photo.jpg"
	path.touch()
	allowed, _reason = file_is_safe_to_upload(str(path), _track(album="Ab", artist="Xy"))
	assert not allowed


def test_rejects_loose_files_in_protected_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	home = tmp_path / "home"
	for folder in ("", "Documents", "Downloads", "Pictures"):
		target = home / folder if folder else home
		target.mkdir(parents=True, exist_ok=True)
		# Named as cover art, so only the location can reject it
		path = target / "cover.jpg"
		path.touch()

	monkeypatch.setattr(t_litterbox.Path, "home", classmethod(lambda _cls: home))
	monkeypatch.delenv("XDG_DOCUMENTS_DIR", raising=False)
	monkeypatch.delenv("XDG_DOWNLOAD_DIR", raising=False)
	monkeypatch.delenv("XDG_PICTURES_DIR", raising=False)

	for folder in ("", "Documents", "Downloads", "Pictures"):
		target = home / folder if folder else home
		allowed, _reason = file_is_safe_to_upload(str(target / "cover.jpg"), _track())
		assert not allowed, f"loose file in {target} should be rejected"


def test_allows_subfolder_of_a_protected_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	# Only loose files are blocked; a real album folder under Downloads is fine
	home = tmp_path / "home"
	album_dir = home / "Downloads" / "Daft Punk - Homework"
	album_dir.mkdir(parents=True)
	path = album_dir / "cover.jpg"
	path.touch()

	monkeypatch.setattr(t_litterbox.Path, "home", classmethod(lambda _cls: home))
	allowed, _reason = file_is_safe_to_upload(str(path), _track())
	assert allowed


def test_honours_xdg_pictures_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	home = tmp_path / "home"
	pics = tmp_path / "media" / "billeder"
	pics.mkdir(parents=True)
	home.mkdir()
	path = pics / "cover.jpg"
	path.touch()

	monkeypatch.setattr(t_litterbox.Path, "home", classmethod(lambda _cls: home))
	monkeypatch.setenv("XDG_PICTURES_DIR", str(pics))
	allowed, _reason = file_is_safe_to_upload(str(path), _track())
	assert not allowed


# --- cache expiry ---

def test_cache_returns_fresh_link(tmp_path: Path) -> None:
	cache = LitterboxCache(tmp_path)
	cache.put("abc", "https://litter.catbox.moe/aaa.jpg")
	assert cache.get("abc") == "https://litter.catbox.moe/aaa.jpg"


def test_cache_drops_expired_link(tmp_path: Path) -> None:
	cache = LitterboxCache(tmp_path)
	cache.entries["abc"] = ("https://litter.catbox.moe/aaa.jpg", time.time() - RETENTION_S - 10)
	assert cache.get("abc") is None
	# Forgotten, so the next lookup will re-upload
	assert "abc" not in cache.entries


def test_cache_survives_save_and_load(tmp_path: Path) -> None:
	cache = LitterboxCache(tmp_path)
	cache.loaded = True
	cache.put("fresh", "https://litter.catbox.moe/fresh.jpg")
	cache.entries["stale"] = ("https://litter.catbox.moe/stale.jpg", time.time() - RETENTION_S - 10)
	cache.save()

	restored = LitterboxCache(tmp_path)
	restored.load()
	assert restored.get("fresh") == "https://litter.catbox.moe/fresh.jpg"
	assert restored.get("stale") is None


def test_load_tolerates_missing_and_corrupt_files(tmp_path: Path) -> None:
	cache = LitterboxCache(tmp_path)
	cache.load()
	assert cache.entries == {}

	(tmp_path / "litterbox_cache.json").write_text("{not json")
	corrupt = LitterboxCache(tmp_path)
	corrupt.load()
	assert corrupt.entries == {}


# --- rate limiting ---

def test_rate_limit_blocks_after_twenty_in_window(tmp_path: Path) -> None:
	cache = LitterboxCache(tmp_path)
	for _ in range(20):
		assert cache.rate_limit_ok()
		cache.record_upload()
	assert not cache.rate_limit_ok()


def test_rate_limit_recovers_after_window(tmp_path: Path) -> None:
	cache = LitterboxCache(tmp_path)
	old = time.time() - t_litterbox.RATE_LIMIT_WINDOW_S - 1
	for _ in range(20):
		cache.uploads.append(old)
	assert cache.rate_limit_ok()


# --- upload encoding ---

def test_upload_art_is_always_square() -> None:
	for dims in ((1000, 1000), (940, 1200), (1500, 1000), (200, 900)):
		buffer = io.BytesIO()
		Image.new("RGB", dims, (90, 120, 160)).save(buffer, "JPEG")
		with Image.open(io.BytesIO(t_litterbox._prepare_upload(buffer.getvalue()))) as out:
			assert out.width == out.height, f"{dims} did not produce a square"


def test_upload_art_never_upscales() -> None:
	# A source smaller than the target keeps its own shortest edge
	buffer = io.BytesIO()
	Image.new("RGB", (250, 700), (90, 120, 160)).save(buffer, "JPEG")
	with Image.open(io.BytesIO(t_litterbox._prepare_upload(buffer.getvalue()))) as out:
		assert (out.width, out.height) == (250, 250)


def test_upload_art_caps_at_max_dim() -> None:
	buffer = io.BytesIO()
	Image.new("RGB", (2000, 2000), (90, 120, 160)).save(buffer, "JPEG")
	with Image.open(io.BytesIO(t_litterbox._prepare_upload(buffer.getvalue()))) as out:
		assert (out.width, out.height) == (t_litterbox.MAX_UPLOAD_DIM,) * 2


def test_prepare_upload_returns_none_for_junk() -> None:
	assert t_litterbox._prepare_upload(b"not an image at all") is None


# --- session kill switch ---

def test_uploads_stay_disabled_after_a_failure(tmp_path: Path) -> None:
	cache = LitterboxCache(tmp_path)
	assert not cache.upload_disabled
	cache.disable_uploads()
	assert cache.upload_disabled
	# Repeated failures are idempotent
	cache.disable_uploads()
	assert cache.upload_disabled


def test_cached_links_still_served_after_uploads_disabled(tmp_path: Path) -> None:
	# Art already published keeps working; only new uploads stop
	cache = LitterboxCache(tmp_path)
	cache.put("abc", "https://litter.catbox.moe/aaa.jpg")
	cache.disable_uploads()
	assert cache.get("abc") == "https://litter.catbox.moe/aaa.jpg"


# --- art cycle position ---

class _FakeArtGen:
	"""Stands in for AlbumArt: a fixed source list, opened straight off disk."""

	def __init__(self, sources: list[tuple[int, str]]) -> None:
		self.sources = sources

	def get_sources(self, _tr: SimpleNamespace) -> list[tuple[int, str]]:
		return self.sources

	def get_source_raw(
		self, offset: int, sources: list[tuple[int, str]], _tr: SimpleNamespace,
	) -> io.BufferedReader:
		# Caller closes it, same as the real AlbumArt.get_source_raw
		return open(sources[offset][1], "rb")


def _art_file(folder: Path, name: str, colour: tuple[int, int, int]) -> str:
	path = folder / name
	Image.new("RGB", (600, 600), colour).save(path, "JPEG")
	return str(path)


def _fake_tauon(
	tmp_path: Path, sources: list[tuple[int, str]], folder: Path, offset: int,
) -> SimpleNamespace:
	return SimpleNamespace(
		album_art_gen=_FakeArtGen(sources),
		folder_image_offsets={str(folder): offset},
		litterbox=LitterboxCache(tmp_path),
		t_agent="Tauon/test",
	)


def _album_track(folder: Path) -> SimpleNamespace:
	return SimpleNamespace(
		index=7,
		fullpath=str(folder / "01 track.flac"),
		is_network=False,
		file_ext="FLAC",
		album="Homework",
		artist="Daft Punk",
		album_artist="Daft Punk",
		title="Revolution 909",
	)


def _capture_uploads(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
	sent: list[bytes] = []

	def _fake_upload(data: bytes, _agent: str) -> str:
		sent.append(data)
		return f"https://litter.catbox.moe/{len(sent)}.jpg"

	monkeypatch.setattr(t_litterbox, "_upload", _fake_upload)
	return sent


def _dominant_channel(data: bytes) -> int:
	with Image.open(io.BytesIO(data)) as im:
		pixel = im.convert("RGB").resize((1, 1), Image.Resampling.LANCZOS).getpixel((0, 0))
	return pixel.index(max(pixel))


def test_uploads_the_image_at_the_cycle_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	folder = tmp_path / "Daft Punk - Homework"
	folder.mkdir()
	sources = [
		(0, _art_file(folder, "cover.jpg", (200, 20, 20))),
		(0, _art_file(folder, "Homework - back.jpg", (20, 20, 200))),
	]
	sent = _capture_uploads(monkeypatch)

	# Cycled one along, so the back cover is what gets published
	tauon = _fake_tauon(tmp_path, sources, folder, offset=1)
	url = t_litterbox.get_uploaded_art_url(tauon, _album_track(folder))

	assert url == "https://litter.catbox.moe/1.jpg"
	assert _dominant_channel(sent[0]) == 2, "uploaded the front cover, not the cycled-to image"


def test_reading_art_does_not_move_the_cycle_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	# The offset is out of range for this track's sources, so the art panel's
	# own lookup would reset it - an upload running off-thread must not
	folder = tmp_path / "Daft Punk - Homework"
	folder.mkdir()
	sources = [(0, _art_file(folder, "cover.jpg", (200, 20, 20)))]
	sent = _capture_uploads(monkeypatch)

	tauon = _fake_tauon(tmp_path, sources, folder, offset=3)
	url = t_litterbox.get_uploaded_art_url(tauon, _album_track(folder))

	assert url is not None
	assert _dominant_channel(sent[0]) == 0, "out of range offset should fall back to the first source"
	assert tauon.folder_image_offsets[str(folder)] == 3


def test_refusal_at_one_position_does_not_block_another(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	folder = tmp_path / "Daft Punk - Homework"
	folder.mkdir()
	sources = [
		(0, _art_file(folder, "IMG_4021.jpg", (20, 200, 20))),
		(0, _art_file(folder, "cover.jpg", (200, 20, 20))),
	]
	sent = _capture_uploads(monkeypatch)
	tauon = _fake_tauon(tmp_path, sources, folder, offset=0)
	track = _album_track(folder)

	# A holiday photo sat in the album folder is still refused
	assert t_litterbox.get_uploaded_art_url(tauon, track) is None
	assert not sent

	# Cycling to the real cover has to publish, not inherit that refusal
	tauon.folder_image_offsets[str(folder)] = 1
	url = t_litterbox.get_uploaded_art_url(tauon, track)
	assert url == "https://litter.catbox.moe/1.jpg"
	assert _dominant_channel(sent[0]) == 0
