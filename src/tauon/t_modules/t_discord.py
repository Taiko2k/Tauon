from __future__ import annotations

import asyncio
import builtins
import errno
import json
import logging
import os
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING

import requests

from tauon.t_modules.t_atmrip import get_uploaded_art_url as get_atmrip_art_url
from tauon.t_modules.t_litterbox import get_uploaded_art_url as get_litterbox_art_url

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

try:
    from pypresence import ActivityType, Presence, StatusDisplayType
    from pypresence.exceptions import (
        ConnectionTimeout,
        DiscordError,
        DiscordNotFound,
        InvalidID,
        InvalidPipe,
        PipeClosed,
        ResponseTimeout,
        ServerError,
    )
except Exception:
    ActivityType      = None
    Presence          = None
    StatusDisplayType = None
    ConnectionTimeout = None
    DiscordError      = None
    DiscordNotFound   = None
    InvalidID         = None
    InvalidPipe       = None
    PipeClosed        = None
    ResponseTimeout   = None
    ServerError       = None

_REAL_PRESENCE = Presence

_LFM_CACHE_MAX = 256
_RPC_WINDOW_S            = 15.0
_RPC_BUDGET              = 3
_DEBOUNCE_S              = 0.25
_MIN_UPDATE_GAP_S        = 15.0
_MIN_UPDATE_GAP_CHANGE_S = 1.5
_POLL_INTERVAL_S         = 1
_IDLE_CLEAR_DELAY_S      = 30.0
_CONNECT_TIMEOUT_S       = 5.0
_HANDSHAKE_TIMEOUT_S     = 35.0
_PIPE_BUSY_RETRY_DELAYS  = (0.02, 0.05, 0.1, 0.2)
_RECONNECT_INITIAL_S     = 2.0
_RECONNECT_MAX_S         = 10.0
_RECONNECT_MULTIPLIER    = 1.5
_MAX_IMAGE_URL_LEN       = 300
_MAX_BUTTON_URL_LEN      = 512
_MAX_BUTTON_LABEL_LEN    = 32


# Featured-artist credits, the only thing the title cleaner strips. Matched as
# whole words with leading whitespace required, so "Drift" is never mistaken
# for "ft" and "Dance with Me" is never mistaken for a credit.
_CREDIT_WORDS = r"feat\.|feat\b|ft\.|ft\b|featuring\b|w/"
_CREDIT_RE    = re.compile(r"(?i)^[\(\[\{]\s*(?:" + _CREDIT_WORDS + r")")
_BRACKET_RE   = re.compile(r"[\(\[\{][^\(\)\[\]\{\}]*[\)\]\}]")
_FEAT_RE      = re.compile(r"(?i)\s+[-–—]?\s*(?:" + _CREDIT_WORDS + r")\s*\S")
_TRAIL_RE     = re.compile(r"[-–—:;,/]+$")


def clean_track_title(title: str | None) -> str:
    """Trim featured-artist credits off a track title for display.

    Removes "(feat. …)" style groups and trailing "feat. …" credits, and
    nothing else — remix, live and remaster markers are part of what the
    track is, so they stay. A title that cleans away to nothing falls back
    to the original.
    """
    if not title:
        return ""

    original = " ".join(title.split()).strip()
    cleaned  = original

    # Drop bracketed credits, but never a group that opens the title —
    # "(Don't Fear) The Reaper" is the song, not an annotation.
    def _strip_bracket(match: re.Match) -> str:
        if match.start() == 0 or not _CREDIT_RE.match(match.group(0)):
            return match.group(0)
        return " "

    cleaned = _BRACKET_RE.sub(_strip_bracket, cleaned)

    feat = _FEAT_RE.search(cleaned)
    if feat and cleaned[:feat.start()].strip():
        cleaned = cleaned[:feat.start()]

    cleaned = _TRAIL_RE.sub("", " ".join(cleaned.split()).strip()).strip()
    return cleaned or original


