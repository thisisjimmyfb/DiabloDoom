// d_replay.c - Instant replay: circular buffer of the last segment
// (525 captured frames). Outputs MP4 (H.264) for browser/Threads
// compatibility.
//
// A/V sync (variable frame rate): every captured frame carries a
// timestamp (I_GetTimeMS, the same SDL_GetTicks clock the audio
// thread runs on) and the audio-ring write position at capture time.
// At save time each recorded audio sample is placed at its
// wall-clock position (piecewise-linear map over the per-frame
// timestamp/write-position pairs, silence where the audio thread
// starved and produced nothing), so the audio track is exactly the
// video window's length and events land with their video frames,
// and the MP4 video track is written with per-frame durations taken
// from those timestamps instead of one fixed 1/35s duration. Audio
// is never sped up or slowed down: it plays at 44.1kHz, and the video
// track is timed to true capture time, so a segment captured at
// 40 fps plays back at 40 fps and one captured at 25 fps at 25 fps.
// Without this, video assumed 35 fps while audio ran in real time,
// and the two drifted apart mid-segment (about 0.9s in one measured
// clip) even though live play was in sync.
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <time.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <errno.h>
#include <math.h>     // lrint (replay_fit_sample)
#include <pthread.h>
#include "config.h"   // HAVE_LIBPNG (FRAMEDUMP)
#ifdef NO_X264
// No H.264 support: D_ReplaySaveMP4 will report unavailability.
#else
#include <x264.h>
#endif
#ifdef NO_FAAC
// No AAC support: replays will be video-only.
#else
#include <faac.h>
#endif
#include "doomdef.h"
#include "d_replay.h"
#include "../i_timer.h"
#include "i_video.h"
#include "v_video.h"
#include "../tables.h"
#include "m_argv.h"
#include "d_rlenv.h"
#include "d_loop.h"
#include "d_waypoint.h"
#include "w_wad.h"      // W_CacheLumpName (PLAYPAL)

// Declared here once (their definitions' headers aren't included).
boolean D_OnMuseVM(void);   // d_progress.c

// -capturedir <path>: where replay MP4s land, overriding the default
// doomshots directory. RL training gives each captured instance its
// own directory under the run dir (the instance's working directory
// is a temp dir that is deleted when the env closes).
static const char *replay_capture_dir = NULL;

void D_EnsureDoomshotsDir(void)
{
    // On Muse VMs: /tmp/doomshots (ephemeral, won't fill persistent storage).
    // On local machines: doomshots/ under the current folder (same place
    // screenshots land, easy to find next to the game).
    // The farm uploads interesting ones before they're lost on recycle.
    //
    // The default directory is always created, -capturedir or not:
    // screenshots (G_DoScreenShot) write to doomshots/ and rely on
    // this call to create it; -capturedir moves replays only.
    struct stat st;
    const char *dirs[2];
    int i;
    dirs[0] = D_OnMuseVM() ? "/tmp/doomshots" : "doomshots";
    dirs[1] = replay_capture_dir;
    for (i = 0; i < 2; i++)
    {
        if (dirs[i] && stat(dirs[i], &st) != 0)
        {
            if (mkdir(dirs[i], 0755) != 0 && errno != EEXIST)
                printf("[REPLAY] warning: cannot create %s/\n", dirs[i]);
        }
    }
}

// Returns the doomshots directory for this machine.
static const char *D_DoomshotsDir(void)
{
    if (replay_capture_dir)
        return replay_capture_dir;
    if (D_OnMuseVM())
        return "/tmp/doomshots";
    return "doomshots";
}

// True if `name` or its in-flight encode `name.tmp` exists. An encode
// writes <name>.tmp and renames it on success, so a segment still
// encoding is invisible under its final name -- checking only the
// final name would hand the same name to the next segment.
static int replay_name_taken(const char *name)
{
    struct stat st;
    char tmp[300];
    if (stat(name, &st) == 0)
        return 1;
    snprintf(tmp, sizeof(tmp), "%s.tmp", name);
    return stat(tmp, &st) == 0;
}

// Find an unused replay filename: /tmp/doomshots/diablodoom_YYYYMMDD_HHMMSS.mp4,
// with a numeric suffix if the timestamp is taken. Under -rlenv the
// timestamp carries milliseconds (diablodoom_YYYYMMDD_HHMMSS_mmm.mp4):
// an uncapped instance finishes a segment every few seconds.
void D_ReplayNextFilename(char *buf, size_t bufsz)
{
    struct timespec now_ts;
    time_t now;
    struct tm *tm;
    char stamp[80];   // room for any int the compiler can't rule out
    int i;
    clock_gettime(CLOCK_REALTIME, &now_ts);
    now = now_ts.tv_sec;
    tm = localtime(&now);
    if (rlenv)
        snprintf(stamp, sizeof(stamp), "%04d%02d%02d_%02d%02d%02d_%03d",
                 tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
                 tm->tm_hour, tm->tm_min, tm->tm_sec,
                 (int)(now_ts.tv_nsec / 1000000));
    else
        snprintf(stamp, sizeof(stamp), "%04d%02d%02d_%02d%02d%02d",
                 tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
                 tm->tm_hour, tm->tm_min, tm->tm_sec);
    for (i = 0; i < 100; i++)
    {
        const char *dir = D_DoomshotsDir();
        if (i == 0)
            snprintf(buf, bufsz, "%s/diablodoom_%s.mp4", dir, stamp);
        else
            snprintf(buf, bufsz, "%s/diablodoom_%s_%02d.mp4", dir, stamp, i);
        if (!replay_name_taken(buf))
            return;  // not taken
    }
    // Extremely unlikely: fall back to pid-suffixed name
    snprintf(buf, bufsz, "%s/diablodoom_%s_%d.mp4",
             D_DoomshotsDir(), stamp, (int)getpid());
}

static byte *replay_buffer = NULL;
// The same ring without the waypoint skull: FRAMEDUMP's consult frames
// come from here, so the skull draws in the replay only.
static byte *clean_buffer = NULL;
static int replay_head = 0;
static int replay_count = 0;
// Per-frame capture time (ms, I_GetTimeMS) and audio-ring write
// position (int16 samples, interleaved stereo) at capture time,
// indexed the same way as replay_buffer. These are what make the
// saved MP4 variable-frame-rate instead of assumed-35fps.
static uint32_t replay_frame_ts[REPLAY_MAXFRAMES];
static int replay_frame_audio[REPLAY_MAXFRAMES];
// Consult frames (2026-12-06, REPLAYSKIP): kept in the ring for FRAMEDUMP,
// left out of the MP4s, their audio not taken.
static byte replay_frame_skip[REPLAY_MAXFRAMES];
// The waypoint skull's place in each ring frame (2026-12-23, -replaywaypoint): drawn
// into the MP4's copy at the segment save, so FRAMEDUMP's frames (the VLM's recent
// frames) stay without it.
static wp_place_t replay_frame_wp[REPLAY_MAXFRAMES];
static volatile int replay_skip = 0;
static int replay_autocapture = 0;   // -autocapture: save every segment
// Frames in the ring since the last capture restart, capped at a full ring
// (2026-12-04, FRAMEDUMP): a segment save clears replay_count but leaves
// the frames in place, so a dump still reaches back a full 15 seconds.
static int replay_filled = 0;
static volatile int replay_encode_busy = 0;  // an encode job is in flight

void D_ReplaySetAutoCapture(int on)
{
    replay_autocapture = on;
}

void D_ReplaySkip(int on)
{
    replay_skip = on;
}

// The replay clock under -rlenv with sound (2026-12-08): the wall clock,
// stopped while a decision wait has the audio paused, so video and audio
// keep one clock.
static uint32_t replay_paused_ms = 0;
static uint32_t replay_pause_at = 0;
static int replay_paused = 0;

void D_ReplayClockPause(int on)
{
    uint32_t now = (uint32_t)I_GetTimeMS();
    if (on && !replay_paused)
        replay_pause_at = now;
    else if (!on && replay_paused)
        replay_paused_ms += now - replay_pause_at;
    replay_paused = on;
}

// Pending capture-restart request (see D_ReplayRequestRestartOnLoad).
// Set only by the FIFO driver LOAD command; consumed by G_DoLoadGame.
static int replay_restart_requested = 0;

void D_ReplayRequestRestartOnLoad(void)
{
    replay_restart_requested = 1;
}

int D_ReplayTakeRestartRequest(void)
{
    int r = replay_restart_requested;
    replay_restart_requested = 0;
    return r;
}

// Restart continuous capture: drop the in-progress segment so the next
// segment starts clean at the newly loaded world. Called when any load
// completes (G_DoLoadGame) — a load cut must never straddle a segment.
// An encode already in flight is untouched: it holds its own snapshot
// of purely pre-load frames and lands as its own segment. The next
// save fires only once the count rebuilds to a full segment, so the
// audio window at save time is post-load too.
void D_ReplayRestartCapture(void)
{
    replay_count = 0;
    replay_head = 0;
    replay_filled = 0;
    printf("[REPLAY] capture restarted (load)\n");
}

// Audio ring buffer: 44.1kHz stereo 16-bit PCM, sized to cover a
// full video segment even when capture runs slow. A segment is 525
// frames, which is 15s at 35 fps but 21s at 25 fps, so a 15s ring
// would already have overwritten the first seconds of audio on a
// slow segment. 30s covers capture down to about 17 fps.
#define REPLAY_AUDIO_RATE 44100
#define REPLAY_AUDIO_CHANNELS 2
#define REPLAY_AUDIO_SECS 30
#define REPLAY_AUDIO_SAMPLES (REPLAY_AUDIO_RATE * REPLAY_AUDIO_SECS)
#define REPLAY_AUDIO_BYTES (REPLAY_AUDIO_SAMPLES * REPLAY_AUDIO_CHANNELS * 2)
// The smoothing of a sound segment's frame times (2026-12-09): frames each
// side of the centred average, ~170 ms at 35 fps.
#define REPLAY_SMOOTH 6
static int16_t *replay_audio_buf = NULL;
static volatile int replay_audio_write = 0; // write position (samples, mono count)

