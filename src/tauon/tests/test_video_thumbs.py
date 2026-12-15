# Copyright © 2026, Tauon contributors
"""Video files get a still from FFmpeg as their art: an attached cover, else a frame."""

import os

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from tauon.t_modules.t_main import AlbumArt
from tauon.t_modules.t_video import THUMB_PENDING, VideoThumbnailer

FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="needs FFmpeg")


def ffmpeg(*args: str) -> None:
	subprocess.run([FFMPEG, "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> Path:
	d = tmp_path_factory.mktemp("video")
	# Anamorphic 720x480 shown at 16:9
	ffmpeg(
		"-f", "lavfi", "-i", "testsrc2=s=720x480:d=6:r=24", "-f", "lavfi", "-i", "sine=d=6",
		"-vf", "setsar=32/27", "-shortest", str(d / "plain.mp4"))
	ffmpeg("-f", "lavfi", "-i", "color=red:s=300x300:d=1", "-frames:v", "1", str(d / "cover.jpg"))
	ffmpeg(
		"-i", str(d / "plain.mp4"), "-i", str(d / "cover.jpg"), "-map", "0", "-map", "1", "-c", "copy",
		"-disposition:v:1", "attached_pic", str(d / "covered.mp4"))
	ffmpeg("-f", "lavfi", "-i", "sine=d=2", "-c:a", "aac", str(d / "audio.mp4"))
	return d


def thumbnailer(tmp_path: Path) -> VideoThumbnailer:
	return VideoThumbnailer(str(tmp_path / "cache"), lambda: FFMPEG)


def test_frame_has_square_pixels(media: Path, tmp_path: Path) -> None:
	path = thumbnailer(tmp_path).get(str(media / "plain.mp4"))
	assert path is not None
	assert Image.open(path).size == (852, 480)


def test_attached_cover_wins(media: Path, tmp_path: Path) -> None:
	path = thumbnailer(tmp_path).get(str(media / "covered.mp4"))
	assert path is not None
	with Image.open(path) as im:
		assert im.size == (300, 300)
		red, green, blue = im.convert("RGB").getpixel((150, 150))
		assert red > 200
		assert max(green, blue) < 60


def test_audio_only_is_remembered(media: Path, tmp_path: Path) -> None:
	thumbs = thumbnailer(tmp_path)
	audio = str(media / "audio.mp4")
	assert not thumbs.known_missing(audio)
	assert thumbs.get(audio) is None
	assert thumbs.known_missing(audio)


def test_non_blocking_then_cached(media: Path, tmp_path: Path) -> None:
	thumbs = thumbnailer(tmp_path)
	video = str(media / "plain.mp4")
	first = thumbs.get(video, block=False)
	assert first is THUMB_PENDING
	path = thumbs.get(video)  # joins the running job
	assert path is not None
	assert thumbs.get(video, block=False) == path


def album_art(tmp_path: Path) -> SimpleNamespace:
	art = SimpleNamespace(
		source_cache={},
		image_types={"jpg", "png"},
		art_folder_names=set(),
		get_embed=lambda _track: None,
		video_thumbs=thumbnailer(tmp_path),
		tauon=SimpleNamespace(video=SimpleNamespace(ffmpeg=lambda: FFMPEG)),
		gui=SimpleNamespace(request_frame=lambda: None),
	)
	art.video_thumb_missing = lambda track: AlbumArt.video_thumb_missing(art, track)
	return art


def track(path: Path, index: int) -> SimpleNamespace:
	return SimpleNamespace(
		fullpath=str(path), file_ext=path.suffix[1:].upper(), index=index, is_network=False, art_url_key="")


def test_video_source_before_folder_images(media: Path, tmp_path: Path) -> None:
	art = album_art(tmp_path)
	video = track(media / "plain.mp4", 1)
	sources = AlbumArt.get_sources(art, video)
	assert sources[0] == [3, str(media / "plain.mp4")]
	assert [0, str(media / "cover.jpg")] in sources

	raw = AlbumArt.get_source_raw(art, 0, sources, video)
	with Image.open(raw) as im:
		assert im.size == (852, 480)
	raw.close()


def test_audio_only_video_drops_its_source(media: Path, tmp_path: Path) -> None:
	art = album_art(tmp_path)
	audio = track(media / "audio.mp4", 2)
	sources = AlbumArt.get_sources(art, audio)
	assert sources[0][0] == 3

	assert AlbumArt.get_source_raw(art, 0, sources, audio) is None
	assert 2 not in art.source_cache
	assert all(source[0] != 3 for source in AlbumArt.get_sources(art, audio))
