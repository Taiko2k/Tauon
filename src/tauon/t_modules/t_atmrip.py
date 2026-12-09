# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Upload album art to atm.rip for Discord rich presence."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import requests

from tauon.t_modules.t_litterbox import (
	_prepare_upload,
	_read_art_bytes,
	current_art_offset,
	file_is_safe_to_upload,
)

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon, TrackClass

API_URL = "https://atm.rip/up"
UPLOAD_EXPIRY = "1d"
RETENTION_S = 24 * 60 * 60
EXPIRY_MARGIN_S = 60 * 60

RATE_LIMIT_COUNT = 20
RATE_LIMIT_WINDOW_S = 10 * 60

CACHE_FILENAME = "atmrip_cache.json"
CACHE_VERSION = 1
CACHE_MAX_ENTRIES = 2000
NEGATIVE_MEMO_S = 15 * 60


class AtmRipCache:
	def __init__(self, user_directory: Path) -> None:
		self.path: Path = Path(user_directory) / CACHE_FILENAME
		self.lock = threading.Lock()
		self.entries: dict[str, tuple[str, float]] = {}
		self.uploads: deque[float] = deque()
		self.negative: dict[tuple[int, int], float] = {}
		self.loaded: bool = False
		self.upload_disabled: bool = False

	def load(self) -> None:
		with self.lock:
			self.loaded = True
			if not self.path.is_file():
				return
			try:
				with self.path.open() as file:
					data = json.load(file)
			except Exception:
				logging.exception("Failed to load atmrip_cache.json")
				return

			if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
				return
			entries = data.get("entries")
			if not isinstance(entries, dict):
				return

			for digest, record in entries.items():
				try:
					url = record["url"]
					uploaded_at = float(record["time"])
				except Exception:
					continue
				if isinstance(url, str) and url.startswith("https://atm.rip/"):
					self.entries[digest] = (url, uploaded_at)

			removed = self._prune_locked()
			logging.info(f"Loaded {len(self.entries)} atm.rip art links ({removed} expired)")

	def save(self) -> None:
		with self.lock:
			if not self.loaded and not self.entries:
				return
			self._prune_locked()
			payload = {
				"version": CACHE_VERSION,
				"entries": {
					digest: {"url": url, "time": uploaded_at}
					for digest, (url, uploaded_at) in self.entries.items()
				},
			}
			try:
				tmp = self.path.with_suffix(".json.tmp")
				with tmp.open("w") as file:
					json.dump(payload, file)
				tmp.replace(self.path)
			except Exception:
				logging.exception("Failed to save atmrip_cache.json")

	def _prune_locked(self) -> int:
		cutoff = time.time() - (RETENTION_S - EXPIRY_MARGIN_S)
		expired = [d for d, (_url, at) in self.entries.items() if at <= cutoff]
		for digest in expired:
			del self.entries[digest]

		if len(self.entries) > CACHE_MAX_ENTRIES:
			by_age = sorted(self.entries.items(), key=lambda kv: kv[1][1])
			for digest, _entry in by_age[: len(self.entries) - CACHE_MAX_ENTRIES]:
				del self.entries[digest]

		return len(expired)

	def get(self, digest: str) -> str | None:
		with self.lock:
			record = self.entries.get(digest)
			if record is None:
				return None
			url, uploaded_at = record
			if uploaded_at <= time.time() - (RETENTION_S - EXPIRY_MARGIN_S):
				del self.entries[digest]
				return None
			return url

	def put(self, digest: str, url: str) -> None:
		with self.lock:
			self.entries[digest] = (url, time.time())

	def rate_limit_ok(self) -> bool:
		now = time.time()
		with self.lock:
			while self.uploads and now - self.uploads[0] > RATE_LIMIT_WINDOW_S:
				self.uploads.popleft()
			return len(self.uploads) < RATE_LIMIT_COUNT

	def record_upload(self) -> None:
		with self.lock:
			self.uploads.append(time.time())

	def disable_uploads(self) -> None:
		if not self.upload_disabled:
			self.upload_disabled = True
			logging.warning("atm.rip: upload failed, disabling further uploads this session")

	def recently_refused(self, index: int, offset: int) -> bool:
		at = self.negative.get((index, offset))
		return at is not None and time.time() - at < NEGATIVE_MEMO_S

	def refuse(self, index: int, offset: int) -> None:
		self.negative[(index, offset)] = time.time()
		if len(self.negative) > 512:
			self.negative.clear()


def _upload(data: bytes, agent: str) -> str | None:
	try:
		response = requests.post(
			API_URL,
			data={"expires": UPLOAD_EXPIRY},
			files={"file": (hashlib.sha256(data).hexdigest()[:16] + ".jpg", data, "image/jpeg")},
			headers={"User-Agent": agent},
			timeout=30,
		)
	except Exception:
		logging.exception("atm.rip: upload request failed")
		return None

	try:
		payload = response.json()
	except ValueError:
		payload = None

	url = payload.get("url") if isinstance(payload, dict) else None
	if response.status_code != 200 or not isinstance(url, str) or not url.startswith("https://atm.rip/"):
		if isinstance(payload, dict) and isinstance(payload.get("error"), str):
			detail = payload["error"]
		else:
			detail = (response.text or "").strip()
		logging.warning(f"atm.rip: upload rejected (HTTP {response.status_code}): {detail[:200]!r}")
		return None
	return url


def get_uploaded_art_url(tauon: Tauon, tr: TrackClass) -> str | None:
	cache: AtmRipCache = tauon.atmrip
	if not cache.loaded:
		cache.load()

	if getattr(tr, "is_network", False) or tr.file_ext == "RADIO":
		return None

	offset = current_art_offset(tauon, tr)
	if cache.recently_refused(tr.index, offset):
		return None

	found = _read_art_bytes(tauon, tr, offset)
	if found is None:
		cache.refuse(tr.index, offset)
		return None
	raw, source_type, source_path = found

	digest = hashlib.sha256(raw).hexdigest()
	cached_url = cache.get(digest)
	if cached_url:
		return cached_url

	if cache.upload_disabled:
		cache.refuse(tr.index, offset)
		return None

	if source_type == 0:
		allowed, reason = file_is_safe_to_upload(source_path, tr)
		if not allowed:
			logging.info(f"atm.rip: skipping {source_path!r} ({reason})")
			cache.refuse(tr.index, offset)
			return None

	if not cache.rate_limit_ok():
		logging.info("atm.rip: rate limit reached, skipping upload")
		return None

	data = _prepare_upload(raw)
	if data is None:
		cache.refuse(tr.index, offset)
		return None

	cache.record_upload()
	url = _upload(data, tauon.t_agent)
	if url is None:
		cache.disable_uploads()
		cache.refuse(tr.index, offset)
		return None

	cache.put(digest, url)
	logging.info(f"atm.rip: uploaded art for {tr.album or tr.title!r}")
	return url
