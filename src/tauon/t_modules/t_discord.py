from __future__ import annotations

import asyncio
import builtins
import json
import logging
import re
import threading
import time
import urllib.parse
from collections import deque
from typing import Optional

import requests

from tauon.t_modules.t_atmrip import get_uploaded_art_url as get_atmrip_art_url
from tauon.t_modules.t_litterbox import get_uploaded_art_url as get_litterbox_art_url

try:
    from pypresence import ActivityType, Presence, StatusDisplayType
except Exception:
    ActivityType      = None  # type: ignore
    Presence          = None  # type: ignore
    StatusDisplayType = None  # type: ignore

_LFM_CACHE_MAX = 256
_RPC_WINDOW_S            = 15.0
_RPC_BUDGET              = 3
_DEBOUNCE_S              = 0.25
_MIN_UPDATE_GAP_S        = 15.0
_MIN_UPDATE_GAP_CHANGE_S = 1.5
_POLL_INTERVAL_S         = 1
_IDLE_CLEAR_DELAY_S      = 30.0


# Featured-artist credits, the only thing the title cleaner strips. Matched as
# whole words with leading whitespace required, so "Drift" is never mistaken
# for "ft" and "Dance with Me" is never mistaken for a credit.
_CREDIT_WORDS = r"feat\.|feat\b|ft\.|ft\b|featuring\b|w/"
_CREDIT_RE    = re.compile(r"(?i)^[\(\[\{]\s*(?:" + _CREDIT_WORDS + r")")
_BRACKET_RE   = re.compile(r"[\(\[\{][^\(\)\[\]\{\}]*[\)\]\}]")
_FEAT_RE      = re.compile(r"(?i)\s+[-–—]?\s*(?:" + _CREDIT_WORDS + r")\s*\S")
_TRAIL_RE     = re.compile(r"[-–—:;,/]+$")


def clean_track_title(title: Optional[str]) -> str:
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


def build_lastfm_track_url(artist: Optional[str], title: Optional[str]) -> Optional[str]:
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


def resolve_lastfm_button_url_async(main, artist: Optional[str], title: Optional[str]) -> Optional[str]:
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


