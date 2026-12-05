// Device-free capture of the production decoders and PCM output path.
#include "../phazor.c"
#include <FLAC/stream_encoder.h>
#include <vorbis/vorbisenc.h>

static int capture_blocksize = 1024;

EXPORT int capture_init(void) {
	pthread_mutex_init(&buffer_mutex, NULL);
	src = src_new(SRC_SINC_FASTEST, 2, &error);
	config_resample_quality = SRC_SINC_FASTEST;
	pcm_src = src_new(SRC_SINC_FASTEST, 2, &error);
	pcm_src_channels = 2;
	dec = FLAC__stream_decoder_new();
	config_stream_buffer_mb = 4;
	return src != NULL && pcm_src != NULL && dec != NULL;
}

EXPORT void capture_reset(int rate, int channels, const int *map) {
	stop_decoder();
	capture_blocksize = 1024;
	buff_reset();
	config_pre_roll_ms = 0;
	pre_roll_remaining = 0;
	pre_roll_waiting_format = false;
	memset(pcm_buffer, 0, sizeof(pcm_buffer));
	memset(pcm_mask, 0, sizeof(pcm_mask));
	pcm_mixer_set_layout(&output_mixer, channels, map);
	pcm_mixer_set_layout(&analysis_mixer, 2, pcm_flac_layout[2]);
	sample_rate_out = current_sample_rate = rate;
	sample_rate_src = 0;
	gate = volume_on = volume_want = 1.0f;
	rg_value_current = rg_value_pending = rg_output_correction = rg_output_correction_target = 1.0f;
	rg_output_boundary_pending = false;
	rg_output_correction_ramp_remaining = 0;
	config_volume_power = 1;
	config_resample = 1;
	config_always_ffmpeg = 0;
	position_count = 0;
	fade_fill = fade_position = 0;
	fade_mini = 1.0f;
	fade_lockout = false;
	eq_enabled = eq_active = 0;
	eq_reset_state();
	limiter_reset_state();
	rg_compressor_enabled = 0;
	rg_compressor_disable_pending = 0;
	rg_compressor_reset_state();
	mode = PLAYING;
	command = NONE;
	next_ready = 0;
	load_target_seek = 0;
	reset_set = false;
	peak_l = peak_r = 0.0f;
	vis_side_fill = 0;
}

EXPORT int capture_encode(const char *path, int channels, int rate, int depth,
		int frames, const int32_t *data) {
	FLAC__StreamEncoder *encoder = FLAC__stream_encoder_new();
	if (encoder == NULL) return 0;
	FLAC__stream_encoder_set_channels(encoder, channels);
	FLAC__stream_encoder_set_sample_rate(encoder, rate);
	FLAC__stream_encoder_set_bits_per_sample(encoder, depth);
	FLAC__stream_encoder_set_total_samples_estimate(encoder, frames);
	FLAC__stream_encoder_set_streamable_subset(encoder, false);
	FLAC__stream_encoder_set_blocksize(encoder, capture_blocksize);
	bool ok = FLAC__stream_encoder_init_file(encoder, path, NULL, NULL) == FLAC__STREAM_ENCODER_INIT_STATUS_OK;
	if (ok) ok = FLAC__stream_encoder_process_interleaved(encoder, data, frames);
	if (!FLAC__stream_encoder_finish(encoder)) ok = false;
	FLAC__stream_encoder_delete(encoder);
	return ok;
}

