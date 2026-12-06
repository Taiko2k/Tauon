"""Drag tracks out of Tauon into other apps on Wayland (#562)

SDL can take drops but can't start a drag. When an internal track drag
leaves the window with the left button still held, start() offers the
tracks' files as text/uri-list through a wl_data_device of our own.
wl_data_device.start_drag needs the serial of that button press, which
t_wayland_activation already sees on its private queue, so this shares
its connection.

The data device exists only for the drag: compositors send a client's
drags to one of its data devices (Mutter the newest), so a lasting one
would take incoming drops away from SDL's.

Other apps ask for the data while the drag runs, and Tauon's main loop
can sleep for a second or sit inside SDL reading the same drop (a drop
back on Tauon), so a thread dispatches the private queue until it ends.

Sandboxed receivers (Flatpak or Snap) can't open a bare path, so the files
are also offered through the FileTransfer portal (t_file_transfer). That
covers Tauon's own Flatpak too: its files sit at their host paths, and the
document portal is reachable from inside the sandbox.

Local files only, like the macOS drag: network tracks have no file and
CUE tracks drag their whole file.
"""

# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import contextlib
import ctypes
import io
import logging
import math
import os
import select
import threading
import time
import urllib.parse
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw

from tauon.t_modules import t_native as sdl3
from tauon.t_modules.t_file_transfer import MIME_TYPES as PORTAL_MIME_TYPES
from tauon.t_modules.t_file_transfer import FileTransfer
from tauon.t_modules.t_macos_drag import dragged_track_paths
from tauon.t_modules.t_wayland_activation import COMPOSITOR_NAME, DATA_DEVICE_MANAGER_NAME, SHM_NAME
from tauon.t_modules.t_wayland_blur import WL_MARSHAL_FLAG_DESTROY

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon
	from tauon.t_modules.t_wayland_activation import WaylandActivation

URI_LIST = b"text/uri-list"

# wl_data_device_manager requests
MANAGER_CREATE_DATA_SOURCE = 0
MANAGER_GET_DATA_DEVICE = 1
# wl_data_source requests
SOURCE_OFFER = 0
SOURCE_DESTROY = 1
SOURCE_SET_ACTIONS = 2
# wl_data_device requests
DEVICE_START_DRAG = 0
DEVICE_RELEASE = 2
# wl_data_offer requests
OFFER_DESTROY = 2
# wl_compositor, wl_surface, wl_shm, wl_shm_pool, wl_buffer requests
COMPOSITOR_CREATE_SURFACE = 0
SURFACE_DESTROY = 0
SURFACE_ATTACH = 1
SURFACE_DAMAGE = 2
SURFACE_COMMIT = 6
SURFACE_SET_BUFFER_SCALE = 8
SHM_CREATE_POOL = 0
POOL_CREATE_BUFFER = 0
POOL_DESTROY = 1
BUFFER_DESTROY = 0

DND_ACTION_COPY = 1
SHM_FORMAT_ARGB8888 = 0
# Highest versions whose events we listen for
MANAGER_VERSION = 3
COMPOSITOR_VERSION = 4

# Icon size in logical pixels
ICON_SIZE = 64
# Stop waiting for a target that took the drop but never finished it
FINISH_TIMEOUT = 30.0
# Drops SDL reports this soon after our drag are taken to be our own coming back
OWN_DROP_GRACE = 2.0

# Listener signatures, (data, proxy, event args...)
U32 = ctypes.c_uint32
I32 = ctypes.c_int32
PTR = ctypes.c_void_p
STR = ctypes.c_char_p
BARE = ctypes.CFUNCTYPE(None, PTR, PTR)
SOURCE_TARGET = ctypes.CFUNCTYPE(None, PTR, PTR, STR)
SOURCE_SEND = ctypes.CFUNCTYPE(None, PTR, PTR, STR, I32)
SOURCE_ACTION = ctypes.CFUNCTYPE(None, PTR, PTR, U32)
DEVICE_DATA_OFFER = ctypes.CFUNCTYPE(None, PTR, PTR, PTR)
DEVICE_ENTER = ctypes.CFUNCTYPE(None, PTR, PTR, U32, PTR, I32, I32, PTR)
DEVICE_MOTION = ctypes.CFUNCTYPE(None, PTR, PTR, U32, I32, I32)
DEVICE_SELECTION = ctypes.CFUNCTYPE(None, PTR, PTR, PTR)