// -replaywaypoint (2026-12-03): the waypoint skull drawn into the video
// (training's games, and the farm's: doom_loop.sh REPLAY_WAYPOINT); a normal
// game has none. Only the MP4s since 2026-12-23, never FRAMEDUMP's frames.
static boolean replay_waypoint = false;

void D_ReplayInit(void)
{
    int p = M_CheckParmWithArgs("-capturedir", 1);
    replay_waypoint = M_CheckParm("-replaywaypoint") > 0;
    if (p > 0)
        replay_capture_dir = myargv[p + 1];
    D_EnsureDoomshotsDir();
    if (replay_buffer) return;
    replay_buffer = malloc(REPLAY_MAXFRAMES * REPLAY_FRAME_SIZE);
    clean_buffer = malloc(REPLAY_MAXFRAMES * REPLAY_FRAME_SIZE);
    if (clean_buffer)
        memset(clean_buffer, 0, REPLAY_MAXFRAMES * REPLAY_FRAME_SIZE);
    if (replay_buffer) {
        memset(replay_buffer, 0, REPLAY_MAXFRAMES * REPLAY_FRAME_SIZE);
        printf("[REPLAY] buffer ready: %d frames\n", REPLAY_MAXFRAMES);
    }
    // Audio ring buffer. None under -rlenv with -nosound (training's
    // instances): segments are video-only (the snapshot returns no PCM).
    // if (!replay_audio_buf && !rlenv) {   (every -rlenv game, until 2026-12-06: drive.py keeps its sound)
    if (!replay_audio_buf && !(rlenv && M_CheckParm("-nosound"))) {
        replay_audio_buf = malloc(REPLAY_AUDIO_BYTES);
        if (replay_audio_buf) {
            memset(replay_audio_buf, 0, REPLAY_AUDIO_BYTES);
            printf("[REPLAY] audio buffer ready: %d secs\n", REPLAY_AUDIO_SECS);
        }
    }
}

// Called from SDL_mixer post-mix hook (audio thread). Copies mixed stereo
// 16-bit audio into the ring buffer. Must be lock-free and fast.
void D_ReplayAudioHook(void *udata, uint8_t *stream, int len)
{
    int16_t *src = (int16_t *)stream;
    int samples = len / 2; // 16-bit samples (stereo interleaved)
    int i;
    (void)udata;
    if (!replay_audio_buf || replay_skip)
        return;
    for (i = 0; i < samples; i++) {
        // Ring buffer holds interleaved stereo samples.
        // write pos is in samples (not frames).
        int pos = replay_audio_write % (REPLAY_AUDIO_SAMPLES * REPLAY_AUDIO_CHANNELS);
        replay_audio_buf[pos] = src[i];
        replay_audio_write++;
    }
}

static int replay_wait_idle(int timeout_ms);

void D_ReplayTick(void)
{
    if (!replay_buffer || !I_VideoBuffer) return;
    // Timestamp first, then copy: the timestamp and audio position
    // describe this frame, and the audio thread can advance the
    // write position at any moment, so read it at capture time.
    //
    // Under -rlenv the timestamp is game time (gametic at 35 tics/s),
    // not the wall clock: the instance runs uncapped (singletics) and
    // its clock stands still while it blocks at a decision, so
    // wall-clock durations would turn a segment into fast-forward
    // broken by frozen frames. One frame is drawn per tic, so game
    // time plays every segment back at a steady 35 fps.
    // With sound (drive.py, paced to real time) it is the wall clock
    // less the audio's paused time (2026-12-08): the audio runs on the
    // wall clock, and game time drifted from it. Consult frames are cut
    // by REPLAYSKIP.
    // if (rlenv)   (every -rlenv game, until 2026-12-08)
    if (rlenv && replay_audio_buf)
        replay_frame_ts[replay_head] = (uint32_t)I_GetTimeMS() - replay_paused_ms;
    else if (rlenv)
    {
        replay_frame_ts[replay_head] =
            (uint32_t)(((uint64_t)gametic * 1000) / REPLAY_FPS);
    }
    else
        replay_frame_ts[replay_head] = (uint32_t)I_GetTimeMS();
    replay_frame_audio[replay_head] = replay_audio_write;
    replay_frame_skip[replay_head] = (byte)replay_skip;
    memcpy(replay_buffer + (replay_head * REPLAY_FRAME_SIZE),
           I_VideoBuffer, REPLAY_FRAME_SIZE);
    if (clean_buffer)
        memcpy(clean_buffer + (replay_head * REPLAY_FRAME_SIZE),
               I_VideoBuffer, REPLAY_FRAME_SIZE);
    // The waypoint skull, in the video only (2026-12-03): the scene the
    // policy sees has none. Only with -replaywaypoint; its place kept, drawn
    // at the segment save (2026-12-23).
    // D_WaypointDrawTo(replay_buffer + (replay_head * REPLAY_FRAME_SIZE));   (every game's video, until 2026-12-03)
    // if (replay_waypoint)   (into the ring, so FRAMEDUMP's frames too, until 2026-12-23)
    //     D_WaypointDrawTo(replay_buffer + (replay_head * REPLAY_FRAME_SIZE));
    replay_frame_wp[replay_head].lump = -1;
    if (replay_waypoint)
        D_WaypointPlace(&replay_frame_wp[replay_head]);
    replay_head = (replay_head + 1) % REPLAY_MAXFRAMES;
    if (replay_count < REPLAY_MAXFRAMES) replay_count++;
    if (replay_filled < REPLAY_MAXFRAMES) replay_filled++;

    // Continuous capture: the moment the buffer holds a full segment,
    // queue its encode (async, on the encoder thread) and start the
    // next segment -- D_ReplaySaveMP4 snapshots and clears the ring.
    // If the encoder is still busy with the previous segment, hold:
    // the ring keeps the newest frames (oldest overwritten) and the
    // save fires the tic the encoder frees up, so the segment that
    // lands is always a full 15 seconds.
    //
    // Under -rlenv the game waits for the encoder instead: game time
    // costs nothing to pause there, and holding would overwrite frames
    // (an uncapped instance fills a segment faster than x264 encodes
    // one), leaving gaps in the footage.
    if (replay_autocapture && replay_count >= REPLAY_MAXFRAMES && rlenv)
        replay_wait_idle(60000);
    if (replay_autocapture && replay_count >= REPLAY_MAXFRAMES
        && !replay_encode_busy)
    {
        char name[256];
        D_ReplayNextFilename(name, sizeof(name));
        D_ReplaySaveMP4(name);
    }
}

int D_ReplayFrameCount(void) { return replay_count; }

// FRAMEDUMP (2026-12-04): one ring frame as a 2x (640x400) palette PNG,
// through v_video.c's V_WritePNG since 2026-12-09; its own writer before
// (WritePNGfile then wrote only full-screen buffers, at the aspect setting's scale):
#if 0
// FRAMEDUMP (2026-12-04): one ring frame as a 2x (640x400) palette PNG.
// Its own writer: v_video.c's WritePNGfile writes only full-screen buffers.
#ifdef HAVE_LIBPNG
#include <png.h>
static void framedump_png_error(png_structp p, png_const_charp msg)
{
    printf("[FRAMEDUMP] libpng error: %s\n", msg);
    png_longjmp(p, 1);
}

static int framedump_write(const char *name, const byte *src, const byte *pal)
{
    FILE *f;
    png_structp png;
    png_infop info;
    png_color colors[256];
    static byte row[2 * REPLAY_WIDTH];
    int x, y, i;

    f = fopen(name, "wb");
    if (!f)
        return -1;
    png = png_create_write_struct(PNG_LIBPNG_VER_STRING, NULL, framedump_png_error, NULL);
    info = png ? png_create_info_struct(png) : NULL;
    if (!png || !info || setjmp(png_jmpbuf(png)))
    {
        png_destroy_write_struct(&png, info ? &info : NULL);
        fclose(f);
        return -1;
    }
    png_init_io(png, f);
    png_set_IHDR(png, info, 2 * REPLAY_WIDTH, 2 * REPLAY_HEIGHT, 8, PNG_COLOR_TYPE_PALETTE,
                 PNG_INTERLACE_NONE, PNG_COMPRESSION_TYPE_DEFAULT, PNG_FILTER_TYPE_DEFAULT);
    for (i = 0; i < 256; i++)
    {
        colors[i].red = pal[3 * i];
        colors[i].green = pal[3 * i + 1];
        colors[i].blue = pal[3 * i + 2];
    }
    png_set_PLTE(png, info, colors, 256);
    png_write_info(png, info);
    for (y = 0; y < REPLAY_HEIGHT; y++)
    {
        for (x = 0; x < REPLAY_WIDTH; x++)
            row[2 * x] = row[2 * x + 1] = src[y * REPLAY_WIDTH + x];
        png_write_row(png, row);
        png_write_row(png, row);
    }
    png_write_end(png, info);
    png_destroy_write_struct(&png, &info);
    fclose(f);
    return 0;
}
#endif
#endif

// FRAMEDUMP (2026-12-04): `count` frames spread evenly over the ring's last
// `span` frames, oldest first (the newest and the span's oldest always among
// them), as PNGs <stem>_NN.png,
// 2x (640x400) in the base palette (the ring keeps no per-frame palette: no
// damage or pickup flash). Reads the ring only: the replay and continuous
// capture are untouched. Returns the number written, -1 without a buffer or
// libpng.
int D_ReplayDumpFrames(const char *stem, int count, int span)
{
#ifdef HAVE_LIBPNG
    byte *pal;
    int n, start, i, k, written = 0;
    char name[256];

    if (!replay_buffer)
        return -1;
    pal = W_CacheLumpName("PLAYPAL", 1);
    n = span;
    if (n > replay_filled)
        n = replay_filled;
    if (n <= 0)
        return 0;                         // nothing captured yet (a game's first tics)
    start = (replay_head - n + REPLAY_MAXFRAMES) % REPLAY_MAXFRAMES;
    if (count > n)
        count = n;
    if (count < 1)
        count = 1;
    for (i = 0; i < count; i++)
    {
        k = count == 1 ? n - 1 : (int)(((long)i * (n - 1) + (count - 1) / 2) / (count - 1));
        snprintf(name, sizeof(name), "%s_%02d.png", stem, written + 1);
        // if (framedump_write(name, replay_buffer + ((start + k) % REPLAY_MAXFRAMES) * REPLAY_FRAME_SIZE, pal) == 0)
        if (V_WritePNG(name, (clean_buffer ? clean_buffer : replay_buffer) + ((start + k) % REPLAY_MAXFRAMES) * REPLAY_FRAME_SIZE,
                       REPLAY_WIDTH, REPLAY_HEIGHT, pal, 2, 2) == 0)
            written++;
    }
    return written;
#else
    (void) stem; (void) count; (void) span;
    return -1;
#endif
}

