from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tauon.t_modules.t_enums import MiniModeMode
from tauon.t_modules.t_extra import RadioStation

if TYPE_CHECKING:
	from pathlib import Path
	from typing import Literal


@dataclass
class Prefs:
	"""Used to hold any kind of settings"""

	def __post_init__(self) -> None:
		# Scale the built-in row-height default (the "Thick default" preset) for fresh configs.
		if self.playlist_row_height == 27:
			self.playlist_row_height = round(27 * self.ui_scale)

	# fmt:off
	view_prefs:              dict[str, object]
	encoder_output:          Path
	window_opacity:          float
	ui_scale:                float
	power_save:              bool
	discord_allow:           bool
	left_window_control:     bool
	macstyle:                bool
	macos:                   bool
	phone:                   bool
	force_subpixel_text:     bool
	desktop:                 str
	album_mode:              bool = False
	colour_from_image:       bool = False
	dim_art:                 bool = False
	prefer_side:             bool = True  # Saves whether side panel is shown or not
	pause_fade_time:          int = 400
	change_volume_fade_time:  int = 400
	cross_fade_time:          int = 700
	use_pre_roll:            bool = False
	pre_roll_time:           int = 1500
	playback_speed:         float = 1.0
	playback_tempo:         float = 1.0
	volume_wheel_increment:   int = 2
	rename_folder_template:   str = "<albumartist> - <album>"
	rename_tracks_template:   str = "<tn>. <artist> - <title>.<ext>"

	enable_web:   bool = False
	allow_remote: bool = False
	expose_web:   bool = True

	show_transfer:       bool = True
	show_queue:          bool = True
	prefer_bottom_title: bool = True
	append_date:         bool = True

	update_title:  bool = False
	scroll_enable: bool = True
	smooth_scroll_enable: bool = False
	smooth_scroll_speed:  float = 1.0
	break_enable:  bool = True

	transcode_codec:   str = "opus"
	transcode_mode:    str = "single"
	transcode_bitrate: int = 64
	transcode_embed_art: bool = False
	transcode_copy_art:  bool = True

	#line_style: int = 1
	device:      int = 1
	device_name: str = ""

	cache_gallery:           bool = True
	gallery_row_scroll:      bool = False
	gallery_scroll_wheel_px: int = 90

	playlist_font_size:  int = 15
	playlist_row_height: int = 27

	acoustid_api_key: str = ""
	tag_editor_auto_slashes: bool = True
	save_synced_to_lrc: bool = True
	allow_overwrite_synced_with_static: bool = False

	use_title:    bool = False
	auto_extract: bool = False
	auto_del_zip: bool = False
	pl_thumb:     bool = False

	ui_font_family:            str = ""  # Picked in settings; leads the stacks below, "" for the default
	use_custom_fonts:          bool = False
	linux_font:                str = "Noto Sans, Noto Sans CJK JP, Arial,"
	linux_font_semibold:       str = "Noto Sans, Noto Sans CJK JP, Arial, Medium"
	linux_font_bold:           str = "Noto Sans, Noto Sans CJK JP, Bold"
	linux_font_condensed:      str = "Noto Sans, Extra-Condensed"
	linux_font_condensed_bold: str = "Noto Sans, Extra-Condensed Bold"

	spec2_scroll: bool = True

	spec2_p_base:     list[float] = field(default_factory=lambda: [10, 10, 100])
	spec2_p_multiply: list[float] = field(default_factory=lambda: [0.5, 1, 1])

	spec2_base:           list[float] = field(default_factory=lambda: [10, 10, 100])
	spec2_multiply:       list[float] = field(default_factory=lambda: [0.5, 1, 1])
	spec2_colour_setting: str = "custom"

	auto_lfm:      bool = False
	scrobble_mark: bool = False
	enable_mpris:  bool = True

	replay_gain:       int  = 0  # 0=off 1=track 2=album
	replay_preamp:     int  = 0  # db
	replay_allow_compression: bool = True
	radio_page_lyrics: bool = True

	show_gimage:      bool = False
	end_setting:      str  = "stop"
	show_lyrics_side: bool = True

	log_vol: bool = False

	transcode_opus_as: bool = False

	discord_active:     bool = False
	discord_ready:      bool = False
	disconnect_discord: bool = False
	discord_card_layout: str = "title_artist"
	discord_member_list_display: str = "artist"
	discord_clean_title:         bool = True
	discord_lastfm_button:       bool = False
	discord_show_tauon_button:   bool = True
	discord_keep_idle:           bool = False
	discord_litterbox_upload:    bool = False
	discord_atmrip_upload:       bool = False
	# Online album art sources for the presence, each opted into
	discord_art_musicbrainz:     bool = False
	discord_art_deezer:          bool = False
	discord_art_itunes:          bool = False

	monitor_downloads: bool = True
	extract_to_music:  bool = False

	enable_lb: bool = False
	lb_token:  str  = ""

	use_jump_crossfade:       bool = True
	use_transition_crossfade: bool = False
	use_pause_fade:           bool = True
	resume_on_jump:           bool = True

	show_notifications: bool = True

	true_shuffle:      bool = True
	ban_skip_shuffle:  bool = True
	ban_skip_normal:   bool = False
	banned_folders:    set[str] = field(default_factory=set[str])
	append_total_time: bool = False
	backend:           int  = 4  # 1 basslib(removed), 2 gstreamer, 4 phazor

	album_repeat_mode:  bool = False  # passed to pctl
	album_shuffle_mode: bool = False  # passed to pctl

	finish_current: bool = False  # Finish current album when adding to queue

	reload_play_state: bool = False  # Resume playback on app restart
	resume_play_wake:  bool = False  # Resume playback on wake
	reload_state: tuple[int, float] | None = None
	# fmt:on

	mono: bool = False

	last_fm_token = None
	last_fm_username = ""
	libre_fm_token = None
	libre_fm_username = ""
	auto_libre_fm: bool = False

	use_card_style: bool = True

	plex_username = ""
	plex_password = ""
	plex_servername = ""
	plex_library = ""

	auto_lyrics: bool = False  # Function has been disabled
	search_lyrics: bool = False  # Include lyrics text in global search
	jelly_username: str = ""
	jelly_password: str = ""
	jelly_server_url: str = "http://localhost:8096"
	jelly_stream_bitrate: int = 0
	jelly_stream_format: str = "mp3"
	subsonic_stream_format: str = "mp3"
	plex_stream_bitrate: int = 0
	plex_stream_format: str = "mp3"  # Plex only converts to mp3 here, so this isn't saved

	auto_lyrics_checked: list = field(default_factory=list)

	show_side_art: bool = True
	always_pin_playlists: bool = True

	gallery_single_click: bool = True
	custom_bg_opacity = 40

	tabs_on_top: bool = True

	showcase_vis: bool = True
	spectrogram_colour: int = 0  # preset index (t_custom.SPECTRO_PRESETS)
	show_lyrics_showcase: bool = True
	showcase_wide_art: bool = False

	spec2_colour_mode = 0

	device_buffer = 80
	device_buffer_custom: bool = False  # off: the backend picks

	eq = [0.0] * 10
	use_eq: bool = False

	use_bs2b: bool = False
	bs2b_fcut: int = 700
	bs2b_feed_db: float = 4.5

	bio_large: bool = False
	discord_show: bool = False

	min_to_tray: bool = False
	start_in_tray: bool = False

	prefer_synced_lyrics: bool = True
	lyrics_language: str = ""  # Key of the last lyric variant picked in the switcher
	lyrics_text_size: int = 0  # Points added to the lyrics fonts
	lyrics_centre: bool = False
	lyrics_word_style: str = "line"  # Synced lyrics highlight: "line", "step" or "sweep"
	lyrics_word_estimate: bool = False  # Guess word timing for lines without word stamps
	lyrics_blur: bool = True  # Blur synced lines more the further they are from the active one
	lyrics_glide: bool = True  # Synced lyrics glide to the next line instead of jumping (not mini modes)
	lyrics_reading: str = "original"  # Japanese lyrics: "original", "furigana", "kana" or "romaji"
	sync_lyrics_time_offset: int = 0  # In milliseconds, on top of the measured output latency

	playback_follow_cursor: bool = False

	gst_output = "rgvolume pre-amp=-2 fallback-gain=-6 ! autoaudiosink"

	art_bg: bool = True
	art_bg_stronger = 1
	art_bg_opacity = 10
	art_bg_blur = 9
	art_bg_frosted: bool = True

	# Which playback panel the standard (non-custom) layout draws along the
	# bottom: the classic bar, or the roomier Feux panel. gui.panelBY follows
	# it (see GuiVar.rescale). The custom layout picks its panel per widget.
	feux_panel: bool = True
	# Whether the Feux panel shows cover art on its left. With it off the
	# title and artist sit against the panel's left edge instead. Shared by
	# the standard and custom layouts -- there is only ever one Feux panel.
	feux_panel_art: bool = True
	# Whether the Feux panel's scrub bar shows the playing track's waveform
	# as needles (see t_waveform). Scanned with FFmpeg, kept in memory only.
	feux_panel_waveform: bool = True
	# Advance seek bars continuously instead of once a second (Candy Factory always does)
	smooth_progress: bool = False
	# Width of the Feux panel's now-playing pod -- the art and title, up to the
	# hairline the user drags. Stored unscaled (see FeuxBar.POD1_W, the default)
	# so a chosen width holds its proportions across a UI scale change; the
	# panel clamps it to FeuxBar.POD1_MIN_W / POD1_MAX_W -- the floor is the
	# default, so the drag only widens the pod -- and to what the segment can
	# actually spare. Whatever it takes comes out of the scrub bar.
	feux_panel_pod1_w: float = 264.0

	random_mode: bool = False
	repeat_mode: bool = False

	failed_artists: list[str] = field(default_factory=list)
	failed_background_artists: list[str] = field(default_factory=list)

	artist_list: bool = False
	import_sort_tracks: bool = True

	transcode_inplace: bool = False

	lyrics_enables: list[str] = field(default_factory=lambda: ["LRCLIB"])

	fatvap = "6b2a9499238ce6416783fc8129b8ac67"

	fanart_notify: bool = True
	discogs_pat = ""

	artist_list_prefer_album_artist: bool = True
	# Sort "The Beatles" under B in artist sorts and the artist list
	sort_ignore_the: bool = True

	# Multi-artist tags, applied when tags are scanned
	artist_joiner:           str = "; "
	artist_split_semicolon:  bool = True
	artist_split_middle_dot: bool = False
	artist_split_bullet:     bool = False

	@property
	def volume_locked(self) -> bool:
		"""Volume is fixed at 100%: by Disable volume control, or always under Target bit-perfect"""
		return self.disable_volume or self.bit_perfect

	@property
	def artist_split_separators(self) -> list[str]:
		"""Separators that split single-value artist tags."""
		return [
			separator
			for separator, enabled in (
				(";", self.artist_split_semicolon),
				("·", self.artist_split_middle_dot),
				("•", self.artist_split_bullet),
			)
			if enabled
		]

	mini_mode_mode = MiniModeMode.MINI

	download_dir1 = ""
	dd_index: bool = False

	metadata_page_port = 7590

	custom_encoder_output = ""
	column_aa_fallback_artist: bool = False
	column_album_art_full_height: bool = True
	# Album title rows: "compact" (one row) or "full" (art, artist and album on separate lines)
	tracklist_title_style: str = "compact"
	# Standard view track rows show the title without the artist
	tracklist_hide_artist: bool = False
	# Bracketed parts of track titles, e.g. "(feat. …)", drawn in a muted neutral
	tracklist_dim_brackets: bool = True

	meta_persists_stop: bool = False
	meta_shows_selected: bool = False
	meta_shows_selected_always: bool = False

	left_align_album_artist_title: bool = False
	tracklist_scrollbar_left: bool = False
	tracklist_album_only: bool = False
	stop_notifications_mini_mode: bool = False
	scale_want: float = 1
	x_scale: bool = True
	hide_queue: bool = True
	show_playlist_list: bool = True
	thin_gallery_borders: bool = False

	chart_rows = 3
	chart_columns = 3
	chart_bg: list[int] = field(default_factory=lambda: [7, 7, 7])
	chart_text: bool = True
	chart_font = "Monospace 10"
	chart_tile: bool = False

	chart_cascade: bool = False
	chart_c1 = 5
	chart_c2 = 6
	chart_c3 = 10
	chart_d1 = 2
	chart_d2 = 2
	chart_d3 = 2

	art_in_top_panel: bool = True
	always_art_header: bool = False

	# center_bg = True
	ui_lang: str = "auto"
	side_panel_layout = 0
	side_panel_left: bool = False
	use_absolute_track_index: bool = False

	hide_bottom_title: bool = True
	auto_goto_playing: bool = False

	diacritic_search: bool = True
	increase_gallery_row_spacing: bool = False
	center_gallery_text: bool = False
	gallery_show_year: bool = False

	theme: int = 14
	theme_name = "Vape"
	transparent_mode: int = 0
	# Candy Factory: the glass-and-gel skin (t_aero). Exclusive with the art
	# backgrounds and window transparency
	aero: bool = False
	aero_motion: bool = True
	# 0: Obsidian for dark, colourless art, Dusk otherwise; 1: always Dusk; 2: always Obsidian
	aero_variant: int = 0
	# Leave the gaps between Candy Factory's panels clear, so they float on the
	# desktop (the panels still frost the animated sky)
	# The glass spectrum under the art in the right side panel
	side_panel_spectrum: bool = False
	# How much heavier than the other panels the tracklist fill is held, so a
	# busy desktop doesn't read through the rows. 0 keeps it in line with them
	transparency_tracklist_darkness: float = 0.0
	# Scales how far every glass panel is held off opaque; 1.0 is the default
	transparency_intensity: float = 1.0
	rounded_corners: bool = False
	corner_radius: int = 10
	left_panel_mode = "playlist"

	folder_tree_codec_colours: bool = False

	subsonic_stream_bitrate = 0  # Kbps to transcode streams to. 0 is off, for all three of these

	show_side_lyrics_art_panel: bool = True

	gst_use_custom_output: bool = False

	notify_include_album: bool = True

	auto_dl_artist_data: bool = True

	enable_fanart_artist: bool = False
	enable_fanart_bg: bool = False
	enable_fanart_cover: bool = False

	always_auto_update_playlists: bool = False

	subsonic_server = "http://localhost:4040"
	subsonic_user = ""
	subsonic_password = ""
	subsonic_password_plain: bool = False
	subsonic_generator_cache: bool = False

	subsonic_playlists = {}

	read_ratings: bool = True
	# None until the user is asked, on their first rating of a local file
	write_ratings: bool | None = None
	rating_playtime_stars: bool = False
	rating_whole_stars: bool = False
	# Keep each file's modified date unchanged when a rating is written into it
	preserve_rating_mtime: bool = False

	lyrics_subs = {}

	radio_urls: list[RadioStation] = field(default_factory=list[RadioStation])

	lyric_metadata_panel_top: bool = False
	sync_target = ""
	sync_deletes: bool = False
	sync_playlist: int | None = None
	download_playlist: int | None = None

	autoscan_playlist_folder: bool = False
	playlist_folder_path: str = ""

	synced_lyrics_editor_track_end_mode: Literal["stop", "autosave", "full save", "repeat"] = "repeat"
	save_lyrics_changes_to_files: bool = False
	show_lyrics_save_menu: bool = True

	sep_genre_multi: bool = False
	topchart_sorts_played: bool = True

	remove_network_tracks: bool = False
	bypass_transcode: bool = False
	force_hide_max_button: bool = False
	zoom_art: bool = False
	auto_rec: bool = False
	radio_record_codec = "OPUS"
	pa_fast_seek: bool = False
	precache: bool = False
	# TODO(Martin): cache_list isn't really used anywhere and will always be empty?
	cache_list: list[str] = field(default_factory=list[str])
	cache_limit = 2000  # in mb
	network_stream: bool = True  # Stream network tracks directly rather than downloading first
	stream_buffer = 50  # Size of the in-memory file/stream buffer, in mb
	save_window_position: bool = True
	always_ffmpeg: bool = False

	back_restarts: bool = False

	old_playlist_box_position = 0
	listenbrainz_url = ""
	maloja_enable: bool = False
	maloja_url = ""
	maloja_key = ""

	scrobble_hold: bool = False
	scrobble_radios: bool = True
	# Scrobble under the album artist rather than the track artist
	scrobble_album_artist: bool = False
	# Leave "(Remastered)" and the like out of scrobbled titles
	scrobble_strip_remastered: bool = False
	# Save unsent scrobbles to disk and retry them, including after a restart
	scrobble_offline_queue: bool = True

	# Allow Tauon to scrobble tracks played from a given streaming service.
	# Useful to disable when the service scrobbles to Last.fm/ListenBrainz on its own.
	scrobble_jellyfin: bool = True
	scrobble_tidal: bool = True
	scrobble_subsonic: bool = True
	scrobble_plex: bool = True

	artist_list_sort_mode = "alpha"

	phazor_device_selected = "Default"
	phazor_devices = ["Default"]
	bg_flips = set()
	use_tray: bool = False
	tray_show_title: bool = False
	drag_to_unpin: bool = True
	enable_remote: bool = False
	mcp_enabled: bool = False
	# Bearer token AI assistants connect with, made when MCP is first turned on
	mcp_token: str = ""

	artist_list_style = 1
	discord_enable: bool = False
	stop_end_queue: bool = False
	auto_queue: bool = False
	# Queued tracks play at track end even with repeat on
	queue_overrides_repeat: bool = True

	block_suspend: bool = False
	smart_bypass: bool = True
	seek_interval = 15
	shuffle_lock: bool = False
	album_shuffle_lock_mode: bool = False
	premium: bool = False
	radio_thumb_bans: list[str] = field(default_factory=list[str])
	release_splash_version: str = ""
	show_nag: bool = False

	playlist_exports = {}
	show_chromecast: bool = False

	samplerate = 48000
	resample = 1
	volume_power = 2

	tmp_cache: bool = True

	sat_url = ""
	lyrics_font_size = 15

	use_gamepad: bool = True
	# Saved in window-state.json, as the launcher picks the renderer before tauon.conf loads
	software_renderer: bool = False
	avoid_resampling: bool = False
	# Keep PCM bit for bit on its way out: overrides volume, ReplayGain, the
	# EQ, crossfeed, playback speed and crossfades
	bit_perfect: bool = False
	# Hide the volume sliders and play at full volume
	disable_volume: bool = False
	force_stereo_output: bool = False
	# Send DSD to the device as DSD instead of decoding it to PCM. PipeWire only,
	# and only with a DAC that takes native DSD.
	dsd_direct: bool = False
	use_scancodes: bool = False

	artist_list_threshold = 4
	allow_video_formats: bool = True
	mini_mode_on_top: bool = True
	mini_mode_lyrics: bool = False
	tray_theme = "pink"

	lastfm_pull_love: bool = False
	row_title_format = 1
	row_title_genre: bool = False
	row_title_separator_type = 1
	search_on_letter: bool = True

	gallery_combine_disc: bool = False
	pipewire: bool = True
	tidal_quality = 1

	jump_start: bool = True

	milk: bool = False
	auto_milk: bool = True
	# Runtime type is Path; serialised to state.p as str (a pickled Path is OS-specific)
	loaded_preset: Path | None = None
	# Cut Out: key blacks/greys in the visualiser to transparent so the album
	# art drawn beneath shows through.
	milk_cut_out: bool = False
	# Visualiser opacity, 0.0 (invisible) to 1.0 (opaque). Set by the corner slider.
	milk_opacity: float = 1.0
	# Favorited Milkdrop presets, as full path strings.
	milk_favorite_presets: list[str] = field(default_factory=list)

	taskbar_progress: bool = True
	taskbar_buttons: bool = True