def build_lastfm_track_url(artist: str | None, title: str | None) -> str | None:
    a = (artist or "").strip()
    t = (title or "").strip()
    if a and t:
        return (
            f"https://www.last.fm/music/{urllib.parse.quote(a, safe='')}/"
            f"_/{urllib.parse.quote(t, safe='')}"
        )
    query = f"{a} {t}".strip()
    if query:
        return "https://www.last.fm/search/tracks?q=" + urllib.parse.quote(query, safe="")
    return None


def resolve_lastfm_button_url_async(main: Any, artist: str | None, title: str | None) -> str | None:
    a = (artist or "").strip()
    t = (title or "").strip()
    query = f"{a} {t}".strip()
    if not query:
        return None
    search_url = "https://www.last.fm/search/tracks?q=" + urllib.parse.quote(query, safe="")
    if not a or not t:
        return search_url
    cache_key = (a.casefold(), t.casefold())
    cache:   dict           = main.__dict__.setdefault("_discord_lastfm_url_cache",   {})
    pending: set            = main.__dict__.setdefault("_discord_lastfm_url_pending", set())
    lock:    threading.Lock = main.__dict__.setdefault("_discord_lastfm_url_lock",    threading.Lock())
    with lock:
        val = cache.get(cache_key)
        if val is not None:
            return val
        if cache_key in pending:
            return None
        pending.add(cache_key)

    def _resolve() -> None:
        track_url = build_lastfm_track_url(a, t)
        resolved  = search_url
        if track_url:
            try:
                resp = requests.get(track_url, timeout=4, allow_redirects=True)
                if resp.status_code < 400 and "last.fm" in resp.url:
                    resolved = track_url
            except Exception:
                pass
        with lock:
            if len(cache) >= _LFM_CACHE_MAX:
                try:
                    cache.pop(next(iter(cache)))
                except StopIteration:
                    pass
            cache[cache_key] = resolved
            pending.discard(cache_key)

    threading.Thread(target=_resolve, daemon=True).start()
    return None


def _pipe_sort_key(name: str) -> tuple[int, int | str]:
    suffix = name.removeprefix("discord-ipc-")
    if suffix.isdigit():
        return (0, int(suffix))
    return (1, name)


def discover_ipc_paths(pipe: int | None = None) -> list[str]:
    """Return candidate Discord IPC pipe/socket paths without probing them.

    Probing a Windows named pipe with ``os.path.exists()`` or ``open()`` before
    connecting opens and closes the pipe handle, which races Discord Phoenix's
    single-instance accept loop and triggers ``ERROR_PIPE_BUSY`` (EINVAL).
    """
    prefix = f"discord-ipc-{pipe}" if pipe is not None else "discord-ipc-"

    def _matches(name: str) -> bool:
        return name == prefix if pipe is not None else name.startswith(prefix)

    if sys.platform == "win32":
        pipe_dir = r"\\?\pipe"
        try:
            with os.scandir(pipe_dir) as entries:
                names = [entry.name for entry in entries if _matches(entry.name)]
        except OSError:
            return []
        names.sort(key=_pipe_sort_key)
        return [os.path.join(pipe_dir, name) for name in names]

    base_dirs: list[str] = []
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        base_dirs.append(runtime_dir)
    elif hasattr(os, "getuid"):
        uid_dir = f"/run/user/{os.getuid()}"
        if os.path.exists(uid_dir):
            base_dirs.append(uid_dir)
    temp_dir = tempfile.gettempdir()
    if temp_dir and temp_dir not in base_dirs:
        base_dirs.append(temp_dir)

    subdirs = (
        ".",
        "..",
        "snap.discord",
        "app/com.discordapp.Discord",
        "app/com.discordapp.DiscordCanary",
        "app/com.discordapp.DiscordPTB",
        "app/com.discordapp.DiscordDevelopment",
    )
    seen_dirs: set[str] = set()
    seen_paths: set[str] = set()
    candidates: list[str] = []

    for base in base_dirs:
        for sub in subdirs:
            full_path = os.path.abspath(os.path.join(base, sub))
            if full_path in seen_dirs or not os.path.isdir(full_path):
                continue
            seen_dirs.add(full_path)
            try:
                with os.scandir(full_path) as entries:
                    matched = [entry.name for entry in entries if _matches(entry.name)]
            except OSError:
                continue
            matched.sort(key=_pipe_sort_key)
            for name in matched:
                candidate = os.path.join(full_path, name)
                if candidate not in seen_paths:
                    seen_paths.add(candidate)
                    candidates.append(candidate)

    return candidates