EXPORT int capture_encode_vorbis(const char *path, int channels, int rate,
		int frames, const int32_t *data) {
	vorbis_info info;
	vorbis_comment comments;
	vorbis_dsp_state dsp;
	vorbis_block block;
	ogg_stream_state stream;
	ogg_page page;
	ogg_packet packet, headers[3];
	static int serial = 1;
	vorbis_info_init(&info);
	if (vorbis_encode_init_vbr(&info, channels, rate, 0.8f) != 0) {
		vorbis_info_clear(&info);
		return 0;
	}
	FILE *file = fopen(path, "wb");
	if (file == NULL) {
		vorbis_info_clear(&info);
		return 0;
	}
	vorbis_comment_init(&comments);
	vorbis_analysis_init(&dsp, &info);
	vorbis_block_init(&dsp, &block);
	ogg_stream_init(&stream, serial++);
	vorbis_analysis_headerout(&dsp, &comments, &headers[0], &headers[1], &headers[2]);
	for (int i = 0; i < 3; i++) ogg_stream_packetin(&stream, &headers[i]);
	while (ogg_stream_flush(&stream, &page)) {
		fwrite(page.header, 1, page.header_len, file);
		fwrite(page.body, 1, page.body_len, file);
	}
	int used = 0;
	static const int order[9][8] = {
		{0}, {0}, {0, 1}, {0, 2, 1}, {0, 1, 2, 3}, {0, 2, 1, 3, 4},
		{0, 2, 1, 4, 5, 3}, {0, 2, 1, 5, 6, 4, 3}, {0, 2, 1, 6, 7, 4, 5, 3},
	};
	do {
		int count = frames - used < 1024 ? frames - used : 1024;
		float **buffer = vorbis_analysis_buffer(&dsp, count);
		for (int c = 0; c < channels; c++) {
			int input = order[channels][c];
			for (int f = 0; f < count; f++) buffer[c][f] = data[(used + f) * channels + input] / 8388608.0f;
		}
		vorbis_analysis_wrote(&dsp, count);
		while (vorbis_analysis_blockout(&dsp, &block) == 1) {
			vorbis_analysis(&block, NULL);
			vorbis_bitrate_addblock(&block);
			while (vorbis_bitrate_flushpacket(&dsp, &packet)) {
				ogg_stream_packetin(&stream, &packet);
				while (ogg_stream_pageout(&stream, &page)) {
					fwrite(page.header, 1, page.header_len, file);
					fwrite(page.body, 1, page.body_len, file);
				}
			}
		}
		used += count;
		if (count == 0) break;
	} while (true);
	bool ok = !ferror(file);
	fclose(file);
	ogg_stream_clear(&stream);
	vorbis_block_clear(&block);
	vorbis_dsp_clear(&dsp);
	vorbis_comment_clear(&comments);
	vorbis_info_clear(&info);
	return ok;
}

EXPORT int capture_ogg_reference(const char *path, int opus, int seek_ms, int capacity, float *data) {
	int used = 0;
	if (opus) {
		int result;
		OggOpusFile *file = op_open_file(path, &result);
		if (file == NULL) return -1;
		int channels = op_channel_count(file, -1);
		if (seek_ms > 0 && op_pcm_seek(file, (int64_t) seek_ms * 48) != 0) {
			op_free(file);
			return -1;
		}
		while (used < capacity) {
			int count = op_read_float(file, data + used * channels, (capacity - used) * channels, NULL);
			if (count == OP_HOLE) continue;
			if (count <= 0) break;
			used += count;
		}
		op_free(file);
	} else {
		OggVorbis_File file;
		if (ov_fopen(path, &file) != 0) return -1;
		int channels = ov_info(&file, -1)->channels;
		if (seek_ms > 0 && ov_time_seek(&file, seek_ms / 1000.0) != 0) {
			ov_clear(&file);
			return -1;
		}
		while (used < capacity) {
			float **buffer;
			long count = ov_read_float(&file, &buffer, capacity - used, NULL);
			if (count == OV_HOLE) continue;
			if (count <= 0) break;
			for (int f = 0; f < count; f++) {
				for (int c = 0; c < channels; c++) data[(used + f) * channels + c] = buffer[c][f];
			}
			used += count;
		}
		ov_clear(&file);
	}
	return used;
}

EXPORT int capture_load(const char *path, int seek_ms) {
	snprintf(load_target_file, sizeof(load_target_file), "%s", path);
	load_target_seek = seek_ms;
	load_target_net = 0;
	mode = PLAYING;
	return load_next() == 0;
}

EXPORT int capture_decode(void) {
	for (int i = 0; i < 1000 && mode == PLAYING; i++) {
		if (get_buff_fill() >= BUFF_SAFE) return -1;
		pump_decode();
	}
	return mode == ENDING ? get_buff_fill() : -1;
}

