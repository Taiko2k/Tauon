# Copyright © 2026, Tauon contributors

"""Saving lyrics and ratings into tags without disturbing a file that is being read.

Editing tags in place shifts the audio when the tag area has to grow, and a
decoder already reading the file then decodes from the wrong offsets: noise,
then the track ends early. So these saves only edit a file nobody is reading.
OpenFiles knows which files the player and FFmpeg jobs have open; a save to
one of them waits in DeferredTagWrites until the file is free.

The tag editor stages a copy instead (copy_tag_file, replace_file), so it can
roll back several files at once.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
	from collections.abc import Callable, Iterator
	from pathlib import Path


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


def path_key(path: str | Path) -> str:
	"""One spelling per file, whichever separators and (on Windows) case it was given in."""
	return os.path.normcase(os.path.normpath(str(path)))


class OpenFiles:
	"""Local files being read: the player's, and FFmpeg jobs'.

	A tag save goes ahead only on a file in none of these, and marks it while
	it writes; the player and readers wait for that write before opening it.
	"""

	# Longest a reader waits for a save in progress; a save that grows the tags rewrites the file
	WAIT_S = 10.0

	def __init__(self) -> None:
		self.cond = threading.Condition()
		self.player: frozenset[str] = frozenset()
		self.readers: dict[str, int] = {}
		self.writing: set[str] = set()

	def busy(self) -> frozenset[str]:
		with self.cond:
			return self.player | frozenset(self.readers)

	def set_player(self, *paths: str | None) -> None:
		"""The files the player has open: before it opens them, and none once it stops."""
		keys = frozenset(path_key(p) for p in paths if p)
		with self.cond:
			if not self.cond.wait_for(lambda: not keys & self.writing, timeout=self.WAIT_S):
				logging.warning("Opening a file whose tags are still being saved")
			self.player = keys
			self.cond.notify_all()

	def hold(self, path: str | Path) -> Callable[[], None]:
		"""Mark a file as being read until the returned release is called."""
		key = path_key(path)
		with self.cond:
			if not self.cond.wait_for(lambda: key not in self.writing, timeout=self.WAIT_S):
				logging.warning("Reading a file whose tags are still being saved")
			self.readers[key] = self.readers.get(key, 0) + 1
		released = False

		def release() -> None:
			nonlocal released
			if released:
				return
			released = True
			with self.cond:
				count = self.readers[key] - 1
				if count:
					self.readers[key] = count
				else:
					del self.readers[key]
				self.cond.notify_all()

		return release

	@contextlib.contextmanager
	def reading(self, path: str | Path) -> Iterator[None]:
		release = self.hold(path)
		try:
			yield
		finally:
			release()

	def begin_write(self, path: str | Path) -> bool:
		"""Claim a file for a tag save; False while it's open or already being saved."""
		key = path_key(path)
		with self.cond:
			if key in self.player or key in self.readers or key in self.writing:
				return False
			self.writing.add(key)
			return True

	def end_write(self, path: str | Path) -> None:
		with self.cond:
			self.writing.discard(path_key(path))
			self.cond.notify_all()


def reading(owner: object, path: str | Path) -> contextlib.AbstractContextManager[None]:
	"""owner.open_files.reading(path), or nothing where owner has none (tests)."""
	files = getattr(owner, "open_files", None)
	return files.reading(path) if isinstance(files, OpenFiles) else contextlib.nullcontext()


@dataclass(eq=False)
class _PendingWrite:
	path: str
	write: Callable[[], None]
	tries: int = field(default=0)


class DeferredTagWrites:
	"""Tag saves held back while their file is open, tried again once it's free.

	Entries are keyed by path and kind ("lyrics", "rating"...). A newer write
	of the same kind replaces a queued one, so only the latest value is saved.
	"""

	RETRY_SECONDS = 30
	# PermissionError retries, for a file another program holds locked (Windows)
	MAX_TRIES = 10

	def __init__(self, files: OpenFiles | None = None) -> None:
		self.files = files or OpenFiles()
		self.lock = threading.Lock()
		self.pending: dict[tuple[str, str], _PendingWrite] = {}
		self.running = False
		self.last_busy: frozenset[str] = frozenset()
		self.next_try = 0.0

	def run(self, path: str, write: Callable[[], None]) -> bool:
		"""Write now if the file is free and return True; False, without writing, while it's open.

		Raises whatever write raises.
		"""
		if not self.files.begin_write(path):
			return False
		try:
			write()
		finally:
			self.files.end_write(path)
		return True

	def add(self, path: str, kind: str, write: Callable[[], None]) -> None:
		key = (path_key(path), kind)
		with self.lock:
			# Re-insert so writes run in the order they were last made
			self.pending.pop(key, None)
			self.pending[key] = _PendingWrite(path, write)
		logging.info("%s is in use, its %s will be saved once it's free", path, kind)

	def discard(self, path: str, kind: str) -> None:
		"""Drop a queued write that a newer, successful one has made redundant."""
		with self.lock:
			self.pending.pop((path_key(path), kind), None)

	def tick(self) -> None:
		"""Called every frame. Retries in the background when the open files change, or every RETRY_SECONDS."""
		if not self.pending or self.running:
			return
		busy = self.files.busy()
		now = time.monotonic()
		if busy == self.last_busy and now < self.next_try:
			return
		self.last_busy = busy
		self.next_try = now + self.RETRY_SECONDS
		with self.lock:
			if all(key[0] in busy for key in self.pending):
				return
		self.running = True
		threading.Thread(target=self._retry_thread, name="tag-writes", daemon=True).start()

	def _retry_thread(self) -> None:
		try:
			self.retry()
		finally:
			self.running = False

	def retry(self) -> None:
		"""Try every queued write whose file is free."""
		with self.lock:
			queued = list(self.pending.items())
		for key, entry in queued:
			kind = key[1]
			try:
				if not self.run(entry.path, entry.write):
					continue
			except PermissionError:
				entry.tries += 1
				if entry.tries < self.MAX_TRIES:
					continue
				logging.warning("Gave up saving %s to %s, the file stayed locked", kind, entry.path)
			except Exception:
				logging.exception("Failed to save %s to %s", kind, entry.path)
			else:
				logging.info("Saved %s to %s now that it's free", kind, entry.path)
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
			for (_key, kind), entry in self.pending.items():
				logging.warning("Couldn't save %s to %s before exit, it's kept in Tauon only", kind, entry.path)
			self.pending.clear()