def _is_pipe_busy_error(exc: OSError) -> bool:
    if getattr(exc, "winerror", None) == 231:
        return True
    return sys.platform == "win32" and exc.errno == errno.EINVAL


def _is_discord_protocol_error(exc: Exception) -> bool:
    if ServerError is not None and isinstance(exc, ServerError):
        return True
    return DiscordError is not None and isinstance(exc, DiscordError)


def safe_text(text: str | None, fallback: str = "…", min_len: int = 2) -> str:
    """Normalize text for Discord activity fields and enforce min/max lengths."""
    clean = " ".join((text or "").split()).strip() or fallback
    clean = clean[:120]
    if len(clean) < min_len:
        clean = clean.ljust(min_len)
    return clean


def sanitize_buttons(buttons: list[dict[str, str]]) -> list[dict[str, str]]:
    valid: list[dict[str, str]] = []
    for btn in buttons:
        label = " ".join((btn.get("label") or "").split()).strip()[:_MAX_BUTTON_LABEL_LEN]
        url = (btn.get("url") or "").strip()
        if (
            label
            and url.startswith(("http://", "https://"))
            and len(url) <= _MAX_BUTTON_URL_LEN
        ):
            valid.append({"label": label, "url": url})
        if len(valid) >= 2:
            break
    return valid


TauonPresence: type[Any] | None = None

