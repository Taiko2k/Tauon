# Copyright © 2026, Tauon contributors

"""Saving tags without disturbing a file that is being played.

Editing tags in place shifts the audio when the tag area has to grow, and a
decoder already reading the file then decodes from the wrong offsets: noise,
then the track ends early. Tags are instead written to a copy that is renamed
over the original. Linux and macOS let a reader keep the old file through the
rename. Windows refuses the rename while another process has the file open,
so those writes wait in DeferredTagWrites until the file is free.
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
	from collections.abc import Callable, Iterable


class FileInUseError(OSError):
	"""Windows refused to replace the file, most likely because it is open."""


def replace_file(source: Path, destination: Path) -> None:
	"""On Windows, retry briefly while another process (player, antivirus) still has the destination open."""
	for _attempt in range(10 if sys.platform == "win32" else 0):
		try:
			source.replace(destination)
		except PermissionError:
			time.sleep(0.2)
		else:
			return
	source.replace(destination)


def file_stamp(path: Path) -> tuple[int, int, int, int]:
	stat = path.stat()
	return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino


def copy_tag_file(source: Path, destination: Path) -> None:
	"""Preserve file metadata, including macOS extended attributes and ACLs."""
	shutil.copy2(source, destination)
	if sys.platform == "darwin":
		copyfile = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).copyfile
		copyfile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint32)
		copyfile.restype = ctypes.c_int
		# COPYFILE_METADATA = COPYFILE_ACL | COPYFILE_STAT | COPYFILE_XATTR.
		if copyfile(os.fsencode(source), os.fsencode(destination), None, 7) != 0:
			error = ctypes.get_errno()
			raise OSError(error, os.strerror(error), str(source))


def save_tags_by_replace(path: str | Path, edit: Callable[[Path], None]) -> None:
	"""Run edit on a copy of the file, which saves its tags there, then rename the copy over the file.

	Raises FileInUseError when Windows refuses the rename.
	"""
	path = Path(path)
	before = file_stamp(path)
	fd, name = tempfile.mkstemp(prefix=".tauon-tags-", suffix=path.suffix, dir=path.parent)
	os.close(fd)
	staged = Path(name)
	try:
		copy_tag_file(path, staged)
		edit(staged)
		if file_stamp(path) != before:
			raise OSError(f"{path} changed while its tags were being saved")  # noqa: TRY003
		try:
			staged.replace(path)
		except PermissionError as error:
			if sys.platform == "win32":
				raise FileInUseError(error.errno, f"{path} is in use", str(path)) from error
			raise
	finally:
		staged.unlink(missing_ok=True)


@dataclass(eq=False)
class _PendingWrite:
	write: Callable[[], None]
	tries: int = field(default=0)


class DeferredTagWrites:
	"""Tag saves refused because the file was in use, tried again later.

	Entries are keyed by path and kind ("lyrics", "rating"...). A newer write
	of the same kind replaces a queued one, so only the latest value is saved.
	A write raises FileInUseError while the file is still busy.
	"""

	RETRY_SECONDS = 30
	MAX_TRIES = 10

	def __init__(self) -> None:
		self.lock = threading.Lock()
		self.pending: dict[tuple[str, str], _PendingWrite] = {}
		self.running = False
		self.last_busy: frozenset[str] = frozenset()
		self.next_try = 0.0

	def add(self, path: str, kind: str, write: Callable[[], None]) -> None:
		key = (os.path.normpath(path), kind)
		with self.lock:
			# Re-insert so writes run in the order they were last made
			self.pending.pop(key, None)
			self.pending[key] = _PendingWrite(write)
		logging.info("%s is in use, its %s will be saved once it's free", path, kind)

	def discard(self, path: str, kind: str) -> None:
		"""Drop a queued write that a newer, successful one has made redundant."""
		with self.lock:
			self.pending.pop((os.path.normpath(path), kind), None)

	def tick(self, busy: Iterable[str]) -> None:
		"""Called every frame. Retries in the background when the busy files change, or every RETRY_SECONDS."""
		if not self.pending or self.running:
			return
		busy = frozenset(os.path.normpath(p) for p in busy if p)
		now = time.monotonic()
		if busy == self.last_busy and now < self.next_try:
			return
		self.last_busy = busy
		self.next_try = now + self.RETRY_SECONDS
		with self.lock:
			if all(key[0] in busy for key in self.pending):
				return
		self.running = True
		threading.Thread(target=self._retry_thread, args=(busy,), name="tag-writes", daemon=True).start()

	def _retry_thread(self, busy: frozenset[str]) -> None:
		try:
			self.retry(busy)
		finally:
			self.running = False

	def retry(self, busy: Iterable[str] = ()) -> None:
		"""Try every queued write whose file isn't known to be busy."""
		busy = frozenset(os.path.normpath(p) for p in busy if p)
		with self.lock:
			queued = list(self.pending.items())
		for key, entry in queued:
			path, kind = key
			if path in busy:
				continue
			try:
				entry.write()
			except FileInUseError:
				entry.tries += 1
				if entry.tries < self.MAX_TRIES:
					continue
				logging.warning("Gave up saving %s to %s, the file stayed in use", kind, path)
			except Exception:
				logging.exception("Failed to save %s to %s", kind, path)
			else:
				logging.info("Saved %s to %s now that it's free", kind, path)
			with self.lock:
				if self.pending.get(key) is entry:
					del self.pending[key]

	def flush(self) -> None:
		"""At exit, once the player has let go: one last try, then drop the rest."""
		deadline = time.monotonic() + 5
		while self.running and time.monotonic() < deadline:
			time.sleep(0.05)
		self.retry()
		with self.lock:
			for path, kind in self.pending:
				logging.warning("Couldn't save %s to %s before exit, it's kept in Tauon only", kind, path)
			self.pending.clear()