def uri_list(paths: list[str]) -> bytes:
	return b"".join(
		b"file://" + urllib.parse.quote(os.fsencode(path), safe=b"/").encode() + b"\r\n" for path in paths)


class WaylandDragOut:
	"""Turns an internal track drag that leaves the window into a Wayland drag"""

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.unavailable = False
		self.manager: int | None = None
		self.compositor: int | None = None
		self.shm: int | None = None
		self.listeners: dict[str, ctypes.Array] = {}
		self.keep_alive: list = []

		# The drag in progress; touched by its thread once started
		self.active = False
		self.data = b""
		self.paths: list[str] = []
		self.device: int | None = None
		self.source: int | None = None
		self.icon: int | None = None
		self.buffer: int | None = None
		self.offers: list[int] = []
		self.done = False
		self.dropped_at = 0.0
		self.result = ""
		self.ended_at = 0.0
		self.skip_reason = ""
		self.file_transfer = FileTransfer()
		self.portal_key: bytes | None = None

	@property
	def wl(self) -> WaylandActivation:
		return self.tauon.wayland_activation

	# --- Public interface

	def start(self) -> bool:
		"""Start a drag of the selected tracks if the left button is still held; True if started"""
		if self.unavailable or self.active:
			return False
		wl = self.wl
		wl.drain()
		if not wl.attached:
			return self.skip("no Wayland connection")
		if wl.left_press_serial is None:
			return self.skip("no held left button press seen")
		try:
			if not self.bind_globals():
				self.unavailable = True
				return False
			paths = dragged_track_paths(self.tauon)
			if not paths:
				return self.skip("no local files selected")
			origin = sdl3.get_window_pointer_property(
				self.tauon.t_window, sdl3.SDL_PROP_WINDOW_WAYLAND_SURFACE_POINTER)
			if not origin:
				return self.skip("no window surface")
			self.skip_reason = ""
			return self.begin(paths, origin, wl.left_press_serial)
		except Exception:
			logging.exception("Failed to start a drag out of Tauon")
			self.unavailable = True
			return False

	def skip(self, reason: str) -> bool:
		"""Log why a drag wasn't started, once per reason in a row"""
		if reason != self.skip_reason:
			self.skip_reason = reason
			logging.info("Drag out: not started, %s", reason)
		return False

	def owns_drop(self) -> bool:
		"""Whether a drop SDL reports is our own drag landing back on Tauon"""
		return self.active or time.monotonic() - self.ended_at < OWN_DROP_GRACE

	# --- The drag

	def begin(self, paths: list[str], origin: int, serial: int) -> bool:
		wl = self.wl
		version = wl.lib.wl_proxy_get_version(ctypes.c_void_p(self.manager))
		device = wl.marshal(
			self.manager, MANAGER_GET_DATA_DEVICE, ctypes.byref(wl.interfaces["data_device"]), version, 0,
			None, ctypes.c_void_p(wl.seat))
		source = wl.marshal(
			self.manager, MANAGER_CREATE_DATA_SOURCE, ctypes.byref(wl.interfaces["data_source"]), version, 0, None)
		if not device or not source:
			for proxy, opcode in ((source, SOURCE_DESTROY), (device, DEVICE_RELEASE)):
				if proxy:
					wl.marshal(proxy, opcode, None, version, WL_MARSHAL_FLAG_DESTROY)
			return False

		self.paths = paths
		self.data = uri_list(paths)
		self.portal_key = None
		self.device = device
		self.source = source
		self.offers = []
		self.done = False
		self.dropped_at = 0.0
		self.result = "cancelled"
		self.add_listener(device, "device")
		self.add_listener(source, "source")
		wl.marshal(source, SOURCE_OFFER, None, version, 0, ctypes.c_char_p(URI_LIST))
		if self.file_transfer.available():
			for mime_type in PORTAL_MIME_TYPES:
				wl.marshal(source, SOURCE_OFFER, None, version, 0, ctypes.c_char_p(mime_type))
		if version >= 3:
			wl.marshal(source, SOURCE_SET_ACTIONS, None, version, 0, ctypes.c_uint32(DND_ACTION_COPY))

		self.icon, self.buffer, icon_size, icon_scale = self.make_icon(paths)
		wl.marshal(
			device, DEVICE_START_DRAG, None, version, 0,
			ctypes.c_void_p(source), ctypes.c_void_p(origin), ctypes.c_void_p(self.icon), ctypes.c_uint32(serial))
		if self.icon:
			# The surface only becomes the drag icon at start_drag, so its content follows it
			surface_version = wl.lib.wl_proxy_get_version(ctypes.c_void_p(self.icon))
			if icon_scale > 1:
				wl.marshal(self.icon, SURFACE_SET_BUFFER_SCALE, None, surface_version, 0, ctypes.c_int32(icon_scale))
			# A first attach's offset places the icon against the pointer: centre it
			wl.marshal(
				self.icon, SURFACE_ATTACH, None, surface_version, 0,
				ctypes.c_void_p(self.buffer), ctypes.c_int32(-icon_size // 2), ctypes.c_int32(-icon_size // 2))
			wl.marshal(
				self.icon, SURFACE_DAMAGE, None, surface_version, 0,
				ctypes.c_int32(0), ctypes.c_int32(0), ctypes.c_int32(icon_size), ctypes.c_int32(icon_size))
			wl.marshal(self.icon, SURFACE_COMMIT, None, surface_version, 0)
		wl.lib.wl_display_flush(ctypes.c_void_p(wl.display))

		self.active = True
		logging.info("Drag out: started with %d file(s)", len(paths))
		threading.Thread(target=self.run, name="WaylandDragOut", daemon=True).start()
		return True

	def run(self) -> None:
		"""Dispatch the private queue until the drag ends, then tidy up"""
		wl = self.wl
		lib = wl.lib
		display = ctypes.c_void_p(wl.display)
		queue = ctypes.c_void_p(wl.queue)
		poller = select.poll()
		poller.register(lib.wl_display_get_fd(display), select.POLLIN)
		try:
			with wl.queue_lock:
				while not self.done and not wl.unavailable:
					if self.dropped_at and time.monotonic() - self.dropped_at > FINISH_TIMEOUT:
						logging.warning("Drag out: the drop was never finished, no longer waiting for it")
						break
					# The standard multi-threaded read: SDL's thread reads the same fd
					if lib.wl_display_prepare_read_queue(display, queue) != 0:
						lib.wl_display_dispatch_queue_pending(display, queue)
						continue
					lib.wl_display_flush(display)
					if poller.poll(100):
						if lib.wl_display_read_events(display) < 0:
							break
					else:
						lib.wl_display_cancel_read(display)
					lib.wl_display_dispatch_queue_pending(display, queue)
				self.finish()
		except Exception:
			logging.exception("Drag out of Tauon failed")
			self.unavailable = True
		finally:
			self.ended_at = time.monotonic()
			self.active = False
			# The release went to the drag, so the press serial is spent
			wl.left_press_serial = None
			self.tauon.gui.request_frame()
		logging.info("Drag out: %s", self.result)

	def finish(self) -> None:
		"""Destroy the drag's objects; queue lock held"""
		wl = self.wl
		for offer in self.offers:
			wl.marshal(offer, OFFER_DESTROY, None, 1, WL_MARSHAL_FLAG_DESTROY)
		self.offers = []
		if self.source:
			wl.marshal(self.source, SOURCE_DESTROY, None, 1, WL_MARSHAL_FLAG_DESTROY)
		if self.device:
			wl.marshal(self.device, DEVICE_RELEASE, None, 1, WL_MARSHAL_FLAG_DESTROY)
		if self.icon:
			wl.marshal(self.icon, SURFACE_DESTROY, None, 1, WL_MARSHAL_FLAG_DESTROY)
		if self.buffer:
			wl.marshal(self.buffer, BUFFER_DESTROY, None, 1, WL_MARSHAL_FLAG_DESTROY)
		self.source = self.device = self.icon = self.buffer = None
		wl.lib.wl_display_flush(ctypes.c_void_p(wl.display))

	# --- Event handlers (drag thread, or the main thread's drain before it starts)

	def on_send(self, _data: int, _source: int, mime_type: bytes, fd: int) -> None:
		try:
			data = b""
			if mime_type == URI_LIST:
				data = self.data
			elif mime_type in PORTAL_MIME_TYPES:
				# Registered only once a receiver asks, so plain drops leave no transfer behind
				if self.portal_key is None:
					key = self.file_transfer.key_for(self.paths)
					self.portal_key = key.encode() + b"\0" if key else b""
				# NUL-terminated, as GTK writes it
				data = self.portal_key
			logging.info(
				"Drag out: receiver asked for %s, sending %s", mime_type.decode(errors="replace"),
				f"{len(data)} bytes" if data else "nothing (FileTransfer failed)")
			view = memoryview(data)
			while view:
				view = view[os.write(fd, view):]
		except OSError as e:
			logging.warning("Drag out: couldn't send the files: %s", e)
		finally:
			with contextlib.suppress(OSError):
				os.close(fd)

	def on_cancelled(self, _data: int, _source: int) -> None:
		self.done = True

	def on_drop_performed(self, _data: int, _source: int) -> None:
		self.dropped_at = time.monotonic()
		self.result = "dropped, waiting for the target"

	def on_finished(self, _data: int, _source: int) -> None:
		self.result = "dropped"
		self.done = True

	def on_data_offer(self, _data: int, _device: int, offer: int) -> None:
		# Drags over Tauon and the clipboard; SDL's own data device handles those
		if offer:
			self.offers.append(offer)

	# --- Setup

	def bind_globals(self) -> bool:
		if self.manager:
			return True
		wl = self.wl
		if DATA_DEVICE_MANAGER_NAME not in wl.globals:
			logging.info("Compositor has no wl_data_device_manager, tracks can't be dragged out")
			return False
		name, version = wl.globals[DATA_DEVICE_MANAGER_NAME]
		self.manager = wl.bind(name, wl.interfaces["data_device_manager"], min(version, MANAGER_VERSION))
		# The icon is optional
		if COMPOSITOR_NAME in wl.globals and SHM_NAME in wl.globals:
			name, version = wl.globals[COMPOSITOR_NAME]
			self.compositor = wl.bind(name, wl.interfaces["compositor"], min(version, COMPOSITOR_VERSION))
			name, _version = wl.globals[SHM_NAME]
			self.shm = wl.bind(name, wl.interfaces["shm"], 1)
		self.build_listeners()
		return bool(self.manager)

	def build_listeners(self) -> None:
		def ignore(*_args: object) -> None:
			return

		specs = {
			"source": (
				(SOURCE_TARGET, ignore),
				(SOURCE_SEND, self.on_send),
				(BARE, self.on_cancelled),
				(BARE, self.on_drop_performed),
				(BARE, self.on_finished),
				(SOURCE_ACTION, ignore),
			),
			"device": (
				(DEVICE_DATA_OFFER, self.on_data_offer),
				(DEVICE_ENTER, ignore),
				(BARE, ignore),
				(DEVICE_MOTION, ignore),
				(BARE, ignore),
				(DEVICE_SELECTION, ignore),
			),
		}
		for key, handlers in specs.items():
			callbacks = [kind(handler) for kind, handler in handlers]
			self.listeners[key] = (ctypes.c_void_p * len(callbacks))(
				*(ctypes.cast(c, ctypes.c_void_p) for c in callbacks))
			self.keep_alive.extend(callbacks)

	def add_listener(self, proxy: int, key: str) -> None:
		self.wl.lib.wl_proxy_add_listener(
			ctypes.c_void_p(proxy), ctypes.cast(self.listeners[key], ctypes.c_void_p), None)

	# --- Icon

	def make_icon(self, paths: list[str]) -> tuple[int | None, int | None, int, int]:
		"""A surface and buffer showing the first track's art: (surface, buffer, logical size, scale)"""
		if not self.compositor or not self.shm:
			return None, None, 0, 1
		try:
			display_scale = sdl3.get_window_display_scale(self.tauon.t_window) or 1.0
			scale = max(1, math.ceil(display_scale))
			pixels = self.icon_pixels(ICON_SIZE * scale, len(paths))
			if pixels is None:
				return None, None, 0, 1
			buffer = self.shm_buffer(pixels, ICON_SIZE * scale)
			if not buffer:
				return None, None, 0, 1
			wl = self.wl
			version = wl.lib.wl_proxy_get_version(ctypes.c_void_p(self.compositor))
			surface = wl.marshal(
				self.compositor, COMPOSITOR_CREATE_SURFACE, ctypes.byref(wl.interfaces["surface"]), version, 0, None)
			if not surface:
				wl.marshal(buffer, BUFFER_DESTROY, None, 1, WL_MARSHAL_FLAG_DESTROY)
				return None, None, 0, 1
			return surface, buffer, ICON_SIZE, scale if version >= 3 else 1
		except Exception:
			logging.exception("Drag out: couldn't make the drag icon")
			return None, None, 0, 1

	def icon_pixels(self, size: int, count: int) -> bytes | None:
		"""Premultiplied ARGB8888 of the art with rounded corners, a stack behind it for several files"""
		track = self.dragged_track()
		art = None
		if track is not None:
			with contextlib.suppress(Exception):
				thumb = self.tauon.album_art_gen.save_thumb(track, (size, size), None, png=True, zoom=True)
				if isinstance(thumb, io.BytesIO):
					art = Image.open(thumb).convert("RGBA")
		if art is None:
			return None

		radius = max(2, size // 12)
		inset = size // 10 if count > 1 else 0
		face = size - inset
		art = art.resize((face, face), Image.Resampling.LANCZOS)
		mask = Image.new("L", (face, face), 0)
		ImageDraw.Draw(mask).rounded_rectangle((0, 0, face - 1, face - 1), radius, fill=235)
		image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
		if inset:
			ImageDraw.Draw(image).rounded_rectangle(
				(inset, 0, size - 1, face - 1), radius, fill=(70, 70, 70, 200))
		image.paste(art, (0, inset), mask)
		red, green, blue, alpha = image.convert("RGBa").split()
		return Image.merge("RGBA", (blue, green, red, alpha)).tobytes()

	def dragged_track(self) -> object | None:
		pctl = self.tauon.pctl
		for position in self.tauon.gui.shift_selection:
			if 0 <= position < len(pctl.default_playlist):
				return pctl.get_track(pctl.default_playlist[position])
		return None

	def shm_buffer(self, pixels: bytes, size: int) -> int | None:
		wl = self.wl
		fd = os.memfd_create("tauon-drag-icon", os.MFD_CLOEXEC)
		try:
			os.ftruncate(fd, len(pixels))
			os.pwrite(fd, pixels, 0)
			# libwayland duplicates the fd as it sends it
			pool = wl.marshal(
				self.shm, SHM_CREATE_POOL, ctypes.byref(wl.interfaces["shm_pool"]), 1, 0,
				None, ctypes.c_int32(fd), ctypes.c_int32(len(pixels)))
		finally:
			os.close(fd)
		if not pool:
			return None
		buffer = wl.marshal(
			pool, POOL_CREATE_BUFFER, ctypes.byref(wl.interfaces["buffer"]), 1, 0,
			None, ctypes.c_int32(0), ctypes.c_int32(size), ctypes.c_int32(size), ctypes.c_int32(size * 4),
			ctypes.c_uint32(SHM_FORMAT_ARGB8888))
		wl.marshal(pool, POOL_DESTROY, None, 1, WL_MARSHAL_FLAG_DESTROY)
		return buffer