typedef struct { byte *data; int len; int cap; } mem_buf_t;
static void buf_append(mem_buf_t *m, const void *data, int size) {
    if (m->len + size > m->cap) {
        m->cap = (m->cap + size) * 2 + 1024;
        m->data = realloc(m->data, m->cap);
    }
    memcpy(m->data + m->len, data, size);
    m->len += size;
}

// Big-endian writers for MP4
static void mp4_w32(FILE *f, unsigned int v) {
    fputc((v>>24)&0xff,f); fputc((v>>16)&0xff,f);
    fputc((v>>8)&0xff,f); fputc(v&0xff,f);
}
static void mp4_w16(FILE *f, unsigned int v) {
    fputc((v>>8)&0xff,f); fputc(v&0xff,f);
}
static void mp4_w64(FILE *f, unsigned long long v) {
    mp4_w32(f, (unsigned int)((v>>32)&0xffffffff));
    mp4_w32(f, (unsigned int)(v&0xffffffff));
}

// Close an MP4 box: write its size (from pos, where its size field is,
// to the current position) at pos, then return to the end.
static void mp4_end_box(FILE *f, long pos)
{
    long end = ftell(f);
    fseek(f, pos, SEEK_SET);
    mp4_w32(f, (unsigned int)(end - pos));
    fseek(f, end, SEEK_SET);
}

#ifndef NO_X264
// RGB (packed, 24-bit) -> YUV420P into x264 picture planes (BT.601).
static void rgb_to_yuv420p(byte *rgb, x264_picture_t *pic, int w, int h)
{
    int x, y, dx, dy;
    byte *yp = pic->img.plane[0];
    byte *up = pic->img.plane[1];
    byte *vp = pic->img.plane[2];
    int ys = pic->img.i_stride[0];
    int uvs = pic->img.i_stride[1];
    for (y = 0; y < h; y++) {
        for (x = 0; x < w; x++) {
            int r = rgb[(y*w+x)*3+0];
            int g = rgb[(y*w+x)*3+1];
            int b = rgb[(y*w+x)*3+2];
            int Y = (77*r + 150*g + 29*b) >> 8;
            yp[y*ys+x] = (byte)(Y < 0 ? 0 : (Y > 255 ? 255 : Y));
            if ((x & 1) == 0 && (y & 1) == 0) {
                // 2x2 chroma average (solid color from NN upscale, but average anyway)
                int r2 = 0, g2 = 0, b2 = 0, cnt = 0;
                int U, V;
                for (dy = 0; dy < 2 && y+dy < h; dy++)
                    for (dx = 0; dx < 2 && x+dx < w; dx++) {
                        r2 += rgb[((y+dy)*w+x+dx)*3+0];
                        g2 += rgb[((y+dy)*w+x+dx)*3+1];
                        b2 += rgb[((y+dy)*w+x+dx)*3+2];
                        cnt++;
                    }
                r2 /= cnt; g2 /= cnt; b2 /= cnt;
                U = (((-43*r2 - 84*g2 + 127*b2) >> 8) + 128);
                V = (((127*r2 - 106*g2 - 21*b2) >> 8) + 128);
                up[(y/2)*uvs + (x/2)] = (byte)(U < 0 ? 0 : (U > 255 ? 255 : U));
                vp[(y/2)*uvs + (x/2)] = (byte)(V < 0 ? 0 : (V > 255 ? 255 : V));
            }
        }
    }
}
#endif

#ifndef NO_FAAC
// Encode the 15-second audio ring buffer to raw AAC frames (AAC-LC,
// 44.1kHz stereo, ~128kbps). On success returns the frame count (>0) and
// fills outputs; the caller owns each aframes[i].data, the aframes array,
// and the asc copy. Returns 0 when no audio is available or encoding
// failed (caller should fall back to video-only).
// Raw ring slice: play the audio back properly (2026-11-11, at the
// user's direction). The recorded audio is copied verbatim from the
// ring buffer, in order, at its natural 44100 Hz rate — no remapping
// to wall-clock, no interpolation, no silence padding, no resampling.
// The per-frame (ts, aud) pairs captured together in D_ReplayTick
// are used ONLY to compute the audio track's start offset (see
// D_ReplaySaveMP4), never to move individual samples: the timestamps
// synchronize the track with in-game events, the samples themselves
// stay untouched. The slice runs from aud[0] (the write position
// when the first video frame was captured) to aud[n-1] plus a tail
// covering the last frame's duration at the local rate (tail_rate).
// The tail is clamped to the current write position so no unwritten
// sample is read. Samples already overwritten in the ring come out
// as silence (should not happen: the ring is 30s, the window 15s).
// Returns NULL when audio capture is not running. Caller owns the
// buffer; *samples_per_chan_out is the per-channel sample count.
// Differences are computed in signed int arithmetic so they stay
// correct across the write counter wrapping.
static int16_t *replay_snapshot_pcm_raw(
    const int *aud, int n,
    uint32_t prev_dur_ms, double tail_rate,
    uint32_t *samples_per_chan_out)
{
    int total = REPLAY_AUDIO_SAMPLES * REPLAY_AUDIO_CHANNELS; // int16 count
    int wpos;
    int16_t *pcm;
    int audio_start, audio_end;
    int i;

    *samples_per_chan_out = 0;
    if (!replay_audio_buf || n < 1)
        return NULL;
    wpos = replay_audio_write;

    // Stereo frame boundaries: the ring is interleaved stereo
    // (L, R, L, R, ...), so align the window to even int16 indices.
    audio_start = aud[0] & ~1;
    audio_end = aud[n - 1] + (int)(prev_dur_ms * tail_rate);
    if (audio_end & 1)
        audio_end++;
    // Never read past what the mixer has actually produced.
    if (audio_end > (wpos & ~1))
        audio_end = wpos & ~1;
    if (audio_end <= audio_start)
        return NULL;
    {
        uint32_t samples_per_chan = (uint32_t)((audio_end - audio_start) / 2);
        int out_len = (int)(samples_per_chan * REPLAY_AUDIO_CHANNELS);
        pcm = malloc((size_t)out_len * 2);
        if (!pcm)
            return NULL;
        for (i = 0; i < out_len; i++) {
            int p = audio_start + i;
            int age = wpos - p; // 0 = just written, positive = older
            int idx;
            if (age < 0 || age >= total) {
                pcm[i] = 0; // not yet written, or already overwritten
                continue;
            }
            idx = p % total;
            if (idx < 0)
                idx += total;
            pcm[i] = replay_audio_buf[idx];
        }
        *samples_per_chan_out = samples_per_chan;
        return pcm;
    }
}

// One stereo frame at ring position sp (stereo frames, fractional), linearly
// interpolated; silence where the ring has not been written or was overwritten.
static void replay_fit_sample(int16_t *out, double sp, int wpos, int total)
{
    int f = (int) sp, c;
    double t = sp - f;
    for (c = 0; c < 2; c++)
    {
        int p0 = f * 2 + c, p1 = p0 + 2;
        if (p0 < 0 || p1 >= wpos || wpos - p0 >= total)
        {
            out[c] = 0;
            continue;
        }
        out[c] = (int16_t) lrint(replay_audio_buf[p0 % total] * (1.0 - t) + replay_audio_buf[p1 % total] * t);
    }
}

// Under -rlenv with sound (2026-12-09, the user's call): the recorded audio
// fitted to the video's own timeline, so the video plays at real speed and the
// two stay in step. The dummy audio driver records 1-2.4% fewer samples than the
// wall clock, steadily (130-180 ms short by a segment's end), so the audio is
// stretched that much: knots every REPLAY_FIT_KNOT frames tie the video time
// ts[k] to the ring position aud[k], and between knots each output sample reads
// the ring linearly interpolated. An interval with less than REPLAY_FIT_MIN of
// its time recorded (a stall) plays its samples at their own rate, then silence,
// instead of stretching them out. Past the last frame, the tail at tail_rate.
// A desktop game's audio stays as recorded (replay_snapshot_pcm_raw).
#define REPLAY_FIT_KNOT 70      // frames between knots: about 2 s
#define REPLAY_FIT_MIN  0.8     // the least share of an interval's time recorded, to stretch
static int16_t *replay_snapshot_pcm_fit(
    const uint32_t *ts, const int *aud, int n,
    uint32_t window_ms, double tail_rate,
    uint32_t *samples_per_chan_out)
{
    int total = REPLAY_AUDIO_SAMPLES * REPLAY_AUDIO_CHANNELS; // int16 count
    int wpos = replay_audio_write;
    double per_ms = (double) REPLAY_AUDIO_RATE / 1000.0;      // stereo frames per ms
    uint32_t out_frames = (uint32_t) (window_ms * per_ms + 0.5);
    int16_t *pcm;
    uint32_t j;
    int k0 = 0;

    *samples_per_chan_out = 0;
    if (!replay_audio_buf || n < 1 || out_frames == 0)
        return NULL;
    pcm = calloc((size_t) out_frames * REPLAY_AUDIO_CHANNELS, 2);
    if (!pcm)
        return NULL;
    while (k0 < n - 1)
    {
        int k1 = k0 + REPLAY_FIT_KNOT < n - 1 ? k0 + REPLAY_FIT_KNOT : n - 1;
        double o0 = (ts[k0] - ts[0]) * per_ms, o1 = (ts[k1] - ts[0]) * per_ms;
        double s0 = aud[k0] / 2.0, s1 = aud[k1] / 2.0;
        double step = o1 > o0 ? (s1 - s0) / (o1 - o0) : 1.0;  // source frames per output frame
        if (step < REPLAY_FIT_MIN)
            step = 1.0;                                     // a stall: own rate, then silence
        for (j = (uint32_t) (o0 + 0.5); j < (uint32_t) (o1 + 0.5) && j < out_frames; j++)
        {
            double sp = s0 + (j - o0) * step;
            if (sp < s1 + 1.0)
                replay_fit_sample(pcm + (size_t) j * 2, sp, wpos, total);
        }
        k0 = k1;
    }
    {
        double o0 = (ts[n - 1] - ts[0]) * per_ms, s0 = aud[n - 1] / 2.0;
        double step = tail_rate / 2.0 / per_ms;
        if (step > 1.0)
            step = 1.0;
        if (step < REPLAY_FIT_MIN)
            step = 1.0;
        for (j = (uint32_t) (o0 + 0.5); j < out_frames; j++)
            replay_fit_sample(pcm + (size_t) j * 2, s0 + (j - o0) * step, wpos, total);
    }
    *samples_per_chan_out = out_frames;
    return pcm;
}

