# Copyright © 2026, Tauon contributors

from __future__ import annotations

import random

from tauon.t_modules.t_gallery_prefetch import locate_scroll, visible_albums
from tauon.tests.test_net_art_prefetch import Rig, idle, in_thread, track, until


def old_goto_album(album_dex, playlist_no, row_len, art, gap, scroll, slide, view_h, force=False):
	"""goto_album's scroll maths before it moved to locate_scroll"""
	px = 0
	row = 0
	re = 0
	for i in range(len(album_dex)):
		if i == len(album_dex) - 1:
			re = i
			break
		if album_dex[i + 1] - 1 > playlist_no - 1:
			re = i
			break
		row += 1
		if row > row_len - 1:
			row = 0
			px += art + gap
	if not force and scroll + slide < px < scroll + view_h:
		if view_h > (art + gap) * 2:
			while not scroll - 20 < px + (art + gap + 3) < scroll + view_h - 40:
				scroll += 1
	else:
		scroll = max(px - slide, 0 - slide)
	return scroll, re


def drawn_albums(row_len, pitch, scroll, view_h, count):
	"""Album indexes render_gallery's loop draws"""
	out = []
	render_pos = 0
	album_on = 0
	while render_pos < scroll + view_h:
		if render_pos < scroll - pitch:
			render_pos += pitch
			album_on += row_len
			continue
		for _ in range(row_len):
			if album_on > count - 1:
				break
			out.append(album_on)
			album_on += 1
		if album_on > count:
			break
		render_pos += pitch
	return out


def test_locate_scroll_matches_old_goto_album() -> None:
	rng = random.Random(4)
	for _ in range(3000):
		dex = sorted(rng.sample(range(1, 400), rng.randint(0, 60)))
		dex = [0, *dex]
		row_len = rng.randint(1, 8)
		art, gap = rng.choice([(150, 40), (200, 55), (96, 30)])
		slide = rng.choice([0, 45, 50])
		view_h = rng.randint(300, 1400)
		scroll = rng.randint(-slide, 4000)
		pos = rng.randint(0, 420)
		force = rng.random() < 0.2
		want = old_goto_album(dex, pos, row_len, art, gap, scroll, slide, view_h, force)
		assert locate_scroll(dex, pos, row_len, art + gap, scroll, slide, view_h, force) == want


def test_locate_scroll_single_row_always_moves_to_album() -> None:
	# One album per view: the next album's row peeks in under the bottom panel (#1204)
	dex = [0, 10, 20, 30]
	pitch, slide, view_h = 300, 50, 420
	band = (30, view_h - 50)
	scroll = 0 - slide
	assert locate_scroll(dex, 15, 1, pitch, scroll, slide, view_h) == (scroll, 1)
	assert locate_scroll(dex, 15, 1, pitch, scroll, slide, view_h, band=band) == (pitch - slide, 1)
	# Already at the top: stays put
	assert locate_scroll(dex, 15, 1, pitch, pitch - slide, slide, view_h, band=band) == (pitch - slide, 1)


def test_locate_scroll_bottom_row_clears_titles() -> None:
	# Rows of 3; art 200 with titles in a 66 gap; panels 30 above, 102 below (scale 2)
	dex = list(range(0, 300, 10))
	pitch, slide, view_h = 266, 50, 1000
	band = (30, view_h - 102)
	scroll = -slide
	# Row 3 (album 9) starts at 798: on screen, but its titles sit behind the panel
	new, index = locate_scroll(dex, 95, 3, pitch, scroll, slide, view_h, band=band)
	assert index == 9
	assert 3 * pitch + pitch - new <= band[1]
	assert new == 3 * pitch + pitch - band[1]
	assert locate_scroll(dex, 95, 3, pitch, scroll, slide, view_h, band=band, trim=10)[0] == new - 10
	# A row already clear of the edge doesn't move
	assert locate_scroll(dex, 35, 3, pitch, scroll, slide, view_h, band=band) == (scroll, 3)


def test_visible_albums_matches_render_loop() -> None:
	rng = random.Random(9)
	for _ in range(3000):
		row_len = rng.randint(1, 8)
		pitch = rng.choice([190, 255, 126])
		count = rng.randint(0, 200)
		view_h = rng.randint(200, 1400)
		scroll = rng.randint(-50, 6000)
		assert list(visible_albums(row_len, pitch, scroll, view_h, count)) == drawn_albums(
			row_len, pitch, scroll, view_h, count)