def discord_loop_entrypoint(main) -> None:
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

    rpc: Optional[Presence] = None
    connected            = False
    next_reconnect_at    = 0.0
    reconnect_delay      = 2.0
    consecutive_failures = 0

    last_sent_sig         = ""
    last_sent_at          = 0.0
    pending_sig           = ""
    pending_since         = 0.0
    last_sent_track_index = -1

    last_playing_state = False
    last_track_index   = -1
    start_time         = time.time()
    last_prefs_sig: tuple = ()
    idle_started_at: Optional[float] = None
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

    def safe_text(text: str, fallback: str = "…") -> str:
        clean = " ".join((text or "").split()).strip() or fallback
        return clean[:120]

    def reset_asyncio_loop(current_loop: asyncio.AbstractEventLoop) -> asyncio.AbstractEventLoop:
        try:
            if current_loop and not current_loop.is_closed():
                current_loop.close()
        except Exception:
            pass
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        return new_loop

    def _try_clear() -> None:
        try:
            rpc.clear()
        except Exception:
            try:
                rpc.clear(main.pid)
            except Exception:
                pass

    def close_rpc() -> None:
        nonlocal rpc, connected
        if rpc is not None:
            try:
                _try_clear()
            except Exception:
                pass
            try:
                rpc.close()
            except Exception:
                pass
            rpc = None
        connected = False

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        while True:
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

            if prefs.disconnect_discord or not prefs.discord_enable:
                if connected and rpc is not None and prefs.disconnect_discord:
                    try:
                        _try_clear()
                    except Exception:
                        logging.exception("Error clearing Discord presence on shutdown")
                close_rpc()
                prefs.disconnect_discord = False
                set_status("Not connected")
                log("Discord loop exiting")
                break

            now = time.time()

            if not connected:
                if now < next_reconnect_at:
                    wakeup.wait(timeout=0.25)
                    wakeup.clear()
                    continue

                if consecutive_failures >= 3:
                    log("Multiple failures — resetting asyncio loop before retry")
                    loop = reset_asyncio_loop(loop)
                    consecutive_failures = 0

                try:
                    rpc = Presence(CLIENT_ID)
                    rpc.connect()
                    connected            = True
                    reconnect_delay      = 2.0
                    consecutive_failures = 0
                    last_sent_sig        = ""
                    last_sent_at         = 0.0
                    try:
                        _try_clear()
                    except Exception:
                        pass
                    set_status("Connected")
                    log("Connected to Discord RPC")
                except Exception as exc:
                    consecutive_failures += 1
                    close_rpc()
                    next_reconnect_at = now + reconnect_delay
                    reconnect_delay   = min(reconnect_delay * 1.8, 45.0)
                    log(f"Connection failed ({consecutive_failures}): {exc}")
                    set_status(builtins._("Reconnecting to Discord…"))
                    wakeup.wait(timeout=0.25)
                    wakeup.clear()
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
                    _try_clear()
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
                    close_rpc()
                    next_reconnect_at = time.time() + reconnect_delay
                    reconnect_delay   = min(reconnect_delay * 1.8, 45.0)
                    set_status(builtins._("Reconnecting to Discord…"))
                    wakeup.wait(timeout=0.5)
                    wakeup.clear()
                    continue

            if activity_hidden:
                wakeup.wait(timeout=poll_interval)
                wakeup.clear()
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
                if album and len(album) == 1:
                    album += " "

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
                        if url:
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

                buttons: list[dict] = []
                if prefs.discord_lastfm_button:
                    lfm_url = resolve_lastfm_button_url_async(main, tr.artist, tr.title)
                    if lfm_url:
                        buttons.append({"label": "🔎 Track Info", "url": lfm_url})
                if prefs.discord_show_tauon_button:
                    buttons.append({"label": "🌐 Tauon", "url": "https://tauonmusicbox.rocks/"})

                payload = {
                    "activity_type":       ActivityType.LISTENING,
                    "status_display_type": status_display,
                    "pid":                 main.pid,
                    "name":                safe_text(artist, "Tauon"),
                    "details":             details,
                    "state":               state_text,
                    "large_image":         cached_large_image,
                    "small_image":         cached_small_image,
                }

                if buttons:
                    payload["buttons"] = buttons[:2]
                if is_playing:
                    payload["start"] = int(start_time)
                    if state_now != PlayingState.URL_STREAM:
                        payload["end"] = int(start_time + tr.length)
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
                    consecutive_failures += 1
                    log(f"RPC update failed ({consecutive_failures}): {exc}; will reconnect")
                    try:
                        _try_clear()
                    except Exception:
                        pass
                    close_rpc()
                    last_sent_sig = ""
                    next_reconnect_at = time.time() + reconnect_delay
                    reconnect_delay   = min(reconnect_delay * 1.8, 45.0)
                    set_status(builtins._("Reconnecting to Discord…"))
                    wakeup.wait(timeout=0.5)
                    wakeup.clear()
                    continue

            if pending_sig != last_sent_sig and not rate_ok and _update_times:
                budget_opens_at = _update_times[0] + _RPC_WINDOW_S
                sleep_time = max(0.05, min(poll_interval, budget_opens_at - now))
                if sleep_time > 1.0:
                    set_status(builtins._("Waiting for Discord rate limit…"))
                wakeup.wait(timeout=sleep_time)
            else:
                wakeup.wait(timeout=poll_interval)
            wakeup.clear()

    except Exception as exc:
        log(f"Fatal error in Discord RPC loop: {exc}")
        set_status(builtins._("Error - Discord not running?"))
        prefs.disconnect_discord = False

    finally:
        close_rpc()
        try:
            if loop and not loop.is_closed():
                loop.close()
        except Exception:
            pass
        prefs.discord_active = False
        set_status("Not connected")
        if hasattr(main, "_discord_loop_guard_lock"):
            with main._discord_loop_guard_lock:
                main._discord_loop_guard_running = False
