"""Hand dragged files to sandboxed apps through the FileTransfer portal (#562)

A Flatpak or Snap app that takes a drop can't open a path it hasn't been
given access to, so a text/uri-list alone fails there. GTK and Qt also offer
a key from org.freedesktop.portal.FileTransfer, under the mime types below;
the receiving app calls RetrieveFiles with it and gets document-portal paths
it can open. Apps outside a sandbox just get the real paths back.

This works the same whether Tauon itself runs in Flatpak or not: the
document portal is reachable from inside the sandbox. Blocking D-Bus calls;
use it from a worker thread, except available() which runs once.
"""

# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import contextlib
import logging
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
	from gi.repository import Gio, GLib

# GTK 4 and Qt 6 read the first, GTK 3 the second; both carry the same key
MIME_TYPES = (b"application/vnd.portal.filetransfer", b"application/vnd.portal.files")

DOCUMENTS_NAME = "org.freedesktop.portal.Documents"
DOCUMENTS_PATH = "/org/freedesktop/portal/documents"
FILE_TRANSFER = "org.freedesktop.portal.FileTransfer"

# Fds per AddFiles call, as GTK sends them; the kernel takes at most 253 per message
FILE_BATCH = 16
CALL_TIMEOUT = 5000  # ms


class FileTransfer:
	"""One FileTransfer key per drag"""

	def __init__(self) -> None:
		self.bus: Gio.DBusConnection | None = None
		self.unavailable = False
		self.key: str | None = None

	def call(self, method: str, parameters: GLib.Variant, fds: Gio.UnixFDList | None = None) -> GLib.Variant:
		from gi.repository import Gio  # noqa: PLC0415

		result, _out_fds = self.bus.call_with_unix_fd_list_sync(
			DOCUMENTS_NAME, DOCUMENTS_PATH, FILE_TRANSFER, method, parameters,
			None, Gio.DBusCallFlags.NONE, CALL_TIMEOUT, fds, None)
		return result

	def available(self) -> bool:
		"""Whether the portal can be reached; checked once"""
		if self.bus is not None:
			return True
		if self.unavailable:
			return False
		try:
			from tauon.t_modules.t_dbus import name_available, session_bus  # noqa: PLC0415

			bus = session_bus()
			if not name_available(bus, DOCUMENTS_NAME, CALL_TIMEOUT):
				logging.info("No document portal, sandboxed apps can't take tracks dragged out of Tauon")
				self.unavailable = True
				return False
			self.bus = bus
			return True
		except Exception:
			logging.exception("Couldn't reach the FileTransfer portal")
			self.unavailable = True
			return False

	def key_for(self, paths: list[str]) -> str | None:
		"""Start a transfer of these files and return its key; None on failure"""
		if not self.available():
			return None
		from gi.repository import Gio, GLib  # noqa: PLC0415

		self.stop()
		try:
			# autostop ends the transfer once the receiver has retrieved the files
			options = {"writable": GLib.Variant("b", False), "autostop": GLib.Variant("b", True)}
			key = self.call("StartTransfer", GLib.Variant("(a{sv})", (options,))).unpack()[0]
			added = 0
			for start in range(0, len(paths), FILE_BATCH):
				fds = []
				try:
					for path in paths[start:start + FILE_BATCH]:
						with contextlib.suppress(OSError):
							fds.append(os.open(path, os.O_PATH | os.O_CLOEXEC))
					if fds:
						added += len(fds)
						# append() dups each fd, ours are still closed below
						fd_list = Gio.UnixFDList()
						handles = [fd_list.append(fd) for fd in fds]
						self.call("AddFiles", GLib.Variant("(saha{sv})", (key, handles, {})), fd_list)
				finally:
					for fd in fds:
						os.close(fd)
		except Exception:
			logging.exception("Couldn't start a FileTransfer for the dragged tracks")
			return None
		self.key = key
		logging.info("Drag out: FileTransfer key for %d of %d file(s)", added, len(paths))
		return key

	def stop(self) -> None:
		"""End the last transfer if nobody retrieved it"""
		key, self.key = self.key, None
		if key and self.bus is not None:
			from gi.repository import GLib  # noqa: PLC0415

			# Already gone if the receiver took the files
			with contextlib.suppress(Exception):
				self.call("StopTransfer", GLib.Variant("(s)", (key,)))