def test_extras_follow_target_one_at_a_time(tmp_path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	nxt, a, b = track("next"), track("a"), track("b")
	f.set_prefetch(nxt, needed=(track("playing"),))
	f.set_extra([a, b])
	assert f.gate_waiting()
	assert not rig.calls  # waits for the audio
	f.open_gate()
	assert until(lambda: rig.ev(rig.started, "next").is_set())
	assert not rig.calls["a"]
	rig.ev(rig.release, "next").set()
	assert until(lambda: rig.ev(rig.started, "a").is_set())
	assert not rig.calls["b"]
	rig.ev(rig.release, "a").set()
	rig.ev(rig.release, "b").set()
	assert idle(f)
	assert [rig.calls[k] for k in ("next", "a", "b")] == [1, 1, 1]


def test_on_screen_art_interrupts_extra_which_resumes(tmp_path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	f.set_prefetch(None, needed=(track("playing"),))
	f.set_extra([track("a")])
	f.open_gate()
	assert until(lambda: rig.ev(rig.started, "a").is_set())
	th, out = in_thread(lambda: f.fetch(track("screen")))
	assert until(lambda: rig.cancel_seen.get("a", False))
	rig.ev(rig.release, "screen").set()
	th.join(2)
	assert out and out[0]
	# Picked up again once the screen's art is done
	assert until(lambda: rig.calls["a"] == 2)
	rig.ev(rig.release, "a").set()
	assert idle(f)


def test_new_list_or_next_track_drops_old_extras(tmp_path) -> None:
	rig = Rig(tmp_path)
	f = rig.fetcher
	playing = track("playing")
	nxt = track("next")
	f.set_prefetch(None, needed=(playing,))
	f.set_extra([track("a")])
	f.open_gate()
	assert until(lambda: rig.ev(rig.started, "a").is_set())
	f.set_extra([track("b")])
	assert until(lambda: rig.cancel_seen.get("a", False))
	assert until(lambda: rig.ev(rig.started, "b").is_set())
	# A new next track: the gallery list was for the old one
	f.set_prefetch(nxt, needed=(playing,))
	assert until(lambda: rig.cancel_seen.get("b", False))
	assert f.extra == []
	assert not f.gate_open
	assert idle(f)


# Thumbnails made ahead (GallClass.prepare)


class Thumbs:
	"""GallClass with the real worker and a fake art source"""

	def __init__(self, tmp_path) -> None:
		import io
		import threading
		from unittest.mock import MagicMock

		from PIL import Image

		from tauon.t_modules.t_main import GallClass

		buf = io.BytesIO()
		Image.new("RGB", (64, 64), (200, 30, 30)).save(buf, "PNG")
		self.png = buf.getvalue()
		self.loaded: list[str] = []
		self.net_dir = tmp_path

		gall = GallClass.__new__(GallClass)
		gall.tauon = MagicMock()
		gall.gui = MagicMock(halt_image_rendering=False, set_mode=False)
		gall.prefs = MagicMock(cache_gallery=False)
		gall.search_over = MagicMock(active=False)
		gall.quickthumbnail = MagicMock(queue=[])
		gall.g_cache_directory = tmp_path
		gall.folder_image_offsets = {}
		gall.size = 32
		gall.gall = {}
		gall.queue = []
		gall.key_list = []
		gall.save_out = False
		gall.i = 0
		gall.lock = threading.Lock()
		gall.limit = 150
		gall.frame = 0
		gall.frame_stamp = {}
		gall.frame_used = set()
		gall.pending = False
		gall.prepare = []
		gall.prepared = set()
		art = MagicMock()
		art.net_art.cache_path = lambda key: str(tmp_path / f"net-{key}")
		art.get_sources = lambda t: [(0, t.title)]
		art.get_offset = lambda path, sources: 0

		def raw(_offset, _sources, t, subsource=None):
			self.loaded.append(t.title)
			return io.BytesIO(self.png)

		art.get_source_raw = raw
		gall.album_art_gen = art
		self.gall = gall

	def run(self) -> None:
		self.gall.wake()
		self.gall.worker_render()


class ThumbTrack:
	"""Hashable by identity, like TrackClass"""

	def __init__(self, name: str, net: bool) -> None:
		self.title = self.fullpath = self.parent_folder_path = name
		self.index = sum(map(ord, name))
		self.is_network = net
		self.art_url_key = name if net else ""
		self.file_ext = "SUB" if net else "FLAC"


def thumb_track(name: str, net: bool = False) -> ThumbTrack:
	return ThumbTrack(name, net)


def test_screen_thumbnails_go_before_prepared(tmp_path) -> None:
	t = Thumbs(tmp_path)
	gall = t.gall
	soon = [gall.key(thumb_track(n)) for n in ("p1", "p2")]
	gall.set_prepare(soon)
	gall.queue.append(gall.key(thumb_track("screen")))
	t.run()
	assert t.loaded == ["screen", "p1", "p2"]
	assert all(gall.gall[k][0] == 2 for k in soon)
	assert gall.prepared == set(soon)
	assert not gall.busy()  # prepared work doesn't count as unfinished screen work


def test_prepared_waits_for_network_art(tmp_path) -> None:
	t = Thumbs(tmp_path)
	gall = t.gall
	net = gall.key(thumb_track("cover", net=True))
	gall.set_prepare([net])
	t.run()
	assert t.loaded == []
	(tmp_path / "net-cover").write_bytes(t.png)  # the download finished
	t.run()
	assert t.loaded == ["cover"]


def test_new_list_lets_go_of_undrawn_thumbnails(tmp_path) -> None:
	t = Thumbs(tmp_path)
	gall = t.gall
	keep, drop = (gall.key(thumb_track(n)) for n in ("keep", "drop"))
	gall.set_prepare([keep, drop])
	t.run()
	gall.set_prepare([keep])
	assert drop not in gall.gall
	assert keep in gall.gall
	assert gall.prepared == {keep}
