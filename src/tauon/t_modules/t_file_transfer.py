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
	from dbus.bus import BusConnection

# GTK 4 and Qt 6 read the first, GTK 3 the second; both carry the same key
MIME_TYPES = (b"application/vnd.portal.filetransfer", b"application/vnd.portal.files")

DOCUMENTS_NAME = "org.freedesktop.portal.Documents"
DOCUMENTS_PATH = "/org/freedesktop/portal/documents"
FILE_TRANSFER = "org.freedesktop.portal.FileTransfer"

# Fds per AddFiles call, as GTK sends them; the kernel takes at most 253 per message
FILE_BATCH = 16
CALL_TIMEOUT = 5


class FileTransfer:
	"""One FileTransfer key per drag, on a private bus connection"""

	def __init__(self) -> None:
		self.bus: BusConnection | None = None
		self.portal = None
		self.unavailable = False
		self.key: str | None = None

	def available(self) -> bool:
		"""Whether the portal can be reached; checked once"""
		if self.portal is not None:
			return True
		if self.unavailable:
			return False
		try:
			import dbus  # noqa: PLC0415

			# Private, so the shared bus is still created with t_dbus's main loop
			bus = dbus.SessionBus(private=True)
			if not bus.name_has_owner(DOCUMENTS_NAME) and DOCUMENTS_NAME not in bus.list_activatable_names():
				logging.info("No document portal, sandboxed apps can't take tracks dragged out of Tauon")
				bus.close()
				self.unavailable = True
				return False
			self.bus = bus
			self.portal = bus.get_object(DOCUMENTS_NAME, DOCUMENTS_PATH, introspect=False)
			return True
		except Exception:
			logging.exception("Couldn't reach the FileTransfer portal")
			self.unavailable = True
			return False

	def key_for(self, paths: list[str]) -> str | None:
		"""Start a transfer of these files and return its key; None on failure"""
		if not self.available():
			return None
		import dbus  # noqa: PLC0415

		self.stop()
		try:
			# autostop ends the transfer once the receiver has retrieved the files
			key = str(self.portal.StartTransfer(
				dbus.Dictionary({"writable": False, "autostop": True}, signature="sv"),
				dbus_interface=FILE_TRANSFER, timeout=CALL_TIMEOUT))
			added = 0
			for start in range(0, len(paths), FILE_BATCH):
				fds = []
				try:
					for path in paths[start:start + FILE_BATCH]:
						with contextlib.suppress(OSError):
							fds.append(os.open(path, os.O_PATH | os.O_CLOEXEC))
					if fds:
						added += len(fds)
						self.portal.AddFiles(
							key, [dbus.types.UnixFd(fd) for fd in fds], dbus.Dictionary({}, signature="sv"),
							dbus_interface=FILE_TRANSFER, timeout=CALL_TIMEOUT)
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
		if key and self.portal is not None:
			# Already gone if the receiver took the files
			with contextlib.suppress(Exception):
				self.portal.StopTransfer(key, dbus_interface=FILE_TRANSFER, timeout=CALL_TIMEOUT)