EXPORT int capture_step(void) {
	while (mode == PLAYING && get_buff_fill() < 8192) pump_decode();
	return get_buff_fill();
}

EXPORT void capture_output(int channels, const int *map) {
	pcm_mixer_set_layout(&output_mixer, channels, map);
}

EXPORT void capture_queue(const char *path) {
	snprintf(load_target_file, sizeof(load_target_file), "%s", path);
	load_target_seek = 0;
	next_ready = 1;
}

EXPORT void capture_rg_boundary(float gain) {
	rg_byte = high;
	rg_output_pending_base = 1.0f;
	rg_output_pending_correction = gain;
	rg_output_boundary_pending = true;
}

EXPORT void capture_seek(int milliseconds) {
	load_target_seek = 0;
	seek_pcm(milliseconds, mode == PAUSED);
	gate = 1.0f;
}

EXPORT void capture_block(int frames) { capture_blocksize = frames; }

EXPORT void capture_state(int state) { mode = state; }

EXPORT int capture_pause(void) {
	out_thread_running = true;
	pause();
	out_thread_running = false;
	return mode;
}

EXPORT void capture_pre_roll(int rate) {
	pthread_mutex_lock(&buffer_mutex);
	sample_rate_out = current_sample_rate = rate;
	arm_pre_roll(rate);
	pthread_mutex_unlock(&buffer_mutex);
}

EXPORT void capture_wait_format(int waiting) {
	pthread_mutex_lock(&buffer_mutex);
	pre_roll_waiting_format = waiting;
	pthread_mutex_unlock(&buffer_mutex);
}

EXPORT void capture_dsd_pre_roll(int rate, int channels) {
	dsd_info.rate = rate * 8;
	dsd_info.channels = channels;
	dsd_bytes_played = 0;
	capture_pre_roll(rate);
}

EXPORT void capture_gain(float gain) { volume_on = volume_want = gain; }
EXPORT void capture_rg(float gain) { rg_output_correction = rg_output_correction_target = gain; }
EXPORT void capture_compressor(int enabled) { rg_compressor_enabled = enabled; }
EXPORT void capture_eq(float gain) {
	memset(eq_band_gain_db, 0, sizeof(eq_band_gain_db));
	eq_band_gain_db[5] = gain;
	eq_enabled = 1;
	eq_dirty = true;
}

EXPORT void capture_fade(int frames) {
	fade_fill = frames < get_buff_fill() ? frames : get_buff_fill();
	for (int i = 0; i < fade_fill; i++) {
		int at = (low + i) % watermark;
		for (int c = 0; c < PCM_SPEAKERS; c++) fade_buffer[c][i] = pcm_buffer[c][at];
		fade_mask[i] = pcm_mask[at];
	}
	buff_reset();
	fade_position = 0;
	fade_lockout = false;
}

EXPORT void capture_stereo(float left, float right, int frames) {
	for (int i = 0; i < frames; i++) {
		bfl[high] = left;
		bfr[high] = right;
		fade_fx();
		high++;
		buff_cycle();
	}
}

EXPORT void capture_cleanup(void) {
	stop_decoder();
	FLAC__stream_decoder_delete(dec);
	src_delete(src);
	src_delete(pcm_src);
	free(bs.buf);
	bs.buf = NULL;
}

// The miniaudio output path's float to integer conversion, and miniaudio's
// own for comparison. bytes as in pcm_float_to_int.
EXPORT void capture_float_to_int(const float *src, void *dst, int count, int bytes) {
	pcm_float_to_int(src, dst, count, bytes);
}

EXPORT void capture_ma_float_to_int(const float *src, void *dst, int count, int bytes) {
	ma_format format = bytes == 1 ? ma_format_u8 : bytes == 2 ? ma_format_s16 : bytes == 3 ? ma_format_s24 : ma_format_s32;
	ma_pcm_convert(dst, format, src, ma_format_f32, (ma_uint64) count, ma_dither_mode_none);
}
