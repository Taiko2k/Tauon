"""The icon beside the cursor while tracks are dragged inside Tauon

The first track's cover in a rounded tile, edged in its format colour (the
colours of Track Info's format badge). Several tracks add a faded tile behind
in the next format's colour and a count chip; a track with no cover shows the
count on a plain tile. The tile behind only shows when the tracks span more
than one artist or folder. Ctrl (queue each track) shows a row of slips.

Mesh shapes have hard edges, so the icon is composed with PIL at 4x and
uploaded as a texture, once per drag. Only the count text is drawn live.
"""

# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import io
import logging
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING

from PIL import Image, ImageChops

from tauon.t_modules import t_native as sdl3
from tauon.t_modules.t_aero import _rr_mask
from tauon.t_modules.t_extra import ColourRGBA, alpha_blend, rgb_add_hls, test_lumi

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon, TrackClass

# Logical pixels, scaled by gui.scale
OFFSET_X = 20
OFFSET_Y = 1
ART = 40
STRIPE = 4
RADIUS = 6
GHOST = 6
CHIP_H = 14
CHIP_OVERHANG = 4
SLIP_W = 11
SLIP_H = 24
SLIP_GAP = 3
SLIP_STRIPE = 3
SLIP_RADIUS = 3

COUNT_FONT = 213
SMALL_FONT = 212
GREY = ColourRGBA(130, 130, 130, 255)
# Covers kept for repeat drags
COVER_CACHE = 8
# The icon is a little see-through so the list shows under it
OPACITY = 218


def paint(img: Image.Image, mask: Image.Image, colour: ColourRGBA, alpha: float = 1.0) -> None:
	"""Composite a solid colour through a coverage mask"""
	strength = alpha * colour.a / 255
	if strength < 1:
		mask = mask.point(lambda value: round(value * strength))
	layer = Image.new("RGBA", img.size, (colour.r, colour.g, colour.b, 0))
	layer.putalpha(mask)
	img.alpha_composite(layer)


def rect_mask(size: tuple[int, int], box: tuple[int, int, int, int]) -> Image.Image:
	mask = Image.new("L", size, 0)
	mask.paste(255, box)
	return mask