// NOTE: the replay audio resample (replay_resample_pcm_linear and
// replay_resample_pcm_piecewise) was removed 2026-11-11 at the user's
// order ("I want the resample removed so that audio sounds like the
// original"). The recorded audio is written to the MP4 as-is; the
// audio track may be slightly shorter than the video. Do not add
// another resampler here without the user's word. The one exception, by
// the user's word on 2026-12-09: -rlenv games with sound (drive.py, the
// farm) stretch their audio 1-2.4% onto the video's real-time timeline
// (replay_snapshot_pcm_fit), since fitting the video to the audio played it fast.

// Encode a PCM snapshot to AAC frames. Does NOT free pcm (caller owns).
// samples_per_chan_in is the snapshot's per-channel length (the video
// window's audio length, not a fixed 15s); it is echoed back in
// samples_per_chan_out on success.
static int replay_encode_audio_pcm(int16_t *pcm,
                               uint32_t samples_per_chan_in,
                               mem_buf_t **aframes_out,
                               uint8_t **asc_out, uint32_t *asc_len_out,
                               uint32_t *samples_per_chan_out)
{
    faac_encoder *enc = NULL;
    faac_encoder_info info;
    const uint8_t *asc;
    uint32_t asc_len;
    uint8_t *outbuf = NULL;
    mem_buf_t *aframes = NULL;
    int aframes_cap = 0, aframes_n = 0;
    int i;
    uint32_t samples_per_chan = samples_per_chan_in;
    uint32_t frames_needed;

    *aframes_out = NULL;
    *asc_out = NULL;
    *asc_len_out = 0;
    *samples_per_chan_out = 0;

    if (!pcm || samples_per_chan == 0)
        return 0;

    {
        faac_params params;
        if (faac_params_init(&params, sizeof(params)) != FAAC_OK) {
            printf("[REPLAY] faac_params_init failed\n");
            goto adone;
        }
        params.sample_rate = REPLAY_AUDIO_RATE;
        params.num_channels = REPLAY_AUDIO_CHANNELS;
        params.mpeg_version = FAAC_MPEG4;
        params.object_type = FAAC_OBJ_LOW;   // AAC-LC
        params.bit_rate = 64000;             // per channel -> 128 kbps
        params.input_format = FAAC_INPUT_16BIT;
        params.output_format = FAAC_STREAM_RAW;
        if (faac_encoder_open(&params, &enc) != FAAC_OK || !enc) {
            printf("[REPLAY] faac_encoder_open failed\n");
            goto adone;
        }
        info.struct_size = sizeof(info);
        if (faac_encoder_get_info(enc, &info) != FAAC_OK) {
            printf("[REPLAY] faac_encoder_get_info failed\n");
            goto adone;
        }
        if (faac_encoder_asc(enc, &asc, &asc_len) != FAAC_OK ||
            !asc || asc_len == 0) {
            printf("[REPLAY] faac_encoder_asc failed\n");
            goto adone;
        }
        printf("[REPLAY] AAC: %u Hz %u ch, %u samples/frame, asc %u bytes\n",
               info.sample_rate, REPLAY_AUDIO_CHANNELS,
               info.frame_samples, asc_len);
    }

    outbuf = malloc(info.max_output_bytes);
    frames_needed = (samples_per_chan + info.frame_samples - 1)
                    / info.frame_samples;
    // Room for every encoded frame plus the flush output. The old
    // fixed 700 only covered a 15s window; a slow-capture window
    // can be up to the 30s ring.
    aframes_cap = (int)frames_needed + 16;
    aframes = calloc((size_t)aframes_cap, sizeof(mem_buf_t));
    if (!outbuf || !aframes)
        goto adone;

    {
        uint32_t in_per_frame = info.frame_samples * REPLAY_AUDIO_CHANNELS;
        uint32_t remaining = samples_per_chan * REPLAY_AUDIO_CHANNELS;
        int16_t *ip = pcm;
        uint32_t written;
        for (i = 0; (uint32_t)i < frames_needed; i++) {
            uint32_t take = remaining < in_per_frame ? remaining : in_per_frame;
            if (faac_encoder_encode(enc, ip, take, outbuf,
                                    info.max_output_bytes,
                                    &written) != FAAC_OK) {
                printf("[REPLAY] faac encode failed at frame %d\n", i);
                goto adone;
            }
            if (written > 0) {
                if (aframes_n >= aframes_cap)
                    goto adone; // shouldn't happen
                buf_append(&aframes[aframes_n], outbuf, (int)written);
                aframes_n++;
            }
            ip += take;
            remaining -= take;
        }
        // Flush the encoder.
        for (;;) {
            uint32_t written2;
            if (faac_encoder_encode(enc, NULL, 0, outbuf,
                                    info.max_output_bytes,
                                    &written2) != FAAC_OK)
                break;
            if (written2 == 0 || aframes_n >= aframes_cap)
                break;
            buf_append(&aframes[aframes_n], outbuf, (int)written2);
            aframes_n++;
        }
    }

    if (aframes_n == 0) {
        printf("[REPLAY] AAC produced no frames\n");
        goto adone;
    }

    *asc_out = malloc(asc_len);
    if (!*asc_out)
        goto adone;
    memcpy(*asc_out, asc, asc_len);
    *asc_len_out = asc_len;
    *aframes_out = aframes;
    *samples_per_chan_out = samples_per_chan;
    aframes = NULL; // ownership transferred

    printf("[REPLAY] AAC encoded %d frames\n", aframes_n);

adone:
    if (enc)
        faac_encoder_close(&enc);
    free(outbuf);
    if (aframes) {
        for (i = 0; i < aframes_n; i++)
            free(aframes[i].data);
        free(aframes);
    }
    if (*aframes_out)
        return aframes_n;
    free(*asc_out);
    *asc_out = NULL;
    return 0;
}
#endif

// ------------------------------------------------------------------
// Async replay encode. The game thread snapshots the ring buffers
// (a few memcpy's); a detached worker thread runs the whole encode +
// MP4 mux and rename()s the finished file into place. A stalled encode
// can no longer freeze the tick loop or the FIFO driver.
// ------------------------------------------------------------------

typedef struct {
    byte *video;          // n frames in display order (REPLAY_FRAME_SIZE each)
    int n;
    int16_t *pcm;         // audio snapshot, owned (may be NULL)
    uint32_t *frame_durs; // per-frame durations, movie timescale (90000)
    uint32_t audio_samples_per_chan; // pcm length, per channel
    uint32_t audio_start_delay_movie; // audio track start delay, movie timescale (90000)
    byte palette[256 * 3];
    char filename[256];
    char tmpname[264];
} replay_job_t;

