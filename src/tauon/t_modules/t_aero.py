# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Candy Factory: an optional glass-and-gel skin in the Frutiger Aero style.

Everything here draws on top of Tauon's normal UI. t_main and t_custom call in
at a handful of points while prefs.aero is on, and otherwise nothing in this
module runs.

The look is the dusk variant of the Candy Factory concept:

- a sky painted from the playing album's colours, at a fifth of the window's
  logical size so that scaling it up does the blurring, with drifting light
  ribbons, blooms and bokeh;
- glass panels floating over it, frosted by sampling a pre-blurred copy of
  that sky at the panel's own position (no live blur), then tinted, given a
  sheen over their top and one-pixel rims;
- gel controls (orbs, tubes, rows) lit in the album's accent hue.

Dark, colourless covers get the Obsidian variant instead: a graphite sky,
smoked glass, black lacquer orbs and mercury gel, with one accent hue taken
from the cover's small bright highlights. `Aero.mono` eases between the two
(0 is dusk, 1 Obsidian), so every colour below is a blend of both.

Shapes with gradients are built as meshes: a rounded-rect outline cut into
convex cells along every gradient stop, so vertex colour interpolation
reproduces the gradient exactly. Rings, orbs and other radial pieces are
rasterised once per size with Pillow and cached.
"""

from __future__ import annotations

import colorsys
import functools
import hashlib
import io
import logging
import math
import random
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import TYPE_CHECKING

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from tauon.t_modules import t_native as sdl3
from tauon.t_modules.t_enums import GuiMode, PlayingState, TextAnchor
from tauon.t_modules.t_extra import ColourRGBA
from tauon.t_modules.t_waveform import Needles, normalise

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon

# Colour tuples are straight-alpha floats, 0-1
RGBA = tuple[float, float, float, float]


def _pixels(im: Image.Image):
	"""Pixel values; get_flattened_data needs Pillow 12.1+, getdata goes in Pillow 14."""
	get = getattr(im, "get_flattened_data", None)
	return get() if get else im.getdata()


def hsl(h: float, s: float, l: float, a: float = 1.0) -> RGBA:
	"""CSS hsl(): hue in degrees, saturation and lightness 0-1."""
	r, g, b = colorsys.hls_to_rgb((h % 360) / 360, l, s)
	return (r, g, b, a)


def _to_lin(c: float) -> float:
	return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _to_srgb(c: float) -> float:
	c = max(0.0, c)
	return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def _oklch(r: float, g: float, b: float) -> tuple[float, float, float]:
	r, g, b = _to_lin(r), _to_lin(g), _to_lin(b)
	l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
	m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
	s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
	L = 0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s
	a = 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s
	bb = 0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s
	return L, math.hypot(a, bb), math.degrees(math.atan2(bb, a)) % 360


def _oklch_linear(L: float, C: float, h: float) -> tuple[float, float, float]:
	a, b = C * math.cos(math.radians(h)), C * math.sin(math.radians(h))
	l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
	m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
	s = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
	return (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
		-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
		-0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)


def _from_oklch(L: float, C: float, h: float) -> tuple[float, float, float]:
	"""OKLCH to sRGB, giving up chroma (not lightness or hue) to stay in gamut."""
	def fits(c: float) -> bool:
		return all(-1e-4 <= v <= 1 + 1e-4 for v in _oklch_linear(L, c, h))
	if not fits(C):
		lo, hi = 0.0, C
		for _ in range(20):
			mid = (lo + hi) / 2
			if fits(mid):
				lo = mid
			else:
				hi = mid
		C = lo
	r, g, b = _oklch_linear(L, C, h)
	return (min(1.0, _to_srgb(r)), min(1.0, _to_srgb(g)), min(1.0, _to_srgb(b)))


def _interp(points: tuple, x: float) -> float:
	if x <= points[0][0]:
		return points[0][1]
	for (x0, y0), (x1, y1) in zip(points, points[1:]):
		if x <= x1:
			return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
	return points[-1][1]


# For an HSL lightness, the least perceived (OKLCH) lightness the liquid may
# have, and which way its hue leans (+ toward the nearest bright hue)
_LIFT_FLOOR = ((0.28, 0.50), (0.50, 0.72), (0.70, 0.87), (0.90, 0.97))
_LIFT_LEAN = ((0.28, -0.45), (0.50, 0.4), (0.70, 1.0))
_LIFT_DRIFT = 22.0


@functools.lru_cache(maxsize=2048)
def _lifted(h: float, s: float, l: float) -> tuple[float, float, float]:
	r, g, b = colorsys.hls_to_rgb((h % 360) / 360, l, s)
	if l < 0.25:
		return r, g, b
	L, C, hue = _oklch(r, g, b)
	floor = _interp(_LIFT_FLOOR, l)
	if L >= floor:
		return r, g, b
	# Dark hues (blue, red, violet) come up to the floor; their highlights
	# lean toward cyan or yellow, their shadows away, like lit glass
	bright = min((195.0, 100.0), key=lambda t: abs(((t - hue + 540) % 360) - 180))
	lack = (floor - L) / floor
	turn = ((bright - hue + 540) % 360) - 180
	amount = _LIFT_DRIFT * _interp(_LIFT_LEAN, l) * min(1.0, lack * 3)
	hue += max(-abs(amount), min(abs(amount), turn)) * (1 if amount >= 0 else -1)
	return _from_oklch(floor, C, hue)


def lifted_hsl(h: float, s: float, l: float, a: float = 1.0) -> RGBA:
	"""hsl(), except hues that would look dark at this lightness (blue, red,
	violet) are lifted to the brightness yellow or aqua have there."""
	r, g, b = _lifted(round(h % 360, 1), round(s, 3), round(l, 3))
	return (r, g, b, a)


def rgba8(r: int, g: int, b: int, a: float = 1.0) -> RGBA:
	return (r / 255, g / 255, b / 255, a)


def to_colour(c: RGBA) -> ColourRGBA:
	return ColourRGBA(round(c[0] * 255), round(c[1] * 255), round(c[2] * 255), round(c[3] * 255))


def _lerp(a: float, b: float, t: float) -> float:
	return a + (b - a) * t


def smoothstep(t: float) -> float:
	"""Eased 0..1 ramp, flat at both ends."""
	t = min(1.0, max(0.0, t))
	return t * t * (3 - 2 * t)


def mix(a: RGBA, b: RGBA, t: float) -> RGBA:
	if t <= 0:
		return a
	if t >= 1:
		return b
	return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t,
		a[2] + (b[2] - a[2]) * t, a[3] + (b[3] - a[3]) * t)


def _hue_lerp(a: float, b: float, t: float) -> float:
	return (a + (((b - a + 540) % 360) - 180) * t) % 360


def _stop_at(stops: list[tuple[float, RGBA]], t: float) -> RGBA:
	"""Colour of a CSS gradient at t, interpolated premultiplied like CSS."""
	if t <= stops[0][0]:
		return stops[0][1]
	if t >= stops[-1][0]:
		return stops[-1][1]
	for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
		if p0 <= t <= p1:
			k = 0.0 if p1 <= p0 else (t - p0) / (p1 - p0)
			a = _lerp(c0[3], c1[3], k)
			if a <= 0:
				return (c0[0], c0[1], c0[2], 0.0)
			r = _lerp(c0[0] * c0[3], c1[0] * c1[3], k) / a
			g = _lerp(c0[1] * c0[3], c1[1] * c1[3], k) / a
			b = _lerp(c0[2] * c0[3], c1[2] * c1[3], k) / a
			return (r, g, b, a)
	return stops[-1][1]


def _sky_stops(h1: float, h2: float, m: float) -> list[tuple[float, RGBA]]:
	"""The sky's base gradient: graphite, cool at the top and a hint warm at the
	floor. m blends toward Obsidian, the same sky with its colour eased out and a
	touch darker."""
	cool = _hue_lerp(h1, 215, m)
	return [
		(0.0, hsl(cool, _lerp(0.70, 0.10, m), _lerp(0.08, 0.05, m))),
		(0.55, hsl(cool, _lerp(0.65, 0.10, m), _lerp(0.15, 0.10, m))),
		(1.0, hsl(_hue_lerp(h2, 30, m), _lerp(0.55, 0.10, m), _lerp(0.20, 0.14, m)))]


def _bezier(x1: float, y1: float, x2: float, y2: float, t: float) -> float:
	"""CSS cubic-bezier timing function, solved for x = t."""
	if t <= 0:
		return 0.0
	if t >= 1:
		return 1.0
	lo, hi = 0.0, 1.0
	u = t
	for _ in range(24):
		u = (lo + hi) / 2
		x = 3 * (1 - u) ** 2 * u * x1 + 3 * (1 - u) * u * u * x2 + u ** 3
		if x < t:
			lo = u
		else:
			hi = u
	return 3 * (1 - u) ** 2 * u * y1 + 3 * (1 - u) * u * u * y2 + u ** 3


# -- convex mesh helpers -------------------------------------------------------

def rounded_poly(x: float, y: float, w: float, h: float,
		radii: tuple[float, float, float, float], seg: int | None = None) -> list[tuple[float, float]]:
	"""Outline of a rounded rect, clockwise from the top-left. radii is
	(top-left, top-right, bottom-right, bottom-left); each corner may also be
	an (rx, ry) pair for an elliptical corner. `seg` fixes the segments per
	corner."""
	pts: list[tuple[float, float]] = []
	corners = (
		(x, y, 180, 270, 1, 1),            # top-left: centre is +r,+r from corner
		(x + w, y, 270, 360, -1, 1),
		(x + w, y + h, 0, 90, -1, -1),
		(x, y + h, 90, 180, 1, -1),
	)
	for (cx, cy, a0, a1, sx, sy), rad in zip(corners, radii):
		rx, ry = rad if isinstance(rad, tuple) else (rad, rad)
		rx = max(0.0, min(rx, w / 2))
		ry = max(0.0, min(ry, h / 2))
		if rx < 0.5 or ry < 0.5:
			pts.append((cx, cy))
			continue
		ox, oy = cx + sx * rx, cy + sy * ry
		# Enough segments that a small cap (a 7px tube end) reads as round
		n = seg or max(6, min(16, round(max(rx, ry) / 1.2)))
		for i in range(n + 1):
			ang = math.radians(a0 + (a1 - a0) * i / n)
			pts.append((ox + math.cos(ang) * rx, oy + math.sin(ang) * ry))
	return pts


def split_poly(poly: list[tuple[float, float]], a: float, b: float, c: float) -> tuple[list, list]:
	"""Split a convex polygon by the line a*x + b*y = c into (below, above)."""
	lo: list[tuple[float, float]] = []
	hi: list[tuple[float, float]] = []
	n = len(poly)
	for i in range(n):
		p = poly[i]
		q = poly[(i + 1) % n]
		dp = a * p[0] + b * p[1] - c
		dq = a * q[0] + b * q[1] - c
		if dp <= 0:
			lo.append(p)
		if dp >= 0:
			hi.append(p)
		if (dp < 0 < dq) or (dq < 0 < dp):
			t = dp / (dp - dq)
			m = (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
			lo.append(m)
			hi.append(m)
	return (lo if len(lo) >= 3 else []), (hi if len(hi) >= 3 else [])


def cut_polys(polys: list[list], cuts: list[tuple[float, float, float]]) -> list[list]:
	for a, b, c in cuts:
		out = []
		for poly in polys:
			lo, hi = split_poly(poly, a, b, c)
			if lo:
				out.append(lo)
			if hi:
				out.append(hi)
		polys = out
	return polys


class Gradient:
	"""A CSS linear gradient over a box, as a colour function plus the lines
	its stops fall on (so a mesh can be cut there and stay exact)."""

	def __init__(self, box: tuple[float, float, float, float], angle: float,
			stops: list[tuple[float, RGBA]]) -> None:
		x, y, w, h = box
		rad = math.radians(angle)
		self.dx = math.sin(rad)
		self.dy = -math.cos(rad)
		length = abs(w * self.dx) + abs(h * self.dy)
		self.length = max(1e-6, length)
		cx, cy = x + w / 2, y + h / 2
		self.sx = cx - self.dx * length / 2
		self.sy = cy - self.dy * length / 2
		self.stops = stops
		# Identifies the gradient for Aero's mesh cache
		self.key = (box, angle, tuple(stops))

	def t(self, px: float, py: float) -> float:
		return ((px - self.sx) * self.dx + (py - self.sy) * self.dy) / self.length

	def __call__(self, px: float, py: float) -> RGBA:
		return _stop_at(self.stops, self.t(px, py))

	def cuts(self) -> list[tuple[float, float, float]]:
		out = []
		for p, _c in self.stops:
			# t = p  <=>  dx*x + dy*y = p*L + dx*sx + dy*sy
			out.append((self.dx, self.dy, p * self.length + self.dx * self.sx + self.dy * self.sy))
		return out


def vgrad(y: float, h: float, stops: list[tuple[float, RGBA]], x: float = 0.0, w: float = 1.0) -> Gradient:
	return Gradient((x, y, w, h), 180, stops)


# -- small raster helpers --------------------------------------------------------

_RADIAL_TEMPLATE: Image.Image | None = None


def _radial_l(size: tuple[int, int], cx: float, cy: float, rx: float, ry: float) -> Image.Image:
	"""'L' image of the normalised distance from (cx, cy): 0 at the centre,
	255 at the (rx, ry) ellipse and beyond."""
	global _RADIAL_TEMPLATE
	if _RADIAL_TEMPLATE is None:
		# Pillow's template reaches 255 at the corners (about 180 on the
		# inscribed circle); stretch it so the circle itself is 255
		_RADIAL_TEMPLATE = Image.radial_gradient("L").point(
			lambda v: min(255, round(v * 255 / 180.3)))
	out = Image.new("L", size, 255)
	bw, bh = max(1, round(rx * 2)), max(1, round(ry * 2))
	tpl = _RADIAL_TEMPLATE.resize((bw, bh), Image.Resampling.BILINEAR)
	out.paste(tpl, (round(cx - rx), round(cy - ry)))
	return out


def _subpixel_shift(img: Image.Image, size: tuple[int, int], fx: float, fy: float) -> Image.Image:
	"""`size` of img from (1, 1), moved right and down by fx, fy (0-1) with
	bilinear filtering, so a small image's contents glide rather than hop a
	whole pixel at a time. img needs a pixel of margin past `size`."""
	w, h = size
	return img.resize(size, Image.Resampling.BILINEAR, box=(1 - fx, 1 - fy, 1 - fx + w, 1 - fy + h))


def _map_stops(t_img: Image.Image, stops: list[tuple[float, RGBA]]) -> Image.Image:
	"""Colourise an 'L' parameter image through gradient stops."""
	luts = ([], [], [], [])
	for v in range(256):
		c = _stop_at(stops, v / 255)
		for i in range(4):
			luts[i].append(max(0, min(255, round(c[i] * 255))))
	return Image.merge("RGBA", [t_img.point(l) for l in luts])


def _stroke_outline(pts: list[tuple[float, float]], half: float) -> list[tuple[float, float]]:
	"""Outline of a polyline stroked `half` either side of it."""
	left: list[tuple[float, float]] = []
	right: list[tuple[float, float]] = []
	n = len(pts)
	for i in range(n):
		x0, y0 = pts[max(0, i - 1)]
		x1, y1 = pts[min(n - 1, i + 1)]
		dx, dy = x1 - x0, y1 - y0
		ln = math.hypot(dx, dy) or 1.0
		nx, ny = -dy / ln * half, dx / ln * half
		px, py = pts[i]
		left.append((px + nx, py + ny))
		right.append((px - nx, py - ny))
	return left + right[::-1]


_LUTS: dict[int, list[int]] = {}


def _lut(k: float) -> list[int]:
	"""A 256-entry table scaling a channel by k (for Image.point), cached
	at 1/1024 steps."""
	q = max(0, round(k * 1024))
	table = _LUTS.get(q)
	if table is None:
		k = q / 1024
		table = [min(255, round(v * k)) for v in range(256)]
		if len(_LUTS) > 4096:
			_LUTS.clear()
		_LUTS[q] = table
	return table


def _solid(size: tuple[int, int], c: RGBA, alpha: Image.Image) -> Image.Image:
	"""Colour c with alpha taken from an 'L' mask (scaled by c's own alpha)."""
	img = Image.new("RGBA", size, (round(c[0] * 255), round(c[1] * 255), round(c[2] * 255), 0))
	a = alpha.point(lambda v, k=c[3]: round(v * k))
	img.putalpha(a)
	return img


def _ellipse_mask(size: tuple[int, int], box: tuple[float, float, float, float], ss: int = 4) -> Image.Image:
	w, h = size
	big = Image.new("L", (w * ss, h * ss), 0)
	x0, y0, x1, y1 = box
	ImageDraw.Draw(big).ellipse([x0 * ss, y0 * ss, x1 * ss - 1, y1 * ss - 1], fill=255)
	return big.reduce(ss)


def _rr_mask(size: tuple[int, int], box: tuple[float, float, float, float], r: float, ss: int = 4) -> Image.Image:
	w, h = size
	big = Image.new("L", (w * ss, h * ss), 0)
	x0, y0, x1, y1 = box
	r = max(0.0, min(r, (x1 - x0) / 2, (y1 - y0) / 2))
	ImageDraw.Draw(big).rounded_rectangle(
		[x0 * ss, y0 * ss, x1 * ss - 1, y1 * ss - 1], radius=r * ss, fill=255)
	return big.reduce(ss)


def _shift(mask: Image.Image, dx: int, dy: int, fill: int = 0) -> Image.Image:
	out = Image.new("L", mask.size, fill)
	out.paste(mask, (dx, dy))
	return out


def _inset_shadow(mask: Image.Image, dx: float, dy: float, sigma: float) -> Image.Image:
	"""Coverage of a CSS inset box-shadow inside `mask`."""
	hole = _shift(mask, round(dx), round(dy))
	outside = ImageChops.invert(hole)
	if sigma > 0:
		outside = outside.filter(ImageFilter.GaussianBlur(sigma))
	return ImageChops.multiply(outside, mask)


def _outer_shadow(mask: Image.Image, dx: float, dy: float, sigma: float) -> Image.Image:
	sh = _shift(mask, round(dx), round(dy))
	if sigma > 0:
		sh = sh.filter(ImageFilter.GaussianBlur(sigma))
	return sh


def _mod(tex, r: int, g: int, b: int, a: int) -> None:
	"""Set a texture's colour and alpha mod. Never leaves both at their
	identity: SDL's software renderer takes a fast path for unmodulated
	blends that writes full alpha into a transparent render target, which
	turned every soft edge drawn into an offscreen widget into a black halo."""
	r, g, b, a = (max(0, min(255, v)) for v in (r, g, b, a))
	if r == 255 and g == 255 and b == 255 and a == 255:
		b = 254
	sdl3.set_texture_color_mod(tex, r, g, b)
	sdl3.set_texture_alpha_mod(tex, a)


class _Tex:
	__slots__ = ("tex", "w", "h", "cx", "cy", "pad")

	def __init__(self, tex, w: int, h: int, cx: int = 0, cy: int = 0, pad: int = 0) -> None:
		self.tex = tex
		self.w = w
		self.h = h
		self.cx = cx
		self.cy = cy
		self.pad = pad


class Aero:
	"""The Candy Factory skin. One instance lives on tauon.aero."""

	GUTTER = 8          # logical px between panels
	BOTTOM_GAP = 6      # and above the bottom bar (its glass reads as a wider gap)
	EDGE_GAP = 5        # logical px between the panels and the window edge
	RADIUS = 10         # panel corner radius
	TOP_H = 40          # top glass bar height (the panel's 30px row sits inside it)
	SKY_DIV = 5         # sky is painted at 1/SKY_DIV of the logical window size
	FROST_BLUR = 22     # backdrop-filter: blur(22px)
	FROST_SAT = 1.7     # backdrop-filter: saturate(1.7)
	FPS = 30            # the seek bar, bubbles, the spectrum
	FPS_AMBIENT = 60    # the sky's drift (it cross-fades between keyframes)
	SKY_KEY_RATE = 15   # sky keyframes per second while drifting
	SKY_KEY_RATE_FAST = 30  # and while the colours change
	FPS_FAST = 60       # colour transitions and the glint
	SHIMMER_SPEED = 170  # logical px per second along the seek tube
	# Ambient motion eases to a stop after this long unfocused or with nothing
	# playing, so an idle window stops redrawing
	IDLE_AFTER = 30.0
	WIND_DOWN = 4.0     # seconds to ease to a stop
	WIND_UP = 1.0       # and back to full speed

	# Dusk tokens from the concept
	TEXT = rgba8(232, 246, 255)
	# Secondary text: a neutral grey, tinted toward the accent by muted_for()
	MUTED = rgba8(160, 163, 168)
	MUTED_TINT = 0.12
	TINT = rgba8(6, 24, 42, 0.44)
	RIM = rgba8(180, 232, 255, 0.42)
	RIM_SOFT = rgba8(150, 215, 255, 0.12)
	EDGE = rgba8(0, 6, 14, 0.75)
	SHADOW = rgba8(0, 0, 0, 0.6)
	SHEEN_TOP = rgba8(190, 235, 255, 0.2)
	SHEEN_MID = rgba8(190, 235, 255, 0.03)
	SUNKEN = rgba8(0, 8, 18, 0.48)
	HOVER = rgba8(150, 220, 255, 0.08)
	SEL_TOP = rgba8(160, 225, 255, 0.22)
	SEL_BOT = rgba8(160, 225, 255, 0.07)
	SEL_EDGE = rgba8(160, 225, 255, 0.25)
	TAB = rgba8(160, 225, 255, 0.16)
	STAR = rgba8(170, 220, 255, 0.2)
	# Menus float over the panels, so their glass is deeper; a popup window
	# has no sky behind it and gets a solid pane instead
	MENU_TINT = rgba8(6, 20, 36, 0.66)
	MENU_SOLID = rgba8(20, 44, 66)
	# Deepens the frosted sky behind the search overlay
	SEARCH_VEIL = rgba8(2, 10, 22, 0.5)

	# Obsidian tokens, the same roles in graphite and smoke
	OBSIDIAN = {
		"TEXT": rgba8(238, 241, 245),
		"MUTED": rgba8(152, 155, 160),
		"TINT": rgba8(12, 13, 16, 0.54),
		"RIM": rgba8(232, 238, 248, 0.34),
		"RIM_SOFT": rgba8(220, 228, 240, 0.10),
		"EDGE": rgba8(0, 0, 0, 0.82),
		"SHADOW": rgba8(0, 0, 0, 0.72),
		"SHEEN_TOP": rgba8(235, 240, 250, 0.15),
		"SHEEN_MID": rgba8(235, 240, 250, 0.02),
		"SUNKEN": rgba8(0, 0, 0, 0.55),
		"HOVER": rgba8(255, 255, 255, 0.06),
		"SEL_TOP": rgba8(235, 240, 250, 0.17),
		"SEL_BOT": rgba8(235, 240, 250, 0.05),
		"SEL_EDGE": rgba8(235, 240, 250, 0.20),
		"TAB": rgba8(235, 240, 250, 0.12),
		"STAR": rgba8(235, 240, 250, 0.18),
		"MENU_TINT": rgba8(10, 11, 14, 0.72),
		"MENU_SOLID": rgba8(30, 32, 37),
		"SEARCH_VEIL": rgba8(0, 0, 0, 0.58),
	}

	DEFAULT_PALETTE = (200.0, 186.0, 196.0)
	# Obsidian's accent when a dark cover has no highlights to take one from
	ICE = 205.0
	# A cover is "dark" (Obsidian on Auto) below these mean HSL values
	DARK_SAT = 0.16
	DARK_LIGHT = 0.24
	DARK_LIGHT_SAT = 0.30

	VARIANT_AUTO = 0
	VARIANT_DUSK = 1
	VARIANT_OBSIDIAN = 2

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.gui = tauon.gui
		self.prefs = tauon.prefs
		self.renderer = tauon.renderer
		self.inp = tauon.inp

		# Palette: hues in degrees, eased toward the target
		self.h1, self.h2, self.acc = self.DEFAULT_PALETTE
		self.target = self.DEFAULT_PALETTE
		# Obsidian: how far in (0-1), and its accent hue
		self.mono = 0.0
		self.oacc = self.ICE
		self.art_dark = False
		self.target_oacc = self.ICE
		self._mono_applied: int | None = None
		self._colours = None
		self._muted_applied: ColourRGBA | None = None
		# The class constants are the dusk tokens; the instance's own copies
		# are the blend that is drawn with
		self._dusk = {name: getattr(type(self), name) for name in self.OBSIDIAN}
		self._tokens_mono = -1.0
		self._update_tokens()
		self._palette_key = None
		# Palettes by track key, and by art identity so tracks sharing a cover share the work
		self._palette_cache: dict = {}
		self._art_palettes: dict = {}
		self._palette_lock = threading.Lock()
		self._palette_results: list[tuple] = []

		# Sky
		self.sky_t = 0.0
		self._last = time.monotonic()
		# Ambient motion's speed (0-1) and the clock it drives
		self.motion_speed = 1.0
		self.motion_clock = 0.0
		self._sky_clock = 0.0  # motion_clock when the sky last moved
		self._motion_t = self._last
		self._unfocused_since: float | None = None
		self._idle_since: float | None = None
		# Two keyframes, each [sky texture, frost texture]: the sky shown is A
		# cross-faded into B, while the next keyframe paints on a thread
		self._key_a: list | None = None
		self._key_b: list | None = None
		self._blend_start = 0.0
		self._blend_len = 1.0
		self._sky_size = (0, 0)
		self._sky_dirty = True
		self._sky_gen = 0
		self._sky_job: threading.Thread | None = None
		self._sky_job_result: tuple | None = None
		self._sky_job_lock = threading.Lock()
		self._sprite: _Tex | None = None
		self._sky_drawn_key = None
		# The sky and frost from GLSL on the OpenGL renderer, straight into
		# _key_b every frame the sky moves (no keyframes); None: not tried yet
		self.gpu_sky_enabled = True
		self._gpu_sky: bool | None = None
		self._sky_mode_logged: str | None = None
		rnd = random.Random(7)
		self.parts = [
			{"x": rnd.random(), "y": rnd.random(), "r": 8 + rnd.random() ** 2 * 46,
			"vy": 6 + rnd.random() * 16, "ph": rnd.random() * 6.28, "a": 0.25 + rnd.random() * 0.6}
			for _ in range(30)]

		# Glint (a light sweep across every panel on track change)
		self.glint_start = -10.0
		self._glints: list = []
		self._due = 0.0
		self._refresh_hz = 60.0
		self._refresh_checked = -10.0
		self._raster_spent = 0.0
		self.palette_moving = False
		# The playing row's gel is drawn under the cached tracklist each frame
		# (so it follows a colour change without re-rendering the list)
		self.playing_rows: list[tuple[float, float, float, float]] = []
		# Off until the first palette is in, so start-up doesn't glint
		self._glint_armed = False
		self.panel_index = 0

		# Caches
		# Built meshes by their inputs, in two generations: hits move to the
		# current one, and the old one is dropped when the current fills
		self._meshes: dict = {}
		self._meshes_old: dict = {}
		self._rings: dict = {}
		self._soft: OrderedDict = OrderedDict()
		self._orbs: OrderedDict = OrderedDict()
		self._misc: dict = {}

		# Seek tube furniture
		self.bubbles: list[dict] = []
		self._bubble_next = 0.0

		# Side-panel spectrum
		self.spec_vals = [0.0] * 24
		self.spec_peaks = [0.0] * 24

		# The play orb's liquid: 0 empty, 1 full; slosh is how much its
		# surface rocks (while the level moves)
		self.fill = 0.0
		self._fill_v = 0.0
		self._catching = False
		self._slosh = 0.0

		# Layered frames: the sky and the glass panels go to `backdrop`, the rest
		# to the main texture, so a frame that only moves the sky (and the
		# bottom bar) can reuse everything else. See render_skin_frame()
		self.skin_frames = True   # off: every frame is a full one (for comparisons)
		self.backdrop = None
		self._backdrop_size = 0
		self.layered = False
		self._in_backdrop = False
		self._replaying = False
		# Panels and live regions of the last full frame, replayed by skin frames
		self._panels_drawn: list = []
		self._live: list = []
		self._live_depth = 0
		self._skin_due = 0.0
		# When the live regions asked to be redrawn (None: they're up to date)
		self._live_due: float | None = None
		# What the backdrop shows, so a skin frame can leave a still one alone
		self._backdrop_sig = None
		self._frame_size = (0, 0)
		# The last full frame drew frosted sky into its content (a menu, dialog
		# or tip), which a skin frame would leave behind the moving sky
		self.content_frost = False

		# Header rect for things drawn onto the top glass from outside it
		self.header_rect: tuple[int, int, int, int] | None = None
		# The compact playback panel's stand-in while the skin is on
		self.compact_bar = AquaBar(tauon)

	# -- state ------------------------------------------------------------------

	@property
	def enabled(self) -> bool:
		return bool(self.prefs.aero)

	@property
	def active(self) -> bool:
		return bool(self.prefs.aero) and self.gui.mode == GuiMode.MAIN

	def s(self, v: float) -> float:
		return v * self.gui.scale

	def si(self, v: float) -> int:
		return round(v * self.gui.scale)

	def reset(self) -> None:
		"""Drop every texture (render targets were reset, or the scale changed)."""
		self._meshes.clear()
		self._meshes_old.clear()
		for t in list(self._rings.values()):
			sdl3.destroy_texture(t.tex)
		self._rings.clear()
		for t in list(self._soft.values()):
			sdl3.destroy_texture(t.tex)
		self._soft.clear()
		for t in list(self._orbs.values()):
			sdl3.destroy_texture(t.tex)
		self._orbs.clear()
		for t in list(self._misc.values()):
			if isinstance(t, _Tex):
				sdl3.destroy_texture(t.tex)
		self._misc.clear()
		self._drop_sky_keys()
		self._sky_size = (0, 0)
		if self._gpu_sky and sdl3.gl_sky_release is not None:
			sdl3.gl_sky_release()
		self._gpu_sky = None
		if self._sprite is not None:
			sdl3.destroy_texture(self._sprite.tex)
			self._sprite = None
		self._sky_dirty = True
		if self.backdrop is not None:
			sdl3.destroy_texture(self.backdrop)
			self.backdrop = None
		self._frame_size = (0, 0)

	# -- colours applied to the theme -------------------------------------------

	PANEL_COLOURS = (
		"top_panel_background", "bottom_panel_colour", "side_panel_background",
		"playlist_panel_background", "gallery_background", "lyrics_panel_background",
		"queue_background", "playlist_box_background", "artist_bio_background",
		"column_bar_background", "tab_background", "tab_background_active",
		"tab_highlight", "art_box", "vis_bg",
	)

	def _update_tokens(self) -> None:
		m = self.mono
		if abs(m - self._tokens_mono) >= 1e-4:
			self._tokens_mono = m
			for name, obs in self.OBSIDIAN.items():
				setattr(self, name, mix(self._dusk[name], obs, m))
		self.MUTED = self.muted_for(self.acc, self.oacc, m)

	def muted_for(self, acc: float, oacc: float, m: float) -> RGBA:
		"""The secondary text grey with a little of the accent mixed in."""
		grey = mix(self._dusk["MUTED"], self.OBSIDIAN["MUTED"], m)
		tint = mix(hsl(acc, 0.7, 0.62), hsl(oacc, 0.7, 0.62), m)
		return mix(grey, tint, self.MUTED_TINT)

	def apply_colours(self, colours) -> None:
		"""Make the panels see-through and recolour text to the skin's
		palette. Called after every theme (re)load while the skin is on."""
		self._colours = colours
		self._mono_applied = round(self.mono)
		glass = ColourRGBA(10, 26, 42, 0)
		for name in self.PANEL_COLOURS:
			if getattr(colours, name, None) is None:
				continue
			# A fresh object per name: several names can alias one colour, and
			# every one of them has to stop pointing at the opaque original
			setattr(colours, name, ColourRGBA(glass.r, glass.g, glass.b, 0))
		colours.column_colours = {}
		colours.column_colours_playing = {}
		colours.lm = False
		self._apply_text_colours(colours)

	def _apply_text_colours(self, colours) -> None:
		"""Text and the theme-drawn bits, for the variant mostly showing."""
		obs = self._mono_applied == 1
		d = self._dusk
		text = to_colour(self.OBSIDIAN["TEXT"] if obs else d["TEXT"])
		muted_rgba = self.muted_for(self.target[2], self.target_oacc, 1.0 if obs else 0.0)
		muted = to_colour(muted_rgba)
		self._muted_applied = muted
		acc = to_colour(hsl(self.target_oacc, 0.85, 0.62)) if obs else ColourRGBA(90, 200, 240, 255)

		def put(name: str, c: ColourRGBA) -> None:
			if hasattr(colours, name):
				setattr(colours, name, ColourRGBA(c.r, c.g, c.b, c.a))

		# time_text is the playing row's duration (the theme's "time playing")
		for name in ("title_text", "title_playing", "album_text", "album_playing",
				"artist_playing", "index_playing", "time_text", "time_playing", "bar_title_text", "column_bar_text",
				"side_bar_line1", "tab_text_active", "folder_title", "status_text_over",
				"menu_text", "box_text", "box_title_text", "box_input_text", "message_box_text",
				"box_button_text", "box_button_text_highlight"):
			put(name, text)
		for name in ("artist_text", "index_text", "side_bar_line2", "tab_text",
				"status_text_normal", "playlist_text_missing", "box_text_label", "box_sub_text"):
			put(name, muted)
		# Outlines a dialog still draws itself (most fields are sunken glass)
		put("box_text_border", ColourRGBA(225, 232, 242, 40) if obs else ColourRGBA(150, 215, 255, 48))
		solid = self.OBSIDIAN["MENU_SOLID"] if obs else d["MENU_SOLID"]
		put("menu_icons", ColourRGBA(text.r, text.g, text.b, 62))
		put("menu_text_disabled", to_colour(mix(muted_rgba, solid, 0.45)))
		put("folder_line", ColourRGBA(225, 232, 242, 22) if obs else ColourRGBA(150, 215, 255, 26))
		put("row_playing_highlight", ColourRGBA(0, 0, 0, 0))
		put("row_select_highlight", ColourRGBA(0, 0, 0, 0))
		put("star_line", to_colour(self.OBSIDIAN["STAR"] if obs else rgba8(170, 220, 255, 0.2)))
		put("star_line_playing", ColourRGBA(255, 255, 255, 120))
		put("media_buttons_off", muted)
		put("media_buttons_over", text)
		put("media_buttons_active", text)
		put("mode_button_off", muted)
		put("mode_button_over", text)
		put("mode_button_active", text)
		put("corner_button", muted)
		put("corner_button_active", text)
		put("window_frame", to_colour(self.OBSIDIAN["EDGE"] if obs else d["EDGE"]))
		put("window_button_icon_off", muted)
		put("window_buttons_icon_over", text)
		# The close capsule is red gel: its cross stays white
		put("window_button_x_off", ColourRGBA(255, 255, 255, 230))
		put("window_button_x_on", ColourRGBA(255, 255, 255, 255))
		put("vis_colour", ColourRGBA(225, 232, 242, 255) if obs else ColourRGBA(120, 220, 255, 255))
		put("scroll_colour", ColourRGBA(225, 232, 242, 97) if obs else ColourRGBA(80, 170, 220, 140))
		sunken = to_colour(self.OBSIDIAN["SUNKEN"] if obs else d["SUNKEN"])
		put("seek_bar_background", sunken)
		put("volume_bar_background", sunken)
		put("seek_bar_fill", acc)
		put("volume_bar_fill", acc)
		put("bar_time", muted)

	def backdrop_tone(self) -> ColourRGBA:
		"""Roughly what shows through a glass panel: the middle of the frosted
		sky under the panel tint. Text derived from the background uses it,
		since the panel colours themselves are transparent."""
		h1, h2, _acc = self.target
		m = 1.0 if self._mono_applied == 1 else 0.0
		# Hue and saturation from the middle of the painted gradient. Halfway between the sky
		# and horizon hues on the wheel can be a colour the sky never shows (blue and orange
		# meet at green). Lightness stays above the gradient's, for the blooms over it
		mid = _stop_at(_sky_stops(h1, h2, m), 0.5)
		hue, _l, saturation = colorsys.rgb_to_hls(mid[0], mid[1], mid[2])
		sky = hsl(hue * 360, saturation, _lerp(0.24, 0.14, m))
		tint = self.OBSIDIAN["TINT"] if m else self._dusk["TINT"]
		c = mix(sky, (tint[0], tint[1], tint[2], 1.0), tint[3])
		return to_colour((c[0], c[1], c[2], 1.0))

	def _sync_text_colours(self) -> None:
		"""Swap the theme's text colours as the blend crosses the middle (the
		tracklist is a cached texture, so it is redrawn once, not per step)."""
		side = round(self.mono)
		if side == self._mono_applied or self._colours is None:
			return
		self._mono_applied = side
		self._apply_text_colours(self._colours)
		self.gui.request_tracklist_redraw()

	# -- palette ------------------------------------------------------------------

	def _poll_palette(self) -> None:
		pctl = self.tauon.pctl
		track = pctl.playing_object()
		if track is None:
			track = pctl.show_object() if hasattr(pctl, "show_object") else None
		# Per track: a folder of singles can have a cover per song
		key = (track.index, track.art_url_key) if track is not None else None
		if key != self._palette_key:
			self._palette_key = key
			if key in self._palette_cache:
				self._set_target(self._palette_cache[key])
			elif track is None:
				self._set_target(self._default_entry())
			else:
				threading.Thread(target=self._palette_worker, args=(track, key), daemon=True).start()
		with self._palette_lock:
			results = self._palette_results
			self._palette_results = []
		for rkey, pal in results:
			self._palette_cache[rkey] = pal
			if rkey == self._palette_key:
				self._set_target(pal)
				self.gui.request_frame()

	def _default_entry(self) -> tuple:
		return (*self.DEFAULT_PALETTE, False, self.ICE)

	def _set_target(self, entry: tuple) -> None:
		"""entry: (sky hue, horizon hue, accent hue, dark art, Obsidian accent)."""
		# The glint marks a change of colours (not a new track from the same art)
		previous = (*self.target, self.art_dark, self.target_oacc)
		if self._glint_armed and tuple(entry) != previous:
			self.glint_start = time.monotonic()
		self._glint_armed = True
		old_tone = self.backdrop_tone()
		self.target = entry[:3]
		self.art_dark = entry[3]
		self.target_oacc = entry[4]
		# The theme's secondary text follows the new accent (the tracklist is
		# cached, so only when it actually changes)
		if self._colours is not None and self.enabled:
			obs = 1.0 if self._mono_applied == 1 else 0.0
			if to_colour(self.muted_for(self.target[2], self.target_oacc, obs)) != self._muted_applied:
				self._apply_text_colours(self._colours)
				self.gui.request_tracklist_redraw()
			elif self.backdrop_tone() != old_tone:
				# Dimmed title brackets are derived from it
				self.gui.request_tracklist_redraw()

	def target_mono(self) -> float:
		variant = self.prefs.aero_variant
		if variant == self.VARIANT_OBSIDIAN:
			return 1.0
		if variant == self.VARIANT_DUSK:
			return 0.0
		return 1.0 if self.art_dark else 0.0

	def _palette_worker(self, track, key) -> None:
		pal = self._default_entry()
		try:
			art = self.tauon.album_art_gen
			sources = art.get_sources(track)
			if sources:
				offset = art.get_offset(track.fullpath, sources)
				source = sources[offset]
				raw = None
				if source[0] == 1:
					# Embedded: identify by content, so an album's tracks match
					pic = art.get_embed(track)
					if pic:
						art_id = (1, hashlib.blake2b(pic, digest_size=16).digest())
						raw = io.BytesIO(pic)
					else:
						art_id = None
				else:
					art_id = (source[0], source[1])
				cached = self._art_palettes.get(art_id) if art_id is not None else None
				if cached is not None:
					pal = cached
				else:
					if raw is None and art_id is not None:
						raw = art.get_source_raw(offset, sources, track)
					if raw is not None:
						im = Image.open(raw)
						im.draft("RGB", (100, 100))
						im = im.convert("RGB")
						im.thumbnail((100, 100))
						hues = self.palette_from_image(im)
						dark, highlight = self.art_stats(im)
						if highlight is not None:
							oacc = highlight
						else:
							# Forced Obsidian on colourful art keeps the album's accent
							oacc = self.ICE if dark else hues[2]
						pal = (*hues, dark, oacc)
						raw.close()
						self._art_palettes[art_id] = pal
		except Exception:
			logging.exception("Candy Factory: could not read art colours")
		with self._palette_lock:
			self._palette_results.append((key, pal))
		self.gui.request_frame()

	@classmethod
	def palette_from_image(cls, im: Image.Image) -> tuple[float, float, float]:
		"""(sky hue, horizon hue, accent hue) from album art."""
		im = im.convert("RGB")
		im.thumbnail((40, 40))
		bins = [0.0] * 36
		sat_bins = [0.0] * 36
		total = 0.0
		for r, g, b in _pixels(im):
			h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
			v = max(r, g, b) / 255
			chroma = (max(r, g, b) - min(r, g, b)) / 255
			if v < 0.12 or chroma < 0.06:
				continue
			w = chroma * (0.4 + v)
			i = int(h * 36) % 36
			bins[i] += w
			sat_bins[i] += w * chroma * chroma
			total += w
		if total < 2:
			return cls.DEFAULT_PALETTE
		smooth = [bins[i - 1] * 0.25 + bins[i] * 0.5 + bins[(i + 1) % 36] * 0.25 for i in range(36)]

		def centre(i: int) -> float:
			# Weighted mean hue around bin i
			sx = sy = 0.0
			for j in (i - 1, i, i + 1):
				ang = math.radians((j % 36) * 10 + 5)
				wgt = bins[j % 36]
				sx += math.cos(ang) * wgt
				sy += math.sin(ang) * wgt
			return math.degrees(math.atan2(sy, sx)) % 360

		first = max(range(36), key=lambda i: smooth[i])
		h1 = centre(first)
		second = None
		best = 0.0
		for i in range(36):
			dist = min(abs(i - first), 36 - abs(i - first))
			if dist >= 3 and smooth[i] > best:
				best = smooth[i]
				second = i
		if second is not None and best > smooth[first] * 0.12:
			h2 = centre(second)
		else:
			h2 = (h1 - 18) % 360
		acc_bin = max(range(36), key=lambda i: sat_bins[i - 1] * 0.25 + sat_bins[i] * 0.5 + sat_bins[(i + 1) % 36] * 0.25)
		acc = centre(acc_bin)
		# A warm accent on a cool sky (or the reverse) reads as a clash in the
		# gel; keep the accent near the sky unless it dominates the art
		if min(abs(acc - h1), 360 - abs(acc - h1)) > 60 and smooth[acc_bin] < smooth[first] * 0.6:
			acc = h1
		return (h1, h2, acc)

	@classmethod
	def art_stats(cls, im: Image.Image) -> tuple[bool, float | None]:
		"""(dark, highlight hue) for album art.

		Dark: the 40px thumbnail's mean HSL saturation and lightness fall
		under the Obsidian rule. Highlight: the main hue among the bright,
		saturated pixels of a finer 100px sample (lit windows, a neon sign;
		at 40px they blur into grey), or None when there are too few."""
		im = im.convert("RGB")
		small = im.copy()
		small.thumbnail((40, 40))
		ss = ll = 0.0
		n = 0
		for r, g, b in _pixels(small):
			mx = max(r, g, b)
			mn = min(r, g, b)
			l = (mx + mn) / 510
			n += 1
			ll += l
			# Under 6 levels of chroma is compression noise in the blacks,
			# where HSL saturation would read it as vivid
			if mx - mn >= 6:
				ss += (mx - mn) / 255 / max(1e-6, 1 - abs(2 * l - 1))
		if n == 0:
			return False, None
		sat = ss / n
		light = ll / n
		dark = sat < cls.DARK_SAT or (light < cls.DARK_LIGHT and sat < cls.DARK_LIGHT_SAT)

		fine = im.copy()
		fine.thumbnail((100, 100))
		bins = [0.0] * 36
		count = 0
		for r, g, b in _pixels(fine):
			mx = max(r, g, b)
			mn = min(r, g, b)
			if mx == mn:
				continue
			l = (mx + mn) / 510
			s = (mx - mn) / 255 / max(1e-6, 1 - abs(2 * l - 1))
			if s > 0.4 and l > 0.12:
				h = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)[0]
				bins[int(h * 36) % 36] += s * l
				count += 1
		if count < 4:
			return dark, None
		# The strongest hue, not the mean: red and blue lights mustn't average
		# to magenta
		smooth = [bins[i - 1] * 0.25 + bins[i] * 0.5 + bins[(i + 1) % 36] * 0.25 for i in range(36)]
		peak = max(range(36), key=lambda i: smooth[i])
		sx = sy = 0.0
		for j in (peak - 1, peak, peak + 1):
			ang = math.radians((j % 36) * 10 + 5)
			sx += math.cos(ang) * bins[j % 36]
			sy += math.sin(ang) * bins[j % 36]
		return dark, math.degrees(math.atan2(sy, sx)) % 360

	def _step_palette(self, dt: float) -> bool:
		k = 1 - math.exp(-dt * 3.2)
		moving = False
		target = (*self.target, self.target_oacc)
		cur = [self.h1, self.h2, self.acc, self.oacc]
		for i in range(4):
			d = ((target[i] - cur[i] + 540) % 360) - 180
			if abs(d) > 0.3:
				cur[i] = (cur[i] + d * k) % 360
				moving = True
			else:
				cur[i] = target[i]
		self.h1, self.h2, self.acc, self.oacc = cur
		# Obsidian fades in over the same second the hues take
		tm = self.target_mono()
		dm = tm - self.mono
		if abs(dm) > 0.004:
			self.mono += dm * k
			moving = True
		else:
			self.mono = tm
		self._update_tokens()
		self._sync_text_colours()
		return moving

	# -- frame ----------------------------------------------------------------------

	def motion(self) -> bool:
		"""Whether ambient motion is running, at any speed."""
		self._step_motion(time.monotonic())
		return self.motion_speed > 0

	def _window_focused(self) -> bool:
		window = getattr(self.tauon, "t_window", None)
		return window is None or bool(sdl3.get_window_flags(window) & sdl3.SDL_WINDOW_INPUT_FOCUS)

	def motion_idle(self, now: float) -> bool:
		"""Unfocused, or with nothing playing, for IDLE_AFTER seconds."""
		focused = self._window_focused()
		playing = self.tauon.pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM)
		if focused:
			if self._unfocused_since is not None and not playing:
				# Refocusing wakes it; with nothing playing it winds down again later
				self._idle_since = now
			self._unfocused_since = None
		elif self._unfocused_since is None:
			self._unfocused_since = now
		if playing:
			self._idle_since = None
		elif self._idle_since is None:
			self._idle_since = now
		return any(
			since is not None and now - since > self.IDLE_AFTER
			for since in (self._unfocused_since, self._idle_since))

	def _step_motion(self, now: float) -> None:
		"""Ease motion_speed toward running or stopped, and advance motion_clock by it."""
		dt = min(0.1, max(0.0, now - self._motion_t))
		self._motion_t = now
		if not self.prefs.aero_motion or self.gui.lowered:
			self.motion_speed = 0.0
			return
		before = self.motion_speed
		if self.motion_idle(now):
			speed = max(0.0, before - dt / self.WIND_DOWN)
		else:
			speed = min(1.0, before + dt / self.WIND_UP)
		self.motion_speed = speed
		self.motion_clock += dt * (before + speed) / 2

	def _sky_advance(self) -> float:
		"""Motion clock time since the sky last moved. The seek tube and play orb
		also step the clock mid-frame, so a delta around this frame's own step
		alone would lose their share and slow the sky."""
		advance = self.motion_clock - self._sky_clock
		self._sky_clock = self.motion_clock
		return advance

	def begin_frame(self, paint: bool = True) -> None:
		"""Advance time, ease the palette and draw the sky (unless not `paint`:
		then the keyframes are only brought up to date). Call at the start
		of every main-mode frame while the skin is active."""
		now = time.monotonic()
		dt = min(0.1, max(0.0, now - self._last))
		self._last = now
		self._raster_spent = 0.0
		self._poll_palette()
		moving = self._step_palette(dt)
		filling = self._step_fill(dt)
		# Ambient motion, slowed by its speed as it winds down
		animate = self.motion()
		advance = self._sky_advance()
		if animate:
			self.sky_t += advance
			for p in self.parts:
				p["y"] -= p["vy"] * advance / max(1, self.tauon.window_size[1] / self.gui.scale)
				if p["y"] < -0.1:
					p["y"] = 1.1
					p["x"] = random.random()
			self._sky_dirty = True
		if moving:
			self._sky_dirty = True
		glinting = now - self.glint_start < 1.6
		self.panel_index = 0
		self._glints = []
		self.palette_moving = moving
		if paint:
			self.draw_sky()
		else:
			self._prepare_sky()
		# The sky keeps moving between keyframes (a cross-fade), so drift and
		# colour changes both run at the fast rate. A colour change or glint
		# touches the content too; the sky, and the orb and bubbles while they
		# sit in a live region (the bottom bar), are redrawn by skin frames
		bar_live = bool(self._live)
		if moving or glinting or (filling and not bar_live):
			self.schedule(self.FPS_AMBIENT, skin=False)
		elif animate or filling or self.sky_settling():
			self.schedule(self.FPS_AMBIENT, skin=True, live=filling)
		elif self.bubbles:
			self.schedule(self.FPS, skin=bar_live, live=True)

	def schedule(self, fps: float, skin: bool | None = None, live: bool | None = None) -> None:
		"""Ask for the next frame of an animation running at about `fps`, unless
		one is already due by then. A skin frame (`skin`, by default whether a
		live region is drawing) redraws only the sky, panels and, when `live`
		(the same default) asked for them, the live regions."""
		if skin is None:
			skin = self._live_depth > 0
		if live is None:
			live = self._live_depth > 0
		interval = self.frame_interval(fps)
		now = time.monotonic()
		due = now + interval
		if live and (self._live_due is None or due < self._live_due):
			self._live_due = due
		if skin:
			if now < self._skin_due <= due + 0.002 or now < self._due <= due + 0.002:
				return
			self._skin_due = due
			self.gui.delay_skin_frame(interval)
			return
		if now < self._due <= due + 0.002:
			return
		self._due = due
		self.gui.delay_frame(interval)

	# -- layered frames ----------------------------------------------------------------

	def _backdrop_tex(self):
		size = self.gui.max_window_tex
		if self.backdrop is None or self._backdrop_size != size:
			if self.backdrop is not None:
				sdl3.destroy_texture(self.backdrop)
			self.backdrop = sdl3.create_texture(
				self.renderer, sdl3.SDL_PIXELFORMAT_ARGB8888, sdl3.SDL_TEXTUREACCESS_TARGET, size, size)
			sdl3.set_texture_blend_mode(self.backdrop, sdl3.SDL_BLENDMODE_NONE)
			self._backdrop_size = size
		return self.backdrop

	def begin_main_frame(self, main_texture, layered: bool, preset_panels: bool) -> None:
		"""Start a full main-mode frame: the sky and (standard layout) panels.
		`layered` puts them on the backdrop, leaving the main texture clear
		for the content; compose() puts the two together."""
		self.layered = layered
		if layered:
			sdl3.set_render_target(self.renderer, self._backdrop_tex())
			self._in_backdrop = True
		# The live regions draw in this frame (begin_frame may ask for them again)
		self._live_due = None
		self.begin_frame()
		self._backdrop_sig = self.sky_signature() if layered else None
		# begin_frame read the last frame's live regions; this frame records its own
		self._live = []
		self._panels_drawn = []
		self.content_frost = False
		if preset_panels:
			self.draw_preset_panels()
		if layered:
			self._in_backdrop = False
			sdl3.set_render_target(self.renderer, main_texture)
		self._frame_size = (self.tauon.window_size[0], self.tauon.window_size[1])

	@contextmanager
	def _backdrop_target(self):
		"""Draw on the backdrop while layered (panels laid down from inside the
		content, as the custom layout does)."""
		if not self.layered or self._in_backdrop:
			was = self._in_backdrop
			self._in_backdrop = True
			try:
				yield
			finally:
				self._in_backdrop = was
			return
		prev = sdl3.get_render_target(self.renderer)
		sdl3.set_render_target(self.renderer, self.backdrop)
		self._in_backdrop = True
		try:
			yield
		finally:
			self._in_backdrop = False
			sdl3.set_render_target(self.renderer, prev)

	def live(self, rect, draw) -> None:
		"""Draw a region that animates on its own (`draw()`), and keep it for
		skin frames to redraw in the cached content. Nothing else may draw over
		`rect` in a frame that allows skin frames."""
		self._live.append((rect, draw))
		self._live_depth += 1
		try:
			draw()
		finally:
			self._live_depth -= 1

	def skin_frame_ready(self) -> bool:
		"""Whether the last full frame's content can stand for this one."""
		tauon = self.tauon
		return (
			self.active and self.layered and self.backdrop is not None
			and self.gui.mode == GuiMode.MAIN and not self.content_frost
			and self._frame_size == (tauon.window_size[0], tauon.window_size[1])
			and self._backdrop_size == self.gui.max_window_tex)

	def render_skin_frame(self, main_texture) -> bool:
		"""A frame that moves only the sky: redraw the backdrop (sky, the last
		full frame's panels) if it changed, and the live regions in the cached
		content if they asked. False when neither needed it."""
		r = self.renderer
		self.begin_frame(paint=False)
		sig = self.sky_signature()
		changed = sig != self._backdrop_sig
		if changed:
			self._backdrop_sig = sig
			sdl3.set_render_target(r, self.backdrop)
			self._in_backdrop = True
			self._replaying = True
			try:
				self.draw_sky()
				self.panel_index = 0
				for rect, tall, sheen_h in self._panels_drawn:
					self.panel(rect, tall=tall, sheen_h=sheen_h)
			finally:
				self._replaying = False
				self._in_backdrop = False
		# Glints belong to full frames
		self._glints = []
		now = time.monotonic()
		# Due half a refresh early, as frames are (frame_interval)
		if self._live and self._live_due is not None and now >= self._live_due - 0.5 / self._refresh_hz:
			changed = True
			self._live_due = None
			sdl3.set_render_target(r, main_texture)
			fields = self.tauon.fields.field_array
			n_fields = len(fields)
			# A hover tip asked for here would show (or linger) at the next full
			# frame without the bar having asked for it there
			tips = [t for t in (getattr(self.tauon, "tool_tip", None), getattr(self.tauon, "tool_tip2", None))
				if t is not None]
			called = [t.called for t in tips]
			for rect, draw in self._live:
				x, y, w, h = rect
				sdl3.set_render_clip_rect(r, None)
				sdl3.set_render_draw_blend_mode(r, sdl3.SDL_BLENDMODE_NONE)
				sdl3.set_render_draw_color(r, 0, 0, 0, 0)
				sdl3.render_fill_rect(r, sdl3.FRect(x, y, w, h))
				sdl3.set_render_draw_blend_mode(r, sdl3.SDL_BLENDMODE_BLEND)
				self._live_depth += 1
				try:
					draw()
				finally:
					self._live_depth -= 1
			# Its hover fields are already registered from the full frame
			del fields[n_fields:]
			for t, c in zip(tips, called):
				t.called = c
		sdl3.set_render_target(r, None)
		return changed

	def compose(self, main_texture, rect) -> None:
		"""Put the frame on the current target: the backdrop, then the content
		(premultiplied: it was drawn onto a clear texture)."""
		r = self.renderer
		sdl3.render_texture(r, self.backdrop, None, rect)
		sdl3.set_texture_blend_mode(main_texture, sdl3.SDL_BLENDMODE_BLEND_PREMULTIPLIED)
		sdl3.render_texture(r, main_texture, None, rect)
		sdl3.set_texture_blend_mode(main_texture, sdl3.SDL_BLENDMODE_BLEND)

	def frame_interval(self, fps: float) -> float:
		"""Delay for about `fps` frames a second, kept to a whole number of display
		refreshes so frames land evenly. Due half a refresh early: the main loop
		only checks between refreshes, and a delay of exactly 1/fps lands just
		after a check, so every other frame waited a refresh longer."""
		now = time.monotonic()
		if now - self._refresh_checked > 1.0:
			self._refresh_checked = now
			hz = sdl3.get_display_refresh_rate(self.tauon.t_window)
			self._refresh_hz = hz if 0 < hz < 1000 else 60.0
		hz = self._refresh_hz
		return (max(1, round(hz / fps)) - 0.5) / hz

	# -- sky -----------------------------------------------------------------------------

	def _sky_dims(self) -> tuple[int, int]:
		w = self.tauon.window_size[0] / self.gui.scale
		h = self.tauon.window_size[1] / self.gui.scale
		return max(16, round(w / self.SKY_DIV)), max(16, round(h / self.SKY_DIV))

	def _sky_snapshot(self) -> dict:
		"""Everything the sky painter reads, copied for its thread."""
		return {
			"h1": self.h1, "h2": self.h2, "acc": self.acc, "mono": self.mono, "oacc": self.oacc,
			"T": self.sky_t, "parts": [dict(p) for p in self.parts]}

	def _sky_layers(self, lw: int, lh: int, snap: dict) -> dict:
		"""The sky's pieces at low resolution, from a snapshot: gradient stops,
		glows (cx, cy, radius, rgb), ribbons (amplitude, base, phase, frequency,
		strokes [(width, alpha)], rgb) and bokeh discs (left, top, diameter,
		alpha), in sky pixels. Pillow and the GL shaders both paint from this."""
		h1, h2, acc = snap["h1"], snap["h2"], snap["acc"]
		T = snap["T"]
		# Obsidian: the same sky with its colour eased out, a touch darker, its
		# light silver; one ribbon and the top bloom keep the accent
		m = snap["mono"]
		oacc = snap["oacc"]

		def sat(v: float) -> float:
			return _lerp(v, 0.10, m)

		# Glows, added ('lighter'): an inverted radial falloff, coloured
		blooms = []
		for i_b, (bx, by, br, bh, ba) in enumerate((
			(0.2 + 0.08 * math.sin(T * 0.11), 0.25 + 0.06 * math.cos(T * 0.09), 0.6, h1 + 15, 0.26),
			(0.82 + 0.06 * math.cos(T * 0.07), 0.78 + 0.05 * math.sin(T * 0.12), 0.65, h2, 0.30),
			(0.55 + 0.1 * math.sin(T * 0.05 + 2), 0.08, 0.45, acc + 25, 0.20),
		)):
			c = hsl(bh, 0.95, 0.55)
			c = (c[0] * ba, c[1] * ba, c[2] * ba)
			if m > 0:
				if i_b == 2:
					o = hsl(oacc, 0.70, 0.50)
					oa = ba * 0.75
				else:
					o = hsl(_hue_lerp(bh, 215, m), sat(0.95), 0.46)
					oa = ba * 0.45
				c = tuple(_lerp(c[i], o[i] * oa, m) for i in range(3))
			blooms.append((bx * lw, by * lh, br * lw, c))

		# Light ribbons, added: three strokes sharing a centre line
		ribbons = []
		for k in range(3):
			hue = acc if k == 1 else h1 + 20 * k
			c = hsl(hue, 0.90, 0.65)
			if m > 0:
				if k == 1:
					o = hsl(oacc, 0.75, 0.66, 0.8)
				else:
					o = hsl(215, 0.10, 0.78, 0.5)
				c = tuple(_lerp(c[i], o[i] * o[3], m) for i in range(3))
			ribbons.append((
				lh * (0.1 + 0.05 * k), lh * (0.42 + 0.17 * k), T * (0.15 + 0.05 * k) + k * 2,
				(1.4 + k * 0.5) / lw * math.pi, ((14 - 3 * k, 0.10), (5, 0.17), (1.2, 0.45)), c[:3]))

		bokeh = []
		for p in snap["parts"]:
			a = p["a"] * 0.42 * (1 - 0.35 * m) * (0.6 + 0.4 * math.sin(T * 0.6 + p["ph"]))
			r = p["r"] / self.SKY_DIV
			left = p["x"] * lw + math.sin(T * 0.3 + p["ph"]) * 14 / self.SKY_DIV - r
			bokeh.append((left, p["y"] * lh - r, max(2, round(r * 2)), a))
		return {"stops": _sky_stops(h1, h2, m), "blooms": blooms, "ribbons": ribbons, "bokeh": bokeh}

	def _paint_sky(self, lw: int, lh: int, snap: dict) -> tuple[Image.Image, Image.Image]:
		"""The sky at low resolution, and its frosted copy, from a snapshot.

		Everything here is Pillow's C code; per-pixel work never runs in
		Python (lookup tables are 256 entries, and the bokeh sprites are
		cached by size and strength). Runs on a worker thread."""
		layers = self._sky_layers(lw, lh, snap)
		stops = layers["stops"]
		col = Image.new("RGB", (1, lh))
		px = col.load()
		for yy in range(lh):
			c = _stop_at(stops, (yy + 0.5) / lh)
			px[0, yy] = (round(c[0] * 255), round(c[1] * 255), round(c[2] * 255))
		img = col.resize((lw, lh), Image.Resampling.NEAREST)

		for cx, cy, R, c in layers["blooms"]:
			falloff = self._falloff((lw, lh), cx, cy, R)
			img = ImageChops.add(img, Image.merge("RGB", [falloff.point(_lut(c[i])) for i in range(3)]))

		# Drawn at 4x for antialiasing: at 2x their edges moved in visible
		# half-pixel steps
		ss = 4
		for amp, base, ph, freq, strokes, c in layers["ribbons"]:
			pts = []
			xx = -10.0
			while xx <= lw + 10:
				yy = base + math.sin(xx * freq + ph) * amp + math.sin(xx * freq * 2.3 - ph * 1.3) * amp * 0.35 - xx * 0.14
				pts.append((xx * ss, yy * ss))
				xx += 2
			# The strokes share a centre line, so each narrower one lies inside
			# the last: filling them in turn with the running total of their
			# alphas adds them in one layer
			lay = Image.new("L", (lw * ss, lh * ss), 0)
			draw = ImageDraw.Draw(lay)
			total = 0.0
			for width, alpha in strokes:
				total += alpha
				# Each stroke is one filled outline: a polyline leaves gaps at
				# its joints, and round joints cost a pie slice per point
				draw.polygon(_stroke_outline(pts, max(1.0, width * ss) / 2), fill=round(255 * total))
			acc_l = lay.reduce(ss)
			img = ImageChops.add(img, Image.merge("RGB", [acc_l.point(_lut(c[i])) for i in range(3)]))

		# Frost: the sky with its bokeh, blurred 22px and saturated 1.7
		bok = Image.new("L", (lw, lh), 0)
		for left, top, d, a in layers["bokeh"]:
			x, y = math.floor(left), math.floor(top)
			spr = self._bokeh_sprite(d, a, left - x, top - y)
			box = (x, y, x + spr.width, y + spr.height)
			if box[2] <= 0 or box[3] <= 0 or box[0] >= lw or box[1] >= lh:
				continue
			region = bok.crop(box)
			bok.paste(ImageChops.add(region, spr), box)
		frost = ImageChops.add(img, Image.merge("RGB", (bok, bok, bok)))
		sigma = self.FROST_BLUR / self.SKY_DIV
		# Clamp-to-edge before blurring, like a backdrop filter at the window edge
		m = math.ceil(sigma * 3)
		padded = frost.resize((lw + m * 2, lh + m * 2), Image.Resampling.NEAREST)
		padded.paste(frost, (m, m))
		frost = padded.filter(ImageFilter.GaussianBlur(sigma)).crop((m, m, m + lw, m + lh))
		s = self.FROST_SAT
		matrix = (
			0.213 + 0.787 * s, 0.715 - 0.715 * s, 0.072 - 0.072 * s, 0,
			0.213 - 0.213 * s, 0.715 + 0.285 * s, 0.072 - 0.072 * s, 0,
			0.213 - 0.213 * s, 0.715 - 0.715 * s, 0.072 + 0.928 * s, 0,
		)
		frost = frost.convert("RGB", matrix)
		# A touch of softening so the 5x bilinear stretch reads as a smooth wash
		img = img.filter(ImageFilter.GaussianBlur(self.SKY_SOFTEN))
		return img, frost

	SKY_SOFTEN = 0.6   # sky pixels of blur on the shown sky
	GL_SKY_PARAMS = 202

	def _sky_gl_params(self, lw: int, lh: int, snap: dict) -> list[float]:
		"""The shaders' parameter block (native_sky.cpp's layout)."""
		layers = self._sky_layers(lw, lh, snap)
		stops = layers["stops"]
		p: list[float] = [t for t, _c in stops]
		for _t, c in stops:
			p += c[:3]
		for cx, cy, R, _c in layers["blooms"]:
			p += (cx, cy, max(1e-3, R), 0.0)
		for *_b, c in layers["blooms"]:
			p += c[:3]
		ribbons = layers["ribbons"]
		for amp, base, ph, freq, _s, _c in ribbons:
			p += (amp, base, ph, freq)
		for rib in ribbons:
			# Pillow strokes at 4x, at least a big pixel wide
			p += [max(0.25, width) / 2 for width, _a in rib[4]] + [0.0]
		for rib in ribbons:
			p += [a for _w, a in rib[4]] + [0.0]
		for rib in ribbons:
			p += rib[5]
		bokeh = layers["bokeh"][:30]
		p.append(float(len(bokeh)))
		for left, top, d, a in bokeh:
			p += (left + d / 2, top + d / 2, d / 2, a)
		p += [0.0] * (4 * (30 - len(bokeh)))
		p += (self.FROST_BLUR / self.SKY_DIV, self.FROST_SAT, self.SKY_SOFTEN)
		return [float(v) for v in p]

	def _falloff(self, size: tuple[int, int], cx: float, cy: float, R: float) -> Image.Image:
		"""'L' image, 255 at (cx, cy) falling linearly to 0 at radius R. The
		scaled template is cached per radius; only the paste moves."""
		key = ("falloff", round(R))
		tpl = self._misc.get(key)
		if tpl is None:
			d = max(1, round(R * 2))
			tpl = ImageChops.invert(_radial_l((d, d), d / 2, d / 2, d / 2, d / 2))
			self._misc[key] = tpl
		# Pasted at the whole pixel, then moved by the fraction so it glides
		left, top = cx - tpl.width / 2, cy - tpl.height / 2
		x, y = math.floor(left), math.floor(top)
		out = Image.new("L", (size[0] + 2, size[1] + 2), 0)
		out.paste(tpl, (x + 1, y + 1))
		return _subpixel_shift(out, size, left - x, top - y)

	def _bokeh_sprite(self, d: int, alpha: float, fx: float, fy: float) -> Image.Image:
		"""A bokeh disc at low resolution, scaled by `alpha` and moved right and
		down by a fraction of a pixel; one pixel larger than `d` to hold it."""
		key = ("bokeh", d)
		base = self._misc.get(key)
		if base is None:
			# With a pixel of margin all round for the shift
			base = Image.new("L", (d + 2, d + 2), 0)
			base.paste(self._bokeh_profile().resize((d, d), Image.Resampling.BILINEAR), (1, 1))
			self._misc[key] = base
		return _subpixel_shift(base, (d + 1, d + 1), fx, fy).point(_lut(alpha))

	def _bokeh_profile(self) -> Image.Image:
		prof = self._misc.get("bokeh_profile")
		if prof is None:
			n = 96
			t = _radial_l((n, n), n / 2, n / 2, n / 2 - 1, n / 2 - 1)
			stops = [(0.0, (1, 1, 1, 0.26)), (0.72, (1, 1, 1, 0.15)), (0.9, (1, 1, 1, 0.55)), (1.0, (1, 1, 1, 0.0))]
			lut = [round(_stop_at(stops, v / 255)[3] * 255) for v in range(256)]
			prof = t.point(lut)
			self._misc["bokeh_profile"] = prof
		return prof

	def _upload(self, tex, img: Image.Image):
		w, h = img.size
		data = img.convert("RGBA").tobytes("raw", "BGRA")
		if tex is None:
			tex = sdl3.create_texture(self.renderer, sdl3.SDL_PIXELFORMAT_ARGB8888, sdl3.SDL_TEXTUREACCESS_STREAMING, w, h)
			sdl3.set_texture_scale_mode(tex, sdl3.SDL_SCALEMODE_LINEAR)
			sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_NONE)
		sdl3.update_texture(tex, None, data, w * 4)
		return tex

	def _drop_sky_keys(self) -> None:
		for key in (self._key_a, self._key_b):
			if key is not None:
				for t in key:
					sdl3.destroy_texture(t)
		self._key_a = self._key_b = None
		# A paint still running was for the old textures or size
		self._sky_gen += 1

	def _sky_worker(self, lw: int, lh: int, snap: dict, gen: int) -> None:
		try:
			result = (gen, (lw, lh), self._paint_sky(lw, lh, snap))
		except Exception:
			logging.exception("Candy Factory: sky paint failed")
			result = (gen, None, None)
		with self._sky_job_lock:
			self._sky_job_result = result
		# Only the sky changes; a full frame follows if a skin frame can't do
		self.gui.delay_skin_frame(0)

	def sky_blend(self) -> float:
		"""How far the shown sky is from keyframe A to B (0-1)."""
		if self._key_a is None:
			return 1.0
		return min(1.0, max(0.0, (time.monotonic() - self._blend_start) / self._blend_len))

	def sky_settling(self) -> bool:
		"""A cross-fade or a keyframe paint is still under way."""
		return self._sky_job is not None or self.sky_blend() < 1.0

	def _update_sky_keys(self, lw: int, lh: int) -> None:
		"""Keyframes: paint the next one on a thread while the shown sky
		cross-fades from A to B; take it in once that fade has finished."""
		now = time.monotonic()
		if self._key_b is None:
			# First paint (or a resize): synchronous, nothing to fade from
			sky, frost = self._paint_sky(lw, lh, self._sky_snapshot())
			self._key_b = [self._upload(None, sky), self._upload(None, frost)]
			self._key_a = None
			self._sky_dirty = False
			return
		if self._sky_job is not None:
			with self._sky_job_lock:
				result = self._sky_job_result
			if result is not None and self.sky_blend() >= 1.0:
				self._sky_job = None
				self._sky_job_result = None
				gen, size, imgs = result
				if gen == self._sky_gen and size == (lw, lh) and imgs is not None:
					# Reuse the outgoing keyframe's textures for the new one
					old = self._key_a
					new = [self._upload(old[0] if old else None, imgs[0]),
						self._upload(old[1] if old else None, imgs[1])]
					self._key_a = self._key_b
					self._key_b = new
					self._blend_start = now
					rate = self.SKY_KEY_RATE_FAST if self.palette_moving else self.SKY_KEY_RATE
					self._blend_len = 1 / rate
		if self._sky_job is None and self._sky_dirty:
			self._sky_dirty = False
			self._sky_job_result = None
			self._sky_job = threading.Thread(
				target=self._sky_worker, args=(lw, lh, self._sky_snapshot(), self._sky_gen), daemon=True)
			self._sky_job.start()

	def frost_layers(self) -> list[tuple[object, float]]:
		"""(frost texture, alpha) to draw in order: A, then B faded over it."""
		if not self._in_backdrop:
			self.content_frost = True
		if self._key_b is None:
			return []
		f = self.sky_blend()
		if self._key_a is None or f >= 1.0:
			return [(self._key_b[1], 1.0)]
		return [(self._key_a[1], 1.0), (self._key_b[1], f)]

	def _prepare_sky(self) -> None:
		"""Bring the sky keyframes up to date."""
		lw, lh = self._sky_dims()
		if (lw, lh) != self._sky_size:
			self._drop_sky_keys()
			self._sky_job = None
			self._sky_size = (lw, lh)
			self._sky_dirty = True
		if self._use_gpu_sky() and self._render_gpu_sky(lw, lh):
			return
		self._update_sky_keys(lw, lh)

	def _use_gpu_sky(self) -> bool:
		if not self.gpu_sky_enabled:
			if self._gpu_sky and self._sky_job is None:
				# Back to Pillow keyframes, from a fresh first paint
				self._drop_sky_keys()
				self._gpu_sky = None
			self._log_sky_mode("CPU", "GPU sky turned off")
			return False
		if self._gpu_sky is None:
			self._gpu_sky = False
			if sdl3.gl_sky_init is None:
				self._log_sky_mode("CPU", "launcher has no GPU sky")
				return False
			error = sdl3.gl_sky_init(self.renderer)
			if error:
				self._log_sky_mode("CPU", error)
				return False
			# A keyframe still painting is for the Pillow sky
			self._drop_sky_keys()
			self._sky_job = None
			self._sky_dirty = True
			self._gpu_sky = True
			self._log_sky_mode("GPU", "OpenGL shaders")
		return self._gpu_sky

	def _log_sky_mode(self, mode: str, reason: str) -> None:
		"""Say which painter the sky uses, once per change."""
		if getattr(self, "_sky_mode_logged", None) == mode:
			return
		self._sky_mode_logged = mode
		if mode == "GPU":
			logging.info("Candy Factory: sky painted on the GPU (%s)", reason)
		else:
			logging.info("Candy Factory: sky painted on the CPU by Pillow (%s)", reason)

	def _render_gpu_sky(self, lw: int, lh: int) -> bool:
		"""Paint the sky and frost on the GPU when they've moved. False (and
		Pillow from then on) if that fails."""
		if self._key_b is not None and not self._sky_dirty:
			return True
		if self._key_b is None:
			self._key_b = [self._target_tex(lw, lh), self._target_tex(lw, lh)]
		params = self._sky_gl_params(lw, lh, self._sky_snapshot())
		error = sdl3.gl_sky_render(self.renderer, self._key_b[0], self._key_b[1], lw, lh, params)
		if error:
			logging.warning("Candy Factory: GPU sky failed, falling back to the CPU (%s)", error)
			self._sky_mode_logged = "CPU"
			self._drop_sky_keys()
			self._gpu_sky = False
			self._sky_dirty = True
			return False
		self._sky_dirty = False
		return True

	def _target_tex(self, w: int, h: int):
		tex = sdl3.create_texture(self.renderer, sdl3.SDL_PIXELFORMAT_ARGB8888, sdl3.SDL_TEXTUREACCESS_TARGET, w, h)
		sdl3.set_texture_scale_mode(tex, sdl3.SDL_SCALEMODE_LINEAR)
		sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_NONE)
		return tex

	def sky_signature(self) -> tuple:
		"""Everything the painted sky and the panels' frost depend on."""
		keys = tuple(id(k) for k in (self._key_a, self._key_b))
		return (self.sky_t, keys, self.sky_blend(), self.h1, self.h2, self.acc, self.mono, self.oacc,
			self.tauon.window_size[0], self.tauon.window_size[1])

	def draw_sky(self) -> None:
		"""Bring the sky keyframes up to date and paint the sky across the
		window."""
		self._prepare_sky()
		ww, wh = self.tauon.window_size[0], self.tauon.window_size[1]
		r = self.renderer
		dst = sdl3.FRect(0, 0, ww, wh)
		f = self.sky_blend()
		if self._key_a is not None and f < 1.0:
			# Opaque keyframes: A, then B blended over it at the fade's progress
			sdl3.set_texture_blend_mode(self._key_a[0], sdl3.SDL_BLENDMODE_NONE)
			_mod(self._key_a[0], 255, 255, 255, 255)
			sdl3.render_texture(r, self._key_a[0], None, dst)
			sdl3.set_texture_blend_mode(self._key_b[0], sdl3.SDL_BLENDMODE_BLEND)
			_mod(self._key_b[0], 255, 255, 255, round(f * 255))
			sdl3.render_texture(r, self._key_b[0], None, dst)
		else:
			sdl3.set_texture_blend_mode(self._key_b[0], sdl3.SDL_BLENDMODE_NONE)
			_mod(self._key_b[0], 255, 255, 255, 255)
			sdl3.render_texture(r, self._key_b[0], None, dst)
		# Bokeh over the sharp sky ('lighter')
		spr = self._sprite_tex()
		T = self.sky_t
		sc = self.gui.scale
		sdl3.set_texture_blend_mode(spr.tex, sdl3.SDL_BLENDMODE_ADD)
		for p in self.parts:
			a = p["a"] * 0.42 * (1 - 0.35 * self.mono) * (0.6 + 0.4 * math.sin(T * 0.6 + p["ph"]))
			rr = p["r"] * sc
			x = p["x"] * ww + math.sin(T * 0.3 + p["ph"]) * 14 * sc - rr
			y = p["y"] * wh - rr
			_mod(spr.tex, 255, 255, 255, round(a * 255))
			sdl3.render_texture(r, spr.tex, None, sdl3.FRect(x, y, rr * 2, rr * 2))

	def _sprite_tex(self) -> _Tex:
		if self._sprite is None:
			prof = self._bokeh_profile()
			img = Image.new("RGBA", prof.size, (255, 255, 255, 0))
			# Premultiplied-free: ADD blend multiplies by alpha itself
			img.putalpha(prof)
			tex = self._make_tex(img)
			self._sprite = _Tex(tex, img.width, img.height)
		return self._sprite

	def _make_tex(self, img: Image.Image, linear: bool = True):
		img = img.convert("RGBA")
		tex = sdl3.create_texture_from_rgba(self.renderer, img.width, img.height, img.tobytes())
		sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_BLEND)
		if linear:
			sdl3.set_texture_scale_mode(tex, sdl3.SDL_SCALEMODE_LINEAR)
		_mod(tex, 255, 255, 255, 255)
		return tex

	# -- meshes ---------------------------------------------------------------------------

	# While set, drawing that falls wholly outside this rect is skipped (a
	# scrolled page's hidden rows); an empty rect skips everything
	cull: tuple[float, float, float, float] | None = None

	def culled(self, rect, margin: float = 0.0) -> bool:
		c = self.cull
		if c is None:
			return False
		if c[2] <= 0 or c[3] <= 0:
			return True
		x, y, w, h = rect
		return (x + w + margin <= c[0] or y + h + margin <= c[1]
			or x - margin >= c[0] + c[2] or y - margin >= c[1] + c[3])

	def shape(self, rect: tuple[float, float, float, float], radii, colour=None, *,
			grad: Gradient | None = None, grads: tuple = (), texture=None, uv=None,
			cuts: list | None = None) -> None:
		"""Fill a rounded rect. `colour` is a flat RGBA, or `grad`/`grads` give
		gradients whose product is the vertex colour; `texture` with `uv`
		((x, y) -> (u, v)) samples a texture through it."""
		x, y, w, h = rect
		if w <= 0 or h <= 0 or (self.cull is not None and self.culled(rect)):
			return
		if not isinstance(radii, tuple) or len(radii) != 4:
			radii = (radii, radii, radii, radii)
		key = None
		if uv is None:
			# Most shapes are drawn again unchanged the next frame: reuse the mesh
			try:
				key = (x, y, w, h, radii, colour, grad.key if grad is not None else None,
					tuple(g.key for g in grads), tuple(cuts) if cuts else None)
				mesh = self._meshes.get(key)
				if mesh is None:
					mesh = self._meshes_old.pop(key, None)
					if mesh is not None:
						self._meshes[key] = mesh
			except TypeError:
				key = mesh = None
			if mesh is not None:
				sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)
				sdl3.render_geometry(self.renderer, texture, mesh[0], mesh[1])
				self._reset_texture_mod(texture)
				return
		polys = [rounded_poly(x, y, w, h, radii)]
		all_grads = ([grad] if grad is not None else []) + list(grads)
		allc = list(cuts or [])
		for g in all_grads:
			allc += g.cuts()
		if allc:
			polys = cut_polys(polys, allc)
		verts = []
		idx = []
		for poly in polys:
			base = len(verts)
			cx = sum(p[0] for p in poly) / len(poly)
			cy = sum(p[1] for p in poly) / len(poly)
			# Pull each sample a hair toward the cell centre so the colour
			# lookup can't land on the wrong side of a stop line
			for px, py in poly:
				qx = px + (cx - px) * 1e-4
				qy = py + (cy - py) * 1e-4
				if all_grads:
					r = g_ = b = a = 1.0
					for gr in all_grads:
						c = gr(qx, qy)
						r *= c[0]
						g_ *= c[1]
						b *= c[2]
						a *= c[3]
					col = (r, g_, b, a)
				elif colour is not None:
					col = colour
				else:
					col = (1.0, 1.0, 1.0, 1.0)
				if uv is not None:
					u, v = uv(px, py)
				else:
					u = v = 0.0
				verts.append((px, py, u, v, col[0], col[1], col[2], col[3]))
			for i in range(1, len(poly) - 1):
				idx += (base, base + i, base + i + 1)
		if not verts:
			return
		if key is not None:
			self._remember_mesh(key, (verts, idx))
		sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)
		sdl3.render_geometry(self.renderer, texture, verts, idx)
		self._reset_texture_mod(texture)

	MESH_CACHE = 3000   # meshes per generation

	def _remember_mesh(self, key, mesh) -> None:
		if len(self._meshes) >= self.MESH_CACHE:
			self._meshes_old = self._meshes
			self._meshes = {}
		self._meshes[key] = mesh

	def _reset_texture_mod(self, texture) -> None:
		if texture is not None and not self._is_frost(texture):
			# SDL's software renderer applies vertex colours to a textured mesh
			# through the texture's own colour and alpha mod, and leaves them
			# there: album art drawn here (the reflection fades to alpha 0)
			# came out invisible the next time the rest of Tauon drew it
			sdl3.set_texture_color_mod(texture, 255, 255, 255)
			sdl3.set_texture_alpha_mod(texture, 255)

	def _is_frost(self, texture) -> bool:
		return any(key is not None and texture is key[1] for key in (self._key_a, self._key_b))

	# -- rings ------------------------------------------------------------------------------

	def _ring_tex(self, kind: str, r: float, h_exact: int | None) -> _Tex:
		key = (kind, round(r * 4), h_exact)
		t = self._rings.get(key)
		if t is not None:
			return t
		pad = 3
		C = math.ceil(r) + pad + 1
		W = 2 * C + 1
		H = W if h_exact is None else h_exact + 2 * pad
		size = (W, H)
		box = (pad, pad, W - pad, H - pad)

		def m(dx0: float = 0, dy0: float = 0, dx1: float = 0, dy1: float = 0, rad: float = r) -> Image.Image:
			return _rr_mask(size, (box[0] + dx0, box[1] + dy0, box[2] + dx1, box[3] + dy1), rad)

		base = m()
		if kind == "outer":
			a = ImageChops.subtract(m(-1, -1, 1, 1, r + 1), base)
		elif kind == "inner":
			a = ImageChops.subtract(base, m(1, 1, -1, -1, max(0.0, r - 1)))
		elif kind == "top":
			a = ImageChops.multiply(base, ImageChops.invert(m(0, 1, 0, 1)))
		elif kind == "bottom_in":
			a = ImageChops.multiply(base, ImageChops.invert(m(0, -1, 0, -1)))
		elif kind == "bottom_out":
			a = ImageChops.multiply(m(0, 1, 0, 1), ImageChops.invert(base))
		elif kind == "right_in":
			a = ImageChops.multiply(base, ImageChops.invert(m(-1, 0, -1, 0)))
		elif kind == "inset_top_shadow":
			# inset 0 2px 3px
			a = _inset_shadow(base, 0, 2, 1.5)
		elif kind == "fill":
			a = base
		else:
			raise ValueError(kind)
		img = Image.new("RGBA", size, (255, 255, 255, 0))
		img.putalpha(a)
		tex = self._make_tex(img, linear=False)
		t = _Tex(tex, W, H, C, 0 if h_exact is not None else C, pad)
		self._rings[key] = t
		return t

	@staticmethod
	def _nine_mesh(t: _Tex, x: float, y: float, w: float, h: float, colour: RGBA) -> tuple[list, list]:
		"""A sliced texture over the shape rect (x, y, w, h), as one textured
		mesh tinted by its vertex colour."""
		p = t.pad
		dx, dy, dw, dh = x - p, y - p, w + 2 * p, h + 2 * p
		cx = min(t.cx, dw / 2)
		cy = min(t.cy, dh / 2)
		sxs = (0, t.cx, t.w - t.cx, t.w)
		dxs = (dx, dx + cx, dx + dw - cx, dx + dw)
		if t.cy:
			sys_ = (0, t.cy, t.h - t.cy, t.h)
			dys = (dy, dy + cy, dy + dh - cy, dy + dh)
		else:
			sys_ = (0, 0, t.h, t.h)
			dys = (dy, dy, dy + dh, dy + dh)
		r, g, b, a = colour
		verts = []
		idx = []
		for j in range(3):
			if sys_[j + 1] <= sys_[j] or dys[j + 1] <= dys[j]:
				continue
			v0, v1 = sys_[j] / t.h, sys_[j + 1] / t.h
			for i in range(3):
				if sxs[i + 1] <= sxs[i] or dxs[i + 1] <= dxs[i]:
					continue
				u0, u1 = sxs[i] / t.w, sxs[i + 1] / t.w
				n = len(verts)
				verts += (
					(dxs[i], dys[j], u0, v0, r, g, b, a), (dxs[i + 1], dys[j], u1, v0, r, g, b, a),
					(dxs[i + 1], dys[j + 1], u1, v1, r, g, b, a), (dxs[i], dys[j + 1], u0, v1, r, g, b, a))
				idx += (n, n + 1, n + 2, n, n + 2, n + 3)
		return verts, idx

	def ring(self, kind: str, rect: tuple[float, float, float, float], r: float, colour: RGBA) -> None:
		x, y, w, h = rect
		if w <= 0 or h <= 0 or colour[3] <= 0 or (self.cull is not None and self.culled(rect, 3)):
			return
		pad = 3
		C = math.ceil(r) + pad + 1
		h_exact = round(h) if h + 2 * pad < 2 * C + 1 else None
		t = self._ring_tex(kind, r, h_exact)
		key = (t, x, y, w, h, tuple(colour))
		mesh = self._meshes.get(key)
		if mesh is None:
			mesh = self._meshes_old.pop(key, None)
			if mesh is None:
				mesh = self._nine_mesh(t, x, y, w, h, colour)
			self._remember_mesh(key, mesh)
		if mesh[0]:
			sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)
			sdl3.render_geometry(self.renderer, t.tex, mesh[0], mesh[1])

	# -- soft shadows and glows ---------------------------------------------------------------

	def _soft_tex(self, w: int, h: int, r: float, sigma: float, spread: float) -> _Tex:
		key = (w, h, round(r * 2), round(sigma * 2), round(spread * 2))
		t = self._soft.get(key)
		if t is not None:
			self._soft.move_to_end(key)
			return t
		# Large shadows are rendered at half size; they're all blur anyway
		f = 2 if sigma >= 6 else 1
		m = math.ceil(sigma * 3 + max(0.0, spread)) + 2
		W = math.ceil((w + 2 * m) / f)
		H = math.ceil((h + 2 * m) / f)
		box = ((m - spread) / f, (m - spread) / f, (m + w + spread) / f, (m + h + spread) / f)
		mask = _rr_mask((W, H), box, max(0.0, r + spread) / f, ss=2)
		if sigma > 0:
			mask = mask.filter(ImageFilter.GaussianBlur(sigma / f))
		img = Image.new("RGBA", (W, H), (255, 255, 255, 0))
		img.putalpha(mask)
		tex = self._make_tex(img)
		t = _Tex(tex, W, H, 0, 0, m)
		self._soft[key] = t
		while len(self._soft) > 48:
			_k, old = self._soft.popitem(last=False)
			sdl3.destroy_texture(old.tex)
		return t

	def soft(self, rect, r: float, sigma: float, spread: float, colour: RGBA, dx: float = 0, dy: float = 0,
			subpixel: bool = False, within: tuple | None = None) -> None:
		"""A CSS box-shadow drawn under (around) a shape. With `subpixel` the
		texture is stretched to the exact width, so its right edge glides.
		`within` ((x, y, w, h), radius) clips it to that rounded rect."""
		x, y, w, h = rect
		dw = w
		w, h = round(w), round(h)
		if w <= 0 or h <= 0 or colour[3] <= 0:
			return
		if self.cull is not None and self.culled(rect, sigma * 3 + max(0.0, spread) + 3 + max(abs(dx), abs(dy))):
			return
		t = self._soft_tex(w, h, r, sigma, spread)
		_mod(t.tex, round(colour[0] * 255), round(colour[1] * 255), round(colour[2] * 255), round(colour[3] * 255))
		m = t.pad
		if not subpixel:
			dw = w
		fx, fy = round(x) - m + dx, round(y) - m + dy
		fw, fh = dw + 2 * m, h + 2 * m
		if within is None:
			sdl3.render_texture(self.renderer, t.tex, None, sdl3.FRect(fx, fy, fw, fh))
			return
		# Drawn through the rounded rect's mesh. Cut where the texture ends, so
		# the pieces inside map exactly and those outside sample its clear edge.
		(sx, sy, sw, sh), sr = within
		cuts = [(1, 0, cut) for cut in (fx, fx + fw) if sx < cut < sx + sw]
		_mod(t.tex, 255, 255, 255, 255)

		def uv(px: float, py: float) -> tuple[float, float]:
			return min(1.0, max(0.0, (px - fx) / fw)), min(1.0, max(0.0, (py - fy) / fh))

		self.shape((sx, sy, sw, sh), sr, colour, texture=t.tex, uv=uv, cuts=cuts or None)

	# -- glass panels -------------------------------------------------------------------------------

	def frost_uv(self):
		ww, wh = max(1, self.tauon.window_size[0]), max(1, self.tauon.window_size[1])
		return lambda px, py: (px / ww, py / wh)

	def panel(self, rect: tuple[float, float, float, float], tall: bool = False,
			sheen_h: float | None = None) -> None:
		"""One floating glass panel: shadow, frost, tint, sheen, rims, glint.
		Layered, it goes on the backdrop whatever is drawing."""
		if not self._replaying:
			self._panels_drawn.append((rect, tall, sheen_h))
		with self._backdrop_target():
			self._panel(rect, tall, sheen_h)

	def _panel(self, rect: tuple[float, float, float, float], tall: bool,
			sheen_h: float | None) -> None:
		x, y, w, h = (round(v) for v in rect)
		if w < 4 or h < 4:
			return
		R = min(self.s(self.RADIUS), w / 2, h / 2)
		sc = self.gui.scale
		index = self.panel_index
		self.panel_index += 1

		# 0 10px 26px -12px shadow
		self.soft((x, y, w, h), R, 13 * sc, -12 * sc, self.SHADOW, 0, 10 * sc)
		# Frost
		uv = self.frost_uv()
		for tex, alpha in self.frost_layers():
			# The first layer replaces what is under it; a fading second one blends
			sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_NONE if alpha >= 1.0 else sdl3.SDL_BLENDMODE_BLEND)
			self.shape((x, y, w, h), R, (1.0, 1.0, 1.0, alpha), texture=tex, uv=uv)
		# Tint
		self.shape((x, y, w, h), R, self.TINT)
		# Sheen: ::before, inset 1px, rounded top corners only
		ri = max(0.0, R - 1)
		if tall:
			sh = min(h - 2, self.s(sheen_h or 110))
			top = self.SHEEN_TOP
			g = vgrad(y + 1, sh, [(0.0, (top[0], top[1], top[2], top[3] * 0.8)), (1.0, (top[0], top[1], top[2], 0.0))])
		else:
			sh = (h - 2) * 0.48 if sheen_h is None else min(h - 2, self.s(sheen_h))
			g = vgrad(y + 1, sh, [(0.0, self.SHEEN_TOP), (1.0, self.SHEEN_MID)])
		self.shape((x + 1, y + 1, w - 2, sh), (ri, ri, 0, 0), grad=g)
		# Rims: inner ring, top highlight over it, then the dark outer edge
		self.ring("inner", (x, y, w, h), R, self.RIM_SOFT)
		self.ring("top", (x, y, w, h), R, self.RIM)
		self.ring("outer", (x, y, w, h), R, self.EDGE)
		# The glint crosses the panel's content too, so it waits for flush_glints()
		self._glints.append(((x, y, w, h), R, index))

	# -- context menus --------------------------------------------------------------------------

	MENU_RADIUS = 8
	# A popup window shows the desktop behind it unfrosted, so it stays mostly solid
	MENU_POPUP_ALPHA = 0.9
	DIALOG_RADIUS = 12

	def colour(self, name: str) -> ColourRGBA:
		"""A token (TEXT, MUTED, ...) as a theme colour."""
		return to_colour(getattr(self, name))

	@staticmethod
	def colour_rgba(c: ColourRGBA) -> RGBA:
		"""A theme colour as the 0-1 RGBA the meshes take."""
		return (c.r / 255, c.g / 255, c.b / 255, c.a / 255)

	def badge(self, rect, colour: ColourRGBA) -> None:
		"""A small coloured gel tag (the track box's format badges)."""
		x, y, w, h = rect
		r = self.s(3)
		c = (colour.r / 255, colour.g / 255, colour.b / 255, colour.a / 255)
		self.shape(rect, r, grad=vgrad(y, h, [(0.0, mix(c, (1.0, 1.0, 1.0, c[3]), 0.18)), (1.0, c)]))
		self.ring("top", rect, r, (1.0, 1.0, 1.0, 0.45))
		self.ring("outer", rect, r, (0.0, 0.0, 0.0, 0.35))

	def button(self, rect, hover: bool) -> None:
		"""A glass push button."""
		r = rect[3] / 2
		self.selection(rect, r)
		if hover:
			self.shape(rect, r, self.HOVER)

	@contextmanager
	def _on(self, renderer):
		"""Draw meshes on another renderer (a popup window's) for a while."""
		if renderer is None:
			yield
			return
		old = self.renderer
		self.renderer = renderer
		try:
			yield
		finally:
			self.renderer = old

	def menu_bg(self) -> ColourRGBA:
		"""The colour menu text and glyphs are worked out against."""
		c = to_colour(self.MENU_SOLID)
		return ColourRGBA(c.r, c.g, c.b, 200)

	def menu_glass(self, rect, renderer=None, *, dialog: bool = False) -> None:
		"""A context menu's glass: frosted sky in the main window, or a solid
		pane of the same glass in a popup window (textures belong to the main
		renderer, so the popup's is meshes only). A dialog is rounder and
		floats higher."""
		x, y, w, h = (round(v) for v in rect)
		if w < 4 or h < 4:
			return
		R = min(self.s(self.DIALOG_RADIUS if dialog else self.MENU_RADIUS), w / 2, h / 2)
		ri = max(0.0, R - 1)
		sh = min(h - 2, self.s(28))
		top = self.SHEEN_TOP
		sheen = vgrad(y + 1, sh, [(0.0, top), (1.0, (top[0], top[1], top[2], 0.0))])
		if renderer is None:
			sc = self.gui.scale
			if dialog:
				# 0 18px 40px -8px
				self.soft((x, y, w, h), R, 20 * sc, -8 * sc, self.SHADOW, 0, 18 * sc)
			else:
				self.soft((x, y, w, h), R, 12 * sc, -4 * sc, self.SHADOW, 0, 9 * sc)
			uv = self.frost_uv()
			for tex, alpha in self.frost_layers():
				sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_NONE if alpha >= 1.0 else sdl3.SDL_BLENDMODE_BLEND)
				self.shape((x, y, w, h), R, (1.0, 1.0, 1.0, alpha), texture=tex, uv=uv)
			self.shape((x, y, w, h), R, self.MENU_TINT)
			self.shape((x + 1, y + 1, w - 2, sh), (ri, ri, 0, 0), grad=sheen)
			self.ring("inner", (x, y, w, h), R, self.RIM_SOFT)
			self.ring("top", (x, y, w, h), R, self.RIM)
			self.ring("outer", (x, y, w, h), R, self.EDGE)
			return
		base = self.MENU_SOLID
		a = self.MENU_POPUP_ALPHA
		top_c = mix(base, (1.0, 1.0, 1.0, 1.0), 0.07)
		with self._on(renderer):
			self.band((x, y, w, h), R, 1.0, mix(base, (0.0, 0.0, 0.0, 1.0), 0.55)[:3] + (0.92,))
			self.shape((x + 1, y + 1, w - 2, h - 2), ri, grad=vgrad(y, h, [
				(0.0, top_c[:3] + (a,)), (1.0, base[:3] + (a,))]))
			self.shape((x + 1, y + 1, w - 2, sh), (ri, ri, 0, 0), grad=sheen)
			self.shape((x + R, y + 1, w - 2 * R, max(1.0, self.s(1))), 0, self.RIM)

	def band(self, rect, R: float, t: float, colour: RGBA) -> None:
		"""A rounded rect's border, t px wide, as one mesh: unlike a filled
		shape under an inset one, nothing shows through a translucent fill."""
		if self.cull is not None and self.culled(rect):
			return
		x, y, w, h = rect
		seg = max(6, min(16, round(R / 1.2)))
		outer = rounded_poly(x, y, w, h, (R, R, R, R), seg)
		ri = max(0.0, R - t)
		inner = rounded_poly(x + t, y + t, w - 2 * t, h - 2 * t, (ri, ri, ri, ri), seg)
		if len(outer) != len(inner):
			return
		n = len(outer)
		verts = []
		for (ox, oy), (ix, iy) in zip(outer, inner):
			verts.append((ox, oy, 0.0, 0.0, *colour))
			verts.append((ix, iy, 0.0, 0.0, *colour))
		idx = []
		for i in range(n):
			j = (i + 1) % n
			idx += (2 * i, 2 * j, 2 * i + 1, 2 * i + 1, 2 * j, 2 * j + 1)
		sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)
		sdl3.render_geometry(self.renderer, None, verts, idx)

	def time_elapsed_colour(self) -> ColourRGBA:
		"""The elapsed time: mostly the accent, lifted toward the text colour
		so it stands out from the length beside it."""
		accent = mix(hsl(self.acc, 0.65, 0.72), hsl(self.oacc, 0.65, 0.74), self.mono)
		return to_colour(mix(accent, self.TEXT, 0.4))

	def time_total_colour(self) -> ColourRGBA:
		"""The track/album length beside the elapsed time: as light as the
		muted text, with more of the accent, so it reads but stays secondary."""
		tint = mix(hsl(self.acc, 0.75, 0.74), hsl(self.oacc, 0.75, 0.74), self.mono)
		return to_colour(mix(self.MUTED, tint, 0.35))

	def accent_colour(self) -> ColourRGBA:
		"""The accent as a theme colour (Obsidian's highlight accent there)."""
		return to_colour(mix(hsl(self.acc, 0.85, 0.6), hsl(self.oacc, 0.85, 0.62), self.mono))

	def tile(self, rect, r: float, hover: bool) -> None:
		"""A glass button face: the selection pill, fainter at rest."""
		if self.cull is not None and self.culled(rect, 3):
			return
		x, y, w, h = rect
		k = 1.0 if hover else 0.55
		top, bot = self.SEL_TOP, self.SEL_BOT
		self.shape(rect, r, grad=vgrad(y, h, [
			(0.0, (top[0], top[1], top[2], top[3] * k)), (1.0, (bot[0], bot[1], bot[2], bot[3] * k))]))
		self.ring("top", rect, r, self.RIM if hover else self.RIM_SOFT)
		self.ring("outer", rect, r, self.SEL_EDGE)

	GLOW_RADIUS = 3.5   # logical px of blur in the text halo on the playing gel
	GLOW_ALPHA = 0.6

	def text_glow(self) -> tuple[ColourRGBA, float]:
		"""(colour, radius) for ddt.text_glow on the playing row: a deep shade
		of the gel's own hue, so bright gels darken just around the letters."""
		obs = 1.0 if self._mono_applied == 1 else 0.0
		c = mix(hsl(self.target[2], 0.8, 0.12, self.GLOW_ALPHA), (0.0, 0.0, 0.0, self.GLOW_ALPHA * 0.7), obs)
		return to_colour(c), self.s(self.GLOW_RADIUS)

	def menu_hover(self, rect, renderer=None) -> None:
		"""The hovered item: the tracklist's selection pill."""
		r = self.s(5)
		if renderer is None:
			self.selection(rect, r)
			return
		y, h = rect[1], rect[3]
		with self._on(renderer):
			self.shape(rect, r, grad=vgrad(y, h, [(0.0, self.SEL_TOP), (1.0, self.SEL_BOT)]))

	def menu_rule(self, x: float, y: float, w: float, renderer=None) -> None:
		"""A menu break's hairline."""
		with self._on(renderer):
			self.shape((x + self.s(10), y, w - self.s(20), max(1.0, self.s(1))), 0, self.STAR)

	def flush_glints(self) -> None:
		"""Draw the queued glints over everything drawn since the panels."""
		glints = self._glints
		self._glints = []
		for rect, R, index in glints:
			self._glint(rect, R, index)

	GLINT_ALPHA = 0.3   # peak of the light sweep on a colour change (the concept had .5)

	def _glint(self, rect, R: float, index: int) -> None:
		"""linear-gradient(105deg, transparent 38%, white .5 50%, transparent
		62%) at 260% width, swept from 140% to -40% in 1s, staggered 80ms per
		panel, eased cubic-bezier(.35,.6,.2,1)."""
		el = time.monotonic() - self.glint_start - index * 0.08
		if el < 0 or el > 1.0:
			return
		k = _bezier(0.35, 0.6, 0.2, 1.0, el)
		x, y, w, h = rect
		bw = w * 2.6
		pos = 1.4 + (-0.4 - 1.4) * k
		ox = (w - bw) * pos
		box = (x + ox, y, bw, h)
		g = Gradient(box, 105, [
			(0.0, (1, 1, 1, 0)), (0.38, (1, 1, 1, 0)), (0.5, (1, 1, 1, self.GLINT_ALPHA)),
			(0.62, (1, 1, 1, 0)), (1.0, (1, 1, 1, 0))])
		self.shape(rect, R, grad=g)

	# -- search overlay ---------------------------------------------------------------------------

	def search_veil(self) -> None:
		"""Behind the search overlay: the frosted sky across the whole window,
		deepened toward the bottom so the field and results stand out."""
		ww, wh = self.tauon.window_size[0], self.tauon.window_size[1]
		rect = (0, 0, ww, wh)
		layers = self.frost_layers()
		if not layers:
			self.shape(rect, 0, rgba8(4, 10, 18, 0.95))
			return
		uv = self.frost_uv()
		for tex, alpha in layers:
			sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_BLEND)
			self.shape(rect, 0, (1.0, 1.0, 1.0, alpha), texture=tex, uv=uv)
		v = self.SEARCH_VEIL
		self.shape(rect, 0, grad=vgrad(0, wh, [
			(0.0, (v[0], v[1], v[2], v[3] * 0.75)), (1.0, (v[0], v[1], v[2], min(1.0, v[3] * 1.3)))]))

	def search_field(self, rect) -> None:
		"""The search field: a deep capsule in a focus glow of the accent,
		with a magnifying glass at its left end."""
		x, y, w, h = rect
		r = h / 2
		sc = self.gui.scale
		H = _hue_lerp(self.acc, self.oacc, self.mono)
		self.soft(rect, r, 10 * sc, 0, hsl(H, 0.95, 0.55, 0.3))
		self.sunken(rect, r)
		self.ring("outer", rect, r, hsl(H, 0.9, 0.72, 0.7))
		# The magnifier: a lens ring and a short handle down to the right
		lens = self.s(7)
		t = max(1.5, self.s(2))
		cx = x + h * 0.5 + self.s(1)
		cy = y + h / 2 - self.s(2)
		ink = mix(self.MUTED, self.TEXT, 0.5)
		self.band((cx - lens, cy - lens, lens * 2, lens * 2), lens, t, ink)
		k = math.sqrt(0.5)
		self._stroke(cx + lens * k, cy + lens * k, cx + (lens + self.s(6)) * k, cy + (lens + self.s(6)) * k,
			t * 1.15, ink)

	def search_text_x(self, rect) -> float:
		"""Where the field's text starts, right of the magnifier."""
		return rect[0] + rect[3] + self.s(4)

	def search_busy(self, right: float, cy: float) -> None:
		"""Three accent dots breathing in turn while a search runs."""
		d = self.s(6)
		gap = self.s(5)
		H = _hue_lerp(self.acc, self.oacc, self.mono)
		t = time.monotonic()
		for i in range(3):
			k = 0.5 + 0.5 * math.sin(t * 7.0 - i * 1.1)
			k = round(k * 8) / 8   # a few steps, so the meshes are reused
			x = right - (3 - i) * (d + gap) + gap
			self.shape((x, cy - d / 2, d, d), d / 2, hsl(H, 0.9, 0.55 + 0.2 * k, 0.3 + 0.7 * k))

	def _stroke(self, x0: float, y0: float, x1: float, y1: float, t: float, colour: RGBA) -> None:
		"""A straight line t px wide, as a quad."""
		dx, dy = x1 - x0, y1 - y0
		length = math.hypot(dx, dy)
		if length <= 0:
			return
		nx, ny = -dy / length * t / 2, dx / length * t / 2
		verts = [(px, py, 0.0, 0.0, *colour) for px, py in (
			(x0 + nx, y0 + ny), (x1 + nx, y1 + ny), (x1 - nx, y1 - ny), (x0 - nx, y0 - ny))]
		sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)
		sdl3.render_geometry(self.renderer, None, verts, [0, 1, 2, 0, 2, 3])

	# -- elements -------------------------------------------------------------------------------

	def hover_row(self, rect, r: float | None = None) -> None:
		self.shape(rect, self.s(6) if r is None else r, self.HOVER)

	def selection(self, rect, r: float | None = None) -> None:
		"""Glass pill: the selected row, mode toggles, active tabs."""
		if self.cull is not None and self.culled(rect, 3):
			return
		r = self.s(6) if r is None else r
		x, y, w, h = rect
		self.shape(rect, r, grad=vgrad(y, h, [(0.0, self.SEL_TOP), (1.0, self.SEL_BOT)]))
		self.ring("top", rect, r, self.RIM)
		self.ring("outer", rect, r, self.SEL_EDGE)

	def gel(self, rect, r: float | None = None, hue: float | None = None, glow: bool = True) -> None:
		"""The playing row's gel: a hard step at the midline."""
		if self.cull is not None and self.culled(rect, 24 * self.gui.scale):
			return
		r = self.s(6) if r is None else r
		H = self.acc if hue is None else hue
		m = self.mono if hue is None else 0.0
		A = self.oacc
		x, y, w, h = rect
		sc = self.gui.scale
		if glow:
			# 0 3px 12px -3px glow; Obsidian's in the accent
			self.soft(rect, r, 6 * sc, -3 * sc, mix(hsl(H, 0.95, 0.45, 0.7), hsl(A, 0.9, 0.55, 0.6), m), 0, 3 * sc)
		# Obsidian: a graphite gel, with the same hard step
		obs = (rgba8(107, 114, 125), rgba8(71, 77, 86), rgba8(42, 46, 52), rgba8(59, 64, 71))
		dusk = (hsl(H, 0.85, 0.64), hsl(H, 0.82, 0.52), hsl(H, 0.90, 0.41), hsl(H, 0.85, 0.50))
		stops = [(p, mix(dusk[i], obs[i], m)) for i, p in enumerate((0.0, 0.5, 0.51, 1.0))]
		self.shape(rect, r, grad=vgrad(y, h, stops))
		self.ring("top", rect, r, (1, 1, 1, 0.65 - 0.1 * m))
		if m > 0:
			# An accent lip along the bottom
			self.ring("bottom_in", rect, r, hsl(A, 0.9, 0.62, 0.7 * m))
		self.ring("outer", rect, r, mix(hsl(H, 0.80, 0.28, 0.7), rgba8(0, 0, 0, 0.72), m))

	def tab(self, rect, active: bool, hover: bool, underline: bool = True) -> None:
		r = self.s(7)
		x, y, w, h = rect
		if active:
			self.shape(rect, r, self.TAB)
			self.ring("top", rect, r, self.RIM)
			self.ring("outer", rect, r, self.SEL_EDGE)
			if not underline:
				return
			# Accent underline with its glow
			ux = x + self.s(12)
			uw = w - self.s(24)
			uh = max(1.0, self.s(2))
			uy = y + h + self.s(1) - uh
			self.lit_line((ux, uy, uw, uh))
		elif hover:
			self.shape(rect, r, self.HOVER)

	def lit_line(self, rect) -> None:
		"""The active tab's glowing accent underline, also the playlist panel's playing marker."""
		col = mix(hsl(self.acc, 0.95, 0.55), hsl(self.oacc, 0.9, 0.64), self.mono)
		glow = mix(col, hsl(self.oacc, 0.9, 0.58), self.mono)
		r = min(rect[2], rect[3]) / 2
		self.soft(rect, r, 4 * self.gui.scale, 0, glow)
		self.shape(rect, r, col)

	def tab_rect(self, rect) -> tuple[float, float, float, float]:
		"""Tabs are pills with a little space around them."""
		x, y, w, h = rect
		return (x + self.s(1), y + self.s(1), w - self.s(2), h - self.s(2))

	def tab_playing_mark(self, rect) -> None:
		"""A faint version of the active tab's underline, in its place, for the
		tab playback comes from. Not drawn on the active tab, whose underline covers it."""
		x, y, w, h = rect
		uh = max(1.0, self.s(2))
		uw = w - self.s(24)
		if uw <= 0:
			return
		col = mix(hsl(self.acc, 0.8, 0.7, 0.45), hsl(self.oacc, 0.7, 0.72, 0.4), self.mono)
		self.shape((x + self.s(12), y + h + self.s(1) - uh, uw, uh), uh / 2, col)

	def sunken(self, rect, r: float) -> None:
		"""A recessed track: sunken fill, inner shadow, ring and lower lip."""
		if self.cull is not None and self.culled(rect, 3):
			return
		self.shape(rect, r, self.SUNKEN)
		m = self.mono
		self.ring("inset_top_shadow", rect, r, mix(rgba8(0, 20, 40, 0.35), rgba8(0, 0, 0, 0.45), m))
		self.ring("inner", rect, r, mix(rgba8(0, 20, 40, 0.18), rgba8(0, 0, 0, 0.25), m))
		self.ring("bottom_out", rect, r, self.RIM_SOFT)

	def tube(self, rect, frac: float, *, playing: bool = False, shimmer: bool = True,
			bead: bool = True, bubbles: bool = False, hover: bool = False, smooth: bool = False) -> None:
		"""A glass tube filled with gel to `frac`, with the bead at the fill's end.
		`smooth` places the glow and bead at sub-pixel positions, for seek bars."""
		x, y, w, h = rect
		r = h / 2
		sc = self.gui.scale
		H = self.acc
		self.sunken(rect, r)
		fw = max(0.0, min(w, w * frac))
		r_ = self.renderer
		if fw >= 1:
			clip = sdl3.Rect(round(x), round(y), round(w), round(h))
			old_clip = sdl3.get_render_clip_rect(r_)
			fr = (x, y, fw, h)
			sdl3.set_render_clip_rect(r_, clip)
			m = self.mono
			A = self.oacc
			# 0 0 10px glow, clipped by the tube
			# Clipped to the tube's rounded ends, not just its box
			self.soft(fr, min(r, fw / 2), 5 * sc, 0, mix(lifted_hsl(H, 0.95, 0.55, 0.65), lifted_hsl(A, 0.9, 0.60, 0.45), m),
				subpixel=smooth, within=(rect, r))
			# Obsidian: mercury, lit by the accent at its end
			obs = (rgba8(245, 247, 250), rgba8(188, 196, 206), rgba8(133, 142, 153), rgba8(206, 212, 219))
			# In the play orb's tone (dark hues lifted)
			dusk = (lifted_hsl(H, 0.92, 0.74), lifted_hsl(H, 0.85, 0.56), lifted_hsl(H, 0.90, 0.44), lifted_hsl(H, 0.85, 0.58))
			stops = [(p, mix(dusk[i], obs[i], m)) for i, p in enumerate((0.0, 0.5, 0.51, 1.0))]
			rr = min(r, fw / 2)
			self.shape(fr, rr, grad=vgrad(y, h, stops))
			self.ring("top", fr, rr, (1, 1, 1, 0.75 + 0.25 * m))
			self.ring("right_in", fr, rr, mix((1, 1, 1, 0.4), lifted_hsl(A, 0.9, 0.75, 0.8), m))
			now = time.monotonic()
			if shimmer and playing and self.motion():
				# A 70px band travelling the whole tube at a constant speed,
				# lit only where the gel is: its pace and position don't
				# depend on how full the tube is
				bw = 70 * sc
				span = w + 150 * sc
				bx = x - 80 * sc + (self.motion_clock * self.SHIMMER_SPEED * sc) % span
				# Fades as the motion winds down
				band = Gradient((bx, y, bw, h), 90, [
					(0.0, (1, 1, 1, 0)), (0.5, (1, 1, 1, 0.6 * self.motion_speed)), (1.0, (1, 1, 1, 0))])
				self.shape(fr, rr, grad=band, cuts=[(1, 0, bx), (1, 0, bx + bw)])
			if bubbles:
				self._bubbles(fr, now, playing)
			sdl3.set_render_clip_rect(r_, old_clip)
		if playing:
			# Keep frames coming so the fill advances smoothly (with or
			# without ambient motion)
			self.schedule(self.FPS)
		if bead:
			self.bead(x + fw, y + h / 2, subpixel=smooth)

	WAVE_STEP = 2   # logical px per waveform column
	WAVE_POUR = 0.6   # seconds for a whole new waveform to pour in, left to right

	def wave_tube(self, rect, frac: float, needles: Needles, reach: float, *,
			playing: bool = False, hover: bool = False) -> None:
		"""The seek tube with the playing track's waveform: a glossy envelope
		of gel where it has played and of frosted glass ahead, swelling out of
		the tube as each part of the track is scanned. With nothing
		to show it settles back into the plain tube, shimmer and bubbles."""
		tauon = self.tauon
		pctl = tauon.pctl
		x, y, w, h = rect
		sc = self.gui.scale
		r = h / 2
		step = max(2, round(self.WAVE_STEP * sc))
		n = max(1, int(w // step))
		low = max(1.5 * sc, r * 0.3)
		high = max(r, reach)
		needles.layout(n, r, (n, step, r, low, high))

		waveform = None
		if pctl.playing_state in (PlayingState.PLAYING, PlayingState.PAUSED):
			track = pctl.playing_object()
			if track is not None:
				waveform = tauon.waveforms.get(track)
		levels = normalise(waveform.spans(n)) if waveform is not None else [None] * n
		# A light blur, so the envelope reads as liquid rather than steps
		smooth: list[float | None] = []
		for i, v in enumerate(levels):
			if v is None:
				smooth.append(None)
				continue
			a = levels[i - 1] if i > 0 and levels[i - 1] is not None else v
			b = levels[i + 1] if i + 1 < n and levels[i + 1] is not None else v
			smooth.append(a * 0.25 + v * 0.5 + b * 0.25)
		# While a scan is running, columns already showing glass (the last
		# track's waveform) lie flat but stay glass, then take the new shape
		# as it arrives, instead of falling back into the tube and pouring in
		scanning = waveform is not None and not waveform.failed
		was_g = list(needles.tg)
		targets = [
			(r, 1.0 if scanning and was_g[i] > 0 else 0.0) if v is None else (low + (high - low) * v, 1.0)
			for i, v in enumerate(smooth)]
		now = time.monotonic()
		moving = needles.update(targets, now)
		# Columns that rose out of the plain tube this frame pour in from the left
		risen = [i for i in range(n) if was_g[i] == 0 and needles.tg[i] > 0 and needles.t0[i] == now]
		if len(risen) > 1:
			first = risen[0]
			for i in risen:
				needles.t0[i] = now + (i - first) / n * self.WAVE_POUR
		halves = [needles.value(i, now) for i in range(n)]
		if not moving and all(g == 0.0 for _h, g in halves):
			self.tube(rect, frac, playing=playing, bubbles=True, hover=hover, smooth=True)
			return
		if moving:
			self.schedule(self.FPS)
		elif playing:
			# Keep frames coming so the fill advances smoothly
			self.schedule(self.FPS)

		# No channel behind it: the glass envelope is the whole bar
		cy = y + r
		cw = w / n
		hs = [hv for hv, _g in halves]
		gs = [gv for _h, gv in halves]

		def envelope(px: float) -> tuple[float, float]:
			# Half height and openness, linear between column centres, with
			# elliptical end caps
			t = (px - x) / cw - 0.5
			i = min(n - 1, max(0, math.floor(t)))
			j = min(n - 1, i + 1)
			k = min(1.0, max(0.0, t - i))
			e = hs[i] + (hs[j] - hs[i]) * k
			d = min(px - x, x + w - px)
			if d < r:
				q = (r - max(0.0, d)) / r
				e *= math.sqrt(max(0.0, 1 - q * q))
			return e, gs[i] + (gs[j] - gs[i]) * k

		xs = {x + k * cw / 2 for k in range(2 * n + 1)}
		for a in range(9):
			c = r * (1 - math.cos(a / 8 * math.pi / 2))
			xs.add(x + c)
			xs.add(x + w - c)
		fx = x + w * min(1.0, max(0.0, frac))
		xs.add(fx)
		xs = sorted(xs)

		m = self.mono
		H = self.acc
		# Same light as the tube's gel (top, upper mid, lower mid, bottom)
		obs = (rgba8(245, 247, 250), rgba8(188, 196, 206), rgba8(133, 142, 153), rgba8(206, 212, 219))
		dusk = (lifted_hsl(H, 0.92, 0.74), lifted_hsl(H, 0.85, 0.56), lifted_hsl(H, 0.90, 0.44), lifted_hsl(H, 0.85, 0.58))
		gel = [mix(dusk[i], obs[i], m) for i in range(4)]
		# Frosted glass ahead of the fill: a lit top, clear middle, a rim below
		glass = [
			mix(rgba8(225, 242, 255, 0.62), rgba8(238, 240, 244, 0.58), m),
			mix(rgba8(160, 200, 235, 0.34), rgba8(175, 180, 188, 0.32), m),
			mix(rgba8(90, 130, 170, 0.30), rgba8(95, 98, 105, 0.32), m),
			mix(rgba8(185, 225, 250, 0.48), rgba8(200, 204, 210, 0.44), m),
		]
		# The plain tube's channel, which the glass grows out of as a column opens
		sk = self.SUNKEN
		channel = [
			(sk[0], sk[1], sk[2], min(1.0, sk[3] + 0.12)), sk, sk,
			mix(sk, (self.RIM_SOFT[0], self.RIM_SOFT[1], self.RIM_SOFT[2], sk[3]), 0.35)]
		fringe = max(1.0, sc * 0.75)

		def strip(points: list[float], cols: list, flat: list | None = None) -> None:
			if len(points) < 2:
				return
			verts: list = []
			idx: list = []
			for px in points:
				e, g = envelope(px)
				if flat is not None and g < 1:
					c0, c1, c2, c3 = (mix(flat[i], cols[i], smoothstep(g)) for i in range(4))
				else:
					c0, c1, c2, c3 = cols
				clear_t = (c0[0], c0[1], c0[2], 0.0)
				clear_b = (c3[0], c3[1], c3[2], 0.0)
				verts += (
					(px, cy - e - fringe, 0.0, 0.0, *clear_t),
					(px, cy - e, 0.0, 0.0, *c0),
					(px, cy, 0.0, 0.0, *c1),
					(px, cy, 0.0, 0.0, *c2),
					(px, cy + e, 0.0, 0.0, *c3),
					(px, cy + e + fringe, 0.0, 0.0, *clear_b),
				)
			for j in range(len(points) - 1):
				a = j * 6
				b = a + 6
				# Bands: fringe, upper gel, lower gel, fringe (mid pair is the gloss split)
				for top, bot in ((0, 1), (1, 2), (3, 4), (4, 5)):
					idx += (a + top, b + top, b + bot, a + top, b + bot, a + bot)
			sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)
			sdl3.render_geometry(self.renderer, None, verts, idx)

		strip([p for p in xs if p >= fx], glass, channel)
		if fx > x:
			A = self.oacc
			gx = [p for p in xs if p <= fx]
			# The fill's glow, a little wider than the gel
			glow = mix(lifted_hsl(H, 0.95, 0.55, 0.35), lifted_hsl(A, 0.9, 0.60, 0.25), m)
			clear = (glow[0], glow[1], glow[2], 0.0)
			spread = 2.5 * sc
			verts: list = []
			idx: list = []
			for px in gx:
				e, _g = envelope(px)
				verts += (
					(px, cy - e - spread, 0.0, 0.0, *clear), (px, cy - e, 0.0, 0.0, *glow),
					(px, cy + e, 0.0, 0.0, *glow), (px, cy + e + spread, 0.0, 0.0, *clear))
			for j in range(len(gx) - 1):
				a = j * 4
				b = a + 4
				for top, bot in ((0, 1), (2, 3)):
					idx += (a + top, b + top, b + bot, a + top, b + bot, a + bot)
			if idx:
				sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)
				sdl3.render_geometry(self.renderer, None, verts, idx)
			strip(gx, gel)
		self.bead(fx, cy, subpixel=True)

	def _bubbles(self, fr, now: float, playing: bool) -> None:
		x, y, fw, h = fr
		sc = self.gui.scale
		if playing and self.motion() and fw > 24 * sc and now >= self._bubble_next:
			self._bubble_next = now + 0.26
			# Born at a fixed distance along the tube, so they stay put as
			# the gel grows or shrinks around them
			self.bubbles.append({
				"t": now, "off": random.random() * max(0.0, fw - 22 * sc),
				"size": (2 + random.random() * 2.5) * sc,
				"top": (5 + random.random() * 4) * sc})
		keep = []
		spr = self._bubble_tex()
		for b in self.bubbles:
			k = (now - b["t"]) / 1.8
			if k >= 1:
				continue
			keep.append(b)
			e = 1 - (1 - k) ** 2   # ease-out
			a = (k / 0.25) * 0.95 if k < 0.25 else 0.95 * (1 - (k - 0.25) / 0.75)
			bx = x + b["off"] + 18 * sc * e
			if bx > x + fw:
				# A seek back left it outside the gel
				continue
			by = y + b["top"] + (6 - 15 * e) * sc
			_mod(spr.tex, 255, 255, 255, round(a * 255))
			sz = b["size"]
			sdl3.render_texture(self.renderer, spr.tex, None, sdl3.FRect(bx, by - sz / 2, sz, sz))
		self.bubbles = keep
		if keep:
			self.schedule(self.FPS)

	def _bubble_tex(self) -> _Tex:
		t = self._misc.get("bubble")
		if t is None:
			n = 24
			tt = _radial_l((n, n), n * 0.35, n * 0.3, n * 0.95, n * 0.95)
			stops = [(0.0, (1, 1, 1, 1)), (0.6, (1, 1, 1, 0.35)), (1.0, (1, 1, 1, 0.1))]
			img = _map_stops(tt, stops)
			img.putalpha(ImageChops.multiply(img.getchannel("A"), _ellipse_mask((n, n), (0, 0, n, n))))
			t = _Tex(self._make_tex(img), n, n)
			self._misc["bubble"] = t
		return t

	# -- rasterised pieces: orbs, bead, LED --------------------------------------------------------

	RASTER_BUDGET = 0.004   # seconds of hue-driven re-rasterising per frame

	def _cached(self, key, build, hue_slot: int | None = None) -> _Tex:
		"""A cached raster. Keys whose `hue_slot` entry is a hue are rebuilt as
		the palette moves; past the per-frame budget the nearest hue already
		built stands in, so a colour change never stalls a frame."""
		t = self._orbs.get(key)
		if t is not None:
			self._orbs.move_to_end(key)
			return t
		if hue_slot is not None and self._raster_spent > self.RASTER_BUDGET:
			best = None
			for k, cand in self._orbs.items():
				if len(k) == len(key) and all(k[i] == key[i] for i in range(len(key)) if i != hue_slot):
					dist = abs(((k[hue_slot] - key[hue_slot] + 540) % 360) - 180)
					if best is None or dist < best[0]:
						best = (dist, cand)
			# Only a near hue: the traffic lights share sizes but not colours
			if best is not None and best[0] <= 40:
				# Come back for the exact one next frame
				self.schedule(self.FPS_FAST)
				return best[1]
		started = time.perf_counter()
		img, pad = build()
		if hue_slot is not None:
			self._raster_spent += time.perf_counter() - started
		t = _Tex(self._make_tex(img), img.width, img.height, 0, 0, pad)
		self._orbs[key] = t
		while len(self._orbs) > 96:
			_k, old = self._orbs.popitem(last=False)
			sdl3.destroy_texture(old.tex)
		return t

	def _orb_image(self, d: int, H: float, hover: bool, obs: bool = False) -> tuple[Image.Image, int]:
		"""A gel orb in hue H, or with `obs`, Obsidian's black lacquer whose
		caustic and inner glow take H."""
		sc = self.gui.scale
		pad = math.ceil(30 * sc) + 2
		N = d + pad * 2
		size = (N, N)
		c0 = pad
		circle = _ellipse_mask(size, (c0, c0, c0 + d, c0 + d))
		canvas = Image.new("RGBA", size, (0, 0, 0, 0))
		# Hover lights the orb from inside (body, caustic, inner glow and rim
		# all brighter) rather than throwing a halo around it
		drop = _outer_shadow(circle, 0, 3 * sc, 4 * sc)
		canvas = Image.alpha_composite(canvas, _solid(size, rgba8(0, 0, 0, 0.6) if obs else rgba8(0, 25, 50, 0.45), drop))
		outer = ImageChops.subtract(_ellipse_mask(size, (c0 - 1, c0 - 1, c0 + d + 1, c0 + d + 1)), circle)
		canvas = Image.alpha_composite(canvas, _solid(size, rgba8(0, 0, 0, 0.78) if obs else rgba8(0, 25, 50, 0.55), outer))
		# Body: radial-gradient(circle at 50% 35%, ...) to the farthest corner
		R = d * math.hypot(0.5, 0.65)
		t = _radial_l(size, c0 + d * 0.5, c0 + d * 0.35, R, R)
		if obs:
			body_stops = [(0.0, rgba8(75, 81, 91)), (0.62, rgba8(29, 32, 38)), (1.0, rgba8(8, 9, 11))]
		else:
			body_stops = [(0.0, hsl(H, 0.75, 0.48)), (0.62, hsl(H, 0.85, 0.30)), (1.0, hsl(H, 0.90, 0.16))]
		body = _map_stops(t, body_stops)
		# Caustic over it: ellipse 60% 45% at 50% 92%
		reach = 0.82 if hover else 0.7
		t2 = _radial_l(size, c0 + d * 0.5, c0 + d * 0.92, d * 0.6, d * 0.45)
		if obs:
			cs, cl, ca = 0.85, 0.66, (0.7 if hover else 0.55)
		else:
			cs, cl, ca = 1.0, (0.80 if hover else 0.78), (1.0 if hover else 0.9)
		caustic = _map_stops(t2, [
			(0.0, hsl(H, cs, cl, ca)), (reach, hsl(H, cs, cl, 0.0)), (1.0, hsl(H, cs, cl, 0.0))])
		body = Image.alpha_composite(body, caustic)
		body.putalpha(ImageChops.multiply(body.getchannel("A"), circle))
		canvas = Image.alpha_composite(canvas, body)
		# inset 0 -2px 4px glow, then the 1px inner ring
		ig = _inset_shadow(circle, 0, -2 * sc, (3 if hover else 2) * sc)
		if obs:
			glow_c = hsl(H, 0.9, 0.70, 0.45 if hover else 0.3)
			ring_c = rgba8(240, 245, 252, 0.5) if hover else rgba8(230, 236, 245, 0.36)
		else:
			glow_c = hsl(H, 1.0, 0.80, 0.6 if hover else 0.35)
			ring_c = hsl(H, 0.90, 0.88, 0.7 if hover else 0.45)
		canvas = Image.alpha_composite(canvas, _solid(size, glow_c, ig))
		inner = ImageChops.subtract(circle, _ellipse_mask(size, (c0 + 1, c0 + 1, c0 + d - 1, c0 + d - 1)))
		canvas = Image.alpha_composite(canvas, _solid(size, ring_c, inner))
		if hover:
			# Brighten the glass itself, not the shadow under it
			r, g, b, a = canvas.split()
			lift = _lut(1.12)
			bright = Image.merge("RGBA", (r.point(lift), g.point(lift), b.point(lift), a))
			canvas = Image.composite(bright, canvas, circle)
		return canvas, pad

	def _cap_image(self, d: int, pressed: bool) -> tuple[Image.Image, int]:
		"""The specular cap: left/right 15%, top 4% (8% pressed), height 48%
		(40%), radius 50% 50% 45% 45% / 60% 60% 40% 40%, white .92 -> .16."""
		ss = 4
		bw = d * 0.70
		top = d * (0.08 if pressed else 0.04)
		bh = d * (0.40 if pressed else 0.48)
		big = Image.new("L", (d * ss, d * ss), 0)
		x0 = d * 0.15 * ss
		y0 = top * ss
		W = bw * ss
		Hh = bh * ss
		# Upper: half an ellipse spanning the full width, 60% of the height deep
		upper = Image.new("L", big.size, 0)
		ImageDraw.Draw(upper).ellipse([x0, y0, x0 + W, y0 + 1.2 * Hh], fill=255)
		upper.paste(0, (0, round(y0 + 0.6 * Hh), big.width, big.height))
		big = ImageChops.lighter(big, upper)
		# Lower: two 45%x40% corners and a flat 10% between them
		lower = Image.new("L", big.size, 0)
		ld = ImageDraw.Draw(lower)
		ld.ellipse([x0, y0 + 0.2 * Hh, x0 + 0.9 * W, y0 + Hh], fill=255)
		ld.ellipse([x0 + 0.1 * W, y0 + 0.2 * Hh, x0 + W, y0 + Hh], fill=255)
		ld.rectangle([x0 + 0.45 * W, y0 + 0.6 * Hh, x0 + 0.55 * W, y0 + Hh], fill=255)
		lower.paste(0, (0, 0, big.width, round(y0 + 0.6 * Hh)))
		big = ImageChops.lighter(big, lower)
		mask = big.reduce(ss)
		grad = Image.new("L", (1, d))
		px = grad.load()
		for yy in range(d):
			k = min(1.0, max(0.0, (yy + 0.5 - top) / max(1.0, bh)))
			px[0, yy] = round(255 * (0.92 + (0.16 - 0.92) * k) * (0.75 if pressed else 1.0))
		alpha = ImageChops.multiply(mask, grad.resize((d, d)))
		img = Image.new("RGBA", (d, d), (255, 255, 255, 0))
		img.putalpha(alpha)
		return img, 0

	def _blit(self, t: _Tex, x: float, y: float, alpha: float = 1.0) -> None:
		"""Draw a cached raster with its top-left (less its pad) at (x, y)."""
		if self.cull is not None and self.culled((x - t.pad, y - t.pad, t.w, t.h)):
			return
		_mod(t.tex, 255, 255, 255, round(alpha * 255))
		sdl3.render_texture(self.renderer, t.tex, None, sdl3.FRect(x - t.pad, y - t.pad, t.w, t.h))

	def _orb_body(self, x: int, y: int, d: int, hover: bool, hue: float | None) -> None:
		"""The orb under its glyph: the gel, or Obsidian's lacquer faded in
		over it. An explicit hue (the traffic lights) is never Obsidian."""
		m = self.mono if hue is None else 0.0
		if m < 1:
			hq = round((self.acc if hue is None else hue) / 2) * 2
			self._blit(self._cached(("orb", d, hq, hover), lambda: self._orb_image(d, hq, hover), 2), x, y)
		if m > 0:
			oq = round(self.oacc / 2) * 2
			t = self._cached(("orb_obs", d, oq, hover), lambda: self._orb_image(d, oq, hover, obs=True), 2)
			self._blit(t, x, y, min(1.0, m))

	def _glyph_shadow(self, hue: float | None) -> ColourRGBA:
		return to_colour(mix(rgba8(0, 30, 60, 0.6), rgba8(0, 0, 0, 0.6), self.mono if hue is None else 0.0))

	def _orb_glow(self, x: int, y: int, d: int, strength: float = 1.0) -> None:
		"""0 0 14px of the accent around the transport's hero orb."""
		c = mix(lifted_hsl(self.acc, 0.9, 0.55, 0.45 * strength), lifted_hsl(self.oacc, 0.9, 0.6, 0.4 * strength), self.mono)
		self.soft((x, y, d, d), d / 2, 7 * self.gui.scale, 0, c)

	def orb(self, cx: float, cy: float, d: float, glyph=None, *, hover: bool = False,
			pressed: bool = False, hue: float | None = None, glow: bool = False) -> None:
		"""A gel orb centred on (cx, cy). `glyph` is an icon asset drawn white
		under the cap, with the concept's 1px drop shadow. `glow` adds the
		hero orb's accent glow."""
		d = max(6, round(d))
		x = round(cx - d / 2)
		y = round(cy - d / 2)
		if glow:
			self._orb_glow(x, y, d)
		self._orb_body(x, y, d, hover, hue)
		if glyph is not None:
			gx = round(cx - glyph.w / 2)
			gy = round(cy - glyph.h / 2)
			sh = max(1, round(self.gui.scale))
			glyph.render(gx, gy + sh, self._glyph_shadow(hue))
			glyph.render(gx, gy, ColourRGBA(255, 255, 255, 255))
		cap = self._cached(("cap", d, pressed), lambda: self._cap_image(d, pressed))
		sdl3.render_texture(self.renderer, cap.tex, None, sdl3.FRect(x, y, d, d))

	def orb_glyph(self, cx: float, cy: float, d: float, draw_glyph, *, hover: bool = False,
			pressed: bool = False, hue: float | None = None, glow: bool = False) -> None:
		"""Like orb(), but the glyph is drawn by a callback (colour) -> None."""
		d = max(6, round(d))
		x = round(cx - d / 2)
		y = round(cy - d / 2)
		if glow:
			self._orb_glow(x, y, d)
		self._orb_body(x, y, d, hover, hue)
		draw_glyph(max(1, round(self.gui.scale)), self._glyph_shadow(hue))
		draw_glyph(0, ColourRGBA(255, 255, 255, 255))
		cap = self._cached(("cap", d, pressed), lambda: self._cap_image(d, pressed))
		sdl3.render_texture(self.renderer, cap.tex, None, sdl3.FRect(x, y, d, d))

	# -- the liquid play orb ------------------------------------------------------------

	# Total play time (seconds) that fills the orb
	PLAYTIME_FULL = 240.0
	CATCH_UP = 0.5     # orbs per second the level moves after a track change
	DRAIN_TIME = 1.5   # seconds to drain a full orb when playback stops
	EASE_ZONE = 0.15   # within this of its target the level slows down
	FILL_LEVEL = 1.0   # full is this much of the orb's height

	def _fill_target(self) -> float:
		pctl = self.tauon.pctl
		if pctl.playing_state == PlayingState.STOPPED:
			return 0.0
		track = pctl.playing_object()
		if track is None:
			return 0.0
		return min(1.0, self.tauon.star_store.get(track.index) / self.PLAYTIME_FULL)

	def _step_fill(self, dt: float) -> bool:
		"""Move the liquid toward the playing track's total play time (a
		pause holds it; a stop drains it). Small gaps, like the play time
		growing as it plays, are taken at once without asking for frames; a
		new track's level is reached quickly. True while animating."""
		target = self._fill_target()
		gap = target - self.fill
		# Starts past a visible gap, then runs until it has all but arrived
		animating = abs(gap) > (0.003 if self._catching else 0.02)
		self._catching = animating
		if animating:
			if self.tauon.pctl.playing_state == PlayingState.STOPPED:
				top = 1 / self.DRAIN_TIME
			else:
				top = self.CATCH_UP
			# Eased: the speed builds up, and tapers off near the target
			speed = top * max(0.08, min(1.0, abs(gap) / self.EASE_ZONE))
			want = math.copysign(speed, gap)
			self._fill_v += (want - self._fill_v) * min(1.0, dt * 6)
			step = self._fill_v * dt
			self.fill = min(target, self.fill + step) if gap > 0 else max(target, self.fill + step)
		else:
			self.fill = target
			self._fill_v = 0.0
		self._slosh += ((1.0 if animating else 0.0) - self._slosh) * min(1.0, dt * 3)
		return animating or self._slosh > 0.01

	def liquid_orb(self, cx: float, cy: float, d: float, glyph=None, *, hover: bool = False,
			pressed: bool = False, draw_glyph=None) -> None:
		"""The play button: the menu marble's clear glass, part filled with
		the accent as playback runs. `glyph` is an icon asset, or
		`draw_glyph(offset, colour)` draws it."""
		d = max(8, round(d))
		ox = round(cx - d / 2)
		oy = round(cy - d / 2)
		level = self.fill
		if level > 0.005:
			# Faded in over the first tenth, rather than switching on at 0.3
			self._orb_glow(ox, oy, d, (0.3 + 0.7 * level) * min(1.0, level / 0.1))
		for part, index in (("under", 0), ("liquid", -1), ("glyph", -1), ("over", 2)):
			if part == "liquid":
				self._liquid(cx, cy, d, level, hover)
			elif part == "glyph":
				shadow = self._glyph_shadow(None)
				sh = max(1, round(self.gui.scale))
				if draw_glyph is not None:
					draw_glyph(sh, shadow)
					draw_glyph(0, ColourRGBA(255, 255, 255, 255))
				elif glyph is not None:
					gx = round(cx - glyph.w / 2)
					gy = round(cy - glyph.h / 2)
					glyph.render(gx, gy + sh, shadow)
					glyph.render(gx, gy, ColourRGBA(255, 255, 255, 255))
			else:
				t = self._cached(("menu_icon", part, d, hover, pressed),
					lambda i=index: self._menu_icon_part(d, hover, pressed, i))
				sdl3.render_texture(self.renderer, t.tex, None, sdl3.FRect(ox - t.pad, oy - t.pad, t.w, t.h))

	def _liquid(self, cx: float, cy: float, d: int, level: float, hover: bool) -> None:
		"""The accent liquid inside the orb: a circle cut by its (rocking)
		surface, a bright meniscus and, while playing, rising bubbles."""
		if level <= 0.005:
			return
		sc = self.gui.scale
		R = d / 2 - max(1.0, 1.2 * sc)
		h = level * self.FILL_LEVEL * 2 * R
		y0 = cy + R - h
		now = time.monotonic()
		tilt = 0.12 * self._slosh * math.sin(now * 6.5)

		def depth(px: float, py: float) -> float:
			return py - (y0 + tilt * (px - cx))

		n = 48
		ring = [(cx + R * math.cos(math.tau * i / n), cy + R * math.sin(math.tau * i / n)) for i in range(n)]

		def cut(surface: float) -> tuple[list, list]:
			"""The circle below `surface` (tilted), and where the surface meets it."""
			poly: list[tuple[float, float]] = []
			chord: list[tuple[float, float]] = []
			for i in range(n):
				p, q = ring[i], ring[(i + 1) % n]
				fp = p[1] - (surface + tilt * (p[0] - cx))
				fq = q[1] - (surface + tilt * (q[0] - cx))
				if fp >= 0:
					poly.append(p)
				if (fp >= 0) != (fq >= 0):
					t = fp / (fp - fq)
					pt = (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
					poly.append(pt)
					chord.append(pt)
			return poly, chord

		poly, chord = cut(y0)
		if len(poly) < 3:
			return
		m = self.mono
		H, A = self.acc, self.oacc
		stops = [
			(0.0, mix(lifted_hsl(H, 0.80, 0.70), lifted_hsl(A, 0.75, 0.68), m)),
			(0.3, mix(lifted_hsl(H, 0.85, 0.50), lifted_hsl(A, 0.85, 0.52), m)),
			(1.0, mix(lifted_hsl(H, 0.90, 0.28), lifted_hsl(A, 0.80, 0.30), m)),
		]
		if hover:
			stops = [(t, mix(c, (1.0, 1.0, 1.0, 1.0), 0.12)) for t, c in stops]
		top = min(p[1] for p in poly)
		span = max(1.0, cy + R - top)
		renderer = self.renderer
		sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_BLEND)

		def body(pts: list, k: float) -> None:
			if len(pts) < 3:
				return

			def colour(py: float) -> tuple:
				c = _stop_at(stops, (py - top) / span)
				return (c[0], c[1], c[2], 0.94 * k)

			mx = sum(p[0] for p in pts) / len(pts)
			my = sum(p[1] for p in pts) / len(pts)
			verts = [(mx, my, 0.0, 0.0, *colour(my))]
			verts += [(px, py, 0.0, 0.0, *colour(py)) for px, py in pts]
			idx = []
			for i in range(len(pts)):
				idx += (0, 1 + i, 1 + (i + 1) % len(pts))
			sdl3.render_geometry(renderer, None, verts, idx)

		def meniscus(ends: list, k: float) -> None:
			"""A bright band just under the surface, short of the walls."""
			if len(ends) != 2 or k <= 0:
				return
			(ax, ay), (bx, by) = sorted(ends)
			ix, iy = (bx - ax) * 0.08, (by - ay) * 0.08
			ax, ay, bx, by = ax + ix, ay + iy, bx - ix, by - iy
			band = max(1.5, 2.5 * sc)
			hi = (1.0, 1.0, 1.0, 0.75 * k)
			lo = (1.0, 1.0, 1.0, 0.0)
			verts = [(ax, ay, 0, 0, *hi), (bx, by, 0, 0, *hi), (bx, by + band, 0, 0, *lo), (ax, ay + band, 0, 0, *lo)]
			sdl3.render_geometry(renderer, None, verts, [0, 1, 2, 0, 2, 3])

		if abs(tilt) * R < 0.5:
			# Level surface: fill the whole pixel rows under it, then the row it
			# crosses at its coverage, so the level glides instead of stepping
			full = math.ceil(y0)
			cover = full - y0
			whole, whole_chord = cut(full)
			body(whole, 1.0)
			part_chord: list = []
			if cover > 0.004:
				part, part_chord = cut(full - 1)
				row = (math.floor(cx - R) - 1, full - 1, math.ceil(2 * R) + 3, 1)
				old_clip = sdl3.get_render_clip_rect(renderer)
				if old_clip is not None:
					x0, x1 = max(row[0], old_clip.x), min(row[0] + row[2], old_clip.x + old_clip.w)
					y_0, y_1 = max(row[1], old_clip.y), min(row[1] + row[3], old_clip.y + old_clip.h)
					row = (x0, y_0, max(0, x1 - x0), max(0, y_1 - y_0))
				if row[2] > 0 and row[3] > 0:
					sdl3.set_render_clip_rect(renderer, sdl3.Rect(*row))
					body(part, cover)
					sdl3.set_render_clip_rect(renderer, old_clip)
			# The highlight shared between the two rows by the same coverage
			meniscus(whole_chord, 1.0 - cover if part_chord else 1.0)
			meniscus(part_chord, cover)
		else:
			body(poly, 1.0)
			meniscus(chord, 1.0)

		# Bubbles rising through it while playing (still, without ambient motion)
		if level > 0.2 and self.tauon.pctl.playing_state == PlayingState.PLAYING:
			spr = self._bubble_tex()
			moving = self.motion()
			clock = self.motion_clock
			# Bubbles arrive gradually as the level passes 0.2, not all at once
			arrive = smoothstep(min(1.0, (level - 0.2) / 0.15))
			for i in range(3):
				ph = (clock * 0.3 + i / 3) % 1.0
				by = cy + R - 2 * sc - ph * (h - 4 * sc)
				half = math.sqrt(max(0.0, R * R - (by - cy) ** 2)) * 0.6
				bx = cx + half * math.sin(i * 2.4 + clock * 0.8 + ph * 2.5)
				sz = d * (0.07 + 0.025 * i)
				# Eased in over the first 40% of each rise, out over the last 20%
				a = 0.8 * arrive * min(smoothstep(min(1.0, ph / 0.4)), (1 - ph) * 5, 1.0)
				if depth(bx, by - sz / 2) <= 0 or a <= 0:
					continue
				_mod(spr.tex, 255, 255, 255, round(a * 255))
				sdl3.render_texture(self.renderer, spr.tex, None, sdl3.FRect(bx - sz / 2, by - sz / 2, sz, sz))
			if moving:
				self.schedule(self.FPS)

	def ghost(self, cx: float, cy: float, d: float, glyph=None, *, hover: bool = False,
			pressed: bool = False, draw_glyph=None, nudge: float = 0) -> None:
		"""A secondary transport button: the glyph etched straight on the
		glass, with a faint glass disc behind it only on hover. `glyph` is an
		icon asset, or `draw_glyph(offset, colour)` draws it. `nudge` moves
		the disc (not the glyph) that many logical px right, so it sits
		optically centred on an arrow."""
		d = max(6, round(d))
		r = d / 2
		rect = (round(cx - r + nudge * self.gui.scale), round(cy - r), d, d)
		if hover or pressed:
			k = 0.7 if pressed else 1.0
			self.shape(rect, r, grad=vgrad(rect[1], d, [(0.0, (1, 1, 1, 0.16 * k)), (1.0, (1, 1, 1, 0.04 * k))]))
			self.ring("top", rect, r, (1.0, 1.0, 1.0, 0.4 * k))
			self.ring("outer", rect, r, mix(rgba8(0, 10, 25, 0.4), rgba8(0, 0, 0, 0.5), self.mono))
		shadow = to_colour(mix(rgba8(0, 8, 20, 0.75), rgba8(0, 0, 0, 0.8), self.mono))
		t = self.TEXT
		colour = to_colour(t if hover else (t[0], t[1], t[2], 0.88))
		sh = max(1, round(self.gui.scale))
		if draw_glyph is not None:
			draw_glyph(sh, shadow)
			draw_glyph(0, colour)
			return
		if glyph is not None:
			gx = round(cx - glyph.w / 2)
			gy = round(cy - glyph.h / 2)
			glyph.render(gx, gy + sh, shadow)
			glyph.render(gx, gy, colour)

	def _bead_image(self, d: int, H: float, obs: bool = False) -> tuple[Image.Image, int]:
		sc = self.gui.scale
		pad = math.ceil(9 * sc) + 2
		N = d + pad * 2
		size = (N, N)
		c0 = pad
		circle = _ellipse_mask(size, (c0, c0, c0 + d, c0 + d))
		canvas = Image.new("RGBA", size, (0, 0, 0, 0))
		shade = rgba8(0, 0, 0, 0.6) if obs else rgba8(0, 30, 60, 0.45)
		drop = _outer_shadow(circle, 0, 2 * sc, 2.5 * sc)
		canvas = Image.alpha_composite(canvas, _solid(size, shade, drop))
		outer = ImageChops.subtract(_ellipse_mask(size, (c0 - 1, c0 - 1, c0 + d + 1, c0 + d + 1)), circle)
		canvas = Image.alpha_composite(canvas, _solid(size, shade, outer))
		R = d * math.hypot(0.5, 0.7)
		t = _radial_l(size, c0 + d * 0.5, c0 + d * 0.3, R, R)
		# Solid all the way out: a see-through bead showed the tube's edge
		# running through it. Same light, the translucent stops resolved
		# over a pale glass tint instead of over whatever is behind
		if obs:
			# Polished metal; the accent only in its lower glow
			stops = [
				(0.0, (1, 1, 1, 1)), (0.18, (1, 1, 1, 1)), (0.40, rgba8(231, 235, 240)),
				(0.70, rgba8(169, 177, 187)), (1.0, rgba8(94, 102, 113))]
			glow_c = hsl(H, 0.9, 0.72, 0.55)
		else:
			stops = [
				(0.0, (1, 1, 1, 1)), (0.18, (1, 1, 1, 1)), (0.40, rgba8(226, 238, 246)),
				(0.70, hsl(H, 0.50, 0.72)), (1.0, hsl(H, 0.62, 0.40))]
			glow_c = hsl(H, 1.0, 0.85, 0.7)
		body = _map_stops(t, stops)
		body.putalpha(ImageChops.multiply(body.getchannel("A"), circle))
		canvas = Image.alpha_composite(canvas, body)
		ig = _inset_shadow(circle, 0, -2 * sc, 1.5 * sc)
		canvas = Image.alpha_composite(canvas, _solid(size, glow_c, ig))
		return canvas, pad

	def bead(self, cx: float, cy: float, d: float | None = None, *, subpixel: bool = False) -> None:
		d = round(self.s(20) if d is None else d)
		# Sub-pixel x lets the linear-filtered sprite glide rather than step
		x = cx - d / 2 if subpixel else round(cx - d / 2)
		y = round(cy - d / 2)
		m = self.mono
		if m < 1:
			hq = round(self.acc / 2) * 2
			self._blit(self._cached(("bead", d, hq), lambda: self._bead_image(d, hq), 2), x, y)
		if m > 0:
			oq = round(self.oacc / 2) * 2
			self._blit(self._cached(("bead_obs", d, oq), lambda: self._bead_image(d, oq, obs=True), 2), x, y, m)

	def _led_image(self, d: int, on: bool, H: float | None = None) -> tuple[Image.Image, int]:
		"""Green when on, or lit in hue H (Obsidian's accent)."""
		sc = self.gui.scale
		pad = math.ceil(9 * sc) + 2
		N = d + pad * 2
		size = (N, N)
		c0 = pad
		circle = _ellipse_mask(size, (c0, c0, c0 + d, c0 + d))
		canvas = Image.new("RGBA", size, (0, 0, 0, 0))
		if on:
			glow = circle.filter(ImageFilter.GaussianBlur(3 * sc))
			glow_c = rgba8(109, 255, 61, 1.0) if H is None else hsl(H, 0.95, 0.60)
			canvas = Image.alpha_composite(canvas, _solid(size, glow_c, glow))
		R = d * math.hypot(0.6, 0.65)
		t = _radial_l(size, c0 + d * 0.4, c0 + d * 0.35, R, R)
		if on and H is not None:
			stops = [(0.0, (1, 1, 1, 1)), (0.55, hsl(H, 0.9, 0.66)), (1.0, hsl(H, 0.8, 0.40))]
			ring_c = rgba8(0, 0, 0, 0.25)
		elif on:
			stops = [(0.0, rgba8(234, 255, 216)), (0.55, rgba8(95, 224, 58)), (1.0, rgba8(43, 158, 18))]
			ring_c = rgba8(0, 60, 0, 0.3)
		else:
			stops = [(0.0, rgba8(207, 216, 222)), (1.0, rgba8(123, 138, 149))]
			ring_c = rgba8(0, 0, 0, 0.25)
		body = _map_stops(t, stops)
		body.putalpha(circle)
		canvas = Image.alpha_composite(canvas, body)
		inner = ImageChops.subtract(circle, _ellipse_mask(size, (c0 + 1, c0 + 1, c0 + d - 1, c0 + d - 1)))
		canvas = Image.alpha_composite(canvas, _solid(size, ring_c, inner))
		return canvas, pad

	def led(self, cx: float, cy: float, on: bool) -> None:
		d = max(4, round(self.s(7)))
		x = round(cx - d / 2)
		y = round(cy - d / 2)
		# Off, the LED is grey in both variants; on, Obsidian's accent replaces green
		m = self.mono if on else 0.0
		if m < 1:
			self._blit(self._cached(("led", d, on), lambda: self._led_image(d, on)), x, y)
		if m > 0:
			oq = round(self.oacc / 2) * 2
			self._blit(self._cached(("led_obs", d, oq), lambda: self._led_image(d, True, oq), 2), x, y, m)

	def pill(self, rect, on: bool, hover: bool = False) -> float:
		"""A mode toggle: glass pill with an LED. Returns the x after the LED."""
		x, y, w, h = rect
		self.selection(rect, h / 2)
		if hover:
			self.shape(rect, h / 2, self.HOVER)
		lx = x + self.s(10) + self.s(3.5)
		self.led(lx, y + h / 2, on)
		return lx + self.s(3.5) + self.s(7)

	def toggle(self, rect, on: bool, hover: bool = False, colour: ColourRGBA | None = None,
			disabled: bool = False) -> None:
		"""An on/off switch: a sunken track that fills with gel (in colour's
		hue, else the accent) under a glass knob."""
		if self.cull is not None and self.culled(rect, 6 * self.gui.scale):
			return
		x, y, w, h = rect
		r = h / 2
		if on and not disabled:
			hue = None
			if colour is not None:
				hue = colorsys.rgb_to_hls(colour.r / 255, colour.g / 255, colour.b / 255)[0] * 360
			self.gel(rect, r, hue=hue, glow=False)
		else:
			self.sunken(rect, r)
		if hover and not disabled:
			self.shape(rect, r, self.HOVER)
		inset = self.s(2)
		d = max(4, round(h - inset * 2))
		kx = x + w - inset - d if on else x + inset
		self._blit(self._cached(("knob", d), lambda: self._knob_image(d)), round(kx), round(y + (h - d) / 2),
			0.45 if disabled else 1.0)

	def _knob_image(self, d: int) -> tuple[Image.Image, int]:
		"""A switch's white glass knob with its drop shadow."""
		sc = self.gui.scale
		pad = math.ceil(3 * sc) + 2
		size = (d + pad * 2, d + pad * 2)
		c0 = pad
		circle = _ellipse_mask(size, (c0, c0, c0 + d, c0 + d))
		shadow = _ellipse_mask(size, (c0, c0 + sc, c0 + d, c0 + d + sc)).filter(ImageFilter.GaussianBlur(1.5 * sc))
		canvas = _solid(size, (0.0, 0.0, 0.0, 0.4), shadow)
		R = d * 0.8
		body = _map_stops(_radial_l(size, c0 + d * 0.5, c0 + d * 0.28, R, R), [
			(0.0, (1.0, 1.0, 1.0, 1.0)), (0.6, rgba8(226, 233, 240)), (1.0, rgba8(170, 182, 196))])
		body.putalpha(circle)
		canvas = Image.alpha_composite(canvas, body)
		inner = ImageChops.subtract(circle, _ellipse_mask(size, (c0 + 1, c0 + 1, c0 + d - 1, c0 + d - 1)))
		canvas = Image.alpha_composite(canvas, _solid(size, rgba8(0, 0, 0, 0.28), inner))
		return canvas, pad

	def menu_orb(self, rect, hover: bool, pressed: bool) -> None:
		"""The main menu button: Tauon's record floating in a glass marble.
		The record is its own layer so it can wobble inside the glass."""
		x, y, w, h = rect
		d = max(8, round(min(h, self.s(26))))
		self.marble(x + w / 2, y + h / 2, d, hover=hover, pressed=pressed, angle=self._menu_wobble_angle())

	def marble(self, cx: float, cy: float, d: int, *, hover: bool = False, pressed: bool = False,
			angle: float = 0.0) -> None:
		"""The menu button's marble, d px across, its record tilted by angle degrees."""
		ox = round(cx - d / 2)
		oy = round(cy - d / 2)
		for i, part in enumerate(("under", "disc", "over")):
			t = self._cached(("menu_icon", part, d, hover, pressed),
				lambda i=i: self._menu_icon_part(d, hover, pressed, i))
			dst = sdl3.FRect(ox - t.pad, oy - t.pad, t.w, t.h)
			if part == "disc" and angle:
				sdl3.render_texture_rotated(self.renderer, t.tex, None, dst, angle, None, 0)
			else:
				sdl3.render_texture(self.renderer, t.tex, None, dst)

	MENU_CAP = 0.55   # strength of the specular cap over the marble
	MENU_GLASS_DESAT = 0.8  # how far the marble's glass is pulled from ice blue to grey
	# The record's wobble on click: degrees, swings per second, decay rate, length
	WOBBLE_ANGLE = 26.0
	WOBBLE_FREQ = 1.9
	WOBBLE_DECAY = 3.2
	WOBBLE_TIME = 1.5

	def menu_wobble(self) -> None:
		"""Set the record in the menu marble wobbling (the menu was opened)."""
		self._wobble_start = time.monotonic()
		self.schedule(self.FPS_FAST)

	def _menu_wobble_angle(self) -> float:
		return self.wobble_angle(getattr(self, "_wobble_start", -10.0))

	def wobble_angle(self, start: float) -> float:
		"""A record's tilt now, in degrees: a damped rock from start (monotonic)."""
		el = time.monotonic() - start
		if el < 0 or el > self.WOBBLE_TIME:
			return 0.0
		self.schedule(self.FPS_FAST)
		return self.WOBBLE_ANGLE * math.exp(-el * self.WOBBLE_DECAY) * math.sin(math.tau * self.WOBBLE_FREQ * el)

	def _menu_icon_part(self, d: int, hover: bool, pressed: bool, index: int) -> tuple[Image.Image, int]:
		key = (d, hover, pressed)
		layers = getattr(self, "_menu_layers", None)
		if layers is None or layers[0] != key:
			layers = self._menu_layers = (key, self._menu_icon_layers(d, hover, pressed))
		under, disc, over, pad = layers[1]
		return (under, disc, over)[index], pad

	def _menu_icon_layers(self, d: int, hover: bool, pressed: bool) -> tuple[Image.Image, Image.Image, Image.Image, int]:
		"""Tauon's record (assets/svg/app-icon.svg) floating in a clear glass
		marble.

		The record is a thin disc tilted back 52 degrees and rolled slightly:
		its face is an ellipse cos(tilt) tall, and its thickness (3.5% of its
		diameter) shows along the ellipse's minor axis. Light comes from above,
		like the marble's cap: the far rim catches a thin highlight and the
		front of the edge is the darkest part. Its soft shadow follows its
		outline a little below.

		Returns (under: shadow, edge and glass; disc: the record and its
		shadow; over: the glow, inner rim and cap) and the padding."""
		import cairo

		def ice(r: float, g: float, b: float) -> tuple[float, float, float]:
			"""The glass's ice blue, pulled toward grey."""
			lum = 0.3 * r + 0.59 * g + 0.11 * b
			k = self.MENU_GLASS_DESAT
			return (r + (lum - r) * k, g + (lum - g) * k, b + (lum - b) * k)

		def ice8(r: int, g: int, b: int, a: float) -> RGBA:
			c = ice(r / 255, g / 255, b / 255)
			return (c[0], c[1], c[2], a)

		sc = self.gui.scale
		pad = max(math.ceil(12 * sc) + 2, d // 2)
		N = d + pad * 2
		size = (N, N)
		cx = cy = N / 2
		R = d / 2
		rr = R * 0.66
		tilt = math.radians(52)
		roll = -0.22
		squash = math.cos(tilt)
		depth = 0.035 * 2 * rr * math.sin(tilt)
		nx, ny = -math.sin(roll), math.cos(roll)
		lift_y = R * 0.02
		tau = math.tau

		def rgb(h: str) -> tuple[float, float, float]:
			return tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))

		def linear(x1: float, y1: float, x2: float, y2: float, stops) -> cairo.LinearGradient:
			g = cairo.LinearGradient(x1, y1, x2, y2)
			for offset, colour in stops:
				g.add_color_stop_rgb(offset, *rgb(colour))
			return g

		def layer() -> tuple[cairo.ImageSurface, cairo.Context]:
			surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, N, N)
			return surf, cairo.Context(surf)

		def to_image(surf: cairo.ImageSurface) -> Image.Image:
			surf.flush()
			img = Image.frombuffer("RGBA", size, bytes(surf.get_data()), "raw", "BGRa", surf.get_stride(), 1).copy()
			surf.finish()
			return img

		def ellipse(cr: cairo.Context, ox: float = 0.0, oy: float = 0.0) -> None:
			cr.save()
			cr.translate(cx + ox, cy + lift_y + oy)
			cr.rotate(roll)
			cr.scale(1, squash)
			cr.arc(0, 0, rr, 0, tau)
			cr.restore()

		# Glass: nearly clear in the middle, brighter toward the rim
		surf, cr = layer()
		g = cairo.RadialGradient(cx, cy - R * 0.25, 0, cx, cy, R)
		g.add_color_stop_rgba(0, *ice(0.75, 0.9, 1.0), 0.03)
		g.add_color_stop_rgba(0.75, *ice(0.55, 0.8, 1.0), 0.09)
		g.add_color_stop_rgba(1, *ice(0.75, 0.92, 1.0), 0.36)
		cr.arc(cx, cy, R, 0, tau)
		cr.set_source(g)
		cr.fill()
		glass = to_image(surf)

		# The record's shadow
		surf, cr = layer()
		ellipse(cr, nx * R * 0.16, ny * R * 0.16 + R * 0.10)
		cr.set_source_rgba(*ice(0, 0.04, 0.12), 0.32)
		cr.fill()
		disc = to_image(surf).filter(ImageFilter.GaussianBlur(max(0.8, d / 18)))

		surf, cr = layer()
		# Its edge: the underside, dark, lighter toward the back
		edge = cairo.LinearGradient(cx - nx * rr, cy - ny * rr * squash, cx + nx * rr, cy + ny * rr * squash)
		edge.add_color_stop_rgb(0, 0.20, 0.20, 0.25)
		edge.add_color_stop_rgb(1, 0.06, 0.06, 0.09)
		ellipse(cr, nx * depth, ny * depth)
		cr.set_source(edge)
		cr.fill()
		# Its face, in the icon's own 210-unit coordinates
		k = rr / 210
		cr.save()
		cr.translate(cx, cy + lift_y)
		cr.rotate(roll)
		cr.scale(k, k * squash)
		cr.arc(0, 0, 210, 0, tau)
		cr.set_source(linear(-190, -205, 195, 210, ((0, "#302f38"), (0.5, "#1d1c24"), (1, "#15151c"))))
		cr.fill()
		if d > 30:
			for radius, alpha in ((201, 0.5), (176, 0.4), (148, 0.35)):
				cr.arc(0, 0, radius, 0, tau)
				cr.set_source_rgba(0.35, 0.34, 0.40, alpha)
				cr.set_line_width(max(2.0, 0.6 / k))
				cr.stroke()
		cr.new_path()
		cr.arc(0, 0, 208.9, math.pi, math.pi * 1.5)
		cr.arc_negative(0, 0, 123, math.pi * 1.5, math.pi)
		cr.close_path()
		cr.set_source(linear(-205, 0, 0, -205, ((0, "#7b3fa5"), (0.27, "#bb4f91"), (0.53, "#e86678"),
			(0.78, "#fa8a55"), (1, "#ffc857"))))
		cr.fill()
		cr.new_path()
		cr.arc(0, 0, 208.9, 0, math.pi * 0.5)
		cr.arc_negative(0, 0, 123, math.pi * 0.5, 0)
		cr.close_path()
		cr.set_source(linear(205, 0, 0, 205, ((0, "#514273"), (0.32, "#506da0"), (0.66, "#45a0bd"), (1, "#62d1c4"))))
		cr.fill()
		cr.arc(0, 0, 83, 0, tau)
		cr.set_source(linear(-80, -80, 80, 80, ((0, "#e86678"), (0.5, "#8b4a9a"), (1, "#45a0bd"))))
		cr.fill()
		cr.arc(0, 0, 73, 0, tau)
		cr.set_source_rgb(*rgb("#17161e"))
		cr.fill()
		cr.arc(0, 0, 18, 0, tau)
		cr.set_source_rgb(*rgb("#e86678"))
		cr.fill()
		# Light from above: a broad faint sheen over the far half, and a thin
		# highlight where the far rim catches it
		sheen = cairo.LinearGradient(0, -210, 0, 210)
		sheen.add_color_stop_rgba(0, 1, 1, 1, 0.16)
		sheen.add_color_stop_rgba(0.55, 1, 1, 1, 0.0)
		cr.arc(0, 0, 210, 0, tau)
		cr.set_source(sheen)
		cr.fill()
		cr.arc(0, 0, 208, 1.15 * math.pi, 1.85 * math.pi)
		cr.set_source_rgba(1, 1, 1, 0.35)
		cr.set_line_width(max(0.6, d / 140) / (k * squash))
		cr.stroke()
		cr.restore()
		disc = Image.alpha_composite(disc, to_image(surf))

		# Light gathered along the bottom of the marble
		surf, cr = layer()
		glow = cairo.RadialGradient(cx, cy + R * 0.85, 0, cx, cy + R * 0.85, R * 0.7)
		glow.add_color_stop_rgba(0, *ice(0.6, 0.95, 1.0), 0.42 if hover else 0.28)
		glow.add_color_stop_rgba(1, *ice(0.6, 0.95, 1.0), 0)
		cr.arc(cx, cy, R, 0, tau)
		cr.clip()
		cr.arc(cx, cy + R * 0.85, R * 0.7, 0, tau)
		cr.set_source(glow)
		cr.fill()
		light = to_image(surf)

		c0 = pad
		circle = _ellipse_mask(size, (c0, c0, c0 + d, c0 + d))
		if hover:
			# Lit from inside, like the other orbs
			lift = _lut(1.15)

			def lit(img: Image.Image) -> Image.Image:
				r, g_, b, a = img.split()
				return Image.merge("RGBA", (r.point(lift), g_.point(lift), b.point(lift), a))

			glass = Image.composite(lit(glass), glass, circle)
			disc = lit(disc)
			light = Image.composite(lit(light), light, circle)

		under = Image.new("RGBA", size, (0, 0, 0, 0))
		drop = _outer_shadow(circle, 0, 3 * sc, 4 * sc)
		under = Image.alpha_composite(under, _solid(size, ice8(0, 25, 50, 0.45), drop))
		outer = ImageChops.subtract(_ellipse_mask(size, (c0 - 1, c0 - 1, c0 + d + 1, c0 + d + 1)), circle)
		under = Image.alpha_composite(under, _solid(size, ice8(0, 15, 35, 0.5), outer))
		under = Image.alpha_composite(under, glass)
		over = light
		inner = ImageChops.subtract(circle, _ellipse_mask(size, (c0 + 1, c0 + 1, c0 + d - 1, c0 + d - 1)))
		over = Image.alpha_composite(over, _solid(size, ice8(220, 240, 255, 0.6 if hover else 0.45), inner))
		cap, _pad = self._cap_image(d, pressed)
		capped = Image.new("RGBA", size, (0, 0, 0, 0))
		capped.paste(cap, (c0, c0))
		capped.putalpha(capped.getchannel("A").point(_lut(self.MENU_CAP)))
		over = Image.alpha_composite(over, capped)
		return under, disc, over, pad

	def speaker(self, x: float, cy: float, size: float, colour: ColourRGBA) -> None:
		"""Speaker glyph (24-unit box): body, cone, and one sound wave."""
		k = size / 24
		y0 = cy - size / 2
		c = (colour.r / 255, colour.g / 255, colour.b / 255, colour.a / 255)
		r = self.renderer
		sdl3.set_render_draw_blend_mode(r, sdl3.SDL_BLENDMODE_BLEND)

		def poly(pts: list[tuple[float, float]]) -> None:
			verts = [(x + px * k, y0 + py * k, 0.0, 0.0, *c) for px, py in pts]
			idx = []
			for i in range(1, len(pts) - 1):
				idx += (0, i, i + 1)
			sdl3.render_geometry(r, None, verts, idx)

		poly([(4, 9), (8, 9), (8, 15), (4, 15)])
		poly([(8, 9), (13, 5), (13, 19), (8, 15)])
		# Wave: the arc M16 9 a4 4 0 0 1 0 6, centred at (13.35, 12)
		width = 1.6
		inner, outer = 4 - width / 2, 4 + width / 2
		steps = 8
		for i in range(steps):
			a0 = math.radians(-48 + 96 * i / steps)
			a1 = math.radians(-48 + 96 * (i + 1) / steps)
			poly([
				(13.35 + math.cos(a0) * inner, 12 + math.sin(a0) * inner),
				(13.35 + math.cos(a0) * outer, 12 + math.sin(a0) * outer),
				(13.35 + math.cos(a1) * outer, 12 + math.sin(a1) * outer),
				(13.35 + math.cos(a1) * inner, 12 + math.sin(a1) * inner)])

	# -- small window buttons --------------------------------------------------------------------

	def cap_button(self, rect, kind: str, hover: bool) -> None:
		"""Window control capsules: glass (min/max) or red gel (close)."""
		x, y, w, h = rect
		r = self.s(5)
		if kind == "close":
			# Red gel; Obsidian's is graphite, and only its hover glow is red
			m = self.mono
			dusk = (rgba8(243, 160, 140), rgba8(223, 91, 63), rgba8(196, 58, 30), rgba8(226, 112, 79))
			obs = (rgba8(123, 130, 141), rgba8(77, 83, 92), rgba8(44, 48, 55), rgba8(65, 70, 78))
			stops = [(p, mix(dusk[i], obs[i], m)) for i, p in enumerate((0.0, 0.5, 0.51, 1.0))]
			if hover:
				self.soft(rect, r, 6 * self.gui.scale, 0, rgba8(255, 90, 50, 0.7))
			self.shape(rect, r, grad=vgrad(y, h, stops))
			self.ring("top", rect, r, mix(rgba8(255, 220, 210, 0.9), rgba8(255, 255, 255, 0.6), m))
			self.ring("outer", rect, r, mix(rgba8(110, 20, 0, 0.6), rgba8(0, 0, 0, 0.7), m))
		else:
			stops = [(0.0, (1, 1, 1, 0.55)), (0.5, (1, 1, 1, 0.2)), (0.51, (1, 1, 1, 0.08)), (1.0, (1, 1, 1, 0.25))]
			self.shape(rect, r, grad=vgrad(y, h, stops))
			if hover:
				self.shape(rect, r, (1, 1, 1, 0.12))
			self.ring("top", rect, r, (1, 1, 1, 0.8))
			self.ring("outer", rect, r, self.EDGE)

	def mac_light(self, cx: float, cy: float, d: float, colour: tuple[int, int, int], hover: bool) -> None:
		"""A traffic light as a small gel bead in its own colour."""
		hue = colorsys.rgb_to_hls(colour[0] / 255, colour[1] / 255, colour[2] / 255)[0] * 360
		self.orb(cx, cy, d, hue=hue, hover=hover)

	# -- art ----------------------------------------------------------------------------------------

	def art(self, tex, rect, r: float | None = None, *, gloss: bool = True, shadow: str | None = "large",
			reflect: float = 0.0, reflect_clip: float | None = None, ring: bool = True) -> None:
		"""Album art with rounded corners, a diagonal glare, a ring, a drop
		shadow and optionally a wet-floor reflection `reflect` px tall, cut
		off at y `reflect_clip`."""
		x, y, w, h = rect
		if w < 2 or h < 2:
			return
		sc = self.gui.scale
		r = self.s(6) if r is None else r
		if shadow == "large":
			# 0 14px 28px -10px rgba(0,20,40,.65)
			self.soft(rect, r, 14 * sc, -10 * sc, mix(rgba8(0, 20, 40, 0.65), rgba8(0, 0, 0, 0.75), self.mono), 0, 14 * sc)
		elif shadow == "small":
			# 0 3px 8px -3px rgba(0,20,40,.5)
			self.soft(rect, r, 4 * sc, -3 * sc, mix(rgba8(0, 20, 40, 0.5), rgba8(0, 0, 0, 0.6), self.mono), 0, 3 * sc)
		self.shape(rect, r, texture=tex, uv=lambda px, py: ((px - x) / w, (py - y) / h))
		if reflect > 0:
			self.reflection(tex, rect, r, reflect, reflect_clip)
		if gloss:
			# linear-gradient(160deg, white .5 0%, white .1 38%, transparent 38.5%)
			g = Gradient(rect, 160, [(0.0, (1, 1, 1, 0.5)), (0.38, (1, 1, 1, 0.1)), (0.385, (1, 1, 1, 0.0)), (1.0, (1, 1, 1, 0.0))])
			self.shape(rect, r, grad=g)
		if ring:
			self.ring("outer", rect, r, mix(rgba8(0, 20, 40, 0.4), rgba8(0, 0, 0, 0.5), self.mono))

	def panel_inner_radii(self, panel, rect) -> tuple[float, float, float, float]:
		"""Corner radii (tl, tr, br, bl) that keep `rect` inside the rounded
		corners of the glass panel drawn at `panel`. A corner set in from the
		panel's corner needs less rounding, or none."""
		px, py, pw, ph = panel
		x, y, w, h = rect
		left = x - px
		top = y - py
		right = px + pw - (x + w)
		bottom = py + ph - (y + h)
		R = min(self.s(self.RADIUS), pw / 2, ph / 2)
		cap = min(w / 2, h / 2)
		return tuple(max(0.0, min(R - max(a, b, 0.0), cap))
			for a, b in ((left, top), (right, top), (right, bottom), (left, bottom)))

	def panel_fill(self, rect, panel, colour=None, *, texture=None, flip: bool = False,
			rims: bool = True) -> None:
		"""Fill `rect`, a widget's area on the glass panel at `panel`, cut to the
		panel's rounded corners: flat `colour`, or `texture` stretched over it
		(upside down with `flip`) through the texture's own blend mode, tinted
		by `colour`. With `rims`, an opaque fill that reaches the panel's edge
		gets the panel's rims laid back over it."""
		x, y, w, h = rect
		if w <= 0 or h <= 0:
			return
		r = self.panel_inner_radii(panel, rect)
		uv = None
		if texture is not None:
			if flip:
				uv = lambda px, py: ((px - x) / w, 1 - (py - y) / h)
			else:
				uv = lambda px, py: ((px - x) / w, (py - y) / h)
		self.shape(rect, r, colour, texture=texture, uv=uv)
		px, py, pw, ph = panel
		if rims and min(x - px, y - py, px + pw - (x + w), py + ph - (y + h)) < 1:
			R = min(self.s(self.RADIUS), pw / 2, ph / 2)
			self.ring("inner", panel, R, self.RIM_SOFT)
			self.ring("top", panel, R, self.RIM)
			self.ring("outer", panel, R, self.EDGE)

	def reflection(self, tex, rect, r: float, reflect: float, clip: float | None = None, *,
			alpha: float = 1.0, flip: bool = False, premultiplied: bool = False) -> None:
		"""Wet-floor reflection of `tex` (drawn in `rect`) below it, cut off at y
		`clip`. `alpha` scales the fade; `flip` is for a texture stored upside
		down; `premultiplied` fades the colour along with the alpha."""
		x, y, w, h = rect
		if w < 2 or h < 2:
			return
		ry = y + h + self.s(3)
		rh = min(reflect, h)

		def stop(a: float) -> RGBA:
			a *= alpha
			return (a, a, a, a) if premultiplied else (1, 1, 1, a)

		# The fade keeps its full length; the clip only cuts it short
		g = vgrad(ry, rh, [(0.0, stop(0.42)), (0.85, stop(0.0)), (1.0, stop(0.0))])
		if clip is not None:
			rh = min(rh, clip - ry)
		if rh < 1:
			return
		# Mirrored: the reflection's top shows the picture's bottom row
		if flip:
			uv = lambda px, py: ((px - x) / w, (py - ry) / h)
		else:
			uv = lambda px, py: ((px - x) / w, 1 - (py - ry) / h)
		self.shape((x, ry, w, rh), (r, r, 0, 0), grad=g, texture=tex, uv=uv)

	def vis_frame(self, tex, rect, r: float, colour=None, *, flip: bool = False,
			premultiplied: bool = False, reflect: float = 0.0, reflect_clip: float | None = None) -> None:
		"""A visualiser frame where album art would be: `tex` stretched over `rect`
		with art()'s rounded corners and ring, tinted by `colour`, through the
		texture's own blend mode (upside down with `flip`), plus a wet-floor
		reflection `reflect` px tall."""
		x, y, w, h = rect
		if w < 2 or h < 2:
			return
		if flip:
			uv = lambda px, py: ((px - x) / w, 1 - (py - y) / h)
		else:
			uv = lambda px, py: ((px - x) / w, (py - y) / h)
		self.shape(rect, r, colour, texture=tex, uv=uv)
		if reflect > 0:
			# Faded, so it has to blend whatever the frame itself used
			sdl3.set_texture_blend_mode(tex,
				sdl3.SDL_BLENDMODE_BLEND_PREMULTIPLIED if premultiplied else sdl3.SDL_BLENDMODE_BLEND)
			self.reflection(tex, rect, r, reflect, reflect_clip,
				alpha=colour[3] if colour is not None else 1.0, flip=flip, premultiplied=premultiplied)
		self.ring("outer", rect, r, mix(rgba8(0, 20, 40, 0.4), rgba8(0, 0, 0, 0.5), self.mono))

	def set_art_style(self, **style) -> None:
		"""Ask for the next album art drawn through AlbumArt to be drawn with
		art() and these options. The request is consumed by that draw, or
		dropped by end_art_style() if the art wasn't ready."""
		self._art_style = style if self.active else None

	def end_art_style(self) -> None:
		self._art_style = None

	def draw_styled_art(self, tex, rect) -> bool:
		style = getattr(self, "_art_style", None)
		if style is None or not self.active:
			return False
		self._art_style = None
		self.art(tex, (rect.x, rect.y, rect.w, rect.h), **style)
		return True

	def playing_glow(self, rect, r: float | None = None) -> None:
		"""Accent glow and ring around the playing album's art."""
		r = self.s(6) if r is None else r
		x, y, w, h = rect
		g = self.s(3)
		H = _hue_lerp(self.acc, self.oacc, self.mono)
		self.soft(rect, r, 6 * self.gui.scale, g, hsl(H, 0.95, 0.55, 0.85))
		self.ring("outer", (x - g + 1, y - g + 1, w + g * 2 - 2, h + g * 2 - 2), r + g, hsl(H, 0.9, 0.72, 0.9))

	def art_placeholder(self, rect, r: float | None = None) -> None:
		r = self.s(6) if r is None else r
		x, y, w, h = rect
		m = self.mono
		top = mix(hsl(self.h1, 0.4, 0.22), rgba8(42, 46, 52), m)
		bottom = mix(hsl(self.h2, 0.4, 0.14), rgba8(22, 24, 28), m)
		self.shape(rect, r, grad=vgrad(y, h, [(0.0, top), (1.0, bottom)]))
		self.ring("outer", rect, r, rgba8(0, 20, 40, 0.4))

	# -- spectrum -----------------------------------------------------------------------------------

	def reflection_height(self) -> int:
		return self.si(46)

	def side_art_inset(self) -> int:
		"""Total inset of the side panel art (20px of glass each side)."""
		return self.si(40)

	def side_art_text_gap(self) -> int:
		"""How far the side panel text moves down to clear the reflection:
		its height and 3px gap, less the art's own bottom padding."""
		return max(0, self.reflection_height() + self.si(3) - self.side_art_inset() // 2)

	def side_spectrum_height(self) -> int:
		"""Room the side panel spectrum takes: 64px of bars, 8 above, 16 below."""
		return self.si(64 + 8 + 16)

	def spectrum_hue(self) -> float:
		"""The album accent with the skin on; otherwise the theme's own
		visualiser colour, or a calm aqua when that is grey."""
		if self.active:
			return self.acc
		c = self.tauon.colours.vis_colour
		h, l, s_ = colorsys.rgb_to_hls(c.r / 255, c.g / 255, c.b / 255)
		return h * 360 if s_ > 0.2 else 196.0

	def draw_side_spectrum(self, x: float, y: float, w: float, h: float) -> None:
		"""The glass spectrum at the bottom of a side panel region."""
		# As wide as the art above it
		art_w = w - (self.side_art_inset() if self.active else self.s(17))
		bars_h = self.s(64)
		rect = (x + (w - art_w) / 2, y + h - self.s(16) - bars_h, art_w, bars_h)
		self.draw_glass_spectrum(rect)

	def draw_glass_spectrum(self, rect) -> None:
		pctl = self.tauon.pctl
		now = time.monotonic()
		dt = min(0.1, max(0.0, now - getattr(self, "_spec_last", now)))
		self._spec_last = now
		live = pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM)
		# Ask for more bands as the panel widens (a full-width side panel
		# gets 64); spectrum() merges them again where bars would be too thin
		fit = self.spectrum_fit(rect[2])
		self.gui.glass_spec_bands = max([24] + [step for step in self.SPEC_BAND_STEPS if step <= fit])
		data = self.gui.glass_spec
		if live and data:
			values = [min(1.0, max(0.03, v / 20)) for v in data]
		else:
			values = [0.03] * 24
		self.spectrum(rect, values, dt, live, self.spectrum_hue())

	SPEC_BAND_STEPS = (24, 32, 48, 64)
	SPEC_MIN_BAR = 5   # logical px

	def spectrum_gap(self) -> float:
		return self.s(3)

	def spectrum_fit(self, w: float) -> int:
		"""How many bars fit across w at the narrowest bar width."""
		gap = self.spectrum_gap()
		return max(6, int((w + gap) / (self.s(self.SPEC_MIN_BAR) + gap)))

	def spectrum(self, rect, values: list[float], dt: float, live: bool, hue: float | None = None) -> None:
		"""Glass bars with lit caps. `values` are 0-1."""
		x, y, w, h = rect
		# A narrow panel merges neighbouring bands so bars keep their width
		fit = self.spectrum_fit(w)
		if len(values) > fit:
			src = values
			values = []
			for j in range(fit):
				group = src[j * len(src) // fit:max(j * len(src) // fit + 1, (j + 1) * len(src) // fit)]
				values.append((sum(group) / len(group) + max(group)) / 2)
		n = len(values)
		if n == 0 or w < n * 2:
			return
		if len(self.spec_vals) != n:
			self.spec_vals = [0.0] * n
			self.spec_peaks = [0.0] * n
		sc = self.gui.scale
		gap = self.spectrum_gap()
		bw = (w - gap * (n - 1)) / n
		H = self.acc if hue is None else hue
		# Obsidian (only while the skin is on): silver bars, accent caps
		m = self.mono if self.active else 0.0
		bar_top = hsl(H, 0.90 * (1 - m), 0.62 + 0.22 * m, 0.95)
		bar_bottom = hsl(H, 0.85 * (1 - m), 0.30 + 0.14 * m, 0.55)
		cap_glow = mix(hsl(H, 1.0, 0.60, 0.9), hsl(self.oacc, 1.0, 0.60, 0.9), m)
		cap = mix(hsl(H, 1.0, 0.80), hsl(self.oacc, 1.0, 0.78), m)
		k = 1 - math.exp(-dt * 13)   # .35 per frame at 30fps
		decay = 0.012 * 30 * dt
		for i in range(n):
			self.spec_vals[i] += (values[i] - self.spec_vals[i]) * k
			self.spec_peaks[i] = max(self.spec_peaks[i] - decay, self.spec_vals[i])
		reach = h - self.s(8)
		for i in range(n):
			v = self.spec_vals[i]
			bh = max(self.s(2), v * reach)
			bx = x + i * (bw + gap)
			by = y + h - bh
			g = vgrad(by, bh, [(0.0, bar_top), (1.0, bar_bottom)])
			rr = min(self.s(2), bw / 2, bh / 2)
			self.shape((bx, by, bw, bh), (rr, rr, 0, 0), grad=g)
			sw = max(1.0, bw * 0.35)
			if bh > 2:
				self.shape((bx + 1, by + 1, sw, bh - 2), 0, (1, 1, 1, 0.38))
			py = y + h - self.spec_peaks[i] * reach - self.s(4)
			ch = max(1.0, self.s(2))
			self.soft((bx, py, bw, ch), 0, 3 * sc, 0, cap_glow)
			self.shape((bx, py, bw, ch), 0, cap)
		if live or any(p > 0.005 for p in self.spec_peaks):
			self.schedule(self.FPS)

	# -- tracklist rows ---------------------------------------------------------------------------

	def row_rect(self, box) -> tuple[float, float, float, float]:
		"""A row's highlight, inset from the panel edges (margin: 0 8px)."""
		x, y, w, h = box
		m = self.s(8)
		return (x + m, y, max(0.0, w - m * 2), h)

	def draw_tracklist_under(self, clip) -> None:
		"""Everything drawn under the cached tracklist texture: the playing
		row's gel (drawn fresh, so it follows a colour change) and the hover
		highlight."""
		old = sdl3.get_render_clip_rect(self.renderer)
		cx, cy, cw, ch = clip
		sdl3.set_render_clip_rect(self.renderer, sdl3.Rect(round(cx), round(cy), round(cw), round(ch)))
		for rect in self.playing_rows:
			if rect[1] + rect[3] >= cy and rect[1] <= cy + ch:
				self.gel(rect)
		sdl3.set_render_clip_rect(self.renderer, old)
		# No hover highlight: rows only light up when selected

	# -- scrollbar ----------------------------------------------------------------------------------

	def scroll_thumb(self, rect, hover: bool) -> None:
		x, y, w, h = rect
		# 10px track with a 2px clear border: a 6px pill
		inset = self.s(2)
		r = (w - inset * 2) / 2
		self.shape((x + inset, y + inset, w - inset * 2, h - inset * 2), r, mix(
			hsl(self.acc, 0.70, 0.55, 0.75 if hover else 0.55),
			rgba8(225, 232, 242, 0.55 if hover else 0.38), self.mono))

	# -- layout -------------------------------------------------------------------------------------

	def classic_seek_rect(self, pos, size) -> tuple[float, float, float, float]:
		"""The tube inside the classic bar's seek strip, clear of the glass edge."""
		h = self.s(12)
		return (pos[0] + self.s(4), pos[1] + self.s(6), size[0] - self.s(12), h)

	def gutter(self) -> int:
		return self.si(self.GUTTER)

	def edge_gap(self) -> int:
		return self.si(self.EDGE_GAP)

	def top_glass_height(self) -> int:
		# The top panel's own row (30px, or 100px for the art header) plus a
		# little glass above and below it
		row = 100 if self.gui.top_bar_mode2 else 30
		return self.si(row + self.TOP_H - 30)

	def top_glass_rect(self) -> tuple[int, int, int, int]:
		e = self.edge_gap()
		ww = self.tauon.window_size[0]
		return (e, e, ww - e * 2, self.top_glass_height())

	def bottom_glass_rect(self) -> tuple[int, int, int, int]:
		"""The bottom bar: a gap above it, the edge gap below and beside."""
		g = self.si(self.BOTTOM_GAP)
		e = self.edge_gap()
		ww, wh = self.tauon.window_size[0], self.tauon.window_size[1]
		by = self.gui.panelBY
		return (e, wh - by + g, ww - e * 2, by - g - e)

	def side_split_centre(self) -> float:
		"""The middle of the gutter between the side panel and the tracklist
		(rsp_split_x is the side panel's own edge, so the gap is all on one
		side of it)."""
		gui = self.gui
		half = self.gutter() / 2
		return gui.rsp_split_x + half if gui.rsp_on_left else gui.rsp_split_x - half

	def preset_rects(self) -> list[tuple[tuple[int, int, int, int], bool, float | None]]:
		"""(rect, tall, sheen) for every glass panel of the standard layout."""
		gui = self.gui
		wh = self.tauon.window_size[1]
		out = []
		top = self.top_glass_rect()
		out.append((top, False, None))
		mid_y = gui.panelY
		mid_h = wh - gui.panelY - gui.panelBY
		if gui.lsp and not gui.custom_mode and not gui.combo_mode:
			out.append(((gui.lsp_x, mid_y, gui.lspw, mid_h), True, 110))
		if gui.show_playlist or gui.rsp:
			if gui.plw > 4:
				out.append(((gui.playlist_left, mid_y, gui.plw, mid_h), True, 110))
		if gui.rsp:
			out.append(((gui.rsp_x, mid_y, gui.rspw, mid_h), True, 120))
		out.append((self.bottom_glass_rect(), False, None))
		return out

	def draw_preset_panels(self) -> None:
		for rect, tall, sheen in self.preset_rects():
			self.panel(rect, tall=tall, sheen_h=sheen)

	# -- standard layout bars, rendered into their glass ---------------------------------------------

	def render_preset_top(self) -> None:
		"""Draw the top panel inside the floating top glass. It renders through
		the custom layout's offscreen path, which reframes the window size and
		the input coordinates, so its tabs and buttons keep working."""
		tauon = self.tauon
		gui = self.gui
		gx, gy, gw, gh = self.top_glass_rect()
		row = round(gui.panelY2 if not gui.top_bar_mode2 else 100 * gui.scale)
		y = gy + (gh - row) // 2
		self.header_rect = (gx, y, gw, row)
		tauon.custom._draw_offscreen(_PresetTop(row), gx, y, gw, row, True)

	def render_preset_bottom(self) -> None:
		"""The bottom bar, a live region: its seek tube, orb and clock move
		every skin frame without the rest of the window being redrawn."""
		x, y, w, h = self.bottom_glass_rect()
		bar = _PresetBottom()
		self.live((x, y, w, h), lambda: self.tauon.custom._draw_offscreen(bar, x, y, w, h, True))


class _PresetTop:
	"""Adapter: the standard top panel, drawn at a (0, 0) origin."""

	offscreen = True

	def __init__(self, row: int) -> None:
		self.row = row

	def draw(self, tauon, x, y, w, h, content_rect=None) -> None:
		gui = tauon.gui
		# TopPanel lays itself out from panelY; for the duration it is its own row
		panel_y = gui.panelY
		gui.panelY = self.row
		try:
			tauon.top_panel.render()
		finally:
			gui.panelY = panel_y


class _PresetBottom:
	"""Adapter: whichever bottom bar the standard layout shows."""

	offscreen = True

	def draw(self, tauon, x, y, w, h, content_rect=None) -> None:
		gui = tauon.gui
		prefs = tauon.prefs
		tauon.ddt.text_background_colour = tauon.colours.bottom_panel_colour
		if prefs.feux_panel:
			tauon.feux_bar.render(h)
			return
		if not prefs.shuffle_lock:
			# Candy Factory's own compact panel
			tauon.aero.compact_bar.render(h)
			return
		bar = tauon.bottom_bar_ao1 if prefs.shuffle_lock else tauon.bottom_bar1
		panel_by = gui.panelBY
		gui.panelBY = round(h)
		try:
			bar.update()
			bar.render()
		finally:
			gui.panelBY = panel_by


class AquaBar:
	"""Candy Factory's compact playback panel: the concept's bottom bar.

	Transport orbs on the left (play larger, sitting a little high, stop
	set a little apart after forward), the
	track title, artist and times over the seek tube in the middle, and the
	mode pills and volume on the right. It stands in for the classic compact
	panel while the skin is on; the Feux panel keeps its own design.

	Draws against the bottom `height` px of the current window space, like
	the other bars, so the offscreen widget path can host it.
	"""

	# The concept's bar proportions (96px tall, 64px play orb lifted 5px, 40px
	# others) at a smaller size
	PANEL_H = 66
	# Quiet transport: one hero play orb, the rest etched glyphs on the glass.
	# Only the play orb shrinks with a short panel; back, forward and stop keep
	# the Full panel's sizes (FeuxBar) at any panel height
	PLAY_D = 52
	SIDE_D = 34
	STOP_D = 28
	PLAY_LIFT = 1
	# The whole transport sits this much below the panel's centre line
	TRANSPORT_DROP = 3

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.seek_drag = False
		self.vol_drag = False
		self.on_seek = False
		self.needles = Needles()

	def _s(self, v: float) -> int:
		return round(v * self.tauon.gui.scale)

	def _tip(self, x: float, y: float, text: str, tip=None) -> None:
		tauon = self.tauon
		sx, sy = tauon.inp.to_screen(x, y)
		(tip or tauon.tool_tip2).test(sx, sy, text)

	def width_right(self, a: dict) -> int:
		volume = 0 if self.tauon.prefs.volume_locked else self._s(30) + self._s(96) + self._s(22)
		return (self.tauon.feux_bar._pill_w(a["feux-shuffle"]) + self._s(8)
			+ self.tauon.feux_bar._pill_w(a["feux-repeat"]) + self._s(16)
			+ volume + round(a["feux-menu"].w))

	def render(self, height: float | None = None) -> None:
		tauon = self.tauon
		gui = tauon.gui
		inp = tauon.inp
		pctl = tauon.pctl
		ddt = tauon.ddt
		aero = tauon.aero
		feux = tauon.feux_bar
		a = feux._load_assets()

		w = round(tauon.window_size[0])
		h = round(height) if height is not None else round(tauon.window_size[1])
		top = round(tauon.window_size[1]) - h
		mid = top + h / 2
		# Shrink the play orb on a short panel (the custom layout's widget can be 51px)
		k = min(1.0, h / self._s(self.PANEL_H))
		play_d = self._s(self.PLAY_D) * k
		side_d = self._s(self.SIDE_D)
		pad_x = self._s(22)
		gap = self._s(26)
		playing = pctl.playing_state == PlayingState.PLAYING
		text_c = to_colour(aero.TEXT)
		muted_c = to_colour(aero.MUTED)
		ddt.text_background_colour = tauon.colours.bottom_panel_colour
		self.on_seek = False

		# -- transport ---------------------------------------------------------
		x = pad_x
		down = inp.mouse_down
		orb_mid = mid + self._s(self.TRANSPORT_DROP) * k

		def orb_button(cx: float, d: float, glyph, tip: str) -> tuple[bool, tuple]:
			rect = (round(cx - d / 2), round(orb_mid - d / 2), round(d), round(d))
			tauon.fields.add(rect)
			over = tauon.coll(rect)
			if over:
				self._tip(rect[0], top - self._s(4), tip)
			return over, rect

		cx = x + side_d / 2
		over, rect = orb_button(cx, side_d, a["feux-bb"], _("Back"))
		if over and inp.mouse_click:
			pctl.back()
		if over and inp.right_click:
			tauon.toggle_repeat()
			tauon.toast(_("Repeat On") if pctl.repeat_mode else _("Repeat Off"))
			inp.right_click = False
		aero.ghost(cx, orb_mid, side_d, a["feux-bb"], hover=over, pressed=over and down, nudge=1)
		x += side_d + self._s(10)

		cx = x + play_d / 2
		play_mid = orb_mid - self._s(self.PLAY_LIFT) * k   # the concept lifts the play orb a little
		rect = (round(cx - play_d / 2), round(play_mid - play_d / 2), round(play_d), round(play_d))
		tauon.fields.add(rect)
		over = tauon.coll(rect)
		if over:
			if inp.mouse_click:
				if playing or pctl.playing_state == PlayingState.PAUSED:
					pctl.pause()
				else:
					pctl.play()
				inp.mouse_click = False
			if inp.right_click:
				pctl.stop()
				inp.right_click = False
			self._tip(rect[0], top - self._s(4), _("Pause") if playing else _("Play"))
		glyph = a["feux-pause"] if playing else a["feux-play"]
		aero.liquid_orb(cx, play_mid, play_d, glyph, hover=over, pressed=over and down)
		x += play_d + self._s(10)

		cx = x + side_d / 2
		over, rect = orb_button(cx, side_d, a["feux-ff"], _("Forward"))
		if over and inp.mouse_click:
			pctl.advance()
		if over and inp.right_click:
			tauon.toggle_random()
			tauon.toast(_("Shuffle On") if pctl.random_mode else _("Shuffle Off"))
			inp.right_click = False
		aero.ghost(cx, orb_mid, side_d, a["feux-ff"], hover=over, pressed=over and down, nudge=-1)
		x += side_d + self._s(12)

		# Stop, set a little apart from the skip pair
		stop_d = self._s(self.STOP_D)
		cx = x + stop_d / 2
		over, rect = orb_button(cx, stop_d, a["feux-stop"], _("Stop"))
		if over and inp.mouse_click:
			pctl.stop()
		if over and inp.right_click:
			tauon.stop_menu.activate(position=(rect[0], orb_mid - self._s(6)))
			inp.right_click = False
		aero.ghost(cx, orb_mid, stop_d, a["feux-stop"], hover=over, pressed=over and down)
		x += stop_d

		# -- right: mode pills, volume, menu ------------------------------------
		right_w = self.width_right(a)
		show_right = w - x - gap * 2 - right_w > self._s(160)
		if show_right:
			right_x = w - pad_x - right_w
			self._draw_right(a, right_x, top, mid, h)
		else:
			# Narrow: the modes and volume go, the playback menu stays
			right_x = w - pad_x - round(a["feux-menu"].w)
			self._draw_menu(a, right_x, top, mid)

		# -- middle: title line over the seek tube ------------------------------
		left = x + gap
		right = right_x - (gap if show_right else self._s(14))
		width = right - left
		if width < self._s(60):
			return
		track = pctl.playing_object()
		tube_h = self._s(14)
		block = self._s(18) + self._s(7) + tube_h
		line_y = mid - block / 2 + self._s(9)
		tube_y = round(mid + block / 2 - tube_h)
		length = pctl.playing_length

		# The shared time mode, as on the other panels; a click cycles it
		if length > 0 and pctl.playing_state != PlayingState.STOPPED:
			time_text, total_text = feux._time_texts()
			times = time_text if total_text is None else f"{time_text} / {total_text}"
		else:
			times = ""
		times_w = feux._time_w(times) if times else 0
		# The concept sets the times a little lower, closer to the tube, and a
		# little in from the right edge
		time_dx = self._s(6)
		time_dy = self._s(4)
		if times:
			time_y = feux._text_y(212, line_y) + time_dy
			time_end = right + 1 - time_dx
			if total_text is not None:
				total_c = aero.time_total_colour()
				total_w = feux._time_w(total_text)
				slash_w = ddt.get_text_w(" / ", 212)
				total_x = time_end - total_w
				ddt.text((total_x, time_y), total_text, total_c, 212)
				ddt.text((total_x - slash_w, time_y), " / ", total_c, 212)
				time_end = total_x - slash_w
			ddt.text((time_end, time_y, 1), time_text, aero.time_elapsed_colour(), 212)
			times_rect = (round(right - times_w - self._s(4) - time_dx), round(line_y - self._s(10) + time_dy), round(times_w + self._s(8)), self._s(20))
			tauon.fields.add(times_rect)
			if tauon.coll(times_rect) and inp.mouse_click:
				tauon.bottom_bar1.next_time_mode()
				inp.mouse_click = False
				gui.request_frame()
		text_room = width - times_w - self._s(12) - time_dx
		if track is not None and text_room > self._s(30):
			# Both runs sit on the title's baseline. Cap-centring each size on
			# its own left the smaller artist a pixel high of the title
			base_y = ddt.text_baseline(213, feux._text_y(213, line_y), TextAnchor.LEGACY)
			title = track.title or track.filename
			title_w = ddt.text((left, base_y), title, text_c, 213, max_w=text_room, anchor=TextAnchor.BASELINE)
			artist = track.artist or ""
			artist_w = 0
			room = text_room - (title_w or 0) - self._s(8)
			if artist and room > self._s(24):
				artist_w = ddt.text((left + (title_w or 0) + self._s(8), base_y), artist, muted_c, 12, max_w=room, anchor=TextAnchor.BASELINE) or 0
			title_rect = (left, round(line_y - self._s(10)), round(text_room), self._s(20))
			# A right-click only counts over the text itself; the empty run
			# after it belongs to the panel menu, as elsewhere on the bar
			drawn_w = (title_w or 0) + (self._s(8) + artist_w if artist_w else 0)
			text_rect = (left, title_rect[1], round(min(text_room, drawn_w)), self._s(20))
			radio = pctl.playing_state == PlayingState.URL_STREAM
			if tauon.coll(title_rect) and (pctl.playing_ready() or radio):
				if inp.mouse_click and not radio:
					pctl.show_current()
				if inp.right_click and tauon.coll(text_rect):
					tauon.activate_now_playing_menu()
					inp.right_click = False

		# The seek tube
		tube = (left, tube_y, width, tube_h)
		reach = self._s(6)
		# The waveform swells to this half height, clear of the title line
		wave_reach = self._s(12) * k if tauon.waveform_showing() else 0
		reach = max(reach, round(wave_reach - tube_h / 2) + self._s(2))
		hit = (left, tube_y - reach, width, tube_h + reach * 2)
		tauon.fields.add(hit)
		if tauon.coll(hit) and not tauon.prefs.shuffle_lock:
			self.on_seek = True
			inp.global_clicked = True
			if inp.mouse_click:
				self.seek_drag = True
			if inp.mouse_wheel != 0:
				pctl.seek_time(pctl.playing_time + inp.mouse_wheel * 3)
			if inp.right_click:
				pctl.pause()
				inp.right_click = False
		progress = 0.0
		if length > 0:
			progress = min(1.0, max(0.0, pctl.playing_time / length))
		if self.seek_drag:
			gui.update_on_drag = True
			gui.request_frame()
			progress = min(1.0, max(0.0, (inp.mouse_position[0] - left) / max(1, width)))
			if not inp.mouse_down:
				self.seek_drag = False
				if pctl.playing_ready():
					pctl.seek_decimal(progress)
		if wave_reach:
			aero.wave_tube(tube, progress, self.needles, wave_reach, playing=playing, hover=self.on_seek)
		else:
			aero.tube(tube, progress, playing=playing, bubbles=True, smooth=True)
		tauon.draw_ab_repeat_markers(left, tube_y, width, tube_h)
		gui.seek_bar_rect = (left, tube_y, round(width * progress), tube_h)

		# Right-click anywhere unclaimed opens the panel menu; the wheel sets volume
		panel = (0, top, w, h)
		if inp.right_click and tauon.coll(panel):
			tauon.mode_menu.activate()
			inp.right_click = False
		if inp.mouse_wheel != 0 and tauon.coll(panel) and not self.on_seek and not tauon.prefs.volume_locked:
			pctl.player_volume = min(100, max(0, pctl.player_volume + inp.mouse_wheel * tauon.prefs.volume_wheel_increment))
			pctl.set_volume()
			gui.request_frame()

	def _draw_right(self, a: dict, x: float, top: float, mid: float, h: float) -> None:
		tauon = self.tauon
		gui = tauon.gui
		inp = tauon.inp
		pctl = tauon.pctl
		aero = tauon.aero
		feux = tauon.feux_bar
		pill_h = self._s(26)

		if not tauon.prefs.shuffle_lock:
			# Shuffle
			icon = a["feux-shuffle-a"] if pctl.album_shuffle_mode else a["feux-shuffle"] if pctl.random_mode else a["feux-shuffle-off"]
			pw = feux._pill_w(a["feux-shuffle"])
			rect = (round(x), round(mid - pill_h / 2), pw, pill_h)
			tauon.fields.add(rect)
			over = tauon.coll(rect)
			if over:
				if inp.mouse_click:
					tauon.toggle_random()
				if inp.right_click:
					tauon.shuffle_menu.activate(position=(x + pw, mid + self._s(14)))
					inp.right_click = False
				self._tip(x, top - self._s(4), _("Shuffle"), tauon.tool_tip)
			feux._aero_pill(aero, round(x), round(mid), pw, icon, bool(pctl.random_mode), over)
			x += pw + self._s(8)
			# Repeat
			icon = a["feux-repeat-a"] if pctl.album_repeat_mode else a["feux-repeat"] if pctl.repeat_mode else a["feux-repeat-off"]
			pw = feux._pill_w(a["feux-repeat"])
			rect = (round(x), round(mid - pill_h / 2), pw, pill_h)
			tauon.fields.add(rect)
			over = tauon.coll(rect)
			if over:
				if inp.mouse_click:
					tauon.toggle_repeat()
				if inp.right_click:
					tauon.repeat_menu.activate(position=(x + pw, mid + self._s(14)))
					inp.right_click = False
				self._tip(x, top - self._s(4), _("Repeat album") if pctl.album_repeat_mode else _("Repeat track"), tauon.tool_tip)
			feux._aero_pill(aero, round(x), round(mid), pw, icon, bool(pctl.repeat_mode), over)
			x += pw + self._s(16)
		else:
			x += feux._pill_w(a["feux-shuffle"]) + self._s(8) + feux._pill_w(a["feux-repeat"]) + self._s(16)

		if tauon.prefs.volume_locked:
			gui.volume_bar_rect = (0, 0, 0, 0)
			self._draw_menu(a, x, top, mid)
			return

		# Volume: speaker, then the tube (clear of the grip, which overhangs
		# the tube's start at low volume)
		aero.speaker(x, mid, self._s(17), to_colour(aero.TEXT))
		x += self._s(30)
		vol_w = self._s(96)
		tube_h = self._s(14)
		vol = (round(x), round(mid - tube_h / 2), vol_w, tube_h)
		hit = (vol[0], vol[1] - self._s(8), vol_w, tube_h + self._s(16))
		tauon.fields.add(hit)
		if tauon.coll(hit):
			inp.global_clicked = True
			if inp.mouse_click:
				self.vol_drag = True
			if inp.right_click:
				pctl.toggle_mute()
				inp.right_click = False
		if self.vol_drag:
			gui.update_on_drag = True
			gui.request_frame()
			pctl.player_volume = int(min(1.0, max(0.0, (inp.mouse_position[0] - vol[0]) / max(1, vol_w))) * 100)
			if not inp.mouse_down:
				self.vol_drag = False
				pctl.set_volume(True)
			else:
				pctl.set_volume(False)
		level = min(100, max(0, pctl.player_volume)) / 100
		aero.tube(vol, level, shimmer=False)
		gui.volume_bar_rect = (vol[0], vol[1], round(vol_w * level), tube_h)
		x += vol_w + self._s(22)
		self._draw_menu(a, x, top, mid)

	def _draw_menu(self, a: dict, x: float, top: float, mid: float) -> None:
		"""Playback menu (left click) / panel menu (right click), as on the other bars."""
		tauon = self.tauon
		inp = tauon.inp
		aero = tauon.aero
		feux = tauon.feux_bar
		icon = a["feux-menu"]
		rect = (round(x - self._s(6)), round(mid - self._s(15)), round(icon.w + self._s(12)), self._s(30))
		tauon.fields.add(rect)
		colour = to_colour(aero.TEXT if tauon.extra_menu.active else aero.MUTED)
		if tauon.coll(rect):
			colour = to_colour(aero.TEXT)
			if inp.mouse_click or inp.right_click:
				target = tauon.mode_menu if inp.right_click else tauon.extra_menu
				if target.active:
					feux._close(target)
				elif not target.click_dismissed:
					target.activate(position=(max(0, x + icon.w - round(target.w)), top), bottom_anchor=True)
				inp.right_click = False
		icon.render(round(x), round(mid - icon.h / 2), colour)