if (
    Presence is not None
    and ConnectionTimeout is not None
    and DiscordError is not None
    and DiscordNotFound is not None
    and InvalidID is not None
    and InvalidPipe is not None
    and PipeClosed is not None
    and ResponseTimeout is not None
    and ServerError is not None
):

    class _TauonPresence(Presence):
        """Presence client avoiding pypresence pipe-probe races and infinite handshake hangs."""

        def __init__(
            self,
            client_id: str,
            *,
            loop: asyncio.AbstractEventLoop,
            stop_requested: Callable[[], bool] | None = None,
            connection_timeout: float = _CONNECT_TIMEOUT_S,
            response_timeout: float = 10.0,
            handshake_timeout: float = _HANDSHAKE_TIMEOUT_S,
        ) -> None:
            super().__init__(
                client_id,
                loop=loop,
                connection_timeout=connection_timeout,
                response_timeout=response_timeout,
            )
            self._stop_requested = stop_requested
            self._handshake_timeout = handshake_timeout

        def _should_stop(self) -> bool:
            return bool(self._stop_requested is not None and self._stop_requested())

        def connect(self) -> None:
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self.handshake())

        async def _close_transport(self) -> None:
            writer = self.sock_writer
            if writer is not None:
                with suppress(OSError, RuntimeError):
                    if not writer.is_closing():
                        writer.close()
                await asyncio.sleep(0)
            self.sock_writer = None
            self.sock_reader = None

        async def _read_frame(self) -> tuple[int, dict[str, Any]]:
            reader = self.sock_reader
            if reader is None:
                raise PipeClosed
            preamble = await reader.readexactly(8)
            code, length = struct.unpack("<ii", preamble)
            raw = await reader.readexactly(length)
            return code, json.loads(raw.decode("utf-8"))

        @staticmethod
        async def _cancel_read_task(read_task: asyncio.Future[tuple[int, dict[str, Any]]]) -> None:
            read_task.cancel()
            with suppress(
                asyncio.CancelledError,
                OSError,
                EOFError,
                struct.error,
                json.JSONDecodeError,
                UnicodeDecodeError,
            ):
                await read_task

        async def create_reader_writer(self, ipc_path: str) -> None:
            if sys.platform != "win32":
                await super().create_reader_writer(ipc_path)
                return

            delays = (0.0, *_PIPE_BUSY_RETRY_DELAYS)
            last_exc: OSError | None = None
            for idx, delay in enumerate(delays):
                if delay > 0:
                    if self._should_stop():
                        raise ConnectionAbortedError("Discord RPC stopped")
                    await asyncio.sleep(delay)
                try:
                    await super().create_reader_writer(ipc_path)
                    return
                except OSError as exc:
                    last_exc = exc
                    if not _is_pipe_busy_error(exc) or idx == len(delays) - 1:
                        raise
            if last_exc is not None:
                raise last_exc

        async def handshake(self) -> None:
            candidates = discover_ipc_paths(self.pipe)
            if not candidates:
                raise DiscordNotFound

            last_err: Exception | None = None
            opened = False
            for ipc_path in candidates:
                if self._should_stop():
                    raise ConnectionAbortedError("Discord RPC stopped")
                try:
                    await self.create_reader_writer(ipc_path)
                    opened = True
                    break
                except (InvalidPipe, ConnectionTimeout, OSError, TimeoutError) as exc:
                    last_err = exc
                    await self._close_transport()

            if not opened:
                if last_err is not None:
                    raise last_err
                raise InvalidPipe

            try:
                self.send_data(0, {"v": 1, "client_id": self.client_id})
                read_task = asyncio.ensure_future(self._read_frame())
                deadline = time.monotonic() + self._handshake_timeout
                while not read_task.done():
                    if self._should_stop():
                        await self._cancel_read_task(read_task)
                        raise ConnectionAbortedError("Discord RPC stopped")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        await self._cancel_read_task(read_task)
                        raise ResponseTimeout
                    await asyncio.wait({read_task}, timeout=min(0.25, remaining))

                frame_res = read_task.result()
                data = frame_res[1]
            except (
                BrokenPipeError,
                EOFError,
                asyncio.IncompleteReadError,
                ConnectionResetError,
                struct.error,
            ) as exc:
                await self._close_transport()
                raise PipeClosed from exc
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                await self._close_transport()
                raise InvalidPipe from exc
            except BaseException:
                await self._close_transport()
                raise

            if "code" in data:
                await self._close_transport()
                if data.get("message") == "Invalid Client ID":
                    raise InvalidID
                raise DiscordError(data["code"], data.get("message", "Unknown Discord error"))

        async def read_output(self) -> dict[str, Any]:
            try:
                frame_res = await asyncio.wait_for(self._read_frame(), self.response_timeout)
                payload = frame_res[1]
            except (
                BrokenPipeError,
                EOFError,
                asyncio.IncompleteReadError,
                ConnectionError,
                struct.error,
                json.JSONDecodeError,
                UnicodeDecodeError,
            ) as exc:
                raise PipeClosed from exc
            except TimeoutError as exc:
                raise ResponseTimeout from exc
            if payload.get("evt") == "ERROR":
                err_data = payload.get("data") or {}
                raise ServerError(err_data.get("message", "Unknown Discord RPC error"))
            return payload

        def close(self, *, send_close_frame: bool = True) -> None:
            writer = self.sock_writer
            if send_close_frame and writer is not None:
                with suppress(OSError, RuntimeError, AssertionError):
                    if not writer.is_closing():
                        self.send_data(2, {"v": 1, "client_id": self.client_id})
            if not self.loop.is_closed() and not self.loop.is_running():
                with suppress(OSError, RuntimeError):
                    self.loop.run_until_complete(self._close_transport())
                    return
            if writer is not None:
                with suppress(OSError, RuntimeError):
                    if not writer.is_closing():
                        writer.close()
            self.sock_writer = None
            self.sock_reader = None

    TauonPresence = _TauonPresence


def _create_presence(
    client_id: str,
    loop: asyncio.AbstractEventLoop,
    stop_requested: Callable[[], bool],
) -> Any:
    if (
        Presence is _REAL_PRESENCE
        and Presence is not None
        and TauonPresence is not None
    ):
        return TauonPresence(
            client_id,
            loop=loop,
            stop_requested=stop_requested,
        )
    if Presence is None:
        raise RuntimeError("pypresence unavailable")
    return Presence(client_id)


