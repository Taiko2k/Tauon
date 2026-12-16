// PHAzOR - Audio playback module for Tauon Music Box
//
// Copyright © 2020, Taiko2k captain(dot)gxj(at)gmail.com
//
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU Lesser General Public License for more details.
//
// You should have received a copy of the GNU General Public License
// along with this program.  If not, see <http://www.gnu.org/licenses/>.

#define STRINGIFY(x) #x
#define TOSTRING(x) STRINGIFY(x)
#if __STDC_VERSION__ < 201710L
	#pragma message("Current __STDC_VERSION__ value: " TOSTRING(__STDC_VERSION__))
	#error "Phazor requires C17 or later."
#endif
#if __STDC_VERSION__ < 202311L
	#pragma message("Note: C23 not supported! Current __STDC_VERSION__ value: " TOSTRING(__STDC_VERSION__))
//	#error "Phazor requires C23 or later."
#endif

#ifdef WIN64
	#include <windows.h>
	#ifndef __MINGW64__
		#define usleep(usec) Sleep((usec) / 1000)  // Convert microseconds to milliseconds
	#endif
#else
	#include <unistd.h>
#endif

#if defined(PIPE) && defined(MINI)
	#error "Only one backend can be selected!"
#endif
#ifdef PIPE
	#pragma message("Building using PipeWire as the backend.")
#elif defined(MINI)
	#pragma message("Building using miniaudio as the backend.")
#else
	#error "You need to select a backend with '-D MINI' or '-D PIPE'!"
#endif

#ifdef PIPE
	#include <pipewire/pipewire.h>
	#include <pipewire/extensions/metadata.h>
	#include <spa/param/audio/format-utils.h>
	#include <spa/param/audio/dsd.h>
	#include <spa/pod/builder.h>
	#include <spa/pod/parser.h>
	#include <spa/pod/iter.h>
	#include <spa/param/props.h>
	#include <spa/utils/result.h>
#endif

#define _GNU_SOURCE
// C23 has it by default
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <limits.h>
#include <math.h>
#include <pthread.h>
#include <time.h>


#ifdef MINI
	#define MINIAUDIO_IMPLEMENTATION
	#define MA_NO_GENERATION
	#define MA_NO_DECODING
	#define MA_NO_ENCODING
	#define MA_ENABLE_ONLY_SPECIFIC_BACKENDS
	#if defined(__ANDROID__)
		#define MA_ENABLE_AAUDIO
		#define MA_ENABLE_OPENSL
	#else
		#define MA_ENABLE_WASAPI
		#define MA_ENABLE_PULSEAUDIO
		#define MA_ENABLE_COREAUDIO
		#define MA_ENABLE_OSS
		#define MA_ENABLE_SNDIO
		#define MA_ENABLE_AUDIO4
	#endif	//#define MA_DEBUG_OUTPUT
	#include "miniaudio/miniaudio.h"
#endif

#include <FLAC/stream_decoder.h>
#include <mpg123.h>
#include "vorbis/codec.h"
#include "vorbis/vorbisfile.h"
#include "opus/opusfile.h"
#include <sys/stat.h>
#include <samplerate.h>
#include <libopenmpt/libopenmpt.h>
#include <libopenmpt/libopenmpt_stream_callbacks_file.h>
#include "kissfft/kiss_fftr.h"
#include "wavpack/wavpack.h"
#include "gme/gme.h"

#include "pcm.h"
#include "tempo.h"
#include "bs2b.h"

#include <Python.h>
// Module method definitions (if any)
static PyMethodDef PhazorMethods[] = {
	{NULL, NULL, 0, NULL} // Sentinel
};

// Module definition
static struct PyModuleDef phazor_module = {
	PyModuleDef_HEAD_INIT,
	"phazor",                  // Module name
	NULL,                      // Module documentation (may be NULL)
	-1,                        // Size of per-interpreter state of the module
	PhazorMethods              // Methods table
};

#ifdef WIN64
	__declspec(dllexport)
	#define EXPORT __declspec(dllexport)
#else
	#define EXPORT
#endif

enum logtypes {LOG_INFO, LOG_WARNING, LOG_ERROR, LOG_CRITICAL, LOG_DEBUG};

static void log_msg(int type, const char *fmt, ...) {
	PyGILState_STATE gstate = PyGILState_Ensure();
	static PyObject *logging = NULL;

	// import logging module on demand
	if (logging == NULL){
		logging = PyImport_ImportModule("logging");
		if (logging == NULL) {
			PyErr_SetString(
				PyExc_ImportError,
				"Could not import module 'logging'"
			);
			PyGILState_Release(gstate);
			return;
		}
	}
	/* format message */
	char buffer[1024];

	va_list args;
	va_start(args, fmt);
	vsnprintf(buffer, sizeof(buffer), fmt, args);
	va_end(args);
	PyObject *py_msg = PyUnicode_FromString(buffer);

	const char *method = NULL;
	switch (type) {
		case LOG_INFO:     method = "info";     break;
		case LOG_WARNING:  method = "warning";  break;
		case LOG_ERROR:    method = "error";    break;
		case LOG_CRITICAL: method = "critical"; break;
		case LOG_DEBUG:    method = "debug";    break;
		default:           method = "info";     break;
	}
	PyObject_CallMethod(logging, method, "O", py_msg);

	Py_DECREF(py_msg);
	PyGILState_Release(gstate);
}

// Entry point for the module
PyMODINIT_FUNC PyInit_phazor(void) {
	return PyModule_Create(&phazor_module);
}

#define BUFF_SIZE 240000  // Decoded data buffer size
#define BUFF_SAFE 100000  // Ensure there is this much space free in the buffer

#define VIS_SIDE_MAX 10000
float vis_side_buffer[VIS_SIDE_MAX];
int vis_side_fill = 0;

double t_start, t_end;

bool out_thread_running = false;
bool called_to_stop_device = false;
bool device_stopped = false;
bool signaled_device_unavailable = false;
bool pulse_connected = false;
static volatile bool pw_need_restart = false;
static volatile bool pw_running = false;

float fade_buffer[PCM_SPEAKERS][BUFF_SIZE];
uint16_t fade_mask[BUFF_SIZE];
uint32_t fade_kbps[BUFF_SIZE];

int16_t temp16l[BUFF_SIZE];
int16_t temp16r[BUFF_SIZE];

float re_in[BUFF_SIZE * 2];
float re_out[BUFF_SIZE * 2];

int fade_fill = 0;
bool fade_lockout = false;
float fade_mini = 0.0;
int fade_position = 0;
int fade_2_flag = 0;

// Statically initialised: a zeroed mutex is invalid on macOS and never locks
pthread_mutex_t buffer_mutex = PTHREAD_MUTEX_INITIALIZER;

static inline void buffer_lock(void) { pthread_mutex_lock(&buffer_mutex); }
static inline void buffer_unlock(void) { pthread_mutex_unlock(&buffer_mutex); }
pthread_mutex_t fade_mutex;

//pthread_mutex_t pulse_mutex;

float out_buff[2048 * 2];

//#ifdef AO
//	char out_buffc[2048 * 4];
//	int32_t temp32 = 0;
//#endif

int position_count = 0;
int current_length_count = 0;

float playback_speed = 1.0f;
SRC_STATE *speed_src = NULL;
bool speed_engaged = false;
bool speed_tail = false;
bool speed_eof = false;
uint16_t speed_mask = 0;

float playback_tempo = 1.0f;
tempo_stretcher tempo;
bool tempo_engaged = false;

int sample_rate_out = 44100;
int sample_rate_src = 0;
int src_channels = 2;

pcm_mixer output_mixer = {.channels = 2, .map = {PCM_FL, PCM_FR}, .source_mask = -1};
pcm_mixer analysis_mixer = {.channels = 2, .map = {PCM_FL, PCM_FR}, .source_mask = -1};

// Channel diagnostics: the layout last played and peaks since the last read.
uint16_t playing_mask = PCM_STEREO_MASK;
float source_peaks[PCM_SPEAKERS];
float output_peaks[PCM_MAX_CHANNELS];

int current_sample_rate = 0;
// Rate the device side runs at: the PipeWire graph, or miniaudio's internal rate
int device_rate = 0;
int want_sample_rate = 0;
int sample_change_byte = 0;

bool reset_set = false;

// Set by the device callback, logged by the main loop
volatile int log_buffering_start = 0;
volatile int log_buffering_done = 0;
// Underrun diagnostics: frames of silence while playing, and old-track
// fade audio appended because the new track wasn't ready
volatile int log_short_frames = 0;
volatile int log_short_calls = 0;
volatile int log_fade_putback = 0;

static int frames_to_ms(int frames) {
	return current_sample_rate > 0 ? (int) ((int64_t) frames * 1000 / current_sample_rate) : 0;
}
int reset_set_value = 0;
int reset_set_byte = 0;
// Set when a frame read applies reset_set_value, so get_audio can split its
// heard-position record at that frame
bool heard_reset_hit = false;
int heard_reset_to = 0;

int rg_byte = 0;
float rg_value_pending = 1.0;
float rg_value_current = 1.0;
float rg_output_base = 1.0f;
float rg_output_correction = 1.0f;
float rg_output_correction_target = 1.0f;
int rg_output_correction_ramp_remaining = 0;
float rg_output_pending_base = 1.0f;
float rg_output_pending_correction = 1.0f;
bool rg_output_boundary_pending = false;


char load_target_file[4096]; // 4069 bytes for max linux filepath
char loaded_target_file[4096] = ""; // 4069 bytes for max linux filepath

// Marks whether the (pending/loaded) target is a network URL that should be
// streamed through the byte_stream buffer rather than handed to FFmpeg (radio)
int load_target_net_pending = 0;
int load_target_net = 0;
int loaded_target_net = 0;

// Marks a (pending/loaded) local target that is still being written, such as
// a download in progress. Reaching the end of it means waiting for more, not
// the end of the track, until set_file_complete() says it is all there.
int load_target_growing_pending = 0;
// The next network target's bitrate in kbps, if known, so it can start on a
// couple of seconds of audio rather than a fixed amount
int load_target_kbps_pending = 0;
int load_target_kbps = 0;
int load_target_growing = 0;
volatile int loaded_target_growing = 0;

// True for "scheme://..." targets (http, rtsp, rtmp, mms...), false for local paths
static bool is_url(const char *target) {
	const char *c = target;
	while ((*c >= 'a' && *c <= 'z') || (*c >= 'A' && *c <= 'Z') || (*c >= '0' && *c <= '9')
			|| *c == '+' || *c == '-' || *c == '.') c++;
	return c != target && strncmp(c, "://", 3) == 0;
}

unsigned int load_target_seek = 0;
unsigned int next_ready = 0;
unsigned int seek_request_ms = 0;

int subtrack = 0;

float volume_want = 1.0;
float volume_on = 1.0;
float volume_ramp_speed = 750;  // ms for 1 to 0

/* int active_latency = 0; */

int codec = 0;
int error = 0;

float peak_l = 0.;
float peak_roll_l = 0.;
float peak_r = 0.;
float peak_roll_r = 0.;

float gate = 1.0;  // Used for ramping

int config_fast_seek = 0;
int config_dev_buffer = 0;  // ms, 0 = automatic
int config_fade_jump = 1;
char config_output_sink[256]; // 256 just a conservative guess
int config_fade_duration = 700;
int config_resample_quality = 2;
int config_resample = 1;
int config_always_ffmpeg = 0;
int config_volume_power = 2;
// Target bit-perfect. The app ramps the volume to 100% for it, so the switch
// fades rather than jumps; at 100% the volume multiply is exact.
int config_bit_perfect = 0;
int config_feed_samplerate = 48000;
int config_min_buffer = 30000;
int config_stream_buffer_mb = 50;  // In-memory file/stream buffer size in MB
int config_force_stereo = 0;
int config_dsd_direct = 0;  // Send DSD to the device untouched instead of decoding it to PCM
int config_pre_roll_ms = 0;
int64_t pre_roll_remaining = 0;  // Output frames, or bytes per channel for DSD
bool pre_roll_waiting_format = false;

// Called with buffer_mutex held, after the output rate has been selected.
static void arm_pre_roll(int rate) {
	pre_roll_remaining = (int64_t) rate * config_pre_roll_ms / 1000;
}

#ifdef PIPE
static void pre_roll_wait_for_format() {
	buffer_lock();
	pre_roll_waiting_format = config_pre_roll_ms > 0;
	buffer_unlock();
}
#endif

#define EQ_BAND_COUNT 10
#define EQ_AUTO_HEADROOM_MARGIN_DB 1.0f
#define LIMITER_THRESHOLD 0.89125093813f // -1 dBFS
#define LIMITER_ATTACK_MS 1.5f
#define LIMITER_RELEASE_MS 120.0f
#define RG_COMPRESSOR_THRESHOLD 0.89125093813f // -1 dBFS
#define RG_COMPRESSOR_RELEASE_MS 150.0f

// Release the output device after this long paused so the sink can suspend
#define PAUSE_RELEASE_MS 60000

typedef struct {
	float b0;
	float b1;
	float b2;
	float a1;
	float a2;
	float z1[PCM_SPEAKERS];
	float z2[PCM_SPEAKERS];
} eq_biquad_t;

static const float eq_band_freqs[EQ_BAND_COUNT] = {
	31.25f, 62.5f, 125.0f, 250.0f, 500.0f, 1000.0f, 2000.0f, 4000.0f, 8000.0f, 16000.0f
};
eq_biquad_t eq_bands[EQ_BAND_COUNT];
float eq_band_gain_db[EQ_BAND_COUNT] = {0};
int eq_enabled = 0;
int eq_active = 0;
int eq_coeff_sample_rate = 0;
bool eq_dirty = true;
float eq_headroom_db = 0.0f;
float eq_headroom_gain = 1.0f;
bs2b_state bs2b = {.fcut = BS2B_DEFAULT_FCUT, .feed_db = BS2B_DEFAULT_FEED_DB, .dirty = true};
float limiter_gain = 1.0f;
float limiter_attack_coeff = 0.0f;
float limiter_release_coeff = 0.0f;
int limiter_coeff_sample_rate = 0;
// Shared output compressor for ReplayGain and positive EQ boosts.
int rg_compressor_enabled = 0;
// Set when disabled mid gain ramp; the compressor stays on until it ends.
int rg_compressor_disable_pending = 0;
int rg_compressor_active = 0;
float rg_compressor_gain = 1.0f;
float rg_compressor_release_coeff = 0.0f;
int rg_compressor_coeff_sample_rate = 0;

unsigned int test1 = 0;

enum status {
	PLAYING,
	PAUSED,
	STOPPED,
	RAMP_DOWN,
	ENDING,
};

enum command_status {
	NONE,
	START,
	LOAD, // used internally only
	SEEK,
	STOP,
	PAUSE,
	RESUME,
	EXIT,
};

enum decoder_types {
	UNKNOWN,
	FLAC,
	MPG,
	VORBIS,
	OPUS,
	FFMPEG,
	WAVE,
	MPT,
	FEED,
	WAVPACK,
	GME,
	DSD_RAW,
};

enum result_status_enum {
	WAITING,
	SUCCESS,
	FAILURE
};

int result_status = WAITING;
int mode = STOPPED;
int command = NONE;
// The last track drained to its end rather than being stopped or failing
bool played_out = false;

int decoder_allocated = 0;
int buffering = 0;

int flac_got_rate = 0;

#ifdef MINI
	ma_context_config c_config;
	ma_device_config config;
	ma_device device;
#endif


// Reasons get_bit_perfect() gives for samples not reaching the device as decoded
enum bit_perfect_reason {
	BP_IDLE = 1 << 0,             // nothing playing
	BP_VOLUME = 1 << 1,           // volume below 100%, or ramping
	BP_GAIN = 1 << 2,             // ReplayGain, pre-amp or its compressor
	BP_EQ = 1 << 3,
	BP_CROSSFEED = 1 << 4,
	BP_TEMPO = 1 << 5,
	BP_RESAMPLE = 1 << 6,         // PHAzOR or FFmpeg resamples
	BP_DEVICE_RESAMPLE = 1 << 7,  // the sound server or device runs at another rate
	BP_MIX = 1 << 8,              // channels mixed or dropped for the device
	BP_DEPTH = 1 << 9,            // over 24 bit, more than a float holds
	BP_FADE = 1 << 10,            // a fade or crossfade is under way
	BP_SERVER_VOLUME = 1 << 11,   // PipeWire scales the stream or sink in software
	BP_SERVER_MIX = 1 << 12,      // another stream is playing into the same sink
	BP_SERVER_ROUTE = 1 << 13,    // routed through a virtual sink or filter
	BP_DEVICE_DEPTH = 1 << 14,    // the device format holds fewer bits than the source
	BP_BLUETOOTH = 1 << 15,       // re-encoded for a Bluetooth codec
	BP_DITHER = 1 << 16,          // PipeWire adds dither or noise
	BP_UNVERIFIED = 1 << 17,      // not a reason: what follows PHAzOR could not be checked
	BP_NO_SOURCE = 1 << 18,       // not a reason: lossy, rendered or DSD, so no stored PCM to match
	BP_SPEED = 1 << 19,           // playback speed, which resamples
	BP_PENDING = 1 << 20,         // not a reason: FFmpeg has not reported the source yet
};

#ifdef PIPE
	pthread_t pw_thread;
	pthread_mutex_t pipe_devices_mutex;
	struct pw_main_loop *loop;
	struct pw_context *context;
	struct pw_core *core;
	struct pw_registry *registry;
	struct spa_hook registry_listener;
	struct spa_hook core_listener;
	struct pw_stream *global_stream;
	volatile int enum_done = 0;  // 1 once the device list is in, -1 if PipeWire could not be reached
	int pipe_set_samplerate = 48000;
	// Layout the device negotiated for a DSD stream. `interleave` follows the
	// SPA convention: magnitude is how many bytes of one channel are grouped,
	// negative means those bytes are stored back to front. Defaults match
	// DSD_U32_BE, which is what most USB DACs advertise.
	volatile int pipe_dsd_streaming = 0;   // the connected stream is carrying DSD
	int pipe_dsd_interleave = 4;
	int pipe_dsd_lsb = 0;
	// What the live connection was *asked* to carry, and at what byte rate.
	// Negotiation is asynchronous, so pipe_dsd_streaming lags this; comparing
	// against the request rather than the result is what stops pump_decode
	// tearing the stream down again while the answer is still in flight.
	int pipe_dsd_requested = 0;
	int pipe_dsd_requested_rate = 0;
	int64_t pipe_dsd_wait_start_ms = 0;
	// Last rate we asked the device to re-clock to, so we request each rate at
	// most once and never spin in pump_decode when the device can't comply.
	int pipe_requested_rate = 0;
	// Set while we tear down the stream on purpose (rate switch) so the state
	// callback doesn't mistake our own disconnect for the stream being lost.
	volatile bool pipe_expecting_disconnect = false;
	#define MAX_DEVICES 64
	#define POD_BUFFER_SIZE 2048
	struct device_info {
		uint32_t id;
		char name[256];
		char description[256];
	};
	struct pipe_devices_struct {
		struct device_info devices[MAX_DEVICES];
		int device_count;
	};

	struct pipe_devices_struct pipe_devices = {0};

	// PipeWire will happily fixate a DSD format on our side of the graph even
	// when the sink cannot carry it — pw-cat behaves the same way — and the
	// stream then reports "streaming" while the ALSA device is never opened,
	// so playback is silent with no error anywhere. The only reliable check is
	// to ask the sink node what it supports before offering DSD at all.
	//
	// Kept out of struct device_info because that array is compacted on
	// removal, and spa_hook is an intrusive list node that cannot be moved.
	struct dsd_probe {
		uint32_t id;
		struct pw_proxy *proxy;
		struct spa_hook listener;
		int used;
		int dsd_capable;
		int pcm_channels;
		int pcm_map[PCM_MAX_CHANNELS];
		int announced;   // keeps the capability out of the log on every re-probe
		// For the bit-perfect check: what the sink does to what it is sent
		int hw_rate;     // rate and depth the device runs at, 0 until known
		int hw_bits;     // significant bits, so F32 counts as 24
		int soft_volume; // 1 unity, 0 scaled in software, -1 unknown
		int dither;      // 1 when audioconvert adds dither or noise
		int is_device;   // has a device.api, so it is not a virtual sink
		int bluetooth;
		char description[128];
	};
	struct dsd_probe dsd_probes[MAX_DEVICES] = {0};

	// Links and playback streams, to see where our stream goes and what else
	// is mixed into the same sink. Written on the PipeWire thread under
	// pipe_devices_mutex.
	#define MAX_LINKS 256
	struct pipe_link {
		uint32_t id;
		uint32_t out_node;
		uint32_t in_node;
		int used;
	};
	struct pipe_link pipe_links[MAX_LINKS] = {0};

	struct stream_probe {
		uint32_t id;
		struct pw_proxy *proxy;
		struct spa_hook listener;
		int used;
		int running;
	};
	struct stream_probe stream_probes[MAX_DEVICES] = {0};

	// Volume set on our own stream, such as a per-app slider: 1 unity, 0 not
	int pipe_stream_volume_unity = 1;

	// What get_bit_perfect() reports for the PipeWire side, refreshed on the
	// PipeWire thread whenever the graph around our stream changes
	struct pipe_route_status {
		int known;          // our stream is linked and its sink is probed
		int reasons;        // BP_SERVER_* bits
		int hw_rate;
		int hw_bits;
		char name[128];     // sink, or the node we are routed through
	};
	struct pipe_route_status pipe_route = {0};

	// node.name of the sink the session manager would pick for us, read from
	// the "default" metadata object. Needed because the device preference is
	// usually just "Default", which names no node.
	char pipe_default_sink[256] = "";

	// Watch the "default" metadata object so a device preference of "Default"
	// can be resolved to a concrete sink, which is what the DSD capability
	// check needs.
	static struct pw_proxy *pipe_metadata_proxy = NULL;
	static struct spa_hook pipe_metadata_listener;

	static int metadata_property_cb(void *data, uint32_t subject, const char *key,
			const char *type, const char *value) {
		if (key == NULL || value == NULL || !spa_streq(key, "default.audio.sink")) return 0;
		// The value is a small JSON object, {"name":"alsa_output...."}. Pulling
		// the one field out by hand avoids taking on a JSON dependency.
		const char *at = strstr(value, "\"name\"");
		if (at == NULL) return 0;
		at = strchr(at + 6, '"');
		if (at == NULL) return 0;
		at++;
		const char *end = strchr(at, '"');
		if (end == NULL) return 0;
		size_t len = (size_t) (end - at);
		if (len >= sizeof(pipe_default_sink)) len = sizeof(pipe_default_sink) - 1;
		pthread_mutex_lock(&pipe_devices_mutex);
		memcpy(pipe_default_sink, at, len);
		pipe_default_sink[len] = '\0';
		pthread_mutex_unlock(&pipe_devices_mutex);
		log_msg(LOG_INFO, "ph: Default sink is %s", pipe_default_sink);
		return 0;
	}

	static const struct pw_metadata_events metadata_events = {
		PW_VERSION_METADATA_EVENTS,
		.property = metadata_property_cb,
	};

	static void pipe_metadata_bind(uint32_t id) {
		if (pipe_metadata_proxy != NULL) return;
		pipe_metadata_proxy = pw_registry_bind(
			registry, id, PW_TYPE_INTERFACE_Metadata, PW_VERSION_METADATA, 0);
		if (pipe_metadata_proxy == NULL) return;
		spa_zero(pipe_metadata_listener);
		pw_metadata_add_listener((struct pw_metadata *) pipe_metadata_proxy,
			&pipe_metadata_listener, &metadata_events, NULL);
	}

	static int pcm_from_spa(uint32_t channel) {
		switch (channel) {
			case SPA_AUDIO_CHANNEL_FL: return PCM_FL;
			case SPA_AUDIO_CHANNEL_FR: return PCM_FR;
			case SPA_AUDIO_CHANNEL_FC: return PCM_FC;
			case SPA_AUDIO_CHANNEL_LFE: return PCM_LFE;
			case SPA_AUDIO_CHANNEL_RL: return PCM_RL;
			case SPA_AUDIO_CHANNEL_RR: return PCM_RR;
			case SPA_AUDIO_CHANNEL_SL: return PCM_SL;
			case SPA_AUDIO_CHANNEL_SR: return PCM_SR;
			case SPA_AUDIO_CHANNEL_RC: return PCM_RC;
			case SPA_AUDIO_CHANNEL_MONO: return PCM_MONO;
			default: return PCM_UNKNOWN;
		}
	}

	static uint32_t pcm_to_spa(int speaker) {
		static const uint32_t positions[PCM_SPEAKERS] = {
			SPA_AUDIO_CHANNEL_FL, SPA_AUDIO_CHANNEL_FR, SPA_AUDIO_CHANNEL_FC,
			SPA_AUDIO_CHANNEL_LFE, SPA_AUDIO_CHANNEL_RL, SPA_AUDIO_CHANNEL_RR,
			SPA_AUDIO_CHANNEL_SL, SPA_AUDIO_CHANNEL_SR, SPA_AUDIO_CHANNEL_RC,
		};
		return speaker == PCM_MONO ? SPA_AUDIO_CHANNEL_MONO : positions[speaker];
	}

	static void pipe_probe_pcm_layout(struct dsd_probe *probe, int channels, const int *map) {
		pthread_mutex_lock(&pipe_devices_mutex);
		probe->pcm_channels = pcm_valid_layout(channels, map) ? channels : 0;
		if (probe->pcm_channels > 0) memcpy(probe->pcm_map, map, channels * sizeof(int));
		pthread_mutex_unlock(&pipe_devices_mutex);
	}

	static void pipe_probe_pcm_properties(struct dsd_probe *probe, const struct spa_dict *props) {
		if (props == NULL) return;
		const char *positions = spa_dict_lookup(props, "audio.position");
		if (positions == NULL) return;
		static const char *names[] = {"FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR", "RC"};
		int map[PCM_MAX_CHANNELS], count = 0;
		while (*positions) {
			positions += strspn(positions, "[ ],\"\t\r\n");
			if (!*positions) break;
			size_t len = strcspn(positions, "[ ],\"\t\r\n");
			if (count == PCM_MAX_CHANNELS || len == 0) {
				pipe_probe_pcm_layout(probe, 0, NULL);
				return;
			}
			int speaker = PCM_UNKNOWN;
			if (len == 4 && strncmp(positions, "MONO", len) == 0) speaker = PCM_MONO;
			for (int c = 0; c < PCM_SPEAKERS; c++) {
				if (strlen(names[c]) == len && strncmp(positions, names[c], len) == 0) speaker = c;
			}
			map[count++] = speaker;
			positions += len;
		}
		pipe_probe_pcm_layout(probe, count, map);
	}

	static void pipe_refresh_route();

	// Bits a sample format carries exactly. F32 holds 24, so a 24 bit
	// source passes through it unchanged.
	static int spa_format_bits(uint32_t format) {
		switch (format) {
			case SPA_AUDIO_FORMAT_S8: case SPA_AUDIO_FORMAT_U8: case SPA_AUDIO_FORMAT_U8P:
				return 8;
			case SPA_AUDIO_FORMAT_S16_LE: case SPA_AUDIO_FORMAT_S16_BE: case SPA_AUDIO_FORMAT_S16P:
			case SPA_AUDIO_FORMAT_U16_LE: case SPA_AUDIO_FORMAT_U16_BE:
				return 16;
			case SPA_AUDIO_FORMAT_S24_LE: case SPA_AUDIO_FORMAT_S24_BE: case SPA_AUDIO_FORMAT_S24P:
			case SPA_AUDIO_FORMAT_S24_32_LE: case SPA_AUDIO_FORMAT_S24_32_BE: case SPA_AUDIO_FORMAT_S24_32P:
			case SPA_AUDIO_FORMAT_U24_LE: case SPA_AUDIO_FORMAT_U24_BE:
			case SPA_AUDIO_FORMAT_U24_32_LE: case SPA_AUDIO_FORMAT_U24_32_BE:
			case SPA_AUDIO_FORMAT_F32_LE: case SPA_AUDIO_FORMAT_F32_BE: case SPA_AUDIO_FORMAT_F32P:
				return 24;
			case SPA_AUDIO_FORMAT_S32_LE: case SPA_AUDIO_FORMAT_S32_BE: case SPA_AUDIO_FORMAT_S32P:
			case SPA_AUDIO_FORMAT_U32_LE: case SPA_AUDIO_FORMAT_U32_BE:
				return 32;
			case SPA_AUDIO_FORMAT_F64_LE: case SPA_AUDIO_FORMAT_F64_BE: case SPA_AUDIO_FORMAT_F64P:
				return 53;
			default:
				return 0;
		}
	}

	static int volumes_unity(const struct spa_pod *pod) {
		float volumes[SPA_AUDIO_MAX_CHANNELS];
		uint32_t n = spa_pod_copy_array(pod, SPA_TYPE_Float, volumes, SPA_AUDIO_MAX_CHANNELS);
		if (n == 0) return -1;
		for (uint32_t i = 0; i < n; i++) if (volumes[i] != 1.0f) return 0;
		return 1;
	}

	// softVolumes is the part of the sink volume audioconvert applies to the
	// samples; with a hardware mixer it stays at 1. A sink without it scales
	// by channelVolumes in software.
	static void pipe_probe_props(struct dsd_probe *probe, const struct spa_pod *param) {
		if (!spa_pod_is_object(param)) return;
		int soft = -1, channel = -1, dither = -1;
		const struct spa_pod_prop *prop;
		SPA_POD_OBJECT_FOREACH((const struct spa_pod_object *) param, prop) {
			if (prop->key == SPA_PROP_softVolumes) soft = volumes_unity(&prop->value);
			else if (prop->key == SPA_PROP_channelVolumes) channel = volumes_unity(&prop->value);
			else if (prop->key == SPA_PROP_params) {
				// Key and value pairs, among them audioconvert's dither settings
				struct spa_pod_parser parser;
				struct spa_pod_frame frame;
				spa_pod_parser_pod(&parser, &prop->value);
				if (spa_pod_parser_push_struct(&parser, &frame) < 0) continue;
				while (true) {
					const char *key;
					struct spa_pod *value;
					if (spa_pod_parser_get_string(&parser, &key) < 0) break;
					if (spa_pod_parser_get_pod(&parser, &value) < 0) break;
					if (spa_streq(key, "dither.method")) {
						const char *method;
						if (spa_pod_get_string(value, &method) == 0) {
							if (dither < 0) dither = 0;
							if (!spa_streq(method, "none")) dither = 1;
						}
					} else if (spa_streq(key, "dither.noise")) {
						int32_t noise;
						if (spa_pod_get_int(value, &noise) == 0) {
							if (dither < 0) dither = 0;
							if (noise > 0) dither = 1;
						}
					}
				}
			}
		}
		// A sink can report several Props objects; only take what each one has
		pthread_mutex_lock(&pipe_devices_mutex);
		if (soft >= 0) probe->soft_volume = soft;
		else if (channel >= 0) probe->soft_volume = channel;
		if (dither >= 0) probe->dither = dither;
		pthread_mutex_unlock(&pipe_devices_mutex);
		pipe_refresh_route();
	}

	// Read the configured PCM layout and advertised DSD capability.
	static void node_param_cb(void *data, int seq, uint32_t id, uint32_t index,
			uint32_t next, const struct spa_pod *param) {
		struct dsd_probe *probe = data;
		if (param == NULL) return;
		if (id == SPA_PARAM_Props) {
			pipe_probe_props(probe, param);
			return;
		}
		uint32_t media_type, media_subtype;
		if (spa_format_parse(param, &media_type, &media_subtype) < 0 || media_type != SPA_MEDIA_TYPE_audio) return;
		if (id == SPA_PARAM_Format && media_subtype == SPA_MEDIA_SUBTYPE_raw) {
			struct spa_audio_info_raw info = {0};
			if (spa_format_audio_raw_parse(param, &info) < 0) return;
			if (info.channels > PCM_MAX_CHANNELS) {
				pipe_probe_pcm_layout(probe, 0, NULL);
				return;
			}
			int map[PCM_MAX_CHANNELS];
			for (uint32_t c = 0; c < info.channels; c++) map[c] = pcm_from_spa(info.position[c]);
			pipe_probe_pcm_layout(probe, info.channels, map);
			pthread_mutex_lock(&pipe_devices_mutex);
			probe->hw_rate = (int) info.rate;
			probe->hw_bits = spa_format_bits(info.format);
			pthread_mutex_unlock(&pipe_devices_mutex);
			pipe_refresh_route();
			return;
		}
		if (id != SPA_PARAM_EnumFormat || media_subtype != SPA_MEDIA_SUBTYPE_dsd) return;
		// Read from the audio thread when a track loads, so take the lock the
		// rest of the device list uses
		pthread_mutex_lock(&pipe_devices_mutex);
		probe->dsd_capable = 1;
		int announce = !probe->announced;
		probe->announced = 1;
		uint32_t probe_id = probe->id;
		pthread_mutex_unlock(&pipe_devices_mutex);
		if (announce) log_msg(LOG_INFO, "ph: Sink %u supports direct DSD", probe_id);
	}

	// Node info arrives on bind and again whenever the node changes, which
	// includes the card profile being switched. Re-read the formats each time:
	// the same sink can gain or lose DSD when its profile changes.
	static void node_info_cb(void *data, const struct pw_node_info *info) {
		struct dsd_probe *probe = data;
		if (info == NULL) return;
		pipe_probe_pcm_properties(probe, info->props);
		if (info->params == NULL) return;
		for (uint32_t i = 0; i < info->n_params; i++) {
			if (info->params[i].id == SPA_PARAM_Format && (info->params[i].flags & SPA_PARAM_INFO_READ)) {
				pw_node_enum_params((struct pw_node *) probe->proxy, 0, SPA_PARAM_Format, 0, UINT32_MAX, NULL);
			}
			if (info->params[i].id == SPA_PARAM_Props && (info->params[i].flags & SPA_PARAM_INFO_READ)) {
				pw_node_enum_params((struct pw_node *) probe->proxy, 0, SPA_PARAM_Props, 0, UINT32_MAX, NULL);
			}
			if (info->params[i].id != SPA_PARAM_EnumFormat) continue;
			if (!(info->params[i].flags & SPA_PARAM_INFO_READ)) continue;
			pthread_mutex_lock(&pipe_devices_mutex);
			probe->dsd_capable = 0;
			pthread_mutex_unlock(&pipe_devices_mutex);
			pw_node_enum_params((struct pw_node *) probe->proxy, 0,
				SPA_PARAM_EnumFormat, 0, UINT32_MAX, NULL);
		}
	}

	static const struct pw_node_events node_events = {
		PW_VERSION_NODE_EVENTS,
		.info = node_info_cb,
		.param = node_param_cb,
	};

	static void dsd_probe_add(uint32_t id, const struct spa_dict *props) {
		int slot = -1;
		pthread_mutex_lock(&pipe_devices_mutex);
		for (int i = 0; i < MAX_DEVICES; i++) {
			if (dsd_probes[i].used && dsd_probes[i].id == id) {
				pthread_mutex_unlock(&pipe_devices_mutex);
				return;
			}
			if (slot < 0 && !dsd_probes[i].used) slot = i;
		}
		if (slot < 0) {
			pthread_mutex_unlock(&pipe_devices_mutex);
			return;
		}
		// Claim the slot before binding so a second call cannot take it too
		dsd_probes[slot].id = id;
		dsd_probes[slot].used = 1;
		dsd_probes[slot].dsd_capable = 0;
		dsd_probes[slot].announced = 0;
		dsd_probes[slot].soft_volume = -1;
		dsd_probes[slot].dither = -1;
		const char *api = spa_dict_lookup(props, "device.api");
		dsd_probes[slot].is_device = api != NULL;
		dsd_probes[slot].bluetooth = api != NULL && strncmp(api, "bluez", 5) == 0;
		const char *description = spa_dict_lookup(props, PW_KEY_NODE_DESCRIPTION);
		snprintf(dsd_probes[slot].description, sizeof(dsd_probes[slot].description), "%s", description ? description : "");
		pthread_mutex_unlock(&pipe_devices_mutex);

		struct pw_proxy *proxy = pw_registry_bind(
			registry, id, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, 0);
		if (proxy == NULL) {
			pthread_mutex_lock(&pipe_devices_mutex);
			spa_zero(dsd_probes[slot]);
			pthread_mutex_unlock(&pipe_devices_mutex);
			return;
		}
		dsd_probes[slot].proxy = proxy;
		spa_zero(dsd_probes[slot].listener);
		pw_node_add_listener((struct pw_node *) proxy,
			&dsd_probes[slot].listener, &node_events, &dsd_probes[slot]);
	}

	// PipeWire thread only, so the proxy teardown needs no lock; the lock is
	// just to keep the slot from being read while it is being cleared.
	static void dsd_probe_remove(uint32_t id) {
		for (int i = 0; i < MAX_DEVICES; i++) {
			if (!dsd_probes[i].used || dsd_probes[i].id != id) continue;
			spa_hook_remove(&dsd_probes[i].listener);
			if (dsd_probes[i].proxy) pw_proxy_destroy(dsd_probes[i].proxy);
			pthread_mutex_lock(&pipe_devices_mutex);
			spa_zero(dsd_probes[i]);
			pthread_mutex_unlock(&pipe_devices_mutex);
			return;
		}
	}

	// Whether the sink we would actually play to accepts a DSD stream. Unknown
	// sinks answer no: silence is a far worse outcome than decoding to PCM.
	static int pipe_target_supports_dsd() {
		int found = 0;
		pthread_mutex_lock(&pipe_devices_mutex);
		const char *want_name = NULL;
		if (strcmp(config_output_sink, "Default") == 0) {
			want_name = pipe_default_sink[0] ? pipe_default_sink : NULL;
		}
		for (size_t i = 0; i < pipe_devices.device_count; i++) {
			int match = want_name != NULL
				? strcmp(pipe_devices.devices[i].name, want_name) == 0
				: strcmp(pipe_devices.devices[i].description, config_output_sink) == 0;
			if (!match) continue;
			for (int j = 0; j < MAX_DEVICES; j++) {
				if (dsd_probes[j].used && dsd_probes[j].id == pipe_devices.devices[i].id) {
					found = dsd_probes[j].dsd_capable;
					break;
				}
			}
			break;
		}
		pthread_mutex_unlock(&pipe_devices_mutex);
		return found;
	}

	static void pipe_set_pcm_layout() {
		int channels = 2;
		int map[PCM_MAX_CHANNELS] = {PCM_FL, PCM_FR};
		pthread_mutex_lock(&pipe_devices_mutex);
		if (!config_force_stereo) {
			for (int i = 0; i < pipe_devices.device_count; i++) {
				struct device_info *dev = &pipe_devices.devices[i];
				bool match = strcmp(config_output_sink, "Default") == 0
					? strcmp(dev->name, pipe_default_sink) == 0
					: strcmp(dev->description, config_output_sink) == 0;
				if (!match) continue;
				for (int j = 0; j < MAX_DEVICES; j++) {
					struct dsd_probe *probe = &dsd_probes[j];
					if (probe->used && probe->id == dev->id && probe->pcm_channels > 0) {
						channels = probe->pcm_channels;
						memcpy(map, probe->pcm_map, channels * sizeof(int));
						break;
					}
				}
				break;
			}
		}
		pthread_mutex_unlock(&pipe_devices_mutex);
		buffer_lock();
		pcm_mixer_set_layout(&output_mixer, channels, map);
		buffer_unlock();
	}

	static void stream_info_cb(void *data, const struct pw_node_info *info) {
		struct stream_probe *probe = data;
		if (info == NULL || !(info->change_mask & PW_NODE_CHANGE_MASK_STATE)) return;
		pthread_mutex_lock(&pipe_devices_mutex);
		probe->running = info->state == PW_NODE_STATE_RUNNING;
		pthread_mutex_unlock(&pipe_devices_mutex);
		pipe_refresh_route();
	}

	static const struct pw_node_events stream_probe_events = {
		PW_VERSION_NODE_EVENTS,
		.info = stream_info_cb,
	};

	static void stream_probe_add(uint32_t id) {
		int slot = -1;
		pthread_mutex_lock(&pipe_devices_mutex);
		for (int i = 0; i < MAX_DEVICES; i++) {
			if (stream_probes[i].used && stream_probes[i].id == id) {
				pthread_mutex_unlock(&pipe_devices_mutex);
				return;
			}
			if (slot < 0 && !stream_probes[i].used) slot = i;
		}
		if (slot >= 0) {
			stream_probes[slot].id = id;
			stream_probes[slot].used = 1;
			stream_probes[slot].running = 0;
		}
		pthread_mutex_unlock(&pipe_devices_mutex);
		if (slot < 0) return;
		struct pw_proxy *proxy = pw_registry_bind(registry, id, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, 0);
		if (proxy == NULL) {
			pthread_mutex_lock(&pipe_devices_mutex);
			spa_zero(stream_probes[slot]);
			pthread_mutex_unlock(&pipe_devices_mutex);
			return;
		}
		stream_probes[slot].proxy = proxy;
		spa_zero(stream_probes[slot].listener);
		pw_node_add_listener((struct pw_node *) proxy, &stream_probes[slot].listener,
			&stream_probe_events, &stream_probes[slot]);
	}

	static bool stream_probe_remove(uint32_t id) {
		for (int i = 0; i < MAX_DEVICES; i++) {
			if (!stream_probes[i].used || stream_probes[i].id != id) continue;
			spa_hook_remove(&stream_probes[i].listener);
			if (stream_probes[i].proxy) pw_proxy_destroy(stream_probes[i].proxy);
			pthread_mutex_lock(&pipe_devices_mutex);
			spa_zero(stream_probes[i]);
			pthread_mutex_unlock(&pipe_devices_mutex);
			return true;
		}
		return false;
	}

	static void pipe_link_add(uint32_t id, const struct spa_dict *props) {
		const char *out = spa_dict_lookup(props, PW_KEY_LINK_OUTPUT_NODE);
		const char *in = spa_dict_lookup(props, PW_KEY_LINK_INPUT_NODE);
		if (out == NULL || in == NULL) return;
		pthread_mutex_lock(&pipe_devices_mutex);
		for (int i = 0; i < MAX_LINKS; i++) {
			if (pipe_links[i].used) continue;
			pipe_links[i].id = id;
			pipe_links[i].out_node = (uint32_t) strtoul(out, NULL, 10);
			pipe_links[i].in_node = (uint32_t) strtoul(in, NULL, 10);
			pipe_links[i].used = 1;
			break;
		}
		pthread_mutex_unlock(&pipe_devices_mutex);
		pipe_refresh_route();
	}

	static bool pipe_link_remove(uint32_t id) {
		bool found = false;
		pthread_mutex_lock(&pipe_devices_mutex);
		for (int i = 0; i < MAX_LINKS; i++) {
			if (pipe_links[i].used && pipe_links[i].id == id) {
				spa_zero(pipe_links[i]);
				found = true;
				break;
			}
		}
		pthread_mutex_unlock(&pipe_devices_mutex);
		return found;
	}

	// Follow our stream's links to the node it plays into and note what that
	// node does to it. PipeWire thread only.
	static void pipe_refresh_route() {
		uint32_t own = global_stream ? pw_stream_get_node_id(global_stream) : PW_ID_ANY;
		struct pipe_route_status route = {0};
		pthread_mutex_lock(&pipe_devices_mutex);
		uint32_t target = PW_ID_ANY;
		if (own != PW_ID_ANY) {
			for (int i = 0; i < MAX_LINKS; i++) {
				if (pipe_links[i].used && pipe_links[i].out_node == own) {
					target = pipe_links[i].in_node;
					break;
				}
			}
		}
		if (target != PW_ID_ANY) {
			route.known = 1;
			struct dsd_probe *sink = NULL;
			for (int i = 0; i < MAX_DEVICES; i++) {
				if (dsd_probes[i].used && dsd_probes[i].id == target) sink = &dsd_probes[i];
			}
			if (sink == NULL) {
				// A filter or loopback rather than a sink
				route.reasons |= BP_SERVER_ROUTE;
			} else {
				snprintf(route.name, sizeof(route.name), "%s", sink->description);
				if (!sink->is_device) route.reasons |= BP_SERVER_ROUTE;
				if (sink->bluetooth) route.reasons |= BP_BLUETOOTH;
				if (sink->soft_volume == 0) route.reasons |= BP_SERVER_VOLUME;
				if (sink->dither == 1) route.reasons |= BP_DITHER;
				route.hw_rate = sink->hw_rate;
				route.hw_bits = sink->hw_bits;
			}
			if (!pipe_stream_volume_unity) route.reasons |= BP_SERVER_VOLUME;
			// Another stream running into the same node is summed with ours
			for (int i = 0; i < MAX_LINKS && !(route.reasons & BP_SERVER_MIX); i++) {
				struct pipe_link *link = &pipe_links[i];
				if (!link->used || link->in_node != target || link->out_node == own) continue;
				for (int j = 0; j < MAX_DEVICES; j++) {
					if (stream_probes[j].used && stream_probes[j].id == link->out_node && stream_probes[j].running) {
						route.reasons |= BP_SERVER_MIX;
						break;
					}
				}
			}
		}
		pipe_route = route;
		pthread_mutex_unlock(&pipe_devices_mutex);
	}

	static void registry_event_remove_global(void *data, uint32_t id) {
		if (pipe_link_remove(id) || stream_probe_remove(id)) {
			pipe_refresh_route();
			return;
		}
		bool removed_active_sink = false;
		uint32_t stream_node_id = PW_ID_ANY;

		/* Determine the node ID currently used by the stream */
		if (global_stream) {
			stream_node_id = pw_stream_get_node_id(global_stream);
		}

		pthread_mutex_lock(&pipe_devices_mutex);
		for (size_t i = 0; i < pipe_devices.device_count; i++) {
			if (pipe_devices.devices[i].id == id) { // Assuming each device has a unique ID
				/* Check if THIS is the active sink */
				log_msg(LOG_INFO, "Removed device with ID: %u (%s)", id, pipe_devices.devices[i].description);
				if (id == stream_node_id) {
					log_msg(LOG_WARNING, "Active sink removed!");
					removed_active_sink = true;
				}
				// Shift remaining devices to fill the gap
				for (size_t j = i; j < pipe_devices.device_count - 1; j++) {
					pipe_devices.devices[j] = pipe_devices.devices[j + 1];
				}
				pipe_devices.device_count--;
				break;
			}
		}
		pthread_mutex_unlock(&pipe_devices_mutex);
		dsd_probe_remove(id);
		pipe_refresh_route();

		/* IMPORTANT: handle stream loss OUTSIDE the mutex */
		if (removed_active_sink && global_stream) {
			log_msg(LOG_ERROR, "Active sink removed — disconnecting PipeWire stream");

			pw_stream_disconnect(global_stream);

			/* Mark output as dead so start_out() will reconnect */
			pulse_connected = false;
		}
	}

	static void registry_event_global(
		void *data, uint32_t id,
		uint32_t permissions, const char *type, uint32_t version,
		const struct spa_dict *props)
	{

		if (props == NULL || type == NULL) return;

		// The "default" metadata object names the sink the session manager
		// routes us to, which is what a device preference of "Default"
		// resolves to. It is not a Node, so it has to be picked off before the
		// Node filter below.
		if (spa_streq(type, PW_TYPE_INTERFACE_Metadata)) {
			const char *mname = spa_dict_lookup(props, PW_KEY_METADATA_NAME);
			if (mname != NULL && spa_streq(mname, "default")) pipe_metadata_bind(id);
			return;
		}

		if (spa_streq(type, PW_TYPE_INTERFACE_Link)) {
			pipe_link_add(id, props);
			return;
		}

		if (!spa_streq(type, PW_TYPE_INTERFACE_Node)) return;

		//log_msg(LOG_INFO, "object: id:%u type:%s/%d", id, type, version);
		const char *media_class;

		media_class = spa_dict_lookup(props, PW_KEY_MEDIA_CLASS);
		if (media_class == NULL)
			return;

		if (spa_streq(media_class, "Stream/Output/Audio")) {
			stream_probe_add(id);
			return;
		}

		if (spa_streq(media_class, "Audio/Sink")) {

			pthread_mutex_lock(&pipe_devices_mutex);
			if (pipe_devices.device_count >= MAX_DEVICES) {
				log_msg(LOG_ERROR, "Error: Max devices");
				pthread_mutex_unlock(&pipe_devices_mutex);
				return;
			}
			const char *name = spa_dict_lookup(props, PW_KEY_NODE_NAME);
			const char *description = spa_dict_lookup(props, PW_KEY_NODE_DESCRIPTION);
			if (!name || !description) {
				log_msg(LOG_ERROR, "Error: Missing name or description for device");
				pthread_mutex_unlock(&pipe_devices_mutex);
				return;
			}

			// Check if already added
			for (size_t i = 0; i < pipe_devices.device_count; i++) {
				if (pipe_devices.devices[i].id == id) {
					pthread_mutex_unlock(&pipe_devices_mutex);
					return;
					}
				}
			pipe_devices.devices[pipe_devices.device_count].id = id;
			snprintf(pipe_devices.devices[pipe_devices.device_count].name, sizeof(pipe_devices.devices[pipe_devices.device_count].name), "%s", name);
			snprintf(pipe_devices.devices[pipe_devices.device_count].description, sizeof(pipe_devices.devices[pipe_devices.device_count].description), "%s", description);
			pipe_devices.device_count++;
			log_msg(LOG_INFO, "Found audio sink: %s (%s)", name, description);
			pthread_mutex_unlock(&pipe_devices_mutex);
			// Ask this sink whether it can carry DSD
			dsd_probe_add(id, props);

		}
	}

	static const struct pw_registry_events registry_events = {
		PW_VERSION_REGISTRY_EVENTS,
		.global = registry_event_global,
		.global_remove = registry_event_remove_global,
	};

	static void on_core_done(void *userdata, uint32_t id, int seq) {
		if (id == PW_ID_CORE) {
			enum_done = 1;
		}
	}

	static void on_core_error(void *data, uint32_t id, int seq, int res, const char *message) {
		// A request on a node that was removed while it was in flight, such as
		// a format query on a sink that just went away. Its probe is already
		// released by registry_event_remove_global.
		int level = res == -ENOENT ? LOG_DEBUG : LOG_ERROR;
		log_msg(level,
			"PipeWire core error: id=%u res=%d (%s) msg=%s",
			id, res, spa_strerror(res), message ? message : "(null)");

		// Other core errors, such as a call on a removed object, leave the stream running
		if (res == -EPIPE || res == -ECONNRESET) {
			// Mark disconnected so the app can attempt reconnect
			pulse_connected = false;
			pw_need_restart = true;
			if (loop) pw_main_loop_quit(loop);
		}
	}

	static const struct pw_core_events core_events = {
		PW_VERSION_CORE_EVENTS,
		.done = on_core_done,
		.error = on_core_error,
	};
#endif

float pcm_buffer[PCM_SPEAKERS][BUFF_SIZE];
uint16_t pcm_mask[BUFF_SIZE];
// Bitrate in kbps of the stream each frame was decoded from (0 when unknown).
// It rides the ring so the value reported is the one being heard.
uint32_t pcm_kbps[BUFF_SIZE];
int decode_kbps = 0;
int playing_kbps = 0;
#define bfl pcm_buffer[PCM_FL]
#define bfr pcm_buffer[PCM_FR]

int low = 0;
int high = 0;
int high_mark = BUFF_SIZE - BUFF_SAFE;
int watermark = BUFF_SIZE - BUFF_SAFE;

int get_buff_fill() {
	if (low <= high) return high - low;
	return (watermark - low) + high;
}

void buff_cycle() {
	if (high > high_mark) {
		watermark = high;
		high = 0;
	}
	if (low >= watermark) low = 0;
}

void buff_reset() {
	low = 0;
	high = 0;
	watermark = high_mark;
	// Anything still pending now lands on the first frame of the empty ring
	reset_set_byte = 0;
	rg_byte = 0;
	if (speed_src != NULL) src_reset(speed_src);
	speed_engaged = false;
	speed_tail = false;
	speed_eof = false;
	tempo_engaged = false;
}

// Fill of whichever buffer is actually feeding the device. Direct DSD has its
// own ring and never puts anything in the float buffers, so the plain
// get_buff_fill() reads as permanently empty on that path.
int pending_output_fill();

// Defined further down with the rest of the exported API, but the direct DSD
// fallback needs it to carry the playback position over to the PCM decoder.
EXPORT int get_position_ms();

// Cross-compatibility -------------------------------------------

#ifdef WIN64
	static wchar_t *loaded_target_wpath = NULL;
	#include <wchar.h>
	static wchar_t *utf8_to_wide_path(const char *utf8) {
		if (!utf8) return NULL;

		// 1) UTF-8 -> wide
		int wlen = MultiByteToWideChar(CP_UTF8, 0, utf8, -1, NULL, 0);
		if (wlen <= 0) return NULL;

		wchar_t *wtmp = (wchar_t*)malloc(sizeof(wchar_t) * (size_t)wlen);
		if (!wtmp) return NULL;

		if (!MultiByteToWideChar(CP_UTF8, 0, utf8, -1, wtmp, wlen)) {
			free(wtmp);
			return NULL;
		}

		// 2) Make absolute (required for \\?\)
		DWORD abs_len = GetFullPathNameW(wtmp, 0, NULL, NULL);
		if (abs_len == 0) {
			free(wtmp);
			return NULL;
		}

		wchar_t *abs_path = (wchar_t*)malloc(sizeof(wchar_t) * (size_t)abs_len);
		if (!abs_path) {
			free(wtmp);
			return NULL;
		}

		DWORD abs_len2 = GetFullPathNameW(wtmp, abs_len, abs_path, NULL);
		free(wtmp);
		if (abs_len2 == 0 || abs_len2 >= abs_len) {
			free(abs_path);
			return NULL;
		}

		// Already prefixed?
		if (wcsncmp(abs_path, L"\\\\?\\", 4) == 0) {
			return abs_path;
		}

		// 3) Add long-path prefix only if needed
		size_t abs_chars = wcslen(abs_path);
		if (abs_chars < MAX_PATH) {
			return abs_path;
		}

		// UNC path: \\server\share\...
		if (wcsncmp(abs_path, L"\\\\", 2) == 0) {
			// Build: \\?\UNC\ + (abs_path without leading \\)
			const wchar_t *tail = abs_path + 2;
			size_t tail_len = wcslen(tail);
			wchar_t *out = (wchar_t*)malloc(sizeof(wchar_t) * (tail_len + 8 + 1)); // "\\?\UNC\" = 8 chars
			if (!out) {
				free(abs_path);
				return NULL;
			}
			wcscpy(out, L"\\\\?\\UNC\\");
			wcscat(out, tail);
			free(abs_path);
			return out;
		}

		// Drive path: C:\...
		wchar_t *out = (wchar_t*)malloc(sizeof(wchar_t) * (abs_chars + 4 + 1));
		if (!out) {
			free(abs_path);
			return NULL;
		}
		wcscpy(out, L"\\\\?\\");
		wcscat(out, abs_path);
		free(abs_path);
		return out;
	}
#endif

FILE *uni_fopen(char *ff) {
	#ifdef WIN64
		wchar_t *wpath = utf8_to_wide_path(ff);
		if (!wpath) return NULL;

		FILE *f = _wfopen(wpath, L"rb");
		free(wpath);
		return f;
	#else
		return fopen(ff, "rb");
	#endif
}

#ifdef WIN64
static int uni_stat(const char *path, struct stat *st) {
	if (!loaded_target_wpath) return -1;

	struct _stat64 wst;
	int r = _wstat64(loaded_target_wpath, &wst);

	if (r != 0) return r;

	st->st_size  = (off_t)wst.st_size;
	st->st_mtime = wst.st_mtime;
	st->st_atime = wst.st_atime;
	st->st_ctime = wst.st_ctime;
	st->st_mode  = wst.st_mode;

	return 0;
}
#else
	#define uni_stat stat
#endif


// Byte stream ----------------------------------------------------
// A single in-memory window over the file being played. Data is produced
// either by a local file reader thread or by the Python network feeder
// (net_* exports), and consumed by the decoders through small fread-like
// callbacks. Seeking outside the buffered window redirects the producer,
// which for network sources becomes an HTTP range request.

#define BS_CHUNK 262144                  // local file read chunk
#define BS_DECODE_AHEAD 262144           // bytes buffered ahead before restarting a network decode after an underrun
#define BS_START_SECONDS 2               // audio buffered ahead before starting a network decode, after an open or seek
#define BS_START_MIN 49152               // the least that counts as that, so a header and a few frames are there
#define BS_DECODE_CONTINUE 32768         // bytes ahead needed to keep decoding once started
#define BS_FORWARD_GAP (1024 * 1024)     // forward seeks within this of the tail wait rather than restart
#define BS_FORWARD_GAP_MIN 65536         // on the network: at least this
#define BS_FORWARD_GAP_UNKNOWN 262144    // on the network before the download rate is known
#define BS_STALL_TIMEOUT_MS 30000        // give up if no data arrives for this long
#define BS_GROW_AHEAD 65536              // bytes ahead before (re)starting decode of a file still being written
#define BS_GROW_POLL_MS 200              // how often such a file is checked for growth

typedef struct {
	unsigned char *buf;
	int64_t capacity;
	int64_t win_start;      // absolute file offset of the first byte in the window
	int64_t head;           // physical index in buf of win_start
	int64_t filled;         // valid bytes in the window
	int64_t read_pos;       // absolute file offset of the reader
	int64_t file_size;      // total size, -1 if unknown
	int64_t want_offset;    // producer restart offset
	bool want_restart;      // producer must restart at want_offset
	bool eof;               // producer has delivered up to the end of the file
	bool error;             // producer failed fatally
	bool active;
	bool net;               // true: fed by Python network feeder, false: local thread
	bool growing;           // local file still being written: its end is not the end of the stream
	bool abort;             // cancel all waits and shut the stream down
	bool seek_ok;           // producer can supply arbitrary offsets (HTTP range support)
	bool fresh;             // just opened, or restarted for a seek, and not decoding yet
	int64_t rate;           // network download rate in bytes per second, 0 until measured
	int64_t audio_rate;     // the track's own bytes per second of audio, 0 if not known
	int generation;
	FILE *file;             // local source
	bool thread_running;
	pthread_t thread;
	pthread_mutex_t mut;
	pthread_cond_t cond;
} byte_stream;

static byte_stream bs = {
	.file_size = -1,
	.mut = PTHREAD_MUTEX_INITIALIZER,
	.cond = PTHREAD_COND_INITIALIZER,
};

static char bs_net_url[4096];
static char bs_net_url_out[4096];
static unsigned char bs_local_chunk[BS_CHUNK];

static int64_t bs_keep_behind() {
	// Bytes kept behind the read position so small backward seeks stay in memory
	int64_t k = bs.capacity / 8;
	if (k > 1024 * 1024) k = 1024 * 1024;
	return k;
}

static void bs_window_reset_locked(int64_t offset) {
	bs.win_start = offset;
	bs.head = 0;
	bs.filled = 0;
	bs.eof = false;
}

static void bs_discard_front_locked(int64_t n) {
	if (n > bs.filled) n = bs.filled;
	bs.head = (bs.head + n) % bs.capacity;
	bs.win_start += n;
	bs.filled -= n;
}

static int64_t bs_make_space_locked() {
	// Free space the producer may append into, sliding the window forward
	// over data the reader has already consumed when full
	int64_t free_space = bs.capacity - bs.filled;
	if (free_space > 0) return free_space;
	int64_t discard = (bs.read_pos - bs_keep_behind()) - bs.win_start;
	// Wait until a good amount can go, so a full buffer refills in steps
	// rather than a small read at a time
	if (discard >= bs_keep_behind()) {
		bs_discard_front_locked(discard);
		free_space = bs.capacity - bs.filled;
	}
	return free_space;
}

static void bs_append_locked(const unsigned char *data, int64_t n) {
	int64_t tail = (bs.head + bs.filled) % bs.capacity;
	int64_t first = bs.capacity - tail;
	if (first > n) first = n;
	memcpy(bs.buf + tail, data, (size_t) first);
	if (n > first) memcpy(bs.buf, data + first, (size_t) (n - first));
	bs.filled += n;
}

static void bs_copy_out_locked(unsigned char *dst, int64_t offset, int64_t n) {
	int64_t pos = (bs.head + (offset - bs.win_start)) % bs.capacity;
	int64_t first = bs.capacity - pos;
	if (first > n) first = n;
	memcpy(dst, bs.buf + pos, (size_t) first);
	if (n > first) memcpy(dst + first, bs.buf, (size_t) (n - first));
}

static void bs_request_restart_locked(int64_t offset) {
	bs.want_restart = true;
	bs.want_offset = offset;
	bs.eof = false;
	bs.fresh = true;
	pthread_cond_broadcast(&bs.cond);
}

// How far past the buffered data a forward seek waits for the download to
// arrive rather than asking for the new position. Waiting is quick on a fast
// connection and slow on a slow one, so on the network this is about a
// second's worth of the measured download rate.
static int64_t bs_forward_gap() {
	if (!bs.net) return BS_FORWARD_GAP;
	if (bs.rate <= 0) return BS_FORWARD_GAP_UNKNOWN;
	int64_t gap = bs.rate;
	if (gap < BS_FORWARD_GAP_MIN) gap = BS_FORWARD_GAP_MIN;
	if (gap > BS_FORWARD_GAP) gap = BS_FORWARD_GAP;
	return gap;
}

// Whether reading at offset would need the producer to start again there
static bool bs_needs_restart_locked(int64_t offset) {
	int64_t end = bs.win_start + bs.filled;
	return offset < bs.win_start || offset > end + bs_forward_gap();
}

// Monotonic milliseconds, for timing out waits that have no other end
static inline int64_t now_ms() {
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (int64_t) ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void bs_wait_locked(int ms) {
	struct timespec ts;
	// clock_gettime + CLOCK_REALTIME is provided by winpthreads on MinGW
	// (already linked for pthreads), so this is portable across platforms.
	// timespec_get() is avoided as it is missing on the MSVCRT runtime.
	clock_gettime(CLOCK_REALTIME, &ts);
	ts.tv_sec += ms / 1000;
	ts.tv_nsec += (long) (ms % 1000) * 1000000L;
	if (ts.tv_nsec >= 1000000000L) {
		ts.tv_sec += 1;
		ts.tv_nsec -= 1000000000L;
	}
	pthread_cond_timedwait(&bs.cond, &bs.mut, &ts);
}

static void *bs_local_thread(void *arg) {
	pthread_mutex_lock(&bs.mut);
	while (bs.active && !bs.abort) {
		if (bs.want_restart) {
			int64_t target = bs.want_offset;
			bs_window_reset_locked(target);
			bs.want_restart = false;
			fseek(bs.file, (long) target, SEEK_SET);
			clearerr(bs.file);
		}
		if (bs.eof) {
			// At end of file; poll for growth, the file may be a cache
			// file that is still downloading
			bs_wait_locked(bs.growing ? BS_GROW_POLL_MS : 1000);
			if (!bs.active || bs.abort || bs.want_restart) continue;
			struct stat fst;
			if (bs.file != NULL && fstat(fileno(bs.file), &fst) == 0
					&& (int64_t) fst.st_size > bs.file_size) {
				bs.file_size = (int64_t) fst.st_size;
				bs.eof = false;
				clearerr(bs.file);
				pthread_cond_broadcast(&bs.cond);
			}
			continue;
		}
		int64_t free_space = bs_make_space_locked();
		if (free_space <= 0) {
			pthread_cond_wait(&bs.cond, &bs.mut);
			continue;
		}
		int64_t off = bs.win_start + bs.filled;
		int64_t n = free_space < BS_CHUNK ? free_space : BS_CHUNK;
		pthread_mutex_unlock(&bs.mut);

		size_t got = fread(bs_local_chunk, 1, (size_t) n, bs.file);

		pthread_mutex_lock(&bs.mut);
		if (!bs.active || bs.abort) break;
		if (bs.want_restart || bs.win_start + bs.filled != off) {
			// A restart raced with the read, drop this chunk
			clearerr(bs.file);
			continue;
		}
		if (got > 0) {
			bs_append_locked(bs_local_chunk, (int64_t) got);
			if (bs.file_size >= 0 && bs.win_start + bs.filled >= bs.file_size) bs.eof = true;
			pthread_cond_broadcast(&bs.cond);
		} else {
			bs.eof = true;
			clearerr(bs.file);
			pthread_cond_broadcast(&bs.cond);
		}
	}
	pthread_cond_broadcast(&bs.cond);
	pthread_mutex_unlock(&bs.mut);
	return arg;
}

static int bs_ensure_buffer() {
	int64_t want = (int64_t) config_stream_buffer_mb * 1024 * 1024;
	if (want < 4 * 1024 * 1024) want = 4 * 1024 * 1024;
	if (bs.buf != NULL && bs.capacity == want) return 0;
	free(bs.buf);
	bs.buf = malloc((size_t) want);
	if (bs.buf == NULL) {
		bs.capacity = 0;
		log_msg(LOG_ERROR, "pa: Failed to allocate stream buffer (%d MB)", config_stream_buffer_mb);
		return 1;
	}
	bs.capacity = want;
	return 0;
}

// Cancel any blocking stream waits. Safe to call from any thread.
static void bs_cancel() {
	pthread_mutex_lock(&bs.mut);
	if (bs.active) {
		bs.abort = true;
		pthread_cond_broadcast(&bs.cond);
	}
	pthread_mutex_unlock(&bs.mut);
}

// Close the stream and join the local producer. Main loop thread only.
static void bs_close() {
	pthread_mutex_lock(&bs.mut);
	bool was_active = bs.active || bs.thread_running;
	bs.active = false;
	bs.abort = true;
	pthread_cond_broadcast(&bs.cond);
	bool join = bs.thread_running;
	bs.thread_running = false;
	pthread_mutex_unlock(&bs.mut);
	if (!was_active) return;
	if (join) pthread_join(bs.thread, NULL);
	pthread_mutex_lock(&bs.mut);
	if (bs.file != NULL) {
		fclose(bs.file);
		bs.file = NULL;
	}
	pthread_mutex_unlock(&bs.mut);
}

static void bs_reset_state_locked() {
	bs.read_pos = 0;
	bs.win_start = 0;
	bs.head = 0;
	bs.filled = 0;
	bs.eof = false;
	bs.error = false;
	bs.abort = false;
	bs.want_restart = false;
	bs.want_offset = 0;
	bs.seek_ok = true;
	bs.growing = false;
	bs.fresh = true;
	bs.rate = 0;
	bs.generation++;
}

static int bs_open_local(char *path, bool growing) {
	bs_close();
	if (bs_ensure_buffer() != 0) return 1;
	FILE *f = uni_fopen(path);
	if (f == NULL) {
		log_msg(LOG_ERROR, "pa: Error opening file: '%s' (%s)", path, strerror(errno));
		return 1;
	}
	int64_t size = -1;
	struct stat fst;
	if (fstat(fileno(f), &fst) == 0) size = (int64_t) fst.st_size;
	pthread_mutex_lock(&bs.mut);
	bs.file = f;
	bs.net = false;
	bs.file_size = size;
	bs_reset_state_locked();
	bs.growing = growing;
	bs.active = true;
	pthread_mutex_unlock(&bs.mut);
	if (pthread_create(&bs.thread, NULL, bs_local_thread, NULL) != 0) {
		log_msg(LOG_ERROR, "pa: Failed to create stream reader thread");
		pthread_mutex_lock(&bs.mut);
		bs.active = false;
		bs.file = NULL;
		pthread_mutex_unlock(&bs.mut);
		fclose(f);
		return 1;
	}
	bs.thread_running = true;
	return 0;
}

static int bs_open_net(char *url, int kbps) {
	bs_close();
	if (bs_ensure_buffer() != 0) return 1;
	pthread_mutex_lock(&bs.mut);
	snprintf(bs_net_url, sizeof(bs_net_url), "%s", url);
	bs.file = NULL;
	bs.net = true;
	bs.file_size = -1;
	bs_reset_state_locked();
	bs.audio_rate = kbps > 0 ? (int64_t) kbps * 125 : 0;
	bs.active = true;
	pthread_mutex_unlock(&bs.mut);
	return 0;
}

// Blocking read at the current read position. Returns bytes read,
// 0 on end of stream, -1 on abort/error.
static int bs_read(void *dst, int n) {
	if (n <= 0) return 0;
	int64_t got = -1;
	int waited_ms = 0;
	pthread_mutex_lock(&bs.mut);
	while (true) {
		if (!bs.active || bs.abort) {
			got = -1;
			break;
		}
		// The size of a file still being written is only how far it has got
		if (!bs.growing && bs.file_size >= 0 && bs.read_pos >= bs.file_size) {
			got = 0;
			break;
		}
		int64_t end = bs.win_start + bs.filled;
		if (bs.read_pos >= bs.win_start && bs.read_pos < end) {
			int64_t avail = end - bs.read_pos;
			got = avail < n ? avail : n;
			bs_copy_out_locked(dst, bs.read_pos, got);
			bs.read_pos += got;
			pthread_cond_broadcast(&bs.cond);
			break;
		}
		// The producer gave up. What it had already delivered is still served
		// above, so a lost connection plays out what was buffered.
		if (bs.error) {
			got = -1;
			break;
		}
		if (!bs.growing && bs.eof && !bs.want_restart && bs.read_pos >= end) {
			got = 0;
			break;
		}
		// Out of window, redirect the producer
		if (bs_needs_restart_locked(bs.read_pos)
				&& (!bs.want_restart || bs.want_offset != bs.read_pos)) {
			bs_request_restart_locked(bs.read_pos);
		}
		bs_wait_locked(100);
		waited_ms += 100;
		if (waited_ms >= BS_STALL_TIMEOUT_MS) {
			log_msg(LOG_ERROR, "pa: Stream stalled, giving up");
			bs.error = true;
			got = -1;
			break;
		}
	}
	pthread_mutex_unlock(&bs.mut);
	return (int) got;
}

static int bs_read_exact(void *dst, int n) {
	int total = 0;
	while (total < n) {
		int r = bs_read((unsigned char *) dst + total, n - total);
		if (r <= 0) return total;
		total += r;
	}
	return total;
}

static int bs_seek_abs(int64_t offset) {
	if (offset < 0) return -1;
	pthread_mutex_lock(&bs.mut);
	if (!bs.active) {
		pthread_mutex_unlock(&bs.mut);
		return -1;
	}
	bs.read_pos = offset;
	int64_t end = bs.win_start + bs.filled;
	if (bs_needs_restart_locked(offset) || (bs.eof && offset > end)) {
		// No data needed when seeking to/past a known end of file
		if (!(bs.file_size >= 0 && offset >= bs.file_size)) {
			bs_request_restart_locked(offset);
		}
	}
	pthread_cond_broadcast(&bs.cond);
	pthread_mutex_unlock(&bs.mut);
	return 0;
}

static int64_t bs_tell() {
	return bs.read_pos;
}

static int64_t bs_length() {
	return bs.file_size;
}

static bool bs_seekable() {
	return bs.active && bs.file_size >= 0 && bs.seek_ok;
}

static bool bs_at_eof() {
	pthread_mutex_lock(&bs.mut);
	bool r = (bs.file_size >= 0 && bs.read_pos >= bs.file_size)
		|| (bs.eof && !bs.want_restart && bs.read_pos >= bs.win_start + bs.filled);
	if (bs.growing) r = false;
	pthread_mutex_unlock(&bs.mut);
	return r;
}

// Whether the stream is a local file that is still being written
static bool bs_growing() {
	pthread_mutex_lock(&bs.mut);
	bool r = bs.active && !bs.net && bs.growing;
	pthread_mutex_unlock(&bs.mut);
	return r;
}

// Whether a decode of a network stream, or of a file still being written,
// can proceed without risking a long block in the decoder read callbacks.
// Keeps the main loop responsive to commands while the data arrives. Uses
// hysteresis: after an open, seek or underrun a larger amount must
// accumulate before decoding (re)starts, then decoding continues as long as
// a small headroom remains.
static int64_t bs_decode_need = BS_DECODE_AHEAD;

static bool bs_decode_ready() {
	if (!bs.active || (!bs.net && !bs.growing)) return true;
	pthread_mutex_lock(&bs.mut);
	bool ready = bs.abort || bs.error;
	int64_t end = bs.win_start + bs.filled;
	int64_t avail = 0;
	if (bs.read_pos >= bs.win_start && bs.read_pos < end) avail = end - bs.read_pos;
	// The end of a file still being written is only where the writer has got to
	bool at_end = bs.eof && !bs.growing;
	int64_t ahead = bs.net ? BS_DECODE_AHEAD : BS_GROW_AHEAD;
	// After an open or a seek a couple of seconds of audio is enough to start on,
	// which on a slow link is far quicker than a fixed amount. An underrun during
	// playback waits for the full amount, so a link slower than the track
	// stalls less often.
	if (bs.net && bs.fresh && bs.audio_rate > 0) {
		int64_t start_need = bs.audio_rate * BS_START_SECONDS;
		if (start_need < BS_START_MIN) start_need = BS_START_MIN;
		if (start_need < ahead) ahead = start_need;
	}
	// Out of data to decode. Once the output has run dry too, wait for a good
	// amount, so a link slower than the track stalls now and then rather than
	// stuttering. While the output still has audio queued, decode whatever
	// arrives to keep it topped up.
	if (avail < BS_DECODE_CONTINUE && !at_end) bs_decode_need = (buffering || bs.fresh) ? ahead : BS_DECODE_CONTINUE;
	// Left over from a stream of the other kind
	if (bs_decode_need > ahead) bs_decode_need = ahead;
	if (avail >= bs_decode_need) ready = true;
	if (!bs.growing) {
		if (bs.eof && !bs.want_restart && bs.read_pos >= bs.win_start) ready = true;
		if (bs.file_size >= 0 && bs.read_pos >= bs.file_size) ready = true;
	}
	if (ready) {
		bs_decode_need = BS_DECODE_CONTINUE;
		bs.fresh = false;
	}
	pthread_mutex_unlock(&bs.mut);
	return ready;
}

// Read the entire stream into memory (for module/GME formats)
static unsigned char *bs_read_all(int64_t *out_size) {
	int64_t cap = bs.file_size >= 0 ? bs.file_size : 1024 * 1024;
	if (cap <= 0) cap = 1024 * 1024;
	if (cap > 512 * 1024 * 1024) return NULL;
	unsigned char *data = malloc((size_t) cap);
	if (data == NULL) return NULL;
	int64_t size = 0;
	while (true) {
		if (size == cap) {
			if (cap >= 512 * 1024 * 1024) {
				free(data);
				return NULL;
			}
			cap *= 2;
			unsigned char *n = realloc(data, (size_t) cap);
			if (n == NULL) {
				free(data);
				return NULL;
			}
			data = n;
		}
		int64_t want = cap - size;
		if (want > BS_CHUNK) want = BS_CHUNK;
		int r = bs_read(data + size, (int) want);
		if (r < 0) {
			free(data);
			return NULL;
		}
		if (r == 0) break;
		size += r;
	}
	*out_size = size;
	return data;
}

// Decoder I/O callbacks over the byte stream ---------------------

static int64_t bs_whence_target(int64_t offset, int whence) {
	switch (whence) {
		case SEEK_SET: return offset;
		case SEEK_CUR: return bs.read_pos + offset;
		case SEEK_END:
			if (bs.file_size < 0) return -1;
			return bs.file_size + offset;
	}
	return -1;
}

// opusfile
static int bs_op_read(void *stream, unsigned char *ptr, int nbytes) {
	int r = bs_read(ptr, nbytes);
	return r < 0 ? -1 : r;
}

static int bs_op_seek(void *stream, opus_int64 offset, int whence) {
	int64_t target = bs_whence_target((int64_t) offset, whence);
	if (target < 0) return -1;
	return bs_seek_abs(target) == 0 ? 0 : -1;
}

static opus_int64 bs_op_tell(void *stream) {
	return (opus_int64) bs_tell();
}

static const OpusFileCallbacks bs_op_callbacks = {
	.read = bs_op_read,
	.seek = bs_op_seek,
	.tell = bs_op_tell,
	.close = NULL,
};

static const OpusFileCallbacks bs_op_callbacks_unseekable = {
	.read = bs_op_read,
	.seek = NULL,
	.tell = NULL,
	.close = NULL,
};

// vorbisfile
static size_t bs_ov_read(void *ptr, size_t size, size_t nmemb, void *datasource) {
	if (size == 0) return 0;
	int64_t want = (int64_t) size * (int64_t) nmemb;
	if (want > INT_MAX) want = INT_MAX;
	int r = bs_read(ptr, (int) want);
	if (r <= 0) return 0;
	return (size_t) r / size;
}

static int bs_ov_seek(void *datasource, ogg_int64_t offset, int whence) {
	if (!bs_seekable()) return -1;
	int64_t target = bs_whence_target((int64_t) offset, whence);
	if (target < 0) return -1;
	return bs_seek_abs(target) == 0 ? 0 : -1;
}

static long bs_ov_tell(void *datasource) {
	return (long) bs_tell();
}

static const ov_callbacks bs_ov_cb = {
	.read_func = bs_ov_read,
	.seek_func = bs_ov_seek,
	.close_func = NULL,
	.tell_func = bs_ov_tell,
};

static const ov_callbacks bs_ov_cb_unseekable = {
	.read_func = bs_ov_read,
	.seek_func = NULL,
	.close_func = NULL,
	.tell_func = NULL,
};

// FLAC
static FLAC__StreamDecoderReadStatus bs_flac_read(
		const FLAC__StreamDecoder *decoder, FLAC__byte buffer[], size_t *bytes, void *client_data) {
	if (*bytes == 0) return FLAC__STREAM_DECODER_READ_STATUS_ABORT;
	int64_t want = (int64_t) *bytes;
	if (want > INT_MAX) want = INT_MAX;
	int r = bs_read(buffer, (int) want);
	if (r < 0) {
		*bytes = 0;
		return FLAC__STREAM_DECODER_READ_STATUS_ABORT;
	}
	*bytes = (size_t) r;
	if (r == 0) return FLAC__STREAM_DECODER_READ_STATUS_END_OF_STREAM;
	return FLAC__STREAM_DECODER_READ_STATUS_CONTINUE;
}

static FLAC__StreamDecoderSeekStatus bs_flac_seek(
		const FLAC__StreamDecoder *decoder, FLAC__uint64 absolute_byte_offset, void *client_data) {
	if (!bs_seekable()) return FLAC__STREAM_DECODER_SEEK_STATUS_UNSUPPORTED;
	if (bs_seek_abs((int64_t) absolute_byte_offset) != 0) return FLAC__STREAM_DECODER_SEEK_STATUS_ERROR;
	return FLAC__STREAM_DECODER_SEEK_STATUS_OK;
}

static FLAC__StreamDecoderTellStatus bs_flac_tell(
		const FLAC__StreamDecoder *decoder, FLAC__uint64 *absolute_byte_offset, void *client_data) {
	*absolute_byte_offset = (FLAC__uint64) bs_tell();
	return FLAC__STREAM_DECODER_TELL_STATUS_OK;
}

static FLAC__StreamDecoderLengthStatus bs_flac_length(
		const FLAC__StreamDecoder *decoder, FLAC__uint64 *stream_length, void *client_data) {
	int64_t l = bs_length();
	if (l < 0) return FLAC__STREAM_DECODER_LENGTH_STATUS_UNSUPPORTED;
	*stream_length = (FLAC__uint64) l;
	return FLAC__STREAM_DECODER_LENGTH_STATUS_OK;
}

static FLAC__bool bs_flac_eof(const FLAC__StreamDecoder *decoder, void *client_data) {
	return bs_at_eof();
}

// mpg123
static mpg123_ssize_t bs_mpg_read(void *handle, void *buffer, size_t nbytes) {
	int64_t want = (int64_t) nbytes;
	if (want > INT_MAX) want = INT_MAX;
	return (mpg123_ssize_t) bs_read(buffer, (int) want);
}

static off_t bs_mpg_lseek(void *handle, off_t offset, int whence) {
	// Refusing seeks makes mpg123 fall back to its unseekable stream mode
	if (!bs_seekable()) return (off_t) -1;
	int64_t target = bs_whence_target((int64_t) offset, whence);
	if (target < 0) return (off_t) -1;
	if (bs_seek_abs(target) != 0) return (off_t) -1;
	return (off_t) target;
}

// WavPack
static int32_t bs_wv_read_bytes(void *id, void *data, int32_t bcount) {
	int r = bs_read_exact(data, bcount);
	return r < 0 ? 0 : (int32_t) r;
}

static int64_t bs_wv_get_pos(void *id) {
	return bs_tell();
}

static int bs_wv_set_pos_abs(void *id, int64_t pos) {
	return bs_seek_abs(pos) == 0 ? 0 : -1;
}

static int bs_wv_set_pos_rel(void *id, int64_t delta, int mode) {
	int64_t target = bs_whence_target(delta, mode);
	if (target < 0) return -1;
	return bs_seek_abs(target) == 0 ? 0 : -1;
}

static int bs_wv_push_back_byte(void *id, int c) {
	if (bs_tell() <= 0) return EOF;
	if (bs_seek_abs(bs_tell() - 1) != 0) return EOF;
	return c;
}

static int64_t bs_wv_get_length(void *id) {
	int64_t l = bs_length();
	return l < 0 ? 0 : l;
}

static int bs_wv_can_seek(void *id) {
	return bs_seekable() ? 1 : 0;
}

static WavpackStreamReader64 bs_wv_reader = {
	.read_bytes = bs_wv_read_bytes,
	.write_bytes = NULL,
	.get_pos = bs_wv_get_pos,
	.set_pos_abs = bs_wv_set_pos_abs,
	.set_pos_rel = bs_wv_set_pos_rel,
	.push_back_byte = bs_wv_push_back_byte,
	.get_length = bs_wv_get_length,
	.can_seek = bs_wv_can_seek,
	.truncate_here = NULL,
	.close = NULL,
};


// Misc ----------------------------------------------------------

float ramp_step(int sample_rate, int milliseconds) {
	return 1.0 / sample_rate / (milliseconds / 1000.0);
}

static void fade_fx_frame(uint16_t mask) {
	float gain = rg_value_current;
	if (fade_mini < 1.0f) {
		fade_mini += ramp_step(sample_rate_out, 10);
		if (fade_mini > 1.0f) fade_mini = 1.0f;
		gain *= fade_mini;
	}
	for (int c = 0; c < PCM_SPEAKERS; c++) pcm_buffer[c][high] *= gain;
	if (fade_fill > 0) {
		if (fade_fill == fade_position) {
			fade_fill = 0;
			fade_position = 0;
		} else {
			fade_lockout = true;
			float cross = fade_position / (float) fade_fill;
			for (int c = 0; c < PCM_SPEAKERS; c++) {
				pcm_buffer[c][high] = pcm_buffer[c][high] * cross
					+ fade_buffer[c][fade_position] * (1.0f - cross);
			}
			mask |= fade_mask[fade_position];
			fade_position++;
		}
	}
	pcm_mask[high] = mask;
	pcm_kbps[high] = decode_kbps;
}

void fade_fx() {
	// Stereo decoders must clear any surround samples left at this ring slot.
	for (int c = 2; c < PCM_SPEAKERS; c++) pcm_buffer[c][high] = 0.0f;
	fade_fx_frame(PCM_STEREO_MASK);
}

off_t load_file_size = 0;
int samples_decoded = 0;

// Secret Rabbit Code --------------------------------------------------

SRC_DATA src_data;
SRC_STATE *src;
SRC_STATE *pcm_src;
// Channels pcm_src was made for. It only carries the speakers in use, since
// libsamplerate's cost scales with channels and 9 misses its fast paths.
int pcm_src_channels = 0;
#define PCM_RESAMPLE_CHUNK 4096
float pcm_in[65535 * PCM_SPEAKERS];
float pcm_out[PCM_RESAMPLE_CHUNK * PCM_SPEAKERS];
float pcm_pack_in[PCM_RESAMPLE_CHUNK * PCM_SPEAKERS];
float pcm_pack_out[PCM_RESAMPLE_CHUNK * PCM_SPEAKERS];
uint16_t pcm_source_mask = PCM_STEREO_MASK;
bool pcm_resampling = false;

int pcm_pending_frames = 0;
int pcm_pending_used = 0;
bool pcm_draining = false;
int pcm_next_frames = 0;
int pcm_next_rate = 0;
int pcm_next_channels = 0;
uint16_t pcm_next_mask = 0;

static bool pcm_decoder() {
	return codec == FLAC || codec == VORBIS || codec == OPUS || codec == FFMPEG;
}

static void pcm_reset_decode() {
	src_reset(pcm_src);
	pcm_pending_frames = pcm_pending_used = pcm_next_frames = 0;
	pcm_resampling = pcm_draining = false;
}

static void pcm_append(const float *data, int frames) {
	for (int i = 0; i < frames; i++) {
		for (int c = 0; c < PCM_SPEAKERS; c++) pcm_buffer[c][high] = data[i * PCM_SPEAKERS + c];
		fade_fx_frame(pcm_source_mask);
		high++;
		buff_cycle();
	}
}

// Speakers carrying audio in the current layout, in speaker order
static int pcm_active_speakers(int *speakers) {
	int n = 0;
	for (int s = 0; s < PCM_SPEAKERS; s++) {
		if (pcm_source_mask & (1u << s)) speakers[n++] = s;
	}
	if (n == 0) {
		for (int s = 0; s < PCM_SPEAKERS; s++) speakers[s] = s;
		n = PCM_SPEAKERS;
	}
	return n;
}

// Called without buffer_mutex. A layout change has already drained or reset
// the old state, so swapping it out loses nothing.
static bool pcm_src_ensure(int channels) {
	if (pcm_src != NULL && pcm_src_channels == channels) return true;
	int error = 0;
	SRC_STATE *state = src_new(config_resample_quality, channels, &error);
	if (state == NULL) {
		log_msg(LOG_ERROR, "ph: Could not create %d channel SRC state: %s", channels, src_strerror(error));
		return false;
	}
	if (pcm_src != NULL) src_delete(pcm_src);
	pcm_src = state;
	pcm_src_channels = channels;
	return true;
}

// Called with buffer_mutex held. The lock is dropped while resampling so the
// device callback is never stuck behind it.
static bool pcm_drain_pending() {
	// Keep oversized blocks here instead of blocking command processing
	// while waiting for the device to make room in the ring.
	while (get_buff_fill() < high_mark - 1) {
		int space = high_mark - 1 - get_buff_fill();
		int remaining = pcm_pending_frames - pcm_pending_used;
		if (!pcm_resampling) {
			int count = remaining < space ? remaining : space;
			pcm_append(pcm_in + pcm_pending_used * PCM_SPEAKERS, count);
			pcm_pending_used += count;
			break;
		}
		int speakers[PCM_SPEAKERS];
		int n = pcm_active_speakers(speakers);
		int in_frames = remaining < PCM_RESAMPLE_CHUNK ? remaining : PCM_RESAMPLE_CHUNK;
		const float *in = pcm_in + pcm_pending_used * PCM_SPEAKERS;
		for (int i = 0; i < in_frames; i++) {
			for (int c = 0; c < n; c++) pcm_pack_in[i * n + c] = in[i * PCM_SPEAKERS + speakers[c]];
		}
		SRC_DATA transfer = {0};
		transfer.src_ratio = (double) sample_rate_out / sample_rate_src;
		transfer.end_of_input = pcm_draining && in_frames == remaining;
		transfer.data_in = pcm_pack_in;
		transfer.input_frames = in_frames;
		transfer.data_out = pcm_pack_out;
		transfer.output_frames = space < PCM_RESAMPLE_CHUNK ? space : PCM_RESAMPLE_CHUNK;

		// Only the decode thread touches the resampler and pcm_in. The device
		// callback only adds frames back (fade refill) when the ring is
		// nearly empty, so the space measured above still fits this chunk.
		buffer_unlock();
		if (!pcm_src_ensure(n)) {
			buffer_lock();
			return false;
		}
		int result = src_process(pcm_src, &transfer);
		buffer_lock();
		if (result != 0) {
			log_msg(LOG_ERROR, "ph: PCM resampling failed: %s", src_strerror(result));
			return false;
		}
		pcm_pending_used += transfer.input_frames_used;
		int out_frames = transfer.output_frames_gen;
		memset(pcm_out, 0, out_frames * PCM_SPEAKERS * sizeof(float));
		for (int i = 0; i < out_frames; i++) {
			for (int c = 0; c < n; c++) pcm_out[i * PCM_SPEAKERS + speakers[c]] = pcm_pack_out[i * n + c];
		}
		pcm_append(pcm_out, out_frames);
		if (transfer.input_frames_used == 0 && transfer.output_frames_gen == 0) {
			if (pcm_draining) pcm_resampling = pcm_draining = false;
			break;
		}
		// The converter can take a whole chunk at once and hand the output
		// back over several calls, so keep going while it fills the output.
		if (pcm_pending_used == pcm_pending_frames && !pcm_draining
			&& transfer.output_frames_gen < transfer.output_frames) break;
	}
	if (pcm_pending_used == pcm_pending_frames) pcm_pending_frames = pcm_pending_used = 0;
	return true;
}

static void pcm_activate_block() {
	if (sample_rate_src != pcm_next_rate || pcm_source_mask != pcm_next_mask) src_reset(pcm_src);
	sample_rate_src = pcm_next_rate;
	src_channels = pcm_next_channels;
	pcm_source_mask = pcm_next_mask;
	pcm_resampling = sample_rate_src != sample_rate_out;
	pcm_pending_frames = pcm_next_frames;
	pcm_pending_used = pcm_next_frames = 0;
}

static bool pcm_queue_block(int frames, int rate, int channels, const int *map) {
	uint16_t mask = channels == 1 ? PCM_STEREO_MASK : 0;
	for (int c = 0; channels > 1 && c < channels; c++) mask |= 1u << map[c];
	pcm_next_frames = frames;
	pcm_next_rate = rate;
	pcm_next_channels = channels;
	pcm_next_mask = mask;
	// Drain the old link's resampler before adopting a new rate or layout.
	if (pcm_resampling && (sample_rate_src != rate || pcm_source_mask != mask)) pcm_draining = true;
	if (!pcm_draining) pcm_activate_block();
	return pcm_drain_pending();
}

static void pcm_store_sample(int frame, int channel, const int *map, float value) {
	if (map[channel] == PCM_MONO) {
		pcm_in[frame * PCM_SPEAKERS + PCM_FL] = value;
		pcm_in[frame * PCM_SPEAKERS + PCM_FR] = value;
	} else pcm_in[frame * PCM_SPEAKERS + map[channel]] = value;
}

// wavpack -----------------------------------

WavpackContext *wpc;
int wp_bit = 0;
int wp_float = 0;

// kiss fft -----------------------------------------------------------

kiss_fft_scalar * rbuf;
kiss_fft_cpx * cbuf;
kiss_fftr_cfg ffta;

// Vorbis related --------------------------------------------------------

OggVorbis_File vf;
vorbis_info vi;
double vorbis_duration = 0;

// Opus related ----------------------------------------

OggOpusFile *opus_dec;
float opus_buffer[5760 * PCM_MAX_CHANNELS];

static bool opus_speaker_layout(const OpusHead *head) {
	return head != NULL && head->channel_count >= 1 && head->channel_count <= PCM_MAX_CHANNELS
		&& (head->mapping_family == 1 || (head->mapping_family == 0 && head->channel_count <= 2));
}

// MP3 related ------------------------------------------------

mpg123_handle *mh;
// For deciding whether a network MP3 seek can be estimated: a Xing, Info or
// VBRI header holds a seek table, and without one only a constant bitrate
// gives a good estimate. Bitrates are of the frames decoded so far.
bool mpg_has_toc = false;
int mpg_min_kbps = 0;
int mpg_max_kbps = 0;

// Estimate the byte position of an MP3 seek past what has been read (FUZZY)
// only where the estimate is good. Otherwise mpg123 reads up to the target,
// which is slow on a slow link but lands in the right place.
static void mpg_choose_seek() {
	bool fuzzy = loaded_target_net && (mpg_has_toc || (mpg_min_kbps > 0 && mpg_min_kbps == mpg_max_kbps));
	mpg123_param(mh, fuzzy ? MPG123_ADD_FLAGS : MPG123_REMOVE_FLAGS, MPG123_FUZZY, 0);
}

// Byte length of the MPEG audio frame whose 4 byte header is h: 0 for free
// format, -1 if h isn't a valid header. Covers MPEG 1, 2 and 2.5, layers I-III.
static int mpg_frame_bytes(const unsigned char *h) {
	static const int kbps[2][3][15] = {
		{  // MPEG 1: layer I, II, III
			{0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448},
			{0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384},
			{0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320},
		},
		{  // MPEG 2 and 2.5
			{0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256},
			{0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160},
			{0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160},
		},
	};
	static const int rates[4][3] = {
		{11025, 12000, 8000},   // MPEG 2.5
		{0, 0, 0},              // reserved
		{22050, 24000, 16000},  // MPEG 2
		{44100, 48000, 32000},  // MPEG 1
	};
	if (h[0] != 0xFF || (h[1] & 0xE0) != 0xE0) return -1;
	int version = (h[1] >> 3) & 3;
	int layer = (h[1] >> 1) & 3;  // 3 = I, 2 = II, 1 = III
	int bitrate = h[2] >> 4;
	int rate_index = (h[2] >> 2) & 3;
	if (version == 1 || layer == 0 || bitrate == 15 || rate_index == 3) return -1;
	int kb = kbps[version == 3 ? 0 : 1][3 - layer][bitrate];
	int rate = rates[version][rate_index];
	int padding = (h[2] >> 1) & 1;
	if (kb == 0) return 0;
	if (layer == 3) return (12 * kb * 1000 / rate + padding) * 4;
	if (layer == 1 && version != 3) return 72 * kb * 1000 / rate + padding;
	return 144 * kb * 1000 / rate + padding;
}

// Some MP3s have zero padding before the first frame. Find where the audio
// starts past it, checking the frame after as well so stray bytes don't pass
// as a header. Returns -1 if this isn't padded MPEG audio.
#define MPG_PADDING_MAX 65536
static int64_t mpg_find_after_padding() {
	unsigned char buf[4096];
	int64_t pos = 0;
	if (bs_seek_abs(0) != 0) return -1;
	while (pos < MPG_PADDING_MAX) {
		int n = bs_read(buf, sizeof(buf));
		if (n <= 0) return -1;
		for (int i = 0; i < n; i++) {
			if (buf[i] == 0) continue;
			int64_t start = pos + i;
			unsigned char h[4], next[4];
			if (bs_seek_abs(start) != 0 || bs_read_exact(h, 4) != 4) return -1;
			int len = mpg_frame_bytes(h);
			if (len < 0) return -1;
			if (len > 0) {
				if (bs_seek_abs(start + len) != 0 || bs_read_exact(next, 4) != 4) return -1;
				// Same version, layer and sample rate
				if (mpg_frame_bytes(next) < 0 || (next[1] & 0xFE) != (h[1] & 0xFE)
						|| (next[2] & 0x0C) != (h[2] & 0x0C)) return -1;
			}
			return start;
		}
		pos += n;
	}
	return -1;
}
char parse_buffer[2048 * 2];

// openMPT related ---------------

FILE* mod_file = 0;
openmpt_module* mod = 0;


// Direct DSD related ------------------------------------------------
//
// When the user enables direct DSD output and the backend can carry it, DSF
// and DSDIFF files are demuxed here and their 1 bit stream is handed to the
// device untouched. Nothing in the normal pipeline can be applied to DSD, so
// this path deliberately bypasses the float mixing buffers, the resampler,
// ReplayGain, the EQ and the fades. Every other backend keeps decoding DSD to
// PCM with FFmpeg as before.
//
// Internally the stream is kept in a canonical layout: one planar buffer per
// channel, most significant bit first. It is converted to whatever byte
// grouping and bit order the device negotiated only on the way out.

#define DSD_MAX_CHANNELS 2
#define DSD_BUFF_SIZE (2 * 1024 * 1024)  // Per channel. ~5.9s of DSD64, ~0.7s of DSD512
// How long to wait for the device to accept an offered DSD stream before
// deciding it never will. A sink that cannot take DSD normally errors out
// well inside this; the timeout only covers one that goes quiet instead.
#define DSD_NEGOTIATE_TIMEOUT_MS 1500

struct dsd_stream_info {
	int is_dff;             // 0 = DSF (planar, lsb first), 1 = DSDIFF (interleaved, msb first)
	int channels;
	uint32_t rate;          // DSD bit rate per channel, e.g. 2822400 for DSD64
	int lsb_first;          // Bit order as stored in the file
	uint32_t block_size;    // DSF block size per channel, normally 4096
	int64_t data_start;     // Offset of the first audio byte
	int64_t data_bytes;     // Total audio bytes for all channels
	int64_t data_pos;       // Audio bytes consumed so far
	int64_t sample_bytes;   // Exact audio bytes per channel, excluding DSF block padding
};

struct dsd_stream_info dsd_info;
int dsd_active = 0;             // The loaded track is being played as raw DSD
int dsd_runtime_disabled = 0;   // Set after the device refuses a DSD stream
int dsd_negotiation_failed = 0; // Latched for the UI so it can explain the fallback

// Only the PipeWire backend can carry a DSD stream to the device. Everywhere
// else the preference is ignored and DSD keeps going out as PCM.
int dsd_direct_supported() {
	#ifdef PIPE
		return 1;
	#else
		return 0;
	#endif
}

#ifdef PIPE
	static int pipe_target_supports_dsd();
#endif

static int dsd_direct_wanted() {
	// Once a device has refused a DSD stream, stop offering it. Turning the
	// preference off and on again clears this, as does restarting.
	if (!config_dsd_direct || !dsd_direct_supported() || dsd_runtime_disabled || playback_speed != 1.0f || playback_tempo != 1.0f) return 0;
	#ifdef PIPE
		// The sink has to actually accept DSD. PipeWire will otherwise fixate
		// the format on our side and then never open the device, which plays
		// as silence rather than failing, so this check is what stands between
		// the user and a silent track.
		if (!pipe_target_supports_dsd()) return 0;
	#endif
	return 1;
}

// Planar ring buffer, one per channel. All channels share the indices since
// they always advance together. Allocated on the first direct DSD track so
// builds that can never use it pay nothing.
unsigned char *dsd_buf[DSD_MAX_CHANNELS] = { NULL };
int dsd_low = 0;
int dsd_high = 0;
int64_t dsd_bytes_played = 0;  // Per channel, for position reporting

// Staging area for one read straight out of the file, before the bytes are
// split into the planar ring. Sized for one chunk per channel so a whole DSF
// block group fits, which lets the file reads happen outside the buffer lock.
#define DSD_READ_CHUNK 16384
unsigned char dsd_read_buf[DSD_MAX_CHANNELS * DSD_READ_CHUNK];

unsigned char dsd_bit_reverse[256];

void dsd_build_bit_reverse_table() {
	for (int i = 0; i < 256; i++) {
		unsigned char v = (unsigned char) i;
		v = (unsigned char) (((v & 0xF0) >> 4) | ((v & 0x0F) << 4));
		v = (unsigned char) (((v & 0xCC) >> 2) | ((v & 0x33) << 2));
		v = (unsigned char) (((v & 0xAA) >> 1) | ((v & 0x55) << 1));
		dsd_bit_reverse[i] = v;
	}
}

static int dsd_alloc() {
	for (int c = 0; c < DSD_MAX_CHANNELS; c++) {
		if (dsd_buf[c] == NULL) {
			dsd_buf[c] = malloc(DSD_BUFF_SIZE);
			if (dsd_buf[c] == NULL) {
				log_msg(LOG_ERROR, "pa: Could not allocate DSD buffer");
				return 1;
			}
		}
	}
	return 0;
}

int dsd_buff_fill() {
	if (dsd_low <= dsd_high) return dsd_high - dsd_low;
	return DSD_BUFF_SIZE - dsd_low + dsd_high;
}

int dsd_buff_space() {
	return DSD_BUFF_SIZE - dsd_buff_fill() - 1;
}

void dsd_buff_reset() {
	dsd_low = 0;
	dsd_high = 0;
}

int pending_output_fill() {
	if (dsd_active) return dsd_buff_fill();
	return get_buff_fill() + (speed_tail ? 1 : 0) + (tempo_engaged && tempo_pending(&tempo) ? 1 : 0);
}

// Read a big endian 64 bit chunk length, as used by DSDIFF
static int64_t dsd_be64(const unsigned char *p) {
	int64_t v = 0;
	for (int i = 0; i < 8; i++) v = (v << 8) | p[i];
	return v;
}

static uint32_t dsd_le32(const unsigned char *p) {
	return ((uint32_t) p[0]) | ((uint32_t) p[1] << 8) | ((uint32_t) p[2] << 16) | ((uint32_t) p[3] << 24);
}

static int64_t dsd_le64(const unsigned char *p) {
	int64_t v = 0;
	for (int i = 7; i >= 0; i--) v = (v << 8) | p[i];
	return v;
}

// Parse a DSF header. The byte stream must already be open and positioned at 0.
// Returns 0 on success.
static int dsd_open_dsf(struct dsd_stream_info *info) {
	unsigned char hdr[28];
	unsigned char fmt[52];

	if (bs_seek_abs(0) != 0) return 1;
	if (bs_read_exact(hdr, sizeof(hdr)) != (int) sizeof(hdr)) return 1;
	if (memcmp(hdr, "DSD ", 4) != 0) return 1;

	// The fmt chunk follows the 28 byte DSD chunk
	if (bs_seek_abs(28) != 0) return 1;
	if (bs_read_exact(fmt, sizeof(fmt)) != (int) sizeof(fmt)) return 1;
	if (memcmp(fmt, "fmt ", 4) != 0) return 1;

	uint32_t format_id = dsd_le32(fmt + 16);
	if (format_id != 0) {
		log_msg(LOG_ERROR, "pa: DSF is not raw DSD (format id %u)", format_id);
		return 1;
	}

	info->is_dff = 0;
	info->lsb_first = 1;  // DSF stores the earliest sample in the least significant bit
	info->channels = (int) dsd_le32(fmt + 24);
	info->rate = dsd_le32(fmt + 28);
	uint32_t bits = dsd_le32(fmt + 32);
	int64_t samples = dsd_le64(fmt + 36);
	info->block_size = dsd_le32(fmt + 44);

	if (bits != 1) {
		log_msg(LOG_ERROR, "pa: DSF bits per sample is %u, expected 1", bits);
		return 1;
	}
	if (info->channels < 1 || info->channels > DSD_MAX_CHANNELS) {
		log_msg(LOG_ERROR, "pa: DSF has %d channels, only up to %d supported", info->channels, DSD_MAX_CHANNELS);
		return 1;
	}
	if (info->block_size == 0 || info->block_size > DSD_READ_CHUNK) {
		log_msg(LOG_ERROR, "pa: DSF block size %u out of range", info->block_size);
		return 1;
	}

	// The data chunk follows the fmt chunk
	unsigned char data_hdr[12];
	if (bs_seek_abs(28 + 52) != 0) return 1;
	if (bs_read_exact(data_hdr, sizeof(data_hdr)) != (int) sizeof(data_hdr)) return 1;
	if (memcmp(data_hdr, "data", 4) != 0) return 1;

	int64_t data_chunk_size = dsd_le64(data_hdr + 4);
	info->data_start = 28 + 52 + 12;
	info->data_bytes = data_chunk_size - 12;
	info->data_pos = 0;
	// Samples are padded out to whole blocks, so the useful length is shorter
	// than the chunk. Track it so playback stops at the real end.
	info->sample_bytes = samples / 8;
	if (info->sample_bytes <= 0 || info->sample_bytes * info->channels > info->data_bytes) {
		info->sample_bytes = info->data_bytes / info->channels;
	}

	log_msg(LOG_INFO, "pa: DSF %d ch, %u Hz DSD, block %u", info->channels, info->rate, info->block_size);
	return 0;
}

// Parse a DSDIFF (.dff) header. Only uncompressed DSD is handled here; DST
// compressed files stay on the FFmpeg path since unpacking them would mean
// decoding, which defeats the point of a direct path.
static int dsd_open_dff(struct dsd_stream_info *info) {
	unsigned char hdr[16];

	if (bs_seek_abs(0) != 0) return 1;
	if (bs_read_exact(hdr, 16) != 16) return 1;
	if (memcmp(hdr, "FRM8", 4) != 0 || memcmp(hdr + 12, "DSD ", 4) != 0) return 1;

	info->is_dff = 1;
	info->lsb_first = 0;  // DSDIFF stores the earliest sample in the most significant bit
	info->channels = 0;
	info->rate = 0;
	info->block_size = 0;
	info->data_start = 0;
	info->data_bytes = 0;
	info->data_pos = 0;

	int compressed = 0;
	int64_t pos = 16;  // First chunk after FRM8 header and the "DSD " form type
	int64_t file_len = bs_length();

	// Walk the top level chunks looking for PROP (which carries the format)
	// and DSD (the audio itself)
	for (int guard = 0; guard < 64; guard++) {
		// 12 byte chunk header (4 byte id, 8 byte length) plus the first 4
		// payload bytes, which is where the form/property type lives
		unsigned char ch[16];
		if (bs_seek_abs(pos) != 0) break;
		if (bs_read_exact(ch, 16) != 16) break;
		int64_t len = dsd_be64(ch + 4);
		if (len < 0) break;

		if (memcmp(ch, "PROP", 4) == 0 && memcmp(ch + 12, "SND ", 4) == 0) {
			// Walk the property chunks nested inside PROP, which start after
			// the PROP header and its 4 byte property type
			int64_t p = pos + 16;
			int64_t prop_end = pos + 12 + len;
			while (p + 12 <= prop_end) {
				unsigned char pc[16];
				if (bs_seek_abs(p) != 0) break;
				if (bs_read_exact(pc, 16) != 16) break;
				int64_t plen = dsd_be64(pc + 4);
				if (plen < 0) break;

				if (memcmp(pc, "FS  ", 4) == 0) {
					info->rate = ((uint32_t) pc[12] << 24) | ((uint32_t) pc[13] << 16)
						| ((uint32_t) pc[14] << 8) | (uint32_t) pc[15];
				} else if (memcmp(pc, "CHNL", 4) == 0) {
					info->channels = (pc[12] << 8) | pc[13];
				} else if (memcmp(pc, "CMPR", 4) == 0) {
					// Compression type is a four character code; "DSD " means
					// uncompressed, "DST " means DST compressed
					if (memcmp(pc + 12, "DSD ", 4) != 0) compressed = 1;
				}
				p += 12 + plen + (plen & 1);  // chunks are padded to even length
			}
		} else if (memcmp(ch, "DSD ", 4) == 0) {
			info->data_start = pos + 12;
			info->data_bytes = len;
		} else if (memcmp(ch, "DST ", 4) == 0) {
			compressed = 1;
		}

		pos += 12 + len + (len & 1);
		if (file_len > 0 && pos >= file_len) break;
	}

	if (compressed) {
		log_msg(LOG_INFO, "pa: DSDIFF is DST compressed, not eligible for direct DSD");
		return 1;
	}
	if (info->rate == 0 || info->channels < 1 || info->channels > DSD_MAX_CHANNELS || info->data_bytes <= 0) {
		log_msg(LOG_ERROR, "pa: DSDIFF header incomplete (rate %u, %d ch)", info->rate, info->channels);
		return 1;
	}

	info->sample_bytes = info->data_bytes / info->channels;
	log_msg(LOG_INFO, "pa: DSDIFF %d ch, %u Hz DSD", info->channels, info->rate);
	return 0;
}

// Append one channel's worth of bytes to the planar ring, normalising to msb
// first so the output stage only has to think about the device's layout.
// `stride` steps over the other channels when the source is interleaved.
static void dsd_push_channel(int ch, const unsigned char *src, int n, int stride, int lsb_first, int at) {
	for (int i = 0; i < n; i++) {
		unsigned char v = src[(size_t) i * stride];
		dsd_buf[ch][at] = lsb_first ? dsd_bit_reverse[v] : v;
		at++;
		if (at >= DSD_BUFF_SIZE) at = 0;
	}
}

// Pull one block of audio out of the file and into the ring. Returns the bytes
// per channel added, 0 at end of stream, or -1 when the ring has no room yet.
// The file reads deliberately happen outside buffer_mutex and only the short
// copy into the ring takes it, so a slow read can never starve the device
// callback of the audio already buffered.
static int dsd_fill_buffer() {
	int space = dsd_buff_space();
	if (space < DSD_READ_CHUNK) return -1;  // No room right now, try again later

	// Anything past sample_bytes is DSF block padding rather than audio.
	// Stopping there keeps playback position and reported length in agreement.
	int64_t remaining = dsd_info.sample_bytes - (dsd_info.data_pos / dsd_info.channels);
	if (remaining <= 0) return 0;

	int per_channel;
	int stride;
	int64_t advance;

	if (dsd_info.is_dff) {
		// Interleaved, one byte per channel in turn
		per_channel = DSD_READ_CHUNK;
		if (per_channel > space) per_channel = space;
		if ((int64_t) per_channel > remaining) per_channel = (int) remaining;
		if (per_channel <= 0) return -1;

		if (bs_seek_abs(dsd_info.data_start + dsd_info.data_pos) != 0) return 0;
		int got = bs_read_exact(dsd_read_buf, per_channel * dsd_info.channels);
		if (got < dsd_info.channels) return 0;
		per_channel = got / dsd_info.channels;
		stride = dsd_info.channels;
		advance = (int64_t) per_channel * dsd_info.channels;
	} else {
		// DSF stores a whole block for each channel in turn, so a block group
		// has to be taken as a unit or the channels would skew apart
		uint32_t block = dsd_info.block_size;
		int short_read = 0;
		for (int c = 0; c < dsd_info.channels; c++) {
			int64_t at = dsd_info.data_start + dsd_info.data_pos + (int64_t) c * block;
			if (bs_seek_abs(at) != 0) return 0;
			int got = bs_read_exact(dsd_read_buf + (size_t) c * DSD_READ_CHUNK, (int) block);
			if (got <= 0) return 0;
			// A truncated file cuts every channel back to the shortest read
			if (got < (int) block && (short_read == 0 || got < short_read)) short_read = got;
		}
		per_channel = short_read ? short_read : (int) block;
		if ((int64_t) per_channel > remaining) per_channel = (int) remaining;
		stride = 1;
		// Padding inside the final block is dropped above, but the group still
		// occupies a whole block group in the file
		advance = (int64_t) block * dsd_info.channels;
	}

	buffer_lock();
	for (int c = 0; c < dsd_info.channels; c++) {
		const unsigned char *src = dsd_info.is_dff
			? dsd_read_buf + c
			: dsd_read_buf + (size_t) c * DSD_READ_CHUNK;
		dsd_push_channel(c, src, per_channel, stride, dsd_info.lsb_first, dsd_high);
	}
	dsd_high = (dsd_high + per_channel) % DSD_BUFF_SIZE;
	dsd_info.data_pos += advance;
	buffer_unlock();
	return per_channel;
}

// Convert bytes_per_channel of planar msb first DSD into the layout the device
// asked for. `interleave` is the SPA convention: the magnitude is how many
// bytes of one channel are grouped together, a negative value means those
// bytes are stored in reverse order. Returns bytes written to dest.
int dsd_pack(unsigned char *dest, int bytes_per_channel, int channels, int interleave, int bitorder_lsb) {
	int group = interleave < 0 ? -interleave : interleave;
	if (group < 1) group = 1;
	// Only whole groups can be emitted
	bytes_per_channel -= bytes_per_channel % group;
	if (bytes_per_channel <= 0) return 0;

	int out = 0;
	int groups = bytes_per_channel / group;
	for (int g = 0; g < groups; g++) {
		for (int c = 0; c < channels; c++) {
			for (int b = 0; b < group; b++) {
				// For a reversed group take the bytes back to front
				int src_b = interleave < 0 ? (group - 1 - b) : b;
				int idx = (dsd_low + g * group + src_b) % DSD_BUFF_SIZE;
				unsigned char v = dsd_buf[c][idx];
				dest[out++] = bitorder_lsb ? dsd_bit_reverse[v] : v;
			}
		}
	}
	return out;
}

// GME related -------------------

Music_Emu* emu;

// FFmpeg related -----------------------------------------------------

FILE *ffm;
char exe_string[4096];
// FFmpeg sends float32 WAV so the layout it settled on arrives with the
// audio. Bytes past the last whole frame wait here for the next read.
char ffm_buffer[32768];
int ffm_fill = 0;
bool ffm_header_done = false;
int ffm_channels = 2;
int ffm_rate = 0;
int ffm_map[PCM_MAX_CHANNELS];

// Codec and layout FFmpeg found in the source, before any downmix
char ffm_source_codec[32] = "";
char ffm_source_layout[32] = "";
int ffm_source_rate = 0;
int ffm_source_bits = 0;  // 0 when not meaningful, such as a lossy codec
bool ffm_source_float = false;

static uint16_t ffm_le16(const unsigned char *p) {
	return (uint16_t) (p[0] | (p[1] << 8));
}

static bool ffm_parse_fmt(const unsigned char *f, uint32_t size) {
	if (size < 16) return false;
	int tag = ffm_le16(f);
	int channels = ffm_le16(f + 2);
	uint32_t mask = 0;
	if (tag == 0xFFFE && size >= 40) {
		mask = dsd_le32(f + 20);
		tag = ffm_le16(f + 24);
	}
	if (tag != 3 || ffm_le16(f + 14) != 32 || channels < 1 || channels > PCM_MAX_CHANNELS) return false;

	// WAVEFORMATEXTENSIBLE speaker bits, lowest first, as PHAzOR speakers
	static const int bits[] = {PCM_FL, PCM_FR, PCM_FC, PCM_LFE, PCM_RL, PCM_RR,
		PCM_UNKNOWN, PCM_UNKNOWN, PCM_RC, PCM_SL, PCM_SR};
	int map[PCM_MAX_CHANNELS];
	int count = 0;
	if (channels > 1 && mask != 0) {
		for (uint32_t b = 0; b < 32 && count < channels; b++) {
			if (!(mask & (1u << b))) continue;
			map[count++] = b < sizeof(bits) / sizeof(*bits) ? bits[b] : PCM_UNKNOWN;
		}
	}
	if (count == channels) memcpy(ffm_map, map, sizeof(map));
	else memcpy(ffm_map, pcm_flac_layout[channels], sizeof(ffm_map));
	if (!pcm_valid_layout(channels, ffm_map)) return false;
	ffm_channels = channels;
	ffm_rate = (int) dsd_le32(f + 4);
	return ffm_rate > 0;
}

// Returns the header length once the data chunk is reached, 0 while more
// bytes are needed, or -1 if FFmpeg sent something unusable. Streamed WAV
// has no real RIFF or data sizes, so only chunk headers before data are used.
static int ffm_parse_header(const unsigned char *d, int n) {
	if (n < 12) return 0;
	if (memcmp(d, "RIFF", 4) != 0 || memcmp(d + 8, "WAVE", 4) != 0) return -1;
	int pos = 12;
	bool have_fmt = false;
	while (pos + 8 <= n) {
		if (memcmp(d + pos, "data", 4) == 0) return have_fmt ? pos + 8 : -1;
		uint32_t size = dsd_le32(d + pos + 4);
		if (size > sizeof(ffm_buffer)) return -1;
		if (pos + 8 + (int) size > n) return 0;
		if (memcmp(d + pos, "fmt ", 4) == 0) {
			if (!ffm_parse_fmt(d + pos + 8, size)) return -1;
			have_fmt = true;
		}
		pos += 8 + (int) size + (int) (size & 1);
	}
	return 0;
}

int (*ff_start)(char*, int, int);
int (*ff_read)(char*, int);
void (*ff_close)();
void (*on_device_unavailable)();

void start_ffmpeg(char uri[], int start_ms) {
	// Every start, seeks included, begins a new WAV stream
	ffm_fill = 0;
	ffm_header_done = false;
	buffer_lock();
	ffm_source_codec[0] = ffm_source_layout[0] = '\0';
	ffm_source_rate = ffm_source_bits = 0;
	ffm_source_float = false;
	buffer_unlock();

	int status = 0;
	// Avoiding resampling, FFmpeg keeps the source's rate (0 leaves out -ar)
	if (ff_start != NULL) status = ff_start(uri, start_ms, config_resample == 0 ? 0 : sample_rate_out);
	else {
		log_msg(LOG_ERROR, "pa: FFmpeg callback is NULL");
		return;
	}

	if (status != 0) {
		log_msg(LOG_ERROR, "pa: Error starting FFmpeg");
		return;
	}

	decoder_allocated = 1;
	sample_rate_src = sample_rate_out;

}

void stop_ffmpeg() {
	if (ff_close != NULL) ff_close();
}


void resample_to_buffer(int in_frames) {

	src_data.data_in = re_in;
	src_data.data_out = re_out;
	src_data.input_frames = in_frames;
	src_data.output_frames = BUFF_SIZE - BUFF_SAFE;
	src_data.src_ratio = (double) sample_rate_out / (double) sample_rate_src;
	src_data.end_of_input = 0;

	src_process(src, &src_data);
	//log_msg(LOG_ERROR, "pa: SRC error code: %d", src_result);
	//log_msg(LOG_ERROR, "pa: SRC output frames: %lu", src_data.output_frames_gen);
	//log_msg(LOG_ERROR, "pa: SRC input frames used: %lu", src_data.input_frames_used);
	int out_frames = src_data.output_frames_gen;

	int i = 0;
	while (i < out_frames) {

		bfl[high] = re_out[i * 2];
		bfr[high] = re_out[(i * 2) + 1];

		fade_fx();

		high += 1;
		i++;
	}
	buff_cycle();

}

// WAV Decoder ----------------------------------------------------------------

FILE *wave_file;
int wave_channels = 2;
int wave_samplerate = 44100;
int wave_depth = 16;
int wave_size = 0;
int wave_start = 0;
int wave_error = 0;
int16_t wave_16 = 0;

int wave_open(char *filename) {
	wave_file = uni_fopen(filename);
	if (wave_file == NULL) {
		log_msg(LOG_ERROR, "pa: Error opening WAVE file: %s", strerror(errno));
		return 1;
	}

	char b[16];
	int i;

	b[15] = '\0';
	fread(b, 4, 1, wave_file);
	//log_msg(LOG_INFO, "pa: mark: %s", b)

	fread(&i, 4, 1, wave_file);
	//log_msg(LOG_INFO, "pa: size: %d", i);
	wave_size = i - 44;

	fread(b, 4, 1, wave_file);
	//log_msg(LOG_INFO, "pa: head: %s", b);
	if (memcmp(b, "WAVE", 4) == 1) {
		log_msg(LOG_ERROR, "pa: Invalid WAVE file");
		fclose(wave_file);
		return 1;
	}

	while (true) {

		// Read data block label
		wave_error = fread(b, 4, 1, wave_file);
		if (wave_error != 1) {
			fclose(wave_file);
			return 1;
		}
		// Read data block length
		wave_error = fread(&i, 4, 1, wave_file);
		if (wave_error != 1) {
			fclose(wave_file);
			return 1;
		}
		// Is audio data?
		if (memcmp(b, "fmt ", 4) == 0) {
			wave_start = ftell(wave_file);
			wave_size = i;
			break;
		}
		// Skip to next block
		fseek(wave_file, i, SEEK_CUR);
	}


	//fread(b, 4, 1, wave_file);
	//log_msg(LOG_INFO, "pa: fmt : %s", b);

	//fread(&i, 4, 1, wave_file);
	//log_msg(LOG_INFO, "pa: abov: %d", i);
	//if (i != 16) {
	//	log_msg(LOG_ERROR, "pa: Unsupported WAVE file");
	//	return 1;
	//}

	fread(&i, 2, 1, wave_file);
	//log_msg(LOG_INFO, "pa: type: %d", i);
	if (i != 1) {
		log_msg(LOG_ERROR, "pa: Unsupported WAVE file");
		fclose(wave_file);
		return 1;
	}

	fread(&i, 2, 1, wave_file);
	//log_msg(LOG_INFO, "pa: chan: %d\n", i);
	if (i != 1 && i != 2) {
		log_msg(LOG_ERROR, "pa: Unsupported WAVE channels");
		fclose(wave_file);
		return 1;
	}
	wave_channels = i;

	fread(&i, 4, 1, wave_file);
	//log_msg(LOG_INFO, "pa: smpl: %d", i);
	wave_samplerate = i;
	sample_rate_src = i;

	fseek(wave_file, 6, SEEK_CUR);

	fread(&i, 2, 1, wave_file);
	//log_msg(LOG_INFO, "pa: bitd: %d", i);
	if (i != 16) {
		log_msg(LOG_ERROR, "pa: Unsupported WAVE depth");
		fclose(wave_file);
		return 1;
	}
	wave_depth = i;
	fseek(wave_file, wave_start + wave_size, SEEK_SET);

	while (true) {
		// Read data block label
		wave_error = fread(b, 4, 1, wave_file);
		if (wave_error != 1) {
			fclose(wave_file);
			return 1;
		}
		// Read data block length
		wave_error = fread(&i, 4, 1, wave_file);
		if (wave_error != 1) {
			fclose(wave_file);
			return 1;
		}
		// Is audio data?
		//log_msg(LOG_INFO, "label %s", b);
		if (memcmp(b, "data", 4) == 0) {
			wave_start = ftell(wave_file);
			wave_size = i;
			break;
		}
		// Skip to next block
		fseek(wave_file, i, SEEK_CUR);
	}

	return 0;
}

int wave_decode(int read_frames) {

	int frames_read = 0;
	bool end = false;
	int i = 0;
	while (i < read_frames) {

		wave_error = fread(&wave_16, 2, 1, wave_file);
		if (wave_error != 1) return 1;
		re_in[i * 2] = wave_16 / 32768.0;

		wave_error = fread(&wave_16, 2, 1, wave_file);
		if (wave_error != 1) return 1;
		re_in[i * 2 + 1] = wave_16 / 32768.0;

		i++;
		frames_read++;
		if ((ftell(wave_file) - wave_start) > wave_size) {
			log_msg(LOG_INFO, "pa: End of WAVE file data");
			end = true;
			break;
		}

	}

	if (sample_rate_src != sample_rate_out) {
		resample_to_buffer(frames_read);
	} else {

		i = 0;
		while (i < frames_read) {

			bfl[high] = re_in[i * 2];
			bfr[high] = re_in[i * 2 + 1];

			fade_fx();

			//buff_filled++;
			high++;
			samples_decoded++;
			i++;
		}
		buff_cycle();
	}
	if (end) return 1;
	return 0;

}

int wave_seek(int frame_position) {
	return fseek(wave_file, (frame_position * 4) + wave_start, SEEK_SET);
}

void wave_close() {
	if (wave_file != NULL) fclose(wave_file);
}

void read_to_buffer_24in32_fs(int32_t src[], int n_samples) {
	// full samples version
	int i = 0;
	int f = 0;

	// Convert int16 to float
	while (f < n_samples) {
		re_in[f * 2] = (src[i]) / 8388608.0;
		if (src_channels == 1) {
			re_in[(f * 2) + 1] = re_in[f * 2];
			i += 1;
		} else {
			re_in[(f * 2) + 1] = (src[i + 1]) / 8388608.0;
			i += 2;
		}

		f++;
	}

	resample_to_buffer(f);
}

void read_to_buffer_32in32_fs(int32_t src[], int n_samples) {
	// full samples version
	int i = 0;
	int f = 0;

	// Convert int32 to float
	while (f < n_samples) {
		re_in[f * 2] = (src[i]) / 2147483648.0;
		if (src_channels == 1) {
			re_in[(f * 2) + 1] = re_in[f * 2];
			i += 1;
		} else {
			re_in[(f * 2) + 1] = (src[i + 1]) / 2147483648.0;
			i += 2;
		}

		f++;
	}

	resample_to_buffer(f);
}

void read_to_buffer_float32_fs(int32_t src[], int n_samples) {
	// full samples version for floating point WavPack
	int i = 0;
	int f = 0;

	// Reinterpret int32 as float (WavPack stores float as int32)
	union {
		int32_t i;
		float f;
	} convert;

	while (f < n_samples) {
		convert.i = src[i];
		re_in[f * 2] = convert.f;
		if (re_in[f * 2] > 1) re_in[f * 2] = 1;
		if (re_in[f * 2] < -1) re_in[f * 2] = -1;
		if (src_channels == 1) {
			re_in[(f * 2) + 1] = re_in[f * 2];
			i += 1;
		} else {
			convert.i = src[i + 1];
			re_in[(f * 2) + 1] = convert.f;
			if (re_in[(f * 2) + 1] > 1) re_in[(f * 2) + 1] = 1;
			if (re_in[(f * 2) + 1] < -1) re_in[(f * 2) + 1] = -1;
			i += 2;
		}

		f++;
	}

	resample_to_buffer(f);
}

void read_to_buffer_16in32_fs(int32_t src[], int n_samples) {
	// full samples version
	int i = 0;
	int f = 0;

	// Convert int16 to float
	while (f < n_samples) {
		re_in[f * 2] = (src[i]) / 32768.0;
		if (src_channels == 1) {
			re_in[(f * 2) + 1] = re_in[f * 2];
			i += 1;
		} else {
			re_in[(f * 2) + 1] = (src[i + 1]) / 32768.0;
			i += 2;
		}

		f++;
	}

	resample_to_buffer(f);
}

static inline float s16_to_float(const unsigned char *p) {
	return ((int16_t)((p[1] << 8) | p[0])) / 32768.0f;
}

void read_to_buffer_char16_resample(char src[], int n_bytes) {

	int i = 0;
	int f = 0;

	// Convert bytes16 to float
	while (i < n_bytes) {
		re_in[f * 2] = (float)((int16_t)((src[i + 1] << 8) | (src[i + 0] & 0xFF)) / 32768.0);
		if (src_channels == 1) {
			re_in[(f * 2) + 1] = re_in[f * 2];
			i += 2;
		} else {
			re_in[(f * 2) + 1] = (float)((int16_t)((src[i + 3] << 8) | (src[i + 2] & 0xFF)) / 32768.0);
			i += 4;
		}

		f++;
	}

	resample_to_buffer(f);

}



void read_to_buffer_char16(char src[], int n_bytes) {

	if (sample_rate_src != sample_rate_out) {
		read_to_buffer_char16_resample(src, n_bytes);
		return;
	}

	int i = 0;
	if (src_channels == 1) {
		while (i < n_bytes) {
			bfl[high] = (float)((int16_t)((src[i + 1] << 8) | (src[i + 0] & 0xFF)) / 32768.0);
			bfr[high] = bfl[high];
			fade_fx();
			high++;
			i += 2;
		}
	} else {
		while (i < n_bytes) {
			bfl[high] = (float)((int16_t)((src[i + 1] << 8) | (src[i + 0] & 0xFF)) / 32768.0);
			bfr[high] = (float)((int16_t)((src[i + 3] << 8) | (src[i + 2] & 0xFF)) / 32768.0);
			fade_fx();
			high++;
			i += 4;
		}
	}
	buff_cycle();
}

static inline float f32le_to_float(const unsigned char *p) {
	union {
		uint32_t i;
		float f;
	} convert;
	convert.i = ((uint32_t) p[0]) | ((uint32_t) p[1] << 8) | ((uint32_t) p[2] << 16) | ((uint32_t) p[3] << 24);
	return convert.f;
}

void read_to_buffer_s16int_resample(int16_t src[], int n_samples) {

	int i = 0;
	int f = 0;

	// Convert int16 to float
	while (i < n_samples) {
		re_in[f * 2] = (src[i]) / 32768.0;
		if (src_channels == 1) {
			re_in[(f * 2) + 1] = re_in[f * 2];
			i += 1;
		} else {
			re_in[(f * 2) + 1] = (src[i + 1]) / 32768.0;
			i += 2;
		}

		f++;
	}

	resample_to_buffer(f);

}

void read_to_buffer_s16int(int16_t src[], int n_samples) {

	if (sample_rate_src != sample_rate_out) {
		read_to_buffer_s16int_resample(src, n_samples);
		return;
	}

	int i = 0;
	if (src_channels == 1) {
		while (i < n_samples) {
			bfl[high] = src[i] / 32768.0;
			bfr[high] = bfl[high];
			fade_fx();

			i+=1;
			//buff_filled++;
			high++;
		}
		buff_cycle();

	} else {
		while (i < n_samples) {
			bfl[high] = src[i] / 32768.0;
			bfr[high] = src[i + 1] / 32768.0;
			fade_fx();

			i+=2;
			high++;
		}
		buff_cycle();
	}
}

// FLAC related ---------------------------------------------------------------

bool flac_skipping = false;
uint64_t flac_skip_until = 0;
uint64_t flac_frames_decoded = 0;
uint64_t flac_kbps_pos = 0;  // 0 restarts the measurement, such as after a seek
uint64_t flac_kbps_frames = 0;

FLAC__StreamDecoderWriteStatus
f_write(const FLAC__StreamDecoder *decoder, const FLAC__Frame *frame, const FLAC__int32 *const buffer[],
		void *client_data) {

	//log_msg(LOG_INFO, "Frame size is: %d", frame->header.blocksize);
	//log_msg(LOG_INFO, "Resolution is: %d", frame->header.bits_per_sample);
	//log_msg(LOG_INFO, "Samplerate is: %d", frame->header.sample_rate);
	//log_msg(LOG_INFO, "Channels is  : %d", frame->header.channels);

	buffer_lock();

	/* if (frame->header.sample_rate != current_sample_rate) { */
	/*   if (want_sample_rate != frame->header.sample_rate) { */
	/*     want_sample_rate = frame->header.sample_rate; */
	/*     sample_change_byte = (buff_filled + buff_base) % BUFF_SIZE; */
	/*   } */
	/* } */

//    if (sample_rate_out != current_sample_rate) {
//        if (want_sample_rate != sample_rate_out) {
//            want_sample_rate = sample_rate_out;
//            sample_change_byte = high;
//        }
//    }

	if (current_length_count == 0) {
		current_length_count = FLAC__stream_decoder_get_total_samples(decoder);
	}


	int channels = frame->header.channels;
	int depth = frame->header.bits_per_sample;
	if (channels < 1 || channels > PCM_MAX_CHANNELS || depth < 1 || depth > 32
			|| frame->header.blocksize > 65535) {
		buffer_unlock();
		return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
	}
	if (sample_rate_src != (int) frame->header.sample_rate) src_reset(pcm_src);
	sample_rate_src = frame->header.sample_rate;
	src_channels = channels;
	pcm_source_mask = pcm_layout_mask(channels);
	flac_got_rate = 1;
	if (load_target_seek > 0) {
		buffer_unlock();
		return FLAC__STREAM_DECODER_WRITE_STATUS_CONTINUE;
	}
	flac_frames_decoded += frame->header.blocksize;

	// A linear seek discards everything before its target
	int skip = 0;
	if (flac_skipping) {
		uint64_t first = frame->header.number_type == FLAC__FRAME_NUMBER_TYPE_SAMPLE_NUMBER
			? frame->header.number.sample_number
			: (uint64_t) frame->header.number.frame_number * frame->header.blocksize;
		if (first + frame->header.blocksize <= flac_skip_until) {
			buffer_unlock();
			return FLAC__STREAM_DECODER_WRITE_STATUS_CONTINUE;
		}
		if (flac_skip_until > first) skip = (int) (flac_skip_until - first);
		flac_skipping = false;
	}
	const double divisor = ldexp(1.0, depth - 1);
	int frames = frame->header.blocksize - skip;
	memset(pcm_in, 0, frames * PCM_SPEAKERS * sizeof(float));
	for (int i = 0; i < frames; i++) {
		if (channels == 1) {
			pcm_in[i * PCM_SPEAKERS + PCM_FL] = buffer[0][i + skip] / divisor;
			pcm_in[i * PCM_SPEAKERS + PCM_FR] = buffer[0][i + skip] / divisor;
		} else {
			for (int c = 0; c < channels; c++) {
				pcm_in[i * PCM_SPEAKERS + pcm_flac_layout[channels][c]] = buffer[c][i + skip] / divisor;
			}
		}
	}
	pcm_resampling = sample_rate_src != sample_rate_out;
	pcm_pending_frames = frames;
	pcm_pending_used = 0;
	bool ok = pcm_drain_pending();
	if (!ok) {
		buffer_unlock();
		return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
	}

	buffer_unlock();
	return FLAC__STREAM_DECODER_WRITE_STATUS_CONTINUE;
}

int flac_bits = 0;

void f_meta(const FLAC__StreamDecoder *decoder, const FLAC__StreamMetadata *metadata, void *client_data) {
	if (metadata->type != FLAC__METADATA_TYPE_STREAMINFO) return;
	sample_rate_src = metadata->data.stream_info.sample_rate;
	flac_bits = metadata->data.stream_info.bits_per_sample;
	src_channels = metadata->data.stream_info.channels;
	current_length_count = metadata->data.stream_info.total_samples;
	pcm_source_mask = pcm_layout_mask(src_channels);
	flac_got_rate = 1;
}

void f_err(const FLAC__StreamDecoder *decoder, FLAC__StreamDecoderErrorStatus status, void *client_data) {
	log_msg(LOG_ERROR, "GOT FLAC ERR");
}


FLAC__StreamDecoder *dec;
FLAC__StreamDecoderInitStatus status;
bool flac_seek_warned = false;

// libFLAC's seek gives up on some damaged files, such as one whose header
// claims more audio than it holds. Fall back to decoding forward from the
// start, with f_write discarding everything before the target.
// The bitrate over about a quarter second of decoded audio
static void flac_measure_kbps() {
	FLAC__uint64 pos;
	if (!FLAC__stream_decoder_get_decode_position(dec, &pos)) return;
	if (flac_kbps_pos == 0 || pos < flac_kbps_pos) {
		flac_kbps_pos = pos;
		flac_kbps_frames = flac_frames_decoded;
		return;
	}
	uint64_t frames = flac_frames_decoded - flac_kbps_frames;
	if (sample_rate_src <= 0 || frames < (uint64_t) sample_rate_src / 4) return;
	decode_kbps = (int) ((pos - flac_kbps_pos) * 8 * (uint64_t) sample_rate_src / (frames * 1000));
	flac_kbps_pos = pos;
	flac_kbps_frames = flac_frames_decoded;
}

static void flac_seek(uint64_t target) {
	flac_kbps_pos = 0;
	if (FLAC__stream_decoder_seek_absolute(dec, target)) return;
	if (!flac_seek_warned) {
		log_msg(LOG_WARNING, "pa: FLAC seek failed, decoding forward to the position instead. The file may be damaged");
		flac_seek_warned = true;
	}
	if (!FLAC__stream_decoder_reset(dec)) return;
	flac_skip_until = target;
	flac_skipping = target > 0;
	while (flac_skipping && FLAC__stream_decoder_get_state(dec) < FLAC__STREAM_DECODER_END_OF_STREAM
			&& FLAC__stream_decoder_process_single(dec)) {}
	if (flac_skipping) log_msg(LOG_WARNING, "pa: FLAC seek position is past the end of the decodable audio");
	flac_skipping = false;
}

// -----------------------------------------------------------------------------------

void stop_decoder() {
	pcm_reset_decode();

	if (decoder_allocated == 0) {
		bs_close();
		return;
	}

	switch (codec) {
		case OPUS:
			op_free(opus_dec);
			break;
		case VORBIS:
			ov_clear(&vf);
			break;
		case FLAC:
			FLAC__stream_decoder_finish(dec);
			break;
		case WAVPACK:
			WavpackCloseFile(wpc);
			break;
		case DSD_RAW:
			dsd_active = 0;
			dsd_buff_reset();
			bs_close();
			break;
		case MPG:
			mpg123_close(mh);
			break;
		case FFMPEG:
			stop_ffmpeg();
			break;
		case WAVE:
			wave_close();
			break;
		case MPT:
			openmpt_module_destroy(mod);
			break;
		case GME:
			gme_delete(emu);
			break;
	}
	//src_reset(src);
	bs_close();
	decoder_allocated = 0;
}

static void eq_reset_state() {
	for (int i = 0; i < EQ_BAND_COUNT; i++) {
		memset(eq_bands[i].z1, 0, sizeof(eq_bands[i].z1));
		memset(eq_bands[i].z2, 0, sizeof(eq_bands[i].z2));
	}
}

static void limiter_reset_state() {
	limiter_gain = 1.0f;
}

static void limiter_update_coefficients(int sample_rate) {
	if (sample_rate <= 0) return;

	float attack_samples = (LIMITER_ATTACK_MS * 0.001f) * (float)sample_rate;
	float release_samples = (LIMITER_RELEASE_MS * 0.001f) * (float)sample_rate;

	if (attack_samples < 1.0f) attack_samples = 1.0f;
	if (release_samples < 1.0f) release_samples = 1.0f;

	limiter_attack_coeff = expf(-1.0f / attack_samples);
	limiter_release_coeff = expf(-1.0f / release_samples);
	limiter_coeff_sample_rate = sample_rate;
}

static void rg_compressor_reset_state() {
	rg_compressor_gain = 1.0f;
	rg_compressor_active = 0;
}

static void rg_compressor_update_coefficients(int sample_rate) {
	if (sample_rate <= 0) return;

	float release_samples = (RG_COMPRESSOR_RELEASE_MS * 0.001f) * (float)sample_rate;
	if (release_samples < 1.0f) release_samples = 1.0f;

	rg_compressor_release_coeff = expf(-1.0f / release_samples);
	rg_compressor_coeff_sample_rate = sample_rate;
}

static inline void rg_update_boundary() {
	if (rg_output_boundary_pending && low == rg_byte) {
		rg_output_base = rg_output_pending_base;
		rg_output_correction = rg_output_pending_correction;
		rg_output_correction_target = rg_output_pending_correction;
		rg_output_correction_ramp_remaining = 0;
		rg_output_boundary_pending = false;
	}
}

static inline void rg_apply_live_correction(float *frame) {

	if (rg_output_correction_ramp_remaining > 0) {
		// Complete live setting changes in 10 ms without introducing a click.
		rg_output_correction += (
			rg_output_correction_target - rg_output_correction
		) / (float)rg_output_correction_ramp_remaining;
		rg_output_correction_ramp_remaining--;
	} else {
		rg_output_correction = rg_output_correction_target;
	}

	for (int c = 0; c < PCM_SPEAKERS; c++) frame[c] *= rg_output_correction;
}

static inline void rg_compressor_process(float *frame, int channels) {
	if (rg_compressor_disable_pending && rg_output_correction_ramp_remaining == 0) {
		rg_compressor_enabled = 0;
		rg_compressor_disable_pending = 0;
		rg_compressor_reset_state();
	}
	if (!rg_compressor_enabled) return;

	if (current_sample_rate > 0 && rg_compressor_coeff_sample_rate != current_sample_rate) {
		rg_compressor_update_coefficients(current_sample_rate);
	}

	float peak = 0.0f;
	for (int c = 0; c < channels; c++) peak = fmaxf(peak, fabsf(frame[c]));
	float target_gain = 1.0f;
	if (peak > RG_COMPRESSOR_THRESHOLD) {
		target_gain = RG_COMPRESSOR_THRESHOLD / (peak + 1e-20f);
	}

	// An immediate, channel-linked attack prevents overshoot. Release is
	// smoothed so isolated peaks do not produce abrupt level changes.
	if (target_gain < rg_compressor_gain) {
		rg_compressor_gain = target_gain;
	} else {
		rg_compressor_gain = target_gain
			+ (rg_compressor_release_coeff * (rg_compressor_gain - target_gain));
	}

	if (!isfinite(rg_compressor_gain) || rg_compressor_gain <= 0.0f) {
		rg_compressor_gain = 1.0f;
	}

	for (int c = 0; c < channels; c++) frame[c] *= rg_compressor_gain;
	rg_compressor_active = rg_compressor_gain < 0.9995f;

	// Guard against rounding error after gain reduction.
	for (int c = 0; c < channels; c++) {
		if (frame[c] > 1.0f) frame[c] = 1.0f;
		else if (frame[c] < -1.0f) frame[c] = -1.0f;
	}
}

static float eq_biquad_magnitude(const eq_biquad_t *f, float w) {
	float cos_w = cosf(w);
	float sin_w = sinf(w);
	float cos_2w = cosf(2.0f * w);
	float sin_2w = sinf(2.0f * w);

	float nr = f->b0 + (f->b1 * cos_w) + (f->b2 * cos_2w);
	float ni = -(f->b1 * sin_w) - (f->b2 * sin_2w);
	float dr = 1.0f + (f->a1 * cos_w) + (f->a2 * cos_2w);
	float di = -(f->a1 * sin_w) - (f->a2 * sin_2w);

	float den = (dr * dr) + (di * di);
	if (den <= 1e-20f) return 1.0f;

	float mag2 = ((nr * nr) + (ni * ni)) / den;
	if (mag2 <= 0.0f || !isfinite(mag2)) return 1.0f;

	return sqrtf(mag2);
}

static void eq_update_auto_headroom(int sample_rate) {
	const float two_pi = 6.28318530717958647692f;
	const float min_freq = 20.0f;
	const int sweep_points = 192;

	eq_headroom_db = 0.0f;
	eq_headroom_gain = 1.0f;

	if (!eq_enabled || !eq_active || sample_rate <= 0) return;

	float max_freq = sample_rate * 0.49f;
	if (max_freq <= min_freq) return;

	float ratio = max_freq / min_freq;
	float max_mag = 1.0f;

	for (int i = 0; i < sweep_points; i++) {
		float t = i / (float)(sweep_points - 1);
		float freq = min_freq * powf(ratio, t);
		float w = two_pi * (freq / (float)sample_rate);
		float total_mag = 1.0f;

		for (int band = 0; band < EQ_BAND_COUNT; band++) {
			if (fabsf(eq_band_gain_db[band]) < 0.01f) continue;
			total_mag *= eq_biquad_magnitude(&eq_bands[band], w);
		}

		if (isfinite(total_mag) && total_mag > max_mag) max_mag = total_mag;
	}

	if (max_mag > 1.0f) {
		eq_headroom_db = (20.0f * log10f(max_mag)) + EQ_AUTO_HEADROOM_MARGIN_DB;
		eq_headroom_gain = powf(10.0f, -eq_headroom_db / 20.0f);
	}
}

static void eq_set_identity(eq_biquad_t *f) {
	f->b0 = 1.0f;
	f->b1 = 0.0f;
	f->b2 = 0.0f;
	f->a1 = 0.0f;
	f->a2 = 0.0f;
}

static void eq_rebuild_coefficients(int sample_rate) {
	const float q = 1.41421356237f;
	const float two_pi = 6.28318530717958647692f;
	bool reset_state = (eq_coeff_sample_rate != sample_rate);

	if (sample_rate <= 0) return;

	eq_active = 0;

	for (int i = 0; i < EQ_BAND_COUNT; i++) {
		float gain_db = eq_band_gain_db[i];
		float freq = eq_band_freqs[i];
		eq_biquad_t *f = &eq_bands[i];

		if (gain_db > 12.0f) gain_db = 12.0f;
		if (gain_db < -12.0f) gain_db = -12.0f;
		eq_band_gain_db[i] = gain_db;

		if (fabsf(gain_db) < 0.01f || freq >= (sample_rate * 0.49f)) {
			eq_set_identity(f);
			continue;
		}

		float w0 = two_pi * (freq / (float) sample_rate);
		float cw = cosf(w0);
		float sw = sinf(w0);
		float alpha = sw / (2.0f * q);
		float a = powf(10.0f, gain_db / 40.0f);
		float b0 = 1.0f + (alpha * a);
		float b1 = -2.0f * cw;
		float b2 = 1.0f - (alpha * a);
		float a0 = 1.0f + (alpha / a);
		float a1 = -2.0f * cw;
		float a2 = 1.0f - (alpha / a);

		if (a0 == 0.0f || !isfinite(b0) || !isfinite(b1) || !isfinite(b2) || !isfinite(a1) || !isfinite(a2)) {
			eq_set_identity(f);
			continue;
		}

		f->b0 = b0 / a0;
		f->b1 = b1 / a0;
		f->b2 = b2 / a0;
		f->a1 = a1 / a0;
		f->a2 = a2 / a0;
		eq_active = 1;
	}

	eq_coeff_sample_rate = sample_rate;
	eq_dirty = false;
	eq_update_auto_headroom(sample_rate);
	if (reset_state) {
		eq_reset_state();
		limiter_reset_state();
		limiter_update_coefficients(sample_rate);
	}
}

static inline float eq_process_biquad(float x, eq_biquad_t *f, int channel) {
	float *z1 = &f->z1[channel];
	float *z2 = &f->z2[channel];
	float y = (f->b0 * x) + *z1;
	*z1 = (f->b1 * x) - (f->a1 * y) + *z2;
	*z2 = (f->b2 * x) - (f->a2 * y);
	return y;
}

static inline void eq_process_frame(float *frame) {
	if (!eq_enabled || !eq_active) return;
	for (int c = 0; c < PCM_SPEAKERS; c++) {
		for (int i = 0; i < EQ_BAND_COUNT; i++) frame[c] = eq_process_biquad(frame[c], &eq_bands[i], c);
	}
}

static inline void limiter_process(float *frame, int channels) {
	// Shifting phases or crossfeed bass boost can raise the peaks of a loud master.
	if ((!eq_enabled || !eq_active) && !tempo_engaged && !bs2b_is_active(&bs2b)) return;

	if (current_sample_rate > 0 && limiter_coeff_sample_rate != current_sample_rate) {
		limiter_update_coefficients(current_sample_rate);
	}

	float peak = 0.0f;
	for (int c = 0; c < channels; c++) peak = fmaxf(peak, fabsf(frame[c]));
	float target_gain = 1.0f;
	if (peak > LIMITER_THRESHOLD) {
		target_gain = LIMITER_THRESHOLD / (peak + 1e-20f);
	}

	if (target_gain < limiter_gain) {
		limiter_gain = target_gain + (limiter_attack_coeff * (limiter_gain - target_gain));
	} else {
		limiter_gain = target_gain + (limiter_release_coeff * (limiter_gain - target_gain));
	}

	if (!isfinite(limiter_gain) || limiter_gain <= 0.0f) limiter_gain = 1.0f;

	for (int c = 0; c < channels; c++) frame[c] *= limiter_gain;

	// final guard against any possible hard clipping
	for (int c = 0; c < channels; c++) {
		if (frame[c] > 1.0f) frame[c] = 1.0f;
		else if (frame[c] < -1.0f) frame[c] = -1.0f;
	}
}

// Output side of the direct DSD path. Fills up to max_bytes of the device
// buffer in the negotiated layout and returns how many bytes were written.
// Nothing here touches volume, ReplayGain, the EQ or the fades: a DSD stream
// has to reach the DAC bit for bit or it is just noise.
int get_dsd_audio(int max_bytes, void *dest, int interleave, int bitorder_lsb) {
	int group = interleave < 0 ? -interleave : interleave;
	if (group < 1) group = 1;

	buffer_lock();

	int channels = dsd_info.channels > 0 ? dsd_info.channels : 2;
	int frame = group * channels;  // bytes emitted per group of source bytes
	if ((mode == PLAYING || mode == ENDING) && (pre_roll_waiting_format || pre_roll_remaining > 0)) {
		int bytes = max_bytes;
		if (!pre_roll_waiting_format) {
			int64_t groups = (pre_roll_remaining + group - 1) / group;
			if (groups < max_bytes / frame) bytes = (int) groups * frame;
			pre_roll_remaining -= bytes / channels;
			if (pre_roll_remaining < 0) pre_roll_remaining = 0;
		}
		memset(dest, 0x69, bytes);
		buffer_unlock();
		return bytes;
	}
	int available = dsd_buff_fill();
	int want_groups = max_bytes / frame;
	int have_groups = available / group;
	int groups = want_groups < have_groups ? want_groups : have_groups;

	if (groups <= 0 || (mode != PLAYING && mode != ENDING)) {
		buffer_unlock();
		// Silence in DSD is an alternating bit pattern, not zeroes. Zeroes
		// would be a DC offset that some DACs reproduce as a thump.
		memset(dest, 0x69, max_bytes);
		return max_bytes;
	}

	int bytes_per_channel = groups * group;
	int written = dsd_pack((unsigned char *) dest, bytes_per_channel, channels, interleave, bitorder_lsb);

	dsd_low = (dsd_low + bytes_per_channel) % DSD_BUFF_SIZE;
	dsd_bytes_played += bytes_per_channel;

	// Out of buffered audio and the file is finished, so wind the track up
	if (dsd_buff_fill() == 0 && mode == PLAYING
			&& dsd_info.data_pos / dsd_info.channels >= dsd_info.sample_bytes) {
		mode = ENDING;
	}

	buffer_unlock();
	return written;
}

// Reads the next ring frame without consuming it.
static void ring_peek(float *frame, uint16_t *mask) {
	if (reset_set && reset_set_byte == low) {
		reset_set = false;
		position_count = reset_set_value;
		heard_reset_hit = true;
		heard_reset_to = reset_set_value;
	}
	rg_update_boundary();
	for (int c = 0; c < PCM_SPEAKERS; c++) frame[c] = pcm_buffer[c][low];
	*mask = pcm_mask[low];
	playing_kbps = (int) pcm_kbps[low];
}

static void ring_advance() {
	low++;
	buff_cycle();
	position_count++;
}

// The tempo stage when engaged, otherwise the ring.
static bool source_peek(float *frame, uint16_t *mask) {
	if (playback_tempo != 1.0f && !tempo_engaged) {
		tempo_reset(&tempo, sample_rate_out);
		tempo_engaged = true;
	}
	if (tempo_engaged) {
		tempo.rate = playback_tempo;
		// Back at normal tempo: play out what the stage holds, then bypass it.
		// At a rate of 1 it still reshapes the audio, so it can't just stay.
		if (playback_tempo == 1.0f && !tempo.finishing && !tempo.drained) tempo_finish(&tempo);
	}
	if (!tempo_engaged) {
		if (get_buff_fill() <= 0) return false;
		ring_peek(frame, mask);
		return true;
	}
	if (tempo.drained) {
		// A late gapless queue may arrive after the old track's tail has played.
		if (get_buff_fill() <= 0) return false;
		tempo_engaged = playback_tempo != 1.0f;
		if (!tempo_engaged) {
			ring_peek(frame, mask);
			return true;
		}
		tempo_reset(&tempo, sample_rate_out);
	}
	while (tempo_wants_input(&tempo) && get_buff_fill() > 0) {
		float input[PCM_SPEAKERS];
		uint16_t input_mask;
		ring_peek(input, &input_mask);
		tempo_push(&tempo, input, input_mask);
		ring_advance();
	}
	if (mode == ENDING && tempo_wants_input(&tempo)) tempo_finish(&tempo);
	if (tempo_peek(&tempo, frame, mask)) return true;
	// Just played out: go on from the ring in this same callback, not a gap
	return tempo.drained ? source_peek(frame, mask) : false;
}

static void source_advance() {
	if (tempo_engaged) tempo_advance(&tempo);
	else ring_advance();
}

static bool read_playback_frame(float *frame, uint16_t *mask) {
	if (playback_speed != 1.0f && speed_src != NULL) speed_engaged = true;
	while (true) {
		// Back at normal speed: play out the filter's tail, then bypass it
		bool releasing = speed_engaged && playback_speed == 1.0f;
		if (releasing && !speed_tail) {
			src_reset(speed_src);
			speed_engaged = speed_eof = releasing = false;
		}
		float input[PCM_SPEAKERS] = {0};
		bool has_input = !speed_eof && !releasing && source_peek(input, &speed_mask);
		if (!has_input && !(speed_engaged && speed_tail)) return false;
		if (!speed_engaged) {
			memcpy(frame, input, sizeof(input));
			*mask = speed_mask;
			source_advance();
			return true;
		}
		// The ring is already at the device rate; this ratio only changes speed.
		SRC_DATA transfer = {
			.data_in = input, .data_out = frame,
			.input_frames = has_input ? 1 : 0, .output_frames = 1,
			.src_ratio = 1.0 / playback_speed,
			.end_of_input = speed_eof || releasing || (mode == ENDING && !has_input),
		};
		if (src_process(speed_src, &transfer) != 0) {
			speed_tail = false;
			return false;
		}
		if (transfer.end_of_input && transfer.input_frames_used == transfer.input_frames) speed_eof = true;
		if (transfer.input_frames_used > 0) {
			source_advance();
			speed_tail = true;
		}
		if (transfer.output_frames_gen > 0) {
			*mask = speed_mask;
			return true;
		}
		if (transfer.input_frames_used == 0) {
			if (speed_eof) {
				// A late gapless queue may arrive while the old filter tail drains.
				src_reset(speed_src);
				speed_eof = false;
				speed_tail = false;
				speed_engaged = playback_speed != 1.0f;
				if (get_buff_fill() > 0) continue;
			}
			if (mode == ENDING) speed_tail = false;
			return false;
		}
	}
}

// Heard position. Each output callback sets callback_present_ns to when the
// first frame it asks for will reach the listener; get_audio records that
// against the positions it played, so get_heard_position_ms() can say what is
// audible at any moment, between callbacks too.
typedef struct {
	int64_t start_ns;  // first recorded frame heard
	int64_t end_ns;    // last recorded frame finished
	int pos_start;
	int pos_end;
} heard_anchor;
#define HEARD_ANCHORS 32
static heard_anchor heard_ring[HEARD_ANCHORS];
static int heard_next = 0;
static int heard_count = 0;
static int64_t callback_present_ns = 0;          // Output thread only
static volatile int64_t output_latency_ns = -1;  // Callback to heard, for reporting

static inline int64_t mono_ns(void) {
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (int64_t) ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

// Under buffer_lock. Forget what the old output played, e.g. once it has
// drained before the device is reopened at another rate. Its anchors would
// otherwise report the old track's end, scaled to the new rate, until the new
// stream's first callback.
static void heard_clear(void) {
	heard_count = 0;
	heard_next = 0;
}

// Under buffer_lock. Output frames [out_start, out_end) of this callback played
// positions pos_start to pos_end.
static void heard_note(int out_start, int out_end, int pos_start, int pos_end) {
	if (callback_present_ns == 0 || out_end <= out_start || current_sample_rate <= 0) return;
	double frame_ns = 1e9 / current_sample_rate;
	// Frames held by the tempo stage were counted but aren't in this output
	int held = tempo_engaged ? tempo_lookahead(&tempo) : 0;
	heard_anchor *a = &heard_ring[heard_next];
	a->start_ns = callback_present_ns + (int64_t) (out_start * frame_ns);
	a->end_ns = callback_present_ns + (int64_t) (out_end * frame_ns);
	a->pos_start = pos_start - held;
	a->pos_end = pos_end - held;
	heard_next = (heard_next + 1) % HEARD_ANCHORS;
	if (heard_count < HEARD_ANCHORS) heard_count++;
}

int get_audio(int max_frames, float* buff) {
		if (max_frames <= 0) return 0;
		int b = 0;

		buffer_lock();
		int heard_out_start = 0;
		int heard_pos_start = position_count;
		int channels = output_mixer.channels;
		memset(buff, 0, max_frames * channels * sizeof(float));
		if (mode == RAMP_DOWN && (pre_roll_waiting_format || pre_roll_remaining > 0)) {
			gate = 0;
			buffer_unlock();
			return max_frames;
		}
		if ((mode == PLAYING || mode == ENDING) && (pre_roll_waiting_format || pre_roll_remaining > 0)) {
			if (pre_roll_waiting_format) {
				buffer_unlock();
				return max_frames;
			}
			b = pre_roll_remaining < max_frames ? (int) pre_roll_remaining : max_frames;
			pre_roll_remaining -= b;
			heard_out_start = b;
			if (b == max_frames) {
				buffer_unlock();
				return max_frames;
			}
		}

		// No log_msg in here: it takes the GIL, which can stall the device
		// callback. The main loop logs these flags instead.
		if (buffering == 1 && get_buff_fill() > config_min_buffer) {
			buffering = 0;
			log_buffering_done = 1;
		}

		// Streams can't be waited on the way a local file can, so an
		// underrun means pausing to re-buffer. FEED is radio, which has no
		// decoder of its own to report a stall.
		if (get_buff_fill() < 10 && (is_url(loaded_target_file) || codec == FEED || loaded_target_growing)) {

			if (mode == PLAYING) {
				if (buffering == 0) log_buffering_start = 1;
				buffering = 1;
			} else buffering = 0;
		}

		// Don't let a buffering wait hold up draining/stopping
		if (buffering == 1 && mode != PLAYING) buffering = 0;


//		if (get_buff_fill() < max && mode == PLAYING && decoder_allocated == 1) {
//			//log_msg(LOG_WARNING, "pa: Buffer underrun");
//		}

		// Put fade buffer back
		if (mode == PLAYING && fade_fill > 0 && get_buff_fill() < max_frames && !fade_lockout) {
			//pthread_mutex_lock(&buffer_mutex);
			int i = 0;
			while (fade_position < fade_fill) {
				float cross = fade_position / (float) fade_fill;
				float cross_i = 1.0 - cross;
				for (int c = 0; c < PCM_SPEAKERS; c++) pcm_buffer[c][high] = fade_buffer[c][fade_position] * cross_i;
				pcm_mask[high] = fade_mask[fade_position];
				pcm_kbps[high] = fade_kbps[fade_position];
				fade_position++;
				high++;
				i++;
				if (i >= max_frames) break;
			}
			buff_cycle();
			log_fade_putback += i;
			if (fade_position == fade_fill) {
				fade_fill = 0;
				fade_position = 0;
			}
			//pthread_mutex_unlock(&buffer_mutex);
		}

		if (mode == PAUSED || (mode == PLAYING && pending_output_fill() == 0)) {

		}
		// Process decoded audio data and send out
		else if ((mode == PLAYING || mode == RAMP_DOWN || mode == ENDING) && pending_output_fill() > 0 && buffering == 0) {

			//pthread_mutex_lock(&buffer_mutex);
			if (eq_enabled && current_sample_rate > 0 && (eq_dirty || eq_coeff_sample_rate != current_sample_rate)) {
				eq_rebuild_coefficients(current_sample_rate);
			}

			peak_roll_l = 0;
			peak_roll_r = 0;

			//log_msg(LOG_INFO, "pa: Buffer is at %d", buff_filled);

			// Fill the out buffer...
			while (pending_output_fill() > 0) {


				// Truncate data if gate is closed anyway
				if (mode == RAMP_DOWN && gate == 0) break;

//				if (want_sample_rate > 0 && sample_change_byte == buff_base) {
//					//log_msg(LOG_INFO, "pa: Set new sample rate");
//					connect_pulse();
//					break;
//				}

				float frame[PCM_SPEAKERS];
				uint16_t mask;
				int pos_before = position_count;
				heard_reset_hit = false;
				if (!read_playback_frame(frame, &mask)) break;
				if (heard_reset_hit) {
					// Seek or track change lands on this frame
					heard_note(heard_out_start, b, heard_pos_start, pos_before);
					heard_out_start = b;
					heard_pos_start = heard_reset_to;
				}
				playing_mask = mask;
				for (int c = 0; c < PCM_SPEAKERS; c++) source_peaks[c] = fmaxf(source_peaks[c], fabsf(frame[c]));

				// Ramp control ---
				if (mode == RAMP_DOWN) {
					gate -= ramp_step(current_sample_rate, 5);
					if (gate < 0) gate = 0;
				}

				if (gate < 1 && mode == PLAYING) {
					gate += ramp_step(current_sample_rate, 5);
					if (gate > 1) gate = 1;
				}

				// Volume control ---
				if (volume_want > volume_on) {
					volume_on += ramp_step(current_sample_rate, volume_ramp_speed);

					if (volume_on > volume_want) {
						volume_on = volume_want;
					}
				}

				if (volume_want < volume_on) {
					volume_on -= ramp_step(current_sample_rate, volume_ramp_speed);

					if (volume_on < volume_want) {
						volume_on = volume_want;
					}
				}

				rg_apply_live_correction(frame);
				eq_process_frame(frame);
				if (eq_enabled && eq_active && !rg_compressor_enabled) {
					for (int c = 0; c < PCM_SPEAKERS; c++) frame[c] *= eq_headroom_gain;
				}
				float analysis[2];
				pcm_mixer_process(&analysis_mixer, frame, mask, analysis);
				if (fabsf(analysis[0]) > peak_roll_l) peak_roll_l = fabsf(analysis[0]);
				if (fabsf(analysis[1]) > peak_roll_r) peak_roll_r = fabsf(analysis[1]);
				if (vis_side_fill + 2 < VIS_SIDE_MAX) {
					vis_side_buffer[vis_side_fill++] = analysis[0];
					vis_side_buffer[vis_side_fill++] = analysis[1];
				}
				float out[PCM_MAX_CHANNELS];
				pcm_mixer_process(&output_mixer, frame, mask, out);
				float final_vol = powf(gate * volume_on, config_volume_power);
				for (int c = 0; c < channels; c++) out[c] *= final_vol;
				bs2b_process_frame(&bs2b, out, channels, current_sample_rate);
				rg_compressor_process(out, channels);
				limiter_process(out, channels);
				for (int c = 0; c < channels; c++) output_peaks[c] = fmaxf(output_peaks[c], fabsf(out[c]));
				memcpy(buff + b * channels, out, channels * sizeof(float));
				b++;

				if (b >= max_frames) break; // Buffer is now full
			}



			if (b > 0) {
				heard_note(heard_out_start, b, heard_pos_start, position_count);
				if (peak_roll_l > peak_l) peak_l = peak_roll_l;
				if (peak_roll_r > peak_r) peak_r = peak_roll_r;
				if (mode == PLAYING && b < max_frames) {
					log_short_frames += max_frames - b;
					log_short_calls++;
				}
				buffer_unlock();
				return b;

			} // sent data

		} // close if data
		if (mode == PLAYING) {
			log_short_frames += max_frames;
			log_short_calls++;
		}
		buffer_unlock();
		return max_frames;
}

#ifdef PIPE
	static void on_process(void *userdata) {
		//struct pw_stream *stream = userdata;
		struct pw_buffer *buffer;
		struct spa_buffer *buf;
		struct spa_data *data;
		uint32_t frames;
		const uint32_t stride = sizeof(float) * output_mixer.channels;


		if ((buffer = pw_stream_dequeue_buffer(global_stream)) == NULL)
			return;

		struct pw_time time;
		spa_zero(time);
		bool timed = pw_stream_get_time_n(global_stream, &time, sizeof(time)) == 0 && time.rate.num == 1 && time.rate.denom > 0;
		if (timed) {
			device_rate = (int) time.rate.denom;
		}
		// When this buffer's first frame is heard: the graph's delay to the
		// device (filters included) from the cycle time, then what is already
		// queued in the stream and held in its resampler, at our rate
		int64_t now = mono_ns();
		if (timed && time.now > 0 && sample_rate_out > 0) {
			int64_t delay_ns = time.delay * 1000000000LL / time.rate.denom;
			int64_t waiting = (int64_t) time.queued;
			#if PW_CHECK_VERSION(0, 3, 50)
				waiting += (int64_t) time.buffered;
			#endif
			int64_t present = time.now + delay_ns + waiting * 1000000000LL / sample_rate_out;
			// A report from an earlier cycle can trail now; don't place it before now
			if (present < now) present = now;
			callback_present_ns = present;
			output_latency_ns = present - now;
		} else {
			callback_present_ns = 0;
		}

		buf = buffer->buffer;
		data = &buf->datas[0];

		if (pipe_dsd_streaming) {
			// Raw DSD: bytes, not frames, and nothing may be applied to them
			uint32_t max = data->maxsize;
			int group = pipe_dsd_interleave < 0 ? -pipe_dsd_interleave : pipe_dsd_interleave;
			int channels = dsd_info.channels > 0 ? dsd_info.channels : 2;
			uint32_t unit = (uint32_t) (group * channels);
			if (buffer->requested > 0 && buffer->requested * unit < max) {
				max = (uint32_t) buffer->requested * unit;
			}
			max -= max % unit;
			data->chunk->offset = 0;
			data->chunk->stride = (int32_t) unit;
			data->chunk->size = (uint32_t) get_dsd_audio(
				(int) max, data->data, pipe_dsd_interleave, pipe_dsd_lsb);
			pw_stream_queue_buffer(global_stream, buffer);
			return;
		}

		// `requested` is the number of source frames wanted by PipeWire's
		// resampler, not a guarantee that the mapped buffer is that large.
		// Respect the actual capacity or high-rate streams can advance our
		// position counter for frames that do not fit in the output buffer.
		frames = data->maxsize / stride;
		if (buffer->requested > 0 && buffer->requested < frames) {
			frames = buffer->requested;
		}

		if (frames > 0) {
			get_audio(frames, data->data);
			data->chunk->size = frames * stride;
		} else {
			data->chunk->size = 0;
		}
		data->chunk->offset = 0;
		data->chunk->stride = stride;
		buffer->size = data->chunk->size / stride;
		pw_stream_queue_buffer(global_stream, buffer);

	}

	static void on_stream_state_changed(
		void *data,
		enum pw_stream_state old,
		enum pw_stream_state state,
		const char *error) {
		if (
			state == PW_STREAM_STATE_ERROR ||
			state == PW_STREAM_STATE_UNCONNECTED) {
			// Ignore the transient disconnect we trigger ourselves during a
			// rate switch; only a genuine, unexpected drop means we're lost.
			if (pipe_expecting_disconnect) return;
			if (dsd_active && !pipe_dsd_streaming) {
				// The sink would not take a DSD stream. Most likely the DAC
				// has no native DSD, or another app is holding the device in
				// PCM mode. Give up on direct output and let the track play
				// as PCM instead of failing outright.
				log_msg(LOG_ERROR, "ph: Device refused a direct DSD stream (%s), falling back to PCM",
					error ? error : "no error");
				dsd_runtime_disabled = 1;
				dsd_negotiation_failed = 1;
			}
			log_msg(LOG_ERROR, "PipeWire stream lost (%s)", error ? error : "no error");
			pulse_connected = false;
		}
		pipe_refresh_route();
	}

	// Volume and channel volumes on our own stream, such as a per-app slider
	// in pavucontrol, which audioconvert applies to our samples
	static void on_control_info(void *data, uint32_t id, const struct pw_stream_control *control) {
		static int volume_unity = 1, channels_unity = 1;
		if (control == NULL || (id != SPA_PROP_volume && id != SPA_PROP_channelVolumes)) return;
		int unity = 1;
		for (uint32_t i = 0; i < control->n_values; i++) if (control->values[i] != 1.0f) unity = 0;
		if (id == SPA_PROP_volume) volume_unity = unity;
		else channels_unity = unity;
		pthread_mutex_lock(&pipe_devices_mutex);
		pipe_stream_volume_unity = volume_unity && channels_unity;
		pthread_mutex_unlock(&pipe_devices_mutex);
		pipe_refresh_route();
	}

	// PipeWire tells us the format it actually negotiated here. The requested
	// rate is only a preference; the graph may settle on something else. Track
	// the real value in sample_rate_out so the internal resampler bridges any
	// residual gap instead of pump_decode spinning trying to force a match.
	static void pipe_apply_output_rate(int rate) {
		if (rate <= 0 || (rate == sample_rate_out && rate == current_sample_rate)) return;

		buffer_lock();
		if (current_sample_rate > 0 && current_sample_rate != rate && position_count > 0) {
			position_count = (int) (position_count * ((double) rate / current_sample_rate));
		}
		if (current_sample_rate != rate) heard_clear();
		sample_rate_out = rate;
		current_sample_rate = rate;
		arm_pre_roll(rate);
		buffer_unlock();
	}

	static void on_param_changed(void *userdata, uint32_t id, const struct spa_pod *param) {
		if (param == NULL || id != SPA_PARAM_Format) return;

		uint32_t media_type, media_subtype;
		if (spa_format_parse(param, &media_type, &media_subtype) < 0) return;
		if (media_type != SPA_MEDIA_TYPE_audio) return;

		if (media_subtype == SPA_MEDIA_SUBTYPE_dsd) {
			struct spa_audio_info_dsd dsd = { 0 };
			if (spa_format_audio_dsd_parse(param, &dsd) < 0) {
				log_msg(LOG_ERROR, "ph: Could not parse negotiated DSD format");
				return;
			}
			// interleave 0 means one plane per channel, which needs a
			// multi-plane buffer this output stage does not fill. No ALSA DSD
			// format asks for it, but honouring it wrongly would send the
			// device noise, so refuse and let the track fall back to PCM.
			if (dsd.interleave == 0) {
				log_msg(LOG_ERROR, "ph: Device negotiated planar DSD, which is unsupported");
				dsd_runtime_disabled = 1;
				dsd_negotiation_failed = 1;
				return;
			}
			pipe_dsd_interleave = dsd.interleave;
			pipe_dsd_lsb = (dsd.bitorder == SPA_PARAM_BITORDER_lsb) ? 1 : 0;
			pipe_dsd_streaming = 1;
			buffer_lock();
			if (pre_roll_waiting_format) arm_pre_roll(dsd.rate);
			pre_roll_waiting_format = false;
			buffer_unlock();
			// The DSD rate is in bytes per second, which is what we already
			// clock the decoder at, so there is nothing to re-rate here
			log_msg(LOG_INFO, "ph: PipeWire negotiated DSD, %u B/s, %u ch, interleave %d, %s first",
				dsd.rate, dsd.channels, pipe_dsd_interleave, pipe_dsd_lsb ? "lsb" : "msb");
			return;
		}

		pipe_dsd_streaming = 0;
		if (media_subtype != SPA_MEDIA_SUBTYPE_raw) return;

		struct spa_audio_info_raw info = { 0 };
		if (spa_format_audio_raw_parse(param, &info) < 0) return;
		int map[PCM_MAX_CHANNELS];
		if (info.channels > PCM_MAX_CHANNELS || info.channels == 0) {
			log_msg(LOG_ERROR, "ph: Unsupported negotiated PCM channel count %u", info.channels);
			pw_stream_set_active(global_stream, false);
			return;
		}
		for (uint32_t c = 0; c < info.channels; c++) map[c] = pcm_from_spa(info.position[c]);
		if (pcm_valid_layout(info.channels, map)) {
			buffer_lock();
			pcm_mixer_set_layout(&output_mixer, info.channels, map);
			buffer_unlock();
		}

		if (info.rate > 0 && (
			(int) info.rate != sample_rate_out ||
			(int) info.rate != current_sample_rate
		)) {
			if ((int) info.rate != sample_rate_out) {
				log_msg(LOG_INFO, "ph: PipeWire negotiated samplerate %u", info.rate);
			}
			pipe_apply_output_rate(info.rate);
		}
		buffer_lock();
		if (pre_roll_waiting_format) arm_pre_roll(info.rate);
		pre_roll_waiting_format = false;
		buffer_unlock();
	}

	static const struct pw_stream_events stream_events = {
		PW_VERSION_STREAM_EVENTS,
		.process = on_process,
		.state_changed = on_stream_state_changed,
		.control_info = on_control_info,
		.param_changed = on_param_changed,
	};

	#define PIPE_READY_TIMEOUT_MS 5000

	// The thread gave up, typically because no PipeWire server is running.
	// Flag it so nothing waits on the device list or invokes on a dead loop.
	static void *pipe_thread_failed(void *thread_id) {
		pw_running = false;
		enum_done = -1;
		return thread_id;
	}

	// Wait for the PipeWire thread's initial device list. Returns 1 when ready.
	static int pipe_wait_ready() {
		for (int waited = 0; enum_done == 0 && waited < PIPE_READY_TIMEOUT_MS; waited += 10) usleep(10000);
		return enum_done == 1;
	}

	// A blocking invoke never returns if the loop is not running
	static int pipe_invoke(spa_invoke_func_t func) {
		if (!pw_running) return -EPIPE;
		return pw_loop_invoke(pw_main_loop_get_loop(loop), func, SPA_ID_INVALID, NULL, 0, true, NULL);
	}

	void *pipewire_main_loop_thread(void *thread_id) {

		pw_running = true;
		log_msg(LOG_INFO, "Begin Pipewire init...");
		pw_init(NULL, NULL);

		loop = pw_main_loop_new(NULL /* properties */);
		if (loop == NULL) {
			log_msg(LOG_ERROR, "Error: Failed to create main loop");
			return pipe_thread_failed(thread_id);
		}

		context = pw_context_new(
			pw_main_loop_get_loop(loop),
			NULL /* properties */,
			0 /* user_data size */);
		if (context == NULL) {
			log_msg(LOG_ERROR, "Error: Failed to create context");
			return pipe_thread_failed(thread_id);
		}

		core = pw_context_connect(
			context,
			NULL /* properties */,
			0 /* user_data size */);
		if (core == NULL) {
			log_msg(LOG_ERROR, "Error: Failed to connect to PipeWire");
			return pipe_thread_failed(thread_id);
		}

		registry = pw_core_get_registry(core, PW_VERSION_REGISTRY,
						0 /* user_data size */);
		if (registry == NULL) {
			log_msg(LOG_ERROR, "Error: Failed to get registry");
			return pipe_thread_failed(thread_id);
		}

		spa_zero(registry_listener);
		int res;
		res = pw_registry_add_listener(registry, &registry_listener, &registry_events, NULL);

		if (res < 0) {
			log_msg(LOG_ERROR, "Error: Failed to add registry listener: %s", spa_strerror(res));
			return pipe_thread_failed(thread_id);
		}

		res = pw_core_add_listener(core, &core_listener, &core_events, NULL);
		if (res < 0) {
			log_msg(LOG_ERROR, "Error: Failed to add core listener: %s", spa_strerror(res));
			return pipe_thread_failed(thread_id);
		}
		pw_core_sync(core, PW_ID_CORE, 0);


		global_stream = pw_stream_new_simple(
			pw_main_loop_get_loop(loop),
			"Tauon",
			pw_properties_new(
				PW_KEY_MEDIA_TYPE, "Audio",
				PW_KEY_MEDIA_CATEGORY, "Playback",
				PW_KEY_MEDIA_ROLE, "Music",
				NULL),
			&stream_events,
			NULL
		);
		if (global_stream == NULL) {
			log_msg(LOG_ERROR, "Error: Failed to create stream");
			return pipe_thread_failed(thread_id);
		}
		//log_msg(LOG_INFO, "Run pipewire main loop...");
		res = pw_main_loop_run(loop);

		if (res < 0) {
			log_msg(LOG_ERROR, "Error: Main loop run failed: %s", spa_strerror(res));
			return pipe_thread_failed(thread_id);
		}


		if (registry) {
			pw_proxy_destroy((struct pw_proxy*)registry);
		}
		if (core) {
			spa_hook_remove(&core_listener);
			pw_core_disconnect(core);
		}
		if (global_stream) {
			pw_stream_destroy(global_stream);
		}
		if (context) {
			pw_context_destroy(context);
		}
		if (loop) {
			pw_main_loop_destroy(loop);
		}
		pw_deinit();
		//log_msg(LOG_INFO, "Exit pipewire main loop");
		pw_running = false;
		return thread_id;
	}
#endif


#ifdef MINI
	static int pcm_from_ma(ma_channel channel) {
		switch (channel) {
			case MA_CHANNEL_FRONT_LEFT: return PCM_FL;
			case MA_CHANNEL_FRONT_RIGHT: return PCM_FR;
			case MA_CHANNEL_FRONT_CENTER: return PCM_FC;
			case MA_CHANNEL_LFE: return PCM_LFE;
			case MA_CHANNEL_BACK_LEFT: return PCM_RL;
			case MA_CHANNEL_BACK_RIGHT: return PCM_RR;
			case MA_CHANNEL_SIDE_LEFT: return PCM_SL;
			case MA_CHANNEL_SIDE_RIGHT: return PCM_SR;
			case MA_CHANNEL_BACK_CENTER: return PCM_RC;
			case MA_CHANNEL_MONO: return PCM_MONO;
			default: return PCM_UNKNOWN;
		}
	}
#endif

#ifdef MINI
// Float samples to little endian integers of `bytes` each (1 is unsigned 8
// bit, 3 is packed 24 bit). Scales by a power of two and rounds, so a sample
// decoded from an integer of that size or smaller converts back to exactly
// that integer: the inverse of the decoders' division by 2^(depth-1).
static void pcm_float_to_int(const float *src, void *dst, int count, int bytes) {
	unsigned char *out = dst;
	for (int i = 0; i < count; i++) {
		double x = src[i];
		if (!isfinite(x)) x = 0.0;
		if (bytes == 1) {
			double v = nearbyint(x * 128.0);
			out[i] = (unsigned char) (int) (fmin(fmax(v, -128.0), 127.0) + 128.0);
		} else if (bytes == 2) {
			int16_t v = (int16_t) fmin(fmax(nearbyint(x * 32768.0), -32768.0), 32767.0);
			memcpy(out + i * 2, &v, 2);
		} else if (bytes == 3) {
			int32_t v = (int32_t) fmin(fmax(nearbyint(x * 8388608.0), -8388608.0), 8388607.0);
			out[i * 3] = (unsigned char) (v & 0xFF);
			out[i * 3 + 1] = (unsigned char) ((v >> 8) & 0xFF);
			out[i * 3 + 2] = (unsigned char) ((v >> 16) & 0xFF);
		} else {
			int32_t v = (int32_t) fmin(fmax(nearbyint(x * 2147483648.0), -2147483648.0), 2147483647.0);
			memcpy(out + i * 4, &v, 4);
		}
	}
}

	// Callback to heard, worked out off the audio thread (see mini_refresh_latency)
	static volatile int64_t mini_latency_ns = -1;
	static int64_t mini_latency_checked_ns = 0;

	// Bytes per sample when the device takes integers; 0 when it takes float.
	// miniaudio's own float to integer conversion scales by 2^(n-1) - 1 and
	// truncates, which moves nearly every sample by one step, so we open the
	// device in its native format and convert here instead.
	static int mini_int_bytes = 0;
	static int mini_device_bits = 0;  // significant bits the device format holds
	#define MINI_SCRATCH_FRAMES 4096
	static float mini_scratch[MINI_SCRATCH_FRAMES * PCM_MAX_CHANNELS];

	void data_callback(ma_device* pDevice, void* pOutput, const void* pInput, ma_uint32 frameCount) {
		int64_t latency = mini_latency_ns;
		callback_present_ns = latency >= 0 ? mono_ns() + latency : 0;
		output_latency_ns = latency;
		if (mini_int_bytes == 0) {
			get_audio(frameCount, pOutput);
			return;
		}
		int channels = (int) pDevice->playback.channels;
		unsigned char *out = pOutput;
		ma_uint32 done = 0;
		while (done < frameCount) {
			int frames = (int) (frameCount - done);
			if (frames > MINI_SCRATCH_FRAMES) frames = MINI_SCRATCH_FRAMES;
			get_audio(frames, mini_scratch);
			pcm_float_to_int(mini_scratch, out + (size_t) done * channels * mini_int_bytes,
				frames * channels, mini_int_bytes);
			done += (ma_uint32) frames;
		}
	}

	void notification_callback(const ma_device_notification* pNotification) {
		if (pNotification->type == ma_device_notification_type_stopped) {
			device_stopped = true;
			signaled_device_unavailable = false;
		}
	}

	ma_device_info* pPlaybackDeviceInfos;
	ma_uint32 playbackDeviceCount = 0;
	int mini_requested_rate = 0;
	ma_result result;
	ma_context context;
	int context_allocated = 0;
	ma_uint32 iDevice;

	int initiate_ma_context() {
		if (context_allocated == 0) {
			if (ma_context_init(NULL, 0, NULL, &context) != MA_SUCCESS) {
				log_msg(LOG_ERROR, "Failed to initialize context.");
				return -1;
			}
			context_allocated = 1;
		}
		return 1;
	}

	void my_log_callback(void* pUserData, ma_uint32 level, const char* pMessage) {
		log_msg(LOG_INFO, "Log [%u]: %s", level, pMessage);
		// Additional logic for handling log messages can be added here
	}

	#if defined(MA_HAS_COREAUDIO)
	// Frames from the IOProc to the listener, as the device reports them: the IO
	// buffer, the safety offset, the device's own latency (large on Bluetooth)
	// and its output stream's. -1 if the device won't say.
	static int64_t coreaudio_latency_ns(void) {
		ma_AudioObjectGetPropertyData_proc get = (ma_AudioObjectGetPropertyData_proc) context.coreaudio.AudioObjectGetPropertyData;
		ma_AudioObjectGetPropertyDataSize_proc get_size = (ma_AudioObjectGetPropertyDataSize_proc) context.coreaudio.AudioObjectGetPropertyDataSize;
		AudioObjectID id = (AudioObjectID) device.coreaudio.deviceObjectIDPlayback;
		if (get == NULL || id == 0) return -1;

		AudioObjectPropertyAddress prop = {0, kAudioObjectPropertyScopeOutput, AUDIO_OBJECT_PROPERTY_ELEMENT};
		const AudioObjectPropertySelector parts[] = {
			kAudioDevicePropertyBufferFrameSize, kAudioDevicePropertySafetyOffset, kAudioDevicePropertyLatency,
		};
		UInt32 frames = 0;
		for (size_t i = 0; i < sizeof(parts) / sizeof(parts[0]); i++) {
			UInt32 value = 0;
			UInt32 size = sizeof(value);
			prop.mSelector = parts[i];
			if (get(id, &prop, 0, NULL, &size, &value) != noErr) {
				if (parts[i] == kAudioDevicePropertyBufferFrameSize) return -1;
				continue;
			}
			frames += value;
		}

		prop.mSelector = kAudioDevicePropertyStreams;
		UInt32 size = 0;
		if (get_size != NULL && get_size(id, &prop, 0, NULL, &size) == noErr && size >= sizeof(AudioStreamID)) {
			AudioStreamID streams[16];
			if (size > sizeof(streams)) size = sizeof(streams);
			if (get(id, &prop, 0, NULL, &size, streams) == noErr && size >= sizeof(AudioStreamID)) {
				AudioObjectPropertyAddress stream_prop = {kAudioStreamPropertyLatency, kAudioObjectPropertyScopeGlobal, AUDIO_OBJECT_PROPERTY_ELEMENT};
				UInt32 value = 0;
				UInt32 value_size = sizeof(value);
				if (get(streams[0], &stream_prop, 0, NULL, &value_size, &value) == noErr) frames += value;
			}
		}

		Float64 rate = 0;
		prop.mSelector = kAudioDevicePropertyNominalSampleRate;
		prop.mScope = kAudioObjectPropertyScopeGlobal;
		size = sizeof(rate);
		if (get(id, &prop, 0, NULL, &size, &rate) != noErr || rate <= 0) rate = device.playback.internalSampleRate;
		if (rate <= 0) return -1;
		return (int64_t) (frames * 1e9 / rate);
	}
	#endif

	// Not called from the audio thread: CoreAudio queries can block
	static void mini_refresh_latency(void) {
		if (ma_device_get_state(&device) == ma_device_state_uninitialized) return;
		int64_t latency = -1;
		#if defined(MA_HAS_COREAUDIO)
			if (device.pContext != NULL && device.pContext->backend == ma_backend_coreaudio) latency = coreaudio_latency_ns();
		#endif
		if (latency < 0) {
			// Other backends don't report it. Data handed over waits behind the
			// rest of the device buffer, so take the whole buffer as the estimate.
			ma_uint32 rate = device.playback.internalSampleRate;
			ma_uint32 frames = device.playback.internalPeriodSizeInFrames * device.playback.internalPeriods;
			// On PulseAudio a period is tlength, the whole target buffer
			if (device.pContext != NULL && device.pContext->backend == ma_backend_pulseaudio) {
				frames = device.playback.internalPeriodSizeInFrames;
			}
			if (rate > 0 && frames > 0) latency = (int64_t) ((double) frames * 1e9 / rate);
		}
		mini_latency_ns = latency;
		mini_latency_checked_ns = mono_ns();
	}
#endif

void decode_seek(int abs_ms, int sample_rate) {
	switch (codec) {
		case FLAC:
			pcm_reset_decode();
			flac_seek((uint64_t) sample_rate * abs_ms / 1000);
			break;
		case OPUS:
			pcm_reset_decode();
			op_pcm_seek(opus_dec, (int) sample_rate * (abs_ms / 1000.0));
			samples_decoded = op_pcm_tell(opus_dec);
			break;
		case VORBIS:
			pcm_reset_decode();
			ov_time_seek(&vf, abs_ms / 1000.0);
			vi = *ov_info(&vf, -1);
			sample_rate_src = vi.rate;
			src_channels = vi.channels;
			break;
		case WAVPACK:
			WavpackSeekSample64(wpc, (int64_t) sample_rate * (abs_ms / 1000.0));
			break;
		case DSD_RAW: {
			// Seek by byte. DSF is stored a block at a time per channel, so
			// land on a block boundary or the channels would be skewed.
			int64_t byte = ((int64_t) (dsd_info.rate / 8) * abs_ms) / 1000;
			if (!dsd_info.is_dff && dsd_info.block_size)
				byte -= byte % dsd_info.block_size;
			if (byte < 0) byte = 0;
			if (byte > dsd_info.sample_bytes) byte = dsd_info.sample_bytes;
			// The output callback reads exactly this state, so unlike the
			// other codecs the seek has to be done under the buffer lock or
			// it can hand out bytes from the old position.
			buffer_lock();
			dsd_info.data_pos = byte * dsd_info.channels;
			dsd_bytes_played = byte;
			dsd_buff_reset();
			buffer_unlock();
			break;
		}
		case MPG:
			mpg_choose_seek();
			mpg123_seek(mh, (int) sample_rate * (abs_ms / 1000.0), SEEK_SET);
			break;
		case FFMPEG:
			pcm_reset_decode();
			stop_ffmpeg();
			start_ffmpeg(loaded_target_file, abs_ms);
			break;
		case WAVE:
			wave_seek((int) sample_rate * (abs_ms / 1000.0));
			break;
		case MPT:
			openmpt_module_set_position_seconds(mod, abs_ms / 1000.0);
			break;
		case GME:
			gme_seek(emu, (long) abs_ms);
			break;
	}
}

static void seek_pcm(int milliseconds, bool paused) {
	buffer_lock();
	gate = 0;
	buff_reset();
	fade_fill = fade_position = 0;
	reset_set = false;
	buffer_unlock();
	// FLAC's seek callback appends the target block, so the ring must
	// already be empty. A paused seek retains that block until resume.
	decode_seek(milliseconds, sample_rate_src);
	position_count = (int) ((int64_t) current_sample_rate * milliseconds / 1000);
	mode = paused ? PAUSED : PLAYING;
	command = NONE;
}

#ifdef PIPE
	static int pipe_disconnect(struct spa_loop *loop, bool async, uint32_t seq, const void *_data, size_t size, void *user_data) {
		pipe_dsd_streaming = 0;
		pipe_dsd_requested = 0;
		pipe_dsd_requested_rate = 0;
		// Our own disconnect, not a lost stream or a refused DSD format
		pipe_expecting_disconnect = true;
		int ret = pw_stream_disconnect(global_stream);
		pipe_expecting_disconnect = false;
		return ret;
	}
#endif

int disconnect_pulse() {
	//log_msg(LOG_INFO, "ph: Disconnect Device");

	if (pulse_connected) {
		#ifdef MINI
			ma_device_uninit(&device);
		#endif

		#ifdef PIPE
			pipe_invoke(pipe_disconnect);
		#endif

	}
	pulse_connected = false;
	gate = 0.0;
	return 0;
}

#ifdef PIPE
	static int pipe_exit(
		struct spa_loop *loopo, bool async, uint32_t seq, const void *_data, size_t size, void *user_data
	) {
		pw_main_loop_quit(loop);
		return 0;
	}

	struct pw_stream *global_stream = NULL; // Initialize appropriately

	static int pipe_connect(
		struct spa_loop *loop, bool async, uint32_t seq, const void *_data, size_t size, void *user_data
	) {
		enum pw_stream_state st = pw_stream_get_state(global_stream, NULL);
		if (st != PW_STREAM_STATE_UNCONNECTED) {
			log_msg(LOG_ERROR, "pipe_connect: stream not unconnected (state=%d)", st);
			return -EBUSY;
		}
		struct spa_pod_builder b = { 0 };
		uint8_t buffer[POD_BUFFER_SIZE];
		const struct spa_pod *params[1];
		int ret;

		// Initialize the pod builder
		spa_pod_builder_init(&b, buffer, sizeof(buffer));

		// A fresh connection has negotiated nothing yet. Remember what it is
		// being asked for so pump_decode can tell "still negotiating" apart
		// from "needs a different format".
		pipe_dsd_streaming = 0;
		pipe_dsd_requested = dsd_active ? 1 : 0;
		pipe_dsd_requested_rate = dsd_active ? (int) (dsd_info.rate / 8) : 0;
		pipe_dsd_wait_start_ms = now_ms();

		// Build audio format parameters
		if (dsd_active) {
			// Offer the DSD stream itself. Nothing in the graph can convert
			// DSD, so this only negotiates against a sink whose hardware
			// takes it natively; if it cannot, the connect fails and we fall
			// back to decoding this track as PCM.
			//
			// The rate here is bytes per second, not bits: 352800 is DSD64.
			// interleave and bitorder are left for the device to choose, and
			// whatever it picks is read back in on_param_changed.
			// Mirrors what pw-cat offers: channels, rate and a channel map,
			// with interleave and bitorder left unset so the device picks
			// whatever grouping its hardware actually wants.
			struct spa_audio_info_dsd dsd_info_out;
			spa_zero(dsd_info_out);
			dsd_info_out.channels = (uint32_t) (dsd_info.channels > 0 ? dsd_info.channels : 2);
			dsd_info_out.rate = (uint32_t) (dsd_info.rate / 8);
			if (dsd_info_out.channels == 1) {
				dsd_info_out.position[0] = SPA_AUDIO_CHANNEL_MONO;
			} else {
				dsd_info_out.position[0] = SPA_AUDIO_CHANNEL_FL;
				dsd_info_out.position[1] = SPA_AUDIO_CHANNEL_FR;
			}
			params[0] = spa_format_audio_dsd_build(&b, SPA_PARAM_EnumFormat, &dsd_info_out);
			if (params[0] == NULL) {
				log_msg(LOG_ERROR, "Failed to build DSD format parameters");
				return -EINVAL;
			}
			log_msg(LOG_INFO, "ph: Offering direct DSD, %u bytes/s, %u ch",
				dsd_info_out.rate, dsd_info_out.channels);
		} else {
			pipe_set_pcm_layout();
			struct spa_audio_info_raw pcm_info = {0};
			pcm_info.format = SPA_AUDIO_FORMAT_F32;
			pcm_info.channels = output_mixer.channels;
			pcm_info.rate = pipe_set_samplerate;
			for (uint32_t c = 0; c < pcm_info.channels; c++) pcm_info.position[c] = pcm_to_spa(output_mixer.map[c]);
			params[0] = spa_format_audio_raw_build(&b, SPA_PARAM_EnumFormat, &pcm_info);
			if (params[0] == NULL) {
				log_msg(LOG_ERROR, "Failed to build audio format parameters");
				return -EINVAL;
			}
		}

		// Select the appropriate device
		ssize_t selected_index = -1;

		pthread_mutex_lock(&pipe_devices_mutex);
		for (size_t i = 0; i < pipe_devices.device_count; i++) {
			if (strcmp(pipe_devices.devices[i].description, config_output_sink) == 0) {
				selected_index = i;
				break; // Stop at the first match
			}
		}
		pthread_mutex_unlock(&pipe_devices_mutex);

		// The stream is reused across connects, and pw_stream_update_properties
		// only merges. A NULL value is what removes a key set by an earlier connect.
		char rate_str[32];
		char latency_str[32];
		char target_str[256];
		const char *rate_value = NULL;
		const char *latency_value = NULL;
		const char *target_value = NULL;

		// When avoiding resampling, ask the graph/driver to run at our rate so
		// the device re-clocks instead of resampling us. Without this the format
		// rate alone just gets adapted to the running graph rate. When resampling
		// is allowed, clear it so we don't disturb the shared graph rate.
		// A DSD stream is passthrough, so the sink takes the rate from the
		// negotiated format; pw-cat does not set this either.
		if (!dsd_active && config_resample == 0) {
			snprintf(rate_str, sizeof(rate_str), "1/%d", pipe_set_samplerate);
			rate_value = rate_str;
		}

		// Ask for a quantum of a quarter of the device buffer, the same period
		// the other backends use. Automatic (0) leaves it to the graph default.
		// PipeWire clamps it to its own min/max quantum.
		if (!dsd_active && config_dev_buffer > 0) {
			int latency_rate = pipe_set_samplerate > 0 ? pipe_set_samplerate : 48000;
			int period_ms = config_dev_buffer < 4 ? 1 : config_dev_buffer / 4;
			int quantum = (int) ((int64_t) period_ms * latency_rate / 1000);
			if (quantum < 32) quantum = 32;
			snprintf(latency_str, sizeof(latency_str), "%d/%d", quantum, latency_rate);
			latency_value = latency_str;
			log_msg(LOG_INFO, "ph: Requesting PipeWire quantum %d/%d", quantum, latency_rate);
		}

		// Target the selected device. For the default device leave target.object
		// unset: an empty string makes WirePlumber look for a node with an empty
		// name, which can link us to an unnamed capture stream (#2490).
		if (selected_index != -1) {
			pthread_mutex_lock(&pipe_devices_mutex);
			const char *device_name = pipe_devices.devices[selected_index].name;
			if (device_name && device_name[0]) {
				snprintf(target_str, sizeof(target_str), "%s", device_name);
				target_value = target_str;
			}
			pthread_mutex_unlock(&pipe_devices_mutex);

			if (target_value) {
				log_msg(LOG_INFO, "Selected device index: %zu (%s)", selected_index, target_value);
			} else {
				log_msg(LOG_ERROR, "Selected device has no name, using default device");
			}
		} else {
			log_msg(LOG_INFO, "Using default device.");
		}

		struct spa_dict_item update_items[] = {
			SPA_DICT_ITEM_INIT(PW_KEY_NODE_RATE, rate_value),
			SPA_DICT_ITEM_INIT(PW_KEY_NODE_LATENCY, latency_value),
			SPA_DICT_ITEM_INIT(PW_KEY_TARGET_OBJECT, target_value),
		};
		struct spa_dict update_dict = SPA_DICT_INIT_ARRAY(update_items);
		ret = pw_stream_update_properties(global_stream, &update_dict);
		if (ret < 0) {
			log_msg(LOG_ERROR, "Failed to update stream properties: %d", ret);
			return ret;
		}

		// Connect the stream
		ret = pw_stream_connect(
			global_stream,
			PW_DIRECTION_OUTPUT,
			PW_ID_ANY,
			PW_STREAM_FLAG_AUTOCONNECT |
			PW_STREAM_FLAG_MAP_BUFFERS |
			PW_STREAM_FLAG_RT_PROCESS,
			params, 1);
		if (ret < 0) {
			log_msg(LOG_ERROR, "Failed to connect stream: %d", ret);
			return ret;
		}

		log_msg(LOG_INFO, "Stream connected successfully.");
		return 0; // Success
	}

	static int pipe_update(
		struct spa_loop *loop, bool async, uint32_t seq,
		const void *_data, size_t size, void *user_data) {

			pipe_expecting_disconnect = true;
			pw_stream_disconnect(global_stream);
			int ret = pipe_connect(loop, async, seq, _data, size, user_data);
			pipe_expecting_disconnect = false;
			return ret;
	}
#endif

void connect_pulse() {

	if (pulse_connected) {
		//log_msg(LOG_INFO, "pa: Reconnect");
		disconnect_pulse();
	}
	log_msg(LOG_INFO, "ph: Connect");

	#ifdef MINI
		if (getenv("MA_DEBUG")) {
			ma_result result;
			ma_log logger;

			log_msg(LOG_INFO, "Initialize logger.");

			// Initialize the logger
			result = ma_log_init(NULL, &logger);
			if (result != MA_SUCCESS) {
				log_msg(LOG_ERROR, "Failed to initialize logger.");
				return;
			}

				// Create the log callback structure
			ma_log_callback logCallback = ma_log_callback_init(my_log_callback, NULL);

			// Register the log callback
			result = ma_log_register_callback(&logger, logCallback);
			if (result != MA_SUCCESS) {
				log_msg(LOG_ERROR, "Failed to register log callback.");
				ma_log_uninit(&logger);
				return;
			}
		}

		int n = -1;
		if (strcmp(config_output_sink, "Default") != 0) {
			for (int i = 0; i < playbackDeviceCount; ++i) {
				if (strcmp(pPlaybackDeviceInfos[i].name, config_output_sink) == 0) {
					n = i;
				}
			}
		}

		//log_msg(LOG_INFO, "ph: Connect device\n");

		c_config.pulse.pApplicationName = "Tauon Music Box";
		if (initiate_ma_context() == -1) return;

		result = ma_context_get_devices(&context, &pPlaybackDeviceInfos, &playbackDeviceCount, NULL, NULL);
		if (result != MA_SUCCESS) {
			log_msg(LOG_ERROR, "Failed to retrieve device information.");
			return;
		}

		int set_samplerate = 0;

		if (sample_rate_src > 0) set_samplerate = sample_rate_src;

		ma_device_config config = ma_device_config_init(ma_device_type_playback);
		if (n > -1) config.playback.pDeviceID = &pPlaybackDeviceInfos[n].id;
		config.playback.format   = ma_format_unknown;  // native, so miniaudio does not convert (see data_callback)
		config.playback.channels = config_force_stereo ? 2 : 0;
		#if defined(MA_HAS_PULSEAUDIO) && MA_VERSION_MINOR == 11 && MA_VERSION_REVISION >= 22
			// The stream is opened with a PulseAudio standard map rather than the
			// sink's own. The ALSA family names real surround positions where the
			// default AIFF one has none.
			config.pulse.channelMap = MA_PA_CHANNEL_MAP_ALSA;
		#endif
		config.sampleRate        = set_samplerate;           // Set to 0 to use the device's native sample rate.
		config.dataCallback      = data_callback;   // This function will be called when miniaudio needs more data.
		config.notificationCallback = notification_callback;
		// config_dev_buffer is the whole device buffer, in 4 periods. miniaudio's
		// PulseAudio backend sets tlength (the server's target fill) to a single
		// period, so give it the whole buffer as the period there.
		// 0 is automatic. miniaudio's own PulseAudio default is a ~25 ms tlength,
		// which crackles under load, so automatic means 80 ms here.
		ma_uint32 dev_buffer_ms = config_dev_buffer <= 0 ? 80 : config_dev_buffer < 4 ? 4 : (ma_uint32) config_dev_buffer;
		config.periodSizeInMilliseconds = context.backend == ma_backend_pulseaudio ? dev_buffer_ms : dev_buffer_ms / 4;
		config.periods = 4;
		// Fill exactly what the backend asks for. A fixed-size callback goes
		// through an extra buffer whose fill would add to the latency unseen.
		config.noFixedSizedCallback = MA_TRUE;

		ma_result result;
		ma_channel stereo_map[2] = {MA_CHANNEL_FRONT_LEFT, MA_CHANNEL_FRONT_RIGHT};
		result = ma_device_init(&context, &config, &device);
		if (result != MA_SUCCESS && !config_force_stereo) {
			config.playback.channels = 2;
			config.playback.pChannelMap = stereo_map;
			result = ma_device_init(&context, &config, &device);
		}
		if (result != MA_SUCCESS) {
			log_msg(LOG_ERROR, "ph: Device init error");
			const char* description = ma_result_description(result);
			log_msg(LOG_ERROR, "Result Description: %s", description);
			mode = STOPPED;
			return;  // Failed to initialize the device.
		}

		int channels = device.playback.channels;
		int map[PCM_MAX_CHANNELS];
		if (channels <= PCM_MAX_CHANNELS) {
			for (int c = 0; c < channels; c++) map[c] = pcm_from_ma(device.playback.channelMap[c]);
		}
		if (channels > PCM_MAX_CHANNELS || !pcm_valid_layout(channels, map)) {
			ma_device_uninit(&device);
			config.playback.channels = 2;
			config.playback.pChannelMap = stereo_map;
			result = ma_device_init(&context, &config, &device);
			if (result != MA_SUCCESS) {
				log_msg(LOG_ERROR, "ph: Stereo output fallback failed");
				mode = STOPPED;
				return;
			}
			channels = 2;
			map[0] = PCM_FL;
			map[1] = PCM_FR;
		}
		buffer_lock();
		pcm_mixer_set_layout(&output_mixer, channels, map);
		buffer_unlock();
		log_msg(LOG_INFO, "ph: Connected using %d channels, samplerate %uhz", channels, device.sampleRate);

		sample_rate_out = device.sampleRate;
		device_rate = (int) device.playback.internalSampleRate;
		switch (device.playback.format) {
			case ma_format_u8: mini_int_bytes = 1; mini_device_bits = 8; break;
			case ma_format_s16: mini_int_bytes = 2; mini_device_bits = 16; break;
			case ma_format_s24: mini_int_bytes = 3; mini_device_bits = 24; break;
			case ma_format_s32: mini_int_bytes = 4; mini_device_bits = 32; break;
			default: mini_int_bytes = 0; mini_device_bits = 24; break;  // f32
		}
		log_msg(LOG_INFO, "ph: Device format %s", ma_get_format_name(device.playback.format));
		mini_requested_rate = sample_rate_src;
		mini_refresh_latency();
		log_msg(LOG_INFO, "ph: Output latency %.1f ms", mini_latency_ns >= 0 ? mini_latency_ns / 1e6 : -1.0);
	#endif

	#ifdef PIPE
		if (!pw_running) {
			log_msg(LOG_ERROR, "ph: PipeWire is not available, try the PulseAudio audio stack");
			mode = STOPPED;
			return;
		}
		if (sample_rate_src > 0) pipe_set_samplerate = sample_rate_src;
		log_msg(LOG_INFO, "SET PIPE SAMPLERATE: %d", pipe_set_samplerate);
		sample_rate_out = pipe_set_samplerate;
		// We're connecting fresh at this rate, so it's already satisfied; pump
		// only re-requests when a later track needs a different rate.
		pipe_requested_rate = pipe_set_samplerate;

		// pipe_update used since it has additional guards in case the stream is ERROR but still connected
		// meanwhile, pipe_connect only accepts an unconnected one
		pre_roll_wait_for_format();
		pipe_invoke(pipe_update);
	#endif

	if (decoder_allocated == 1 && current_sample_rate > 0 &&
		sample_rate_out > 0 && position_count > get_buff_fill() &&
		current_sample_rate != sample_rate_out && position_count > 0 && get_buff_fill() > 0) {

		src_reset(src);
		log_msg(LOG_WARNING, "ph: The samplerate changed, rewinding");
		if (!reset_set) {
			decode_seek(position_count / sample_rate_src * 1000, sample_rate_src);
		}

		buff_reset();
	}

	buffer_lock();
	if (current_sample_rate != sample_rate_out) heard_clear();
	current_sample_rate = sample_rate_out;
	#ifdef MINI
		arm_pre_roll(current_sample_rate);
	#endif
	buffer_unlock();

	pulse_connected = true;

}

volatile int stream_loading = 0;  // load_next in progress; loads can block on network I/O

int64_t stream_meta_end = 0;  // bytes of leading metadata (ID3/FLAC blocks) before the audio data

int load_next_inner() {
	// Function to load a file / prepare decoder
	#ifdef WIN64
		free(loaded_target_wpath);
		loaded_target_wpath = utf8_to_wide_path(loaded_target_file);
	#endif

	stop_decoder();
	rg_value_current = rg_value_pending;

	strcpy(loaded_target_file, load_target_file);
	loaded_target_net = load_target_net;
	loaded_target_growing = 0;

	int channels;
	int encoding;
	long rate;
	int e = 0;
	int old_sample_rate = sample_rate_src;
	src_channels = 2;
	decode_kbps = 0;

	bool is_net = loaded_target_net == 1 && is_url(loaded_target_file);

	// For URLs, ignore any query string when looking at the file extension
	static char ext_path[4096];
	strcpy(ext_path, loaded_target_file);
	if (is_net) {
		char *q = strchr(ext_path, '?');
		if (q != NULL) *q = '\0';
	}
	char *ext;
	ext = strrchr(ext_path, '.');

	codec = UNKNOWN;
	current_length_count = 0;
	buffering = 0;
	samples_decoded = 0;
	stream_meta_end = 0;

	if (is_url(loaded_target_file)) buffering = 1;

	buffer_lock();
	rg_byte = high;
	if (get_buff_fill() == 0) {
		rg_output_base = rg_value_current;
		rg_output_correction = 1.0f;
		rg_output_correction_target = 1.0f;
		rg_output_correction_ramp_remaining = 0;
		rg_output_boundary_pending = false;
		rg_compressor_reset_state();
	} else {
		rg_output_pending_base = rg_value_current;
		rg_output_pending_correction = 1.0f;
		rg_output_boundary_pending = true;
	}
	buffer_unlock();

	char peak[35];

	if (strcmp(loaded_target_file, "RAW FEED") == 0) {
		codec = FEED;
		load_target_seek = 0;
		buffer_lock();
//		if (current_sample_rate != sample_rate_out) {
//			sample_change_byte = high;
//			want_sample_rate = config_feed_samplerate;
//		}
		sample_rate_src = config_feed_samplerate;
		src_reset(src);
		buffer_unlock();
		decoder_allocated = 1;
		buffering = 1;
		return 0;
	}

	// If target is a radio/plain url, use FFMPEG
	if (is_url(loaded_target_file) && !is_net) {
		codec = FFMPEG;
		start_ffmpeg(loaded_target_file, load_target_seek);
		load_target_seek = 0;
		buffer_lock();
		if (old_sample_rate != sample_rate_src) {
			src_reset(src);
		}
		buffer_unlock();

		return 0;
	}

	// Open the byte stream. For network targets the Python feeder will
	// notice the new generation and start supplying data.
	if (is_net) {
		if (bs_open_net(loaded_target_file, load_target_kbps) != 0) return 1;
	} else {
		if (bs_open_local(loaded_target_file, load_target_growing != 0) != 0) return 1;
		loaded_target_growing = load_target_growing != 0;
	}

	// We need to identify the file type
	// Peak into file and try to detect signature

	if (bs_read_exact(peak, sizeof(peak)) != sizeof(peak)) {
		log_msg(LOG_ERROR, "pa: Could not read start of file: '%s'", loaded_target_file);
		bs_close();
		return 1;
	}
	load_file_size = (off_t) bs_length();

	if (ext != NULL && (strcmp(ext, ".bin") == 0 || strcmp(ext, ".BIN") == 0)) {
		// Headerless CD image from a CUE sheet; FFmpeg is told its format (#2481)
		codec = FFMPEG;
	} else if (memcmp(peak, "fLaC", 4) == 0) {
		codec = FLAC;
		//log_msg(LOG_INFO, "Detected flac");
	} else if (memcmp(peak, "RIFF", 4) == 0) {
		codec = FFMPEG; //WAVE;
	} else if (memcmp(peak, "OggS", 4) == 0) {
		codec = VORBIS;
		if (peak[28] == 'O' && peak[29] == 'p') codec = OPUS;
	} else if (mpg_frame_bytes((const unsigned char *) peak) >= 0) {
		codec = MPG;
	} else if (memcmp(peak, "\0\0\0\x20" "ftypM4A", 11) == 0) {
		codec = FFMPEG;
		//log_msg(LOG_INFO, "Detected m4a");
	} else if (memcmp(peak, "\0\0\0\x18" "ftypdash", 12) == 0) {
		codec = FFMPEG;
		//log_msg(LOG_INFO, "Detected m4a");
	} else if (memcmp(peak, "\0\0\0\x18" "ftypiso5", 12) == 0) {
		codec = FFMPEG;
		//log_msg(LOG_INFO, "Detected m4a");
	} else if (memcmp(peak, "\x30\x26\xb2\x75\x8e\x66\xcf\x11", 8) == 0) {
		codec = FFMPEG;
		//log_msg(LOG_INFO, "Detected wma");
	} else if (memcmp(peak, "MAC\x20", 4) == 0) {
		codec = FFMPEG;
		//log_msg(LOG_INFO, "Detected ape");
	} else if (memcmp(peak, "TTA1", 4) == 0) {
		codec = FFMPEG;
		//log_msg(LOG_INFO, "Detected tta");
	} else if (memcmp(peak, "wvpk", 4) == 0) {
		codec = WAVPACK;
		log_msg(LOG_INFO, "Detected wavpack");

	} else if (memcmp(peak, "DSD ", 4) == 0) {
		// With direct output the 1 bit stream goes to the device untouched,
		// otherwise FFmpeg decodes it to PCM at an eighth of the DSD bit rate
		codec = dsd_direct_wanted() ? DSD_RAW : FFMPEG;
		log_msg(LOG_INFO, "Detected DSF");
	} else if (memcmp(peak, "FRM8", 4) == 0) {
		codec = dsd_direct_wanted() ? DSD_RAW : FFMPEG;
		log_msg(LOG_INFO, "Detected DSDIFF");
	} else if (memcmp(peak, "\x49\x44\x33", 3) == 0) {
		int id3_size = (peak[6] << 21) | (peak[7] << 14) | (peak[8] << 7) | peak[9];
		codec = MPG;
		stream_meta_end = id3_size + 10;
		// Probing past the ID3 tag for a FLAC marker would mean an extra
		// range request round trip on network streams with large embedded
		// art, so only look when the tag end is near
		if (!is_net || id3_size + 14 < bs_forward_gap()) {
			unsigned char flac_marker[4];
			if (bs_seek_abs(id3_size + 10) == 0 && bs_read_exact(flac_marker, 4) == 4
					&& memcmp(flac_marker, "fLaC", 4) == 0) {
				codec = FLAC;
				log_msg(LOG_INFO, "Detected FLAC with ID3 header\n");
			}
		}
	}
	// A network stream has no extension to fall back on
	int64_t mpg_padding = 0;
	if (codec == UNKNOWN && peak[0] == 0) {
		int64_t start = mpg_find_after_padding();
		if (start > 0) {
			codec = MPG;
			mpg_padding = stream_meta_end = start;
			log_msg(LOG_INFO, "pa: Detected MP3 after %lld bytes of padding", (long long) start);
		}
	}
	bs_seek_abs(0);

	// Fallback to detecting using file extension
	if (codec == UNKNOWN && ext != NULL && (
			strcmp(ext, ".ape") == 0 || strcmp(ext, ".APE") == 0 ||
			strcmp(ext, ".m4a") == 0 || strcmp(ext, ".M4A") == 0 ||
			strcmp(ext, ".mp4") == 0 || strcmp(ext, ".MP4") == 0 ||
			strcmp(ext, ".webm") == 0 || strcmp(ext, ".WEBM") == 0 ||
			strcmp(ext, ".tta") == 0 || strcmp(ext, ".TTA") == 0 ||
			strcmp(ext, ".wma") == 0 || strcmp(ext, ".WMA") == 0 ||
			strcmp(ext, ".dsf") == 0 || strcmp(ext, ".DSF") == 0 ||
			strcmp(ext, ".dff") == 0 || strcmp(ext, ".DFF") == 0
		)
		) codec = FFMPEG;

	if (codec == UNKNOWN && ext != NULL && (
			strcmp(ext, ".xm") == 0 || strcmp(ext, ".XM") == 0 ||
			strcmp(ext, ".s3m") == 0 || strcmp(ext, ".S3M") == 0 ||
			strcmp(ext, ".it") == 0 || strcmp(ext, ".IT") == 0 ||
			strcmp(ext, ".mptm") == 0 || strcmp(ext, ".MPTM") == 0 ||
			strcmp(ext, ".mod") == 0 || strcmp(ext, ".MOD") == 0 ||
			strcmp(ext, ".umx") == 0 || strcmp(ext, ".UMX") == 0 ||
			strcmp(ext, ".okt") == 0 || strcmp(ext, ".OKT") == 0 ||
			strcmp(ext, ".mtm") == 0 || strcmp(ext, ".MTM") == 0 ||
			strcmp(ext, ".far") == 0 || strcmp(ext, ".FAR") == 0 ||
			strcmp(ext, ".wow") == 0 || strcmp(ext, ".WOW") == 0 ||
			strcmp(ext, ".dmf") == 0 || strcmp(ext, ".DMF") == 0 ||
			strcmp(ext, ".med") == 0 || strcmp(ext, ".MED") == 0 ||
			strcmp(ext, ".md2") == 0 || strcmp(ext, ".MD2") == 0 ||
			strcmp(ext, ".ult") == 0 || strcmp(ext, ".ULT") == 0 ||
			strcmp(ext, ".669") == 0
		)
			) codec = MPT;

	if (codec == UNKNOWN && ext != NULL && (
				strcmp(ext, ".spc") == 0 || strcmp(ext, ".SPC") == 0 ||
				strcmp(ext, ".ay") == 0 || strcmp(ext, ".AY") == 0 ||
				strcmp(ext, ".gbs") == 0 || strcmp(ext, ".GBS") == 0 ||
				strcmp(ext, ".gym") == 0 || strcmp(ext, ".GYM") == 0 ||
				strcmp(ext, ".hes") == 0 || strcmp(ext, ".HES") == 0 ||
				strcmp(ext, ".kss") == 0 || strcmp(ext, ".KSS") == 0 ||
				strcmp(ext, ".nsf") == 0 || strcmp(ext, ".NSF") == 0 ||
				strcmp(ext, ".nsfe") == 0 || strcmp(ext, ".NSFE") == 0 ||
				strcmp(ext, ".sap") == 0 || strcmp(ext, ".SAP") == 0 ||
				strcmp(ext, ".vgm") == 0 || strcmp(ext, ".VGM") == 0 ||
				strcmp(ext, ".vgz") == 0 || strcmp(ext, ".VGZ") == 0
				)
			) codec = GME;

	if (codec == UNKNOWN && ext != NULL) {
		if (strcmp(ext, ".flac") == 0 || strcmp(ext, ".FLAC") == 0) {
			codec = FLAC;
		}
		if (strcmp(ext, ".mp3") == 0 || strcmp(ext, ".MP3") == 0) {
			codec = MPG;
		}
		if (strcmp(ext, ".ogg") == 0 || strcmp(ext, ".OGG") == 0 ||
			strcmp(ext, ".oga") == 0 || strcmp(ext, ".OGA") == 0) {
			codec = VORBIS;
		}
		if (strcmp(ext, ".opus") == 0 || strcmp(ext, ".OPUS") == 0) {
			codec = OPUS;
		}
		if (strcmp(ext, ".wv") == 0 || strcmp(ext, ".WV") == 0) {
			codec = WAVPACK;
		}
	}

	if (codec == UNKNOWN || config_always_ffmpeg == 1) {
		codec = FFMPEG;
		log_msg(LOG_INFO, "pa: Decode using FFmpeg\n");
	}

	if (codec == FLAC) {
		// Walk the metadata block headers to find where the audio frames
		// start, so the UI can show the metadata region (embedded art can
		// be large). Only the 4 byte headers are read; block bodies are
		// skipped over.
		int64_t p = stream_meta_end + 4;  // past any ID3 tag and the fLaC marker
		unsigned char bh[4];
		for (int i = 0; i < 64; i++) {
			pthread_mutex_lock(&bs.mut);
			bool needs_restart = bs_needs_restart_locked(p);
			pthread_mutex_unlock(&bs.mut);
			if (is_net && needs_restart) {
				// Reading the next header would need a new range request;
				// this position is already at/near the end of the metadata
				stream_meta_end = p;
				break;
			}
			if (bs_seek_abs(p) != 0 || bs_read_exact(bh, 4) != 4) break;
			int64_t block_len = ((int64_t) bh[1] << 16) | ((int64_t) bh[2] << 8) | (int64_t) bh[3];
			p += 4 + block_len;
			if (bh[0] & 0x80) {  // last-metadata-block flag
				stream_meta_end = p;
				break;
			}
		}
		bs_seek_abs(0);
	}

	// Start decoders
	if (codec == DSD_RAW) {
		// Parse the container ourselves; FFmpeg cannot help here because it
		// only ever hands back PCM. If anything about the file rules out a
		// direct path (DST compression, too many channels, a malformed
		// header) quietly fall back to decoding it as PCM.
		int failed = (memcmp(peak, "FRM8", 4) == 0) ? dsd_open_dff(&dsd_info) : dsd_open_dsf(&dsd_info);
		if (failed) {
			log_msg(LOG_INFO, "pa: Falling back to PCM decode for this DSD file");
			codec = FFMPEG;
		} else if (dsd_alloc()) {
			codec = FFMPEG;
		} else {
			buffer_lock();
			dsd_buff_reset();
			dsd_bytes_played = 0;
			dsd_active = 1;
			// The device is clocked in bytes per second, not bits
			sample_rate_src = (int) (dsd_info.rate / 8);
			src_channels = dsd_info.channels;
			buffer_unlock();

			if (load_target_seek > 0) {
				int64_t byte = ((int64_t) load_target_seek * (dsd_info.rate / 8)) / 1000;
				byte -= byte % (dsd_info.is_dff ? 1 : dsd_info.block_size);
				if (byte < 0) byte = 0;
				if (byte > dsd_info.sample_bytes) byte = dsd_info.sample_bytes;
				dsd_info.data_pos = byte * dsd_info.channels;
				dsd_bytes_played = byte;
			}
			load_target_seek = 0;
			decoder_allocated = 1;
			return 0;
		}
	}

	if (codec == FFMPEG) {
		// FFmpeg reads files and URLs itself
		bs_close();
		start_ffmpeg(loaded_target_file, load_target_seek);
		load_target_seek = 0;
		buffer_lock();
		if (old_sample_rate != sample_rate_src) {
			src_reset(src);
		}
		buffer_unlock();
		if (decoder_allocated == 0) return 1;
		return 0;
	}

	if (codec == GME) {
		sample_rate_src = 48000;
		if (is_net) {
			int64_t data_size = 0;
			unsigned char *data = bs_read_all(&data_size);
			bs_close();
			if (data == NULL) {
				log_msg(LOG_ERROR, "pa: Failed to read GME stream");
				return 1;
			}
			gme_err_t gme_error = gme_open_data(data, (long) data_size, &emu, (long) sample_rate_src);
			free(data);
			if (gme_error != NULL) {
				log_msg(LOG_ERROR, "pa: GME: %s", gme_error);
				return 1;
			}
		} else {
			bs_close();
			gme_open_file(loaded_target_file, &emu, (long) sample_rate_src);
		}
		gme_start_track(emu, subtrack);

		if (load_target_seek > 0) gme_seek(emu, (long) load_target_seek);

		if (old_sample_rate != sample_rate_src) {
			src_reset(src);
		}

		decoder_allocated = 1;

		return 0;
	}

	if (codec == MPT) {
		if (is_net) {
			int64_t data_size = 0;
			unsigned char *data = bs_read_all(&data_size);
			bs_close();
			if (data == NULL) {
				log_msg(LOG_ERROR, "pa: Failed to read MPT stream");
				return 1;
			}
			mod = openmpt_module_create_from_memory2(data, (size_t) data_size, NULL, NULL, NULL, NULL, NULL, NULL, NULL);
			free(data);
		} else {
			bs_close();
			mod_file = uni_fopen(loaded_target_file);
			if (mod_file == NULL) {
				log_msg(LOG_ERROR, "pa: Error opening MPT file: %s", strerror(errno));
				return 1;
			}
			mod = openmpt_module_create2(openmpt_stream_get_file_callbacks2(), mod_file, NULL, NULL, NULL, NULL, NULL, NULL, NULL);
			fclose(mod_file);
		}
		src_channels = 2;

		if (mod == NULL) {
			log_msg(LOG_INFO, "pa: Error creating MPT modules");
			return 1;
		}
		buffer_lock();
		sample_rate_src = 48000;
		current_length_count = openmpt_module_get_duration_seconds(mod) * 48000;

		if (old_sample_rate != sample_rate_src) {
			src_reset(src);
		}

		if (load_target_seek > 0) {
			// log_msg(LOG_INFO, "pa: Start at position %d", load_target_seek);
			openmpt_module_set_position_seconds(mod, load_target_seek / 1000.0);
			reset_set_value = 48000 * (load_target_seek / 1000.0);
			samples_decoded = reset_set_value * 2;
			reset_set = true;
			reset_set_byte = high;
			load_target_seek = 0;
		}
		buffer_unlock();
		decoder_allocated = 1;

		return 0;
	}


	switch (codec) {
		// Unlock the output thread mutex cause loading could take a while?..
		// and we dont wanna interrupt the output for too long.
		//
		case WAVE:
			bs_close();
			if (wave_open(loaded_target_file) != 0) return 1;
			if (load_target_seek > 0) {
				wave_seek((int) wave_samplerate * (load_target_seek / 1000.0));
			}
			buffer_lock();
			if (old_sample_rate != sample_rate_src) {
				src_reset(src);
			}

			if (load_target_seek > 0) {
				reset_set_value = (int) wave_samplerate * (load_target_seek / 1000.0);
				reset_set = true;
				reset_set_byte = high;
				load_target_seek = 0;
			}
			buffer_unlock();
			decoder_allocated = 1;
			return 0;

		case OPUS:
			opus_dec = op_open_callbacks(
				&bs,
				bs_seekable() ? &bs_op_callbacks : &bs_op_callbacks_unseekable,
				NULL, 0, &e);
			decoder_allocated = 1;

			if (e != 0) {
				log_msg(LOG_ERROR, "pa: Error reading ogg file (expecting opus)");
				log_msg(LOG_ERROR, "pa: %d", e);
				log_msg(LOG_ERROR, "pa: %s", loaded_target_file);
			}

			if (e == 0) {
				if (!opus_speaker_layout(op_head(opus_dec, -1))) {
					log_msg(LOG_ERROR, "ph: Unsupported Opus speaker mapping");
					return 1;
				}
				buffer_lock();

				sample_rate_src = 48000;
				src_channels = op_channel_count(opus_dec, -1);

				current_length_count = op_pcm_total(opus_dec, -1);

				if (load_target_seek > 0) {
					// log_msg(LOG_INFO, "pa: Start at position %d", load_target_seek);
					op_pcm_seek(opus_dec, (int) 48000 * (load_target_seek / 1000.0));
					samples_decoded = op_pcm_tell(opus_dec);
					reset_set_value = (int) ((int64_t) load_target_seek * sample_rate_out / 1000);
					reset_set = true;
					reset_set_byte = high;
					load_target_seek = 0;
				}
				buffer_unlock();
				return 0;
			} else {
				decoder_allocated = 0;
				return 1;
			}

			break;
		case VORBIS:
			e = ov_open_callbacks(&bs, &vf, NULL, 0, bs_seekable() ? bs_ov_cb : bs_ov_cb_unseekable);
			decoder_allocated = 1;
			if (e != 0) {
				log_msg(LOG_ERROR, "pa: Error reading ogg file (expecting vorbis)");
				decoder_allocated = 0;

				return 1;
			} else {

				vi = *ov_info(&vf, -1);
				if (vi.channels < 1 || vi.channels > PCM_MAX_CHANNELS) {
					log_msg(LOG_ERROR, "ph: Unsupported Vorbis channel count %d", vi.channels);
					return 1;
				}

				buffer_lock();
				//log_msg(LOG_INFO, "pa: Vorbis samplerate is %lu", vi.rate);

				sample_rate_src = vi.rate;
				src_channels = vi.channels;

				current_length_count = ov_pcm_total(&vf, -1);
				vorbis_duration = ov_time_total(&vf, -1);

				if (load_target_seek > 0) {
					//log_msg(LOG_INFO, "pa: Start at position %d", load_target_seek);
					ov_time_seek(&vf, load_target_seek / 1000.0);
					vi = *ov_info(&vf, -1);
					sample_rate_src = vi.rate;
					src_channels = vi.channels;
					reset_set_value = (int) ((int64_t) load_target_seek * sample_rate_out / 1000);
					reset_set = true;
					reset_set_byte = high;
					load_target_seek = 0;
				}
				buffer_unlock();
				return 0;

			}

			break;
		case FLAC:
			flac_seek_warned = false;
			flac_kbps_pos = 0;
			if (FLAC__stream_decoder_init_stream(
					dec,
					&bs_flac_read,
					&bs_flac_seek,
					&bs_flac_tell,
					&bs_flac_length,
					&bs_flac_eof,
					&f_write,
					&f_meta,
					&f_err,
					0) == FLAC__STREAM_DECODER_INIT_STATUS_OK) {

				decoder_allocated = 1;
				flac_got_rate = 0;
				// Read STREAMINFO before opening output at the source rate.
				if (!FLAC__stream_decoder_process_until_end_of_metadata(dec) || !pcm_source_mask) return 1;
				return 0;

			} else {
				log_msg(LOG_ERROR, "pa: Error initialising FLAC decoder");
				return 1;
			}

			break;

		case WAVPACK: {
			char wv_error[80] = "";
			if (is_net) {
				wpc = WavpackOpenFileInputEx64(&bs_wv_reader, &bs, NULL, wv_error, OPEN_2CH_MAX | OPEN_DSD_AS_PCM, 0);
			} else {
				// Keep the path based open for local files so the .wvc
				// correction file keeps working
				bs_close();
				wpc = WavpackOpenFileInput(loaded_target_file, wv_error, OPEN_WVC | OPEN_2CH_MAX | OPEN_DSD_AS_PCM, 0);
			}
			if (wpc == NULL) {
				log_msg(LOG_ERROR, "pa: Error loading wavpak file (%s)", wv_error);
				return 1;
			}
			src_channels = WavpackGetReducedChannels(wpc);
			sample_rate_src = WavpackGetSampleRate(wpc);
			if (old_sample_rate != sample_rate_src) {
				src_reset(src);
			}
			wp_bit = WavpackGetBitsPerSample(wpc);
			wp_float = 0;
			if (WavpackGetMode(wpc) & MODE_FLOAT) {
				wp_float = 1;
				if (wp_bit != 32) {
					log_msg(LOG_ERROR, "pa: wavpak float mode only supported for 32-bit");
					WavpackCloseFile(wpc);
					return 1;
				}
			} else {
				if (! (wp_bit == 16 || wp_bit == 24 || wp_bit == 32)) {
					log_msg(LOG_ERROR, "pa: wavpak bit depth not supported");
					WavpackCloseFile(wpc);
					return 1;
				}
			}

			current_length_count = WavpackGetNumSamples(wpc);
			decoder_allocated = 1;
			return 0;
		}

		case MPG: {
			// For network streams, stop mpg123 from seeking to the end of the
			// file to read the ID3v1 tag on open. That end-seek makes the byte
			// stream abandon the in-progress linear download, fetch the last
			// 128 bytes, then restart the whole download from 0 - roughly
			// doubling start-up time. We don't use mpg123's ID3 anyway.
			// Over the network a seek past what has been read is estimated from the
			// bitrate or the Xing table (FUZZY), so it becomes one range request.
			// Otherwise mpg123 reads every frame up to the target, which on a slow or
			// stalled connection can take as long as the download itself.
			// Not peeking at the end leaves mpg123 taking the stream as unseekable:
			// forward seeks read every frame up to the target, backward seeks fail.
			// FORCE_SEEKABLE undoes that.
			if (is_net) {
				mpg123_param(mh, MPG123_ADD_FLAGS, MPG123_NO_PEEK_END | MPG123_FORCE_SEEKABLE, 0);
			} else {
				mpg123_param(mh, MPG123_REMOVE_FLAGS, MPG123_NO_PEEK_END | MPG123_FORCE_SEEKABLE | MPG123_FUZZY, 0);
			}
			// mpg123 gives up looking for the first frame after 1024 bytes by default;
			// reset it each load, as the retry below lifts the limit
			mpg123_param(mh, MPG123_RESYNC_LIMIT, 1024 + (long) mpg_padding, 0.0);
			mpg_has_toc = false;
			mpg_min_kbps = mpg_max_kbps = 0;
			int ret = mpg123_open_handle(mh, &bs);
			if (ret != MPG123_OK) {
				log_msg(
					LOG_ERROR,
					"ph: mpg123_open failed for '%s': %s",
					loaded_target_file,
					mpg123_strerror(mh)
				);
				return 1;
			}
			decoder_allocated = 1;

			// NO_PEEK_END leaves the file size unknown; supply it so length
			// estimation and time seeking still work
			if (is_net) {
				int64_t fsz = bs_length();
				if (fsz > 0) mpg123_set_filesize(mh, (off_t) fsz);
			}

			ret = mpg123_getformat(mh, &rate, &channels, &encoding);
			if (ret != MPG123_OK) {
				log_msg(
					LOG_WARNING,
					"pa: mpg123_getformat failed for '%s': %s",
					loaded_target_file,
					mpg123_strerror(mh)
				);
				log_msg(LOG_WARNING, "ph: Attempting to find valid frames across the entire file...");
				// Change resync limit to go through the entire file instead of just first 1KB
				// This allows us to play weird polyglot or otherwise semi-broken files
				mpg123_param(mh, MPG123_RESYNC_LIMIT, -1, 0.0);
				ret = mpg123_getformat(mh, &rate, &channels, &encoding);
				if (ret != MPG123_OK) {
					log_msg(
						LOG_ERROR,
						"ph: mpg123_open failed again for '%s': %s",
						loaded_target_file,
						mpg123_strerror(mh)
					);
					return 1;
				}
			}
			// Scanning reads the whole file for an exact length, so only do
			// it when all of the data is already on disk
			if (!is_net && !loaded_target_growing) mpg123_scan(mh);
			if (is_net) {
				// The tag sits in the first frame, which mpg123 has just read, so this
				// is already buffered
				int64_t here = bs_tell();
				unsigned char head[256];
				if (bs_seek_abs(stream_meta_end) == 0) {
					int n = bs_read_exact(head, sizeof(head));
					for (int i = 0; i + 4 <= n && !mpg_has_toc; i++) {
						mpg_has_toc = memcmp(head + i, "Xing", 4) == 0 || memcmp(head + i, "Info", 4) == 0
							|| memcmp(head + i, "VBRI", 4) == 0;
					}
				}
				bs_seek_abs(here);
				mpg_choose_seek();
			}
			//log_msg(LOG_INFO, "pa: %lu. / %d. / %d", rate, channels, encoding);

			buffer_lock();

			sample_rate_src = rate;
			src_channels = channels;
			if (old_sample_rate != sample_rate_src) {
				src_reset(src);
			}
			off_t mpg_length = mpg123_length(mh);
			current_length_count = mpg_length > 0 ? (unsigned int) mpg_length : 0;

			if (encoding == MPG123_ENC_SIGNED_16) {
				if (load_target_seek > 0) {
					//log_msg(LOG_INFO, "pa: Start at position %d", load_target_seek);
					mpg123_seek(mh, (int) rate * (load_target_seek / 1000.0), SEEK_SET);
					reset_set_value = mpg123_tell(mh);
					reset_set = true;
					reset_set_byte = high;
					load_target_seek = 0;
				}
				buffer_unlock();
				return 0;
			} else {
				// Pretty much every MP3 ive tried is S16, so we might not have
				// to worry about this.
				log_msg(LOG_ERROR, "ph: encoding format not supported!");
				buffer_unlock();
				return 1;
			}

			break;
		}
	}
	return 1;
}

int load_next() {
	played_out = false;
	stream_loading = 1;
	int r = load_next_inner();
	stream_loading = 0;
	return r;
}

void end() {
	// Call when buffer has run out or otherwise ready to stop and flush.
	// Leaves any pending command alone, a seek can arrive as the buffer drains.
	stop_decoder();
	buffer_lock();
	mode = STOPPED;
	played_out = false;
	buff_reset();
	pre_roll_remaining = 0;
	pre_roll_waiting_format = false;
	buffering = 0;
	buffer_unlock();
}

void decoder_eos() {
	// Call once current decode steam has run out
	//log_msg(LOG_INFO, "pa: End of stream");
	// A gapless handover swaps decoders while the buffer keeps playing, which
	// the direct DSD path cannot do: its ring still holds audio for this track
	// and the next file may need a different stream format entirely. Drain and
	// stop instead. The player normally avoids queueing across a DSD track at
	// all, so this is a backstop.
	if (dsd_active) {
		mode = ENDING;
		return;
	}
	if (pcm_decoder() && pcm_resampling) {
		buffer_lock();
		pcm_draining = true;
		bool ok = pcm_drain_pending();
		buffer_unlock();
		if (!ok) pcm_resampling = pcm_draining = false;
		if (pcm_draining) return;
	}
	if (next_ready == 1) {
		//log_msg(LOG_INFO, "pa: Read next gapless");
		int result = load_next();
		if (result == 1) {
			result_status = FAILURE;
		}
		buffer_lock();
		next_ready = 0;
		reset_set_value = 0;
		reset_set = true;
		reset_set_byte = high;
		buffer_unlock();

	} else mode = ENDING;
}

void stop_out() {
	if (out_thread_running) {
		called_to_stop_device = true;
		#ifdef MINI
			ma_device_stop(&device);
		#endif
		out_thread_running = false;
	}
	disconnect_pulse();
}

void start_out() {
	if (!pulse_connected) connect_pulse();
	if (!pulse_connected) return;

	if (!out_thread_running) {
		called_to_stop_device = false;
		device_stopped = false;
		#ifdef MINI
			ma_device_start(&device);
		#endif
		out_thread_running = true;

		#ifdef PIPE

		#endif
	}
}

void pump_decode() {
	// Here we get data from the decoders to fill the main buffer

	#ifdef MINI
	if (config_resample == 0 && sample_rate_out != sample_rate_src && mini_requested_rate != sample_rate_src) {
		if (get_buff_fill() > 0) {
			return;
		}
		log_msg(LOG_ERROR, "ph: Pump wrong samplerate");
		stop_out();
		fade_fill = 0;
		fade_position = 0;
		reset_set_value = 0;
		buff_reset();
		start_out();
		if (!pulse_connected) return;
		src_reset(src);
		src_reset(pcm_src);
	}
	#endif

	#ifdef PIPE
	// Moving between PCM and raw DSD changes the stream format, not just its
	// rate, so the stream has to be torn down and reconnected. The comparison
	// is against what the live connection was asked to carry rather than what
	// it negotiated: the answer arrives asynchronously, and comparing against
	// the result would tear the stream down again on every pass while the
	// device was still making up its mind.
	int dsd_want_rate = dsd_active ? (int) (dsd_info.rate / 8) : 0;
	if ((dsd_active != 0) != pipe_dsd_requested
			|| (dsd_active && dsd_want_rate != pipe_dsd_requested_rate)) {
		// Let anything already queued play out before changing format
		if (get_buff_fill() > 0) return;
		log_msg(LOG_INFO, "ph: Reconnecting output for %s", dsd_active ? "direct DSD" : "PCM");
		fade_fill = 0;
		fade_position = 0;
		reset_set_value = 0;
		reset_set = false;
		buff_reset();
		buffer_lock();
		heard_clear();
		buffer_unlock();
		if (dsd_active) {
			pipe_set_samplerate = dsd_want_rate;
			// Nothing about the PCM rate survives the switch, so make sure the
			// rate request below fires again on the way back
			pipe_requested_rate = 0;
		} else {
			pipe_requested_rate = sample_rate_src;
			pipe_set_samplerate = sample_rate_src;
			pipe_apply_output_rate(sample_rate_src);
		}
		pre_roll_wait_for_format();
		pipe_invoke(pipe_update);
		return;
	}

	// Direct DSD was offered but the device has not answered yet. It either
	// accepts the format or drops the stream; if it does neither, give up
	// after a moment rather than sitting on a silent stream indefinitely.
	// dsd_runtime_disabled is the signal here, not dsd_negotiation_failed,
	// which is a one-shot latch the UI consumes and clears.
	if (dsd_active && !pipe_dsd_streaming) {
		if (dsd_runtime_disabled || now_ms() - pipe_dsd_wait_start_ms >= DSD_NEGOTIATE_TIMEOUT_MS) {
			if (!dsd_runtime_disabled) {
				log_msg(LOG_ERROR, "ph: Device never accepted the direct DSD stream, falling back to PCM");
				dsd_runtime_disabled = 1;
				dsd_negotiation_failed = 1;
			}
			// Read the position while the DSD path still owns it, so playback
			// resumes where it left off rather than from the start
			int resume_ms = get_position_ms();
			stop_decoder();  // clears dsd_active and closes the byte stream
			load_target_seek = resume_ms;
			// dsd_runtime_disabled is set, so this comes back as FFMPEG, and
			// the block above brings the stream back up as PCM next pass
			if (load_next() != 0) {
				log_msg(LOG_ERROR, "ph: PCM fallback reload failed");
				mode = STOPPED;
			}
			return;
		}
		// Still negotiating. Fall through and keep filling the DSD ring so
		// playback can start the moment the device answers.
	}

	// Re-clock the device to the track's native rate once per rate. If the
	// device honours it, on_param_changed leaves sample_rate_out == src and we
	// pass through untouched; if it can't, sample_rate_out reflects the real
	// negotiated rate and the internal resampler covers the gap. Either way we
	// don't request the same rate again, so we never spin here.
	if (!dsd_active && config_resample == 0 && sample_rate_src > 0
		&& pipe_requested_rate != sample_rate_src) {
		if (get_buff_fill() > 0) {
			return;
		}
		log_msg(LOG_INFO, "ph: Requesting device samplerate %d", sample_rate_src);
		fade_fill = 0;
		fade_position = 0;
		reset_set_value = 0;
		buff_reset();
		buffer_lock();
		heard_clear();
		buffer_unlock();
		pipe_requested_rate = sample_rate_src;
		pipe_set_samplerate = sample_rate_src;
		// The buffer is empty here, so move both audio generation and position
		// timing to the new rate. on_param_changed corrects both if negotiation
		// settles on a different rate.
		pre_roll_wait_for_format();
		pipe_apply_output_rate(sample_rate_src);
		pipe_invoke(pipe_update);
	}
	#endif

	if (pcm_decoder() && (pcm_pending_frames > 0 || pcm_draining || pcm_next_frames > 0)) {
		buffer_lock();
		if (!pcm_draining && pcm_next_frames > 0) pcm_activate_block();
		bool ok = pcm_drain_pending();
		buffer_unlock();
		if (!ok) {
			pcm_reset_decode();
			mode = ENDING;
			return;
		}
		return;
	}

	if (codec == WAVE) {
		int result;
		buffer_lock();
		result = wave_decode(1024 * 2);
		buffer_unlock();
		if (result == 1) decoder_eos();

	} else if (codec == MPT) {
		int count;
		count = openmpt_module_read_interleaved_stereo(mod, 48000, 4096, temp16l);
		if (count == 0) {
			decoder_eos();
		} else {
			buffer_lock();
			read_to_buffer_s16int(temp16l, count * 2);
			samples_decoded += count * 2;
			buffer_unlock();
		}

	} else if (codec == GME) {
		if (emu != NULL) {
			gme_play(emu, 1024, temp16l);

			buffer_lock();
			read_to_buffer_s16int(temp16l, 1024);
			samples_decoded += 1024;
			buffer_unlock();

			if (gme_track_ended(emu)) decoder_eos();
		}


	} else if (codec == FLAC) {
		// FLAC decoding
		if (dec != NULL) {
			switch (FLAC__stream_decoder_get_state(dec)) {
				case FLAC__STREAM_DECODER_END_OF_STREAM:
				// Fatal states; process_single() would make no further
				// progress (aborted happens when a stream is cancelled)
				case FLAC__STREAM_DECODER_ABORTED:
				case FLAC__STREAM_DECODER_SEEK_ERROR:
				case FLAC__STREAM_DECODER_MEMORY_ALLOCATION_ERROR:
					decoder_eos();
					break;

				default:
					FLAC__stream_decoder_process_single(dec);
					flac_measure_kbps();

			}

			if (load_target_seek > 0 && flac_got_rate == 1) {
				int seek_ms = load_target_seek;
				buffer_lock();
				reset_set = true;
				reset_set_byte = high;
				reset_set_value = (int) ((int64_t) seek_ms * sample_rate_out / 1000);
				load_target_seek = 0;
				buffer_unlock();
				src_reset(pcm_src);
				// Seeking invokes f_write for the remainder of the target block.
				flac_seek((uint64_t) sample_rate_src * seek_ms / 1000);
			}
		} else decoder_eos();

	} else if (codec == OPUS) {
		if (opus_dec != NULL) {
			int link;
			int done = op_read_float(opus_dec, opus_buffer, sizeof(opus_buffer) / sizeof(float), &link);
			if (done == OP_HOLE) return;

			if (done > 0) {
				const OpusHead *head = op_head(opus_dec, link);
				if (!opus_speaker_layout(head)) {
					log_msg(LOG_ERROR, "ph: Unsupported Opus speaker mapping");
					decoder_eos();
					return;
				}
				int channels = head->channel_count;
				const int *map = pcm_vorbis_layout[channels];
				opus_int32 bitrate = op_bitrate_instant(opus_dec);
				if (bitrate > 0) decode_kbps = bitrate / 1000;
				buffer_lock();
				memset(pcm_in, 0, done * PCM_SPEAKERS * sizeof(float));
				for (int f = 0; f < done; f++) {
					for (int c = 0; c < channels; c++) pcm_store_sample(f, c, map, opus_buffer[f * channels + c]);
				}
				bool ok = pcm_queue_block(done, 48000, channels, map);
				samples_decoded = op_pcm_tell(opus_dec);
				buffer_unlock();
				if (!ok) {
					pcm_reset_decode();
					mode = ENDING;
				}
			}
			if (done == 0) {

				// Check if file was appended to... (a local cache file that
				// is still downloading). The stream producer re-stats on EOF,
				// so a grown bs.file_size signals more data appeared.
				bool growing = bs_growing();
				if (bs.active && !bs.net && load_file_size != (off_t) bs_length()) {
					// While it is being written, wait for a worthwhile amount
					// rather than reopening for every few pages
					if (growing && (int64_t) bs_length() - (int64_t) load_file_size < BS_GROW_AHEAD) return;
					log_msg(LOG_WARNING, "pa: Ogg file size changed!");
					int e = 0;
					bs_seek_abs(0);
					OggOpusFile *new_opus_dec = op_open_callbacks(&bs, &bs_op_callbacks, NULL, 0, &e);
					if (new_opus_dec != NULL && e == 0) {
						op_free(opus_dec);
						opus_dec = new_opus_dec;
						// Reset the size baseline so true EOF can flow to decoder_eos().
						load_file_size = (off_t) bs_length();
						if (op_pcm_seek(opus_dec, samples_decoded) == 0) {
							return;
						}
						log_msg(LOG_WARNING, "pa: Failed to seek reopened Opus stream");
					} else {
						log_msg(LOG_WARNING, "pa: Failed to reopen appended Opus stream (err %d)", e);
					}
					// Try again once more of it has arrived, not on every pass
					if (growing) load_file_size = (off_t) bs_length();
				}
				// Still being written and nothing new yet
				if (growing) return;

				decoder_eos();
			} else if (done < 0) {
				log_msg(LOG_ERROR, "pa: Opus decode error: %d", done);
				decoder_eos();
			}
		}


	} else if (codec == VORBIS) {
		float **samples;
		int stream;
		long done = ov_read_float(&vf, &samples, 5760, &stream);
		if (done == OV_HOLE) return;

		if (done > 0) {
			const vorbis_info *info = ov_info(&vf, stream);
			if (info == NULL || info->channels < 1 || info->channels > PCM_MAX_CHANNELS || info->rate <= 0) {
				log_msg(LOG_ERROR, "ph: Unsupported Vorbis speaker layout");
				decoder_eos();
				return;
			}
			const int *map = pcm_vorbis_layout[info->channels];
			long bitrate = ov_bitrate_instant(&vf);
			if (bitrate > 0) decode_kbps = (int) (bitrate / 1000);
			buffer_lock();
			memset(pcm_in, 0, done * PCM_SPEAKERS * sizeof(float));
			for (int f = 0; f < done; f++) {
				for (int c = 0; c < info->channels; c++) pcm_store_sample(f, c, map, samples[c][f]);
			}
			bool ok = pcm_queue_block(done, info->rate, info->channels, map);
			buffer_unlock();
			if (!ok) {
				pcm_reset_decode();
				mode = ENDING;
			}
		} else if (done < 0) {
			log_msg(LOG_ERROR, "ph: Vorbis decode error: %ld", done);
			decoder_eos();
		}
		if (done == 0) decoder_eos();

	} else if (codec == WAVPACK) {
		if (wpc != NULL) {
			int samples;
			int32_t buffer[4 * 1024 * 2];
			samples = WavpackUnpackSamples(wpc, buffer, 1024);
			double bitrate = WavpackGetInstantBitrate(wpc);
			if (bitrate > 0) decode_kbps = (int) (bitrate / 1000);
			if (samples == 0) {
				// End of file or unrecoverable error
				decoder_eos();
			} else if (wp_float) {
				read_to_buffer_float32_fs(buffer, samples);
			} else if (wp_bit == 16) {
				read_to_buffer_16in32_fs(buffer, samples);
			} else if (wp_bit == 24) {
				read_to_buffer_24in32_fs(buffer, samples);
			} else if (wp_bit == 32) {
				read_to_buffer_32in32_fs(buffer, samples);
			}
			samples_decoded += samples;
		} else decoder_eos();

	} else if (codec == MPG) {
		// MP3 decoding
		if (mh != NULL) {
			size_t done;

			mpg123_read(mh, parse_buffer, 2048 * 2, &done);
			struct mpg123_frameinfo frame_info;
			if (mpg123_info(mh, &frame_info) == MPG123_OK && frame_info.bitrate > 0) {
				decode_kbps = frame_info.bitrate;
				if (mpg_min_kbps == 0 || frame_info.bitrate < mpg_min_kbps) mpg_min_kbps = frame_info.bitrate;
				if (frame_info.bitrate > mpg_max_kbps) mpg_max_kbps = frame_info.bitrate;
			}

			buffer_lock();
			read_to_buffer_char16(parse_buffer, done);
			buffer_unlock();
			if (done == 0) decoder_eos();
		}
	} else if (codec == DSD_RAW) {

		// Takes buffer_mutex itself, only for the copy into the ring
		int got = dsd_fill_buffer();
		// -1 just means the ring is full for now, which is not end of stream
		if (got == 0) decoder_eos();

	} else if (codec == FFMPEG) {

		// Read about 1024 frames at a time; a read blocks until it is full
		int want = ffm_header_done ? 1024 * ffm_channels * 4 : 4096;
		if (want > (int) sizeof(ffm_buffer) - ffm_fill) want = (int) sizeof(ffm_buffer) - ffm_fill;
		int b = 0;
		if (ff_read != NULL) b = ff_read(ffm_buffer + ffm_fill, want);
		else {
			log_msg(LOG_WARNING, "pa: FFmpeg read callback is NULL");
			decoder_eos();
			return;
		}
		if (b < 0) b = 0;
		ffm_fill += b;

		if (!ffm_header_done) {
			int used = ffm_parse_header((const unsigned char *) ffm_buffer, ffm_fill);
			if (used < 0 || (used == 0 && (b == 0 || ffm_fill == (int) sizeof(ffm_buffer)))) {
				log_msg(LOG_ERROR, "pa: FFmpeg did not send a usable WAV header");
				decoder_eos();
				return;
			}
			if (used == 0) return;
			ffm_fill -= used;
			memmove(ffm_buffer, ffm_buffer + used, ffm_fill);
			ffm_header_done = true;
			// At the source's own rate, adopt it before queuing anything, as
			// the native decoders do, so the device re-clocks first and the
			// opening block isn't resampled
			if (config_resample == 0 && ffm_rate != sample_rate_src) {
				buffer_lock();
				src_reset(pcm_src);
				sample_rate_src = ffm_rate;
				buffer_unlock();
				return;
			}
		}

		int frame_bytes = ffm_channels * 4;
		int frames = ffm_fill / frame_bytes;
		if (frames > 0) {
			buffer_lock();
			memset(pcm_in, 0, frames * PCM_SPEAKERS * sizeof(float));
			for (int f = 0; f < frames; f++) {
				for (int c = 0; c < ffm_channels; c++) {
					const unsigned char *p = (const unsigned char *) ffm_buffer + (f * ffm_channels + c) * 4;
					pcm_store_sample(f, c, ffm_map, f32le_to_float(p));
				}
			}
			bool ok = pcm_queue_block(frames, ffm_rate, ffm_channels, ffm_map);
			buffer_unlock();
			ffm_fill -= frames * frame_bytes;
			memmove(ffm_buffer, ffm_buffer + frames * frame_bytes, ffm_fill);
			if (!ok) {
				pcm_reset_decode();
				mode = ENDING;
				return;
			}
		}
		if (b == 0) {
			log_msg(LOG_INFO, "pa: FFmpeg has finished");
			decoder_eos();
		}
	}

}




// ---------------------------------------------------------------------------------------
// Main loop

int main_running = 0;

void *main_loop(void *thread_id) {

	rbuf = (kiss_fft_scalar*)malloc(sizeof(kiss_fft_scalar) * 2048 );
	if (rbuf == NULL) {
		log_msg(LOG_ERROR, "pa: Error allocating memory for rbuf");
		return thread_id;
	}
	cbuf = (kiss_fft_cpx*)malloc(sizeof(kiss_fft_cpx) * (2048/2+1) );
	if (cbuf == NULL) {
		log_msg(LOG_ERROR, "pa: Error allocating memory for cbuf");
		free(rbuf);
		return thread_id;
	}
	ffta = kiss_fftr_alloc(2048 ,0 ,0,0 );
	if (ffta == NULL) {
		log_msg(LOG_ERROR, "pa: Error allocating memory for ffta");
		free(rbuf);
		free(cbuf);
		return thread_id;
	}

	int error = 0;

	int load_result = 0;
	bool using_fade = false;
	int load_prepared = 0;     // target loaded, transition cutover pending
	int preload_waited_ms = 0;
	int64_t underrun_logged_ms = 0;
	int64_t load_started_ms = 0;  // skip timing diagnostics
	bool preload_logged = false;
	int ramp_waited_ms = 0;    // how long we have been waiting for a ramp-down
	int64_t paused_since_ms = 0;  // when the current pause began, 0 when not paused

	// SRC ----------------------------

	// Sized to the stereo common case; pcm_src_ensure() resizes it for other layouts
	pcm_src = src_new(config_resample_quality, 2, &error);
	pcm_src_channels = 2;
	if (pcm_src == NULL) {
		log_msg(LOG_ERROR, "ph: Error creating multichannel SRC state");
		free(rbuf);
		free(cbuf);
		kiss_fftr_free(ffta);
		return thread_id;
	}
	src = src_new(config_resample_quality, 2, &error);
	if (src == NULL) {
		log_msg(LOG_ERROR, "pa: Error creating SRC state");
		src_delete(pcm_src);
		free(rbuf);
		free(cbuf);
		kiss_fftr_free(ffta);
		return thread_id;
	}
	// log_msg(LOG_ERROR, "pa: SRC error code %d", error);
	error = 0;

	// MP3 decoder --------------------------------------------------------------

	mpg123_init();
	mh = mpg123_new(NULL, &error);
	if (!mh) {
		log_msg(LOG_ERROR, "pa: mpg123_new failed: %d", error);
		return thread_id;
	}
	mpg123_param(mh, MPG123_ADD_FLAGS, MPG123_QUIET | MPG123_SKIP_ID3V2, 0);
	mpg123_param(mh, MPG123_RESYNC_LIMIT, 10000, 0);
	mpg123_replace_reader_handle(mh, &bs_mpg_read, &bs_mpg_lseek, NULL);

	// FLAC decoder ----------------------------------------------------------------

	dec = FLAC__stream_decoder_new();

	// ---------------------------------------------

	// PIPEWIRE -----------
	#ifdef PIPE
		log_msg(LOG_INFO, "Start pipewire thread...");
		enum_done = 0;
		if (pthread_create(&pw_thread, NULL, pipewire_main_loop_thread, NULL) != 0) {
				log_msg(LOG_ERROR, "Failed to create Pipewire main loop thread");
				return thread_id;
		}
		log_msg(LOG_INFO, "Done Pipewire prep, wait for ready event...");
		if (pipe_wait_ready()) log_msg(LOG_INFO, "Pipewire load done.");
		else log_msg(LOG_ERROR, "PipeWire is not available, try the PulseAudio audio stack");
	#endif
	//int test1 = 0;
	// Main loop ---------------------------------------------------------------
	while (true) {

		if (log_buffering_start) {
			log_buffering_start = 0;
			log_msg(LOG_INFO, "pa: Buffering...");
		}
		if (log_buffering_done) {
			log_buffering_done = 0;
			log_msg(LOG_INFO, "pa: Buffering -> Playing");
		}
		if ((log_short_calls || log_fade_putback) && now_ms() - underrun_logged_ms >= 250) {
			// The device callback adds to these under the buffer lock
			buffer_lock();
			int frames = log_short_frames, calls = log_short_calls, putback = log_fade_putback;
			log_short_frames = log_short_calls = log_fade_putback = 0;
			buffer_unlock();
			underrun_logged_ms = now_ms();
			log_msg(LOG_INFO, "ph: Output short by %d ms over %d callbacks; %d ms of old-track fade appended",
				frames_to_ms(frames), calls, frames_to_ms(putback));
		}

//		test1++;
//		if (test1 > 650) {
//			log_msg(LOG_INFO, "pa: Status: mode %d, command %d, buffer %d, gate %f", mode, command, get_buff_fill(), gate);
//			test1 = 0;
//		}

		if (device_stopped && !called_to_stop_device && !signaled_device_unavailable) {
			log_msg(LOG_WARNING, "Device was unplugged or became unavailable.");
			on_device_unavailable();
			signaled_device_unavailable = true;
		}
		#ifdef PIPE
			if (pw_need_restart) {
				pw_need_restart = false;

				// Wait for pw thread to actually stop
				if (pw_running) {
					// loop will quit soon because we called pw_main_loop_quit()
					while (pw_running) usleep(10000);
				}

				// Join old thread (safe if it already exited)
				pthread_join(pw_thread, NULL);

				// Reset enumeration readiness
				enum_done = 0;

				// Start fresh thread
				if (pthread_create(&pw_thread, NULL, pipewire_main_loop_thread, NULL) != 0) {
					log_msg(LOG_ERROR, "Failed to restart PipeWire thread");
				} else {
					// Wait for new core sync
					if (!pipe_wait_ready()) log_msg(LOG_ERROR, "PipeWire did not come back");
				}
				if (mode == PLAYING || mode == RAMP_DOWN) {
					log_msg(LOG_ERROR, "Reconnecting output after PipeWire restart");
					start_out();
				}
			}
		#endif

		// A ramp-down only progresses while get_audio() is consuming samples.
		// Track how long we have been waiting for one so a stuck ramp can't
		// wedge the command queue; the gate ramp itself is a few milliseconds.
		if (mode == RAMP_DOWN) ramp_waited_ms += 5;
		else ramp_waited_ms = 0;

		// A long pause lets go of the device. RESUME reconnects via start_out().
		if (mode == PAUSED) {
			if (paused_since_ms == 0) paused_since_ms = now_ms();
			else if (out_thread_running && now_ms() - paused_since_ms > PAUSE_RELEASE_MS) {
				log_msg(LOG_INFO, "ph: Paused for %d s, releasing output device", PAUSE_RELEASE_MS / 1000);
				stop_out();
			}
		} else paused_since_ms = 0;

		// A ramp-down is finished when the gate has closed. With nothing left
		// in the buffer there are no samples to ramp with, so get_audio()
		// would never move the gate and the command would wait forever -- most
		// visibly on radio, where a stalled or ended stream leaves the player
		// in PLAYING with a dry buffer. The timeout covers anything else that
		// stops the gate moving, such as an output device that has gone away.
		bool ramp_settled = (gate == 0 || get_buff_fill() == 0 || ramp_waited_ms > 1000);

		if (command != NONE) {
			if (command == EXIT) {
				break;
			}
			switch (command) {

				case PAUSE:
					if (mode == PLAYING || (dsd_active && mode == ENDING)
							|| (mode == RAMP_DOWN && ramp_settled)) {
						mode = PAUSED;
						//stop_out();
						command = NONE;
					} else if (mode == STOPPED) {
						// The track drained before the pause landed
						command = NONE;
					}
					break;

				case RESUME:
					if (mode == PAUSED) {
						start_out();
						mode = PLAYING;
					}
					command = NONE;
					break;

				case STOP:
					if (mode == STOPPED) {
						played_out = false;
						command = NONE;
					} else if (mode == PLAYING || mode == ENDING) {
						// ENDING can also be reached when a stream is
						// cancelled; ramp down rather than draining it all
						mode = RAMP_DOWN;
					}
					if ((mode == RAMP_DOWN && ramp_settled) || mode == PAUSED
							|| (dsd_active && mode != STOPPED)) {
						end();
						next_ready = 0;
						command = NONE;
					}
					break;

				case START:
				case LOAD:
					// Load/prepare the new target first; already decoded
					// audio of the current track keeps playing out of the
					// main buffer in the meantime
					if (!load_prepared) {
						next_ready = 0;  // queued behind the track being replaced
						load_started_ms = now_ms();
						int left_before = frames_to_ms(get_buff_fill());
						load_result = load_next();
						load_prepared = 1;
						preload_waited_ms = 0;
						preload_logged = false;
						log_msg(LOG_INFO, "ph: Skip load took %lld ms (result %d), old track buffered %d -> %d ms",
							(long long) (now_ms() - load_started_ms), load_result, left_before, frames_to_ms(get_buff_fill()));
					}

					// For network streams, hold the transition until enough
					// data is buffered (or 1.5s passes) so fast connections
					// switch tracks without an audible gap
					if (load_result == 0 && mode == PLAYING && get_buff_fill() > 0
							&& preload_waited_ms < 1500 && !bs_decode_ready()) {
						preload_waited_ms += 5;
						break;
					}
					if (!preload_logged) {
						preload_logged = true;
						log_msg(LOG_INFO, "ph: Skip preload done at %lld ms (waited %d ms), old track buffered %d ms",
							(long long) (now_ms() - load_started_ms), preload_waited_ms, frames_to_ms(get_buff_fill()));
					}

					if (command == START) {
						if (mode == PLAYING) {
							mode = RAMP_DOWN;
						}
						if (mode == RAMP_DOWN && ramp_settled) {
							gate = 0;
							command = LOAD;
						} else break;
					}

					// Prepare for a crossfade if enabled and suitable
					using_fade = false;
					if (load_result == 0 && config_fade_jump == 1 && mode == PLAYING) {
						buffer_lock();
						if (fade_fill > 0) {
							log_msg(LOG_WARNING, "pa: Fade already in progress");
						}
						int l = current_sample_rate * (config_fade_duration / 1000.0);
						int reserve = 0; //current_sample_rate / 10.0;
						if (get_buff_fill() > l) {
							int i = 0;
							int p = low + reserve;
							i = 0;

							while (i < l) {
								for (int c = 0; c < PCM_SPEAKERS; c++) fade_buffer[c][i] = pcm_buffer[c][p];
								fade_mask[i] = pcm_mask[p];
								fade_kbps[i] = pcm_kbps[p];
								i++;
								p++;
								if (p >= watermark) {
									p = 0;
								}
							}
							fade_position = 0;
							//position_count = 0;
							fade_fill = l;
							high = low + reserve;
							using_fade = true;
							fade_lockout = false;
							fade_mini = 0.0;

							// The new track is written from high, under the fade, so
							// its position starts there, not where the fade ends
							reset_set_byte = high;
							if (!reset_set) {
								reset_set = true;
								reset_set_value = 0;
							}

						}
						buffer_unlock();
					}

					log_msg(LOG_INFO, "ph: Skip cut at %lld ms: %s, old track buffered %d ms",
						(long long) (now_ms() - load_started_ms), using_fade ? "crossfade" : "hard cut",
						frames_to_ms(using_fade ? fade_fill : get_buff_fill()));

					if (!using_fade) {
						// Jump immediately
						//log_msg(LOG_INFO, "ph: Jump");
						position_count = 0;
						buff_reset();
						gate = 0;
						sample_change_byte = 0;
						reset_set = true;
						reset_set_byte = 0;
						reset_set_value = 0;
					}

					if (load_result == 0) {
						mode = PLAYING;
						result_status = SUCCESS;
						start_out();
						command = NONE;
					} else {
						log_msg(LOG_ERROR, "ph: Load file failed");
						stop_decoder();  // release any half opened stream
						result_status = FAILURE;
						command = NONE;
						mode = STOPPED;
					}
					load_prepared = 0;

					break;

			} // end switch
		} // end if none


		if (command == SEEK) {
			//log_msg(LOG_INFO, "command is %d, mode is %d, gate is %f, pulse_connected is %d, pw_running is %d", command, mode, gate, pulse_connected, pw_running);
			#ifdef PIPE
				if (!pulse_connected || !pw_running) {
					// No callback means gate won't hit 0 unless we force progress.
					gate = 0;
				}
			#endif
			if ((mode == PLAYING || mode == ENDING) && dsd_active) {
				// The direct DSD path skips the ramp. A 1 bit stream cannot
				// be faded, and nothing would drive the gate to zero anyway
				// since the float buffers stay empty on this path.
				// ENDING is seekable here because the ring buffers seconds of
				// DSD, so a track enters ENDING long before it has played out;
				// refusing would make the whole tail of every track unseekable.
				decode_seek(seek_request_ms, sample_rate_src);
				reset_set = false;
				buffer_lock();
				mode = PLAYING;
				command = NONE;
				buffer_unlock();

			} else if (mode == PLAYING || mode == ENDING) {
				mode = RAMP_DOWN;
			} else if (mode == PAUSED || (mode == RAMP_DOWN && ramp_settled)) {
				seek_pcm(seek_request_ms, mode == PAUSED);
			} else if (mode == STOPPED && played_out && strcmp(loaded_target_file, "RAW FEED") != 0) {
				// The track drained just before the seek arrived, while the
				// player still shows it playing. Its decoder is closed, so
				// reload it at the seek point.
				strcpy(load_target_file, loaded_target_file);
				load_target_net = loaded_target_net;
				load_target_growing = loaded_target_growing;
				load_target_seek = seek_request_ms;
				config_fade_jump = 0;
				command = LOAD;
			} else if (mode != RAMP_DOWN) {
				log_msg(LOG_WARNING, "pa: Seek ignored, playback has stopped");
				command = NONE;
			}

		}

		// Speed and tempo adjustment require PCM, including when a DSD track is paused.
		if (dsd_active && (playback_speed != 1.0f || playback_tempo != 1.0f) && command == NONE
				&& (mode == PLAYING || mode == ENDING || mode == PAUSED)) {
			bool paused = mode == PAUSED;
			int resume_ms = get_position_ms();
			strcpy(load_target_file, loaded_target_file);
			load_target_net = loaded_target_net;
			load_target_growing = loaded_target_growing;
			stop_decoder();
			load_target_seek = resume_ms;
			if (load_next() != 0) mode = STOPPED;
			else mode = paused ? PAUSED : PLAYING;
		}

		// Refill the buffer. Held off while a loaded track waits for its
		// transition cutover, the buffer still holds the previous track then.
		if (mode == PLAYING && codec != FEED && !load_prepared) {
			int idle_pumps = 0;
			while (mode != ENDING) {
				// Stop once the buffer feeding the device has enough in it
				if (dsd_active) {
					if (dsd_buff_space() < DSD_READ_CHUNK) break;
				} else if (get_buff_fill() >= BUFF_SAFE) break;
				// Wait for enough network data so decoding can't block
				// the loop for long; commands stay responsive meanwhile
				if (!(pcm_decoder() && (pcm_pending_frames > 0 || pcm_draining || pcm_next_frames > 0)) && !bs_decode_ready()) break;
				int before = pending_output_fill();
				pump_decode();
				// Headers/metadata produce no PCM, but a decoder that makes
				// no progress at all must not starve command processing
				if (pending_output_fill() == before) {
					idle_pumps++;
					if (idle_pumps > 500) break;
				} else idle_pumps = 0;
			}
		}

		if (mode == ENDING && pending_output_fill() == 0) {
			//log_msg(LOG_INFO, "pa: Buffer ran out at end of track");
			end();
			played_out = true;
		}
		// next() can land just as the buffer runs out, too late for a gapless
		// handover. Load its track normally so it isn't lost.
		if (mode == STOPPED && played_out && next_ready == 1 && command == NONE) command = LOAD;
		if (mode == ENDING && next_ready == 1) {
			//log_msg(LOG_INFO, "pa: Next registered while buffer was draining");
			//log_msg(LOG_INFO, "pa: -- remaining was %d", get_buff_fill());
			mode = PLAYING;
		}

		usleep(5000);
	}

	//log_msg(LOG_INFO, "pa: Cleanup and exit");

	buffer_lock();

	main_running = 0;

	position_count = 0;
	buff_reset();

	//disconnect_pulse();
	if (dec != NULL) FLAC__stream_decoder_finish(dec);
	FLAC__stream_decoder_delete(dec);
	mpg123_delete(mh);
	src_delete(src);
	src_delete(pcm_src);
	speed_src = src_delete(speed_src);
	tempo_free(&tempo);
	tempo_engaged = false;
	free(rbuf);
	free(cbuf);
	kiss_fftr_free(ffta);

	buffer_unlock();

	stop_out();
	disconnect_pulse();
	bs_close();
	free(bs.buf);
	bs.buf = NULL;
	bs.capacity = 0;
	#ifdef MINI
		if (context_allocated == 1) {
			ma_context_uninit(&context);
			context_allocated = 0;
		}
	#endif

	#ifdef PIPE
		pipe_invoke(pipe_exit);
	#endif
	command = NONE;
	log_msg(LOG_INFO, "Exit PHAzOR");
	return thread_id;
}


// ---------------------------------------------------------------------------------------
// Begin exported functions

EXPORT int scan_devices() {
	#ifdef MINI
		if (initiate_ma_context() == -1) return -1;
		result = ma_context_get_devices(&context, &pPlaybackDeviceInfos, &playbackDeviceCount, NULL, NULL);
		if (result != MA_SUCCESS) {
			log_msg(LOG_ERROR, "Failed to retrieve device information.");
			return -2;
		}
		return playbackDeviceCount;
	#endif

	#ifdef PIPE
		pipe_wait_ready();
		return pipe_devices.device_count;
	#endif
}

EXPORT int init() {
	//log_msg(LOG_INFO, "ph: PHAzOR starting up");
	dsd_build_bit_reverse_table();
	if (main_running == 0) {
		main_running = 1;
		pthread_t main_thread_id;
		pthread_create(&main_thread_id, NULL, main_loop, NULL);
	} else log_msg(LOG_ERROR, "ph: Cannot init. Main loop already running!");
	return 0;
}

EXPORT int get_status() {
	return mode;
}

EXPORT int get_result() {
	return result_status;
}

// Whether the last track has played to its end with nothing lined up after it
EXPORT int get_played_out() {
	return mode == STOPPED && played_out && !next_ready && command == NONE;
}

EXPORT int start(char *filename, int start_ms, int fade, float rg) {

	// If a previous load is blocked waiting on (network) data, abort it
	// so the command queue keeps moving
	while (command != NONE || stream_loading) {
		if (stream_loading) bs_cancel();
		usleep(1000);
	}

	result_status = WAITING;

	rg_value_pending = rg;
	config_fade_jump = fade;

	load_target_seek = start_ms;
	strcpy(load_target_file, filename);
	load_target_net = load_target_net_pending;
	load_target_growing = load_target_growing_pending;
	load_target_kbps = load_target_kbps_pending;

	if (mode == PLAYING) {
		if (fade == 1) command = LOAD;
		else command = START;
	} else command = LOAD;

	return 0;
}

EXPORT int next(char *filename, int start_ms, float rg) {

	while (command != NONE) {
		usleep(1000);
	}

	result_status = WAITING;

	if (mode == STOPPED) {
		start(filename, start_ms, 0, rg);
	} else {
		load_target_seek = start_ms;
		strcpy(load_target_file, filename);
		load_target_net = load_target_net_pending;
		load_target_growing = load_target_growing_pending;
		load_target_kbps = load_target_kbps_pending;
		rg_value_pending = rg;
		next_ready = 1;
	}

	return 0;
}

EXPORT int pause() {
	while (command != NONE) {
		usleep(1000);
	}
	if (mode == PAUSED) return 0;
	// The fade is applied in get_audio, which the direct DSD path never
	// reaches, so gate would never fall to zero and the command would wedge.
	// A 1 bit stream cannot be faded anyway, so pause it outright. ENDING is
	// included because the DSD ring holds seconds of audio, putting a track
	// into ENDING long before it is actually over.
	if (out_thread_running && dsd_active && (mode == PLAYING || mode == ENDING)) {
		command = PAUSE;
	} else if (out_thread_running && (mode == PLAYING || mode == ENDING || mode == RAMP_DOWN)) {
		mode = RAMP_DOWN;
		command = PAUSE;
	}

	return 0;
}

EXPORT int resume() {
	while (command != NONE) {
		usleep(1000);
	}
	if (mode == PAUSED) {
		gate = 0;
	}
	command = RESUME;
	return 0;
}

EXPORT int stop() {
	// Abort any blocked load, pre-buffer wait or in-flight network
	// transfers immediately
	while (command != NONE || stream_loading) {
		bs_cancel();
		usleep(1000);
	}
	bs_cancel();
	command = STOP;
	return 0;
}

EXPORT void wait_for_command() {
	while (command != NONE) {
		usleep(1000);
	}
}

EXPORT int seek(int ms_absolute, int flag) {
	while (command != NONE) {
		usleep(1000);
	}

	// This is checked on the Python side, but race conditions can happen,
	// so check again
	//if (mode == ENDING || mode == STOPPED) {
	//	log_msg(LOG_INFO, "command is %d, mode is %d, gate is %f, pulse_connected is %d, pw_running is %d", command, mode, gate, pulse_connected, pw_running);
	//	return 1;
	//}
	config_fast_seek = flag;
	seek_request_ms = ms_absolute;
	command = SEEK;

	return 0;
}

EXPORT int set_volume(int percent) {
	volume_want = percent / 100.0;
	volume_on = percent / 100.0;

	return 0;
}

EXPORT int ramp_volume(int percent, int speed) {
	volume_ramp_speed = speed;
	volume_want = percent / 100.0;
	return 0;
}

EXPORT void replaygain_set_live(float multiplier) {
	if (!isfinite(multiplier) || multiplier <= 0.0f) multiplier = 1.0f;

	buffer_lock();
	float base = rg_output_base;
	if (!isfinite(base) || base <= 0.0f) base = 1.0f;
	rg_output_correction_target = multiplier / base;
	int sample_rate = current_sample_rate > 0 ? current_sample_rate : 44100;
	rg_output_correction_ramp_remaining = sample_rate / 100;
	if (rg_output_correction_ramp_remaining < 1) rg_output_correction_ramp_remaining = 1;
	buffer_unlock();
}

EXPORT void replaygain_set_pending(float multiplier) {
	if (!isfinite(multiplier) || multiplier <= 0.0f) multiplier = 1.0f;

	buffer_lock();
	rg_value_pending = multiplier;
	if (rg_output_boundary_pending) {
		float base = rg_output_pending_base;
		if (!isfinite(base) || base <= 0.0f) base = 1.0f;
		rg_output_pending_correction = multiplier / base;
	}
	buffer_unlock();
}

EXPORT void replaygain_set_compressor(int enabled) {
	buffer_lock();
	// The gain is lowered before the compressor is disabled, so keep
	// compressing until that ramp completes or it clips meanwhile.
	if (enabled) {
		rg_compressor_enabled = 1;
		rg_compressor_disable_pending = 0;
	} else if (rg_compressor_enabled && rg_output_correction_ramp_remaining > 0) {
		rg_compressor_disable_pending = 1;
	} else {
		rg_compressor_enabled = 0;
		rg_compressor_disable_pending = 0;
		rg_compressor_reset_state();
	}
	buffer_unlock();
}

EXPORT int replaygain_get_compressor_active() {
	buffer_lock();
	int active = rg_compressor_active;
	buffer_unlock();
	return active;
}

EXPORT float replaygain_get_compressor_reduction_db() {
	buffer_lock();
	float reduction = 0.0f;
	if (rg_compressor_enabled && isfinite(rg_compressor_gain) && rg_compressor_gain < 1.0f) {
		reduction = 20.0f * log10f(rg_compressor_gain);
	}
	buffer_unlock();
	return reduction;
}

EXPORT void eq_set_enable(int n) {
	buffer_lock();
	eq_enabled = (n != 0);
	eq_dirty = true;
	if (!eq_enabled) {
		eq_headroom_db = 0.0f;
		eq_headroom_gain = 1.0f;
		eq_reset_state();
	}
	limiter_reset_state();
	buffer_unlock();
}

EXPORT void eq_set_band(int band, float gain_db) {
	if (band < 0 || band >= EQ_BAND_COUNT) return;
	if (gain_db > 12.0f) gain_db = 12.0f;
	if (gain_db < -12.0f) gain_db = -12.0f;

	buffer_lock();
	eq_band_gain_db[band] = gain_db;
	eq_dirty = true;
	buffer_unlock();
}

EXPORT void eq_reset() {
	buffer_lock();
	for (int i = 0; i < EQ_BAND_COUNT; i++) {
		eq_band_gain_db[i] = 0.0f;
	}
	eq_dirty = true;
	eq_headroom_db = 0.0f;
	eq_headroom_gain = 1.0f;
	eq_reset_state();
	limiter_reset_state();
	buffer_unlock();
}

EXPORT void bs2b_set_enable(int n) {
	buffer_lock();
	bs2b_state_set_enable(&bs2b, n);
	buffer_unlock();
}

EXPORT void bs2b_set_params(int fcut, float feed_db) {
	buffer_lock();
	bs2b_state_set_params(&bs2b, fcut, feed_db);
	buffer_unlock();
}

EXPORT int get_position_ms() {
	if (dsd_active) {
		// The DSD path never reaches the float buffers, so position comes
		// from the bytes handed to the device rather than position_count
		if (command == START || command == LOAD || dsd_info.rate == 0) return 0;
		return (int) ((dsd_bytes_played / (double) (dsd_info.rate / 8)) * 1000.0);
	}
	if (command != START && command != LOAD && !reset_set && current_sample_rate > 0) {
		// Frames held by the tempo stage were counted but haven't been heard.
		int heard = position_count - (tempo_engaged ? tempo_lookahead(&tempo) : 0);
		if (heard < 0) heard = 0;
		return (int) ((heard / (float) current_sample_rate) * 1000.0);
	} else return 0;
}

// Position the listener is hearing right now, in ms, or -1 when unknown
// (stopped, loading, DSD, or nothing played yet). Unlike get_position_ms,
// which is what has been handed to the device, this allows for the output
// latency and moves smoothly between callbacks.
EXPORT double get_heard_position_ms() {
	#ifdef MINI
		// Devices can change their latency (route changes, Bluetooth), so recheck now and then
		if (mono_ns() - mini_latency_checked_ns > 1000000000LL) mini_refresh_latency();
	#endif
	double result = -1;
	buffer_lock();
	if (mode == STOPPED || command == START || command == LOAD || dsd_active || current_sample_rate <= 0) {
		heard_count = 0;
	} else if (heard_count > 0) {
		int64_t now = mono_ns();
		// The newest record that has started playing, else the oldest
		for (int i = 1; i <= heard_count; i++) {
			heard_anchor *a = &heard_ring[(heard_next - i + HEARD_ANCHORS) % HEARD_ANCHORS];
			if (a->start_ns > now && i < heard_count) continue;
			double pos;
			if (now <= a->start_ns) pos = a->pos_start;
			else if (now >= a->end_ns) pos = a->pos_end;
			else pos = a->pos_start + (a->pos_end - a->pos_start) * (double) (now - a->start_ns) / (double) (a->end_ns - a->start_ns);
			if (pos < 0) pos = 0;
			result = pos * 1000.0 / current_sample_rate;
			break;
		}
	}
	buffer_unlock();
	return result;
}

// Delay from handing audio to the output until it is heard, in ms, or -1 if
// unknown. Measured by PipeWire and CoreAudio; estimated from the buffer size
// on other backends.
EXPORT double get_output_latency_ms() {
	int64_t latency = output_latency_ns;
	#ifdef MINI
		if (latency < 0) latency = mini_latency_ns;
	#endif
	return latency >= 0 ? latency / 1e6 : -1;
}

EXPORT int set_playback_speed(float speed) {
	if (!isfinite(speed) || speed < 0.1f || speed > 3.0f) return 0;
	buffer_lock();
	if (speed != 1.0f && speed_src == NULL) {
		int result = 0;
		speed_src = src_new(SRC_SINC_FASTEST, PCM_SPEAKERS, &result);
		if (speed_src == NULL) {
			buffer_unlock();
			return 0;
		}
	}
	playback_speed = speed;
	if (speed_src != NULL) src_set_ratio(speed_src, 1.0 / speed);
	buffer_unlock();
	return 1;
}

EXPORT int set_playback_tempo(float value) {
	if (!isfinite(value) || value < 0.25f || value > 3.0f) return 0;
	buffer_lock();
	if (value != 1.0f && !tempo_init(&tempo)) {
		buffer_unlock();
		return 0;
	}
	playback_tempo = value;
	buffer_unlock();
	return 1;
}

EXPORT void set_position_ms(int ms) {
	position_count = ((float)(ms / 1000.0)) * current_sample_rate;
}

EXPORT int get_length_ms() {
	if (dsd_active) {
		// Kept separate from current_length_count, which is an int and would
		// overflow on a long track at the higher DSD rates
		if (dsd_info.rate == 0) return 0;
		return (int) ((dsd_info.sample_bytes / (double) (dsd_info.rate / 8)) * 1000.0);
	}
	if (codec == VORBIS && !reset_set) return vorbis_duration > 0 ? (int) (vorbis_duration * 1000) : 0;
	if (!reset_set && sample_rate_src > 0 && current_length_count > 0) {
		return (int) ((current_length_count / (float) sample_rate_src) * 1000.0);
	} else return 0;
}

EXPORT void config_set_dev_buffer(int ms) {
	config_dev_buffer = ms;
}

EXPORT void config_set_samplerate(int hz) {
	sample_rate_out = hz;
}

EXPORT void config_set_resample_quality(int n) {
	config_resample_quality = n;
}

EXPORT void config_set_resample(int n) {
	config_resample = n;
}

// Output layout changes apply on the next device connection.
EXPORT void config_set_force_stereo(int enabled) {
	config_force_stereo = enabled != 0;
}

EXPORT int get_output_channels() {
	return output_mixer.channels;
}

// Fills the playing speaker mask, the decoder's channel count, the output
// speaker map (pcm_speaker values), peaks since the previous call (which are
// then reset) and the bitrate of what is playing in kbps (0 when unknown).
// Arrays must hold PCM_SPEAKERS and PCM_MAX_CHANNELS entries. Returns the
// output channel count.
EXPORT int get_channel_status(int *source_mask, int *source_channels, int *output_map,
		float *source_peak, float *output_peak, int *bitrate) {
	buffer_lock();
	int channels = output_mixer.channels;
	// Direct DSD bypasses the ring and is a constant 1 bit per sample
	*bitrate = dsd_active ? (int) ((uint64_t) dsd_info.rate * dsd_info.channels / 1000) : playing_kbps;
	*source_mask = playing_mask;
	*source_channels = src_channels;
	memcpy(output_map, output_mixer.map, channels * sizeof(int));
	memcpy(source_peak, source_peaks, sizeof(source_peaks));
	memcpy(output_peak, output_peaks, channels * sizeof(float));
	memset(source_peaks, 0, sizeof(source_peaks));
	memset(output_peaks, 0, sizeof(output_peaks));
	buffer_unlock();
	return channels;
}

// The FFmpeg wrapper reports the source stream it opened, before any downmix
// or resampling. bits is 0 when it does not apply, such as for a lossy codec.
EXPORT void set_source_format(char *codec_name, char *layout, int rate, int bits, int is_float) {
	buffer_lock();
	snprintf(ffm_source_codec, sizeof(ffm_source_codec), "%s", codec_name);
	snprintf(ffm_source_layout, sizeof(ffm_source_layout), "%s", layout);
	ffm_source_rate = rate;
	ffm_source_bits = bits;
	ffm_source_float = is_float != 0;
	buffer_unlock();
}

// Describes the loaded decoder's source: codec name and, for FFmpeg, the
// original layout (empty when unknown), both in `size` byte buffers. Also the
// source rate and bit depth (0 when unknown or not meaningful). Returns 1 when
// FFmpeg decodes, and so resamples.
EXPORT int get_source_format(char *codec_name, char *layout, int size, int *rate, int *bits, int *is_float) {
	static const char *names[] = {
		[FLAC] = "flac", [MPG] = "mp3", [VORBIS] = "vorbis", [OPUS] = "opus", [WAVE] = "wav",
		[MPT] = "openmpt", [FEED] = "feed", [WAVPACK] = "wavpack", [GME] = "gme", [DSD_RAW] = "dsd",
	};
	buffer_lock();
	bool ffmpeg = codec == FFMPEG;
	*is_float = 0;
	*bits = 0;
	*rate = sample_rate_src;
	if (ffmpeg) {
		snprintf(codec_name, size, "%s", ffm_source_codec);
		snprintf(layout, size, "%s", ffm_source_layout);
		*rate = ffm_source_rate;
		*bits = ffm_source_bits;
		*is_float = ffm_source_float;
	} else {
		const char *name = codec > UNKNOWN && codec < (int) (sizeof(names) / sizeof(*names)) ? names[codec] : NULL;
		snprintf(codec_name, size, "%s", name ? name : "");
		layout[0] = '\0';
		if (codec == FLAC) *bits = flac_bits;
		else if (codec == WAVE) *bits = wave_depth;
		else if (codec == WAVPACK) {
			*bits = wp_bit;
			*is_float = wp_float;
		} else if (codec == DSD_RAW) {
			*bits = 1;
			*rate = (int) dsd_info.rate;
		}
	}
	buffer_unlock();
	return ffmpeg;
}

// The rate PHAzOR outputs at and the rate the device side runs at (0 until
// known). Returns 1 when the device side is PipeWire, 0 for miniaudio.
EXPORT int get_output_format(int *output_rate, int *device_side_rate) {
	buffer_lock();
	*output_rate = current_sample_rate > 0 ? current_sample_rate : sample_rate_out;
	*device_side_rate = device_rate;
	buffer_unlock();
	#ifdef PIPE
		return 1;
	#else
		return 0;
	#endif
}

// Name of the API miniaudio outputs through, such as "PulseAudio" or "Core Audio";
// empty when miniaudio is not in use
EXPORT void get_output_backend(char *name, int name_len) {
	if (name == NULL || name_len <= 0) return;
	name[0] = 0;
	#ifdef MINI
		if (context_allocated == 1) {
			snprintf(name, name_len, "%s", ma_get_backend_name(context.backend));
		}
	#endif
}

EXPORT void config_set_always_ffmpeg(int n) {
	config_always_ffmpeg = n;
}

// Send DSD to the device untouched rather than decoding it to PCM. Applies
// from the next track load; the current track keeps whatever path it started on.
EXPORT void config_set_dsd_direct(int n) {
	if (n != config_dsd_direct) dsd_runtime_disabled = 0;  // let the user retry
	config_dsd_direct = n;
}

// Whether this build can do direct DSD at all. The UI greys the option out
// when this is 0, which is every backend except PipeWire.
EXPORT int get_dsd_direct_supported() {
	return dsd_direct_supported();
}

// Whether the output device selected right now can take a DSD stream at all.
// The settings row uses this to tell the user before they hit play, since a
// device without native DSD input just quietly plays as PCM.
EXPORT int get_dsd_device_supported() {
	#ifdef PIPE
		return pipe_target_supports_dsd();
	#else
		return 0;
	#endif
}

// Whether the track playing right now is actually going out as raw DSD. This
// is not the same as the preference: a DST compressed file, an unusual channel
// count or a device that would not accept the format all fall back to PCM.
EXPORT int get_dsd_direct_active() {
	return dsd_active;
}

// DSD bit rate of the playing track, e.g. 2822400 for DSD64, else 0
EXPORT int get_dsd_rate() {
	return dsd_active ? (int) dsd_info.rate : 0;
}

// The layouts FFmpeg is allowed to output, as in t_phazor's
// FFMPEG_LAYOUT_FILTER; anything else it remixes to one of these
static bool ffmpeg_layout_kept(const char *layout) {
	static const char *kept[] = {
		"mono", "stereo", "2.1", "3.0", "3.0(back)", "4.0", "quad", "quad(side)", "3.1", "5.0", "5.0(side)",
		"4.1", "5.1", "5.1(side)", "6.0", "hexagonal", "6.1", "6.1(back)", "7.0", "7.1", "octagonal",
	};
	for (size_t i = 0; i < sizeof(kept) / sizeof(*kept); i++) if (strcmp(layout, kept[i]) == 0) return true;
	return false;
}

static bool bit_perfect_mixer(const pcm_mixer *mixer, uint16_t mask) {
	if (mixer->source_mask != mask) return false;
	// Each source speaker lands whole on one output, which takes nothing else
	for (int s = 0; s < PCM_SPEAKERS; s++) {
		if (!(mask & (1u << s))) continue;
		int hits = 0;
		for (int c = 0; c < mixer->channels; c++) {
			float wt = mixer->weights[c][s];
			if (wt == 0.0f) continue;
			if (wt != 1.0f) return false;
			for (int o = 0; o < PCM_SPEAKERS; o++) if (o != s && mixer->weights[c][o] != 0.0f) return false;
			hits++;
		}
		if (hits != 1) return false;
	}
	return true;
}

// Bitmask of bit_perfect_reason, 0 when the PCM PHAzOR plays reaches the
// device as decoded. On PipeWire this follows our stream to its sink; on
// other backends BP_UNVERIFIED says only PHAzOR's own path was checked.
EXPORT int get_bit_perfect() {
	if (dsd_active) return 0;
	if (mode == STOPPED) return BP_IDLE;
	int reasons = 0;
	buffer_lock();
	// Includes the ramp up to 100% after Target bit-perfect is switched on
	if (volume_want != 1.0f || volume_on != 1.0f) reasons |= BP_VOLUME;
	if (rg_output_base != 1.0f || rg_output_correction != 1.0f || rg_output_correction_target != 1.0f
			|| (rg_compressor_enabled && rg_compressor_gain != 1.0f)) {
		reasons |= BP_GAIN;
	}
	if (eq_enabled && eq_active) reasons |= BP_EQ;
	if (bs2b_is_active(&bs2b)) reasons |= BP_CROSSFEED;
	if (tempo_engaged) reasons |= BP_TEMPO;
	if (speed_engaged || playback_speed != 1.0f) reasons |= BP_SPEED;

	int out_rate = current_sample_rate > 0 ? current_sample_rate : sample_rate_out;
	int src_rate = codec == FFMPEG ? ffm_source_rate : sample_rate_src;
	if (src_rate > 0 && out_rate > 0 && src_rate != out_rate) reasons |= BP_RESAMPLE;
	if (device_rate > 0 && out_rate > 0 && device_rate != out_rate) reasons |= BP_DEVICE_RESAMPLE;

	if (playing_mask != 0 && !bit_perfect_mixer(&output_mixer, playing_mask)) reasons |= BP_MIX;

	int bits = 0;
	bool is_float = false;
	if (codec == FFMPEG) {
		bits = ffm_source_bits;
		is_float = ffm_source_float;
	} else if (codec == FLAC) bits = flac_bits;
	else if (codec == WAVE) bits = wave_depth;
	else if (codec == WAVPACK) {
		bits = wp_bit;
		is_float = wp_float;
	}
	if (is_float ? bits > 32 : bits > 24) reasons |= BP_DEPTH;
	// Decoded lossy audio, a rendered module or chip tune, or DSD made into
	// PCM: what plays is the decoder's own output, not samples the file holds
	if (codec == MPG || codec == VORBIS || codec == OPUS || codec == FEED || codec == MPT || codec == GME
			|| codec == DSD_RAW || (codec == FFMPEG && ffm_source_codec[0] && (bits <= 1 && !is_float))) {
		reasons |= BP_NO_SOURCE;
	}
	if (codec == FFMPEG) {
		// Its log has the source format; until then nothing can be said
		if (!ffm_source_codec[0]) reasons |= BP_PENDING;
		// A layout PHAzOR can't place is remixed by FFmpeg's aformat filter
		else if (ffm_source_layout[0] && !ffmpeg_layout_kept(ffm_source_layout)) reasons |= BP_MIX;
	}

	if (gate != 1.0f || fade_mini < 1.0f || fade_fill > 0 || mode == RAMP_DOWN) reasons |= BP_FADE;
	buffer_unlock();

	#ifdef PIPE
		pthread_mutex_lock(&pipe_devices_mutex);
		struct pipe_route_status route = pipe_route;
		pthread_mutex_unlock(&pipe_devices_mutex);
		if (!route.known) {
			reasons |= BP_UNVERIFIED;
		} else {
			reasons |= route.reasons;
			if (route.hw_rate > 0 && out_rate > 0 && route.hw_rate != out_rate) reasons |= BP_DEVICE_RESAMPLE;
			// A float source is held exactly by a float device, so only an
			// integer source can lose bits here
			int need = is_float ? 24 : bits;
			if (route.hw_bits > 0 && need > 0 && route.hw_bits < need) reasons |= BP_DEVICE_DEPTH;
			if (route.hw_rate <= 0 || route.hw_bits <= 0) reasons |= BP_UNVERIFIED;
		}
	#else
		// Only what miniaudio opened is known, not what the backend does after
		reasons |= BP_UNVERIFIED;
		int need = is_float ? 24 : bits;
		if (mini_device_bits > 0 && need > 0 && mini_device_bits < need) reasons |= BP_DEVICE_DEPTH;
	#endif
	return reasons;
}

// The sink PipeWire plays our stream into, and the rate and significant
// bits its device runs at. Returns 1 when known; always 0 off PipeWire.
EXPORT int get_bit_perfect_route(char *name, int size, int *rate, int *bits) {
	if (name != NULL && size > 0) name[0] = '\0';
	*rate = 0;
	*bits = 0;
	#ifdef PIPE
		pthread_mutex_lock(&pipe_devices_mutex);
		struct pipe_route_status route = pipe_route;
		pthread_mutex_unlock(&pipe_devices_mutex);
		if (!route.known) return 0;
		if (name != NULL && size > 0) snprintf(name, size, "%s", route.name);
		*rate = route.hw_rate;
		*bits = route.hw_bits;
		return 1;
	#else
		return 0;
	#endif
}

EXPORT void config_set_bit_perfect(int n) {
	config_bit_perfect = n != 0;
}

// Raw DSD bytes per channel currently buffered. Diagnostics, and lets a test
// wait for the ring to fill rather than guessing at a sleep.
EXPORT int get_dsd_buffered_bytes() {
	return dsd_active ? dsd_buff_fill() : 0;
}

// Latched when a device refused a DSD stream, so the UI can say why playback
// went out as PCM. Reading it clears the latch.
EXPORT int get_dsd_direct_failed() {
	int v = dsd_negotiation_failed;
	dsd_negotiation_failed = 0;
	return v;
}

EXPORT void config_set_fade_duration(int ms) {
	if (ms < 200) ms = 200;
	if (ms > 2000) ms = 2000;
	config_fade_duration = ms;
}

EXPORT void config_set_pre_roll(int ms) {
	if (ms < 0) ms = 0;
	if (ms > 10000) ms = 10000;
	buffer_lock();
	config_pre_roll_ms = ms;
	if (ms == 0) {
		pre_roll_remaining = 0;
		pre_roll_waiting_format = false;
	}
	buffer_unlock();
}

EXPORT int is_pre_roll() {
	buffer_lock();
	int active = pre_roll_remaining > 0 || pre_roll_waiting_format;
	buffer_unlock();
	return active;
}

EXPORT void config_set_dev_name(char *device) {
	if (device == NULL) {
		strcpy(config_output_sink, "Default");
	} else {
		strcpy(config_output_sink, device);
	}
}

EXPORT void config_set_volume_power(int n) {
	config_volume_power = n;
}

EXPORT void config_set_feed_samplerate(int n) {
	config_feed_samplerate = n;
}

EXPORT void config_set_min_buffer(int n) {
	config_min_buffer = n;
}

EXPORT void config_set_stream_buffer(int mb) {
	if (mb < 4) mb = 4;
	if (mb > 2048) mb = 2048;
	config_stream_buffer_mb = mb;
}

// Mark whether the next start()/next() target is a network track to be
// streamed through the byte stream (as opposed to a radio URL or local file)
EXPORT void set_load_net(int n) {
	load_target_net_pending = n;
}

// The next start()/next() network target's bitrate in kbps, 0 if not known
EXPORT void set_load_kbps(int kbps) {
	load_target_kbps_pending = kbps;
}

// The feeder's measured download rate, which decides whether a short
// forward seek waits for the download or asks for the new position
EXPORT void net_set_rate(int gen, long long bytes_per_sec) {
	pthread_mutex_lock(&bs.mut);
	if (bs.active && bs.net && gen == bs.generation && bytes_per_sec >= 0) bs.rate = (int64_t) bytes_per_sec;
	pthread_mutex_unlock(&bs.mut);
}

// Mark whether the next start()/next() target is a local file that is still
// being written, such as a download in progress
EXPORT void set_load_growing(int n) {
	load_target_growing_pending = n;
}

// The file being played has been written in full (or its writer gave up), so
// its end is now the end of the track
EXPORT void set_file_complete() {
	pthread_mutex_lock(&bs.mut);
	loaded_target_growing = 0;
	// Also a start() of this file that the main loop hasn't loaded yet
	load_target_growing = 0;
	load_target_growing_pending = 0;
	if (bs.active && !bs.net && bs.growing) {
		// Take its final size now rather than at the reader's next poll, or
		// the decoder could be told it has ended short of the last part
		struct stat fst;
		if (bs.file != NULL && fstat(fileno(bs.file), &fst) == 0 && (int64_t) fst.st_size > bs.file_size) {
			bs.file_size = (int64_t) fst.st_size;
			bs.eof = false;
			clearerr(bs.file);
		}
		bs.growing = false;
		pthread_cond_broadcast(&bs.cond);
	}
	pthread_mutex_unlock(&bs.mut);
}

// Whether the byte stream last opened gave up for lack of data (a lost
// connection or a stall) rather than reaching its end. Stays set once the
// stream is closed, until another is opened.
EXPORT int stream_failed() {
	pthread_mutex_lock(&bs.mut);
	int r = bs.error ? 1 : 0;
	pthread_mutex_unlock(&bs.mut);
	return r;
}

// Network feeder protocol -----------------------------------------------
// The Python side polls net_generation(); when an active network stream
// exists it fetches net_get_url() with HTTP range requests starting at
// net_want() and pushes data in with net_feed().

EXPORT int net_generation() {
	pthread_mutex_lock(&bs.mut);
	int g = (bs.active && bs.net && !bs.abort && !bs.error) ? bs.generation : -1;
	pthread_mutex_unlock(&bs.mut);
	return g;
}

EXPORT char* net_get_url() {
	pthread_mutex_lock(&bs.mut);
	memcpy(bs_net_url_out, bs_net_url, sizeof(bs_net_url_out));
	pthread_mutex_unlock(&bs.mut);
	return bs_net_url_out;
}

// Returns the next file offset the feeder should supply data from,
// -1 if no data is currently needed (end of file reached),
// -2 if the stream is gone (stop feeding)
EXPORT long long net_want(int gen) {
	pthread_mutex_lock(&bs.mut);
	long long r = -2;
	if (bs.active && bs.net && !bs.abort && !bs.error && gen == bs.generation) {
		if (bs.want_restart) r = (long long) bs.want_offset;
		else if (bs.eof) r = -1;
		else if (bs.file_size >= 0 && bs.win_start + bs.filled >= bs.file_size) r = -1;
		else r = (long long) (bs.win_start + bs.filled);
	}
	pthread_mutex_unlock(&bs.mut);
	return r;
}

// Append data at the given absolute file offset. Returns the number of
// bytes accepted (0 = buffer full, try again shortly), -1 if the stream
// is gone, -2 if the offset no longer matches (re-check net_want)
EXPORT int net_feed(int gen, long long offset, char *data, int len) {
	if (len < 0) return -1;
	pthread_mutex_lock(&bs.mut);
	if (!bs.active || !bs.net || bs.abort || gen != bs.generation) {
		pthread_mutex_unlock(&bs.mut);
		return -1;
	}
	if (bs.want_restart) {
		if (offset == (long long) bs.want_offset) {
			bs_window_reset_locked((int64_t) offset);
			bs.want_restart = false;
		} else {
			pthread_mutex_unlock(&bs.mut);
			return -2;
		}
	} else if (offset != (long long) (bs.win_start + bs.filled)) {
		pthread_mutex_unlock(&bs.mut);
		return -2;
	}
	int64_t space = bs_make_space_locked();
	int64_t n = len < space ? len : space;
	if (n > 0) {
		bs_append_locked((unsigned char *) data, n);
		if (bs.file_size >= 0 && bs.win_start + bs.filled >= bs.file_size) bs.eof = true;
		pthread_cond_broadcast(&bs.cond);
	}
	pthread_mutex_unlock(&bs.mut);
	return (int) n;
}

EXPORT void net_set_size(int gen, long long size) {
	pthread_mutex_lock(&bs.mut);
	if (bs.active && bs.net && gen == bs.generation && size >= 0) {
		bs.file_size = (int64_t) size;
		pthread_cond_broadcast(&bs.cond);
	}
	pthread_mutex_unlock(&bs.mut);
}

EXPORT void net_eof(int gen) {
	pthread_mutex_lock(&bs.mut);
	if (bs.active && bs.net && gen == bs.generation && !bs.want_restart) {
		bs.eof = true;
		// The response ended; if no length was known before, we know it now
		if (bs.file_size < 0) bs.file_size = bs.win_start + bs.filled;
		pthread_cond_broadcast(&bs.cond);
	}
	pthread_mutex_unlock(&bs.mut);
}

// Tell the stream whether the server honours range requests. Must be
// called before the first data is fed so the decoders open appropriately.
EXPORT void net_set_seekable(int gen, int seekable) {
	pthread_mutex_lock(&bs.mut);
	if (bs.active && bs.net && gen == bs.generation) {
		bs.seek_ok = seekable != 0;
	}
	pthread_mutex_unlock(&bs.mut);
}

EXPORT void net_fail(int gen) {
	pthread_mutex_lock(&bs.mut);
	if (bs.active && bs.net && gen == bs.generation) {
		bs.error = true;
		pthread_cond_broadcast(&bs.cond);
	}
	pthread_mutex_unlock(&bs.mut);
}

// The visualisers all measure the float mixing buffers, which the direct DSD
// path never touches: the 1 bit stream goes straight to the device. Left alone
// they would keep reporting whatever the last PCM track left in those buffers,
// so a DSD track plays under a meter frozen on the previous song. Report
// silence instead. Analysing the DSD itself would mean decoding it to PCM,
// which is the whole thing this output path exists to avoid.
EXPORT float get_level_peak_l() {
	if (dsd_active) return 0.0f;
	float peak = peak_l;
	peak_l = 0.0;
	return peak;
}

EXPORT float get_level_peak_r() {
	if (dsd_active) return 0.0f;
	float peak = peak_r;
	peak_r = 0.0;
	return peak;
}

EXPORT void set_callbacks(void *start, void *read, void *close, void *device_unavailable) {
	ff_start = start;
	ff_read = read;
	ff_close = close;
	on_device_unavailable = device_unavailable;
}

EXPORT char* get_device(int n) {
	#ifdef MINI
		return pPlaybackDeviceInfos[n].name;
	#endif
	#ifdef PIPE
		return pipe_devices.devices[n].description;
	#endif
}

EXPORT int get_spectrum(int n_bins, float* bins) {
	// See get_level_peak_l: nothing reaches the float buffers on the direct
	// DSD path, so the FFT would just re-analyse the previous track
	if (dsd_active) {
		for (int i = 0; i < n_bins; i++) bins[i] = 0.0f;
		return 0;
	}

	int samples = 2048;
	int base = low;
	pcm_mixer spectrum_mixer = {.channels = 2, .map = {PCM_FL, PCM_FR}, .source_mask = -1};

	int i = 0;
	while (i < samples) {
		if (base >= watermark) {
			base = 0;
		}
		float frame[PCM_SPEAKERS], analysis[2];
		for (int c = 0; c < PCM_SPEAKERS; c++) frame[c] = pcm_buffer[c][base];
		pcm_mixer_process(&spectrum_mixer, frame, pcm_mask[base], analysis);
		// Mono mix of left and right
		rbuf[i] = (analysis[0] + analysis[1]) * 0.25 * (1 - cos(2*3.1415926*i/samples));
		i++;
		base += 1;
	}

	kiss_fftr( ffta , rbuf , cbuf );

	i = 0;
	while (i < samples / 2) {
		rbuf[i] = sqrt((cbuf[i].r * cbuf[i].r) + (cbuf[i].i * cbuf[i].i));
		i++;
	}

	int b0 = 0;
	for (int x = 0; x < n_bins; x++) {
		float peak = 0;
		int b1 = pow(2, x * 10.0 / (n_bins - 1));
		if (b1 > (samples / 2) - 1) b1 = (samples / 2) - 1;
		if (b1 <= b0) b1 = b0 + 1;
		for (; b0 < b1; b0++) {
			if (peak < rbuf[1 + b0]) peak = rbuf[1 + b0];
		}
		bins[x] = sqrt(peak);
	}

	return 0;
}

// High-resolution spectrum path for the custom-layout spectrogram widget: a
// 4096-sample window (double get_spectrum's) for finer frequency resolution,
// especially in the low end. Entirely separate buffers and FFT config
// (lazily allocated, single caller: the tauon vis thread) so the standard
// visualiser path above is unaffected.
#define SPEC_HI_N 4096
kiss_fft_scalar* rbuf_hi = NULL;
kiss_fft_cpx* cbuf_hi = NULL;
kiss_fftr_cfg ffta_hi = NULL;

EXPORT int get_spectrum_hires(int n_bins, float* bins) {
	int samples = SPEC_HI_N;
	static int hi_failed = 0;

	if (hi_failed) return 1;
	// See get_level_peak_l
	if (dsd_active) {
		for (int i = 0; i < n_bins; i++) bins[i] = 0.0f;
		return 0;
	}
	if (ffta_hi == NULL) {
		rbuf_hi = (kiss_fft_scalar*) malloc(sizeof(kiss_fft_scalar) * samples);
		cbuf_hi = (kiss_fft_cpx*) malloc(sizeof(kiss_fft_cpx) * (samples / 2 + 1));
		ffta_hi = kiss_fftr_alloc(samples, 0, 0, 0);
		if (rbuf_hi == NULL || cbuf_hi == NULL || ffta_hi == NULL) {
			log_msg(LOG_ERROR, "pa: Error allocating memory for hires spectrum");
			hi_failed = 1;
			return 1;
		}
	}

	int base = low;
	pcm_mixer spectrum_mixer = {.channels = 2, .map = {PCM_FL, PCM_FR}, .source_mask = -1};
	int i = 0;
	while (i < samples) {
		if (base >= watermark) {
			base = 0;
		}
		float frame[PCM_SPEAKERS], analysis[2];
		for (int c = 0; c < PCM_SPEAKERS; c++) frame[c] = pcm_buffer[c][base];
		pcm_mixer_process(&spectrum_mixer, frame, pcm_mask[base], analysis);
		// Mono mix of left and right
		rbuf_hi[i] = (analysis[0] + analysis[1]) * 0.25 * (1 - cos(2 * 3.1415926 * i / samples));
		i++;
		base += 1;
	}

	kiss_fftr(ffta_hi, rbuf_hi, cbuf_hi);

	i = 0;
	while (i < samples / 2) {
		rbuf_hi[i] = sqrt((cbuf_hi[i].r * cbuf_hi[i].r) + (cbuf_hi[i].i * cbuf_hi[i].i));
		i++;
	}

	// 11 octaves reach bin 2048 (Nyquist) for the 4096 window, as 10 did for
	// the 2048 one.
	int b0 = 0;
	for (int x = 0; x < n_bins; x++) {
		float peak = 0;
		int b1 = pow(2, x * 11.0 / (n_bins - 1));
		if (b1 > (samples / 2) - 1) b1 = (samples / 2) - 1;
		if (b1 <= b0) b1 = b0 + 1;
		for (; b0 < b1; b0++) {
			if (peak < rbuf_hi[1 + b0]) peak = rbuf_hi[1 + b0];
		}
		bins[x] = sqrt(peak);
	}

	return 0;
}

// Spectral Flow's high-resolution field renderer. The Python UI owns the
// scrolling magnitude history and SDL texture; this native pass performs the
// prototype's FBM domain warp and palette mapping without constraining the
// field to a small Python-friendly resolution.
static inline float spectral_flow_clamp(float value, float lower, float upper) {
	if (value < lower) return lower;
	if (value > upper) return upper;
	return value;
}

static bool spectral_flow_resolve_age(float age, int filled, float *resolved) {
	if (age < 0.0f) {
		*resolved = 0.0f;
		return true;
	}
	if (age >= filled) {
		*resolved = filled - 1.0f;
		return false;
	}
	*resolved = age;
	return true;
}

// The visualiser is rendered by the UI thread. Keep its size-dependent work
// buffers for reuse instead of allocating five large arrays every frame; the
// mutex also makes the exported function safe if another caller is introduced.
static pthread_mutex_t spectral_flow_render_mutex = PTHREAD_MUTEX_INITIALIZER;
static float *spectral_flow_field_storage = NULL;
static float *spectral_flow_noise_storage = NULL;
static float *spectral_flow_x_storage = NULL;
static float *spectral_flow_y_storage = NULL;
static float *spectral_flow_lattice_storage = NULL;
static size_t spectral_flow_field_capacity = 0;
static size_t spectral_flow_noise_capacity = 0;
static size_t spectral_flow_x_capacity = 0;
static size_t spectral_flow_y_capacity = 0;
static size_t spectral_flow_lattice_capacity = 0;

static bool spectral_flow_reserve(float **storage, size_t *capacity, size_t count) {
	if (*capacity >= count) return true;
	float *resized = realloc(*storage, count * sizeof(float));
	if (resized == NULL) return false;
	*storage = resized;
	*capacity = count;
	return true;
}

static float spectral_flow_hash(float x, float y) {
	float value = sinf(x * 127.1f + y * 311.7f) * 43758.5453123f;
	return value - floorf(value);
}

static bool spectral_flow_fill_fbm(
		float *output, int width, int height,
		float x_scale, float x_offset, float y_scale, float y_offset,
		float *x_coordinates, float *y_coordinates
) {
	memset(output, 0, (size_t)width * height * sizeof(float));
	for (int x = 0; x < width; x++) {
		float xn = x / (float)(width - 1);
		x_coordinates[x] = xn * x_scale + x_offset;
	}
	for (int y = 0; y < height; y++) {
		float yn = 1.0f - y / (float)(height - 1);
		y_coordinates[y] = yn * y_scale + y_offset;
	}

	float amplitude = 0.54f;
	for (int octave = 0; octave < 4; octave++) {
		int x_min = (int)floorf(x_coordinates[0]);
		int x_max = (int)floorf(x_coordinates[width - 1]);
		int y_min = (int)floorf(y_coordinates[height - 1]);
		int y_max = (int)floorf(y_coordinates[0]);
		int lattice_width = x_max - x_min + 2;
		int lattice_height = y_max - y_min + 2;
		size_t lattice_count = (size_t)lattice_width * lattice_height;
		if (!spectral_flow_reserve(
				&spectral_flow_lattice_storage, &spectral_flow_lattice_capacity, lattice_count)) {
			return false;
		}
		for (int y = 0; y < lattice_height; y++) {
			for (int x = 0; x < lattice_width; x++) {
				spectral_flow_lattice_storage[y * lattice_width + x] = spectral_flow_hash(
					(float)(x_min + x), (float)(y_min + y));
			}
		}
		for (int y = 0; y < height; y++) {
			float y_coordinate = y_coordinates[y];
			float y_floor = floorf(y_coordinate);
			float y_fraction = y_coordinate - y_floor;
			float y_smooth = y_fraction * y_fraction * (3.0f - 2.0f * y_fraction);
			int lattice_y = (int)y_floor - y_min;
			for (int x = 0; x < width; x++) {
				float x_coordinate = x_coordinates[x];
				float x_floor = floorf(x_coordinate);
				float x_fraction = x_coordinate - x_floor;
				float x_smooth = x_fraction * x_fraction * (3.0f - 2.0f * x_fraction);
				int lattice_x = (int)x_floor - x_min;
				int lattice_offset = lattice_y * lattice_width + lattice_x;
				float top_left = spectral_flow_lattice_storage[lattice_offset];
				float top_right = spectral_flow_lattice_storage[lattice_offset + 1];
				float bottom_left = spectral_flow_lattice_storage[lattice_offset + lattice_width];
				float bottom_right = spectral_flow_lattice_storage[
					lattice_offset + lattice_width + 1];
				float noise = top_left + (top_right - top_left) * x_smooth
					+ (bottom_left - top_left) * y_smooth
					+ (top_left - top_right - bottom_left + bottom_right)
						* x_smooth * y_smooth;
				output[y * width + x] += amplitude * noise;
			}
		}
		for (int x = 0; x < width; x++) {
			x_coordinates[x] = x_coordinates[x] * 2.03f + 19.1f;
		}
		for (int y = 0; y < height; y++) {
			y_coordinates[y] = y_coordinates[y] * 2.01f + 8.7f;
		}
		amplitude *= 0.49f;
	}
	return true;
}

static float spectral_flow_sample(
		const float *field, int width, int height, float x, float y
) {
	if (x < 0.0f || y < 0.0f || x > width - 1 || y > height - 1) return 0.0f;
	int x0 = (int)x;
	int y0 = (int)y;
	int x1 = x0 + 1 < width ? x0 + 1 : x0;
	int y1 = y0 + 1 < height ? y0 + 1 : y0;
	float x_mix = x - x0;
	float y_mix = y - y0;
	float top = field[y0 * width + x0]
		+ (field[y0 * width + x1] - field[y0 * width + x0]) * x_mix;
	float bottom = field[y1 * width + x0]
		+ (field[y1 * width + x1] - field[y1 * width + x0]) * x_mix;
	return top + (bottom - top) * y_mix;
}

EXPORT int render_spectral_flow(
		const uint8_t *history, int columns, int bins, int write_column, int filled,
		float fractional_age, float phase, const uint8_t *palette,
		uint8_t *pixels, int width, int height
) {
	if (history == NULL || palette == NULL || pixels == NULL || columns < 2 || bins < 2
			|| width < 2 || height < 2 || filled < 1) return 1;
	pthread_mutex_lock(&spectral_flow_render_mutex);

	int source_height = height < 144 ? height : 144;
	int noise_width = width / 3 + 1;
	int noise_height = height / 3 + 1;
	if (noise_width < 64) noise_width = width < 64 ? width : 64;
	if (noise_height < 48) noise_height = height < 48 ? height : 48;
	if (noise_width > width) noise_width = width;
	if (noise_height > height) noise_height = height;

	size_t source_count = (size_t)width * source_height;
	size_t noise_count = (size_t)noise_width * noise_height;
	if (!spectral_flow_reserve(
			&spectral_flow_field_storage, &spectral_flow_field_capacity, source_count * 2)
			|| !spectral_flow_reserve(
				&spectral_flow_noise_storage, &spectral_flow_noise_capacity, noise_count * 3)
			|| !spectral_flow_reserve(
				&spectral_flow_x_storage, &spectral_flow_x_capacity, (size_t)width * 2)
			|| !spectral_flow_reserve(
				&spectral_flow_y_storage, &spectral_flow_y_capacity, height)) {
		pthread_mutex_unlock(&spectral_flow_render_mutex);
		return 2;
	}
	float *source = spectral_flow_field_storage;
	float *expanded = source + source_count;
	float *warp_a = spectral_flow_noise_storage;
	float *warp_b = warp_a + noise_count;
	float *detail = warp_b + noise_count;
	float *edge_warp = spectral_flow_x_storage;
	float *vignette_x = edge_warp + width;
	float *vignette_y = spectral_flow_y_storage;
	memset(source, 0, source_count * sizeof(float));

	static float amplitudes[256];
	static bool amplitudes_ready = false;
	if (!amplitudes_ready) {
		for (int index = 0; index < 256; index++) {
			float shaped = powf(index / 255.0f * 1.75f, 0.74f);
			amplitudes[index] = shaped < 1.0f ? shaped : 1.0f;
		}
		amplitudes_ready = true;
	}

	// Collapse Tauon's sharper 256-bin history to the prototype's 144-band
	// envelope. Five peak-aware taps preserve transient cores without leaving
	// isolated one-pixel harmonic rails.
	float frequency_radius = bins / 72.0f;
	if (frequency_radius < 1.5f) frequency_radius = 1.5f;
	const float tap_offsets[5] = {
		-frequency_radius, -frequency_radius * 0.5f, 0.0f,
		frequency_radius * 0.5f, frequency_radius,
	};
	const float tap_weights[5] = {0.10f, 0.22f, 0.36f, 0.22f, 0.10f};
	float history_span = columns - 2.0f;
	if (history_span < 1.0f) history_span = 1.0f;
	for (int x = 0; x < width; x++) {
		float age = (1.0f - x / (float)(width - 1)) * history_span - fractional_age;
		if (!spectral_flow_resolve_age(age, filled, &age)) continue;
		float leading_gain = 1.0f;
		if (filled < columns - 1) {
			float amount = spectral_flow_clamp((filled - 1.0f - age) / 4.0f, 0.0f, 1.0f);
			leading_gain = amount * amount * (3.0f - 2.0f * amount);
		}
		int age0 = (int)age;
		int age1 = age0 + 1 < filled ? age0 + 1 : age0;
		float age_mix = age - age0;
		int column0 = (write_column - 1 - age0 + columns * 2) % columns;
		int column1 = (write_column - 1 - age1 + columns * 2) % columns;
		for (int y = 0; y < source_height; y++) {
			float base_row = y / (float)(source_height - 1) * (bins - 1);
			float smooth0 = 0.0f;
			float smooth1 = 0.0f;
			float peak0 = 0.0f;
			float peak1 = 0.0f;
			for (int tap = 0; tap < 5; tap++) {
				int row = (int)lroundf(spectral_flow_clamp(
					base_row + tap_offsets[tap], 0.0f, bins - 1.0f));
				float value0 = amplitudes[history[row * columns + column0]];
				float value1 = amplitudes[history[row * columns + column1]];
				smooth0 += value0 * tap_weights[tap];
				smooth1 += value1 * tap_weights[tap];
				if (value0 > peak0) peak0 = value0;
				if (value1 > peak1) peak1 = value1;
			}
			float broad0 = smooth0 * 0.25f + peak0 * 0.75f;
			float broad1 = smooth1 * 0.25f + peak1 * 0.75f;
			source[y * width + x] = spectral_flow_clamp(
				(broad0 + (broad1 - broad0) * age_mix) * leading_gain, 0.0f, 1.0f);
		}
	}

	// Soft pre-warp dilation recreates the connected analyser envelope. This is
	// intentionally before domain deformation, not a colourization blur.
	for (int y = 0; y < source_height; y++) {
		int upper = y > 0 ? y - 1 : y;
		int lower = y + 1 < source_height ? y + 1 : y;
		for (int x = 0; x < width; x++) {
			int left = x > 0 ? x - 1 : x;
			int right = x + 1 < width ? x + 1 : x;
			float centre = source[y * width + x];
			float neighbours[4] = {
				source[y * width + left], source[y * width + right],
				source[upper * width + x], source[lower * width + x],
			};
			float peak = neighbours[0];
			float mean = 0.0f;
			for (int index = 0; index < 4; index++) {
				mean += neighbours[index];
				if (neighbours[index] > peak) peak = neighbours[index];
			}
			expanded[y * width + x] = spectral_flow_clamp(
				centre * 0.55f + peak * 0.35f + mean * 0.045f, 0.0f, 1.0f);
		}
	}
	source = expanded;

	if (!spectral_flow_fill_fbm(
			warp_a, noise_width, noise_height,
			4.1f, -phase * 0.168f, 3.6f, phase * 0.056f,
			edge_warp, vignette_y)
			|| !spectral_flow_fill_fbm(
				warp_b, noise_width, noise_height,
				8.2f, 17.3f, 7.7f, -phase * 0.104f,
				edge_warp, vignette_y)
			|| !spectral_flow_fill_fbm(
				detail, noise_width, noise_height,
				12.0f, phase * 0.08f, 11.0f, -phase * 0.08f,
				edge_warp, vignette_y)) {
		pthread_mutex_unlock(&spectral_flow_render_mutex);
		return 2;
	}
	for (size_t offset = 0; offset < noise_count; offset++) {
		warp_a[offset] -= 0.5f;
		warp_b[offset] -= 0.5f;
		detail[offset] -= 0.5f;
	}

	float age_scale = columns / 512.0f;
	float row_scale = bins / 144.0f;
	float response_gain = 0.86f + 1.75f * 0.13f;
	for (int x = 0; x < width; x++) {
		float xn = x / (float)(width - 1);
		float amount = spectral_flow_clamp(
			fminf(xn, 1.0f - xn) / 0.06f, 0.0f, 1.0f);
		edge_warp[x] = amount * amount * (3.0f - 2.0f * amount);
		vignette_x[x] = sinf((float)M_PI * xn);
	}
	for (int y = 0; y < height; y++) {
		float yn = 1.0f - y / (float)(height - 1);
		vignette_y[y] = sinf((float)M_PI * (1.0f - fabsf(yn - 0.5f) * 0.35f));
	}
	for (int y = 0; y < height; y++) {
		float yn = 1.0f - y / (float)(height - 1);
		float base_row = y / (float)(height - 1) * (bins - 1);
		float noise_y = y / (float)(height - 1) * (noise_height - 1);
		float temporal_y = sinf(yn * 17.0f + phase * 0.88f) * 3.0f;
		for (int x = 0; x < width; x++) {
			float xn = x / (float)(width - 1);
			float noise_x = xn * (noise_width - 1);
			float field_a = spectral_flow_sample(warp_a, noise_width, noise_height, noise_x, noise_y);
			float field_b = spectral_flow_sample(warp_b, noise_width, noise_height, noise_x, noise_y);
			float field_detail = spectral_flow_sample(detail, noise_width, noise_height, noise_x, noise_y);
			float age = (1.0f - xn) * history_span - fractional_age
				+ (field_b * 16.0f + temporal_y) * age_scale * edge_warp[x];
			float row = base_row - (field_a * 20.0f + field_b * 7.0f) * row_scale;
			float sample_age;
			bool have_age = spectral_flow_resolve_age(age, filled, &sample_age);
			float source_x = spectral_flow_clamp(
				(1.0f - sample_age / history_span) * (width - 1), 0.0f, width - 1.0f);
			float source_y = spectral_flow_clamp(row, 0.0f, bins - 1.0f)
				/ (bins - 1.0f) * (source_height - 1);
			float raw = have_age
				? spectral_flow_sample(source, width, source_height, source_x, source_y) : 0.0f;
			float neighbour_age = age + 3.0f * age_scale;
			float neighbour_row = row + 2.0f * row_scale;
			float sample_neighbour_age;
			bool have_neighbour = spectral_flow_resolve_age(
				neighbour_age, filled, &sample_neighbour_age);
			float neighbour_x = spectral_flow_clamp(
				(1.0f - sample_neighbour_age / history_span) * (width - 1), 0.0f, width - 1.0f);
			float neighbour_y = spectral_flow_clamp(neighbour_row, 0.0f, bins - 1.0f)
				/ (bins - 1.0f) * (source_height - 1);
			float neighbour = have_neighbour
				? spectral_flow_sample(source, width, source_height, neighbour_x, neighbour_y) : raw;
			float value = (raw * (0.88f + field_detail * 0.3f)
				+ fmaxf(0.0f, raw - neighbour) * 0.48f) * response_gain;
			value = spectral_flow_clamp(value, 0.0f, 1.0f);
			float islands = spectral_flow_clamp((value - 0.07f) / 0.5f, 0.0f, 1.0f);
			islands = islands * islands * (3.0f - 2.0f * islands);
			float contour = 0.5f + 0.5f * sinf(
				value * 13.5f + field_a * 7.4f + field_detail * 2.8f);
			float colour_value = spectral_flow_clamp(
				islands * (0.27f + value * 0.63f + contour * 0.17f), 0.0f, 1.0f);
			int palette_index = (int)lroundf(colour_value * 255.0f);
			float vignette = 0.9f + 0.1f * vignette_x[x] * vignette_y[y];
			int floor_value = 2 + ((x * 37 + y * 17 + x * y * 3) & 3);
			int pixel_offset = (y * width + x) * 4;
			for (int channel = 0; channel < 3; channel++) {
				int base = palette[channel];
				float mapped = floor_value + palette[palette_index * 4 + channel] * vignette;
				// Silent pixels must exactly match the widget's palette floor. Fade
				// grain and vignette in with real spectral coverage so an otherwise
				// empty texture cannot reveal a synthetic opening/drain boundary.
				int colour = (int)lroundf(base + (mapped - base) * islands);
				pixels[pixel_offset + channel] = colour < 255 ? colour : 255;
			}
			pixels[pixel_offset + 3] = 255;
		}
	}

	pthread_mutex_unlock(&spectral_flow_render_mutex);
	return 0;
}

EXPORT int is_buffering() {
	if (buffering == 0) return 0;
	// Fill ratio as a percentage. Multiply before dividing so this isn't
	// truncated to 0 by integer division, and keep it non-zero (truthy)
	// for the whole time we are actually buffering.
	int pct = (int) (get_buff_fill() * 100.0 / config_min_buffer);
	if (pct < 1) pct = 1;
	if (pct > 99) pct = 99;
	return pct;
}

// How much decoded audio is waiting in the PCM buffer
EXPORT int get_buffered_ms() {
	if (sample_rate_out <= 0) return 0;
	return (int) ((int64_t) get_buff_fill() * 1000 / sample_rate_out);
}

// Snapshot of the byte stream state, for the in-app console graph.
// Returns whether a stream is active.
EXPORT int get_stream_stats(
		long long *size, long long *start, long long *end, long long *pos,
		long long *meta, int *net, int *eof) {
	pthread_mutex_lock(&bs.mut);
	int active = bs.active ? 1 : 0;
	*size = (long long) bs.file_size;
	*start = (long long) bs.win_start;
	*end = (long long) (bs.win_start + bs.filled);
	*pos = (long long) bs.read_pos;
	*meta = (long long) stream_meta_end;
	*net = bs.net ? 1 : 0;
	*eof = bs.eof ? 1 : 0;
	pthread_mutex_unlock(&bs.mut);
	return active;
}

/* EXPORT int get_latency() { */
/*	return active_latency / 1000; */
/* } */

EXPORT int feed_ready(int request_size) {
	if (mode != STOPPED && high_mark - get_buff_fill() > request_size && codec == FEED) return 1;
	return 0;
}

EXPORT void feed_raw(int len, char* data) {
	if (feed_ready(len) == 0) return;
	buffer_lock();
	read_to_buffer_char16(data, len);
	buffer_unlock();
}

EXPORT void set_subtrack(int n) {
	subtrack = n;
}

EXPORT void print_status() {
	log_msg(LOG_INFO, "command is %d, mode is %d, gate is %f", command, mode, gate);
}

EXPORT float* get_vis_side_buffer(){
	return vis_side_buffer;
	}

EXPORT int get_vis_side_buffer_fill(){
	return vis_side_fill;
	}

EXPORT void reset_vis_side_buffer(){
	vis_side_fill = 0;
	}

EXPORT int phazor_shutdown() {
	while (command != NONE || stream_loading) {
		bs_cancel();
		usleep(1000);
	}
	bs_cancel();
	command = EXIT;
	return 0;
}