static void *replay_encode_worker(void *arg)
{
    replay_job_t *job = (replay_job_t *)arg;
    const char *filename = job->filename;
#ifdef NO_X264
    (void)job;
    (void)filename;
    return NULL;
#else
    FILE *f = NULL;
    byte *rgb = NULL, *palette = job->palette;
    mem_buf_t *frames = NULL;
    int *frame_sizes = NULL;
    unsigned long long *chunk_offsets = NULL;
    byte *sps = NULL, *pps = NULL;
    int sps_len = 0, pps_len = 0;
    // AAC audio state (stays zeroed/NULL when NO_FAAC or on failure).
    int has_audio = 0;
    mem_buf_t *aframes = NULL;
    int naframes = 0;
    int *audio_sizes = NULL;
    unsigned long long *audio_offsets = NULL;
    uint8_t *audio_asc = NULL;
    uint32_t audio_asc_len = 0;
    uint32_t audio_samples = 0;      // samples per channel
    unsigned int audio_movie_dur = 0; // audio duration in movie timescale
    unsigned int audio_track_dur = 0; // audio track duration in movie
                                      // timescale: delay + media
    x264_t *enc = NULL;
    x264_picture_t pic_in;
    int pic_allocated = 0;
    int i, j, n;
    int timescale = 90000;
    // Video track duration, in movie timescale units, is the sum of
    // the per-frame durations saved with the frames (variable frame
    // rate). x264 still encodes with a nominal 35 fps timebase and
    // frame-index pts; the MP4 stts below carries the true timing,
    // which is what players use for display.
    unsigned int video_movie_dur = 0;

    n = job->n;
    if (job->frame_durs) {
        for (i = 0; i < n; i++)
            video_movie_dur += job->frame_durs[i];
    }
    if (video_movie_dur == 0)
        video_movie_dur = (unsigned int)n * (timescale / REPLAY_FPS);
    printf("[REPLAY] encoding %d frames to H.264 MP4...\n", n);

    rgb = malloc(REPLAY_OUT_WIDTH * REPLAY_OUT_HEIGHT * 3);
    frames = calloc(n, sizeof(mem_buf_t));
    frame_sizes = malloc(n * sizeof(int));
    chunk_offsets = malloc(n * sizeof(unsigned long long));
    if (!rgb || !frames || !frame_sizes || !chunk_offsets || !palette)
        goto fail;

    // Apply the same gamma correction the game uses for display
    {
        static byte gpal[256*3];
        int g = usegamma;
        if (g < 0) g = 0;
        if (g > 4) g = 4;
        // Match I_SetPalette: gammatable + clear bottom 2 bits
        for (i = 0; i < 256; i++) {
            gpal[i*3+0] = gammatable[g][palette[i*3+0]] & ~3;
            gpal[i*3+1] = gammatable[g][palette[i*3+1]] & ~3;
            gpal[i*3+2] = gammatable[g][palette[i*3+2]] & ~3;
        }
        palette = gpal;  // use gamma-corrected palette from here on
    }

    // ---- x264 setup: baseline profile, ultrafast, CRF 23 ----
    {
        x264_param_t param;
        x264_nal_t *nals;
        int num_nals;
        if (x264_param_default_preset(&param, rlenv ? "veryfast" : "ultrafast", NULL) < 0) {
            printf("[REPLAY] x264_param_default_preset failed\n");
            goto fail;
        }
        if (x264_param_apply_profile(&param, "baseline") < 0) {
            printf("[REPLAY] x264_param_apply_profile failed\n");
            goto fail;
        }
        param.i_width = REPLAY_OUT_WIDTH;
        param.i_height = REPLAY_OUT_HEIGHT;
        param.i_fps_num = REPLAY_FPS;
        param.i_fps_den = 1;
        param.i_csp = X264_CSP_I420;
        param.b_annexb = 0;          // length-prefixed NALs (MP4 style)
        param.b_repeat_headers = 1;  // SPS/PPS before each IDR
        param.i_threads = 2;         // cap: the encoder runs concurrently with
                                     // the next segment's capture, and all-cores
                                     // starves the SDL audio thread (its
                                     // starved intervals become silence gaps
                                     // in the replay audio); 2 threads leaves
                                     // the audio thread room to keep up
        param.i_log_level = X264_LOG_WARNING;
        param.rc.i_rc_method = X264_RC_CRF;
        // -rlenv: CRF 28 -- training footage is for watching the
        // policy, and an uncapped instance fills a segment every few
        // seconds of real time, so file size dominates.
        param.rc.f_rf_constant = rlenv ? 28 : 23;

        enc = x264_encoder_open(&param);
        if (!enc) {
            printf("[REPLAY] x264_encoder_open failed\n");
            goto fail;
        }

        // Grab SPS/PPS for the avcC box
        if (x264_encoder_headers(enc, &nals, &num_nals) < 0) {
            printf("[REPLAY] x264_encoder_headers failed\n");
            goto fail;
        }
        for (j = 0; j < num_nals; j++) {
            // b_annexb=0: 4-byte BE length prefix, then raw NAL data
            byte *p = (byte *)nals[j].p_payload + 4;
            int len = nals[j].i_payload - 4;
            if (len <= 0) continue;
            if (nals[j].i_type == NAL_SPS) {
                sps = malloc(len); memcpy(sps, p, len); sps_len = len;
            } else if (nals[j].i_type == NAL_PPS) {
                pps = malloc(len); memcpy(pps, p, len); pps_len = len;
            }
        }
        if (!sps || !pps || sps_len < 4) {
            printf("[REPLAY] no SPS/PPS from x264\n");
            goto fail;
        }
    }

    memset(&pic_in, 0, sizeof(pic_in));
    if (x264_picture_alloc(&pic_in, X264_CSP_I420,
                           REPLAY_OUT_WIDTH, REPLAY_OUT_HEIGHT) != 0) {
        printf("[REPLAY] x264_picture_alloc failed\n");
        goto fail;
    }
    pic_allocated = 1;

    for (i = 0; i < n; i++) {
        {
            byte *src = job->video + (size_t)i * REPLAY_FRAME_SIZE;
            int x, y;
            x264_nal_t *nals;
            int num_nals, pts;
            x264_picture_t pic_out;
            // 2x nearest-neighbor upscale with palette conversion
            for (y = 0; y < REPLAY_HEIGHT; y++) {
                for (x = 0; x < REPLAY_WIDTH; x++) {
                    byte p = src[y * REPLAY_WIDTH + x];
                    byte r = palette[p*3+0], g = palette[p*3+1], b = palette[p*3+2];
                    int ox = x * 2, oy = y * 2;
                    int o;
                    o = (oy * REPLAY_OUT_WIDTH + ox) * 3;
                    rgb[o+0]=r; rgb[o+1]=g; rgb[o+2]=b;
                    o = (oy * REPLAY_OUT_WIDTH + ox + 1) * 3;
                    rgb[o+0]=r; rgb[o+1]=g; rgb[o+2]=b;
                    o = ((oy+1) * REPLAY_OUT_WIDTH + ox) * 3;
                    rgb[o+0]=r; rgb[o+1]=g; rgb[o+2]=b;
                    o = ((oy+1) * REPLAY_OUT_WIDTH + ox + 1) * 3;
                    rgb[o+0]=r; rgb[o+1]=g; rgb[o+2]=b;
                }
            }
            rgb_to_yuv420p(rgb, &pic_in, REPLAY_OUT_WIDTH, REPLAY_OUT_HEIGHT);

            pic_in.i_pts = i;
            if (x264_encoder_encode(enc, &nals, &num_nals, &pic_in, &pic_out) < 0) {
                printf("[REPLAY] x264_encoder_encode failed at frame %d\n", i);
                goto fail;
            }
            if (num_nals > 0) {
                pts = (int)pic_out.i_pts;
                if (pts < 0 || pts >= n) pts = i;  // safety fallback
                for (j = 0; j < num_nals; j++)
                    buf_append(&frames[pts], nals[j].p_payload, nals[j].i_payload);
            }
        }
        if ((i % 100) == 0) printf("[REPLAY] %d/%d\n", i, n);
    }

    // Flush delayed frames
    {
        x264_nal_t *nals;
        int num_nals, pts;
        x264_picture_t pic_out;
        while (x264_encoder_delayed_frames(enc)) {
            if (x264_encoder_encode(enc, &nals, &num_nals, NULL, &pic_out) < 0)
                break;
            if (num_nals > 0) {
                pts = (int)pic_out.i_pts;
                if (pts < 0 || pts >= n) continue;
                for (j = 0; j < num_nals; j++)
                    buf_append(&frames[pts], nals[j].p_payload, nals[j].i_payload);
            }
        }
    }

    x264_picture_clean(&pic_in);
    pic_allocated = 0;
    x264_encoder_close(enc);
    enc = NULL;
    free(rgb);
    rgb = NULL;

    // Every frame must have produced output
    for (i = 0; i < n; i++) {
        if (frames[i].len == 0) {
            printf("[REPLAY] error: frame %d produced no data\n", i);
            goto fail;
        }
        frame_sizes[i] = frames[i].len;
    }

    // ---- AAC audio from the ring buffer (video-only fallback on failure)
#ifndef NO_FAAC
    naframes = replay_encode_audio_pcm(job->pcm,
                                       job->audio_samples_per_chan,
                                       &aframes, &audio_asc,
                                       &audio_asc_len, &audio_samples);
    if (naframes > 0 && audio_asc && audio_asc_len > 0) {
        audio_sizes = malloc((size_t)naframes * sizeof(int));
        audio_offsets = malloc((size_t)naframes * sizeof(unsigned long long));
        if (audio_sizes && audio_offsets) {
            has_audio = 1;
            audio_movie_dur = (unsigned int)(
                (unsigned long long)audio_samples *
                (unsigned long long)timescale / REPLAY_AUDIO_RATE);
        }
    }
    if (!has_audio) {
        if (aframes) {
            for (i = 0; i < naframes; i++)
                free(aframes[i].data);
            free(aframes);
            aframes = NULL;
        }
        free(audio_asc);
        audio_asc = NULL;
        free(audio_sizes);
        audio_sizes = NULL;
        free(audio_offsets);
        audio_offsets = NULL;
        naframes = 0;
        audio_asc_len = 0;
        audio_samples = 0;
        printf("[REPLAY] no AAC audio - video-only\n");
    }
#endif

    f = fopen(job->tmpname, "wb");
    if (!f) {
        printf("[REPLAY] cannot open %s\n", filename);
        goto fail;
    }

    // ftyp
    {
        long pos = ftell(f); mp4_w32(f,0); fwrite("ftyp",1,4,f);
        fwrite("isom",1,4,f); mp4_w32(f,0);
        fwrite("isom",1,4,f); fwrite("iso2",1,4,f);
        fwrite("avc1",1,4,f); fwrite("mp41",1,4,f);
        mp4_end_box(f, pos);
    }

    // mdat (write first so we know chunk offsets)
    {
        unsigned long long mdat_size = 16;
        for (i = 0; i < n; i++) mdat_size += frames[i].len;
        if (has_audio)
            for (i = 0; i < naframes; i++)
                mdat_size += (unsigned long long)aframes[i].len;
        mp4_w32(f,1); fwrite("mdat",1,4,f); mp4_w64(f,mdat_size);
        for (i = 0; i < n; i++) {
            chunk_offsets[i] = (unsigned long long)ftell(f);
            fwrite(frames[i].data, 1, frames[i].len, f);
            free(frames[i].data);
            frames[i].data = NULL;
        }
        if (has_audio) {
            for (i = 0; i < naframes; i++) {
                audio_offsets[i] = (unsigned long long)ftell(f);
                audio_sizes[i] = aframes[i].len;
                fwrite(aframes[i].data, 1, aframes[i].len, f);
                free(aframes[i].data);
                aframes[i].data = NULL;
            }
        }
    }
    free(frames);
    frames = NULL;
    if (has_audio) {
        free(aframes);
        aframes = NULL;
    }

    // Audio track duration in the movie timeline is the start
    // delay (edit list, from the (ts, aud) sync offset) plus the
    // media duration.
    audio_track_dur = audio_movie_dur + job->audio_start_delay_movie;

    // moov
    {
        long moov_pos = ftell(f); mp4_w32(f,0); fwrite("moov",1,4,f);

        // mvhd
        {
            long pos = ftell(f); mp4_w32(f,0); fwrite("mvhd",1,4,f);
            mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0);
            mp4_w32(f,(unsigned int)timescale);
            {
                unsigned int dur = video_movie_dur;
                if (has_audio && audio_track_dur > dur)
                    dur = audio_track_dur;
                mp4_w32(f, dur);
            }
            mp4_w32(f,0x00010000); mp4_w16(f,0x0100); mp4_w16(f,0);
            mp4_w32(f,0); mp4_w32(f,0);
            mp4_w32(f,0x00010000); mp4_w32(f,0); mp4_w32(f,0);
            mp4_w32(f,0); mp4_w32(f,0x00010000); mp4_w32(f,0);
            mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0x40000000);
            for (i = 0; i < 6; i++) mp4_w32(f,0);
            mp4_w32(f, has_audio ? 3 : 2); // next_track_ID
            mp4_end_box(f, pos);
        }

        // trak
        {
            long trak_pos = ftell(f); mp4_w32(f,0); fwrite("trak",1,4,f);

            // tkhd
            {
                long pos = ftell(f); mp4_w32(f,0); fwrite("tkhd",1,4,f);
                mp4_w32(f,7); mp4_w32(f,0); mp4_w32(f,0);
                mp4_w32(f,1); mp4_w32(f,0);
                mp4_w32(f,video_movie_dur);
                mp4_w32(f,0); mp4_w32(f,0);
                mp4_w16(f,0); mp4_w16(f,0); mp4_w16(f,0); mp4_w16(f,0);
                mp4_w32(f,0x00010000); mp4_w32(f,0); mp4_w32(f,0);
                mp4_w32(f,0); mp4_w32(f,0x00010000); mp4_w32(f,0);
                mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0x40000000);
                mp4_w32(f,(unsigned int)(REPLAY_OUT_WIDTH<<16));
                mp4_w32(f,(unsigned int)(REPLAY_OUT_HEIGHT<<16));
                mp4_end_box(f, pos);
            }

            // mdia
            {
                long mdia_pos = ftell(f); mp4_w32(f,0); fwrite("mdia",1,4,f);

                // mdhd
                {
                    long pos = ftell(f); mp4_w32(f,0); fwrite("mdhd",1,4,f);
                    mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0);
                    mp4_w32(f,(unsigned int)timescale);
                    mp4_w32(f,video_movie_dur);
                    mp4_w16(f,0x55c4); mp4_w16(f,0);
                    mp4_end_box(f, pos);
                }

                // hdlr
                {
                    long pos = ftell(f); mp4_w32(f,0); fwrite("hdlr",1,4,f);
                    mp4_w32(f,0); mp4_w32(f,0);
                    fwrite("vide",1,4,f);
                    mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0);
                    fwrite("VideoHandler",1,12,f); fputc(0,f);
                    mp4_end_box(f, pos);
                }

                // minf
                {
                    long minf_pos = ftell(f); mp4_w32(f,0); fwrite("minf",1,4,f);

                    // vmhd
                    {
                        long pos = ftell(f); mp4_w32(f,0); fwrite("vmhd",1,4,f);
                        mp4_w32(f,1); mp4_w16(f,0);
                        mp4_w16(f,0); mp4_w16(f,0); mp4_w16(f,0);
                        mp4_end_box(f, pos);
                    }

                    // dinf
                    {
                        long dinf_pos = ftell(f); mp4_w32(f,0); fwrite("dinf",1,4,f);
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("dref",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,1);
                            {
                                long p2 = ftell(f); mp4_w32(f,0); fwrite("url ",1,4,f);
                                mp4_w32(f,1);
                                mp4_end_box(f, p2);
                            }
                            mp4_end_box(f, pos);
                        }
                        mp4_end_box(f, dinf_pos);
                    }

                    // stbl
                    {
                        long stbl_pos = ftell(f); mp4_w32(f,0); fwrite("stbl",1,4,f);

                        // stsd (avc1 sample entry + avcC)
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stsd",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,1);
                            {
                                long epos = ftell(f); mp4_w32(f,0); fwrite("avc1",1,4,f);
                                for (i = 0; i < 6; i++) fputc(0,f);
                                mp4_w16(f,1);
                                mp4_w16(f,0); mp4_w16(f,0);
                                mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0);
                                mp4_w16(f,REPLAY_OUT_WIDTH); mp4_w16(f,REPLAY_OUT_HEIGHT);
                                mp4_w32(f,0x00480000); mp4_w32(f,0x00480000);
                                mp4_w32(f,0); mp4_w16(f,1);
                                fputc(10,f); fwrite("AVC Coding",1,10,f);
                                for (i = 0; i < 21; i++) fputc(0,f);
                                mp4_w16(f,24); mp4_w16(f,0xffff);
                                // avcC: decoder configuration from SPS/PPS
                                {
                                    long cpos = ftell(f); mp4_w32(f,0); fwrite("avcC",1,4,f);
                                    fputc(1, f);            // configurationVersion
                                    fputc(sps[1], f);       // AVCProfileIndication
                                    fputc(sps[2], f);       // profile_compatibility
                                    fputc(sps[3], f);       // AVCLevelIndication
                                    fputc(0xFF, f);         // lengthSizeMinusOne = 3 (4-byte)
                                    fputc(0xE1, f);         // numOfSequenceParameterSets = 1
                                    mp4_w16(f, (unsigned int)sps_len);
                                    fwrite(sps, 1, sps_len, f);
                                    fputc(1, f);            // numOfPictureParameterSets = 1
                                    mp4_w16(f, (unsigned int)pps_len);
                                    fwrite(pps, 1, pps_len, f);
                                    mp4_end_box(f, cpos);
                                }
                                mp4_end_box(f, epos);
                            }
                            mp4_end_box(f, pos);
                        }

                        // stts: variable frame rate. Consecutive
                        // frames sharing a duration are run-length
                        // encoded into one (count, delta) entry, so
                        // a steady-rate segment still costs one entry
                        // and a varying segment costs one per run.
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stts",1,4,f);
                            mp4_w32(f,0);
                            {
                                int runs = 0, run_start = 0, k;
                                uint32_t fallback = (uint32_t)(timescale / REPLAY_FPS);
                                // Count runs first so the entry count
                                // in the box header is exact.
                                for (k = 1; k <= n; k++) {
                                    uint32_t cur = (k < n && job->frame_durs)
                                        ? job->frame_durs[k] : 0;
                                    uint32_t prev = (job->frame_durs)
                                        ? job->frame_durs[k-1] : fallback;
                                    if (k == n || cur != prev)
                                        runs++;
                                }
                                if (runs < 1) runs = 1;
                                mp4_w32(f,(unsigned int)runs);
                                for (k = 1; k <= n; k++) {
                                    uint32_t cur = (k < n && job->frame_durs)
                                        ? job->frame_durs[k] : 0;
                                    uint32_t prev = (job->frame_durs)
                                        ? job->frame_durs[k-1] : fallback;
                                    if (k == n || cur != prev) {
                                        mp4_w32(f,(unsigned int)(k - run_start));
                                        mp4_w32(f,prev);
                                        run_start = k;
                                    }
                                }
                            }
                            mp4_end_box(f, pos);
                        }

                        // stsc
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stsc",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,(unsigned int)n);
                            for (i = 0; i < n; i++) {
                                mp4_w32(f,(unsigned int)(i+1));
                                mp4_w32(f,1); mp4_w32(f,1);
                            }
                            mp4_end_box(f, pos);
                        }

                        // stsz
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stsz",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,0);
                            mp4_w32(f,(unsigned int)n);
                            for (i = 0; i < n; i++)
                                mp4_w32(f,(unsigned int)frame_sizes[i]);
                            mp4_end_box(f, pos);
                        }

                        // co64
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("co64",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,(unsigned int)n);
                            for (i = 0; i < n; i++)
                                mp4_w64(f,chunk_offsets[i]);
                            mp4_end_box(f, pos);
                        }

                        mp4_end_box(f, stbl_pos);
                    }

                    mp4_end_box(f, minf_pos);
                }

                mp4_end_box(f, mdia_pos);
            }

            mp4_end_box(f, trak_pos);
        }

        // ---- audio trak (AAC) ----
        if (has_audio)
        {
            long trak_pos = ftell(f); mp4_w32(f,0); fwrite("trak",1,4,f);

            // tkhd (audio: track 2, full volume, no dimensions)
            {
                long pos = ftell(f); mp4_w32(f,0); fwrite("tkhd",1,4,f);
                mp4_w32(f,7); mp4_w32(f,0); mp4_w32(f,0);
                mp4_w32(f,2); mp4_w32(f,0);
                mp4_w32(f,audio_track_dur);
                mp4_w32(f,0); mp4_w32(f,0);
                mp4_w16(f,0); mp4_w16(f,0); mp4_w16(f,0x0100); mp4_w16(f,0);
                mp4_w32(f,0x00010000); mp4_w32(f,0); mp4_w32(f,0);
                mp4_w32(f,0); mp4_w32(f,0x00010000); mp4_w32(f,0);
                mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0x40000000);
                mp4_w32(f,0); mp4_w32(f,0);
                mp4_end_box(f, pos);
            }

            // edts: edit list delaying the audio track by the
            // (ts, aud) sync offset. The audio itself is played
            // back properly (clean continuous stream); the
            // timestamps only set this start offset, so events
            // land with their video frames on average. An empty
            // edit (media_time -1) dwells for the delay, then
            // the media plays from time 0. Skipped entirely
            // when the delay is zero.
            if (job->audio_start_delay_movie > 0)
            {
                long edts_pos = ftell(f); mp4_w32(f,0); fwrite("edts",1,4,f);
                {
                    long pos = ftell(f); mp4_w32(f,0); fwrite("elst",1,4,f);
                    mp4_w32(f,0); // version + flags
                    mp4_w32(f,2); // entry_count
                    // Entry 1: empty edit (dwell) for the delay.
                    mp4_w32(f, job->audio_start_delay_movie);
                    mp4_w32(f, 0xFFFFFFFF); // media_time = -1 (empty)
                    mp4_w16(f, 1); mp4_w16(f, 0); // media_rate = 1.0
                    // Entry 2: the audio media, from time 0.
                    mp4_w32(f, audio_movie_dur);
                    mp4_w32(f, 0); // media_time = 0
                    mp4_w16(f, 1); mp4_w16(f, 0);
                    mp4_end_box(f, pos);
                }
                mp4_end_box(f, edts_pos);
            }

            // mdia
            {
                long mdia_pos = ftell(f); mp4_w32(f,0); fwrite("mdia",1,4,f);

                // mdhd (audio timescale)
                {
                    long pos = ftell(f); mp4_w32(f,0); fwrite("mdhd",1,4,f);
                    mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0);
                    mp4_w32(f,REPLAY_AUDIO_RATE);
                    mp4_w32(f,audio_samples);
                    mp4_w16(f,0x55c4); mp4_w16(f,0);
                    mp4_end_box(f, pos);
                }

                // hdlr (soun)
                {
                    long pos = ftell(f); mp4_w32(f,0); fwrite("hdlr",1,4,f);
                    mp4_w32(f,0); mp4_w32(f,0);
                    fwrite("soun",1,4,f);
                    mp4_w32(f,0); mp4_w32(f,0); mp4_w32(f,0);
                    fwrite("SoundHandler",1,12,f); fputc(0,f);
                    mp4_end_box(f, pos);
                }

                // minf
                {
                    long minf_pos = ftell(f); mp4_w32(f,0); fwrite("minf",1,4,f);

                    // smhd
                    {
                        long pos = ftell(f); mp4_w32(f,0); fwrite("smhd",1,4,f);
                        mp4_w32(f,0); mp4_w16(f,0); mp4_w16(f,0);
                        mp4_end_box(f, pos);
                    }

                    // dinf
                    {
                        long dinf_pos = ftell(f); mp4_w32(f,0); fwrite("dinf",1,4,f);
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("dref",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,1);
                            {
                                long p2 = ftell(f); mp4_w32(f,0); fwrite("url ",1,4,f);
                                mp4_w32(f,1);
                                mp4_end_box(f, p2);
                            }
                            mp4_end_box(f, pos);
                        }
                        mp4_end_box(f, dinf_pos);
                    }

                    // stbl
                    {
                        long stbl_pos = ftell(f); mp4_w32(f,0); fwrite("stbl",1,4,f);

                        // stsd (mp4a sample entry + esds with ASC)
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stsd",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,1);
                            {
                                long epos = ftell(f); mp4_w32(f,0); fwrite("mp4a",1,4,f);
                                for (i = 0; i < 6; i++) fputc(0,f);
                                mp4_w16(f,1);
                                mp4_w16(f,0); mp4_w16(f,0); mp4_w32(f,0);
                                mp4_w16(f,REPLAY_AUDIO_CHANNELS);
                                mp4_w16(f,16);
                                mp4_w16(f,0); mp4_w16(f,0);
                                mp4_w32(f,(unsigned int)REPLAY_AUDIO_RATE<<16);   // unsigned before the shift: 44100<<16 overflows int (2026-12-26)
                                // esds: decoder config with AudioSpecificConfig
                                {
                                    long xpos = ftell(f); mp4_w32(f,0); fwrite("esds",1,4,f);
                                    mp4_w32(f,0); // version + flags
                                    {
                                        unsigned int len_dec = 15 + audio_asc_len;
                                        unsigned int len_es = 23 + audio_asc_len;
                                        fputc(0x03, f); fputc((int)len_es, f);
                                        fputc(0x00, f); fputc(0x02, f); // ES_ID = 2
                                        fputc(0x00, f);                // flags
                                        fputc(0x04, f); fputc((int)len_dec, f);
                                        fputc(0x40, f); // objectTypeIndication: MPEG-4 AAC
                                        fputc(0x15, f); // streamType: AudioStream
                                        fputc(0x00, f); fputc(0x00, f); fputc(0x00, f); // bufferSizeDB
                                        mp4_w32(f,128000); // maxBitrate
                                        mp4_w32(f,128000); // avgBitrate
                                        fputc(0x05, f); fputc((int)audio_asc_len, f);
                                        fwrite(audio_asc, 1, audio_asc_len, f);
                                        fputc(0x06, f); fputc(0x01, f); fputc(0x02, f); // SL config
                                    }
                                    mp4_end_box(f, xpos);
                                }
                                mp4_end_box(f, epos);
                            }
                            mp4_end_box(f, pos);
                        }

                        // stts: every AAC frame decodes to 1024 samples
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stts",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,1);
                            mp4_w32(f,(unsigned int)naframes);
                            mp4_w32(f,1024);
                            mp4_end_box(f, pos);
                        }

                        // stsc: one sample per chunk
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stsc",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,(unsigned int)naframes);
                            for (i = 0; i < naframes; i++) {
                                mp4_w32(f,(unsigned int)(i+1));
                                mp4_w32(f,1); mp4_w32(f,1);
                            }
                            mp4_end_box(f, pos);
                        }

                        // stsz
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("stsz",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,0);
                            mp4_w32(f,(unsigned int)naframes);
                            for (i = 0; i < naframes; i++)
                                mp4_w32(f,(unsigned int)audio_sizes[i]);
                            mp4_end_box(f, pos);
                        }

                        // co64
                        {
                            long pos = ftell(f); mp4_w32(f,0); fwrite("co64",1,4,f);
                            mp4_w32(f,0); mp4_w32(f,(unsigned int)naframes);
                            for (i = 0; i < naframes; i++)
                                mp4_w64(f,audio_offsets[i]);
                            mp4_end_box(f, pos);
                        }

                        mp4_end_box(f, stbl_pos);
                    }

                    mp4_end_box(f, minf_pos);
                }

                mp4_end_box(f, mdia_pos);
            }

            mp4_end_box(f, trak_pos);
        }

        mp4_end_box(f, moov_pos);
    }

    free(frame_sizes);
    free(chunk_offsets);
    free(sps);
    free(pps);
    free(audio_sizes);
    free(audio_offsets);
    free(audio_asc);
    fclose(f);
    rename(job->tmpname, filename);
    printf("[REPLAY] saved %s (%d frames, H.264%s MP4)\n",
           filename, n, has_audio ? "+AAC" : "");
    free(job->video);
    free(job->pcm);
    free(job->frame_durs);
    free(job);
    replay_encode_busy = 0;
    return NULL;

