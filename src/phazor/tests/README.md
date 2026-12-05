The multichannel tests encode FLAC fixtures with libFLAC, Vorbis fixtures with
libvorbisenc, and Opus fixtures with FFmpeg's libopus encoder. They load files
through Phazor's byte stream and decoders and capture the PCM output without
opening an audio device:

```sh
python -m pytest src/tauon/tests/test_phazor_multichannel.py
```

They require a C compiler, pkg-config, Python development headers, and Phazor's
native development libraries, including libvorbisenc and libogg for fixture
encoding. Opus tests also require FFmpeg with libopus. The capture bridge is
compiled into a temporary directory; it does not replace the application's
audio library.

Coverage includes speaker routing, 16/24/32-bit decoding, resampling, stereo
downmix headroom, mixed-layout gapless playback, crossfades, seeking, independent
EQ state, linked compression, volume, pause/stop, device layout changes,
underruns, and ring-buffer wraparound. Vorbis and Opus routing and seek output
are compared with direct codec-library decoding. Chained Ogg streams cover
channel-layout changes and Vorbis sample-rate changes.

PCM output follows the configured device speakers, up to eight channels.
FLAC, Ogg Vorbis, and Opus preserve standard mono through 7.1 speaker layouts.
Opus mapping families 0 and 1 are supported; unlabelled and ambisonic channel
maps are rejected because they cannot be routed as standard speaker layouts.
Stereo sources use only the front speakers. Missing centre and surround
speakers are folded into available main speakers with shared attenuation to
reserve downmix headroom. LFE is routed only to an LFE speaker; Tauon does not
perform bass management. Unknown layouts fall back to stereo. Force stereo
output in Audio settings overrides automatic PCM output; direct DSD keeps its
separate output path.

Before releasing, verify speaker-labelled quad, 5.1 and 7.1 files on physical
surround devices using both miniaudio and PipeWire, including system profile
changes and switching between surround output and headphones.