def discord_loop_entrypoint(main: Any) -> None:
    try:
        from tauon.t_modules.t_main import PlayingState
    except Exception:
        PlayingState = None  # type: ignore

    prefs = main.prefs
    gui   = main.gui
    pctl  = main.pctl

    if Presence is None or ActivityType is None or StatusDisplayType is None:
        logging.warning("pypresence unavailable; Discord RPC disabled")
        prefs.discord_active     = False
        prefs.disconnect_discord = False
        gui.discord_status       = "Not connected"
        gui.request_frame()
        if hasattr(main, "_discord_loop_guard_lock"):
            with main._discord_loop_guard_lock:
                main._discord_loop_guard_running = False
        return

    prefs.discord_active = True
    gui.discord_status   = "Standby"
    gui.request_frame()

    wakeup: threading.Event = main.__dict__.setdefault("_discord_wakeup_event", threading.Event())

    CLIENT_ID = "954253873160286278"

    rpc: Any             = None
    connected            = False
    next_reconnect_at    = 0.0
    reconnect_delay      = _RECONNECT_INITIAL_S
    consecutive_failures = 0
    last_connect_err     = ""

    last_sent_sig         = ""
    last_sent_at          = 0.0
    pending_sig           = ""
    pending_since         = 0.0
    last_sent_track_index = -1

    last_playing_state = False
    last_track_index   = -1
    start_time         = time.time()
    last_prefs_sig: tuple = ()
    idle_started_at: float | None = None
    activity_hidden = False

    cached_art_track_index = -1
    cached_large_image     = "tauon-standard"
    cached_small_image     = None
    last_art_lookup        = 0.0

    last_debug_state  = None
    _update_times: deque[float] = deque()

    def _rpc_budget_ok(now: float) -> bool:
        while _update_times and now - _update_times[0] > _RPC_WINDOW_S:
            _update_times.popleft()
        return len(_update_times) < _RPC_BUDGET

    def log(msg: str) -> None:
        logging.info("[DiscordRPC] %s", msg)

    def set_status(status: str) -> None:
        if gui.discord_status != status:
            gui.discord_status = status
            gui.request_frame()

    def _stop_requested() -> bool:
        return bool(prefs.disconnect_discord or not prefs.discord_enable)

    def reset_asyncio_loop(current_loop: asyncio.AbstractEventLoop) -> asyncio.AbstractEventLoop:
        with suppress(OSError, RuntimeError):
            if not current_loop.is_closed():
                current_loop.close()
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        return new_loop

    def _clear_presence() -> None:
        if rpc is None:
            return
        try:
            rpc.clear(main.pid)
        except Exception as exc:
            if _is_discord_protocol_error(exc):
                log(f"RPC clear rejected by Discord: {exc}")
                return
            raise

    def close_rpc(*, clear_first: bool = False, send_close_frame: bool = False) -> None:
        nonlocal rpc, connected
        if rpc is not None:
            if clear_first and connected:
                with suppress(Exception):
                    _clear_presence()
            with suppress(Exception):
                if TauonPresence is not None and isinstance(rpc, TauonPresence):
                    rpc.close(send_close_frame=send_close_frame)
                else:
                    rpc.close()
            rpc = None
        connected = False

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        while True:
            wakeup.clear()
            poll_interval = _POLL_INTERVAL_S

            prefs_sig = (
                getattr(prefs, "discord_card_layout",         "title_artist"),
                getattr(prefs, "discord_member_list_display", "song"),
                prefs.discord_clean_title,
                prefs.discord_lastfm_button,
                prefs.discord_show_tauon_button,
                prefs.discord_keep_idle,
                prefs.discord_litterbox_upload,
                prefs.discord_atmrip_upload,
                prefs.discord_art_musicbrainz,
                prefs.discord_art_deezer,
                prefs.discord_art_itunes,
            )
            force_update = prefs_sig != last_prefs_sig
            if force_update:
                log(f"Preferences changed: {prefs_sig}")
                last_prefs_sig = prefs_sig
                pending_since  = 0.0
                # Art source may have changed; don't wait out the 25s refresh
                cached_art_track_index = -1
                if prefs.discord_keep_idle:
                    activity_hidden = False

            if _stop_requested():
                close_rpc(clear_first=connected, send_close_frame=connected)
                prefs.disconnect_discord = False
                set_status("Not connected")
                log("Discord loop exiting")
                break

            now = time.time()

            if not connected:
                if now < next_reconnect_at:
                    wakeup.wait(timeout=min(0.25, max(0.01, next_reconnect_at - now)))
                    continue

                if loop.is_closed():
                    loop = reset_asyncio_loop(loop)

                try:
                    rpc = _create_presence(CLIENT_ID, loop, _stop_requested)
                    rpc.connect()
                    _clear_presence()
                    connected            = True
                    reconnect_delay      = _RECONNECT_INITIAL_S
                    consecutive_failures = 0
                    last_connect_err     = ""
                    last_sent_sig        = ""
                    last_sent_at         = 0.0
                    set_status("Connected")
                    log("Connected to Discord RPC")
                except Exception as exc:
                    close_rpc(clear_first=False, send_close_frame=False)
                    if _stop_requested():
                        continue
                    consecutive_failures += 1
                    if loop.is_closed():
                        loop = reset_asyncio_loop(loop)
                    next_reconnect_at = time.time() + reconnect_delay
                    reconnect_delay   = min(reconnect_delay * _RECONNECT_MULTIPLIER, _RECONNECT_MAX_S)
                    err_msg = str(exc) or type(exc).__name__
                    if err_msg != last_connect_err:
                        log(f"Connection failed ({consecutive_failures}): {err_msg}")
                        last_connect_err = err_msg
                    else:
                        logging.debug("[DiscordRPC] Connection retry (%s): %s", consecutive_failures, err_msg)
                    set_status(builtins._("Reconnecting to Discord…"))
                    continue

            state_now = pctl.playing_state
            radio_live = (
                PlayingState is not None
                and state_now == PlayingState.URL_STREAM
            )
            # Radio plays without a track queue, so playing_ready() alone can't gate it
            if radio_live or pctl.playing_ready():
                tr = pctl.playing_object()
            else:
                tr        = None
                state_now = None

            # A private play shows nothing, as if stopped
            private = tr is not None and pctl.is_private(tr)
            if private:
                tr        = None
                state_now = None

            is_playing = (
                state_now in (PlayingState.PLAYING, PlayingState.URL_STREAM)
                if PlayingState is not None and state_now is not None
                else False
            )
            is_paused = (
                PlayingState is not None
                and state_now == PlayingState.PAUSED
            )
            is_idle = tr is None or (
                PlayingState is not None
                and state_now not in (
                    PlayingState.PLAYING,
                    PlayingState.PAUSED,
                    PlayingState.URL_STREAM,
                )
            )
            is_inactive = is_idle or is_paused

            if is_inactive:
                if idle_started_at is None:
                    idle_started_at = now
            else:
                idle_started_at  = None
                activity_hidden = False

            if (
                is_inactive
                and not activity_hidden
                and idle_started_at is not None
                and (
                    private
                    or (not prefs.discord_keep_idle and now - idle_started_at >= _IDLE_CLEAR_DELAY_S)
                )
            ):
                try:
                    _clear_presence()
                    _update_times.append(now)
                    last_sent_sig         = ""
                    last_sent_track_index = -1
                    pending_sig           = ""
                    pending_since         = 0.0
                    activity_hidden       = True
                    set_status("Idle")
                except Exception as exc:
                    consecutive_failures += 1
                    log(f"RPC clear failed ({consecutive_failures}): {exc}; will reconnect")
                    close_rpc(clear_first=False, send_close_frame=False)
                    next_reconnect_at = time.time() + reconnect_delay
                    reconnect_delay   = min(reconnect_delay * _RECONNECT_MULTIPLIER, _RECONNECT_MAX_S)
                    set_status(builtins._("Reconnecting to Discord…"))
                    continue

            if activity_hidden:
                wakeup.wait(timeout=poll_interval)
                continue

            if is_idle:
                payload: dict = {
                    "activity_type":       ActivityType.LISTENING,
                    "status_display_type": StatusDisplayType.STATE,
                    "pid":                 main.pid,
                    "details":             "Tauon Music Box",
                    "state":               "Idle",
                    "large_image":         "tauon-standard",
                }
            else:
                current_index = (
                    main.radiobox.song_key
                    if state_now == PlayingState.URL_STREAM
                    else tr.index
                )

                if is_playing:
                    if current_index != last_track_index or not last_playing_state:
                        start_time = now - pctl.playing_time
                    elif abs(start_time - (now - pctl.playing_time)) > 1.0:
                        start_time = now - pctl.playing_time

                station_title = ""
                if radio_live and main.radiobox.loaded_station is not None:
                    station_title = (main.radiobox.loaded_station.title or "").strip()

                raw_title = tr.title or station_title or builtins._("Unknown Track")
                if prefs.discord_clean_title:
                    try:
                        title_for_presence = main.clean_track_title(raw_title)
                    except Exception:
                        title_for_presence = raw_title
                else:
                    title_for_presence = raw_title

                artist = tr.artist or builtins._("Unknown Artist")

                if radio_live:
                    if not tr.artist:
                        # No artist tag; attribute the line to the station,
                        # unless the station is already shown as the title
                        artist = (
                            builtins._("Live radio")
                            if not tr.title
                            else station_title or builtins._("Live radio")
                        )
                    album = station_title or None
                    if album and album.lower() in (title_for_presence.lower(), artist.lower()):
                        album = None
                else:
                    al    = (tr.album or "").lower()
                    album = (
                        None
                        if al and al in ((tr.title or "").lower(), (tr.artist or "").lower())
                        else tr.album
                    )

                if current_index != cached_art_track_index or (now - last_art_lookup) > 25:
                    cached_art_track_index = current_index
                    last_art_lookup        = now
                    cached_large_image     = "tauon-standard"
                    cached_small_image     = None
                    rapid_skip = (now - last_sent_at) < 3.0 and current_index != last_sent_track_index
                    if state_now != PlayingState.URL_STREAM and not rapid_skip:
                        url = None
                        # None whenever the art isn't ours to publish or the
                        # upload budget is spent, so the online lookup below is the fallback
                        if prefs.discord_atmrip_upload:
                            try:
                                url = get_atmrip_art_url(main, tr)
                            except Exception:
                                logging.exception("Discord art upload to atm.rip failed")
                        if not url and prefs.discord_litterbox_upload:
                            try:
                                url = get_litterbox_art_url(main, tr)
                            except Exception:
                                logging.exception("Discord art upload failed")
                        if not url:
                            try:
                                url = main.get_album_art_url(tr)
                            except Exception:
                                logging.exception("Discord cover art lookup failed")
                        if url and len(url) <= _MAX_IMAGE_URL_LEN:
                            cached_large_image = url
                            cached_small_image = "tauon-standard"

                card_layout = getattr(prefs, "discord_card_layout", "title_artist")
                if card_layout == "artist_title":
                    details       = safe_text(artist,             builtins._("Unknown Artist"))
                    state_text    = safe_text(title_for_presence, builtins._("Unknown Track"))
                    details_holds = "artist"
                else:
                    details       = safe_text(title_for_presence, builtins._("Unknown Track"))
                    state_text    = safe_text(artist,             builtins._("Unknown Artist"))
                    details_holds = "song"
                if not details:
                    details = builtins._("Unknown Track")
                if not state_text:
                    state_text = builtins._("Unknown Artist")

                member_list    = getattr(prefs, "discord_member_list_display", "song")
                status_display = (
                    StatusDisplayType.DETAILS
                    if member_list == details_holds
                    else StatusDisplayType.STATE
                )

                buttons: list[dict[str, str]] = []
                if prefs.discord_lastfm_button:
                    lfm_url = resolve_lastfm_button_url_async(main, tr.artist, tr.title)
                    if lfm_url:
                        buttons.append({"label": "🔎 Track Info", "url": lfm_url})
                if prefs.discord_show_tauon_button:
                    buttons.append({"label": "🌐 Tauon", "url": "https://tauonmusicbox.rocks/"})
                buttons = sanitize_buttons(buttons)

                payload = {
                    "activity_type":       ActivityType.LISTENING,
                    "status_display_type": status_display,
                    "pid":                 main.pid,
                    "name":                safe_text(artist, "Tauon", min_len=1),
                    "details":             details,
                    "state":               state_text,
                    "large_image":         cached_large_image,
                    "small_image":         cached_small_image,
                }

                if buttons:
                    payload["buttons"] = buttons
                if is_playing:
                    start_ts = int(start_time)
                    if start_ts >= 1:
                        payload["start"] = start_ts
                        if state_now != PlayingState.URL_STREAM and getattr(tr, "length", 0) > 0:
                            end_ts = int(start_time + tr.length)
                            if end_ts >= start_ts:
                                payload["end"] = end_ts
                if album:
                    payload["large_text"] = safe_text(album, "Tauon")
                if cached_small_image:
                    payload["small_text"] = "Tauon"

                debug_state = (current_index, str(state_now), is_playing)
                if debug_state != last_debug_state:
                    log(f"Track/state changed idx={current_index} state={state_now} playing={is_playing}")
                    last_debug_state = debug_state

                last_track_index   = current_index
                last_playing_state = is_playing

            sig_idx = -1
            if not is_idle:
                try:
                    sig_idx = int(current_index)
                except Exception:
                    sig_idx = -1
            payload_sig = json.dumps(payload, sort_keys=True, default=str) + f"::idx={sig_idx}"

            track_changed = sig_idx >= 0 and sig_idx != last_sent_track_index

            if track_changed:
                _update_times.clear()

            if payload_sig != pending_sig:
                pending_sig   = payload_sig
                pending_since = (now - _DEBOUNCE_S) if track_changed else now

            time_since_change = now - pending_since
            time_since_sent   = now - last_sent_at

            min_gap = (
                0.0
                if last_sent_at == 0.0
                else _MIN_UPDATE_GAP_CHANGE_S if track_changed else _MIN_UPDATE_GAP_S
            )

            rate_ok = _rpc_budget_ok(now) and time_since_sent >= min_gap
            position_ok = is_idle or pctl.playing_time >= 2.0

            ready_to_send = (
                pending_sig != last_sent_sig
                and time_since_change >= _DEBOUNCE_S
                and rate_ok
                and position_ok
            )

            if force_update and pending_sig != last_sent_sig and rate_ok and position_ok:
                ready_to_send = True

            if ready_to_send:
                try:
                    rpc.update(**payload)
                    _update_times.append(now)
                    last_sent_sig         = payload_sig
                    last_sent_at          = now
                    last_sent_track_index = sig_idx
                    consecutive_failures  = 0
                    set_status("Connected")
                except Exception as exc:
                    if _is_discord_protocol_error(exc):
                        # Discord answered over a healthy pipe but rejected the payload;
                        # keep the connection open instead of cycling reconnects.
                        log(f"RPC update rejected by Discord: {exc}")
                        last_sent_sig = payload_sig
                        last_sent_at = now
                    else:
                        consecutive_failures += 1
                        log(f"RPC update failed ({consecutive_failures}): {exc}; will reconnect")
                        close_rpc(clear_first=False, send_close_frame=False)
                        last_sent_sig = ""
                        last_sent_track_index = -1
                        next_reconnect_at = time.time() + reconnect_delay
                        reconnect_delay   = min(reconnect_delay * _RECONNECT_MULTIPLIER, _RECONNECT_MAX_S)
                        set_status(builtins._("Reconnecting to Discord…"))
                        continue

            if pending_sig != last_sent_sig and not rate_ok and _update_times:
                budget_opens_at = _update_times[0] + _RPC_WINDOW_S
                sleep_time = max(0.05, min(poll_interval, budget_opens_at - now))
                if sleep_time > 1.0:
                    set_status(builtins._("Waiting for Discord rate limit…"))
                wakeup.wait(timeout=sleep_time)
            else:
                wakeup.wait(timeout=poll_interval)

    except Exception as exc:
        log(f"Fatal error in Discord RPC loop: {exc}")
        set_status(builtins._("Error - Discord not running?"))
        prefs.disconnect_discord = False

    finally:
        close_rpc(clear_first=False, send_close_frame=False)
        with suppress(OSError, RuntimeError):
            if loop and not loop.is_closed():
                loop.close()
        prefs.discord_active = False
        set_status("Not connected")
        if hasattr(main, "_discord_loop_guard_lock"):
            with main._discord_loop_guard_lock:
                main._discord_loop_guard_running = False