class DragIcon:
	"""Draws the icon for an internal track drag; main thread except the cover loads"""

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.texture = None
		self.key: tuple | None = None
		self.size = (0, 0)
		# (text, centre x, centre y, font, ink, background) from the icon's corner
		self.labels: list[tuple[str, int, int, int, ColourRGBA, ColourRGBA]] = []
		# Where the texture's corner sits from the icon's position (its outline margin)
		self.offset = (0, 0)
		self.format_cache: tuple = (None, (0, [], False))
		# Track index -> its cover at the size asked for, or None if it has none
		self.covers: OrderedDict[tuple[int, int], Image.Image | None] = OrderedDict()
		self.loading: set[tuple[int, int]] = set()
		self.lock = threading.Lock()

	# --- Public interface

	def draw(self, mouse_x: int, mouse_y: int, separate: bool) -> None:
		count, colours, mixed = self.formats()
		if not count:
			return
		gui = self.tauon.gui
		art = round(ART * gui.scale)
		track = self.first_track()
		cover = None
		pending = False
		if track is not None and not separate:
			cover_key = (track.index, art)
			with self.lock:
				known = cover_key in self.covers
				cover = self.covers.get(cover_key)
			if not known:
				pending = True
				self.load_cover(track, cover_key)

		base = self.tauon.colours.box_background
		key = (
			count, separate, tuple(colours), mixed, gui.scale, base,
			track.index if cover is not None and track is not None else None, pending)
		if key != self.key or self.texture is None:
			self.build(count, separate, colours, mixed, cover, pending)
			self.key = key

		x = mouse_x + round(OFFSET_X * gui.scale) + self.offset[0]
		y = mouse_y + round(OFFSET_Y * gui.scale) + self.offset[1]
		width, height = self.size
		sdl3.render_texture(self.tauon.renderer, self.texture, None, sdl3.FRect(x, y, width, height))
		ddt = self.tauon.ddt
		for text, centre_x, centre_y, font, ink, background in self.labels:
			text_h = ddt.get_text_w(text, font, height=True)
			ddt.text(
				(x + centre_x, y + centre_y - text_h // 2, 2), text,
				ColourRGBA(ink.r, ink.g, ink.b, OPACITY), font, bg=background)

	# --- Composition

	def build(
		self, count: int, separate: bool, colours: list[ColourRGBA], mixed: bool, cover: Image.Image | None,
		pending: bool) -> None:
		gui = self.tauon.gui

		def px(value: float) -> int:
			return round(value * gui.scale)

		base = self.tauon.colours.box_background
		dark = test_lumi(base) > 0.5
		tile = alpha_blend(ColourRGBA(255, 255, 255, 30) if dark else ColourRGBA(0, 0, 0, 14), base)
		tile = ColourRGBA(tile.r, tile.g, tile.b, 240)
		ink = ColourRGBA(228, 228, 228, 255) if dark else ColourRGBA(40, 40, 40, 255)
		outline = None if dark else ColourRGBA(0, 0, 0, 45)

		def edge(colour: ColourRGBA) -> ColourRGBA:
			# Bright format colours wash out on light themes
			return colour if dark else rgb_add_hls(colour, 0, -0.14, 0)

		first = colours[0]
		second = colours[1] if len(colours) > 1 else first
		third = colours[2] if len(colours) > 2 else second
		count_text = str(count) if count < 100 else "99+"
		# Room for the light-theme outline
		margin = px(1) + 1
		labels = []

		def tile_at(img: Image.Image, x: int, y: int, w: int, h: int, colour: ColourRGBA, stripe: int, radius: int,
				alpha: float = 1.0, image: Image.Image | None = None) -> None:
			# Rounded on the right only: the left half is squared off
			full = ImageChops.lighter(
				_rr_mask(img.size, (x, y, x + w, y + h), radius), rect_mask(img.size, (x, y, x + w // 2, y + h)))
			if outline is not None:
				outer = ImageChops.lighter(
					_rr_mask(img.size, (x - 1, y - 1, x + w + 1, y + h + 1), radius + 1),
					rect_mask(img.size, (x - 1, y - 1, x + w // 2, y + h + 1)))
				paint(img, ImageChops.subtract(outer, full), outline, alpha)
			stripe_mask = ImageChops.multiply(full, rect_mask(img.size, (x, y, x + stripe, y + h)))
			body = ImageChops.subtract(full, stripe_mask)
			paint(img, stripe_mask, edge(colour), alpha)
			paint(img, body, tile, alpha)
			if image is not None:
				layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
				layer.paste(image, (x + stripe, y))
				layer.putalpha(ImageChops.multiply(layer.getchannel("A"), body))
				img.alpha_composite(layer)

		if separate:
			slip_w, slip_h, gap = px(SLIP_W), px(SLIP_H), px(SLIP_GAP)
			width = 3 * (slip_w + gap) - gap
			img = Image.new("RGBA", (width + margin * 2, slip_h + margin * 2), (0, 0, 0, 0))
			for index, colour in enumerate((first, second, third)):
				tile_at(img, margin + index * (slip_w + gap), margin, slip_w, slip_h, colour, px(SLIP_STRIPE), px(SLIP_RADIUS))
			labels.append((count_text, margin + width + px(12), margin + slip_h // 2, SMALL_FONT, ink, base))
			# Line the slips up with where the tiles' middle would be
			self.finish(img, labels, -margin, px(4) - margin)
			return

		art, stripe, radius = px(ART), px(STRIPE), px(RADIUS)
		tile_w = stripe + art
		several = count > 1
		# A stack only for tracks from more than one artist or folder
		ghost = px(GHOST) if several and mixed else 0
		chip = several and cover is not None
		overhang = px(CHIP_OVERHANG) if chip else 0
		img = Image.new(
			"RGBA", (tile_w + ghost + overhang + margin * 2, art + ghost + overhang + margin * 2), (0, 0, 0, 0))
		front_x, front_y = margin, margin + ghost
		if ghost:
			tile_at(img, margin + ghost, margin, tile_w, art, second, stripe, radius, 0.55)
		image = cover.convert("RGBA") if cover is not None else None
		tile_at(img, front_x, front_y, tile_w, art, first, stripe, radius, image=image)

		if chip:
			chip_h = px(CHIP_H)
			chip_w = max(chip_h, self.tauon.ddt.get_text_w(count_text, SMALL_FONT) + px(8))
			chip_x = front_x + tile_w + overhang - chip_w
			chip_y = front_y + art + overhang - chip_h
			chip_colour = ColourRGBA(228, 228, 228, 255) if dark else ColourRGBA(45, 45, 50, 255)
			chip_ink = ColourRGBA(35, 35, 39, 255) if dark else ColourRGBA(235, 235, 235, 255)
			paint(img, _rr_mask(img.size, (chip_x, chip_y, chip_x + chip_w, chip_y + chip_h), chip_h / 2), chip_colour)
			labels.append((count_text, chip_x + chip_w // 2, chip_y + chip_h // 2, SMALL_FONT, chip_ink, chip_colour))
		elif cover is None and not pending:
			# No cover: the count on the tile
			face = ColourRGBA(tile.r, tile.g, tile.b, 255)
			labels.append((count_text, front_x + stripe + art // 2, front_y + art // 2, COUNT_FONT, ink, face))
		self.finish(img, labels, -margin, -margin)

	def finish(self, img: Image.Image, labels: list, shift_x: int, shift_y: int) -> None:
		"""Upload the composed icon, drawn shifted so its content lines up with the cursor offset"""
		if self.texture is not None:
			sdl3.destroy_texture(self.texture)
		renderer = self.tauon.renderer
		self.texture = sdl3.create_texture_from_rgba(renderer, img.width, img.height, img.tobytes())
		sdl3.set_texture_blend_mode(self.texture, sdl3.SDL_BLENDMODE_BLEND)
		sdl3.set_texture_alpha_mod(self.texture, OPACITY)
		self.size = img.size
		self.labels = labels
		self.offset = (shift_x, shift_y)

	# --- Tracks

	def first_track(self) -> TrackClass | None:
		pctl = self.tauon.pctl
		for position in self.tauon.gui.shift_selection:
			if 0 <= position < len(pctl.default_playlist):
				return pctl.get_track(pctl.default_playlist[position])
		return None

	def formats(self) -> tuple[int, list[ColourRGBA], bool]:
		"""Track count, format colours (most common first), and whether the tracks
		span more than one artist or folder; cached per selection"""
		pctl = self.tauon.pctl
		selection = self.tauon.gui.shift_selection
		if not selection:
			return 0, [], False
		key = (pctl.active_playlist_viewing, len(selection), selection[0], selection[-1])
		if self.format_cache[0] == key:
			return self.format_cache[1]
		counts: dict[str, int] = {}
		artists: set[str] = set()
		folders: set[str] = set()
		for position in selection:
			if not 0 <= position < len(pctl.default_playlist):
				continue
			track = pctl.get_track(pctl.default_playlist[position])
			ext = track.file_ext
			# Network tracks show their stream's container, as in Track Info
			if ext in ("JELY", "TIDAL") and track.container:
				ext = track.container.upper()
			counts[ext] = counts.get(ext, 0) + 1
			artists.add(track.artist)
			folders.add(track.parent_folder_path)
		order = sorted(counts, key=counts.get, reverse=True)
		result = (
			len(selection), [self.tauon.formats.colours.get(ext, GREY) for ext in order[:3]],
			len(artists) > 1 or len(folders) > 1)
		self.format_cache = (key, result)
		return result

	def load_cover(self, track: TrackClass, cover_key: tuple[int, int]) -> None:
		with self.lock:
			if cover_key in self.loading:
				return
			self.loading.add(cover_key)
		threading.Thread(target=self.cover_worker, args=(track, cover_key), daemon=True).start()

	def cover_worker(self, track: TrackClass, cover_key: tuple[int, int]) -> None:
		cover = None
		art_gen = self.tauon.album_art_gen
		try:
			if art_gen.get_sources(track):
				size = cover_key[1]
				thumb = art_gen.save_thumb(track, (size, size), None, png=True, zoom=True)
				if isinstance(thumb, io.BytesIO):
					cover = Image.open(thumb).convert("RGB")
					cover.load()
		except Exception:
			logging.exception("Drag icon: couldn't load the cover")
		with self.lock:
			self.loading.discard(cover_key)
			self.covers[cover_key] = cover
			while len(self.covers) > COVER_CACHE:
				self.covers.popitem(last=False)
		self.tauon.gui.request_frame()