fail:
    if (pic_allocated) x264_picture_clean(&pic_in);
    if (enc) x264_encoder_close(enc);
    if (f) fclose(f);
    free(rgb);
    free(sps);
    free(pps);
    if (frames) {
        for (i = 0; i < n; i++) free(frames[i].data);
        free(frames);
    }
    free(frame_sizes);
    free(chunk_offsets);
    if (aframes) {
        for (i = 0; i < naframes; i++) free(aframes[i].data);
        free(aframes);
    }
    free(audio_sizes);
    free(audio_offsets);
    free(audio_asc);
    remove(job->tmpname);
    free(job->video);
    free(job->pcm);
    free(job->frame_durs);
    free(job);
    replay_encode_busy = 0;
    return NULL;
#endif
}

// Game-thread entry point: snapshot the ring buffers and hand the encode
// to a detached worker thread. Returns 0 when the encode was queued,
// 1 when skipped (busy / empty buffer). The finished MP4 appears at
// `filename` atomically (written to <filename>.tmp, renamed on success).
int D_ReplaySaveMP4(const char *filename)
{
#ifdef NO_X264
    printf("[REPLAY] H.264 support not compiled in (no x264)\n");
    return 1;
#else
    replay_job_t *job;
    pthread_t th;
    int n, i;

    if (replay_encode_busy) {
        printf("[REPLAY] encode already in progress, skipping\n");
        return 1;
    }
    n = replay_count;
    if (!replay_buffer || n == 0) {
        printf("[REPLAY] buffer empty\n");
        return 1;
    }
    D_EnsureDoomshotsDir();
    job = (replay_job_t *)calloc(1, sizeof(*job));
    if (!job)
        return 1;
    job->n = n;
    job->video = (byte *)malloc((size_t)n * REPLAY_FRAME_SIZE);
    job->frame_durs = (uint32_t *)malloc((size_t)n * sizeof(uint32_t));
    if (!job->video || !job->frame_durs) {
        free(job->video);
        free(job->frame_durs);
        free(job);
        return 1;
    }
    {
        // Snapshot timestamps and audio positions in display order,
        // then derive per-frame durations (movie timescale 90000,
        // so 1ms = 90 units). Durations come from timestamp
        // differences, so their sum is the true video-window length
        // regardless of rounding on any single frame. A zero gap
        // (two frames in one millisecond) reuses the previous
        // duration; a gap over 5s (process suspend, where audio
        // also stopped) is capped so one frozen frame cannot push
        // the whole track out of sync. The last frame reuses the
        // previous duration, since there is no next timestamp yet.
        uint32_t ts[REPLAY_MAXFRAMES];
        int aud[REPLAY_MAXFRAMES];
        uint32_t prev_dur_ms = (uint32_t)(90000 / REPLAY_FPS / 90);
        uint32_t cut = 0;    // the skipped frames' time so far
        int kept = 0;
        for (i = 0; i < n; i++) {
            int idx = (replay_head - n + i + REPLAY_MAXFRAMES * 2) % REPLAY_MAXFRAMES;
            if (replay_frame_skip[idx]) {    // a consult frame: out, its time closed up
                if (i + 1 < n)
                    cut += replay_frame_ts[(idx + 1) % REPLAY_MAXFRAMES] - replay_frame_ts[idx];
                continue;
            }
            memcpy(job->video + (size_t)kept * REPLAY_FRAME_SIZE,
                   replay_buffer + (size_t)idx * REPLAY_FRAME_SIZE,
                   REPLAY_FRAME_SIZE);
            D_WaypointDrawPlaced(job->video + (size_t)kept * REPLAY_FRAME_SIZE, &replay_frame_wp[idx]);
            ts[kept] = replay_frame_ts[idx] - cut;
            aud[kept] = replay_frame_audio[idx];
            kept++;
        }
        if (kept == 0) {
            free(job->video);
            free(job->frame_durs);
            free(job);
            replay_count = 0;
            return 1;
        }
        n = job->n = kept;
        // With sound under -rlenv (2026-12-09): the video timeline smoothed (a
        // centred average over REPLAY_SMOOTH frames each side, narrowing at the
        // ends so the span stays), spreading a catch-up burst over the stall
        // before it, so the video plays at an even speed instead of freeze, then
        // fast-forward. Its times were scaled by the audio's recorded rate that
        // morning, to keep one length with the audio: the dummy audio driver
        // records 1-2.4% fewer samples than the wall clock, so the video played
        // that much fast. The audio is fitted to the video instead since
        // (replay_snapshot_pcm_fit).
        if (rlenv && replay_audio_buf && n >= 2 && ts[n - 1] > ts[0]
            && aud[n - 1] > aud[0]) {
            // double nominal = (double)(REPLAY_AUDIO_RATE * REPLAY_AUDIO_CHANNELS) / 1000.0;
            // double rate = (double)(aud[n - 1] - aud[0]) / (double)(ts[n - 1] - ts[0]);
            // double scale = rate < nominal && rate > nominal * 0.5 ? rate / nominal : 1.0;   (the morning of 2026-12-09)
            double scale = 1.0;
            static double tsd[REPLAY_MAXFRAMES];
            uint32_t t0 = ts[0];
            for (i = 0; i < n; i++)
                tsd[i] = (double)(ts[i] - t0) * scale;
            for (i = 0; i < n; i++) {
                int k = REPLAY_SMOOTH, j;
                double sum = 0.0;
                if (k > i) k = i;
                if (k > n - 1 - i) k = n - 1 - i;
                for (j = i - k; j <= i + k; j++)
                    sum += tsd[j];
                ts[i] = t0 + (uint32_t)(sum / (2 * k + 1) + 0.5);
            }
        }
        // A burst (2026-12-08: drive.py's catch-up after a slow step, on the
        // wall clock) draws frames in the same millisecond: each gets 1 ms,
        // repaid from the frames after, so the durations sum to the span.
        if (rlenv && replay_audio_buf) {
            int32_t debt = 0;
            for (i = 0; i < n; i++) {
                int32_t diff, dur;
                if (i + 1 < n) {
                    diff = (int32_t)(ts[i + 1] - ts[i]);
                    if (diff < 0) diff = 0;
                    if (diff > 5000) diff = 5000;
                    dur = diff - debt;
                    if (dur < 1) dur = 1;
                    debt += dur - diff;
                    if (diff > 0) prev_dur_ms = (uint32_t)diff;
                } else {
                    dur = (int32_t)prev_dur_ms;
                }
                job->frame_durs[i] = (uint32_t)dur * 90;
            }
        } else
        for (i = 0; i < n; i++) {
            uint32_t dur_ms;
            if (i + 1 < n) {
                int32_t diff = (int32_t)(ts[i + 1] - ts[i]);
                dur_ms = diff > 0 ? (uint32_t)diff : prev_dur_ms;
                if (dur_ms > 5000) dur_ms = 5000;
            } else {
                dur_ms = prev_dur_ms;
            }
            prev_dur_ms = dur_ms;
            job->frame_durs[i] = dur_ms * 90;
        }
#ifndef NO_FAAC
        // Audio: play it back properly. The per-frame (ts, aud)
        // pairs are a wall-clock timestamp and an audio write
        // position captured together in D_ReplayTick. The SDL
        // audio thread can starve under CPU load (game + x264
        // encode + Xvfb), so the true rate runs below the nominal
        // 88.2 int16/ms and a raw ring slice is shorter than the
        // video window. The audio is therefore copied verbatim
        // (replay_snapshot_pcm_raw): the clean continuous recorded
        // stream at its natural 44100 Hz, original sample timing
        // preserved, no remapping to wall-clock, no interpolation,
        // no resampling. The (ts, aud) pairs are used ONLY to
        // synchronize the track with in-game events: they give a
        // least-squares start offset (a constant delay of the
        // whole track, set via an edit list in the audio trak),
        // so events land with their video frames on average. No
        // resampling: the resample (piecewise + linear
        // interpolation) was removed 2026-11-11 at the user's
        // order, so the audio sounds like the original. The tail
        // (past the last frame's timestamp) uses the last
        // interval's local rate.
        {
            double true_rate; // int16 samples (interleaved) per ms
            double tail_rate; // local rate over the last interval
            uint32_t video_window_ms;
            if (n >= 2 && ts[n - 1] > ts[0] && aud[n - 1] > aud[0]) {
                true_rate = (double)(aud[n - 1] - aud[0])
                            / (double)(ts[n - 1] - ts[0]);
            } else {
                true_rate = (double)(REPLAY_AUDIO_RATE
                                     * REPLAY_AUDIO_CHANNELS) / 1000.0;
            }
            // Clamp to a sane range: never faster than nominal
            // (the device cannot deliver more), never below 1
            // sample/ms (a stalled thread).
            if (true_rate > (double)(REPLAY_AUDIO_RATE
                                     * REPLAY_AUDIO_CHANNELS) / 1000.0)
                true_rate = (double)(REPLAY_AUDIO_RATE
                                     * REPLAY_AUDIO_CHANNELS) / 1000.0;
            if (true_rate < 1.0)
                true_rate = 1.0;
            tail_rate = true_rate;
            if (n >= 2 && ts[n - 1] > ts[n - 2]
                && aud[n - 1] > aud[n - 2]) {
                tail_rate = (double)(aud[n - 1] - aud[n - 2])
                            / (double)(ts[n - 1] - ts[n - 2]);
                if (tail_rate > (double)(REPLAY_AUDIO_RATE
                                         * REPLAY_AUDIO_CHANNELS) / 1000.0)
                    tail_rate = (double)(REPLAY_AUDIO_RATE
                                         * REPLAY_AUDIO_CHANNELS) / 1000.0;
                if (tail_rate < 1.0)
                    tail_rate = 1.0;
            }
            video_window_ms = ts[n - 1] - ts[0] + prev_dur_ms;
            // Start offset (seconds): the delay D that best aligns
            // the audio track with the video. Audio sample aud[i]
            // was current at wall-clock ts[i], so it should play
            // at video time (ts[i]-ts[0])/1000. If the track starts
            // at movie time D, sample aud[i] plays at D +
            // (aud[i]-aud[0])/88200. Least-squares D is the mean
            // of (ts[i]-ts[0])/1000 - (aud[i]-aud[0])/88200 over
            // the frames. This is a constant shift of the whole
            // track (positioning, not resampling); the residual
            // is the drift from the starved production rate, which
            // no constant offset can remove.
            {
                double sum = 0.0;
                int cnt = 0;
                int k;
                for (k = 0; k < n; k++) {
                    int32_t dts = (int32_t)(ts[k] - ts[0]);
                    int32_t daud = aud[k] - aud[0];
                    double dk;
                    if (dts < 0 || daud < 0)
                        continue;
                    dk = (double)dts / 1000.0 - (double)daud / 88200.0;
                    sum += dk;
                    cnt++;
                }
                job->audio_start_delay_movie = 0;
                if (cnt > 0) {
                    double off = sum / cnt;
                    double max_off = (double)video_window_ms / 1000.0;
                    if (off < 0.0)
                        off = 0.0;
                    if (off > max_off)
                        off = max_off;
                    job->audio_start_delay_movie =
                        (uint32_t)(off * 90000.0 + 0.5);
                }
            }
            // job->pcm = replay_snapshot_pcm_raw(...)   (every game, before 2026-12-09)
            if (rlenv) {
                job->pcm = replay_snapshot_pcm_fit(ts, aud, n, video_window_ms, tail_rate,
                                                   &job->audio_samples_per_chan);
                job->audio_start_delay_movie = 0;   // fitted: in step from the first frame
            } else
            job->pcm = replay_snapshot_pcm_raw(
                aud, n, prev_dur_ms, tail_rate,
                &job->audio_samples_per_chan);
            // No resample: the recorded audio is copied verbatim;
            // the (ts, aud) pairs only set the track start offset.
            printf("[REPLAY] video window %u ms, audio %u samples/chan (rate %.2f, delay %u/90000)\n",
                   (unsigned int)video_window_ms,
                   job->audio_samples_per_chan, true_rate,
                   job->audio_start_delay_movie);
        }
#endif
    }
    {
        byte *pal = W_CacheLumpName("PLAYPAL", 1);
        if (pal)
            memcpy(job->palette, pal, 256 * 3);
    }
    snprintf(job->filename, sizeof(job->filename), "%s", filename);
    snprintf(job->tmpname, sizeof(job->tmpname), "%s.tmp", filename);
    // Clear the ring now that the snapshot holds the frames: same net
    // effect as the old post-encode clear, and frames captured during
    // the background encode belong to the next replay.
    replay_count = 0;
    replay_encode_busy = 1;
    if (pthread_create(&th, NULL, replay_encode_worker, job) != 0) {
        replay_encode_busy = 0;
        free(job->video);
        free(job->pcm);
        free(job->frame_durs);
        free(job);
        return 1;
    }
    pthread_detach(th);
    printf("[REPLAY] encoding %d frames in background\n", n);
    return 0;
#endif
}

// Wait until no encode is in flight (up to timeout_ms). Returns 1 when
// idle, 0 on timeout.
static int replay_wait_idle(int timeout_ms)
{
    while (replay_encode_busy && timeout_ms > 0)
    {
        usleep(10000);
        timeout_ms -= 10;
    }
    return !replay_encode_busy;
}

// Shutdown flush for continuous capture: queue the partial segment in
// the ring (if any) and wait for every encode to land, so the last
// seconds before QUIT reach disk and no <name>.tmp is left behind by
// a process exit killing the encoder thread mid-file.
void D_ReplayFlushCapture(void)
{
    if (!replay_autocapture || !replay_buffer)
        return;
    if (!replay_wait_idle(60000))
    {
        printf("[REPLAY] flush: previous encode still running, giving up\n");
        return;
    }
    if (replay_count > 0)
    {
        char name[256];
        D_ReplayNextFilename(name, sizeof(name));
        printf("[REPLAY] flush: final partial segment (%d frames)\n",
               replay_count);
        D_ReplaySaveMP4(name);
    }
    if (!replay_wait_idle(60000))
        printf("[REPLAY] flush: final encode still running, giving up\n");
}
