// d_rlenv.c - RL environment mode (-rlenv). See d_rlenv.h and
// agent/rl/SPEC.md.

#include <errno.h>
#include <math.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include "doomtype.h"
#include "doomstat.h"
#include "d_player.h"
#include "i_video.h"
#include "m_argv.h"
#include "d_loop.h"
#include "p_local.h"
#include "r_state.h"
#include "r_main.h"
#include "m_misc.h"
#include "tables.h"
#include "m_bbox.h"
#include "t_turn.h"
#include "t_combat.h"
#include "d_diablo.h"
#include "d_diablo_ui.h"
#include "p_inter.h"
#include "i_timer.h"

#include "d_rlenv.h"
#include "d_waypoint.h"
#include "am_map.h"
#include "w_wad.h"
#include "doomdata.h"
#include "p_setup.h"
#include "d_main.h"   // show_endoom
#include "r_data.h"
#include "i_swap.h"
#include "z_zone.h"

boolean rlenv = false;
boolean rl_autosave = false;           // -rlautosave (d_rlenv.h)
static boolean rl_poslog = false;      // -rlposlog: a [POS] line a second in the game log
static int rl_attack_tic = -1;          // the last tic a monster began an attack on the player
static mobj_t *rl_track_mo = NULL;      // aim_streak: the monster the aim probes found last tic
static int rl_track_n = 0, rl_track_tic = -1;
boolean rldrive = false;

static const char *rl_cmdpipe = "/tmp/doom_cmd.txt";
static int rl_statefd = -1;     // -1 = stdout with "[RL] " prefix

// Frame segment layout (little-endian, all uint32 in the header):
//   0  magic 'DDFB' (0x42464444)
//   4  version (1)
//   8  width (320)      12 height (200)
//  16  seq: odd while a frame is being written, even when complete;
//      bumped by 2 per published frame
//  20  gametic of the frame
//  24..63 reserved
//  64  pixels, width*height palette indices, row-major
//  64+w*h  palette, 256 RGB triples (768 bytes), as displayed
//  64+w*h+768  depth, width*height uint16 (version 2, 2026-11-22;
//      header word 24 holds this offset): RL_DepthBegin
//  then the map, width*height palette indices (version 3, 2026-12-03;
//      header word 28 holds this offset, word 32 its map units a pixel):
//      the automap drawn offscreen every published frame (AM_DrawOffscreen)
#define RL_SHM_HDR   64
#define RL_SHM_PIX   (SCREENWIDTH * SCREENHEIGHT)
#define RL_SHM_DEPTH_OFS (RL_SHM_HDR + RL_SHM_PIX + 768)
#define RL_SHM_MAP_OFS (RL_SHM_DEPTH_OFS + RL_SHM_PIX * 2)
#define RL_SHM_SIZE  (RL_SHM_MAP_OFS + RL_SHM_PIX)    // RL_SHM_MAP_OFS before (version 2)
#define RL_NEAR_FOES   16     // the state line's near_foes, at most
#define RL_NEAR_FOES_R 512    // map units (the env's reload_safe)
// #define RL_MAP_UPP   8                                // the map's map units a pixel: 2560 x 1600 units   (320 x 200, the env shrank it, before 2026-12-14)
// The policy's map drawn at the policy's own size (2026-12-14, the user's): the env's
// area resize of a 320 x 200 map blurred 1-px walls to ~40% and the waypoint to a dim
// ~3 x 2 blob; drawn at 128 x 80 the lines and the waypoint stay crisp. Same coverage.
#define RL_MAP_W     128
#define RL_MAP_H     80
#define RL_MAP_UPP   20                               // 2560 x 1600 units, as before
static byte *rl_shm = NULL;
static uint16_t rl_depth[SCREENWIDTH * SCREENHEIGHT];
boolean rl_depth_on = false;
boolean rl_depth_psprite = false;
boolean rl_depth_skip = false;
static uint32_t rl_frame_seq = 0;

static boolean rl_realtime = false;   // -rlrealtime: RL_PaceTic keeps 35 tics a second

void RL_Init(void)
{
    int p;

    if (M_CheckParm("-rlenv") > 0)
        rlenv = true;
    if (M_CheckParm("-rlautosave") > 0)
        rl_autosave = true;
    if (M_CheckParm("-rlposlog") > 0)
        rl_poslog = true;
    // -rlenv implies -rldrive: control and output are common to both.
    if (rlenv || M_CheckParm("-rldrive") > 0)
        rldrive = true;
    if (!rldrive)
        return;

    p = M_CheckParmWithArgs("-cmdpipe", 1);
    if (p > 0)
        rl_cmdpipe = myargv[p + 1];

    p = M_CheckParmWithArgs("-statepipe", 1);
    if (p > 0)
    {
        const char *path = myargv[p + 1];
        struct stat st;
        // A dead reader must not kill the game with SIGPIPE: writes
        // then fail with EPIPE and RL_Emit stops writing.
        signal(SIGPIPE, SIG_IGN);
        if (stat(path, &st) == 0 && S_ISFIFO(st.st_mode))
        {
            // Blocking open: waits until the env opens the read end.
            printf("[RL] waiting for reader on state pipe %s\n", path);
            fflush(stdout);
            rl_statefd = open(path, O_WRONLY);
        }
        else
        {
            rl_statefd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
        }
        if (rl_statefd < 0)
            printf("[RL] cannot open state pipe %s: %s (using stdout)\n",
                   path, strerror(errno));
    }

    p = M_CheckParmWithArgs("-shm", 1);
    if (p > 0)
    {
        const char *name = myargv[p + 1];
        int fd = shm_open(name, O_CREAT | O_RDWR, 0600);
        if (fd < 0 || ftruncate(fd, RL_SHM_SIZE) != 0)
        {
            printf("[RL] cannot create shm %s: %s\n", name, strerror(errno));
        }
        else
        {
            void *m = mmap(NULL, RL_SHM_SIZE, PROT_READ | PROT_WRITE,
                           MAP_SHARED, fd, 0);
            if (m == MAP_FAILED)
                printf("[RL] cannot map shm %s: %s\n", name, strerror(errno));
            else
            {
                uint32_t *h = (uint32_t *) m;
                rl_shm = (byte *) m;
                memset(rl_shm, 0, RL_SHM_HDR);
                h[0] = 0x42464444;      // 'DDFB'
                // h[1] = 3;               // 2 before 2026-12-03 (no map), 1 before 2026-11-22 (no depth)
                h[1] = 4;               // 3 before 2026-12-14 (the map at the screen's size)
                h[2] = SCREENWIDTH;
                h[3] = SCREENHEIGHT;
                h[6] = RL_SHM_DEPTH_OFS;
                h[7] = RL_SHM_MAP_OFS;
                h[8] = RL_MAP_UPP;
                h[9] = RL_MAP_W;
                h[10] = RL_MAP_H;
                rl_depth_on = true;
            }
        }
        if (fd >= 0)
            close(fd);
    }

    if (rlenv)
    {
        // Fixed tics, as fast as possible: one tic per TryRunTics call,
        // never waiting on the wall clock.
        singletics = true;
        // ENDOOM waits for a keypress nobody will send.
        show_endoom = 0;
        // -rlrealtime (2026-12-28, the user's): game runs (drive.py) keep
        // 35 tics a second here (RL_PaceTic), one clock for every command;
        // training passes nothing and runs as fast as it can.
        rl_realtime = M_ParmExists("-rlrealtime");
        // -nodraw (vanilla reads it only under -timedemo): no D_Display
        // and no I_FinishUpdate at all. Game logic is unaffected, but the
        // published frame and any replay capture are never drawn.
        if (M_ParmExists("-nodraw"))
        {
            nodrawers = true;
            printf("[RL] -nodraw: rendering off (frames and capture are not drawn)\n");
        }
    }

    printf("[RL] %s on: cmdpipe %s, state %s\n", rlenv ? "rlenv" : "rldrive",
           rl_cmdpipe, rl_statefd >= 0 ? "pipe" : "stdout");
}

// The game's clock under -rlrealtime: tic N runs at N/35 s after the clock
// started, less the consult waits. A wait for the driver's answer counts as
// real time (inference), except one long enough to pause the audio (a
// consult): that one is taken out whole, from the decision's publish on.
// Far behind (a load, a hitch), it starts over rather than sprint.
static int rl_pace_base = 0, rl_pace_tics = -1, rl_pace_wait_at = 0;

void RL_PaceTic(void)
{
    int now, due;
    if (!rl_realtime)
        return;
    now = I_GetTimeMS();
    if (rl_pace_tics < 0)
    {
        rl_pace_base = now;
        rl_pace_tics = 0;
    }
    due = rl_pace_base + (int) ((long long) rl_pace_tics * 1000 / TICRATE);
    if (due > now)
        I_Sleep(due - now);
    else if (now - due > 1000)
        rl_pace_base = now - (int) ((long long) rl_pace_tics * 1000 / TICRATE);
    rl_pace_tics++;
}

void RL_PaceWait(boolean begin, boolean consult)
{
    int now = I_GetTimeMS();
    if (begin)
        rl_pace_wait_at = now;
    else if (consult && rl_pace_tics >= 0)
        rl_pace_base += now - rl_pace_wait_at;
}

const char *RL_CmdPipePath(void)
{
    return rl_cmdpipe;
}

void RL_Emit(const char *fmt, ...)
{
    char buf[4096];
    va_list args;
    int n;

    if (!rldrive)
        return;

    va_start(args, fmt);
    n = vsnprintf(buf, sizeof(buf) - 1, fmt, args);
    va_end(args);
    if (n < 0)
        return;
    if (n > (int)sizeof(buf) - 2)
        n = (int)sizeof(buf) - 2;
    buf[n++] = '\n';
    buf[n] = '\0';

    if (rl_statefd < 0)
    {
        printf("[RL] %s", buf);
        fflush(stdout);
        return;
    }
    {
        // One write per line: lines under PIPE_BUF (4096) are atomic.
        const char *s = buf;
        while (n > 0)
        {
            ssize_t w = write(rl_statefd, s, n);
            if (w < 0)
            {
                if (errno == EINTR)
                    continue;
                printf("[RL] state pipe write failed: %s (using stdout)\n",
                       strerror(errno));
                close(rl_statefd);
                rl_statefd = -1;
                return;
            }
            s += w;
            n -= (int)w;
        }
    }
}

// The drill's state (2026-12-18: up here, where RL_EmitState's drill_high reads it).
static boolean rl_drill;                // DRILL ON (2026-11-20): an awake monster ahead, always
static int rl_drill_high;               // DRILL ON AIM / PROJ ... HIGH <dz> (2026-12-18): monsters at least dz units above (dz > 0) or -dz below, 0 off
static int rl_high_n[2];                // its monsters spawned high, and not (no elevated spot): the state line's drill_high

// The aim_on probes (RL_EmitState's aim_on): the living monster a shot now
// would be aimed at, or NULL. Leaves linetarget as the probes set it.
// static mobj_t *RL_AimProbe(player_t *p)   (before 2026-11-27: far added)
// far: the facing ray at the guns' 1024 units whatever the weapon (aim_ray).
static mobj_t *RL_AimProbe(player_t *p, boolean far)
{
    mobj_t *mo = p->mo;
    angle_t an;
    boolean single;     // melee too, before 2026-11-27
    fixed_t reach;

    if (mo == NULL)
        return NULL;
    an = mo->angle;
    // melee = p->readyweapon == wp_fist || p->readyweapon == wp_chainsaw;   (single's, before 2026-11-27)
    // single = melee || p->readyweapon == wp_pistol || p->readyweapon == wp_chaingun;   (the shotguns' side probes, before 2026-11-27)
    single = true;      // 2026-11-27: the facing ray alone for every weapon, no tolerance either side
    reach = p->readyweapon == wp_fist ? MELEERANGE
          : p->readyweapon == wp_chainsaw ? MELEERANGE + 1 : 16*64*FRACUNIT;
    if (far)
        reach = 16*64*FRACUNIT;
    // P_AimLineAttack(mo, an, 16*64*FRACUNIT);   (every weapon, before 2026-11-24)
    P_AimLineAttack(mo, an, reach);
    if (!linetarget && !single)
        P_AimLineAttack(mo, an + (1<<26), 16*64*FRACUNIT);
    if (!linetarget && !single)
        P_AimLineAttack(mo, an - (1<<26), 16*64*FRACUNIT);
    if (linetarget && linetarget->player == NULL && linetarget->health > 0
        && !(linetarget->flags & (MF_RLHIDDEN | MF_RLPRACTICE))
        && ((linetarget->flags & MF_COUNTKILL) || linetarget->type == MT_SKULL))
        return linetarget;
    return NULL;
}

static mobj_t *RL_NearestFoe(mobj_t *mo, int *dist_out);
static mobj_t *RL_ViewFoe(mobj_t *mo, int *dist_out);
static boolean RL_CrossesFence(mobj_t *a, mobj_t *b);
static int RL_FenceDist(mobj_t *mo);

void RL_PublishFrame(void)
{
    volatile uint32_t *h;

    if (rl_shm == NULL || I_VideoBuffer == NULL)
        return;
    h = (volatile uint32_t *) rl_shm;
    h[4] = ++rl_frame_seq;              // odd: writing
    __sync_synchronize();
    memcpy(rl_shm + RL_SHM_HDR, I_VideoBuffer, RL_SHM_PIX);
    I_GetPaletteRGB(rl_shm + RL_SHM_HDR + RL_SHM_PIX);
    memcpy(rl_shm + RL_SHM_DEPTH_OFS, rl_depth, sizeof(rl_depth));
    if (gamestate == GS_LEVEL)
        // AM_DrawOffscreen((pixel_t *) (rl_shm + RL_SHM_MAP_OFS), SCREENWIDTH, SCREENHEIGHT, RL_MAP_UPP);   (before 2026-12-14)
        AM_DrawOffscreen((pixel_t *) (rl_shm + RL_SHM_MAP_OFS), RL_MAP_W, RL_MAP_H, RL_MAP_UPP);
    else
        memset(rl_shm + RL_SHM_MAP_OFS, 0, RL_SHM_PIX);
    h[5] = (uint32_t) gametic;
    __sync_synchronize();
    h[4] = ++rl_frame_seq;              // even: complete
}

void RL_DepthBegin(void)
{
    int y;

    if (!rl_depth_on)
        return;
    memset(rl_depth, 0, sizeof(rl_depth));
    for (y = 0; y < viewheight; y++)
    {
        uint16_t *row = rl_depth + (viewwindowy + y) * SCREENWIDTH + viewwindowx;
        int x;

        for (x = 0; x < scaledviewwidth; x++)
            row[x] = 0xffff;
    }
}

static uint16_t RL_DepthUnits(fixed_t z)
{
    z >>= FRACBITS;
    return z < 1 ? 1 : z > 0xfffe ? 0xfffe : (uint16_t) z;
}

void RL_DepthCol(int x, int yl, int yh, int scale)
{
    uint16_t d, *p;
    int w = 1 << detailshift, y, i;

    if (!rl_depth_on || rl_depth_skip || yl > yh || yl < 0 || yh >= viewheight)
        return;
    // A column's scale is projection / distance (R_ScaleFromGlobalAngle).
    d = rl_depth_psprite ? 0 : scale <= 0 ? 0xfffe : RL_DepthUnits(FixedDiv(projection, scale));
    p = rl_depth + (viewwindowy + yl) * SCREENWIDTH + viewwindowx + (x << detailshift);
    for (y = yl; y <= yh; y++, p += SCREENWIDTH)
        for (i = 0; i < w; i++)
            p[i] = d;
}

void RL_DepthSpan(int y, int x1, int x2, int dist)
{
    uint16_t d, *p;
    int x, n;

    if (!rl_depth_on || x1 > x2 || y < 0 || y >= viewheight)
        return;
    d = RL_DepthUnits(dist);
    p = rl_depth + (viewwindowy + y) * SCREENWIDTH + viewwindowx + (x1 << detailshift);
    n = (x2 - x1 + 1) << detailshift;
    for (x = 0; x < n; x++)
        p[x] = d;
}

// One screen pixel's depth, in map units (2026-11-24), depth-tested: an
// overlay drawn after the 3D view (the waypoint skull) writes its distance
// only where it is nearer than what the renderer put there, so its colour
// shows through walls but its depth doesn't (it wrote over everything, at
// first that day). The player's weapon (0) always stays in front.
void RL_DepthPixel(int x, int y, double units)
{
    uint16_t d, *p;

    if (!rl_depth_on || x < 0 || x >= SCREENWIDTH || y < 0 || y >= SCREENHEIGHT)
        return;
    d = units < 1 ? 1 : units > 0xfffe ? 0xfffe : (uint16_t) units;
    p = &rl_depth[y * SCREENWIDTH + x];
    // *p = d;   (no depth test, at first 2026-11-24)
    if (d < *p)
        *p = d;
}

static const char *RL_ModeName(void)
{
    static const char *names[] = {
        "OFF", "EXPLORE", "PLANNING", "TARGETING", "CONFIRM",
        "PULSE", "REACTION", "ROUND_END"
    };
    switch (gamestate)
    {
      case GS_LEVEL:
        break;
      case GS_INTERMISSION:
        return "INTERMISSION";
      case GS_FINALE:
        return "FINALE";
      default:
        return "DEMOSCREEN";
    }
    if (turnctrl.state >= 0 && turnctrl.state <= TS_ROUND_END)
        return names[turnctrl.state];
    return "?";
}

// Angle in whole degrees, 0..359 (Doom convention: counterclockwise
// from east).
static int RL_AngleDeg(angle_t a)
{
    return (int) (((uint64_t) a * 360) >> 32);
}

static int rl_fast_speed = -1;          // -rlfast (map units per tic); -1 unparsed, 0 off
static int rl_fast_tics;                // tics at or over it since the last decision
static mobj_t *rl_move_mo;              // the player mobj at the last explore tic
static fixed_t rl_move_x, rl_move_y;
static int rl_move_tic = -1;

static int rl_bpfull_tic = -1000000;   // gametic of the last failed pickup on a full backpack

void RL_NoteBackpackFull(void)
{
    rl_bpfull_tic = gametic;
}

// The point of the segment v1-v2 closest to (px,py), in map units.
static void RL_SegClosest(double px, double py, const line_t *ld, double *cx, double *cy)
{
    double ax = ld->v1->x / (double) FRACUNIT, ay = ld->v1->y / (double) FRACUNIT;
    double bx = ld->v2->x / (double) FRACUNIT, by = ld->v2->y / (double) FRACUNIT;
    double dx = bx - ax, dy = by - ay, len2 = dx * dx + dy * dy, t = 0;
    if (len2 > 0)
    {
        t = ((px - ax) * dx + (py - ay) * dy) / len2;
        t = t < 0 ? 0 : t > 1 ? 1 : t;
    }
    *cx = ax + t * dx;
    *cy = ay + t * dy;
}

// Distance from (px,py) to the segment v1-v2, in map units.
static double RL_SegDist(double px, double py, const line_t *ld)
{
    double cx, cy;
    RL_SegClosest(px, py, ld, &cx, &cy);
    return sqrt((cx - px) * (cx - px) + (cy - py) * (cy - py));
}

static boolean RL_IsExitLine(const line_t *ld)
{
    // S1 / W1 exit and secret exit (vanilla specials).
    return ld->special == 11 || ld->special == 52
        || ld->special == 51 || ld->special == 124;
}

// A frontier portal: a two-sided line from a visited sector into an
// unvisited one that the player could pass -- a step up of at most 24
// units and room to stand (56) -- or that has a special of its own (a
// Door and lift sectors (2026-11-17): a Doom door is a small sector whose
// ceiling moves, a lift one whose floor moves. Found from the line
// specials that move them: a manual door's line moves its back sector,
// a remote door or lift trigger moves the sectors with its tag. Built
// once per level, on first use.
#define RL_DOOR 1
#define RL_LIFT 2
static byte *rl_passage;
static sector_t *rl_passage_for;
static int rl_passage_n;
static boolean rl_passage_dirty = true;

// 1 manual door (moves the line's back sector), 2 remote door, 3 lift
// (both move the tagged sectors), 0 neither.
static int RL_PassageSpecial(int special)
{
    switch (special)
    {
      case 1: case 26: case 27: case 28: case 31: case 32: case 33: case 34:
      case 117: case 118:
        return 1;
      case 2: case 3: case 4: case 16: case 29: case 42: case 46: case 50:
      case 61: case 63: case 75: case 76: case 86: case 90: case 99: case 103:
      case 105: case 106: case 107: case 108: case 109: case 110: case 111:
      case 112: case 113: case 114: case 115: case 116:
      case 133: case 134: case 135: case 136: case 137:
        return 2;
      case 10: case 21: case 62: case 88: case 120: case 121: case 122: case 123:
      case 53: case 87:          // perpetual platforms (2026-11-29): rise and fall forever
        return 3;
      default:
        return 0;
    }
}

// RL_DOOR, RL_LIFT or 0 for a sector.
static int RL_Passage(const sector_t *sec)
{
    int i, t;
    if (rl_passage_dirty || rl_passage_for != sectors || rl_passage_n != numsectors)
    {
        free(rl_passage);
        rl_passage = calloc(numsectors > 0 ? numsectors : 1, 1);
        rl_passage_for = sectors;
        rl_passage_n = numsectors;
        rl_passage_dirty = false;
        for (i = 0; i < numlines; i++)
        {
            line_t *li = &lines[i];
            int k = RL_PassageSpecial(li->special);
            if (k == 1 && li->backsector != NULL)
                rl_passage[li->backsector - sectors] = RL_DOOR;
            else if (k > 1 && li->tag != 0)     // tag 0 would match every untagged sector
                for (t = -1; (t = P_FindSectorFromLineTag(li, t)) >= 0;)
                    if (rl_passage[t] != RL_DOOR)
                        rl_passage[t] = k == 2 ? RL_DOOR : RL_LIFT;
        }
    }
    return sec != NULL && rl_passage != NULL ? rl_passage[sec - sectors] : 0;
}

// Rooms: door/lift-separated areas. A room is a connected set of
// non-passage sectors joined by lines the player can walk across either
// way (a step of at most 24 and 56 units of opening, the frontier test);
// a door or lift sector belongs to no room, so crossing one counts only
// on entering the area beyond it, and sector boundaries inside one area
// (floor changes, alcoves, thresholds) count for nothing. Room ids are
// union-find roots over sectors, built once per level; the count is the
// distinct rooms among the visited sectors, so it follows the visited
// list's lifecycle (reset and replayed with it) with no state of its own.
static int *rl_room;
static sector_t *rl_room_for;
static int rl_room_n;

static int RL_RoomRoot(int i)
{
    while (rl_room[i] != i)
    {
        rl_room[i] = rl_room[rl_room[i]];
        i = rl_room[i];
    }
    return i;
}

static int RL_RoomsVisited(void)
{
    int i, rooms = 0;
    boolean rebuild = rl_passage_dirty || rl_room_for != sectors
        || rl_room_n != numsectors;

    if (numsectors <= 0)
        return 0;
    RL_Passage(&sectors[0]);            // rebuild the passage table first
    if (rebuild)
    {
        free(rl_room);
        rl_room = malloc(sizeof(int) * numsectors);
        rl_room_for = sectors;
        rl_room_n = numsectors;
        for (i = 0; i < numsectors; i++)
            rl_room[i] = i;
        for (i = 0; i < numlines; i++)
        {
            line_t *li = &lines[i];
            sector_t *a = li->frontsector, *b = li->backsector;
            fixed_t top, bottom, step;
            int ra, rb;

            if (a == NULL || b == NULL || a == b || (li->flags & ML_BLOCKING))
                continue;
            if (RL_Passage(a) != 0 || RL_Passage(b) != 0)
                continue;
            top = a->ceilingheight < b->ceilingheight
                ? a->ceilingheight : b->ceilingheight;
            bottom = a->floorheight > b->floorheight
                ? a->floorheight : b->floorheight;
            step = a->floorheight - b->floorheight;
            if (step < 0)
                step = -step;
            if (step > 24 * FRACUNIT || top - bottom < 56 * FRACUNIT)
                continue;
            ra = RL_RoomRoot((int) (a - sectors));
            rb = RL_RoomRoot((int) (b - sectors));
            if (ra != rb)
                rl_room[rb] = ra;
        }
    }
    for (i = 0; i < numsectors; i++)
    {
        int j, root;

        if (RL_Passage(&sectors[i]) != 0 || !T_SectorVisited(i))
            continue;
        root = RL_RoomRoot(i);
        for (j = 0; j < i; j++)
            if (RL_Passage(&sectors[j]) == 0 && T_SectorVisited(j)
                && RL_RoomRoot(j) == root)
                break;
        if (j == i)
            rooms++;
    }
    return rooms;
}

// Whether the player holds the key a locked door special needs (true for
// any other special).
static boolean RL_HasKeyFor(int special)
{
    player_t *p = &players[consoleplayer];
    switch (special)
    {
      case 26: case 32: case 99: case 133:
        return p->cards[it_bluecard] || p->cards[it_blueskull];
      case 27: case 34: case 136: case 137:
        return p->cards[it_yellowcard] || p->cards[it_yellowskull];
      case 28: case 33: case 134: case 135:
        return p->cards[it_redcard] || p->cards[it_redskull];
      default:
        return true;
    }
}

// A portal through a door or onto a lift: either side is one.
static boolean RL_PassagePortal(const line_t *ld)
{
    return RL_Passage(ld->frontsector) != 0 || RL_Passage(ld->backsector) != 0;
}

// door or lift opened from it). Blocking lines never count.
static boolean RL_IsFrontier(const line_t *ld)
{
    sector_t *a = ld->frontsector, *b = ld->backsector;
    boolean va, vb;
    fixed_t top, bottom;
    if (b == NULL || a == NULL || (ld->flags & ML_BLOCKING))
        return false;
    va = T_SectorVisited(a - sectors);
    vb = T_SectorVisited(b - sectors);
    if (va == vb)
        return false;
    if (!va)
    {
        sector_t *t = a; a = b; b = t;          // a visited, b not
    }
    if (ld->special != 0)
        return true;
    top = a->ceilingheight < b->ceilingheight ? a->ceilingheight : b->ceilingheight;
    bottom = a->floorheight > b->floorheight ? a->floorheight : b->floorheight;
    return b->floorheight - a->floorheight <= 24 * FRACUNIT
        && top - bottom >= 56 * FRACUNIT;
}

// A portal of sector s (2026-11-16): a two-sided line between s and
// another sector, visited or not, that the player could pass from s --
// the same test as a frontier: a step up of at most 24 units and room to
// stand (56), or a special of its own (a door or lift opened from it).
// Blocking lines never count.
static boolean RL_IsPortalOf(const line_t *ld, const sector_t *s)
{
    const sector_t *b;
    fixed_t top, bottom;
    if (ld->frontsector == NULL || ld->backsector == NULL || (ld->flags & ML_BLOCKING))
        return false;
    if (ld->frontsector == s)
        b = ld->backsector;
    else if (ld->backsector == s)
        b = ld->frontsector;
    else
        return false;
    if (b == s)
        return false;
    if (ld->special != 0)
        return true;
    top = s->ceilingheight < b->ceilingheight ? s->ceilingheight : b->ceilingheight;
    bottom = s->floorheight > b->floorheight ? s->floorheight : b->floorheight;
    return b->floorheight - s->floorheight <= 24 * FRACUNIT
        && top - bottom >= 56 * FRACUNIT;
}

// A line the player could USE: one with a special (a locked door only
// with its key, 2026-11-17), a switch already pressed (a one-shot switch
// loses its special but keeps a switch texture), or (2026-11-17) the
// face of a door sector (a remote door: USE doesn't open it, but it is
// no random press).
static boolean RL_UsableLine(line_t *li)
{
    side_t *sd = &sides[li->sidenum[0]];
    int i;
    if (li->special != 0)
        return RL_HasKeyFor(li->special);
    if (li->frontsector != NULL && li->backsector != NULL
        && (RL_Passage(li->frontsector) == RL_DOOR || RL_Passage(li->backsector) == RL_DOOR))
        return true;
    for (i = 0; i < numswitches * 2; i++)
        if (switchlist[i] == sd->toptexture || switchlist[i] == sd->midtexture
            || switchlist[i] == sd->bottomtexture)
            return true;
    return false;
}

// wall_dist (2026-11-16): the distance along the facing to the first line
// the player can't pass -- one-sided, blocking, or an opening too low or
// a step too high -- within RL_WALL_RANGE; -1 when none. The env's
// wall_look penalty (staring at a wall up close). Reward shaping only.
#define RL_WALL_RANGE 128
// look_dist (2026-12-10): the same through see-through fences (RL_Fence),
// for wall_look: bars with a view past them are no bare wall; wall_dist
// still stops at them (USE at a fence stays free, the user's call).
static mobj_t *rl_wall_mo;
static int rl_wall_dist;
static int rl_look_dist;
static boolean RL_Fence(line_t *li);
static boolean rl_wall_special;    // the line the trace stopped at is usable
static int rl_wall_line;           // the line the trace stopped at, -1 none

static boolean RL_WallTraverse(intercept_t *in)
{
    line_t *li;
    int d;
    if (!in->isaline)
        return true;
    li = in->d.line;
    if (li->backsector != NULL && !(li->flags & ML_BLOCKING))
    {
        P_LineOpening(li);
        if (openrange >= 56 * FRACUNIT && openbottom - rl_wall_mo->z <= 24 * FRACUNIT)
            return true;                    // passable: look on through it
    }
    d = FixedMul(in->frac, RL_WALL_RANGE * FRACUNIT) >> FRACBITS;
    if (rl_wall_dist < 0)
    {
        rl_wall_dist = d;
        rl_wall_line = (int) (li - lines);
        rl_wall_special = RL_UsableLine(li);
    }
    if (RL_Fence(li))
        return true;
    rl_look_dist = d;
    return false;
}

static int RL_WallDist(mobj_t *mo)
{
    int a = mo->angle >> ANGLETOFINESHIFT;
    rl_wall_mo = mo;
    rl_wall_dist = -1;
    rl_look_dist = -1;
    rl_wall_line = -1;
    rl_wall_special = false;
    P_PathTraverse(mo->x, mo->y,
                   mo->x + RL_WALL_RANGE * finecosine[a], mo->y + RL_WALL_RANGE * finesine[a],
                   PT_ADDLINES, RL_WallTraverse);
    return rl_wall_dist;
}

// wall_use: a usable wall in reach -- a line with a special that the
// player can't walk through by the wall trace's own rule (a switch, a
// closed or still half-open door, a pressed one-shot switch (2026-11-17);
// walk-over triggers are passable and
// don't count) within USE range (64) of the player and within 45 degrees
// of the facing. The env never charges wall_look then, so lining up on a
// switch or waiting at a door as it opens costs nothing.
static boolean RL_WallUse(mobj_t *mo)
{
    double px = mo->x / (double) FRACUNIT, py = mo->y / (double) FRACUNIT;
    int i;
    for (i = 0; i < numlines; i++)
    {
        line_t *li = &lines[i];
        double cx, cy, rel;
        if (!RL_UsableLine(li))
            continue;
        if (li->backsector != NULL && !(li->flags & ML_BLOCKING))
        {
            P_LineOpening(li);
            if (openrange >= 56 * FRACUNIT && openbottom - mo->z <= 24 * FRACUNIT)
                continue;                   // passable: a walk-over line, an open door
        }
        RL_SegClosest(px, py, li, &cx, &cy);
        if ((cx - px) * (cx - px) + (cy - py) * (cy - py) > 64.0 * 64.0)
            continue;
        rel = atan2(cy - py, cx - px) * 180.0 / M_PI - RL_AngleDeg(mo->angle);
        while (rel > 180.0)
            rel -= 360.0;
        while (rel <= -180.0)
            rel += 360.0;
        if (rel >= -45.0 && rel <= 45.0)
            return true;
    }
    return false;
}

// ---------------------------------------------------------------------
// Path guidance (2026-11-17): path_dist / path_rel on the state line,
// the walking distance and direction to the nearest unvisited room, so
// the env's time penalty and look reward follow corridors around bends
// instead of pointing through walls. Reward shaping only.
//
// The graph: 32-unit cells over the map's bounding box, 8 directions,
// by the GOTO pathfinder's rules (t_action.c): the player fits at a
// cell's centre (P_CheckPosition, and the full height between floor and
// ceiling), never climbs more than 24 units from one cell to the next,
// and the segment between the centres is clear at its quarter points.
// It is built once per level (RL_LevelSetup, so after each LOAD), with
// every door sector's ceiling raised to its open height for the build,
// and each edge remembers the door sector it crosses, if any.
//
// The field: Dijkstra from every cell in an unvisited sector that is
// not a door (a door's own sector never pays, rooms()), over edges whose
// door is open now or one the player can open (a manual door, a locked
// one only with its key). Recomputed only when the visited set, the
// keys or a door's open state changes. Movers other than doors (lifts,
// floors) are taken as they were at the build.
// ---------------------------------------------------------------------

#define RL_CELL      32
#define RL_PATH_AIM  4              // cells ahead along the path: path_rel's aim
#define RL_PATH_AHEAD 6             // cells ahead along the path: path_ahead (training waypoints)
static const int rl_dx[8] = { 1, 1, 0, -1, -1, -1, 0, 1 };
static const int rl_dy[8] = { 0, 1, 1, 1, 0, -1, -1, -1 };
static const int rl_cost[8] = { 32, 45, 32, 45, 32, 45, 32, 45 };
// Ledge margin (2026-11-29): a path along a drop's rim asks for more precision
// than a sampling policy has -- a step off line falls off. Cells next to a drop
// of more than 24 units (rl_gpen 2) and the cells next to those (1) cost extra
// to stand on, so paths keep to the middle of walkways and hug a rim only when
// there is no other way.
static const int rl_pen_cost[3] = { 0, 32, 96 };
static byte *rl_gpen;           // per cell: 2 beside a drop, 1 one cell further, 0 clear
// Lifts and moving platforms (2026-11-29): the grid takes their floors as they
// were at the build, so a path across one -- level with the floor at the build,
// a shortcut -- leads the player onto a platform that rises or sinks under it.
// Standing on a lift cell costs RL_LIFT_COST, so a path rides one only to change
// level (no way around), not to cross it.
#define RL_LIFT_COST 160
static byte *rl_glift;          // per cell: 1 in a lift or moving-platform sector
// Damaging floors (2026-12-04): standing on a nukage, slime or lava cell costs
// RL_HURT_COST (32 cells' walk), so a path crosses one only when there is no
// way around -- routes, path_dist and the corner and frontier points with it.
#define RL_HURT_COST 1024
static boolean RL_HurtFloor(const sector_t *s);
static short *rl_gsec;          // the sector at the cell's centre, -1 not standable

// The cost of the step from cell c in direction d: its length plus the ledge
// margin of the cell it leaves, its lift and damaging-floor costs.
static int RL_StepCost(int c, int d)
{
    return rl_cost[d] + (rl_gpen != NULL ? rl_pen_cost[rl_gpen[c]] : 0)
           + (rl_glift != NULL && rl_glift[c] ? RL_LIFT_COST : 0)
           + (rl_gsec != NULL && rl_gsec[c] >= 0 && RL_HurtFloor(&sectors[rl_gsec[c]]) ? RL_HURT_COST : 0);
}

static int rl_gw, rl_gh, rl_gx0, rl_gy0;   // grid size; origin, map units
static byte *rl_gedge;          // bit d: the player can step from the cell to neighbour d
static short *rl_gdoor;         // [cell * 8 + d]: the door sector edge d crosses, -1 none
static int *rl_gdist;           // distance to the nearest target, -1 none reachable
static byte *rl_doorok;         // per sector, for the current field: a door the player can pass
static boolean rl_graph_dirty = true;
static sector_t *rl_graph_for;
static unsigned rl_path_sig;
static boolean rl_path_have;

// The player could stand at (x, y): fits, by the pathfinder's rule.
static boolean RL_Stand(mobj_t *mo, fixed_t x, fixed_t y, fixed_t *floor_out)
{
    if (!P_CheckPosition(mo, x, y) || tmceilingz - tmfloorz < mo->height)
        return false;
    *floor_out = tmfloorz;
    return true;
}

static fixed_t RL_CellX(int c) { return (fixed_t) (rl_gx0 + (c % rl_gw) * RL_CELL + RL_CELL / 2) << FRACBITS; }
static fixed_t RL_CellY(int c) { return (fixed_t) (rl_gy0 + (c / rl_gw) * RL_CELL + RL_CELL / 2) << FRACBITS; }

static void RL_BuildGraph(mobj_t *pmo)
{
    int i, c, d, n, minx = 0, miny = 0, maxx = 0, maxy = 0;
    fixed_t *floors, *ceil_saved;
    int t0 = I_GetTimeMS();

    free(rl_gedge); free(rl_gsec); free(rl_gdoor); free(rl_gdist); free(rl_doorok); free(rl_gpen); free(rl_glift);
    rl_gedge = NULL; rl_gsec = NULL; rl_gdoor = NULL; rl_gdist = NULL; rl_doorok = NULL; rl_gpen = NULL;
    rl_glift = NULL;
    rl_graph_dirty = false;
    rl_graph_for = sectors;
    rl_path_have = false;
    if (numvertexes <= 0)
        return;
    for (i = 0; i < numvertexes; i++)
    {
        int vx = vertexes[i].x >> FRACBITS, vy = vertexes[i].y >> FRACBITS;
        if (i == 0 || vx < minx) minx = vx;
        if (i == 0 || vx > maxx) maxx = vx;
        if (i == 0 || vy < miny) miny = vy;
        if (i == 0 || vy > maxy) maxy = vy;
    }
    rl_gx0 = minx;
    rl_gy0 = miny;
    rl_gw = (maxx - minx) / RL_CELL + 1;
    rl_gh = (maxy - miny) / RL_CELL + 1;
    n = rl_gw * rl_gh;
    rl_gedge = calloc(n, 1);
    rl_gsec = malloc(n * sizeof(short));
    rl_gdoor = malloc((size_t) n * 8 * sizeof(short));
    rl_gdist = malloc(n * sizeof(int));
    rl_doorok = calloc(numsectors > 0 ? numsectors : 1, 1);
    floors = malloc(n * sizeof(fixed_t));
    ceil_saved = malloc((numsectors > 0 ? numsectors : 1) * sizeof(fixed_t));

    // Every door open for the build: its ceiling at the height it opens to.
    for (i = 0; i < numsectors; i++)
    {
        ceil_saved[i] = sectors[i].ceilingheight;
        if (RL_Passage(&sectors[i]) == RL_DOOR)
        {
            fixed_t open = P_FindLowestCeilingSurrounding(&sectors[i]) - 4 * FRACUNIT;
            if (open > sectors[i].ceilingheight)
                sectors[i].ceilingheight = open;
        }
    }
    for (c = 0; c < n; c++)
    {
        fixed_t x = RL_CellX(c), y = RL_CellY(c);
        rl_gsec[c] = RL_Stand(pmo, x, y, &floors[c])
            ? (short) (R_PointInSubsector(x, y)->sector - sectors) : -1;
    }
    for (c = 0; c < n; c++)
    {
        int cx = c % rl_gw, cy = c / rl_gw;
        for (d = 0; d < 8; d++)
            rl_gdoor[c * 8 + d] = -1;
        if (rl_gsec[c] < 0)
            continue;
        for (d = 0; d < 8; d++)
        {
            int nx = cx + rl_dx[d], ny = cy + rl_dy[d], nc = ny * rl_gw + nx, s;
            fixed_t ax = RL_CellX(c), ay = RL_CellY(c), bx, by, prev = floors[c], f;
            boolean ok = true;
            if (nx < 0 || ny < 0 || nx >= rl_gw || ny >= rl_gh || rl_gsec[nc] < 0)
                continue;
            bx = RL_CellX(nc);
            by = RL_CellY(nc);
            for (s = 1; s <= 4 && ok; s++)
            {
                fixed_t sx = (fixed_t) (((int64_t) ax * (4 - s) + (int64_t) bx * s) / 4);
                fixed_t sy = (fixed_t) (((int64_t) ay * (4 - s) + (int64_t) by * s) / 4);
                sector_t *sec = R_PointInSubsector(sx, sy)->sector;
                if (s < 4 && !RL_Stand(pmo, sx, sy, &f))
                    ok = false;
                else
                {
                    if (s == 4)
                        f = floors[nc];
                    if (f - prev > 24 * FRACUNIT)
                        ok = false;
                    prev = f;
                }
                if (RL_Passage(sec) == RL_DOOR)
                    rl_gdoor[c * 8 + d] = (short) (sec - sectors);
            }
            if (ok)
                rl_gedge[c] |= 1 << d;
        }
    }
    // Lift and moving-platform cells.
    rl_glift = calloc(n, 1);
    for (c = 0; c < n; c++)
        if (rl_gsec[c] >= 0 && RL_Passage(&sectors[rl_gsec[c]]) == RL_LIFT)
            rl_glift[c] = 1;
    // Ledge margin: 2 beside a standable neighbour more than 24 units lower, 1 beside a 2.
    rl_gpen = calloc(n, 1);
    for (c = 0; c < n; c++)
    {
        int cx = c % rl_gw, cy = c / rl_gw;
        if (rl_gsec[c] < 0)
            continue;
        for (d = 0; d < 8; d++)
        {
            int nx = cx + rl_dx[d], ny = cy + rl_dy[d], nc = ny * rl_gw + nx;
            if (nx >= 0 && ny >= 0 && nx < rl_gw && ny < rl_gh && rl_gsec[nc] >= 0
                && floors[c] - floors[nc] > 24 * FRACUNIT)
            {
                rl_gpen[c] = 2;
                break;
            }
        }
    }
    for (c = 0; c < n; c++)
    {
        int cx = c % rl_gw, cy = c / rl_gw;
        if (rl_gsec[c] < 0 || rl_gpen[c])
            continue;
        for (d = 0; d < 8; d++)
        {
            int nx = cx + rl_dx[d], ny = cy + rl_dy[d], nc = ny * rl_gw + nx;
            if (nx >= 0 && ny >= 0 && nx < rl_gw && ny < rl_gh && rl_gpen[nc] == 2)
            {
                rl_gpen[c] = 1;
                break;
            }
        }
    }
    for (i = 0; i < numsectors; i++)
        sectors[i].ceilingheight = ceil_saved[i];
    free(floors);
    free(ceil_saved);
    {
        int nl = 0, nr = 0;
        for (c = 0; c < n; c++)
        {
            nl += rl_glift[c];
            nr += rl_gpen[c] == 2;
        }
        printf("[RL] path graph: %dx%d cells, %d lift, %d rim, %d ms\n", rl_gw, rl_gh, nl, nr, I_GetTimeMS() - t0);
    }
}

// What the field depends on: visited sectors, keys, and which doors are
// open now.
static unsigned RL_PathSignature(void)
{
    player_t *p = &players[consoleplayer];
    unsigned sig = (unsigned) T_VisitedCount() * 2654435761u;
    int i;
    for (i = 0; i < NUMCARDS; i++)
        sig = sig * 31 + (p->cards[i] ? 1 : 0);
    for (i = 0; i < numsectors; i++)
        if (RL_Passage(&sectors[i]) == RL_DOOR
            && sectors[i].ceilingheight - sectors[i].floorheight >= 56 * FRACUNIT)
            sig = sig * 31 + (unsigned) i + 1;
    return sig;
}

// Doors the player can pass: open now, or a manual door it can open (in
// RL_PathField until 2026-12-19; WAYPOINTS ROUTE EXIT tries keys with it).
static void RL_DoorsOk(void)
{
    int i;
    for (i = 0; i < numsectors; i++)
        rl_doorok[i] = sectors[i].ceilingheight - sectors[i].floorheight >= 56 * FRACUNIT;
    for (i = 0; i < numlines; i++)
        if (RL_PassageSpecial(lines[i].special) == 1 && lines[i].backsector != NULL
            && RL_HasKeyFor(lines[i].special))
            rl_doorok[lines[i].backsector - sectors] = 1;
}

// The field: Dijkstra from the targets, over the edges into each cell
// (a binary heap of cells keyed by distance).
static void RL_PathField(void)
{
    int n = rl_gw * rl_gh, c, d, hn = 0;
    int *heap = malloc((size_t) n * 8 * sizeof(int) + sizeof(int));
    int *hkey = malloc((size_t) n * 8 * sizeof(int) + sizeof(int));

    RL_DoorsOk();

#define RL_HPUSH(cell, key) do { \
        int at_ = hn++; \
        while (at_ > 0 && hkey[(at_ - 1) / 2] > (key)) { \
            heap[at_] = heap[(at_ - 1) / 2]; hkey[at_] = hkey[(at_ - 1) / 2]; at_ = (at_ - 1) / 2; } \
        heap[at_] = (cell); hkey[at_] = (key); } while (0)

    for (c = 0; c < n; c++)
    {
        int sec = rl_gsec[c];
        rl_gdist[c] = -1;
        // if (sec >= 0 && !T_SectorVisited(sec) && RL_Passage(&sectors[sec]) != RL_DOOR)   (damaging rooms too until 2026-12-04)
        if (sec >= 0 && !T_SectorVisited(sec) && RL_Passage(&sectors[sec]) != RL_DOOR
            && !RL_HurtFloor(&sectors[sec]))
        {
            rl_gdist[c] = 0;
            RL_HPUSH(c, 0);
        }
    }
    while (hn > 0)
    {
        int cur = heap[0], key = hkey[0], lastc, lastk, at = 0;
        // Pop.
        hn--;
        lastc = heap[hn];
        lastk = hkey[hn];
        while (2 * at + 1 < hn)
        {
            int ch = 2 * at + 1;
            if (ch + 1 < hn && hkey[ch + 1] < hkey[ch])
                ch++;
            if (hkey[ch] >= lastk)
                break;
            heap[at] = heap[ch];
            hkey[at] = hkey[ch];
            at = ch;
        }
        heap[at] = lastc;
        hkey[at] = lastk;
        if (key > rl_gdist[cur])
            continue;                       // a stale entry
        // Cells with an edge into cur: neighbour p = cur + off[d], edge (d+4)&7.
        for (d = 0; d < 8; d++)
        {
            int px = cur % rl_gw + rl_dx[d], py = cur / rl_gw + rl_dy[d], pc, e, door, nd;
            if (px < 0 || py < 0 || px >= rl_gw || py >= rl_gh)
                continue;
            pc = py * rl_gw + px;
            e = (d + 4) & 7;
            if (!(rl_gedge[pc] & (1 << e)))
                continue;
            door = rl_gdoor[pc * 8 + e];
            if (door >= 0 && !rl_doorok[door])
                continue;
            // nd = key + rl_cost[e];   (no ledge margin before 2026-11-29)
            nd = key + RL_StepCost(pc, e);
            if (rl_gdist[pc] < 0 || nd < rl_gdist[pc])
            {
                rl_gdist[pc] = nd;
                if (hn < n * 8)
                    RL_HPUSH(pc, nd);
            }
        }
    }
#undef RL_HPUSH
    free(heap);
    free(hkey);
}

// The player can walk straight from where it stands to (x, y): standable
// at the quarter points and the end, never climbing more than 24 units
// between them (the graph's edge rule, from the real position).
static boolean RL_Reach(mobj_t *mo, fixed_t x, fixed_t y)
{
    fixed_t prev = mo->floorz, f;
    int s;
    for (s = 1; s <= 4; s++)
    {
        fixed_t sx = (fixed_t) (((int64_t) mo->x * (4 - s) + (int64_t) x * s) / 4);
        fixed_t sy = (fixed_t) (((int64_t) mo->y * (4 - s) + (int64_t) y * s) / 4);
        if (!RL_Stand(mo, sx, sy, &f) || f - prev > 24 * FRACUNIT)
            return false;
        prev = f;
    }
    return true;
}

// path_dist (map units; -1 when no unvisited room is reachable) and
// path_rel (degrees off the facing, positive left, to the point
// RL_PATH_AIM cells ahead along the path; *rel_ok false when the player
// is already in a target cell or there is no path).
static int rl_ahead_x, rl_ahead_y;     // path_ahead, map units
static boolean rl_ahead_ok;

// The path field current (rebuilt when the visited set, keys or doors
// changed), and the player's start cell on it: of the cells around the
// player with a path, the one with the least distance plus the way to its
// centre -- a way the player can walk straight (RL_Reach): a cell across a
// wall is near but no start. -1 when there is none; *best its distance.
static int RL_PathStart(mobj_t *mo, double *best_out)
{
    int px = (mo->x >> FRACBITS) - rl_gx0, py = (mo->y >> FRACBITS) - rl_gy0;
    int gx = px >= 0 ? px / RL_CELL : -1, gy = py >= 0 ? py / RL_CELL : -1;
    int start = -1, k;
    double best = -1;

    if (rl_graph_dirty || rl_graph_for != sectors)
        RL_BuildGraph(mo);
    if (rl_gdist == NULL)
        return -1;
    if (!rl_path_have || RL_PathSignature() != rl_path_sig)
    {
        rl_path_sig = RL_PathSignature();
        rl_path_have = true;
        RL_PathField();
    }
    for (k = 0; k < 9; k++)
    {
        int cx = gx + k % 3 - 1, cy = gy + k / 3 - 1, c;
        double ex, ey, v;
        if (cx < 0 || cy < 0 || cx >= rl_gw || cy >= rl_gh)
            continue;
        c = cy * rl_gw + cx;
        if (rl_gdist[c] < 0)
            continue;
        ex = (RL_CellX(c) - mo->x) / (double) FRACUNIT;
        ey = (RL_CellY(c) - mo->y) / (double) FRACUNIT;
        v = rl_gdist[c] + sqrt(ex * ex + ey * ey);
        if (best >= 0 && v >= best)
            continue;
        if (!RL_Reach(mo, RL_CellX(c), RL_CellY(c)))
            continue;
        if (best < 0 || v < best)
        {
            best = v;
            start = c;
        }
    }
    *best_out = best;
    return start;
}

// The next cell down the path field from cur, -1 at a target or a dead end;
// *door_out (when given) the door sector the step crosses (rl_gdoor), else -1.
static int RL_PathNext2(int cur, int *door_out)
{
    int next = -1, nv = rl_gdist[cur], d, nd = -1;
    if (door_out)
        *door_out = -1;
    if (nv <= 0)
        return -1;
    for (d = 0; d < 8; d++)
    {
        int nx = cur % rl_gw + rl_dx[d], ny = cur / rl_gw + rl_dy[d], nc, door;
        if (!(rl_gedge[cur] & (1 << d)))
            continue;
        nc = ny * rl_gw + nx;
        door = rl_gdoor[cur * 8 + d];
        if (rl_gdist[nc] < 0 || (door >= 0 && !rl_doorok[door]))
            continue;
        if (rl_gdist[nc] + RL_StepCost(cur, d) <= nv && (next < 0 || rl_gdist[nc] < rl_gdist[next]))
        {
            next = nc;
            nd = door;
        }
    }
    if (door_out)
        *door_out = nd;
    return next;
}

static int RL_PathNext(int cur)
{
    return RL_PathNext2(cur, NULL);
}

// WAYPOINT FRONTIER (2026-11-25, the mixed rollouts' waypoints): down the
// walking path to the nearest unvisited room (the path field), the cell one
// past the far side of the first door on it (a door sector, RL_Passage) --
// *door that sector -- or, with no door on the way, the room's first cell
// (*door -1), moved up to RL_FRONTIER_IN cells further into the room the
// way the path came in (standable cells of the same sector), so standing on
// it is being in the room. False when there is no path.
// With neither within RL_FRONTIER_MAX cells (12, about 384 units) down the
// path: that cell, *far set -- a waypoint on the way, not the room.
#define RL_FRONTIER_IN 2
#define RL_FRONTIER_MAX 12
boolean RL_FrontierPoint(int *x, int *y, int *door, boolean *far)
{
    mobj_t *mo = players[consoleplayer].mo;
    double best;
    int cur, steps, in_door = -1, prev = -1;

    *door = -1;
    *far = false;
    if (mo == NULL || gamestate != GS_LEVEL)
        return false;
    cur = RL_PathStart(mo, &best);
    if (cur < 0)
        return false;
    for (steps = 0; steps < 4096; steps++)
    {
        int sec = rl_gsec[cur], next, crossed;
        // A door: a cell in its sector, or (door sectors are often thinner than a
        // cell) a step across one (rl_gdoor).
        if (in_door < 0 && sec >= 0 && RL_Passage(&sectors[sec]) == RL_DOOR)
            in_door = sec;
        else if (in_door >= 0 && sec != in_door)
        {
            // Past the door: one more cell on, when the path goes on.
            next = RL_PathNext(cur);
            if (next >= 0 && rl_gsec[next] != in_door)
                cur = next;
            *door = in_door;
            break;
        }
        if (in_door < 0 && steps >= RL_FRONTIER_MAX)
        {
            *far = true;     // no door or room this near: a waypoint on the way
            break;
        }
        next = RL_PathNext2(cur, &crossed);
        if (next >= 0 && crossed >= 0 && in_door < 0 && rl_gsec[next] != crossed)
        {
            // Stepped clean across a thin door: past it already; one more cell on.
            int after = RL_PathNext(next);
            cur = (after >= 0 && rl_gsec[after] != crossed) ? after : next;
            *door = crossed;
            break;
        }
        if (next < 0)
        {
            // The target room's first cell (or a dead end): on into the room.
            if (rl_gdist[cur] == 0 && prev >= 0)
            {
                int dx = cur % rl_gw - prev % rl_gw, dy = cur / rl_gw - prev / rl_gw, k;
                for (k = 0; k < RL_FRONTIER_IN; k++)
                {
                    int nx = cur % rl_gw + dx, ny = cur / rl_gw + dy, nc, e;
                    if (nx < 0 || ny < 0 || nx >= rl_gw || ny >= rl_gh)
                        break;
                    nc = ny * rl_gw + nx;
                    // A step the player can take (2026-11-25: a cell past the room's
                    // wall reads as its sector -- off the map -- by the sector alone).
                    for (e = 0; e < 8 && (rl_dx[e] != dx || rl_dy[e] != dy); e++)
                        ;
                    if (e == 8 || !(rl_gedge[cur] & (1 << e)) || rl_gsec[nc] != rl_gsec[cur])
                        break;
                    cur = nc;
                }
            }
            break;
        }
        prev = cur;
        cur = next;
    }
    *x = RL_CellX(cur) >> FRACBITS;
    *y = RL_CellY(cur) >> FRACBITS;
    return true;
}

// RL_REACH_STEP: the straight-walk sample spacing (RL_Reach's quarter points
// miss a pillar or a wall corner on a long segment).
#define RL_REACH_STEP 16

// The player could walk straight from (x0, y0), floor z0, to (x1, y1)
// (2026-11-29, corner waypoints): standable every RL_REACH_STEP units, never
// climbing more than 24 between samples; and, the ledge margin, never
// dropping more than 24 and never crossing a cell beside a drop (rl_gpen 2)
// or on a lift (rl_glift) or damaging floor (2026-12-04) that the path itself
// (chain[0 .. len-1]) avoids, so a waypoint never pulls the player along a
// rim, over a platform or across nukage the path kept off.
static boolean RL_ReachSafe(mobj_t *mo, fixed_t x0, fixed_t y0, fixed_t z0,
                            fixed_t x1, fixed_t y1, const int *chain, int len)
{
    double dx = (x1 - x0) / (double) FRACUNIT, dy = (y1 - y0) / (double) FRACUNIT;
    int n = (int) (sqrt(dx * dx + dy * dy) / RL_REACH_STEP) + 1, s, k;
    fixed_t prev = z0, f;
    for (s = 1; s <= n; s++)
    {
        fixed_t sx = x0 + (fixed_t) ((int64_t) (x1 - x0) * s / n);
        fixed_t sy = y0 + (fixed_t) ((int64_t) (y1 - y0) * s / n);
        int gx = ((sx >> FRACBITS) - rl_gx0) / RL_CELL, gy = ((sy >> FRACBITS) - rl_gy0) / RL_CELL, c;
        if (!RL_Stand(mo, sx, sy, &f) || f - prev > 24 * FRACUNIT || prev - f > 24 * FRACUNIT)
            return false;
        prev = f;
        if (rl_gpen == NULL || gx < 0 || gy < 0 || gx >= rl_gw || gy >= rl_gh)
            continue;
        c = gy * rl_gw + gx;
        // if (rl_gpen[c] < 2 && !(rl_glift != NULL && rl_glift[c]))   (until 2026-12-04)
        if (rl_gpen[c] < 2 && !(rl_glift != NULL && rl_glift[c])
            && !(rl_gsec[c] >= 0 && RL_HurtFloor(&sectors[rl_gsec[c]])))
            continue;               // a rim, lift or damaging cell only where the path goes
        for (k = 0; k < len && chain[k] != c; k++)
            ;
        if (k == len)
            return false;
    }
    return true;
}

// The farthest index of chain[from+1 .. len-1] reachable in a straight line
// (RL_ReachSafe) from (x0, y0, z0) and within max_dist map units of (cx, cy)
// (0: no cap); `from` when none is.
static int RL_CornerFar(mobj_t *mo, const int *chain, int len, int from,
                        fixed_t x0, fixed_t y0, fixed_t z0, int max_dist, fixed_t cx, fixed_t cy)
{
    int far = from, i;
    for (i = from + 1; i < len; i++)
    {
        // The cap from (cx, cy): the player for a corner, the last point for a route.
        double ex = (RL_CellX(chain[i]) - cx) / (double) FRACUNIT;
        double ey = (RL_CellY(chain[i]) - cy) / (double) FRACUNIT;
        if (max_dist > 0 && sqrt(ex * ex + ey * ey) > max_dist)
            break;
        if (!RL_ReachSafe(mo, x0, y0, z0, RL_CellX(chain[i]), RL_CellY(chain[i]), chain, len))
            break;
        far = i;
    }
    return far;
}

// WAYPOINT CORNER [max] (2026-11-29, eval's waypoints: as fool-proof as
// possible): on the walking path to the nearest unvisited room (the path
// field), the farthest cell the player can walk to in a straight line
// (RL_ReachFrom) -- the next point where the path turns -- at most max_dist
// map units away (0: no cap), so a long straight stretch is split. A corner
// within RL_CORNER_NEAR of the player is one it is already at: the next one
// on from it. When a closed door blocks every straight walk, the first cell
// past the door (*door its sector; -1 otherwise). False when there is no path.
#define RL_CORNER_NEAR 64
#define RL_CORNER_CHAIN 512
#define RL_CORNER_TOUCH 48          // a waypoint nearer is touched (cleared) where the player stands
#define RL_CORNER_BFS 4

// RL_CornerPoint's last resort for a target room whose waypoint would sit
// within touch of the player: from the room's first cell `room`, a
// breadth-first walk of up to RL_CORNER_BFS grid steps; the cell of the
// room's sector farthest from the player, else (none RL_CORNER_TOUCH away)
// the farthest cell on the room's side of the player (positive dot product
// with the way to the room). `fallback` when nothing is farther.
static int RL_CornerSpread(mobj_t *mo, int room, int fallback)
{
    static int queue[(2 * RL_CORNER_BFS + 1) * (2 * RL_CORNER_BFS + 1)];
    static byte depth[(2 * RL_CORNER_BFS + 1) * (2 * RL_CORNER_BFS + 1)];
    int head = 0, tail = 0, k, sec = rl_gsec[room];
    int best_in = -1, best_any = -1;
    double d_in = 0, d_any = 0;
    double rx = (RL_CellX(room) - mo->x) / (double) FRACUNIT, ry = (RL_CellY(room) - mo->y) / (double) FRACUNIT;
    int ox = room % rl_gw - RL_CORNER_BFS, oy = room / rl_gw - RL_CORNER_BFS, side = 2 * RL_CORNER_BFS + 1;

    memset(depth, 0xff, sizeof depth);
    queue[tail++] = room;
    depth[RL_CORNER_BFS * side + RL_CORNER_BFS] = 0;
    while (head < tail)
    {
        int c = queue[head++], cx = c % rl_gw, cy = c / rl_gw, dd = depth[(cy - oy) * side + (cx - ox)];
        double ex = (RL_CellX(c) - mo->x) / (double) FRACUNIT, ey = (RL_CellY(c) - mo->y) / (double) FRACUNIT;
        double dist = sqrt(ex * ex + ey * ey);
        if (rl_gsec[c] == sec && dist > d_in)
        {
            d_in = dist;
            best_in = c;
        }
        if (ex * rx + ey * ry > 0 && dist > d_any)
        {
            d_any = dist;
            best_any = c;
        }
        if (dd >= RL_CORNER_BFS)
            continue;
        for (k = 0; k < 8; k++)
        {
            int nx = cx + rl_dx[k], ny = cy + rl_dy[k], slot;
            if (!(rl_gedge[c] & (1 << k)) || nx - ox < 0 || ny - oy < 0 || nx - ox >= side || ny - oy >= side)
                continue;
            slot = (ny - oy) * side + (nx - ox);
            if (depth[slot] != 0xff)
                continue;
            depth[slot] = dd + 1;
            queue[tail++] = ny * rl_gw + nx;
        }
    }
    if (best_in >= 0 && d_in >= RL_CORNER_TOUCH)
        return best_in;
    if (best_any >= 0 && d_any >= RL_CORNER_TOUCH)
        return best_any;
    return best_in >= 0 ? best_in : fallback;
}
// The path's cells from the player to the nearest unvisited room (the path
// field) into chain[], and the door sector each step into them crosses into
// crossed[] (-1 none); the length, 0 when there is no path.
static int RL_CornerChain(mobj_t *mo, int *chain, int *crossed)
{
    double best;
    int start, len = 0, cur;

    start = RL_PathStart(mo, &best);
    if (start < 0)
        return 0;
    cur = start;
    crossed[0] = -1;
    while (len < RL_CORNER_CHAIN)
    {
        int nd, next;
        chain[len++] = cur;
        if (rl_gdist[cur] <= 0 || len == RL_CORNER_CHAIN)
            break;
        next = RL_PathNext2(cur, &nd);
        if (next < 0)
            break;
        crossed[len] = nd;
        cur = next;
    }
    return len;
}

// No straight way on from chain[far]: a closed door ahead (its cell, or a
// step across a thin one) -- the first cell past it, *door its sector; else
// the path's next cell.
static int RL_CornerStep(const int *chain, const int *crossed, int len, int far, int *door)
{
    int i, sec = -1;
    for (i = far + 1; i < len && i <= far + 4 && sec < 0; i++)
    {
        if (crossed[i] >= 0)
            sec = crossed[i];
        else if (rl_gsec[chain[i]] >= 0 && RL_Passage(&sectors[rl_gsec[chain[i]]]) == RL_DOOR)
            sec = rl_gsec[chain[i]];
    }
    if (sec < 0)
        return far + 1;
    for (i = far + 1; i < len - 1 && (rl_gsec[chain[i]] == sec || crossed[i + 1] == sec); i++)
        ;
    *door = sec;
    return i;
}

static int RL_CornerRoom(mobj_t *mo, const int *chain, int len, int pick);

boolean RL_CornerPoint(int max_dist, int *x, int *y, int *door)
{
    mobj_t *mo = players[consoleplayer].mo;
    static int chain[RL_CORNER_CHAIN], crossed[RL_CORNER_CHAIN];
    int len, cur, far, pick;

    *door = -1;
    if (mo == NULL || gamestate != GS_LEVEL)
        return false;
    len = RL_CornerChain(mo, chain, crossed);
    if (len == 0)
        return false;
    far = RL_CornerFar(mo, chain, len, 0, mo->x, mo->y, mo->floorz, max_dist, mo->x, mo->y);
    // At the corner already: the next one on, from it.
    {
        double ex = (RL_CellX(chain[far]) - mo->x) / (double) FRACUNIT;
        double ey = (RL_CellY(chain[far]) - mo->y) / (double) FRACUNIT;
        fixed_t z;
        if (far < len - 1 && sqrt(ex * ex + ey * ey) < RL_CORNER_NEAR
            && RL_Stand(mo, RL_CellX(chain[far]), RL_CellY(chain[far]), &z))
            far = RL_CornerFar(mo, chain, len, far, RL_CellX(chain[far]), RL_CellY(chain[far]),
                               z, max_dist, mo->x, mo->y);
    }
    pick = far;
    if (far < len - 1)
    {
        double ex = (RL_CellX(chain[far]) - mo->x) / (double) FRACUNIT;
        double ey = (RL_CellY(chain[far]) - mo->y) / (double) FRACUNIT;
        if (sqrt(ex * ex + ey * ey) < RL_CORNER_NEAR)
            pick = RL_CornerStep(chain, crossed, len, far, door);   // still no way on in a straight line
    }
    cur = RL_CornerRoom(mo, chain, len, pick);
    *x = RL_CellX(cur) >> FRACBITS;
    *y = RL_CellY(cur) >> FRACBITS;
    return true;
}

// The cell for a waypoint at chain[pick]: the target room's first cell (the
// path's last) on into the room the way the path came in (RL_FrontierPoint's
// rule), so reaching it -- within the env's reach -- is being in the room; at
// its edge the room stayed unvisited and the same point came back. Any other
// cell as it is.
static int RL_CornerRoom(mobj_t *mo, const int *chain, int len, int pick)
{
    int cur = chain[pick];
    if (pick == len - 1 && rl_gdist[cur] == 0)
    {
        int dx, dy, k;
        if (len >= 2)
        {
            dx = cur % rl_gw - chain[len - 2] % rl_gw;
            dy = cur / rl_gw - chain[len - 2] / rl_gw;
        }
        else
        {
            // The player stands in the room's first cell (at the sector's edge, not
            // in it): on in from where it stands, or the waypoint, touched at once,
            // cleared on the tic it was set.
            fixed_t ex = RL_CellX(cur) - mo->x, ey = RL_CellY(cur) - mo->y;
            dx = ex > 0 ? 1 : ex < 0 ? -1 : 0;   // any offset: the room's edge can be units away
            dy = ey > 0 ? 1 : ey < 0 ? -1 : 0;
        }
        for (k = 0; k < RL_FRONTIER_IN; k++)
        {
            int nx = cur % rl_gw + dx, ny = cur / rl_gw + dy, nc, e;
            if (nx < 0 || ny < 0 || nx >= rl_gw || ny >= rl_gh)
                break;
            nc = ny * rl_gw + nx;
            for (e = 0; e < 8 && (rl_dx[e] != dx || rl_dy[e] != dy); e++)
                ;
            if (e == 8 || !(rl_gedge[cur] & (1 << e)) || rl_gsec[nc] != rl_gsec[cur])
                break;
            cur = nc;
        }
        // A sliver of a room (a step, a lit strip) still within touch of the
        // player: on through it the same way, whatever the sector, up to
        // RL_CORNER_NEAR away, so walking there crosses it -- touched where it
        // stood, the waypoint cleared on the tic it was set, the room unentered.
        for (k = 0; k < 4; k++)
        {
            int nx = cur % rl_gw + dx, ny = cur / rl_gw + dy, nc, e;
            double ex = (RL_CellX(cur) - mo->x) / (double) FRACUNIT;
            double ey = (RL_CellY(cur) - mo->y) / (double) FRACUNIT;
            if (sqrt(ex * ex + ey * ey) >= RL_CORNER_NEAR || nx < 0 || ny < 0 || nx >= rl_gw || ny >= rl_gh)
                break;
            nc = ny * rl_gw + nx;
            for (e = 0; e < 8 && (rl_dx[e] != dx || rl_dy[e] != dy); e++)
                ;
            if (e == 8 || !(rl_gedge[cur] & (1 << e)) || rl_gsec[nc] < 0)
                break;
            cur = nc;
        }
        // Still within touch (the way into the room turns, or it is tiny): the
        // farthest cell of the room within RL_CORNER_BFS steps of its first cell,
        // by the grid's edges; with none RL_CORNER_TOUCH away, the farthest cell
        // on the room's side of the player.
        {
            double ex = (RL_CellX(cur) - mo->x) / (double) FRACUNIT;
            double ey = (RL_CellY(cur) - mo->y) / (double) FRACUNIT;
            if (sqrt(ex * ex + ey * ey) < RL_CORNER_TOUCH)
                cur = RL_CornerSpread(mo, chain[pick], cur);
        }
    }
    return cur;
}

// ---------------------------------------------------------------------
// Routes (2026-11-29, eval's stand-in for the VLM): a series of waypoints
// along the way, only the current one drawn (d_waypoint.c). It is reached by
// touch only (2026-12-08); the next is drawn at once, a route event each time. Every
// RL_ROUTE_CHECK tics, and after any drop of more than 24 units, a forward
// walk of the path grid from the player (RL_RouteFlow) checks the current one
// is still reachable; when it is not (a fall off a ledge), the nearest one
// reachable by walking distance takes over, an earlier one too -- back to the
// start if that is the way up. None reachable: the route is dropped ("lost").
// WAYPOINTS ROUTE [max] builds one: RL_CornerPoint's corners one after another
// along the whole path to the nearest unvisited room, each at most max from
// the last; WAYPOINTS x y x y ... sets one (production, the VLM's).
// ---------------------------------------------------------------------
#define RL_ROUTE_MAX 128            // 64 until 2026-11-30 (swing points)
#define RL_ROUTE_REACH 48           // spaces swing points (the reach radius until 2026-12-08)
#define RL_ROUTE_CHECK 35
#define RL_ROUTE_NEXT_MIN 96        // the green next point at least this far from the current
static int rl_route_x[RL_ROUTE_MAX], rl_route_y[RL_ROUTE_MAX], rl_route_cell[RL_ROUTE_MAX];
static int rl_route_n, rl_route_i;
static byte rl_route_swing[RL_ROUTE_MAX];   // a point RL_RouteSwing added to keep the next in view
static int rl_route_target = -1;    // WAYPOINTS ROUTE's room (sector): visited, the route is done
static int rl_route_check;          // gametic of the next reachability check
static int rl_route_max = 384;      // WAYPOINTS ROUTE's max, for a retarget
static fixed_t rl_route_z;          // the player's z at the last check
static int *rl_gfwd;                // RL_RouteFlow's distances from the player, -1 unreachable
static int rl_gfwd_n;
// WAYPOINT TO (2026-12-08): the asked point, rebuilt toward when the route is
// lost; the tail, an unreachable asked point set as a plain waypoint once the
// route to the nearest reachable spot is done (a trial keeps pressing at it).
static boolean rl_route_goal_on, rl_route_tail_on, rl_route_noroom;
static int rl_route_goal_x, rl_route_goal_y, rl_route_tail_x, rl_route_tail_y;
// WAYPOINTS ROUTE EXIT (2026-12-19): the route is its (to the exit or a key), and
// the key colours held when it was built -- one picked up ends it, to plan again.
static boolean rl_route_exit;       // the route is WAYPOINTS ROUTE EXIT's
static int rl_route_cards;          // the key colours held when it was built

static int RL_KeyColours(void)
{
    player_t *p = &players[consoleplayer];
    return ((p->cards[it_bluecard] || p->cards[it_blueskull]) ? 1 : 0)
           | ((p->cards[it_yellowcard] || p->cards[it_yellowskull]) ? 2 : 0)
           | ((p->cards[it_redcard] || p->cards[it_redskull]) ? 4 : 0);
}


// A route event; "set" lists every point too, [x, y, swing] (2026-11-30).
static void RL_RouteEvent(const char *why)
{
    char pts[RL_ROUTE_MAX * 20 + 16];
    int len = 0, k;
    pts[0] = '\0';
    if (!strcmp(why, "set"))
    {
        len = snprintf(pts, sizeof pts, ",\"points\":[");
        for (k = 0; k < rl_route_n && len < (int) sizeof pts - 24; k++)
            len += snprintf(pts + len, sizeof pts - len, "%s[%d,%d,%d]", k ? "," : "",
                            rl_route_x[k], rl_route_y[k], rl_route_swing[k]);
        snprintf(pts + len, sizeof pts - len, "]");
    }
    RL_Emit("{\"event\":\"route\",\"why\":\"%s\",\"i\":%d,\"n\":%d,\"swing\":%d%s,\"gametic\":%d}",
            why, rl_route_i, rl_route_n,
            rl_route_i < rl_route_n ? rl_route_swing[rl_route_i] : 0, pts, gametic);
}

// CONSULT_ON_ARRIVE x y <side> (2026-12-30, the user's): the arrival at a
// destination given as the side of a known point, checked at arming and every
// tic (T_Ticker): the player at least RL_ARRIVE_DEPTH units past the point along
// the side, within RL_ARRIVE_CONE degrees of it. It fires once -- an [ARRIVE]
// line and an "arrived" event, drive.py's call -- and disarms. Plain geometry,
// no map data; a level load clears it.
#define RL_ARRIVE_DEPTH 96
#define RL_ARRIVE_CONE 45
static const struct { const char *name; int deg; } rl_arrive_sides[] = {
    {"EAST", 0}, {"NORTHEAST", 45}, {"NORTH", 90}, {"NORTHWEST", 135},
    {"WEST", 180}, {"SOUTHWEST", 225}, {"SOUTH", 270}, {"SOUTHEAST", 315},
};
static boolean rl_arrive_on = false;
static int rl_arrive_x, rl_arrive_y, rl_arrive_side;

void RL_ArriveTick(void)
{
    const player_t *p = &players[consoleplayer];
    double a, dx, dy, along, across;
    if (!rl_arrive_on || p->mo == NULL || p->playerstate != PST_LIVE)
        return;
    a = rl_arrive_sides[rl_arrive_side].deg * M_PI / 180.0;
    dx = (double) (p->mo->x >> FRACBITS) - rl_arrive_x;
    dy = (double) (p->mo->y >> FRACBITS) - rl_arrive_y;
    along = dx * cos(a) + dy * sin(a);
    across = -dx * sin(a) + dy * cos(a);
    if (along < RL_ARRIVE_DEPTH || fabs(across) > along * tan(RL_ARRIVE_CONE * M_PI / 180.0))
        return;
    rl_arrive_on = false;
    printf("[ARRIVE] arrived at (%d,%d): %s of (%d,%d)\n", (int) (p->mo->x >> FRACBITS),
           (int) (p->mo->y >> FRACBITS), rl_arrive_sides[rl_arrive_side].name, rl_arrive_x, rl_arrive_y);
    fflush(stdout);
    if (rlenv)
        RL_Emit("{\"event\":\"arrived\",\"x\":%d,\"y\":%d,\"at\":[%d,%d],\"side\":\"%s\",\"gametic\":%d}",
                (int) (p->mo->x >> FRACBITS), (int) (p->mo->y >> FRACBITS), rl_arrive_x, rl_arrive_y,
                rl_arrive_sides[rl_arrive_side].name, gametic);
}

boolean RL_ArriveSet(int x, int y, const char *side)
{
    int i;
    for (i = 0; i < (int) arrlen(rl_arrive_sides); i++)
        if (!strcasecmp(side, rl_arrive_sides[i].name))
            break;
    if (i == (int) arrlen(rl_arrive_sides))
        return false;
    rl_arrive_on = true;
    rl_arrive_x = x;
    rl_arrive_y = y;
    rl_arrive_side = i;
    printf("[ARRIVE] armed: %s of (%d,%d)\n", rl_arrive_sides[i].name, x, y);
    fflush(stdout);
    RL_ArriveTick();                 // already there: it fires at once
    return true;
}

void RL_ArriveClear(void)
{
    rl_arrive_on = false;
}

// CONSULT_ON_SWITCH_SEEN (2026-12-30, the user's): armed, the next switch face
// seen (AM_SwitchSeen's first sighting, any switch) fires once -- a "switch_seen"
// event with the player's stand, drive.py's call -- and disarms. The sighting
// comes from the renderer; the event goes out from the next tic (T_Ticker).
// A level load clears it.
static boolean rl_switch_on = false, rl_switch_hit = false;
static int rl_switch_x, rl_switch_y;

void RL_SwitchSeen(int x, int y)
{
    if (!rl_switch_on || rl_switch_hit)
        return;
    rl_switch_hit = true;
    rl_switch_x = x;
    rl_switch_y = y;
}

void RL_SwitchTick(void)
{
    if (!rl_switch_hit)
        return;
    rl_switch_on = rl_switch_hit = false;
    printf("[SWITCH] call: player at (%d, %d)\n", rl_switch_x, rl_switch_y);
    fflush(stdout);
    T_GotoSighted("switch");         // the call comes where the player saw it (2026-12-30)
    if (rlenv)
        RL_Emit("{\"event\":\"switch_seen\",\"x\":%d,\"y\":%d,\"gametic\":%d}",
                rl_switch_x, rl_switch_y, gametic);
}

void RL_SwitchArm(boolean on)
{
    rl_switch_on = on;
    rl_switch_hit = false;
}

// The key_seen call (2026-12-30, the user's): always on, no command -- a key is
// always worth a call. A key's first sighting since the level loaded (AM_KeySeen,
// from the renderer) sends a "key_seen" event with the player's stand from the
// next tic, drive.py's call; no log line, no key position or colour.
static boolean rl_key_hit = false;
static int rl_key_x, rl_key_y;

void RL_KeySeen(int x, int y)
{
    if (rl_key_hit)
        return;                      // another key in the same view: the same call
    rl_key_hit = true;
    rl_key_x = x;
    rl_key_y = y;
}

void RL_KeyTick(void)
{
    if (!rl_key_hit)
        return;
    rl_key_hit = false;
    T_GotoSighted("key");            // the call comes where the player saw it (2026-12-30)
    if (rlenv)
        RL_Emit("{\"event\":\"key_seen\",\"x\":%d,\"y\":%d,\"gametic\":%d}", rl_key_x, rl_key_y, gametic);
}

void RL_RouteClear(void)
{
    rl_route_n = rl_route_i = 0;
    rl_route_target = -1;
    rl_route_goal_on = rl_route_tail_on = false;
    rl_route_exit = false;
    D_WaypointClearNext();
}

// The route's [index, count] for the state line; false with none.
boolean RL_RouteGet(int *i, int *n)
{
    if (rl_route_n <= 0)
        return false;
    *i = rl_route_i;
    *n = rl_route_n;
    return true;
}

// The grid cell for (x, y): its own when standable, else the nearest
// standable of the 3x3 around it; -1 none (or no grid).
static int RL_CellAt(int x, int y)
{
    int gx = (x - rl_gx0) / RL_CELL, gy = (y - rl_gy0) / RL_CELL, k, best = -1;
    double bd = 0;
    if (rl_gsec == NULL || x < rl_gx0 || y < rl_gy0)
        return -1;
    for (k = 0; k < 9; k++)
    {
        int cx = gx + k % 3 - 1, cy = gy + k / 3 - 1, c;
        double ex, ey;
        if (cx < 0 || cy < 0 || cx >= rl_gw || cy >= rl_gh)
            continue;
        c = cy * rl_gw + cx;
        if (rl_gsec[c] < 0)
            continue;
        ex = (RL_CellX(c) >> FRACBITS) - x;
        ey = (RL_CellY(c) >> FRACBITS) - y;
        if (best < 0 || ex * ex + ey * ey < bd)
        {
            best = c;
            bd = ex * ex + ey * ey;
        }
    }
    return best;
}

static void RL_RouteShow(const char *why)
{
    D_WaypointSet(rl_route_x[rl_route_i], rl_route_y[rl_route_i]);
    // The next point drawn too (2026-11-30), green beside the current's yellow:
    // the first RL_ROUTE_NEXT_MIN or more from the current (else the last), so
    // the two are apart on screen -- route points can be a cell (32) apart.
    // if (rl_route_i + 1 < rl_route_n)
    //     D_WaypointSetNext(rl_route_x[rl_route_i + 1], rl_route_y[rl_route_i + 1]);
    if (rl_route_i + 1 < rl_route_n)
    {
        int j = rl_route_i + 1;
        while (j < rl_route_n - 1)
        {
            double ex = rl_route_x[j] - rl_route_x[rl_route_i], ey = rl_route_y[j] - rl_route_y[rl_route_i];
            if (sqrt(ex * ex + ey * ey) >= RL_ROUTE_NEXT_MIN)
                break;
            j++;
        }
        D_WaypointSetNext(rl_route_x[j], rl_route_y[j]);
    }
    else
        D_WaypointClearNext();
    rl_route_check = gametic + RL_ROUTE_CHECK;
    if (players[consoleplayer].mo != NULL)
        rl_route_z = players[consoleplayer].mo->z;
    RL_RouteEvent(why);
}

// Set a route of n points (map units); the first drawn. The path grid is
// built first, for the points' cells. swing[] marks RL_RouteSwing's points
// (NULL none).
static void RL_RouteSetSwing(const int *xs, const int *ys, const byte *swing, int n)
{
    mobj_t *mo = players[consoleplayer].mo;
    double best;
    int k;
    RL_RouteClear();
    if (mo == NULL || gamestate != GS_LEVEL || n <= 0)
        return;
    RL_PathStart(mo, &best);            // the grid (and the field's doors) current
    if (n > RL_ROUTE_MAX)
        n = RL_ROUTE_MAX;
    for (k = 0; k < n; k++)
    {
        rl_route_x[k] = xs[k];
        rl_route_y[k] = ys[k];
        rl_route_cell[k] = RL_CellAt(xs[k], ys[k]);
        rl_route_swing[k] = swing != NULL ? swing[k] : 0;
    }
    rl_route_n = n;
    rl_route_i = 0;
    RL_RouteShow("set");
}

void RL_RouteSet(const int *xs, const int *ys, int n)
{
    RL_RouteSetSwing(xs, ys, NULL, n);
}

// Swing points (2026-11-30): the player follows a route looking at its
// current point, so it reaches each one facing the way it came; the next
// must then be within RL_ROUTE_TURN degrees of that, or it is off screen (the
// view is 90 degrees wide) and the policy has to guess which way to turn. A
// sharper turn is walked in steps: from the point, a swing point RL_ROUTE_TURN
// degrees on toward the next, RL_SWING_CHORD (else RL_SWING_CHORD2, else
// RL_SWING_MIN) units out, and so on, up to RL_SWING_DEPTH of them, each
// walkable from the last (RL_ReachSafe, so never along a rim or onto a lift the
// path avoids), the next point walkable from the last and RL_SWING_MIN or more
// from it, so none is reached the tic it shows.
#define RL_ROUTE_TURN 30
#define RL_SWING_CHORD 96
#define RL_SWING_CHORD2 64
#define RL_SWING_DEPTH 6
#define RL_SWING_MIN (RL_ROUTE_REACH + 8)   // no point this near the last: reached the tic it shows

static double RL_AngleWrap(double a)
{
    while (a > M_PI)
        a -= 2 * M_PI;
    while (a < -M_PI)
        a += 2 * M_PI;
    return a;
}

// From (x, y), floor z, facing h (radians), toward targets tx/ty[0 .. nt-1]
// (the next point, then path cells short of it along the way there, any of
// them a way back onto the route): swing points into sx/sy from *n on until a
// target is within RL_ROUTE_TURN of the facing, RL_SWING_MIN or more away
// and walkable in a straight line; *hit that target. The swing turns toward
// the first. False (and *n as it was) when no such steps fit.
static boolean RL_RouteSwing(mobj_t *mo, const int *chain, int len, fixed_t x, fixed_t y, fixed_t z,
                             double h, const fixed_t *tx, const fixed_t *ty, int nt, int *hit,
                             int depth, int *sx, int *sy, int *n)
{
    static const int chords[3] = { RL_SWING_CHORD, RL_SWING_CHORD2, RL_SWING_MIN };
    double a = RL_AngleWrap(atan2((double) (ty[0] - y), (double) (tx[0] - x)) - h);
    double turn = RL_ROUTE_TURN * M_PI / 180;
    int k, t;
    for (t = 0; t < nt; t++)
    {
        double ex = (tx[t] - x) / (double) FRACUNIT, ey = (ty[t] - y) / (double) FRACUNIT;
        if (fabs(RL_AngleWrap(atan2(ey, ex) - h)) <= turn && sqrt(ex * ex + ey * ey) >= RL_SWING_MIN
            && RL_ReachSafe(mo, x, y, z, tx[t], ty[t], chain, len))
        {
            *hit = t;
            return true;
        }
    }
    if (depth <= 0 || *n >= RL_ROUTE_MAX - 2)
        return false;
    h += a > 0 ? turn : -turn;
    for (k = 0; k < 3; k++)
    {
        fixed_t px = x + (fixed_t) (cos(h) * chords[k] * FRACUNIT);
        fixed_t py = y + (fixed_t) (sin(h) * chords[k] * FRACUNIT);
        fixed_t pz;
        if (!RL_Stand(mo, px, py, &pz) || !RL_ReachSafe(mo, x, y, z, px, py, chain, len))
            continue;
        sx[*n] = px >> FRACBITS;
        sy[*n] = py >> FRACBITS;
        (*n)++;
        if (RL_RouteSwing(mo, chain, len, px, py, pz, h, tx, ty, nt, hit, depth - 1, sx, sy, n))
            return true;
        (*n)--;
    }
    return false;
}

// The corners xs/ys (n; ci[] each one's index in chain[]) with swing points
// where the route turns more than RL_ROUTE_TURN: from the player's facing to
// the first, and at each corner from the way the route came to the next --
// swinging on from the corner, else from a point 32 to 224 units back along
// the way in (that point in the corner's place: cutting it, for a corner with
// no room past it). A swing ends on the next point, a path cell short of it,
// past a jog, or for the last point another cell of the target room (each a
// point too). A corner none fits stays as it was. The new count; sw[] marks
// swing points. (2026-11-30: next points off screen where the last is reached,
// probe of routes from 256 random spots on 32 maps: 28% as corners alone,
// 5.7% with swings.)
#define RL_SWING_TARGETS 64

// The targets for a swing toward the corner at chain[hi] (cx, cy): the
// corner; then, a jog (the leg to it from the last corner, chain[lo], shorter
// than RL_SWING_JOG), the path cells past it on the leg to the corner after,
// chain[hi2] (-1 none), farthest first, cutting the jog; then the cells before it back to the last
// corner's (chain[lo + 1 ..]), farthest first. tj[] each one's chain index.
// The last point (hi the path's last cell, the target room's first): first
// after it, the room's other cells within RL_SWING_ROOM cells of that one, 2
// cells off first, then 3, 4 and 1 -- the route is done in any of them --
// their tj past the end (the point they replace dropped).
#define RL_SWING_JOG 128
#define RL_SWING_ROOM 4

static int RL_SwingTargets(const int *chain, int len, int lo, int hi, int hi2, fixed_t cx, fixed_t cy,
                           fixed_t *tx, fixed_t *ty, int *tj)
{
    static const int rings[RL_SWING_ROOM] = { 2, 3, 4, 1 };
    int nt = 0, j;
    tx[nt] = cx;
    ty[nt] = cy;
    tj[nt++] = hi;
    if (!rl_route_noroom && hi == len - 1 && rl_gdist[chain[hi]] == 0)   // a WAYPOINT TO route ends on its point
    {
        int r, gx = chain[hi] % rl_gw, gy = chain[hi] / rl_gw, dx, dy;
        for (r = 0; r < RL_SWING_ROOM; r++)
            for (dy = -rings[r]; dy <= rings[r]; dy++)
                for (dx = -rings[r]; dx <= rings[r]; dx++)
                {
                    int x2 = gx + dx, y2 = gy + dy, c;
                    if ((abs(dx) != rings[r] && abs(dy) != rings[r]) || x2 < 0 || y2 < 0
                        || x2 >= rl_gw || y2 >= rl_gh || nt >= RL_SWING_TARGETS / 2)
                        continue;
                    c = y2 * rl_gw + x2;
                    if (rl_gsec[c] != rl_gsec[chain[hi]])
                        continue;
                    tx[nt] = RL_CellX(c);
                    ty[nt] = RL_CellY(c);
                    tj[nt++] = len;
                }
    }
    if (hi2 > hi)
    {
        double ex = (RL_CellX(chain[lo]) - cx) / (double) FRACUNIT, ey = (RL_CellY(chain[lo]) - cy) / (double) FRACUNIT;
        if (sqrt(ex * ex + ey * ey) < RL_SWING_JOG)
            for (j = hi2 - 1; j > hi && nt < RL_SWING_TARGETS / 2; j--)
            {
                tx[nt] = RL_CellX(chain[j]);
                ty[nt] = RL_CellY(chain[j]);
                tj[nt++] = j;
            }
    }
    for (j = hi - 1; j > lo && nt < RL_SWING_TARGETS; j--)
    {
        tx[nt] = RL_CellX(chain[j]);
        ty[nt] = RL_CellY(chain[j]);
        tj[nt++] = j;
    }
    return nt;
}

static int RL_RouteTurns(mobj_t *mo, const int *chain, int len, int *xs, int *ys, const int *ci,
                         int n, byte *sw)
{
    static const int backs[7] = { 0, 32, 48, RL_SWING_CHORD2, RL_SWING_CHORD, 160, 224 };
    int ox[RL_ROUTE_MAX], oy[RL_ROUTE_MAX], m = 0, k, b, nt, hit, m2;
    fixed_t tx[RL_SWING_TARGETS], ty[RL_SWING_TARGETS];
    int tj[RL_SWING_TARGETS];
    fixed_t px = mo->x, py = mo->y, pz = mo->floorz, z;
    double h = mo->angle * (2 * M_PI / 4294967296.0);

    memcpy(ox, xs, n * sizeof(int));
    memcpy(oy, ys, n * sizeof(int));
#define RL_SWING_TAKE(from, to) do { int j_; \
        for (j_ = (from); j_ < (to); j_++) sw[j_] = 1; \
        if (hit > 0 && (to) < RL_ROUTE_MAX) { \
            xs[(to)] = tx[hit] >> FRACBITS; ys[(to)] = ty[hit] >> FRACBITS; sw[(to)] = 1; (to)++; } \
        } while (0)
    // The player's facing to the first point.
    nt = RL_SwingTargets(chain, len, 0, ci[0], -1, ox[0] << FRACBITS, oy[0] << FRACBITS, tx, ty, tj);
    m2 = 0;
    k = 0;
    if (RL_RouteSwing(mo, chain, len, px, py, pz, h, tx, ty, nt, &hit, RL_SWING_DEPTH, xs, ys, &m2) && m2 > 0)
    {
        RL_SWING_TAKE(0, m2);
        m = m2;
        if (tj[hit] > ci[0])
            k = 1;                  // the room's own point, swung to: the first dropped
        px = xs[m - 1] << FRACBITS;
        py = ys[m - 1] << FRACBITS;
        if (RL_Stand(mo, px, py, &z))
            pz = z;
    }
    for (; k < n && m < RL_ROUTE_MAX; k++)
    {
        fixed_t cx = ox[k] << FRACBITS, cy = oy[k] << FRACBITS, cz;
        double ex = (cx - px) / (double) FRACUNIT, ey = (cy - py) / (double) FRACUNIT;
        double leg = sqrt(ex * ex + ey * ey), hin = atan2(ey, ex), a;
        boolean done = false;
        if (k == n - 1 || !RL_Stand(mo, cx, cy, &cz))
            goto keep;
        a = RL_AngleWrap(atan2((double) ((oy[k + 1] << FRACBITS) - cy), (double) ((ox[k + 1] << FRACBITS) - cx)) - hin);
        if (fabs(a) <= RL_ROUTE_TURN * M_PI / 180)
            goto keep;
        nt = RL_SwingTargets(chain, len, ci[k], ci[k + 1], k + 2 < n ? ci[k + 2] : -1,
                             ox[k + 1] << FRACBITS, oy[k + 1] << FRACBITS, tx, ty, tj);
        for (b = 0; b < 7 && !done; b++)
        {
            // From the corner, or backed off along the way in (never within
            // RL_SWING_CHORD2 of the last point, so it is not reached at once).
            fixed_t ax = cx - (fixed_t) (cos(hin) * backs[b] * FRACUNIT);
            fixed_t ay = cy - (fixed_t) (sin(hin) * backs[b] * FRACUNIT), az;
            m2 = m + 1;
            if (m2 >= RL_ROUTE_MAX - 1 || (b > 0 && leg - backs[b] < RL_SWING_MIN))
                break;
            if (!RL_Stand(mo, ax, ay, &az))
                continue;
            xs[m] = ax >> FRACBITS;
            ys[m] = ay >> FRACBITS;
            if (RL_RouteSwing(mo, chain, len, ax, ay, az, hin, tx, ty, nt, &hit, RL_SWING_DEPTH, xs, ys, &m2))
            {
                RL_SWING_TAKE(m + 1, m2);
                sw[m] = b > 0;
                m = m2;
                px = xs[m - 1] << FRACBITS;
                py = ys[m - 1] << FRACBITS;
                pz = RL_Stand(mo, px, py, &z) ? z : az;
                done = true;
                if (tj[hit] > ci[k + 1])
                    k++;            // past the jog (its corner cut), or a room cell for the last
            }
        }
        if (done)
            continue;
keep:
        xs[m] = ox[k];
        ys[m] = oy[k];
        sw[m] = 0;
        m++;
        px = cx;
        py = cy;
        if (RL_Stand(mo, px, py, &z))
            pz = z;
    }
#undef RL_SWING_TAKE
    return m;
}

// WAYPOINTS ROUTE [max]: the corners along the path to the nearest unvisited
// room (RL_CornerPoint's rules: the farthest path cell reachable in a straight
// line from the last point, at most max_dist on; past a closed door blocking
// the way; the target room's cell pushed into the room). The point count, 0
// when there is no path.
int RL_RouteBuild(int max_dist)
{
    mobj_t *mo = players[consoleplayer].mo;
    static int chain[RL_CORNER_CHAIN], crossed[RL_CORNER_CHAIN];
    int xs[RL_ROUTE_MAX], ys[RL_ROUTE_MAX], len, from = 0, n = 0, pick = 0, door;
    byte sw[RL_ROUTE_MAX];
    int ci[RL_ROUTE_MAX];
    fixed_t ox, oy, oz;

    RL_RouteClear();
    rl_route_max = max_dist;
    if (mo == NULL || gamestate != GS_LEVEL)
        return 0;
    len = RL_CornerChain(mo, chain, crossed);
    if (len == 0)
        return 0;
    ox = mo->x;
    oy = mo->y;
    oz = mo->floorz;
    while (from < len - 1 && n < RL_ROUTE_MAX)
    {
        int far = RL_CornerFar(mo, chain, len, from, ox, oy, oz, max_dist, ox, oy);
        fixed_t z;
        door = -1;
        pick = far > from ? far : RL_CornerStep(chain, crossed, len, from, &door);
        xs[n] = RL_CellX(chain[pick]) >> FRACBITS;
        ys[n] = RL_CellY(chain[pick]) >> FRACBITS;
        ci[n] = pick;
        n++;
        ox = RL_CellX(chain[pick]);
        oy = RL_CellY(chain[pick]);
        if (RL_Stand(mo, ox, oy, &z))
            oz = z;
        from = pick;
    }
    if (n == 0 || pick == len - 1)
    {
        // The last point the target room's cell, pushed into the room.
        int c = RL_CornerRoom(mo, chain, len, len - 1);
        if (n == 0)
            n = 1;
        ci[n - 1] = len - 1;
        xs[n - 1] = RL_CellX(c) >> FRACBITS;
        ys[n - 1] = RL_CellY(c) >> FRACBITS;
    }
    n = RL_RouteTurns(mo, chain, len, xs, ys, ci, n, sw);
    RL_RouteSetSwing(xs, ys, sw, n);
    rl_route_target = rl_gsec[chain[len - 1]];   // done when the room is visited, however the player got there
    return rl_route_n;
}

static void RL_RouteFlow(mobj_t *mo);

// WAYPOINT TO <x> <y> (2026-12-08, the farm's: drive.py sends the VLM's
// WAYPOINT x y as this): a route to the point by the walking path, so every leg
// is a straight walk as in training -- up stairs to a ledge rather than under
// it. The path: back from the point's cell over RL_RouteFlow's walking
// distances; the corners as WAYPOINTS ROUTE's (RL_CornerFar, at most
// RL_ROUTE_TO_LEG apart, past closed doors), with swing points; the last point
// the asked one. A point no walk reaches is clamped to the reachable cell
// nearest it by xy distance plus floor height difference (a ledge's own
// reachable part before the floor under it); more than RL_CELL off, the route
// ends there and the asked point is then set as a plain waypoint (the tail: a
// trial waypoint past a wall keeps the policy pressing at the wall). A
// routeto event: the asked point, the route's end, moved (map units off),
// clamped. The point count; 0 when the player has no walk at all.
#define RL_ROUTE_TO_LEG 384
int RL_RouteTo(int tx, int ty)
{
    mobj_t *mo = players[consoleplayer].mo;
    double best = -1;
    int ncell, tc, goal = -1, c, len = 0, k, n = 0, from = 0, pick = 0, door, moved = 0;
    int *rev, *revdoor, *chain, *crossed;
    int xs[RL_ROUTE_MAX], ys[RL_ROUTE_MAX], ci[RL_ROUTE_MAX], fx, fy;
    byte sw[RL_ROUTE_MAX];
    boolean clamped = false;
    fixed_t ox, oy, oz, z, tfloor;

    RL_RouteClear();
    if (mo == NULL || gamestate != GS_LEVEL)
        return 0;
    RL_PathStart(mo, &best);            // the grid and the doors the player can pass, current
    if (rl_gsec == NULL)
        return 0;
    RL_RouteFlow(mo);
    ncell = rl_gw * rl_gh;
    tc = RL_CellAt(tx, ty);
    if (tc >= 0 && rl_gfwd[tc] >= 0)
        goal = tc;
    else
    {
        double bs = -1;
        tfloor = R_PointInSubsector(tx << FRACBITS, ty << FRACBITS)->sector->floorheight;
        for (c = 0; c < ncell; c++)
        {
            double ex, ey, s;
            if (rl_gfwd[c] < 0 || rl_gsec[c] < 0)
                continue;
            ex = (RL_CellX(c) >> FRACBITS) - tx;
            ey = (RL_CellY(c) >> FRACBITS) - ty;
            s = sqrt(ex * ex + ey * ey) + abs(sectors[rl_gsec[c]].floorheight - tfloor) / (double) FRACUNIT;
            if (bs < 0 || s < bs)
            {
                bs = s;
                goal = c;
            }
        }
        if (goal < 0)
            return 0;
        {
            double ex = (RL_CellX(goal) >> FRACBITS) - tx, ey = (RL_CellY(goal) >> FRACBITS) - ty;
            moved = (int) sqrt(ex * ex + ey * ey);
        }
        clamped = moved > RL_CELL;
    }

    // The path, back from the goal: each cell's predecessor the neighbour
    // whose walking distance plus the step's cost is this cell's.
    rev = malloc(ncell * sizeof(int));
    revdoor = malloc(ncell * sizeof(int));
    c = goal;
    while (len < ncell)
    {
        int d, prev = -1, pdoor = -1;
        rev[len] = c;
        revdoor[len] = -1;
        len++;
        for (d = 0; d < 8; d++)
        {
            int px = c % rl_gw - rl_dx[d], py = c / rl_gw - rl_dy[d], p, dr;
            if (px < 0 || py < 0 || px >= rl_gw || py >= rl_gh)
                continue;
            p = py * rl_gw + px;
            if (rl_gfwd[p] < 0 || !(rl_gedge[p] & (1 << d)))
                continue;
            dr = rl_gdoor[p * 8 + d];
            if (dr >= 0 && !rl_doorok[dr])
                continue;
            if (rl_gfwd[p] + RL_StepCost(p, d) == rl_gfwd[c] && (prev < 0 || rl_gfwd[p] < rl_gfwd[prev]))
            {
                prev = p;
                pdoor = dr;
            }
        }
        if (prev < 0)
            break;                          // a start cell: walked to straight from the player
        revdoor[len - 1] = pdoor;
        c = prev;
    }
    chain = malloc(len * sizeof(int));
    crossed = malloc(len * sizeof(int));
    for (k = 0; k < len; k++)
    {
        chain[k] = rev[len - 1 - k];
        crossed[k] = k > 0 ? revdoor[len - k] : -1;   // the door stepped through into chain[k]
    }
    free(rev);
    free(revdoor);

    // The route's end: the asked point when the walk reaches it (and the player
    // can stand there), else the goal cell.
    fx = RL_CellX(goal) >> FRACBITS;
    fy = RL_CellY(goal) >> FRACBITS;
    if (goal == tc && RL_Stand(mo, tx << FRACBITS, ty << FRACBITS, &z))
    {
        fx = tx;
        fy = ty;
    }
    ox = mo->x;
    oy = mo->y;
    oz = mo->floorz;
    while (from < len - 1 && n < RL_ROUTE_MAX)
    {
        int far = RL_CornerFar(mo, chain, len, from, ox, oy, oz, RL_ROUTE_TO_LEG, ox, oy);
        door = -1;
        pick = far > from ? far : RL_CornerStep(chain, crossed, len, from, &door);
        xs[n] = RL_CellX(chain[pick]) >> FRACBITS;
        ys[n] = RL_CellY(chain[pick]) >> FRACBITS;
        ci[n] = pick;
        n++;
        ox = RL_CellX(chain[pick]);
        oy = RL_CellY(chain[pick]);
        if (RL_Stand(mo, ox, oy, &z))
            oz = z;
        from = pick;
    }
    if (n == 0)
        n = 1;
    ci[n - 1] = len - 1;
    xs[n - 1] = fx;
    ys[n - 1] = fy;
    rl_route_noroom = true;
    n = RL_RouteTurns(mo, chain, len, xs, ys, ci, n, sw);
    rl_route_noroom = false;
    free(chain);
    free(crossed);
    RL_RouteSetSwing(xs, ys, sw, n);
    rl_route_goal_on = true;
    rl_route_goal_x = tx;
    rl_route_goal_y = ty;
    if (clamped)
    {
        rl_route_tail_on = true;
        rl_route_tail_x = tx;
        rl_route_tail_y = ty;
    }
    printf("[WAYPOINT] to %d %d: route of %d to %d %d%s (moved %d)\n",
           tx, ty, rl_route_n, fx, fy, clamped ? ", clamped: no walk reaches the point" : "", moved);
    RL_Emit("{\"event\":\"routeto\",\"x\":%d,\"y\":%d,\"to\":[%d,%d],\"moved\":%d,\"clamped\":%d,\"n\":%d,\"gametic\":%d}",
            tx, ty, fx, fy, moved, clamped ? 1 : 0, rl_route_n, gametic);
    return rl_route_n;
}

// WAYPOINTS ROUTE EXIT [max] (2026-12-19, the user's: eval's route to the
// level's end, through the keys on the way): by the walking path (RL_RouteTo)
// to the exit when the player can walk there -- the reachable cell nearest an
// exit line, the nearest such line by walk; secret exits only when the map has
// no other -- else to the nearest key it lacks that lets it walk to the exit,
// else to the nearest one that opens more of the map, else WAYPOINTS ROUTE
// [max] (the nearest unvisited room). A key picked up ends the route, and a
// new one is asked for. A routeexit event: goal exit, key, room, at (standing
// at the exit: a switch to press, no route) or none. The point count.
#define RL_EXIT_NEAR 48             // an exit line's cells: this near it
#define RL_EXIT_AT 40               // the player this near: at the exit
#define RL_IMIN(a, b) ((a) < (b) ? (a) : (b))
#define RL_IMAX(a, b) ((a) > (b) ? (a) : (b))
static boolean RL_IsKey(mobjtype_t type);

// The reachable cell (rl_gfwd) for the nearest exit by walk; *ld_out its line. -1 none.
static int RL_ExitCell(const line_t **ld_out)
{
    int pass, i, best = -1;
    for (pass = 0; pass < 2 && best < 0; pass++)
        for (i = 0; i < numlines; i++)
        {
            const line_t *ld = &lines[i];
            int x0, x1, y0, y1, cx, cy, cell = -1;
            double cd = 0;
            if (pass == 0 ? (ld->special != 11 && ld->special != 52) : (ld->special != 51 && ld->special != 124))
                continue;
            x0 = ((RL_IMIN(ld->v1->x, ld->v2->x) >> FRACBITS) - RL_EXIT_NEAR - rl_gx0) / RL_CELL;
            x1 = ((RL_IMAX(ld->v1->x, ld->v2->x) >> FRACBITS) + RL_EXIT_NEAR - rl_gx0) / RL_CELL;
            y0 = ((RL_IMIN(ld->v1->y, ld->v2->y) >> FRACBITS) - RL_EXIT_NEAR - rl_gy0) / RL_CELL;
            y1 = ((RL_IMAX(ld->v1->y, ld->v2->y) >> FRACBITS) + RL_EXIT_NEAR - rl_gy0) / RL_CELL;
            for (cy = RL_IMAX(y0, 0); cy <= RL_IMIN(y1, rl_gh - 1); cy++)
                for (cx = RL_IMAX(x0, 0); cx <= RL_IMIN(x1, rl_gw - 1); cx++)
                {
                    int c = cy * rl_gw + cx;
                    double sd;
                    if (rl_gfwd[c] < 0)
                        continue;
                    sd = RL_SegDist(RL_CellX(c) / (double) FRACUNIT, RL_CellY(c) / (double) FRACUNIT, ld);
                    if (sd <= RL_EXIT_NEAR && (cell < 0 || sd < cd || (sd == cd && rl_gfwd[c] < rl_gfwd[cell])))
                    {
                        cell = c;
                        cd = sd;
                    }
                }
            if (cell >= 0 && (best < 0 || rl_gfwd[cell] < rl_gfwd[best]))
            {
                best = cell;
                if (ld_out != NULL)
                    *ld_out = ld;
            }
        }
    return best;
}

// The cells the player can walk to (rl_gfwd).
static int RL_FlowCount(void)
{
    int c, k = 0;
    for (c = 0; c < rl_gw * rl_gh; c++)
        k += rl_gfwd[c] >= 0;
    return k;
}

// A key's card slot (keycard or skull key) and colour bit.
static int RL_KeyCard(mobjtype_t type, int *colour)
{
    switch (type)
    {
      case MT_MISC4: *colour = 1; return it_bluecard;
      case MT_MISC9: *colour = 1; return it_blueskull;
      case MT_MISC6: *colour = 2; return it_yellowcard;
      case MT_MISC7: *colour = 2; return it_yellowskull;
      case MT_MISC5: *colour = 4; return it_redcard;
      default:       *colour = 4; return it_redskull;
    }
}

// The walking distance to a key lying at (x, y): the nearest reachable cell
// within RL_CELL of it (*cell_out, when given); -1 none.
static int RL_KeyDist(fixed_t x, fixed_t y, int *cell_out)
{
    int gx = ((x >> FRACBITS) - rl_gx0) / RL_CELL, gy = ((y >> FRACBITS) - rl_gy0) / RL_CELL, k, best = -1;
    for (k = 0; k < 9; k++)
    {
        int cx = gx + k % 3 - 1, cy = gy + k / 3 - 1, c;
        double ex, ey;
        if (cx < 0 || cy < 0 || cx >= rl_gw || cy >= rl_gh)
            continue;
        c = cy * rl_gw + cx;
        ex = (RL_CellX(c) - x) / (double) FRACUNIT;
        ey = (RL_CellY(c) - y) / (double) FRACUNIT;
        if (rl_gfwd[c] >= 0 && sqrt(ex * ex + ey * ey) <= RL_CELL && (best < 0 || rl_gfwd[c] < best))
        {
            best = rl_gfwd[c];
            if (cell_out != NULL)
                *cell_out = c;
        }
    }
    return best;
}

int RL_RouteExit(int max_dist)
{
    mobj_t *mo = players[consoleplayer].mo, *key = NULL;
    player_t *p = &players[consoleplayer];
    const line_t *ld = NULL;
    double best = -1;
    int c, n, held, kbest = -1, kopens = 0, reach0, kcell = -1;
    thinker_t *th;
    const char *goal;

    RL_RouteClear();
    rl_route_max = max_dist;
    if (mo == NULL || gamestate != GS_LEVEL)
        return 0;
    RL_PathStart(mo, &best);            // the grid and the doors the player can pass, current
    if (rl_gsec == NULL)
        return 0;
    RL_RouteFlow(mo);
    held = RL_KeyColours();
    c = RL_ExitCell(&ld);
    if (c >= 0)
    {
        if (RL_SegDist(mo->x / (double) FRACUNIT, mo->y / (double) FRACUNIT, ld) <= RL_EXIT_AT)
        {
            RL_Emit("{\"event\":\"routeexit\",\"goal\":\"at\",\"n\":0,\"gametic\":%d}", gametic);
            return 0;
        }
        n = RL_RouteTo(RL_CellX(c) >> FRACBITS, RL_CellY(c) >> FRACBITS);
        goal = "exit";
    }
    else
    {
        // Each key lying in reach that the player lacks, tried: held, can it walk to the exit (2), or to more of the map (1)?
        reach0 = RL_FlowCount();
        for (th = thinkercap.next; th != &thinkercap; th = th->next)
        {
            mobj_t *k;
            int slot, colour, dist, opens, cell = -1;
            boolean had;
            if (th->function.acp1 != (actionf_p1) P_MobjThinker)
                continue;
            k = (mobj_t *) th;
            if (!RL_IsKey(k->type))
                continue;
            slot = RL_KeyCard(k->type, &colour);
            if ((held & colour) || (dist = RL_KeyDist(k->x, k->y, &cell)) < 0)
                continue;
            had = p->cards[slot];
            p->cards[slot] = true;
            RL_DoorsOk();
            RL_RouteFlow(mo);
            opens = RL_ExitCell(NULL) >= 0 ? 2 : RL_FlowCount() > reach0 ? 1 : 0;
            p->cards[slot] = had;
            RL_DoorsOk();
            RL_RouteFlow(mo);
            if (opens > 0 && (opens > kopens || (opens == kopens && dist < kbest)))
            {
                key = k;
                kcell = cell;
                kbest = dist;
                kopens = opens;
            }
        }
        if (key != NULL)
        {
            n = RL_RouteTo(RL_CellX(kcell) >> FRACBITS, RL_CellY(kcell) >> FRACBITS);   // the reachable cell beside it
            goal = "key";
        }
        else
        {
            n = RL_RouteBuild(max_dist);
            goal = "room";
        }
    }
    if (n > 0 && strcmp(goal, "room") != 0)
    {
        rl_route_exit = true;
        rl_route_cards = held;
    }
    printf("[WAYPOINTS] route exit: %s, %d points\n", n > 0 ? goal : "none", n);
    RL_Emit("{\"event\":\"routeexit\",\"goal\":\"%s\",\"n\":%d,\"gametic\":%d}", n > 0 ? goal : "none", n, gametic);
    return n;
}

// WAYPOINT NEIGHBOR (2026-12-17, the user's: a key that routes the policy to the
// next sector over, the farm with CONSULT=0): a route (RL_RouteTo) to a sector
// that shares a line with the player's, through door sectors and trims too thin
// for a cell; one the player can walk to. Unvisited ones first, then by walking
// distance; called again in the same sector, the next of them in that order.
// The point: the sector's walkable cell nearest its middle. Returns the sector, -1 none.
int RL_RouteNeighbor(int *n_out)
{
    static int last_from = -1, turn = 0;
    static sector_t *last_for;
    mobj_t *mo = players[consoleplayer].mo;
    double best = -1;
    int ncell, c, from, head = 0, tail = 0, ncand = 0, i, j, pick, *mind, *mcell, *queue, *cand;
    double *mdist;
    byte *seen, *anycell;

    if (n_out != NULL)
        *n_out = 0;
    if (mo == NULL || gamestate != GS_LEVEL || numsectors <= 0)
        return -1;
    RL_PathStart(mo, &best);
    if (rl_gsec == NULL)
        return -1;
    RL_RouteFlow(mo);
    ncell = rl_gw * rl_gh;
    from = mo->subsector->sector - sectors;
    mind = malloc(numsectors * sizeof(int));
    mcell = malloc(numsectors * sizeof(int));
    mdist = malloc(numsectors * sizeof(double));
    queue = malloc(numsectors * sizeof(int));
    cand = malloc(numsectors * sizeof(int));
    seen = calloc(numsectors, 1);
    anycell = calloc(numsectors, 1);
    for (i = 0; i < numsectors; i++)
    {
        mind[i] = mcell[i] = -1;
        mdist[i] = -1;
    }
    for (c = 0; c < ncell; c++)
    {
        int s = rl_gsec[c];
        double ex, ey, dd;
        if (s < 0)
            continue;
        anycell[s] = 1;
        if (rl_gfwd[c] < 0)
            continue;
        if (mind[s] < 0 || rl_gfwd[c] < mind[s])
            mind[s] = rl_gfwd[c];
        ex = (double) (RL_CellX(c) - sectors[s].soundorg.x) / FRACUNIT;
        ey = (double) (RL_CellY(c) - sectors[s].soundorg.y) / FRACUNIT;
        dd = ex * ex + ey * ey;
        if (mdist[s] < 0 || dd < mdist[s])
        {
            mdist[s] = dd;
            mcell[s] = c;
        }
    }

    // Out from the player's sector over two-sided lines, on through doors and cell-less trims.
    seen[from] = 1;
    queue[tail++] = from;
    while (head < tail)
    {
        sector_t *sec = &sectors[queue[head++]];
        for (i = 0; i < sec->linecount; i++)
        {
            line_t *ld = sec->lines[i];
            sector_t *o;
            int on;
            if (ld->backsector == NULL)
                continue;
            o = ld->frontsector == sec ? ld->backsector : ld->frontsector;
            on = o - sectors;
            if (seen[on])
                continue;
            seen[on] = 1;
            if (!anycell[on] || RL_Passage(o) == RL_DOOR)
                queue[tail++] = on;
            else if (mind[on] >= 0)
                cand[ncand++] = on;
        }
    }

    // Unvisited first, then the nearer walk (insertion sort: a handful).
    for (i = 1; i < ncand; i++)
    {
        int s = cand[i], vs = T_SectorVisited(s);
        for (j = i; j > 0; j--)
        {
            int q = cand[j - 1], vq = T_SectorVisited(q);
            if (vq < vs || (vq == vs && mind[q] <= mind[s]))
                break;
            cand[j] = q;
        }
        cand[j] = s;
    }
    turn = from == last_from && last_for == sectors ? turn + 1 : 0;
    last_from = from;
    last_for = sectors;
    pick = -1;
    if (ncand > 0)
    {
        int s = cand[turn % ncand];
        c = mcell[s];
        D_WaypointClear();
        if (RL_RouteTo(RL_CellX(c) >> FRACBITS, RL_CellY(c) >> FRACBITS) > 0)
            pick = s;
        printf("[WAYPOINT] neighbor: sector %d (%d of %d next to sector %d%s), walk %d\n",
               s, turn % ncand + 1, ncand, from, T_SectorVisited(s) ? "" : ", unvisited", mind[s]);
    }
    else
        printf("[WAYPOINT] neighbor: no walkable sector next to sector %d\n", from);
    if (n_out != NULL)
        *n_out = ncand;
    free(mind);
    free(mcell);
    free(mdist);
    free(queue);
    free(cand);
    free(seen);
    free(anycell);
    return pick;
}

// Walking distances from the player to every cell (forward over the grid's
// edges, by RL_StepCost, through doors the player can pass) into rl_gfwd; -1
// unreachable. The start: the cells around the player it can walk to in a
// straight line (RL_Reach), at their straight distance.
static void RL_RouteFlow(mobj_t *mo)
{
    int n = rl_gw * rl_gh, hn = 0, k;
    int px = (mo->x >> FRACBITS) - rl_gx0, py = (mo->y >> FRACBITS) - rl_gy0;
    int gx = px >= 0 ? px / RL_CELL : -1, gy = py >= 0 ? py / RL_CELL : -1;
    int *heap, *hkey;

    if (rl_gfwd == NULL || rl_gfwd_n != n)
    {
        free(rl_gfwd);
        rl_gfwd = malloc(n * sizeof(int));
        rl_gfwd_n = n;
    }
    for (k = 0; k < n; k++)
        rl_gfwd[k] = -1;
    heap = malloc((size_t) n * 8 * sizeof(int) + sizeof(int));
    hkey = malloc((size_t) n * 8 * sizeof(int) + sizeof(int));
#define RL_FPUSH(cell, key) do { int at_ = hn++; \
        while (at_ > 0 && hkey[(at_ - 1) / 2] > (key)) { \
            heap[at_] = heap[(at_ - 1) / 2]; hkey[at_] = hkey[(at_ - 1) / 2]; at_ = (at_ - 1) / 2; } \
        heap[at_] = (cell); hkey[at_] = (key); } while (0)
    for (k = 0; k < 9; k++)
    {
        int cx = gx + k % 3 - 1, cy = gy + k / 3 - 1, c, v;
        double ex, ey;
        if (cx < 0 || cy < 0 || cx >= rl_gw || cy >= rl_gh)
            continue;
        c = cy * rl_gw + cx;
        if (rl_gsec[c] < 0 || !RL_Reach(mo, RL_CellX(c), RL_CellY(c)))
            continue;
        ex = (RL_CellX(c) - mo->x) / (double) FRACUNIT;
        ey = (RL_CellY(c) - mo->y) / (double) FRACUNIT;
        v = (int) sqrt(ex * ex + ey * ey);
        if (rl_gfwd[c] < 0 || v < rl_gfwd[c])
        {
            rl_gfwd[c] = v;
            RL_FPUSH(c, v);
        }
    }
    while (hn > 0)
    {
        int cur = heap[0], key = hkey[0], lastc, lastk, at = 0, d;
        hn--;
        lastc = heap[hn];
        lastk = hkey[hn];
        while (2 * at + 1 < hn)
        {
            int ch = 2 * at + 1;
            if (ch + 1 < hn && hkey[ch + 1] < hkey[ch])
                ch++;
            if (hkey[ch] >= lastk)
                break;
            heap[at] = heap[ch];
            hkey[at] = hkey[ch];
            at = ch;
        }
        heap[at] = lastc;
        hkey[at] = lastk;
        if (key > rl_gfwd[cur])
            continue;                       // a stale entry
        for (d = 0; d < 8; d++)
        {
            int nx = cur % rl_gw + rl_dx[d], ny = cur / rl_gw + rl_dy[d], nc, door, nd;
            if (!(rl_gedge[cur] & (1 << d)) || nx < 0 || ny < 0 || nx >= rl_gw || ny >= rl_gh)
                continue;
            nc = ny * rl_gw + nx;
            door = rl_gdoor[cur * 8 + d];
            if (door >= 0 && !rl_doorok[door])
                continue;
            nd = key + RL_StepCost(cur, d);
            if (rl_gfwd[nc] < 0 || nd < rl_gfwd[nc])
            {
                rl_gfwd[nc] = nd;
                if (hn < n * 8)
                    RL_FPUSH(nc, nd);
            }
        }
    }
#undef RL_FPUSH
    free(heap);
    free(hkey);
}

// The current point still reachable? Else the nearest reachable one by
// walking distance ("switch"), or the route dropped ("lost"). 2026-11-30, the
// nearest next point rather than touching each in turn: a built route whose
// room is no longer the nearest unvisited one -- another RL_ROUTE_RETARGET
// nearer by walking (the player went the other way: Ultimate Doom E1M1's start
// has a room just behind the player) -- is built again from here
// ("retarget"); a later point nearer by walking than the current one is past
// it, and takes over ("skip", the points between unreached).
#define RL_ROUTE_RETARGET 64
static void RL_RouteCheck(mobj_t *mo)
{
    double best = -1;
    int k, pick = -1, start;
    start = RL_PathStart(mo, &best);    // the grid and the doors the player can pass, current
    if (rl_gsec == NULL)
        return;
    // A WAYPOINT TO route whose current point is no straight walk from the
    // player (it wandered off the leg, or a skip took a point round a wall):
    // built again from here (2026-12-08; the policy pressed into the wall).
    if (rl_route_goal_on
        && !RL_Reach(mo, rl_route_x[rl_route_i] << FRACBITS, rl_route_y[rl_route_i] << FRACBITS))
    {
        int gx = rl_route_goal_x, gy = rl_route_goal_y;
        boolean exit = rl_route_exit;
        RL_RouteEvent("rebuild");
        D_WaypointClear();
        // WAYPOINTS ROUTE EXIT's (2026-12-19): planned again from here (its key may be out of reach now).
        if (exit)
        {
            if (RL_RouteExit(rl_route_max) == 0)
                RL_RouteEvent("none");
        }
        else if (RL_RouteTo(gx, gy) == 0)
            D_WaypointSet(gx, gy);
        return;
    }
    RL_RouteFlow(mo);
    if (rl_route_target >= 0 && start >= 0 && best >= 0)
    {
        int c, n = rl_gw * rl_gh, cur = -1;
        for (c = 0; c < n; c++)
            if (rl_gsec[c] == rl_route_target && rl_gfwd[c] >= 0 && (cur < 0 || rl_gfwd[c] < cur))
                cur = rl_gfwd[c];
        if (cur < 0 || best + RL_ROUTE_RETARGET < cur)
        {
            RL_RouteEvent("retarget");
            D_WaypointClear();
            if (RL_RouteBuild(rl_route_max) == 0)
                RL_RouteEvent("none");
            return;
        }
    }
    if (rl_route_cell[rl_route_i] >= 0 && rl_gfwd[rl_route_cell[rl_route_i]] >= 0)
    {
        int now = rl_gfwd[rl_route_cell[rl_route_i]];
        for (k = rl_route_n - 1; k > rl_route_i; k--)
        {
            int c = rl_route_cell[k];
            if (c >= 0 && rl_gfwd[c] >= 0 && rl_gfwd[c] < now)
            {
                rl_route_i = k;
                RL_RouteShow("skip");
                break;
            }
        }
        return;
    }
    for (k = 0; k < rl_route_n; k++)
    {
        int c = rl_route_cell[k];
        if (c >= 0 && rl_gfwd[c] >= 0 && (pick < 0 || rl_gfwd[c] < rl_gfwd[rl_route_cell[pick]]))
            pick = k;
    }
    if (pick < 0)
    {
        boolean goal = rl_route_goal_on, exit = rl_route_exit;
        int gx = rl_route_goal_x, gy = rl_route_goal_y;
        D_WaypointClear();
        RL_RouteEvent("lost");
        RL_RouteClear();
        if (exit)                            // WAYPOINTS ROUTE EXIT's: planned again (2026-12-19)
        {
            if (RL_RouteExit(rl_route_max) == 0)
                RL_RouteEvent("none");
        }
        else if (goal && RL_RouteTo(gx, gy) == 0)   // WAYPOINT TO: a new route to the asked point from here
            D_WaypointSet(gx, gy);
        return;
    }
    if (pick != rl_route_i)
    {
        rl_route_i = pick;
        RL_RouteShow("switch");
    }
}

// Every tic (after D_WaypointTick): reached, next; off course, switch.
void RL_RouteTick(void)
{
    mobj_t *mo = players[consoleplayer].mo;
    int wx, wy;
    if (rl_route_n <= 0 || mo == NULL || gamestate != GS_LEVEL || players[consoleplayer].health <= 0)
        return;
    // Its room reached (another way too): done, a new route from here. On the
    // last point, kept until touched, the room entered or not.
    // if (rl_route_target >= 0 && T_SectorVisited(rl_route_target) && rl_route_i < rl_route_n - 1)   (before 2026-12-19)
    // A WAYPOINTS ROUTE EXIT route's key picked up (2026-12-19): done too, to plan again.
    if ((rl_route_target >= 0 && T_SectorVisited(rl_route_target) && rl_route_i < rl_route_n - 1)
        || (rl_route_exit && RL_KeyColours() != rl_route_cards))
    {
        D_WaypointClear();
        rl_route_i = rl_route_n;
        RL_RouteEvent("done");
        RL_RouteClear();
        return;
    }
    if (D_WaypointGet(&wx, &wy))             // not touched yet (D_WaypointTick sends waypoint_reached)
    {
        if (gametic >= rl_route_check || rl_route_z - mo->z > 24 * FRACUNIT)
        {
            rl_route_check = gametic + RL_ROUTE_CHECK;
            rl_route_z = mo->z;
            RL_RouteCheck(mo);
        }
        return;
    }
    if (++rl_route_i >= rl_route_n)
    {
        boolean tail = rl_route_tail_on;
        int tx = rl_route_tail_x, ty = rl_route_tail_y;
        rl_route_i = rl_route_n;
        RL_RouteEvent("done");
        RL_RouteClear();
        if (tail)
        {
            D_WaypointSet(tx, ty);           // WAYPOINT TO's unreachable point: kept set, as a single WAYPOINT
            printf("[WAYPOINT] route done; the unreachable point %d %d stays set\n", tx, ty);
        }
        return;
    }
    RL_RouteShow("next");
}

static int RL_PathQuery(mobj_t *mo, int *rel, boolean *rel_ok)
{
    int start, k, d, cur;
    double best = -1;

    *rel_ok = false;
    rl_ahead_ok = false;
    start = RL_PathStart(mo, &best);
    if (start < 0)
        return -1;
    // Aim: the farthest of the next RL_PATH_AIM cells down the field the
    // player can walk to in a straight line (RL_Reach), so the aim never
    // cuts a corner into a wall; the next cell when none is.
    {
        int chain[RL_PATH_AHEAD + 1], len = 1;
        chain[0] = start;
        cur = start;
        for (k = 0; k < RL_PATH_AHEAD && rl_gdist[cur] > 0; k++)
        {
            int next = -1, nv = rl_gdist[cur];
            for (d = 0; d < 8; d++)
            {
                int nx = cur % rl_gw + rl_dx[d], ny = cur / rl_gw + rl_dy[d], nc, door;
                if (!(rl_gedge[cur] & (1 << d)))
                    continue;
                nc = ny * rl_gw + nx;
                door = rl_gdoor[cur * 8 + d];
                if (rl_gdist[nc] < 0 || (door >= 0 && !rl_doorok[door]))
                    continue;
                if (rl_gdist[nc] + RL_StepCost(cur, d) <= nv && (next < 0 || rl_gdist[nc] < rl_gdist[next]))
                    next = nc;
            }
            if (next < 0)
                break;
            cur = next;
            chain[len++] = cur;
        }
        // path_ahead (2026-11-18): the cell RL_PATH_AHEAD down the path,
        // or the last one (the target room's) -- where the training env
        // puts its WAYPOINT, standing in for the VLM's.
        rl_ahead_x = RL_CellX(chain[len - 1]) >> FRACBITS;
        rl_ahead_y = RL_CellY(chain[len - 1]) >> FRACBITS;
        rl_ahead_ok = true;
        if (len > RL_PATH_AIM + 1)
            len = RL_PATH_AIM + 1;
        cur = len > 1 ? chain[1] : start;
        for (k = len - 1; k > 1; k--)
            if (RL_Reach(mo, RL_CellX(chain[k]), RL_CellY(chain[k])))
            {
                cur = chain[k];
                break;
            }
    }
    // Aim at the start cell itself when it is the target (an unvisited
    // room right beside the player), unless the player is on its centre.
    if (cur != start || fabs((RL_CellX(cur) - mo->x) / (double) FRACUNIT)
                        + fabs((RL_CellY(cur) - mo->y) / (double) FRACUNIT) > 8)
    {
        double r = atan2(RL_CellY(cur) / (double) FRACUNIT - mo->y / (double) FRACUNIT,
                         RL_CellX(cur) / (double) FRACUNIT - mo->x / (double) FRACUNIT) * 180.0 / M_PI
                   - RL_AngleDeg(mo->angle);
        while (r > 180.0)
            r -= 360.0;
        while (r <= -180.0)
            r += 360.0;
        *rel = (int) (r < 0 ? r - 0.5 : r + 0.5);
        *rel_ok = true;
    }
    return (int) (best + 0.5);
}

// WAYPOINT RANDOM (2026-11-18, the training env's waypoints): a random
// cell of the path grid in a sector next to the player's, so it leads out
// of the room (in the player's own sector before, 2026-11-18). From the
// part of the player's sector it can walk to without leaving it (a flood
// fill from the player's cell; id's maps share one sector between rooms
// far apart), a second flood fill takes each neighbouring sector it walks
// into, through doors it can open, door sectors and small sectors (stair
// steps, under RL_SMALL_SEC cells) counting as the way into the sector
// behind them, not as the neighbour. The cell is at least min_dist map
// units from the player (any beyond WP reach, 96, when none is), seed
// picks it. False when there is none.
#define RL_SMALL_SEC 6
boolean RL_SectorPoint(unsigned seed, int min_dist, int *x, int *y)
{
    mobj_t *mo = players[consoleplayer].mo;
    int n, sec, start, head = 0, tail = 0, region, count = 0, c, d, pick, pass;
    int *queue, *size, *cand;
    byte *seen;

    if (mo == NULL || gamestate != GS_LEVEL)
        return false;
    if (rl_graph_dirty || rl_graph_for != sectors)
        RL_BuildGraph(mo);
    if (rl_gsec == NULL)
        return false;
    n = rl_gw * rl_gh;
    sec = (int) (mo->subsector->sector - sectors);
    {
        int px = ((mo->x >> FRACBITS) - rl_gx0) / RL_CELL, py = ((mo->y >> FRACBITS) - rl_gy0) / RL_CELL;
        if (px < 0 || py < 0 || px >= rl_gw || py >= rl_gh)
            return false;
        start = py * rl_gw + px;
    }
    if (rl_gsec[start] != sec)
        return false;
    queue = malloc(n * sizeof(int));
    seen = calloc(n, 1);
    size = calloc(numsectors, sizeof(int));
    for (c = 0; c < n; c++)
        if (rl_gsec[c] >= 0)
            size[rl_gsec[c]]++;
#define RL_THROUGH(s) (RL_Passage(&sectors[s]) == RL_DOOR || size[s] < RL_SMALL_SEC)
    queue[tail++] = start;
    seen[start] = 1;
    // Pass 0: the player's part of its sector. Pass 1: from its edge, the
    // neighbours, entering another sector only from a door or small one.
    region = 0;
    for (pass = 0; pass < 2; pass++)
    {
        if (pass == 1)
        {
            region = tail;     // the player's part: queue[0 .. region)
            head = 0;
        }
        while (head < tail)
        {
            int cur = queue[head++];
            for (d = 0; d < 8; d++)
            {
                int nx = cur % rl_gw + rl_dx[d], ny = cur / rl_gw + rl_dy[d], nc, door;
                if (!(rl_gedge[cur] & (1 << d)))
                    continue;
                nc = ny * rl_gw + nx;
                door = rl_gdoor[cur * 8 + d];
                if (seen[nc] || (door >= 0 && !rl_doorok[door]))
                    continue;
                if (pass == 0 ? rl_gsec[nc] != sec
                    : rl_gsec[nc] == sec || (rl_gsec[cur] != sec && rl_gsec[nc] != rl_gsec[cur]
                                             && !RL_THROUGH(rl_gsec[cur])))
                    continue;
                seen[nc] = 1;
                queue[tail++] = nc;
            }
        }
    }
    // The neighbours' cells far enough away (else any beyond reach), then
    // pick one.
    cand = malloc((tail - region + 1) * sizeof(int));
    for (pass = 0; pass < 2 && count == 0; pass++)
    {
        int lim = pass == 0 ? min_dist : 96;
        for (c = region; c < tail; c++)
        {
            double dx = (RL_CellX(queue[c]) - mo->x) / (double) FRACUNIT;
            double dy = (RL_CellY(queue[c]) - mo->y) / (double) FRACUNIT;
            if (!RL_THROUGH(rl_gsec[queue[c]]) && dx * dx + dy * dy >= (double) lim * lim)
                cand[count++] = queue[c];
        }
    }
#undef RL_THROUGH
    if (count > 0)
    {
        pick = cand[(seed * 2654435761u >> 8) % (unsigned) count];
        *x = RL_CellX(pick) >> FRACBITS;
        *y = RL_CellY(pick) >> FRACBITS;
    }
    free(cand);
    free(queue);
    free(seen);
    free(size);
    return count > 0;
}

// WAYPOINT RING <seed> <min> <max> [floor] (2026-12-05, the aim and proj drills'
// waypoints): a cell the player can walk to from where it stands (the path grid's
// steps, through no door and onto no damaging floor), min_dist..max_dist map units
// from it in a straight line, seed picking it; with none that far (a small area),
// one of the farthest quarter of those within max_dist, if at least floor away.
// False when there is none.
boolean RL_RingPoint(unsigned seed, int min_dist, int max_dist, int floor_dist, int *x, int *y)
{
    mobj_t *mo = players[consoleplayer].mo;
    int n, start, head = 0, tail = 0, count = 0, c, d;
    int *queue;
    byte *seen;

    if (mo == NULL || gamestate != GS_LEVEL || max_dist < min_dist)
        return false;
    if (rl_graph_dirty || rl_graph_for != sectors)
        RL_BuildGraph(mo);
    if (rl_gsec == NULL)
        return false;
    n = rl_gw * rl_gh;
    {
        int px = ((mo->x >> FRACBITS) - rl_gx0) / RL_CELL, py = ((mo->y >> FRACBITS) - rl_gy0) / RL_CELL;
        if (px < 0 || py < 0 || px >= rl_gw || py >= rl_gh || rl_gsec[py * rl_gw + px] < 0)
            return false;
        start = py * rl_gw + px;
    }
    queue = malloc(n * sizeof(int));
    seen = calloc(n, 1);
    queue[tail++] = start;
    seen[start] = 1;
    while (head < tail)
    {
        int cur = queue[head++];
        for (d = 0; d < 8; d++)
        {
            int nc = (cur / rl_gw + rl_dy[d]) * rl_gw + cur % rl_gw + rl_dx[d];
            if (!(rl_gedge[cur] & (1 << d)) || rl_gdoor[cur * 8 + d] >= 0 || seen[nc]
                || rl_gsec[nc] < 0 || RL_HurtFloor(&sectors[rl_gsec[nc]]))
                continue;
            seen[nc] = 1;
            queue[tail++] = nc;
        }
    }
    {
        double far2 = 0.0, lo2 = (double) min_dist * min_dist, hi2 = (double) max_dist * max_dist;
        int pass;
        for (pass = 0; pass < 2 && count == 0; pass++)
        {
            if (pass == 1)               // none in the band: the farthest quarter (by distance), at least floor
            {
                lo2 = far2 * 0.5625;     // (0.75 r)^2
                if (lo2 < (double) floor_dist * floor_dist)
                    lo2 = (double) floor_dist * floor_dist;
                if (far2 < lo2)
                    break;
            }
            for (c = 0; c < tail; c++)   // the band's cells to the front of the queue
            {
                double dx = (RL_CellX(queue[c]) - mo->x) / (double) FRACUNIT;
                double dy = (RL_CellY(queue[c]) - mo->y) / (double) FRACUNIT;
                double r2 = dx * dx + dy * dy;
                if (r2 <= hi2 && r2 > far2)
                    far2 = r2;
                if (r2 >= lo2 && r2 <= hi2)
                    queue[count++] = queue[c];
            }
        }
    }
    if (count > 0)
    {
        int pick = queue[(seed * 2654435761u >> 8) % (unsigned) count];
        *x = RL_CellX(pick) >> FRACBITS;
        *y = RL_CellY(pick) >> FRACBITS;
    }
    free(queue);
    free(seen);
    return count > 0;
}

// DOORSPOT (2026-11-24, the door drill): teleport the player in front of a
// random closed manual door it can open (a locked one only with its key;
// not moving, its approach floor not damaging), min_dist..max_dist map
// units out along the door line's front normal (up to a quarter of the
// line's length to the side), on a standable spot with a straight walk to
// the door (steps up of 24 at most), facing the door give or take jitter
// degrees, momentum zeroed; the waypoint 24 units past the door sector's
// far side, so only the opened door leads to it. A doorspot event says
// where. False when no door has such a spot.
static boolean RL_HurtFloor(const sector_t *s)
{
    return s->special == 4 || s->special == 5 || s->special == 7 || s->special == 11 || s->special == 16;
}

// Map units from mo to the nearest edge of a damaging floor: a two-sided line
// with one on exactly one side (a pit walled off by one-sided lines has no
// edge to step over). 0 on one; -1 none within RL_HURT_DIST_MAX.
#define RL_HURT_DIST_MAX 1024
static int RL_HurtDist(const mobj_t *mo)
{
    double px = mo->x / (double) FRACUNIT, py = mo->y / (double) FRACUNIT, best = RL_HURT_DIST_MAX + 1;
    fixed_t r = RL_HURT_DIST_MAX * FRACUNIT;
    int i;
    if (RL_HurtFloor(mo->subsector->sector))
        return 0;
    for (i = 0; i < numlines; i++)
    {
        const line_t *li = &lines[i];
        double ax, ay, dx, dy, len2, t, ex, ey, dist;
        if (li->backsector == NULL || RL_HurtFloor(li->frontsector) == RL_HurtFloor(li->backsector)
            || mo->x < li->bbox[BOXLEFT] - r || mo->x > li->bbox[BOXRIGHT] + r
            || mo->y < li->bbox[BOXBOTTOM] - r || mo->y > li->bbox[BOXTOP] + r)
            continue;
        ax = li->v1->x / (double) FRACUNIT;
        ay = li->v1->y / (double) FRACUNIT;
        dx = li->v2->x / (double) FRACUNIT - ax;
        dy = li->v2->y / (double) FRACUNIT - ay;
        len2 = dx * dx + dy * dy;
        t = len2 > 0 ? ((px - ax) * dx + (py - ay) * dy) / len2 : 0;
        t = t < 0 ? 0 : t > 1 ? 1 : t;
        ex = ax + t * dx - px;
        ey = ay + t * dy - py;
        dist = sqrt(ex * ex + ey * ey);
        if (dist < best)
            best = dist;
    }
    return best > RL_HURT_DIST_MAX ? -1 : (int) best;
}

// A door the drills can use: a closed manual door the player can open (a
// locked one only with its key), not moving, its front floor not damaging.
static boolean RL_DoorLineOk(const line_t *li)
{
    const sector_t *b = li->backsector;
    return RL_PassageSpecial(li->special) == 1 && b != NULL && li->frontsector != NULL
           && b != li->frontsector && RL_HasKeyFor(li->special) && b->specialdata == NULL
           && b->ceilingheight - b->floorheight < 56 * FRACUNIT && !RL_HurtFloor(li->frontsector);
}

// The door line's midpoint, unit front normal and direction, and the
// waypoint 24 units past the door sector's far side (standable, in neither
// the door's nor the front sector). False when the line is short, its
// front isn't where the normal says, or there is no such point.
static boolean RL_DoorBeyond(mobj_t *mo, const line_t *li, double *mx, double *my, double *nx, double *ny,
                             double *tx, double *ty, double *len, double *wx, double *wy)
{
    double x1 = li->v1->x / (double) FRACUNIT, y1 = li->v1->y / (double) FRACUNIT;
    double x2 = li->v2->x / (double) FRACUNIT, y2 = li->v2->y / (double) FRACUNIT, s;
    *len = sqrt((x2 - x1) * (x2 - x1) + (y2 - y1) * (y2 - y1));
    if (*len < 32)
        return false;
    *mx = (x1 + x2) / 2;
    *my = (y1 + y2) / 2;
    *tx = (x2 - x1) / *len;
    *ty = (y2 - y1) / *len;
    *nx = *ty;            // the front side is the line's right
    *ny = -*tx;
    if (R_PointInSubsector((fixed_t) ((*mx + *nx * 8) * FRACUNIT), (fixed_t) ((*my + *ny * 8) * FRACUNIT))->sector
        != li->frontsector)
        return false;
    for (s = 4; s <= 512; s += 4)
    {
        sector_t *at = R_PointInSubsector((fixed_t) ((*mx - *nx * s) * FRACUNIT),
                                          (fixed_t) ((*my - *ny * s) * FRACUNIT))->sector;
        if (at != li->backsector)
        {
            fixed_t f;
            *wx = *mx - *nx * (s + 24);
            *wy = *my - *ny * (s + 24);
            at = R_PointInSubsector((fixed_t) (*wx * FRACUNIT), (fixed_t) (*wy * FRACUNIT))->sector;
            return at != li->backsector && at != li->frontsector
                   && RL_Stand(mo, (fixed_t) (*wx * FRACUNIT), (fixed_t) (*wy * FRACUNIT), &f);
        }
    }
    return false;
}

// On a damaging floor with no way off it (2026-11-25, the frontier save check):
// the player's sector damages, and no cell of a non-damaging sector is within
// RL_ESCAPE_STEPS path-grid steps (24, about 768 units, two seconds at a run) by
// the GOTO pathfinder's rules (steps up of 24 at most, doors it can open; lifts as
// they were at the build). A pool it can walk out of is not a trap.
#define RL_ESCAPE_STEPS 24
static boolean RL_HurtTrapped(mobj_t *mo)
{
    int n, start, head = 0, tail = 0, c, d, sx, sy;
    int *queue, *steps;
    boolean out = false;

    if (mo == NULL || mo->subsector == NULL || !RL_HurtFloor(mo->subsector->sector))
        return false;
    if (rl_graph_dirty || rl_graph_for != sectors)
        RL_BuildGraph(mo);
    if (rl_gsec == NULL)
        return false;
    n = rl_gw * rl_gh;
    sx = ((mo->x >> FRACBITS) - rl_gx0) / RL_CELL;
    sy = ((mo->y >> FRACBITS) - rl_gy0) / RL_CELL;
    if (sx < 0 || sy < 0 || sx >= rl_gw || sy >= rl_gh || rl_gsec[sy * rl_gw + sx] < 0)
        return false;               // off the grid: unknown, not called a trap
    start = sy * rl_gw + sx;
    queue = malloc(n * sizeof(int));
    steps = malloc(n * sizeof(int));
    for (c = 0; c < n; c++)
        steps[c] = -1;
    queue[tail++] = start;
    steps[start] = 0;
    while (head < tail && !out)
    {
        int cur = queue[head++];
        if (!RL_HurtFloor(&sectors[rl_gsec[cur]]))
        {
            out = true;
            break;
        }
        if (steps[cur] >= RL_ESCAPE_STEPS)
            continue;
        for (d = 0; d < 8; d++)
        {
            int nc, door;
            if (!(rl_gedge[cur] & (1 << d)))
                continue;
            nc = (cur / rl_gw + rl_dy[d]) * rl_gw + cur % rl_gw + rl_dx[d];
            door = rl_gdoor[cur * 8 + d];
            if (steps[nc] >= 0 || (door >= 0 && !rl_doorok[door]))
                continue;
            steps[nc] = steps[cur] + 1;
            queue[tail++] = nc;
        }
    }
    free(steps);
    free(queue);
    return !out;
}

// The player's corpse in the game log (2026-12-28, the user's): where it lies, on
// every level or save load and at a respawn, so the VLM knows a corpse is pending
// without the notebook keeping it; "in a trap" when it lies on a damaging floor
// with no walk off it (RL_HurtTrapped), where going back for it only dies again.
void RL_LogCorpses(void)
{
    thinker_t *th;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *mo;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        mo = (mobj_t *) th;
        if (!mo->is_player_corpse)
            continue;
        printf("[CORPSE] your gear lies on your corpse at (%d,%d)%s\n",
               mo->x >> FRACBITS, mo->y >> FRACBITS,
               rlenv && RL_HurtTrapped(mo) ? ", in a trap: a damaging floor with no walk off it" : "");
        fflush(stdout);
    }
}

// A "hurt_floor" event every tic the player stands on a damaging floor
// (2026-12-04; P_PlayerInSpecialSector, so landed, as the game's own damage
// rule): the env's per-tic penalty. The damage itself lands one tic in 32.
#if 0   // until 2026-12-26: no game-log line
void RL_HurtFloorTic(sector_t *s)
{
    if (rlenv && s != NULL && RL_HurtFloor(s))
        RL_Emit("{\"event\":\"hurt_floor\",\"special\":%d,\"gametic\":%d}", s->special, gametic);
}
#endif
// Under -rlposlog, a [HAZARD] game-log line on stepping onto one (2026-12-26):
// the VLM's evidence of a fall.
static int rl_hurt_tic = -100;

void RL_HurtFloorTic(sector_t *s)
{
    mobj_t *mo = players[consoleplayer].mo;
    if (s == NULL || !RL_HurtFloor(s))
        return;
    if (rlenv)
        RL_Emit("{\"event\":\"hurt_floor\",\"special\":%d,\"gametic\":%d}", s->special, gametic);
    if (rl_poslog && mo != NULL && gametic - rl_hurt_tic > 1)
    {
        printf("[HAZARD] onto damaging floor at (%d,%d) hp %d\n", (int) (mo->x >> FRACBITS),
               (int) (mo->y >> FRACBITS), players[consoleplayer].health);
        fflush(stdout);
    }
    rl_hurt_tic = gametic;
}

// The player's death and its cause (2026-12-26): a [DEATH] game-log line
// and a "death" event. source as P_KillMobj's: NULL for the level's own
// damage (a damaging floor, a crusher).
void RL_PlayerDied(mobj_t *source, mobj_t *mo)
{
    const sector_t *s = mo->subsector->sector;
    char cause[48];
    int x = mo->x >> FRACBITS, y = mo->y >> FRACBITS;
    if (source == NULL)
        snprintf(cause, sizeof(cause), "%s", RL_HurtFloor(s) ? "damaging floor" : "the level");
    else if (source == mo)
        snprintf(cause, sizeof(cause), "own attack");
    else
        snprintf(cause, sizeof(cause), "killed by %s", T_TargetName(source));
    printf("[DEATH] at (%d,%d): %s\n", x, y, cause);
    fflush(stdout);
    if (rlenv)
        RL_Emit("{\"event\":\"death\",\"x\":%d,\"y\":%d,\"cause\":\"%s\",\"gametic\":%d}",
                x, y, cause, gametic);
}

boolean RL_DoorSpot(unsigned seed, int min_dist, int max_dist, int jitter)
{
    player_t *p = &players[consoleplayer];
    mobj_t *mo = p->mo;
    int *cand, count = 0, i, k;
    unsigned r = seed * 2654435761u + 1;
    boolean done = false;
#define RL_RAND() (r = r * 1103515245u + 12345u, (r >> 8) & 0xffffff)

    if (mo == NULL || gamestate != GS_LEVEL || max_dist < min_dist)
        return false;
    cand = malloc((numlines > 0 ? numlines : 1) * sizeof(int));
    for (i = 0; i < numlines; i++)
        if (RL_DoorLineOk(&lines[i]))
            cand[count++] = i;
    // A random order: shuffle, then the first door with a spot.
    for (i = count - 1; i > 0; i--)
    {
        int j = RL_RAND() % (unsigned) (i + 1), t = cand[i];
        cand[i] = cand[j];
        cand[j] = t;
    }
    for (i = 0; i < count && !done; i++)
    {
        line_t *li = &lines[cand[i]];
        double len, mx, my, nx, ny, tx, ty, wx, wy;
        sector_t *door = li->backsector;
        // The waypoint: through the door sector, 24 units past its far side.
        if (!RL_DoorBeyond(mo, li, &mx, &my, &nx, &ny, &tx, &ty, &len, &wx, &wy))
            continue;
        for (k = 0; k < 8 && !done; k++)
        {
            double d = min_dist + (double) (RL_RAND() % (unsigned) (max_dist - min_dist + 1));
            double side = ((double) (RL_RAND() % 1001) / 500.0 - 1.0) * len / 4;
            double sx = mx + nx * d + tx * side, sy = my + ny * d + ty * side;
            double ex = mx + nx * 20, ey = my + ny * 20, steps, t;
            fixed_t f, prev;
            boolean ok;
            if (!RL_Stand(mo, (fixed_t) (sx * FRACUNIT), (fixed_t) (sy * FRACUNIT), &prev)
                || RL_HurtFloor(R_PointInSubsector((fixed_t) (sx * FRACUNIT), (fixed_t) (sy * FRACUNIT))->sector))
                continue;
            // A straight walk to the door, every 16 units.
            steps = ceil(sqrt((ex - sx) * (ex - sx) + (ey - sy) * (ey - sy)) / 16);
            ok = true;
            for (t = 1; t <= steps && ok; t++)
            {
                double px = sx + (ex - sx) * t / steps, py = sy + (ey - sy) * t / steps;
                ok = RL_Stand(mo, (fixed_t) (px * FRACUNIT), (fixed_t) (py * FRACUNIT), &f)
                     && f - prev <= 24 * FRACUNIT;
                prev = f;
            }
            if (!ok || door->floorheight - prev > 24 * FRACUNIT)
                continue;
            if (!P_TeleportMove(mo, (fixed_t) (sx * FRACUNIT), (fixed_t) (sy * FRACUNIT)))
                continue;
            mo->z = mo->floorz;
            mo->momx = mo->momy = mo->momz = 0;
            p->viewz = mo->z + p->viewheight;
            mo->angle = R_PointToAngle2(mo->x, mo->y, (fixed_t) (mx * FRACUNIT), (fixed_t) (my * FRACUNIT))
                        + (angle_t) ((int64_t) ((int) (RL_RAND() % (unsigned) (2 * jitter + 1)) - jitter)
                                     * (ANG90 / 90));
            D_WaypointSet((int) wx, (int) wy);
            RL_Emit("{\"event\":\"doorspot\",\"line\":%d,\"sector\":%d,\"x\":%d,\"y\":%d,\"dist\":%d,"
                    "\"wx\":%d,\"wy\":%d,\"doors\":%d}",
                    cand[i], (int) (door - sectors), (int) sx, (int) sy, (int) d, (int) wx, (int) wy, count);
            done = true;
        }
    }
#undef RL_RAND
    free(cand);
    return done;
}

// SPOT <kind> <seed> [min] [max] [jitter] (2026-11-30, the id drill):
// teleport the player in front of one map object of a kind, facing it give or
// take jitter degrees, momentum zeroed, so the policy has a moment to act on
// it -- shoot, USE, or leave it -- with nothing else going on:
//   DECOR     a standing decoration: a solid thing that isn't shootable, a
//             monster, a pickup or hidden (pillars, columns, lamps, trees),
//             min..max units from its edge, in sight -- not to be shot;
//   DOOR      a closed door the player can open (DOORSPOT's), no waypoint --
//             to be opened;
//   DOOROPEN  a repeatable one (DR: 1, 26-28, 117) set opening as the player
//             would -- not to be touched (a USE reverses it);
//   SWITCH    a usable switch (a special, a switch texture; no door, no
//             exit) -- to be pressed;
//   WALL      a plain one-sided wall, 64 or more long, no special or switch
//             texture -- not to be used;
//   HURT      the edge of a damaging floor (2026-12-04, the waypoint drill's):
//             a two-sided line with a damaging floor on one side only, the spot
//             on the safe side facing it -- to be walked around;
//   FENCE     a see-through fence (RL_Fence; 2026-12-13, the fence-depth probe);
//   KEY       one of the map's keys (2026-12-18), min..max units from it, in sight,
//             a straight walk to it -- to be picked up. The player's keys are taken
//             and every key of the map picked up put back first (RL_KeysReset).
//   KEYSWITCH a switch that lowers a key raised out of reach (2026-12-18, the user's:
//             simple obstacles; RL_KeySwitchReset), in front of it as SWITCH, the key
//             within RL_KEYSW_NEAR -- to be pressed and the key taken. Those switches, their floors
//             and the keys are put back first.
// Lines: min..max out along the front normal (up to a quarter of the length,
// at most 24, to the side). Each spot standable, off damaging floors, a straight walk to
// the object (no step up or drop of more than 24). A spot event: kind, ok,
// line or thing (type), where, the distance, the candidates. False when none
// has a spot.
// enum { RL_SPOT_DECOR, RL_SPOT_DOOR, RL_SPOT_DOOROPEN, RL_SPOT_SWITCH, RL_SPOT_WALL, RL_SPOT_HURT, RL_SPOT_FENCE };
// static const char *const rl_spot_names[7] = { "decor", "door", "dooropen", "switch", "wall", "hurt", "fence" };   (before KEY, 2026-12-18)
// enum { ..., RL_SPOT_FENCE, RL_SPOT_KEY }; RL_SPOT_KINDS 8, names up to "key"   (before KEYSWITCH, 2026-12-18)
// enum { ..., RL_SPOT_KEY, RL_SPOT_KEYSWITCH }; RL_SPOT_KINDS 9, names up to "keyswitch"   (before CORPSE, 2026-12-19)
enum { RL_SPOT_DECOR, RL_SPOT_DOOR, RL_SPOT_DOOROPEN, RL_SPOT_SWITCH, RL_SPOT_WALL, RL_SPOT_HURT, RL_SPOT_FENCE,
       RL_SPOT_KEY, RL_SPOT_KEYSWITCH, RL_SPOT_CORPSE };
#define RL_SPOT_KINDS 10
static const char *const rl_spot_names[RL_SPOT_KINDS] = { "decor", "door", "dooropen", "switch", "wall", "hurt",
                                                          "fence", "key", "keyswitch", "corpse" };
static byte *rl_keysw;          // [line]: a key switch (RL_KeySwitchReset's), for RL_SpotLineOk
static int rl_keysw_n;
static fixed_t *rl_keysw_kx, *rl_keysw_ky;   // [line]: its key's spot

static unsigned RL_SpotRand(unsigned *r)
{
    *r = *r * 1103515245u + 12345u;
    return (*r >> 8) & 0xffffff;
}

static boolean RL_SwitchTexture(const line_t *li)
{
    side_t *sd = &sides[li->sidenum[0]];
    int i;
    for (i = 0; i < numswitches * 2; i++)
        if (switchlist[i] == sd->toptexture || switchlist[i] == sd->midtexture
            || switchlist[i] == sd->bottomtexture)
            return true;
    return false;
}

#define RL_FENCE_OPEN  0.15         // a fence texture's least see-through share (BRNBIGL/R 3-7%, BRNSMALC 18%)

// The share of a texture's pixels drawn see-through as a middle texture
// (2026-12-09): a single-patch column is masked, its posts
// opaque; a column of several patches is a composite, opaque. Cached per texture.

static double RL_TexOpen(int tex)
{
    static double *open;
    static int open_n;
    int w, h, x, solid = 0;

    if (tex <= 0 || tex >= numtextures)
        return 0;
    if (open == NULL || open_n != numtextures)
    {
        free(open);
        open_n = numtextures;
        open = malloc(open_n * sizeof(double));
        for (x = 0; x < open_n; x++)
            open[x] = -1;
    }
    if (open[tex] >= 0)
        return open[tex];
    w = texturewidthmask[tex] + 1;
    h = textureheight[tex] >> FRACBITS;
    for (x = 0; x < w; x++)
    {
        const column_t *col;
        if (texturecolumnlump[tex][x] < 0)
        {
            solid += h;
            continue;
        }
        col = (const column_t *) ((const byte *) W_CacheLumpNum(texturecolumnlump[tex][x], PU_CACHE)
                                  + texturecolumnofs[tex][x] - 3);
        for (; col->topdelta != 0xff; col = (const column_t *) ((const byte *) col + col->length + 4))
            solid += col->topdelta >= h ? 0 : col->topdelta + col->length > h ? h - col->topdelta : col->length;
    }
    open[tex] = w > 0 && h > 0 ? 1.0 - (double) solid / (w * h) : 0;
    return open[tex];
}

// A middle texture drawn without depth (2026-12-12, the user's): a fence's bars
// stay in the gray, the depth shows what is behind them.
boolean RL_DepthSeeThrough(int tex)
{
    // -rlfencedepth (2026-12-13, the fence-depth probe): fences draw depth as before 2026-12-12.
    static int fence_depth = -1;
    if (fence_depth < 0)
        fence_depth = M_ParmExists("-rlfencedepth");
    if (fence_depth)
        return false;
    return RL_TexOpen(tex) >= RL_FENCE_OPEN;
}

// A fence the eye sees through: two-sided, no special, an opening, and a
// middle texture at least RL_FENCE_OPEN see-through.
static boolean RL_Fence(line_t *li)
{
    if (li->backsector == NULL || li->special != 0)
        return false;
    if (RL_TexOpen(sides[li->sidenum[0]].midtexture) < RL_FENCE_OPEN
        && RL_TexOpen(sides[li->sidenum[1]].midtexture) < RL_FENCE_OPEN)
        return false;
    P_LineOpening(li);
    return openrange > 0;
}

static boolean RL_SpotLineOk(const line_t *li, int kind)
{
    double dx, dy;
    // Door scenes (2026-12-08): never from a side more than 24 below the door's
    // floor, no step up into it -- the door's other side, its own line, instead
    // (Doom E3M6's one door sits 88 up from its north room).
    if ((kind == RL_SPOT_DOOR || kind == RL_SPOT_DOOROPEN) && li->frontsector != NULL && li->backsector != NULL
        && li->backsector->floorheight - li->frontsector->floorheight > 24 * FRACUNIT)
        return false;
    switch (kind)
    {
      case RL_SPOT_DOOR:
        return RL_DoorLineOk(li);
      case RL_SPOT_DOOROPEN:
        return RL_DoorLineOk(li) && (li->special == 1 || li->special == 26 || li->special == 27
                                     || li->special == 28 || li->special == 117);
      case RL_SPOT_SWITCH:
        return li->special != 0 && RL_HasKeyFor(li->special) && RL_PassageSpecial(li->special) != 1
               && li->special != 11 && li->special != 51 && RL_SwitchTexture(li)
               && li->frontsector != NULL && !RL_HurtFloor(li->frontsector);
      case RL_SPOT_WALL:
        dx = (li->v2->x - li->v1->x) / (double) FRACUNIT;
        dy = (li->v2->y - li->v1->y) / (double) FRACUNIT;
        return li->backsector == NULL && li->special == 0 && !RL_SwitchTexture(li) && li->frontsector != NULL
               && !RL_HurtFloor(li->frontsector) && dx * dx + dy * dy >= 64.0 * 64.0;
      case RL_SPOT_HURT:
        return li->frontsector != NULL && li->backsector != NULL
               && RL_HurtFloor(li->frontsector) != RL_HurtFloor(li->backsector);
      case RL_SPOT_FENCE:
        return RL_Fence((line_t *) li) && !RL_HurtFloor(li->frontsector);
      case RL_SPOT_KEYSWITCH:
        return rl_keysw != NULL && li - lines < rl_keysw_n && rl_keysw[li - lines] && RL_SwitchTexture(li)
               && li->frontsector != NULL && !RL_HurtFloor(li->frontsector);
    }
    return false;
}

static boolean RL_IsKey(mobjtype_t type)
{
    return type == MT_MISC4 || type == MT_MISC5 || type == MT_MISC6 || type == MT_MISC7 || type == MT_MISC8
           || type == MT_MISC9;
}

// The key scenes' reset (2026-12-18): the player's keys taken, and each key the
// map's THINGS lump places at this skill (single player) and no longer lying
// there put back, so every key scene finds its keys and every pickup is a new one.
// The keys put back in put[] (up to max), for RL_Spot to take away again when no
// spot is found: the player may stand where one lies.
static int RL_KeysReset(player_t *p, mobj_t **put_mo, int max)
{
    const mapthing_t *mt;
    int lump, n, i, j, bit, put = 0;

    for (i = 0; i < NUMCARDS; i++)
        p->cards[i] = false;
    if (maplumpinfo == NULL || (lump = W_CheckNumForName(maplumpinfo->name)) < 0)
        return 0;
    mt = W_CacheLumpNum(lump + ML_THINGS, PU_STATIC);
    n = W_LumpLength(lump + ML_THINGS) / sizeof(mapthing_t);
    bit = gameskill == sk_baby ? 1 : gameskill == sk_nightmare ? 4 : 1 << (gameskill - 1);
    for (i = 0; i < n; i++)
    {
        int type = SHORT(mt[i].type), opt = SHORT(mt[i].options);
        fixed_t x = SHORT(mt[i].x) << FRACBITS, y = SHORT(mt[i].y) << FRACBITS;
        thinker_t *th;
        boolean there = false;
        for (j = 0; j < NUMMOBJTYPES; j++)
            if (mobjinfo[j].doomednum == type)
                break;
        if (j == NUMMOBJTYPES || !RL_IsKey(j) || !(opt & bit) || (opt & 16))
            continue;
        for (th = thinkercap.next; th != &thinkercap && !there; th = th->next)
            there = th->function.acp1 == (actionf_p1) P_MobjThinker && ((mobj_t *) th)->type == (mobjtype_t) j
                    && abs(((mobj_t *) th)->x - x) < 8 * FRACUNIT && abs(((mobj_t *) th)->y - y) < 8 * FRACUNIT;
        if (!there && put < max)
            put_mo[put++] = P_SpawnMobj(x, y, ONFLOORZ, j);
    }
    W_ReleaseLumpNum(lump + ML_THINGS);
    return put;
}

// Key switches (2026-12-18, the user's: simple obstacles): a line whose special (the
// map's own, from LINEDEFS) lowers a floor or runs a lift, by switch (S1/SR), tagged to a
// sector holding one of the map's keys (this skill, single player) on a floor more than
// 24 above the switch's front side, at most RL_KEYSW_NEAR from the line's middle.
#define RL_KEYSW_NEAR 384

static boolean RL_KeySwitchSpecial(int s)
{
    // S1: lower floor 23, 102, 71 (fast); lift 21, 122. SR: lower 45, 60, 70; lift 62, 123.
    return s == 23 || s == 102 || s == 71 || s == 21 || s == 122
           || s == 45 || s == 60 || s == 70 || s == 62 || s == 123;
}

// Each key switch put back as the map has it: its special and its front side's
// textures (a used switch's swapped back, its button timer dropped), its tagged
// sectors' floors (any mover on them stopped). Marks them in rl_keysw.
static void RL_KeySwitchReset(void)
{
    const maplinedef_t *ml;
    const mapsidedef_t *ms;
    const mapsector_t *msec;
    const mapthing_t *mt;
    int lump, nl, nt, i, j, k, bit;

    free(rl_keysw);
    free(rl_keysw_kx);
    free(rl_keysw_ky);
    rl_keysw = NULL;
    rl_keysw_kx = rl_keysw_ky = NULL;
    rl_keysw_n = 0;
    if (maplumpinfo == NULL || (lump = W_CheckNumForName(maplumpinfo->name)) < 0)
        return;
    nl = W_LumpLength(lump + ML_LINEDEFS) / sizeof(maplinedef_t);
    if (nl != numlines)
        return;
    rl_keysw = calloc(numlines, 1);
    rl_keysw_kx = calloc(numlines, sizeof(fixed_t));
    rl_keysw_ky = calloc(numlines, sizeof(fixed_t));
    rl_keysw_n = numlines;
    ml = W_CacheLumpNum(lump + ML_LINEDEFS, PU_STATIC);
    ms = W_CacheLumpNum(lump + ML_SIDEDEFS, PU_STATIC);
    msec = W_CacheLumpNum(lump + ML_SECTORS, PU_STATIC);
    mt = W_CacheLumpNum(lump + ML_THINGS, PU_STATIC);
    nt = W_LumpLength(lump + ML_THINGS) / sizeof(mapthing_t);
    bit = gameskill == sk_baby ? 1 : gameskill == sk_nightmare ? 4 : 1 << (gameskill - 1);
    for (i = 0; i < numlines; i++)
    {
        line_t *li = &lines[i];
        int special = SHORT(ml[i].special), tag = SHORT(ml[i].tag);
        double mx = (li->v1->x + li->v2->x) / 2.0 / FRACUNIT, my = (li->v1->y + li->v2->y) / 2.0 / FRACUNIT;
        boolean found = false;
        if (!RL_KeySwitchSpecial(special) || tag == 0 || li->frontsector == NULL)
            continue;
        for (k = 0; k < nt && !found; k++)
        {
            int type = SHORT(mt[k].type), opt = SHORT(mt[k].options);
            fixed_t x = SHORT(mt[k].x) << FRACBITS, y = SHORT(mt[k].y) << FRACBITS;
            sector_t *ks;
            double dx, dy;
            for (j = 0; j < NUMMOBJTYPES; j++)
                if (mobjinfo[j].doomednum == type)
                    break;
            if (j == NUMMOBJTYPES || !RL_IsKey(j) || !(opt & bit) || (opt & 16))
                continue;
            ks = R_PointInSubsector(x, y)->sector;
            dx = x / (double) FRACUNIT - mx;
            dy = y / (double) FRACUNIT - my;
            if (ks->tag != tag || dx * dx + dy * dy > (double) RL_KEYSW_NEAR * RL_KEYSW_NEAR
                || (SHORT(msec[ks - sectors].floorheight) << FRACBITS) - li->frontsector->floorheight <= 24 * FRACUNIT)
                continue;
            found = true;
            rl_keysw_kx[i] = x;
            rl_keysw_ky[i] = y;
        }
        if (!found)
            continue;
        rl_keysw[i] = 1;
        li->special = special;
        if (li->sidenum[0] >= 0 && li->sidenum[0] < numsides)
        {
            side_t *sd = &sides[li->sidenum[0]];
            const mapsidedef_t *m = &ms[li->sidenum[0]];
            int tt = R_CheckTextureNumForName(m->toptexture), bt = R_CheckTextureNumForName(m->bottomtexture),
                mt2 = R_CheckTextureNumForName(m->midtexture);   // as P_LoadSideDefs; a name not found left as is
            if (tt >= 0) sd->toptexture = tt;
            if (bt >= 0) sd->bottomtexture = bt;
            if (mt2 >= 0) sd->midtexture = mt2;
        }
        for (j = 0; j < MAXBUTTONS; j++)
            if (buttonlist[j].line == li)
                memset(&buttonlist[j], 0, sizeof(buttonlist[j]));
        for (j = 0; j < numsectors; j++)
        {
            sector_t *s = &sectors[j];
            if (s->tag != tag)
                continue;
            if (s->specialdata != NULL)
            {
                P_RemoveThinker((thinker_t *) s->specialdata);
                s->specialdata = NULL;
            }
            s->floorheight = SHORT(msec[j].floorheight) << FRACBITS;
            P_ChangeSector(s, false);
        }
    }
    W_ReleaseLumpNum(lump + ML_LINEDEFS);
    W_ReleaseLumpNum(lump + ML_SIDEDEFS);
    W_ReleaseLumpNum(lump + ML_SECTORS);
    W_ReleaseLumpNum(lump + ML_THINGS);
}

static boolean RL_SpotDecorOk(const mobj_t *th)
{
    return (th->flags & MF_SOLID) && !(th->flags & (MF_SHOOTABLE | MF_SPECIAL | MF_COUNTKILL | MF_NOSECTOR
                                                     | MF_MISSILE | MF_RLHIDDEN | MF_RLPRACTICE))
           && th->player == NULL && th->height >= 16 * FRACUNIT;
}

// Corpse scenes (2026-12-19, the user's: dead monsters of the map's own kinds, not
// to be shot): SPOT CORPSE draws one of the map's monster spawns (each spawn alike,
// so a kind by how many the map has; kinds that leave no corpse -- lost souls, pain
// elementals -- skipped) and lays that kind's corpse where it stands, in its last
// death frame, as P_KillMobj leaves a body: no kill counted, no loot dropped. The
// corpse is a practice thing, removed by the next SPOT of any kind.
static mobj_t *rl_corpse;

// A kind's last death frame (tics -1), S_NULL when its death ends in nothing.
static statenum_t RL_CorpseState(mobjtype_t type)
{
    statenum_t s = mobjinfo[type].deathstate;
    int k;
    for (k = 0; k < 64 && s != S_NULL; k++)
    {
        if (states[s].tics == -1)
            return s;
        s = states[s].nextstate;
    }
    return S_NULL;
}

static boolean RL_SpotCorpseOk(const mobj_t *th)
{
    return (mobjinfo[th->type].flags & MF_COUNTKILL) && !(th->flags & MF_RLPRACTICE) && th->player == NULL
           && RL_CorpseState(th->type) != S_NULL;
}

static void RL_CorpseClear(void)
{
    thinker_t *th;
    if (rl_corpse == NULL)
        return;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
        if ((mobj_t *) th == rl_corpse && th->function.acp1 == (actionf_p1) P_MobjThinker
            && (rl_corpse->flags & MF_RLPRACTICE))
        {
            P_RemoveMobj(rl_corpse);
            break;
        }
    rl_corpse = NULL;
}

static mobj_t *RL_CorpseSpawn(mobjtype_t type, fixed_t x, fixed_t y)
{
    mobj_t *c = P_SpawnMobj(x, y, ONFLOORZ, type);
    c->flags &= ~(MF_SHOOTABLE | MF_FLOAT | MF_SKULLFLY | MF_SOLID | MF_COUNTKILL);
    c->flags |= MF_CORPSE | MF_DROPOFF | MF_RLPRACTICE;
    c->height >>= 2;
    c->health = 0;
    P_SetMobjState(c, RL_CorpseState(type));
    return c;
}

// Up to 8 spots base + n * d + t * side (d min..max, side within +-spread),
// each walked straight to (ex, ey); the first that fits: teleported there,
// facing (ax, ay) +- jitter. *dist the d.
static boolean RL_SpotPlace(player_t *p, double bx, double by, double nx, double ny, double tx, double ty,
                            double spread, double ex, double ey, double ax, double ay,
                            int min_dist, int max_dist, int jitter, unsigned *r, int *dist)
{
    mobj_t *mo = p->mo;
    int k;
    for (k = 0; k < 8; k++)
    {
        double d = min_dist + (double) (RL_SpotRand(r) % (unsigned) (max_dist - min_dist + 1));
        double side = ((double) (RL_SpotRand(r) % 1001) / 500.0 - 1.0) * spread;
        double sx = bx + nx * d + tx * side, sy = by + ny * d + ty * side, steps, t;
        fixed_t f, prev;
        boolean ok = true;
        if (!RL_Stand(mo, (fixed_t) (sx * FRACUNIT), (fixed_t) (sy * FRACUNIT), &prev)
            || RL_HurtFloor(R_PointInSubsector((fixed_t) (sx * FRACUNIT), (fixed_t) (sy * FRACUNIT))->sector))
            continue;
        steps = ceil(sqrt((ex - sx) * (ex - sx) + (ey - sy) * (ey - sy)) / 16);
        for (t = 1; t <= steps && ok; t++)
        {
            double px = sx + (ex - sx) * t / steps, py = sy + (ey - sy) * t / steps;
            ok = RL_Stand(mo, (fixed_t) (px * FRACUNIT), (fixed_t) (py * FRACUNIT), &f)
                 && f - prev <= 24 * FRACUNIT && prev - f <= 24 * FRACUNIT;
            prev = f;
        }
        if (!ok || !P_TeleportMove(mo, (fixed_t) (sx * FRACUNIT), (fixed_t) (sy * FRACUNIT)))
            continue;
        mo->z = mo->floorz;
        mo->momx = mo->momy = mo->momz = 0;
        p->viewz = mo->z + p->viewheight;
        mo->angle = R_PointToAngle2(mo->x, mo->y, (fixed_t) (ax * FRACUNIT), (fixed_t) (ay * FRACUNIT))
                    + (angle_t) ((int64_t) ((int) (RL_SpotRand(r) % (unsigned) (2 * jitter + 1)) - jitter)
                                 * (ANG90 / 90));
        *dist = (int) d;
        return true;
    }
    return false;
}

#if 0   // KEYSWITCH's key-in-sight rule, dropped 2026-12-18 (the pillar hides its key from the switch)
// KEYSWITCH: a key lying at (x, y) in sight of mo.
static boolean RL_KeyInSight(mobj_t *mo, fixed_t x, fixed_t y)
{
    thinker_t *th;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *k = (mobj_t *) th;
        if (th->function.acp1 == (actionf_p1) P_MobjThinker && RL_IsKey(k->type)
            && abs(k->x - x) < 8 * FRACUNIT && abs(k->y - y) < 8 * FRACUNIT)
            return P_CheckSight(mo, k);
    }
    return false;
}
#endif

boolean RL_Spot(int kind, unsigned seed, int min_dist, int max_dist, int jitter)
{
    player_t *p = &players[consoleplayer];
    mobj_t *mo = p->mo;
    unsigned r = seed * 2654435761u + 1;
    int count = 0, i, dist = 0, n, pickup, nput = 0;
    mobj_t *put[16];
    boolean done = false;

    // if (mo == NULL || gamestate != GS_LEVEL || max_dist < min_dist || kind < 0 || kind > RL_SPOT_FENCE)   (before KEY)
    if (mo == NULL || gamestate != GS_LEVEL || max_dist < min_dist || kind < 0 || kind >= RL_SPOT_KINDS)
        return false;
    RL_CorpseClear();               // the last corpse scene's body (2026-12-19)
    // if (kind == RL_SPOT_KEY)   (before KEYSWITCH, 2026-12-18)
    if (kind == RL_SPOT_KEYSWITCH)
        RL_KeySwitchReset();        // the floors up first, so the keys put back sit on them
    if (kind == RL_SPOT_KEY || kind == RL_SPOT_KEYSWITCH)
        nput = RL_KeysReset(p, put, 16);
    // The spot checks (P_CheckPosition) touch what they cross: no pickups while
    // they run (2026-12-18, the key scenes; a pickup on the way was taken before).
    pickup = mo->flags & MF_PICKUP;
    mo->flags &= ~MF_PICKUP;
    // if (kind == RL_SPOT_DECOR)   (before KEY, 2026-12-18)
    // if (kind == RL_SPOT_DECOR || kind == RL_SPOT_KEY)   (before CORPSE, 2026-12-19)
    if (kind == RL_SPOT_DECOR || kind == RL_SPOT_KEY || kind == RL_SPOT_CORPSE)
    {
        thinker_t *th;
        mobj_t **cand;
        n = 0;
        for (th = thinkercap.next; th != &thinkercap; th = th->next)
            n++;
        cand = malloc((n > 0 ? n : 1) * sizeof(mobj_t *));
        for (th = thinkercap.next; th != &thinkercap; th = th->next)
            // if (th->function.acp1 == (actionf_p1) P_MobjThinker && RL_SpotDecorOk((mobj_t *) th))   (before KEY)
            if (th->function.acp1 == (actionf_p1) P_MobjThinker
                && (kind == RL_SPOT_KEY ? RL_IsKey(((mobj_t *) th)->type) && (((mobj_t *) th)->flags & MF_SPECIAL)
                    : kind == RL_SPOT_CORPSE ? RL_SpotCorpseOk((mobj_t *) th)
                    : RL_SpotDecorOk((mobj_t *) th)))
                cand[count++] = (mobj_t *) th;
        for (i = count - 1; i > 0; i--)
        {
            int j = RL_SpotRand(&r) % (unsigned) (i + 1);
            mobj_t *t = cand[i];
            cand[i] = cand[j];
            cand[j] = t;
        }
        for (i = 0; i < count && !done; i++)
        {
            mobj_t *t = cand[i];
            double cx = t->x / (double) FRACUNIT, cy = t->y / (double) FRACUNIT;
            // double rad = (t->radius + mo->radius) / (double) FRACUNIT + 4;   (before KEY)
            double rad = kind == RL_SPOT_KEY ? 0 : (t->radius + mo->radius) / (double) FRACUNIT + 4;   // a key: from its middle
            int a;
            for (a = 0; a < 4 && !done; a++)
            {
                double ang = (RL_SpotRand(&r) % 3600) * M_PI / 1800.0, nx = cos(ang), ny = sin(ang);
                if (RL_SpotPlace(p, cx + nx * rad, cy + ny * rad, nx, ny, -ny, nx, 0,
                                 cx + nx * rad, cy + ny * rad, cx, cy, min_dist, max_dist, jitter, &r, &dist))
                {
                    if (!P_CheckSight(mo, t))
                        continue;           // moved, but out of sight: try on (the next spot moves again)
                    if (kind == RL_SPOT_CORPSE)
                        rl_corpse = RL_CorpseSpawn(t->type, t->x, t->y);
                    RL_Emit("{\"event\":\"spot\",\"kind\":\"%s\",\"ok\":1,\"line\":-1,\"thing\":%d,"
                            "\"x\":%d,\"y\":%d,\"tx\":%d,\"ty\":%d,\"dist\":%d,\"n\":%d}",
                            rl_spot_names[kind], (int) t->type, mo->x >> FRACBITS, mo->y >> FRACBITS,
                            (int) cx, (int) cy, dist, count);
                    done = true;
                }
            }
        }
        free(cand);
    }
    else
    {
        int *cand = malloc((numlines > 0 ? numlines : 1) * sizeof(int));
        for (i = 0; i < numlines; i++)
            if (RL_SpotLineOk(&lines[i], kind))
                cand[count++] = i;
        for (i = count - 1; i > 0; i--)
        {
            int j = RL_SpotRand(&r) % (unsigned) (i + 1), t = cand[i];
            cand[i] = cand[j];
            cand[j] = t;
        }
        for (i = 0; i < count && !done; i++)
        {
            line_t *li = &lines[cand[i]];
            double x1 = li->v1->x / (double) FRACUNIT, y1 = li->v1->y / (double) FRACUNIT;
            double x2 = li->v2->x / (double) FRACUNIT, y2 = li->v2->y / (double) FRACUNIT;
            double len = sqrt((x2 - x1) * (x2 - x1) + (y2 - y1) * (y2 - y1)), mx, my, tx, ty, nx, ny;
            sector_t *side;
            if (len < 16)
                continue;
            mx = (x1 + x2) / 2;
            my = (y1 + y2) / 2;
            tx = (x2 - x1) / len;
            ty = (y2 - y1) / len;
            nx = ty;                        // the front side is the line's right
            ny = -tx;
            side = li->frontsector;
            if (kind == RL_SPOT_HURT && RL_HurtFloor(side))
            {
                nx = -nx;                   // the safe side
                ny = -ny;
                side = li->backsector;
            }
            if (R_PointInSubsector((fixed_t) ((mx + nx * 8) * FRACUNIT), (fixed_t) ((my + ny * 8) * FRACUNIT))->sector
                != side)
                continue;
            // At most 24 to the side (len / 4 at first): with the facing on the middle,
            // a spot 44 out stays within USE reach (64) of it (2026-11-30).
            if (!RL_SpotPlace(p, mx, my, nx, ny, tx, ty, len / 4 < 24 ? len / 4 : 24, mx + nx * 20, my + ny * 20, mx, my,
                              min_dist, max_dist, jitter, &r, &dist))
                continue;
            // if (kind == RL_SPOT_KEYSWITCH && !RL_KeyInSight(...)) continue;   (dropped 2026-12-18: the key
            // on its pillar is hidden by the pillar's own edge from in front of the switch)
            if (kind == RL_SPOT_DOOROPEN)
                EV_VerticalDoor(li, mo);    // opening, as the player's own USE would
            // (kx, ky: KEYSWITCH's key, 2026-12-18; 0 for the other kinds)
            RL_Emit("{\"event\":\"spot\",\"kind\":\"%s\",\"ok\":1,\"line\":%d,\"thing\":-1,"
                    "\"x\":%d,\"y\":%d,\"tx\":%d,\"ty\":%d,\"dist\":%d,\"n\":%d,\"kx\":%d,\"ky\":%d}",
                    rl_spot_names[kind], cand[i], mo->x >> FRACBITS, mo->y >> FRACBITS,
                    (int) mx, (int) my, dist, count,
                    kind == RL_SPOT_KEYSWITCH ? rl_keysw_kx[cand[i]] >> FRACBITS : 0,
                    kind == RL_SPOT_KEYSWITCH ? rl_keysw_ky[cand[i]] >> FRACBITS : 0);
            done = true;
        }
        free(cand);
    }
    mo->flags |= pickup;
    if (!done)
        for (i = 0; i < nput; i++)
            P_RemoveMobj(put[i]);       // no spot: not left where the player may stand
    if (!done)
        RL_Emit("{\"event\":\"spot\",\"kind\":\"%s\",\"ok\":0,\"n\":%d}", rl_spot_names[kind], count);
    return done;
}

int RL_SpotKind(const char *name)
{
    int k;
    // for (k = 0; k < 7; k++)   (before KEY)
    for (k = 0; k < RL_SPOT_KINDS; k++)
        if (!strcasecmp(name, rl_spot_names[k]))
            return k;
    return -1;
}

void RL_EmitState(const char *why, int tics)
{
    char buf[3600];
    int len = 0;
    player_t *p = &players[consoleplayer];
    mobj_t *mo = p->mo;
    boolean level = (gamestate == GS_LEVEL && mo != NULL);
    int i, n;
    boolean first = true;
    static int pos_tic = -1000000;

    // -rlposlog (2026-12-22, the user's): the player's position once a game
    // second in the game log. The VLM greps the last 16 [POS] lines itself
    // at each consult -- the trajectory it deduces an escape waypoint
    // from. The driver does not handle it.
    if (rl_poslog && level && gametic - pos_tic >= 35)
    {
        pos_tic = gametic;
        printf("[POS] %d %d %d %d\n", gametic, (int) (mo->x >> FRACBITS),
               (int) (mo->y >> FRACBITS), RL_AngleDeg(mo->angle));
        fflush(stdout);
    }

#define RL_PUT(...) \
    do { \
        if (len < (int) sizeof(buf)) \
            len += snprintf(buf + len, sizeof(buf) - len, __VA_ARGS__); \
    } while (0)

    RL_PUT("{\"event\":\"%s\",\"gametic\":%d,\"tics\":%d,\"mode\":\"%s\","
           "\"episode\":%d,\"map\":%d,\"frame\":%u",
           why, gametic, tics, RL_ModeName(), gameepisode, gamemap,
           (unsigned) rl_frame_seq);
    if (level)
    {
        weapontype_t w = p->readyweapon;
        RL_PUT(",\"hp\":%d,\"dead\":%s,\"armor\":%d,"
               "\"x\":%d,\"y\":%d,\"z\":%d,\"angle\":%d,"
               "\"tp\":%d,\"tp_max\":%d,\"qlen\":%d,"
               "\"weapon\":%d,\"ammo\":%d,\"ammo_max\":%d,"
               "\"kills\":%d,\"sectors\":%d,\"rooms\":%d,\"sector\":%d",
               p->health,
               (p->playerstate == PST_DEAD || p->health <= 0) ? "true" : "false",
               D_EquippedDurabilitySum(p),
               mo->x >> FRACBITS, mo->y >> FRACBITS, mo->z >> FRACBITS,
               RL_AngleDeg(mo->angle),
               turnctrl.tp, turnctrl.tp_max, turnctrl.queue_len,
               (int) w, T_KitAmmo(w), T_KitMaxAmmo(w),
               p->killcount, T_VisitedCount(), RL_RoomsVisited(),
               mo->subsector ? (int) (mo->subsector->sector - sectors) : -1);
        // floor (2026-11-29): the floor under the player's body (floorz, the highest
        // under it) -- a drop of more than a step (24) in one tic is a fall off a
        // ledge, never a stair (each step at most 24) or a lift (at most 8 a tic).
        RL_PUT(",\"floor\":%d", mo->floorz >> FRACBITS);

        if (rl_fast_speed > 0)
            RL_PUT(",\"fast_tics\":%d", rl_fast_tics);

        // door_sectors (2026-11-17): how many of the visited sectors are
        // doors (RL_Passage), so the env pays a door crossing once: for
        // the room behind it, not for the door's own sector too.
        {
            int doors = 0;
            for (i = 0; i < numsectors; i++)
                if (RL_Passage(&sectors[i]) == RL_DOOR && T_SectorVisited(i))
                    doors++;
            RL_PUT(",\"door_sectors\":%d", doors);
        }
        {
            int wx, wy;
            if (D_WaypointGet(&wx, &wy))
                RL_PUT(",\"waypoint\":[%d,%d]", wx, wy);   // WAYPOINT set, not yet reached
            // if (T_GotoActive())
            //     RL_PUT(",\"goto\":true");   (2026-12-27 to 12-28: a walk withholds decisions again)
            if (D_WaypointGetNext(&wx, &wy))
                RL_PUT(",\"waypoint_next\":[%d,%d]", wx, wy);   // a route's next point, drawn (2026-11-30)
            if (RL_RouteGet(&wx, &wy))
                RL_PUT(",\"route\":[%d,%d]", wx, wy);      // WAYPOINTS: [current index, count]
        }

        // Key colours held, as a mask (1 blue, 2 yellow, 4 red): a
        // keycard and a skull key of one colour open the same doors.
        RL_PUT(",\"keys\":%d",
               ((p->cards[it_bluecard] || p->cards[it_blueskull]) ? 1 : 0)
               | ((p->cards[it_yellowcard] || p->cards[it_yellowskull]) ? 2 : 0)
               | ((p->cards[it_redcard] || p->cards[it_redskull]) ? 4 : 0));

        // Up to 9 targets from the turn controller's list (what the
        // player can see), in list order.
        RL_PUT(",\"targets\":[");
        n = T_NumTargets();
        if (n > 9)
            n = 9;
        for (i = 0; i < n; i++)
        {
            mobj_t *t = T_TargetMobj(i);
            int dist, rel;
            if (t == NULL)
                continue;
            dist = P_AproxDistance(t->x - mo->x, t->y - mo->y) >> FRACBITS;
            rel = RL_AngleDeg(R_PointToAngle2(mo->x, mo->y, t->x, t->y)
                              - mo->angle);
            if (rel > 180)
                rel -= 360;
            RL_PUT("%s{\"type\":%d,\"hp\":%d,\"dist\":%d,\"rel\":%d}",
                   first ? "" : ",", (int) t->type, t->health, dist, rel);
            first = false;
        }
        RL_PUT("]");

        // Reward shaping only (the policy never sees frontier_dist):
        // distance to the nearest exit line and to the nearest frontier
        // portal, in map units; -1 when there is none.
        {
            double px = mo->x / (double) FRACUNIT, py = mo->y / (double) FRACUNIT;
            double ex = -1, fr = -1;
            for (i = 0; i < numlines; i++)
            {
                const line_t *ld = &lines[i];
                if (RL_IsExitLine(ld))
                {
                    double d = RL_SegDist(px, py, ld);
                    if (ex < 0 || d < ex)
                        ex = d;
                }
                else if (RL_IsFrontier(ld))
                {
                    double d = RL_SegDist(px, py, ld);
                    if (fr < 0 || d < fr)
                        fr = d;
                }
            }
            RL_PUT(",\"exit_dist\":%d,\"frontier_dist\":%d",
                   ex < 0 ? -1 : (int) (ex + 0.5), fr < 0 ? -1 : (int) (fr + 0.5));
        }
        // portal_dist (2026-11-16): to the nearest portal of the player's
        // current sector (RL_IsPortalOf), -1 when it has none: the time
        // penalty's distance. Reward shaping only, like frontier_dist.
        // portal_rel (2026-11-16): the angle (degrees, -180..180, positive
        // to the left) from the player's facing to the closest point of
        // the nearest portal of the current sector into an unvisited
        // sector; left out when the sector has none. The env's look
        // reward. Reward shaping only.
        // Doors first (2026-11-17): both go by the portals through a door
        // or onto a lift (RL_PassagePortal) when the sector has one of the
        // kind asked for, by all its portals otherwise.
        {
            double px = mo->x / (double) FRACUNIT, py = mo->y / (double) FRACUNIT;
            double pd[2] = { -1, -1 }, ud[2] = { -1, -1 };   // [0] all, [1] doors
            const line_t *uline[2] = { NULL, NULL };
            int k;
            sector_t *s = mo->subsector ? mo->subsector->sector : NULL;
            if (s != NULL)
                for (i = 0; i < s->linecount; i++)
                {
                    const line_t *ld = s->lines[i];
                    const sector_t *other;
                    double d;
                    if (!RL_IsPortalOf(ld, s))
                        continue;
                    d = RL_SegDist(px, py, ld);
                    other = ld->frontsector == s ? ld->backsector : ld->frontsector;
                    for (k = 0; k < 2; k++)
                    {
                        if (k == 1 && !RL_PassagePortal(ld))
                            continue;
                        if (pd[k] < 0 || d < pd[k])
                            pd[k] = d;
                        if (!T_SectorVisited(other - sectors) && (ud[k] < 0 || d < ud[k]))
                        {
                            ud[k] = d;
                            uline[k] = ld;
                        }
                    }
                }
            k = pd[1] >= 0 ? 1 : 0;
            RL_PUT(",\"portal_dist\":%d", pd[k] < 0 ? -1 : (int) (pd[k] + 0.5));
            uline[0] = uline[1] != NULL ? uline[1] : uline[0];
            if (uline[0] != NULL)
            {
                double cx, cy, rel;
                RL_SegClosest(px, py, uline[0], &cx, &cy);
                rel = atan2(cy - py, cx - px) * 180.0 / M_PI - RL_AngleDeg(mo->angle);
                while (rel > 180.0)
                    rel -= 360.0;
                while (rel <= -180.0)
                    rel += 360.0;
                RL_PUT(",\"portal_rel\":%d", (int) (rel < 0 ? rel - 0.5 : rel + 0.5));
            }
        }
        {
            // wall_use also when the wall straight ahead is itself a
            // usable line in reach: approached at a slant, a door's
            // closest point can lie more than 45 degrees off the facing.
            int wd = RL_WallDist(mo);
            boolean use = (rl_wall_special && wd >= 0 && wd <= 64) || RL_WallUse(mo);
            RL_PUT(",\"wall_dist\":%d,\"look_dist\":%d,\"wall_use\":%s", wd, rl_look_dist, use ? "true" : "false");
            // wall_line (2026-11-17): that wall's line index, for the
            // env's once-per-wall USE reward.
            if (wd >= 0)
                RL_PUT(",\"wall_line\":%d", rl_wall_line);
        }
        if (rlenv && T_InExplore())
        {
            // path_dist / path_rel (2026-11-17): see RL_PathQuery.
            int rel = 0;
            boolean rel_ok;
            int pdist = RL_PathQuery(mo, &rel, &rel_ok);
            RL_PUT(",\"path_dist\":%d", pdist);
            if (rel_ok)
                RL_PUT(",\"path_rel\":%d", rel);
            if (rl_ahead_ok)
                RL_PUT(",\"path_ahead\":[%d,%d]", rl_ahead_x, rl_ahead_y);
        }

        // CONSULT triggers (SPEC.md §5.3). monstervis: a living monster
        // on screen (line of sight, within the 90-degree view) while exploring -- enemies are frozen in
        // explore and an acquisition starts combat at once, so it has
        // not acquired the player (barrels are targets but never count).
        // backpack_full: a pickup failed on a full backpack within the
        // last 4 s (the message's lifetime); 2026-12-11: whether or not a
        // 1x1 item would still fit (an item too big for the gaps failed too).
        {
            boolean vis = false;
            if (T_InExplore())
            {
                n = T_NumTargets();
                for (i = 0; i < n && !vis; i++)
                {
                    mobj_t *t = T_TargetMobj(i);
                    int rel;
                    if (t == NULL || !(t->flags & MF_COUNTKILL) || t->health <= 0)
                        continue;
                    // On screen: within the 90-degree view (the target
                    // list is line of sight in every direction).
                    rel = RL_AngleDeg(R_PointToAngle2(mo->x, mo->y, t->x, t->y)
                                      - mo->angle);
                    vis = rel <= 45 || rel >= 315;
                }
            }
            RL_PUT(",\"monstervis\":%s,\"backpack_full\":%s,\"bp_count\":%d",
                   vis ? "true" : "false",
                   // (gametic - rl_bpfull_tic < 4 * TICRATE && D_BackpackFull(p))   (until 2026-12-11)
                   gametic - rl_bpfull_tic < 4 * TICRATE ? "true" : "false",
                   p->diablo_bp_count);
        }
        // hp_max and hunted (2026-11-19, the env's frontier save checks):
        // hunted is a living monster in the player's sector whose target
        // is the player.
        {
            thinker_t *th;
            boolean hunted = false;
            for (th = thinkercap.next; th != &thinkercap && !hunted; th = th->next)
            {
                mobj_t *m;
                if (th->function.acp1 != (actionf_p1) P_MobjThinker)
                    continue;
                m = (mobj_t *) th;
                hunted = m->player == NULL && m->health > 0 && m->target == mo
                         && !(m->flags & MF_RLHIDDEN)
                         && ((m->flags & MF_COUNTKILL) || m->type == MT_SKULL)
                         && m->subsector->sector == mo->subsector->sector;
            }
            RL_PUT(",\"hp_max\":%d,\"hunted\":%s", D_MaxHealth(p),
                   hunted ? "true" : "false");
            // hurt_floor (2026-11-25): the player's sector has a damaging floor
            // (nukage, lava, slime; RL_HurtFloor). hurt_trapped (the frontier save
            // check, the same day): on one with no way off it (RL_HurtTrapped) --
            // a portal goal can end a rollout the tic it steps into a pit.
            RL_PUT(",\"hurt_floor\":%s,\"hurt_trapped\":%s", RL_HurtFloor(mo->subsector->sector) ? "true" : "false",
                   RL_HurtTrapped(mo) ? "true" : "false");
            // hurt_dist (2026-12-16, the threat head's floor ramp): map units to the
            // nearest damaging floor's edge, 0 on one, -1 none within RL_HURT_DIST_MAX.
            RL_PUT(",\"hurt_dist\":%d", RL_HurtDist(mo));
        }
        // foe_dist (2026-11-20, the env's range reward): map units to the
        // nearest living monster in line of sight, in any direction (behind
        // the player too: turning away no longer ends the range accounting;
        // within the 90-degree view before), woken or not, -1 when none.
        // foe_rel (2026-11-27, the env's range reward: approaching pays only facing the
        // monster): that monster's angle from the facing, degrees, -180..180, positive left.
        {
            int best;
            mobj_t *foe = RL_NearestFoe(mo, &best);
            RL_PUT(",\"foe_dist\":%d", best);
            if (foe != NULL)
            {
                int rel = RL_AngleDeg(R_PointToAngle2(mo->x, mo->y, foe->x, foe->y) - mo->angle);
                RL_PUT(",\"foe_rel\":%d", rel > 180 ? rel - 360 : rel);
                // foe_awake (2026-12-14, the env's range_out): it has a target (woken).
                RL_PUT(",\"foe_awake\":%s", foe->target != NULL ? "true" : "false");
            }
        }
        // reload (2026-12-14, the env's reload_back): the ready weapon can't fire
        // (an empty magazine reloading, or no rocket charges); wbusy: its sprite
        // is not in its ready state (firing, reloading, raising).
        RL_PUT(",\"reload\":%s,\"wbusy\":%s", T_KitCanFire(p->readyweapon) ? "false" : "true",
               p->psprites[ps_weapon].state == &states[weaponinfo[p->readyweapon].readystate] ? "false" : "true");
        // near_foes (2026-12-14, the env's reload_back): [x, y] of each living
        // monster within RL_NEAR_FOES_R map units of the player (2D, through
        // walls too), at most RL_NEAR_FOES.
        {
            thinker_t *th;
            int n = 0;
            RL_PUT(",\"near_foes\":[");
            for (th = thinkercap.next; th != &thinkercap && n < RL_NEAR_FOES; th = th->next)
            {
                mobj_t *m;
                if (th->function.acp1 != (actionf_p1) P_MobjThinker)
                    continue;
                m = (mobj_t *) th;
                if (m->player != NULL || m->health <= 0
                    || (m->flags & (MF_RLHIDDEN | MF_RLPRACTICE))
                    || !((m->flags & MF_COUNTKILL) || m->type == MT_SKULL)
                    || P_AproxDistance(m->x - mo->x, m->y - mo->y) > RL_NEAR_FOES_R * FRACUNIT)
                    continue;
                RL_PUT("%s[%d,%d]", n ? "," : "", m->x >> FRACBITS, m->y >> FRACBITS);
                n++;
            }
            RL_PUT("]");
        }
        // view_foe_dist / view_foe_fence / fence_dist (2026-12-13, the fence-depth
        // probe): the nearest monster in sight within 40 degrees of the facing
        // (-1 none) and whether the sight line to it crosses a see-through fence;
        // the distance along the facing to the first fence before a wall (-1 none).
        {
            int vd;
            mobj_t *vf = RL_ViewFoe(mo, &vd);
            RL_PUT(",\"view_foe_dist\":%d,\"view_foe_fence\":%s,\"fence_dist\":%d", vd,
                   vf != NULL && RL_CrossesFence(mo, vf) ? "true" : "false", RL_FenceDist(mo));
            // view_foe_rel (2026-12-16, the policy's threat head): that monster's angle
            // from the facing, degrees, -40..40, positive left.
            if (vf != NULL)
            {
                int rel = RL_AngleDeg(R_PointToAngle2(mo->x, mo->y, vf->x, vf->y) - mo->angle);
                RL_PUT(",\"view_foe_rel\":%d", rel > 180 ? rel - 360 : rel);
            }
        }
        // attack_age (2026-11-20, the env's combat test for its turn
        // penalty): tics since a monster last began an attack on the
        // player (RL_MonsterAttack), -1 when none has on this level.
        {
            RL_PUT(",\"attack_age\":%d", rl_attack_tic < 0 ? -1 : gametic - rl_attack_tic);
            // drill_high (2026-12-18): a HIGH drill's monsters spawned high, and not.
            if (rl_drill && rl_drill_high != 0)
                RL_PUT(",\"drill_high\":[%d,%d]", rl_high_n[0], rl_high_n[1]);
        }
        // aim_on (2026-11-21, the env's aim reward): a hitscan shot now would
        // be aimed at a living monster -- P_BulletSlope's three autoaim probes
        // (the facing, then 1<<26 either side, 1024 units), the first thing
        // they find being a monster (a barrel or wall in front: false).
        // Pistol and chaingun (2026-11-23): the facing probe only. The side
        // probes only set the slope for a spread shot (their 1<<26 is the
        // spread's), and a single bullet flies along the facing, so a side
        // probe's monster was a near miss; the shotguns' pellet cones keep all three.
        // Fists and chainsaw (2026-11-24): the facing probe at their reach
        // (A_Punch MELEERANGE, A_Saw MELEERANGE+1), so a monster out of reach is off.
        // Every weapon (2026-11-27): the facing probe alone -- the shotguns'
        // side probes counted a monster about 5.6 degrees off the centre as on.
        {
            mobj_t *saved = linetarget;
            // The probes moved to RL_AimProbe (2026-11-27).
            // mobj_t *aimed = RL_AimProbe(p);   (before 2026-11-27)
            boolean ray = RL_AimProbe(p, true) != NULL;
            mobj_t *aimed = RL_AimProbe(p, false);
            boolean on = aimed != NULL;
            linetarget = aimed;
            // aim_streak (2026-11-22, the env's track reward): consecutive tics
            // the probes found this same monster; anything else in the way (a
            // wall, another monster) or a skipped tic restarts it. The pointer
            // is only compared, never dereferenced.
            if (gametic != rl_track_tic)
            {
                if (on && linetarget == rl_track_mo && gametic == rl_track_tic + 1)
                    rl_track_n++;
                else
                    rl_track_n = on ? 1 : 0;
                rl_track_mo = on ? linetarget : NULL;
                rl_track_tic = gametic;
            }
            linetarget = saved;
            RL_PUT(",\"aim_on\":%s", on ? "true" : "false");
            RL_PUT(",\"aim_streak\":%d", rl_track_n);
            // aim_dz (2026-12-18): the aimed monster's middle above the player's
            // eye (viewz), map units; autoaim finds monsters well off the screen's
            // centre row, so the frame shows them above or below the crosshair.
            if (aimed != NULL)
                RL_PUT(",\"aim_dz\":%d", (aimed->z + aimed->height / 2 - p->viewz) >> FRACBITS);
            // aim_ray (2026-11-27, the env's melee aim): the facing ray finds a
            // living monster within 1024 units, in reach or not (aim_on with a gun).
            RL_PUT(",\"aim_ray\":%s", ray ? "true" : "false");
        }
        // automap: the map is on screen (Tab or the driver's MAP); the
        // env's forced map glances check it before sending MAP.
        RL_PUT(",\"automap\":%s,\"forced_map\":%s", automapactive ? "true" : "false",
               T_ForcedMapFrame() ? "true" : "false");
        // inventory (2026-12-03): the character screen is open; the farm's driver
        // closes one the VLM left open before the policy drives on.
        RL_PUT(",\"inventory\":%s", D_UIIsOpen() ? "true" : "false");
    }
    RL_PUT("}");
#undef RL_PUT

    if (len >= (int) sizeof(buf))
        len = (int) sizeof(buf) - 1;
    buf[len] = '\0';
    RL_Emit("%s", buf);
}

// ------------------------------------------------------------------
// Mechanism use reporting (see d_rlenv.h). RL_UseBegin snapshots which
// sectors already have an active special; RL_UseEnd reports the ones
// that gained one during the use, plus the switch lines flipped.
// ------------------------------------------------------------------
#define RL_USE_MAX_LINES 16

static byte *rl_use_busy = NULL;   // per sector: specialdata set at RL_UseBegin
static signed char *rl_use_dir = NULL;   // per sector: its door mover's direction at RL_UseBegin, -2 none
static int rl_use_busy_cap = 0;

// The direction of a door sector's vertical-door mover (1 opening, 0 open and
// waiting, -1 closing, 2 initial wait), -2 when it has none (specialdata can
// be a lift's or floor's mover: checked by its thinker).
static int RL_DoorDir(sector_t *sec)
{
    thinker_t *th = sec->specialdata;
    if (th == NULL || th->function.acp1 != (actionf_p1) T_VerticalDoor)
        return -2;
    return ((vldoor_t *) th)->direction;
}
static boolean rl_using = false;
static int rl_use_lines[RL_USE_MAX_LINES];
static int rl_use_nlines = 0;

void RL_UseBegin(void)
{
    int i;

    if (!rldrive || numsectors <= 0)
        return;
    if (rl_use_busy_cap < numsectors)
    {
        free(rl_use_busy);
        free(rl_use_dir);
        rl_use_busy = malloc(numsectors);
        rl_use_dir = malloc(numsectors);
        rl_use_busy_cap = rl_use_busy && rl_use_dir ? numsectors : 0;
        if (rl_use_busy_cap == 0)
            return;
    }
    for (i = 0; i < numsectors; i++)
    {
        rl_use_busy[i] = sectors[i].specialdata != NULL;
        rl_use_dir[i] = (signed char) RL_DoorDir(&sectors[i]);
    }
    rl_use_nlines = 0;
    rl_using = true;
}

void RL_NoteSwitch(int line)
{
    mobj_t *mo = players[consoleplayer].mo;
    // A switch use in the game log (2026-12-21, the user's): sightings were
    // logged but uses were not, so the VLM read a gate opening and the
    // policy walking inside as a diversion and kept routing back to the
    // thrown switch. Player position only, as the sighting lines.
    printf("[SWITCH] used: player at (%d, %d)\n",
           mo ? (int) (mo->x >> FRACBITS) : 0,
           mo ? (int) (mo->y >> FRACBITS) : 0);
    fflush(stdout);
    if (rl_using && rl_use_nlines < RL_USE_MAX_LINES)
        rl_use_lines[rl_use_nlines++] = line;
}

void RL_UseEnd(void)
{
    char buf[2048];
    int len, i, nsec = 0, nshut = 0;

    if (!rl_using)
        return;
    rl_using = false;
    // shut (2026-11-29): doors this use sent closing that were opening or open
    // (vanilla: a USE on such a door reverses it) -- the env's mechanism penalty.
    for (i = 0; i < numsectors; i++)
        if (rl_use_dir[i] >= 0 && RL_DoorDir(&sectors[i]) == -1)
            nshut++;
    len = snprintf(buf, sizeof(buf), "{\"event\":\"use\",\"sectors\":[");
    for (i = 0; i < numsectors; i++)
    {
        if (rl_use_busy[i] || sectors[i].specialdata == NULL)
            continue;
        if (len < (int) sizeof(buf) - 64)
            len += snprintf(buf + len, sizeof(buf) - len, "%s%d", nsec ? "," : "", i);
        nsec++;
    }
    if (nsec == 0 && rl_use_nlines == 0 && nshut == 0)
        return;                     // the use did nothing
    len += snprintf(buf + len, sizeof(buf) - len, "],\"lines\":[");
    for (i = 0; i < rl_use_nlines; i++)
        len += snprintf(buf + len, sizeof(buf) - len, "%s%d", i ? "," : "", rl_use_lines[i]);
    // doors (2026-11-24): the sectors set moving that are doors (RL_Passage);
    // closed: those of them fully shut when it began (the door has not moved yet
    // this tic), the env's per-opening door reward.
    {
        int pass, n;
        for (pass = 0; pass < 2; pass++)
        {
            len += snprintf(buf + len, sizeof(buf) - len, pass ? "],\"closed\":[" : "],\"doors\":[");
            for (i = 0, n = 0; i < numsectors && len < (int) sizeof(buf) - 64; i++)
                if (!rl_use_busy[i] && sectors[i].specialdata != NULL && RL_Passage(&sectors[i]) == RL_DOOR
                    && (!pass || sectors[i].ceilingheight <= sectors[i].floorheight))
                    len += snprintf(buf + len, sizeof(buf) - len, "%s%d", n++ ? "," : "", i);
        }
    }
    len += snprintf(buf + len, sizeof(buf) - len, "],\"shut\":[");
    for (i = 0, nshut = 0; i < numsectors && len < (int) sizeof(buf) - 64; i++)
        if (rl_use_dir[i] >= 0 && RL_DoorDir(&sectors[i]) == -1)
            len += snprintf(buf + len, sizeof(buf) - len, "%s%d", nshut++ ? "," : "", i);
    snprintf(buf + len, sizeof(buf) - len, "],\"gametic\":%d}", gametic);
    RL_Emit("%s", buf);
}


void RL_NotePickup(const char *kind, int hp, boolean practice, int tier)
{
    if (tier >= 0)
        RL_Emit("{\"event\":\"pickup\",\"kind\":\"%s\",\"hp\":%d,\"practice\":%s,\"tier\":%d,\"gametic\":%d}",
                kind, hp, practice ? "true" : "false", tier, gametic);
    else
        RL_Emit("{\"event\":\"pickup\",\"kind\":\"%s\",\"hp\":%d,\"practice\":%s,\"gametic\":%d}",
                kind, hp, practice ? "true" : "false", gametic);
}


// ---------------------------------------------------------------------
// CONSULT practice monsters and the CONSULT command (see d_rlenv.h).
// ---------------------------------------------------------------------

#define RL_SPAWN_MAX     1              // one at a time (4 before 2026-11-17)
#define RL_SPAWN_LIFE    (5 * TICRATE)  // removed this long after spawning
#define RL_SPAWN_TRIES   16             // directions tried, all in view
#define RL_SPAWN_NEAR    128            // spawn distance range, map units
#define RL_SPAWN_FAR     384            // 640 before 2026-11-17: too small at 128x80

#define RL_ITEM_LIFE     (10 * TICRATE)
#define RL_ITEM_NEAR     64
#define RL_ITEM_FAR      256            // farther, an item is a speck at 128x80
#define RL_ITEM_VIEW     40             // degrees off the facing: on screen (90-degree view)

static int rl_spawn_period = -1;        // -rlspawn; -1 unparsed, 0 off
static int rl_item_period = -1;         // -rlitems; -1 unparsed, 0 off
static mobj_t *rl_item;                 // the live practice item
static int rl_item_age;
static uint32_t rl_spawn_rng = 1;
static mobj_t *rl_spawned[RL_SPAWN_MAX];
static int rl_spawned_age[RL_SPAWN_MAX];
static boolean rl_spawn_purge;          // level set up: remove practice monsters from a save
// static boolean rl_drill;   (DRILL ON, 2026-11-20: declared at the top since 2026-12-18)
#define RL_DRILL_MAX     10             // the proj drill's (2026-11-23); the others keep 1
static mobj_t *rl_drill_mo[RL_DRILL_MAX];   // the drill's live monsters (one, a single pointer, before 2026-11-23)
static int rl_drill_lost[RL_DRILL_MAX];     // tics each has had no line of sight to the player
static int rl_drill_wait[RL_DRILL_MAX];     // tics left of each slot's pause after a kill
static int rl_drill_n = 1;              // monsters kept: 1, the proj drill's RL_DRILL_MAX
static int rl_drill_aim;                // DRILL ON AIM <pct> (2026-11-22): the aim drill, the player's damage % to its monster (0: the combat drill); the proj drill's too
static boolean rl_drill_proj;           // DRILL ON PROJ <pct> (2026-11-23): the proj drill
static int rl_drill_self;               // DRILL ON PROJ <pct> <self>: the player's damage % to itself
static int rl_drill_hp = 1;             // DRILL ON AIM / PROJ ... HP <mult> (2026-11-28): drill monsters' HP multiplier
static int rl_drill_php = 1;            // ... PLAYERHP <mult> (2026-11-28): the player's max HP multiplier
static int rl_php_cmd = 1;              // PLAYERHP <mult> on its own (2026-12-04): the same outside a drill
static mobj_t *rl_php_mo;               // the player body last filled to it (a respawn is a new one)
static boolean rl_drill_still;          // DRILL ON AIM <pct> STILL (2026-11-27): the melee drill's monsters stand where they spawn
static int rl_drill_ambush = -1;        // DRILL ON AIM ... AMBUSH (2026-12-16): the slot of its one ambush monster, -1 none
static int rl_ambush_wait[2] = { 175, 525 };   // ... AMBUSH <first lo> <first hi> <lo> <hi>: tics before the next one after a kill
#define RL_DRILL_NEAR    320            // 192 before 2026-11-20 (further: more time to line up)
#define RL_DRILL_FAR     768            // 512 before (closer: more pressure), 768 at first
#define RL_DRILL_PAUSE   0              // after a kill: no monster for 0..70 tics, 0-2 s (2026-11-20;
#define RL_DRILL_PAUSE_X 176            // 0..175 tics, 0-5 s (late 2026-11-22; 71, 0-2 s, before; 35..105 at first), so the drill also shows an empty screen
#define RL_DRILL_VIEW    20
#define RL_AIM_NEAR      128            // the aim drill's (2026-11-22): any map's start, small rooms too
#define RL_AIM_VIEW      40             // anywhere on screen (the view is 90 degrees)
#define RL_STILL_NEAR    70             // the melee (STILL) drill's (2026-11-27; RL_AIM_NEAR..RL_DRILL_FAR before; 64-128 at first): just out of
#define RL_STILL_FAR     140            // melee reach (MELEERANGE) to about twice it, measured to the monster's near edge
#define RL_PROJ_NEAR     384            // the proj drill's (2026-11-23): far, any direction, in sight
#define RL_PROJ_FAR      1280
#define RL_PROJ_N        5              // the proj drill's monsters (RL_DRILL_MAX, 10, at first)
#define RL_PROJ_VIEW     180
#define RL_DRILL_TRIES   24
#define RL_AMBUSH_SIDE   90             // the ambush monster (2026-12-16): 90..180 degrees off the facing, either side,
#define RL_AMBUSH_WAIT   TICRATE        // RL_DRILL_NEAR..RL_DRILL_FAR out; no room there: tried again a second later
#define RL_HIGH_TRIES    4              // HIGH (2026-12-18): this many times RL_DRILL_TRIES for an elevated spot, then any spot
#define RL_DRILL_LOST    (10 * TICRATE) // no line of sight this long (stuck): replaced (2026-11-21; off screen
                                        // for 1 s, then 3 s, before -- turning away made it vanish)
static boolean RL_TryDrillSpawn(mobj_t *pmo, int slot);
static int RL_AmbushWait(const int *range);
static int rl_items_cmd = -1;           // ITEMS <period> (2026-11-20): -1 the launch flag's
static int rl_items_unique = -1;        // ITEMS' unique share, percent; -1 the default (25)

static uint32_t RL_SpawnRand(void)
{
    rl_spawn_rng = rl_spawn_rng * 1664525u + 1013904223u;
    return rl_spawn_rng >> 8;
}

void RL_SpawnSeed(int n)
{
    rl_spawn_rng = 0x9e3779b9u ^ (uint32_t) n;
    RL_SpawnRand();
}

// Player projectiles in flight (RL_ProjSpawn), each with the monsters it
// has damaged; cleared at every level setup (a LOAD sets the level up too),
// so a freed mobj's address never matches.
#define RL_MAXPROJ 32
#define RL_PROJVICT 16
static struct
{
    mobj_t *mo;
    int n;
    int fired;                       // gametic it was spawned on (proj_end's fired)
    int self;                        // it hurt its own shooter (proj_end's self, 2026-11-23)
    mobj_t *vict[RL_PROJVICT];
} rl_proj[RL_MAXPROJ];

void RL_LevelSetup(void)
{
    memset(rl_spawned, 0, sizeof(rl_spawned));
    rl_item = NULL;
    rl_passage_dirty = true;
    rl_graph_dirty = true;
    RL_RouteClear();         // a route belongs to its level (the waypoint is cleared too)
    rl_spawn_purge = true;   // a LOAD unarchives the save's mobjs after this
    rl_drill = false;        // a LOAD ends a drill: the env sends DRILL ON again
    rl_drill_aim = 0;
    rl_drill_proj = false;
    rl_drill_still = false;
    rl_drill_n = 1;
    rl_drill_ambush = -1;
    rl_items_cmd = -1;       // and ITEMS: back to the launch flag's
    rl_items_unique = -1;
    memset(rl_drill_mo, 0, sizeof(rl_drill_mo));
    rl_attack_tic = -1;      // no attack yet on this level (or loaded save)
    rl_track_mo = NULL;      // its mobjs are freed
    rl_track_n = 0;
    rl_track_tic = -1;
    memset(rl_proj, 0, sizeof(rl_proj));   // projectiles in flight: freed with the level
}

// A tracked pointer is used only after finding it in the thinker list
// (a removed mobj's memory may already be gone or reused).
static boolean RL_IsLive(mobj_t *mo)
{
    thinker_t *th;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
        if (th == &mo->thinker)
            return th->function.acp1 == (actionf_p1) P_MobjThinker;
    return false;
}

// Any live practice monster (or item) in the level, tracked or not: a
// spawn waits for none, so there is only ever one of each.
static boolean RL_PracticeExists(boolean monster)
{
    thinker_t *th;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *mo = (mobj_t *) th;
        if (th->function.acp1 == (actionf_p1) P_MobjThinker
            && (mo->flags & MF_RLPRACTICE) && mo->health > 0
            && !!(mo->flags & MF_COUNTKILL) == monster)
            return true;
    }
    return false;
}

static int RL_SpawnedIndex(mobj_t *mo)
{
    int i;
    for (i = 0; i < RL_SPAWN_MAX; i++)
        if (rl_spawned[i] == mo)
            return i;
    return -1;
}

static boolean RL_TrySpawn(mobj_t *pmo)
{
    static const mobjtype_t types[] = { MT_POSSESSED, MT_SHOTGUY, MT_TROOP, MT_SERGEANT };
    int slot, attempt;

    for (slot = 0; slot < RL_SPAWN_MAX && rl_spawned[slot] != NULL; slot++)
        ;
    if (slot == RL_SPAWN_MAX)
        return false;
    // RL_SPAWN_TRIES directions within 30 degrees of the view, so the
    // monster is always on screen: one beside or behind the player is
    // never a sighting, and WALK refuses to move with a monster within
    // 192 units, seen or not. A point that is blocked or out of sight is
    // walked back toward the player, down to RL_SPAWN_NEAR units, before
    // trying the next direction; no room in view, no spawn this time.
    for (attempt = 0; attempt < RL_SPAWN_TRIES; attempt++)
    {
        int dist = RL_SPAWN_NEAR + (int) (RL_SpawnRand() % (RL_SPAWN_FAR - RL_SPAWN_NEAR + 1));
        int deg = (int) (RL_SpawnRand() % 61) - 30;
        angle_t an = pmo->angle + (angle_t) ((int64_t) deg * (ANG90 / 90));
        mobjtype_t type = types[RL_SpawnRand() % (sizeof(types) / sizeof(types[0]))];

        for (; dist >= RL_SPAWN_NEAR; dist = dist * 3 / 4)
        {
            fixed_t x = pmo->x + dist * finecosine[an >> ANGLETOFINESHIFT];
            fixed_t y = pmo->y + dist * finesine[an >> ANGLETOFINESHIFT];
            mobj_t *mo = P_SpawnMobj(x, y, ONFLOORZ, type);

            if (!P_CheckPosition(mo, x, y) || !P_CheckSight(pmo, mo)
                || mo->subsector->sector->ceilingheight - mo->floorz < mo->height)
            {
                P_RemoveMobj(mo);
                continue;
            }
            mo->angle = R_PointToAngle2(pmo->x, pmo->y, x, y);  // back to the player
            mo->flags |= MF_AMBUSH | MF_RLPRACTICE;              // deaf; practice
            rl_spawned[slot] = mo;
            rl_spawned_age[slot] = 0;
            printf("[RL] spawned type %d at (%d,%d), %d units, %d deg\n",
                   (int) type, x >> FRACBITS, y >> FRACBITS, dist, deg);
            T_RefreshTargets();
            return true;
        }
    }
    return false;
}

// A practice item (see d_rlenv.h): a random Diablo item valid at this
// difficulty, from the private RNG. Uniques a quarter of the time
// (2026-11-17): a unique pickup is a CONSULT trigger, so it has to come
// up often enough to learn from.
static int RL_PracticeItemId(void)
{
    static const int base[NUM_TIERS] = { 30, 25, 10, 10, 25 };
    int weight[NUM_TIERS];
    int tier, i, n, pick, roll = (int) (RL_SpawnRand() % 100);

    // ITEMS' unique share (2026-11-20): uniques that percent, the other
    // tiers sharing the rest in their usual proportions.
    for (tier = 0; tier < NUM_TIERS; tier++)
        weight[tier] = rl_items_unique < 0 ? base[tier]
                     : tier == NUM_TIERS - 1 ? rl_items_unique
                     : base[tier] * (100 - rl_items_unique) / (100 - base[NUM_TIERS - 1]);

    for (tier = 0; tier < NUM_TIERS - 1 && roll >= weight[tier]; tier++)
        roll -= weight[tier];
    for (; tier >= 0; tier--)
    {
        for (i = n = 0; i < D_TierCount(tier); i++)
            if (D_GetItemDef(tier, i) && D_GetItemDef(tier, i)->diff_tier <= D_DifficultyTier())
                n++;
        if (n == 0)
            continue;
        pick = (int) (RL_SpawnRand() % (uint32_t) n);
        for (i = 0; i < D_TierCount(tier); i++)
            if (D_GetItemDef(tier, i) && D_GetItemDef(tier, i)->diff_tier <= D_DifficultyTier()
                && pick-- == 0)
                return D_MAKEITEM(tier, i);
    }
    return -1;
}

// The point of a portal the item path aims at: the closest point of the
// line, kept 24 units off its ends (not into a door jamb).
static void RL_PortalPoint(double px, double py, const line_t *ld, double *cx, double *cy)
{
    double ax = ld->v1->x / (double) FRACUNIT, ay = ld->v1->y / (double) FRACUNIT;
    double bx = ld->v2->x / (double) FRACUNIT, by = ld->v2->y / (double) FRACUNIT;
    double dx = bx - ax, dy = by - ay, len = sqrt(dx * dx + dy * dy), t = 0.5, m;
    if (len > 0)
    {
        m = len > 48 ? 24 / len : 0.5;
        t = ((px - ax) * dx + (py - ay) * dy) / (len * len);
        t = t < m ? m : t > 1 - m ? 1 - m : t;
    }
    *cx = ax + t * dx;
    *cy = ay + t * dy;
}

// On the way to a portal and in view (2026-11-17): the item goes on the
// straight line from the player to a portal of the current sector, when
// that portal point is within RL_ITEM_VIEW degrees of the facing (so the
// item is on screen), 64..RL_ITEM_FAR units away, in line of sight and
// on a floor within a step of the player's. The portals are tried in
// order -- unvisited doors and lifts, other unvisited portals, visited
// doors and lifts, other visited portals; nearest first in each -- until
// the item fits. None fits: no spawn this time.
#define RL_ITEM_PORTALS 64
typedef struct
{
    double x, y, d;
    int rank;               // 0 unvisited door, 1 unvisited, 2 visited door, 3 visited
} rl_portal_t;

static boolean RL_PlaceItem(mobj_t *pmo, const rl_portal_t *pt, int id)
{
    int far = (int) pt->d - 16, dist;       // short of the portal line
    if (far > RL_ITEM_FAR)
        far = RL_ITEM_FAR;
    dist = RL_ITEM_NEAR + (int) (RL_SpawnRand() % (uint32_t) (far - RL_ITEM_NEAR + 1));
    for (; dist >= RL_ITEM_NEAR; dist = dist * 3 / 4)
    {
        double px = pmo->x / (double) FRACUNIT, py = pmo->y / (double) FRACUNIT;
        fixed_t x = pmo->x + (fixed_t) ((pt->x - px) / pt->d * dist * FRACUNIT);
        fixed_t y = pmo->y + (fixed_t) ((pt->y - py) / pt->d * dist * FRACUNIT);
        mobj_t *mo = P_SpawnDiabloLootAt(x, y, id);

        if (!P_CheckPosition(mo, x, y) || !P_CheckSight(pmo, mo)
            || abs(mo->floorz - pmo->floorz) > 24 * FRACUNIT)
        {
            P_RemoveMobj(mo);
            continue;
        }
        mo->flags |= MF_RLPRACTICE;
        rl_item = mo;
        rl_item_age = 0;
        printf("[RL] practice item %d at (%d,%d), %d units toward a%s portal %d units off\n",
               id, x >> FRACBITS, y >> FRACBITS, dist, pt->rank < 2 ? "n unvisited" : " visited",
               (int) pt->d);
        RL_Emit("{\"event\":\"item\",\"x\":%d,\"y\":%d,\"gametic\":%d}",
                x >> FRACBITS, y >> FRACBITS, gametic);
        return true;
    }
    return false;
}

static void RL_TrySpawnItem(mobj_t *pmo)
{
    sector_t *sec = pmo->subsector ? pmo->subsector->sector : NULL;
    double px = pmo->x / (double) FRACUNIT, py = pmo->y / (double) FRACUNIT;
    rl_portal_t pts[RL_ITEM_PORTALS], tmp;
    int i, j, n = 0, id;

    if (sec == NULL)
        return;
    for (i = 0; i < sec->linecount && n < RL_ITEM_PORTALS; i++)
    {
        const line_t *ld = sec->lines[i];
        const sector_t *other;
        double cx, cy, d, rel;
        if (!RL_IsPortalOf(ld, sec))
            continue;
        RL_PortalPoint(px, py, ld, &cx, &cy);
        d = sqrt((cx - px) * (cx - px) + (cy - py) * (cy - py));
        if (d < RL_ITEM_NEAR + 16)
            continue;                       // at the portal already
        rel = atan2(cy - py, cx - px) * 180.0 / M_PI - RL_AngleDeg(pmo->angle);
        while (rel > 180.0)
            rel -= 360.0;
        while (rel <= -180.0)
            rel += 360.0;
        if (rel < -RL_ITEM_VIEW || rel > RL_ITEM_VIEW)
            continue;                       // off screen
        other = ld->frontsector == sec ? ld->backsector : ld->frontsector;
        pts[n].x = cx;
        pts[n].y = cy;
        pts[n].d = d;
        pts[n].rank = (T_SectorVisited(other - sectors) ? 2 : 0) + (RL_PassagePortal(ld) ? 0 : 1);
        n++;
    }
    // By rank, then nearest (insertion sort: a sector has few portals).
    for (i = 1; i < n; i++)
        for (j = i; j > 0 && (pts[j].rank < pts[j - 1].rank
                              || (pts[j].rank == pts[j - 1].rank && pts[j].d < pts[j - 1].d)); j--)
        {
            tmp = pts[j];
            pts[j] = pts[j - 1];
            pts[j - 1] = tmp;
        }
    if ((id = RL_PracticeItemId()) < 0)
        return;
    // On the way to the waypoint first (2026-11-20, the waypoint drill),
    // when it is on screen and far enough for an item short of it.
    {
        int wx, wy;
        if (D_WaypointGet(&wx, &wy))
        {
            rl_portal_t w;
            double rel = atan2(wy - py, wx - px) * 180.0 / M_PI - RL_AngleDeg(pmo->angle);
            while (rel > 180.0)
                rel -= 360.0;
            while (rel <= -180.0)
                rel += 360.0;
            w.x = wx;
            w.y = wy;
            w.d = sqrt((wx - px) * (wx - px) + (wy - py) * (wy - py));
            w.rank = 0;
            if (rel >= -RL_ITEM_VIEW && rel <= RL_ITEM_VIEW && w.d >= RL_ITEM_NEAR + 16
                && RL_PlaceItem(pmo, &w, id))
                return;
        }
    }
    for (i = 0; i < n; i++)
        if (RL_PlaceItem(pmo, &pts[i], id))
            return;
}

void RL_MoveTick(void)
{
    mobj_t *mo = players[consoleplayer].mo;

    if (rl_fast_speed < 0)
    {
        int p = M_CheckParmWithArgs("-rlfast", 1);
        rl_fast_speed = (rlenv && p > 0) ? atoi(myargv[p + 1]) : 0;
        if (rl_fast_speed < 0)
            rl_fast_speed = 0;
    }
    if (rl_fast_speed == 0 || mo == NULL)
    {
        rl_move_mo = NULL;
        return;
    }
    // Only tic-to-tic movement of the same mobj counts (a LOAD or level
    // change makes a new one; a skipped tic leaves a gap).
    if (mo == rl_move_mo && rl_move_tic == gametic - 1)
    {
        double dx = (double) (mo->x - rl_move_x) / FRACUNIT;
        double dy = (double) (mo->y - rl_move_y) / FRACUNIT;
        double d2 = dx * dx + dy * dy;
        if (d2 >= (double) rl_fast_speed * rl_fast_speed && d2 <= 64.0 * 64.0)
            rl_fast_tics++;
    }
    rl_move_mo = mo;
    rl_move_x = mo->x;
    rl_move_y = mo->y;
    rl_move_tic = gametic;
}

void RL_DecisionMade(void)
{
    rl_fast_tics = 0;
}

void RL_SpawnTick(void)
{
    player_t *pl = &players[consoleplayer];
    int i, live = 0;

    if (rl_spawn_period < 0)
    {
        int p = M_CheckParmWithArgs("-rlspawn", 1);
        rl_spawn_period = (rldrive && p > 0) ? atoi(myargv[p + 1]) : 0;
        if (rl_spawn_period < 0)
            rl_spawn_period = 0;
    }
    if (rl_item_period < 0)
    {
        int p = M_CheckParmWithArgs("-rlitems", 1);
        rl_item_period = (rldrive && p > 0) ? atoi(myargv[p + 1]) : 0;
        if (rl_item_period < 0)
            rl_item_period = 0;
    }
    // A level was just set up (a LOAD included): practice monsters and
    // items in the loaded save have lost their timers -- remove them, so
    // a start state never carries one.
    if (rl_spawn_purge && rldrive && gamestate == GS_LEVEL)
    {
        thinker_t *th;
        int purged = 0;
        rl_spawn_purge = false;
        for (th = thinkercap.next; th != &thinkercap; th = th->next)
        {
            mobj_t *mo = (mobj_t *) th;
            if (th->function.acp1 == (actionf_p1) P_MobjThinker
                && (mo->flags & MF_RLPRACTICE) && mo->health > 0)
            {
                P_RemoveMobj(mo);
                purged++;
            }
        }
        if (purged > 0)
        {
            printf("[RL] removed %d practice monster(s)/item(s) from the loaded save\n", purged);
            T_RefreshTargets();
        }
    }

    if (gamestate != GS_LEVEL || pl->mo == NULL || pl->health <= 0 || !T_InExplore())
        return;

    if (rl_item != NULL && !RL_IsLive(rl_item))
        rl_item = NULL;                     // picked up
    if (rl_item != NULL && ++rl_item_age >= RL_ITEM_LIFE)
    {
        printf("[RL] practice item removed (lifetime)\n");
        P_RemoveMobj(rl_item);
        rl_item = NULL;
    }
    {
        int period = rl_items_cmd >= 0 ? rl_items_cmd : rl_item_period;
        if (period > 0 && rl_item == NULL && !D_BackpackFull(pl)
            && RL_SpawnRand() % (uint32_t) period == 0 && !RL_PracticeExists(false))
            RL_TrySpawnItem(pl->mo);
    }

    // The drill's PLAYERHP (2026-11-28): a new player body starts at the raised max.
    // if (rl_drill && rl_drill_php > 1 && pl->mo != rl_php_mo)   (the drill's alone until 2026-12-04)
    if (RL_PlayerHpMult() > 1 && pl->mo != rl_php_mo)
    {
        pl->health = pl->mo->health = D_MaxHealth(pl);
        rl_php_mo = pl->mo;
    }

    // Each of the drill's rl_drill_n slots in turn (2026-11-23; one before).
    for (i = 0; rl_drill && i < rl_drill_n; i++)
    {
        if (rl_drill_mo[i] != NULL && (!RL_IsLive(rl_drill_mo[i]) || rl_drill_mo[i]->health <= 0))
        {
            rl_drill_mo[i] = NULL;           // killed: a short pause before the next
            rl_drill_wait[i] = RL_DRILL_PAUSE + (int) (RL_SpawnRand() % RL_DRILL_PAUSE_X);
            if (i == rl_drill_ambush)        // the ambush monster's longer one (2026-12-16)
                rl_drill_wait[i] = RL_AmbushWait(rl_ambush_wait);
        }
        if (rl_drill_mo[i] != NULL)
        {
            // Replaced only when stuck: no line of sight to the player for
            // RL_DRILL_LOST (facing away never removes it: 2026-11-21).
            mobj_t *m = rl_drill_mo[i], *pmo = pl->mo;
            boolean seen = P_CheckSight(pmo, m);
            rl_drill_lost[i] = seen ? 0 : rl_drill_lost[i] + 1;
            if (rl_drill_lost[i] >= RL_DRILL_LOST)
            {
                P_RemoveMobj(m);
                rl_drill_mo[i] = NULL;
                if (i == rl_drill_ambush)
                    rl_drill_wait[i] = RL_AmbushWait(rl_ambush_wait);
                T_RefreshTargets();
            }
        }
        if (rl_drill_mo[i] == NULL && rl_drill_wait[i] > 0)
            rl_drill_wait[i]--;
        // else if (rl_drill_mo[i] == NULL)
        //     RL_TryDrillSpawn(pl->mo, i);   (before the ambush monster, 2026-12-16)
        else if (rl_drill_mo[i] == NULL && !RL_TryDrillSpawn(pl->mo, i) && i == rl_drill_ambush)
            rl_drill_wait[i] = RL_AMBUSH_WAIT;     // no room behind the player: not in front instead
    }

    if (rl_spawn_period == 0)
        return;

    // Forget dead or vanished ones; remove those past their lifetime.
    for (i = 0; i < RL_SPAWN_MAX; i++)
    {
        mobj_t *mo = rl_spawned[i];
        if (mo == NULL)
            continue;
        if (!RL_IsLive(mo) || mo->health <= 0)
        {
            rl_spawned[i] = NULL;
            continue;
        }
        if (++rl_spawned_age[i] >= RL_SPAWN_LIFE)
        {
            printf("[RL] practice monster removed (lifetime)\n");
            P_RemoveMobj(mo);
            rl_spawned[i] = NULL;
            T_RefreshTargets();
            continue;
        }
        live++;
    }
    if (live == 0 && RL_SpawnRand() % (uint32_t) rl_spawn_period == 0 && !RL_PracticeExists(true))
        RL_TrySpawn(pl->mo);
}

// HIGH (2026-12-18): mo's floor at least dz units above pmo's (dz > 0) or -dz below
// (dz < 0), and a shot's autoaim from pmo (P_AimLineAttack toward it) finding mo itself.
static boolean RL_HighOk(mobj_t *pmo, mobj_t *mo, int dz)
{
    mobj_t *saved = linetarget;
    fixed_t h = mo->floorz - pmo->floorz;
    boolean hit;
    fixed_t d;
    if (dz > 0 ? h < dz * FRACUNIT : h > dz * FRACUNIT)
        return false;
    d = P_AproxDistance(mo->x - pmo->x, mo->y - pmo->y) + 64 * FRACUNIT;
    P_AimLineAttack(pmo, R_PointToAngle2(pmo->x, pmo->y, mo->x, mo->y), d);
    hit = linetarget == mo;
    linetarget = saved;
    return hit;
}

// HIGHSPOT <seed> <min> <max> <dz> (-rlenv, 2026-12-18, the user's: the aim and proj
// drills' elevation shooting): the player teleported to a random subsector's middle
// looking at another's floor at least dz units above (dz > 0) or -dz below, min..max units off,
// where a test monster is autoaim's target (RL_HighOk); facing it, RL_HIGH_JITTER
// degrees either way. A highspot event, ok 0 (and the player back) when none is found.
#define RL_HIGH_SPOTS    400
#define RL_HIGH_LOOKS    24
#define RL_HIGH_JITTER   15

static void RL_SubsectorMid(int s, fixed_t *x, fixed_t *y)
{
    const subsector_t *ss = &subsectors[s];
    int64_t sx = 0, sy = 0;
    int i;
    for (i = 0; i < ss->numlines; i++)
    {
        sx += segs[ss->firstline + i].v1->x;
        sy += segs[ss->firstline + i].v1->y;
    }
    *x = ss->numlines > 0 ? (fixed_t) (sx / ss->numlines) : 0;
    *y = ss->numlines > 0 ? (fixed_t) (sy / ss->numlines) : 0;
}

boolean RL_HighSpot(unsigned seed, int min_dist, int max_dist, int dz)
{
    player_t *p = &players[consoleplayer];
    mobj_t *mo = p->mo;
    unsigned r = seed * 2654435761u + 7;
    fixed_t x0, y0, z0, f;
    angle_t a0;
    int i, j, pickup;

    if (mo == NULL || gamestate != GS_LEVEL || numsubsectors < 2 || max_dist < min_dist)
    {
        RL_Emit("{\"event\":\"highspot\",\"ok\":0}");
        return false;
    }
    x0 = mo->x; y0 = mo->y; z0 = mo->z; a0 = mo->angle;
    pickup = mo->flags & MF_PICKUP;
    mo->flags &= ~MF_PICKUP;
    for (i = 0; i < RL_HIGH_SPOTS; i++)
    {
        fixed_t ax, ay;
        RL_SubsectorMid((int) (RL_SpotRand(&r) % (unsigned) numsubsectors), &ax, &ay);
        if (!RL_Stand(mo, ax, ay, &f) || RL_HurtFloor(R_PointInSubsector(ax, ay)->sector)
            || !P_TeleportMove(mo, ax, ay))
            continue;
        mo->z = mo->floorz;
        p->viewz = mo->z + p->viewheight;
        for (j = 0; j < RL_HIGH_LOOKS; j++)
        {
            fixed_t bx, by, d;
            mobj_t *t;
            boolean ok;
            RL_SubsectorMid((int) (RL_SpotRand(&r) % (unsigned) numsubsectors), &bx, &by);
            d = P_AproxDistance(bx - ax, by - ay) >> FRACBITS;
            if (d < min_dist || d > max_dist)
                continue;
            t = P_SpawnMobj(bx, by, ONFLOORZ, MT_POSSESSED);
            ok = P_CheckPosition(t, bx, by) && t->subsector->sector->ceilingheight - t->floorz >= t->height
                 && P_CheckSight(mo, t) && RL_HighOk(mo, t, dz);
            P_RemoveMobj(t);
            if (!ok)
                continue;
            mo->angle = R_PointToAngle2(ax, ay, bx, by)
                        + (angle_t) ((int64_t) ((int) (RL_SpotRand(&r) % (2 * RL_HIGH_JITTER + 1)) - RL_HIGH_JITTER)
                                     * (ANG90 / 90));
            mo->momx = mo->momy = mo->momz = 0;
            mo->flags |= pickup;
            RL_Emit("{\"event\":\"highspot\",\"ok\":1,\"dist\":%d,\"dz\":%d,\"tries\":%d}", (int) d,
                    (int) ((R_PointInSubsector(bx, by)->sector->floorheight - mo->floorz) >> FRACBITS), i + 1);
            return true;
        }
    }
    P_TeleportMove(mo, x0, y0);
    mo->z = z0;
    mo->angle = a0;
    mo->momx = mo->momy = mo->momz = 0;
    p->viewz = mo->z + p->viewheight;
    mo->flags |= pickup;
    RL_Emit("{\"event\":\"highspot\",\"ok\":0}");
    return false;
}

// Combat drill (DRILL ON, -rlenv, 2026-11-20): one awake monster at a time,
// RL_DRILL_NEAR..RL_DRILL_FAR units ahead within RL_DRILL_VIEW degrees of
// the facing (on screen from the start), in sight, targeting the player and running its see state; a
// new one as soon as it dies. A normal monster, not a practice one: it
// fights, drops loot and counts as a kill.

static boolean RL_TryDrillSpawn(mobj_t *pmo, int slot)
{
    static const mobjtype_t types[] = { MT_POSSESSED, MT_SHOTGUY, MT_TROOP, MT_SERGEANT };
    int attempt;
    int near = rl_drill_proj ? RL_PROJ_NEAR : rl_drill_aim ? RL_AIM_NEAR : RL_DRILL_NEAR;
    int far = rl_drill_proj ? RL_PROJ_FAR : RL_DRILL_FAR;
    int view = rl_drill_proj ? RL_PROJ_VIEW : rl_drill_aim ? RL_AIM_VIEW : RL_DRILL_VIEW;

    boolean ambush = slot == rl_drill_ambush;
    // HIGH (2026-12-18): the first RL_HIGH_TRIES x RL_DRILL_TRIES attempts want a
    // spot rl_drill_high units above (or, negative, below) the player's floor that autoaim reaches.
    int high = ambush ? 0 : rl_drill_high;
    int tries = high != 0 ? (RL_HIGH_TRIES + 1) * RL_DRILL_TRIES : RL_DRILL_TRIES;

    if (ambush)
    {
        near = RL_DRILL_NEAR;
        far = RL_DRILL_FAR;
    }
    // for (attempt = 0; attempt < RL_DRILL_TRIES; attempt++)   (before HIGH, 2026-12-18)
    for (attempt = 0; attempt < tries; attempt++)
    {
        boolean want_high = high != 0 && attempt < RL_HIGH_TRIES * RL_DRILL_TRIES;
        int dist = near + (int) (RL_SpawnRand() % (far - near + 1));
        int deg = (int) (RL_SpawnRand() % (2 * view + 1)) - view;
        angle_t an;
        mobjtype_t type = types[RL_SpawnRand() % (sizeof(types) / sizeof(types[0]))];

        if (ambush)
        {
            // Behind the player (2026-12-16): 90..180 degrees off the facing, either side.
            deg = RL_AMBUSH_SIDE + (int) (RL_SpawnRand() % (180 - RL_AMBUSH_SIDE + 1));
            if (RL_SpawnRand() & 1)
                deg = -deg;
        }
        an = pmo->angle + (angle_t) ((int64_t) deg * (ANG90 / 90));
        if (rl_drill_still && !ambush)
        {
            // Melee reach is to the monster's box, so its radius goes on top:
            // the near edge lands RL_STILL_NEAR..RL_STILL_FAR units away, the centre that plus the radius.
            int r = mobjinfo[type].radius >> FRACBITS;
            dist = RL_STILL_NEAR + r + (int) (RL_SpawnRand() % (RL_STILL_FAR - RL_STILL_NEAR + 1));
            near = RL_STILL_NEAR + r;
        }

        for (; dist >= near; dist = dist * 3 / 4)
        {
            fixed_t x = pmo->x + dist * finecosine[an >> ANGLETOFINESHIFT];
            fixed_t y = pmo->y + dist * finesine[an >> ANGLETOFINESHIFT];
            mobj_t *mo = P_SpawnMobj(x, y, ONFLOORZ, type);

            if (!P_CheckPosition(mo, x, y) || !P_CheckSight(pmo, mo)
                || mo->subsector->sector->ceilingheight - mo->floorz < mo->height
                || (want_high && !RL_HighOk(pmo, mo, high)))
            {
                P_RemoveMobj(mo);
                continue;
            }
            mo->angle = R_PointToAngle2(x, y, pmo->x, pmo->y);   // facing the player
            mo->health *= rl_drill_hp;                            // DRILL ... HP <mult> (2026-11-28)
            mo->target = pmo;
            // Registered before its see state (2026-11-23): setting the state runs
            // A_Chase at once, whose RL_NoAttack check missed it (after, before):
            // the aim drill's monster could start an attack on its first tic.
            rl_drill_mo[slot] = mo;
            rl_drill_lost[slot] = 0;
            P_SetMobjState(mo, mo->info->seestate);
            if (rl_drill_n > 1)
                printf("[RL] drill monster %d spawned, %d units%s\n", slot, dist, ambush ? " (ambush)" : "");
            if (high != 0)
                rl_high_n[want_high ? 0 : 1]++;
            T_RefreshTargets();
            return true;
        }
    }
    return false;
}

void RL_MonsterAttack(mobj_t *actor)
{
    if (rldrive && actor->player == NULL && actor->target != NULL && actor->target->player != NULL
        && !(actor->flags & (MF_RLPRACTICE | MF_RLHIDDEN)))
        rl_attack_tic = gametic;
}

void RL_Items(int period, int unique)
{
    rl_items_cmd = period < 0 ? 0 : period;
    rl_items_unique = unique < 0 ? -1 : unique > 100 ? 100 : unique;
}

void RL_Drill(boolean on)
{
    rl_drill = on;
    memset(rl_drill_wait, 0, sizeof(rl_drill_wait));   // the first monsters at once
    rl_drill_aim = 0;        // DRILL ON AIM / PROJ set it after
    rl_drill_proj = false;
    rl_drill_still = false;  // DRILL ON AIM ... STILL sets it after
    rl_drill_hp = 1;         // ... HP <mult> sets it after
    rl_drill_php = 1;        // ... PLAYERHP <mult> sets it after
    rl_php_mo = NULL;
    rl_drill_n = 1;
    rl_drill_ambush = -1;    // ... AMBUSH sets it after
    rl_drill_high = 0;       // ... HIGH sets it after
    rl_high_n[0] = rl_high_n[1] = 0;
    if (!on)
    {
        // Its live monsters removed too (2026-11-30, the id drill's
        // scenes: one left standing would attack once no longer the drill's).
        int i;
        for (i = 0; i < RL_DRILL_MAX; i++)
            if (rl_drill_mo[i] != NULL && RL_IsLive(rl_drill_mo[i]))
                P_RemoveMobj(rl_drill_mo[i]);
        memset(rl_drill_mo, 0, sizeof(rl_drill_mo));
        T_RefreshTargets();
    }
}

// Aim drill (DRILL ON AIM <pct>, -rlenv, 2026-11-22): the combat drill's
// monster, but it never attacks (A_Chase skips its melee and missile checks:
// it still wakes, chases and strafes) and takes <pct>% of the player's damage
// (at least 1), so it lives long enough to track.
void RL_DrillAim(int pct)
{
    // rl_drill_aim = pct < 1 ? 1 : pct > 100 ? 100 : pct;   (before the proj drill's 100x)
    rl_drill_aim = pct < 1 ? 1 : pct > 10000 ? 10000 : pct;
}

// Proj drill (DRILL ON PROJ <pct> <self>, -rlenv, 2026-11-23): the aim drill's
// monsters (never attacking, <pct>% damage, up to 10000), RL_PROJ_N of them at once,
// RL_PROJ_NEAR..RL_PROJ_FAR units away in any direction, in sight; the
// player's own damage to itself (its rockets' splash) is <self>% (<pct>% before).
void RL_DrillProj(int pct, int self)
{
    RL_DrillAim(pct);
    rl_drill_self = self < 1 ? 1 : self > 100 ? 100 : self;
    rl_drill_proj = true;
    // rl_drill_n = RL_DRILL_MAX;
    rl_drill_n = RL_PROJ_N;
}

static boolean RL_IsDrillMo(mobj_t *mo)
{
    int i;
    for (i = 0; mo != NULL && i < rl_drill_n; i++)
        if (rl_drill_mo[i] == mo)
            return true;
    return false;
}

// The drill's ambush monster (DRILL ON AIM ... AMBUSH, 2026-12-16), the one drill monster that attacks.
static boolean RL_IsAmbushMo(mobj_t *mo)
{
    return mo != NULL && rl_drill_ambush >= 0 && rl_drill_mo[rl_drill_ambush] == mo;
}

boolean RL_NoAttack(mobj_t *actor)
{
    // return rl_drill && rl_drill_aim && actor != NULL && actor == rl_drill_mo;   (one monster, before 2026-11-23)
    // return rl_drill && rl_drill_aim && RL_IsDrillMo(actor);   (before the ambush monster, 2026-12-16)
    return rl_drill && rl_drill_aim && RL_IsDrillMo(actor) && !RL_IsAmbushMo(actor);
}

// DRILL ON AIM ... AMBUSH [first lo] [first hi] [lo] [hi] (-rlenv, 2026-12-16): one
// more slot, its monster spawned behind the player (RL_AMBUSH_SIDE..180 degrees off
// the facing, where there is room), and the only drill monster that attacks or walks
// under STILL. The first comes first lo..first hi tics in, each next lo..hi tics after
// the last one died (or was replaced, out of sight), so the others get fought between.
static int RL_AmbushWait(const int *range)
{
    int lo = range[0] < 0 ? 0 : range[0], hi = range[1] < lo ? lo : range[1];
    return lo + (int) (RL_SpawnRand() % (unsigned) (hi - lo + 1));
}

void RL_DrillAmbushSet(boolean on, int first_lo, int first_hi, int lo, int hi)
{
    int first[2] = { first_lo, first_hi };
    if (!on || rl_drill_n >= RL_DRILL_MAX)
        return;
    rl_ambush_wait[0] = lo;
    rl_ambush_wait[1] = hi;
    rl_drill_ambush = rl_drill_n++;
    rl_drill_wait[rl_drill_ambush] = RL_AmbushWait(first);
}

// DRILL ON AIM <pct> STILL (-rlenv, 2026-11-27, the melee drill): its monsters
// never walk (A_Chase returns before moving them, RL_DrillStill), so the player
// has to close in; momentum still moves them (a punch knocks one back).
void RL_DrillStillSet(boolean on)
{
    rl_drill_still = on;
}

// DRILL ON AIM ... GROUP <n> (-rlenv, 2026-12-18, the user's: groups of monsters):
// n monsters at once (1..RL_DRILL_MAX - 1, the ambush slot's room kept), each slot its own
// spawn ahead (the aim drill's reach and view) and its own pause after a kill. Set
// before AMBUSH, whose slot comes after them.
void RL_DrillGroupSet(int n)
{
    rl_drill_n = n < 1 ? 1 : n > RL_DRILL_MAX - 1 ? RL_DRILL_MAX - 1 : n;
}

// DRILL ON AIM / PROJ ... HIGH <dz> (-rlenv, 2026-12-18): the drill's monsters (the
// ambush one aside) want a spot dz units above the player (dz > 0) or -dz below
// (RL_TryDrillSpawn); 0 off.
void RL_DrillHighSet(int dz)
{
    rl_drill_high = dz < -1024 ? -1024 : dz > 1024 ? 1024 : dz;
}

boolean RL_DrillStill(mobj_t *actor)
{
    // return rl_drill && rl_drill_aim && rl_drill_still && RL_IsDrillMo(actor);   (before the ambush monster, 2026-12-16)
    return rl_drill && rl_drill_aim && rl_drill_still && RL_IsDrillMo(actor) && !RL_IsAmbushMo(actor);
}

int RL_DrillDamage(mobj_t *target, int damage)
{
    if (!rl_drill || !rl_drill_aim || !RL_IsDrillMo(target) || damage <= 0)
        return damage;
    damage = damage * rl_drill_aim / 100;
    return damage < 1 ? 1 : damage;
}

// DRILL ON AIM / PROJ ... HP <mult> (2026-11-28): drill monsters spawn with
// mult x their HP (1..100), so the player's damage stays the game's own
// (a pct below 100 cut it before) and a monster still lives long enough to track.
void RL_DrillHpSet(int mult)
{
    rl_drill_hp = mult < 1 ? 1 : mult > 100 ? 100 : mult;
}

int RL_DrillHpMult(mobj_t *mo)
{
    return rl_drill && RL_IsDrillMo(mo) ? rl_drill_hp : 1;
}

// ... PLAYERHP <mult> (2026-11-28, the proj drill's, in place of cutting the
// player's damage to itself): D_MaxHealth is mult x while the drill runs, and the
// drill ticker fills each player body (the start, every respawn) to it once.
void RL_DrillPlayerHpSet(int mult)
{
    rl_drill_php = mult < 1 ? 1 : mult > 100 ? 100 : mult;
    rl_php_mo = NULL;
}

int RL_PlayerHpMult(void)
{
    // return rl_drill ? rl_drill_php : 1;   (until 2026-12-04)
    return rl_drill ? rl_drill_php : rl_php_cmd;
}

// PLAYERHP <mult> (2026-12-04, the waypoint drill's damaging floors): the
// player's max HP x mult outside a drill, the body filled to it once (the
// start, every respawn); 1 off. A drill's own PLAYERHP wins while it runs.
void RL_PlayerHpCmd(int mult)
{
    rl_php_cmd = mult < 1 ? 1 : mult > 100 ? 100 : mult;
    rl_php_mo = NULL;
}

int RL_DrillSelfDamage(int damage)
{
    if (!rl_drill || !rl_drill_proj || damage <= 0)
        return damage;
    // damage = damage * rl_drill_aim / 100;   (the monsters' pct, before)
    damage = damage * rl_drill_self / 100;
    return damage < 1 ? 1 : damage;
}

// OPENSPACE [samples] (-rlenv, 2026-11-23): how open the player's
// surroundings are, for picking the proj drill's maps -- the share of
// DRILLDIST (-rlenv, 2026-11-23): each live drill monster's distance to the
// player, map units, as a "drilldist" event (the proj drill maps' crowd test).
void RL_DrillDist(void)
{
    char buf[256];
    int i, len = 0;
    mobj_t *pmo = players[consoleplayer].mo;
    buf[0] = 0;
    for (i = 0; pmo != NULL && i < rl_drill_n; i++)
    {
        mobj_t *mo = rl_drill_mo[i];
        if (mo == NULL || mo->health <= 0)
            continue;
        len += snprintf(buf + len, sizeof(buf) - len, "%s%d", len ? "," : "",
                        P_AproxDistance(mo->x - pmo->x, mo->y - pmo->y) >> FRACBITS);
    }
    RL_Emit("{\"event\":\"drilldist\",\"d\":[%s],\"gametic\":%d}", buf, gametic);
}

// <samples> (default 1000) random points RL_PROJ_NEAR..RL_PROJ_FAR units
// away in any direction where a demon (the drill's widest) could stand in
// sight of the player, as an "openspace" event (ok of n).
void RL_OpenSpace(int samples)
{
    mobj_t *pmo = players[consoleplayer].mo;
    int k, ok = 0;

    if (pmo == NULL || gamestate != GS_LEVEL)
        return;
    for (k = 0; k < samples; k++)
    {
        int dist = RL_PROJ_NEAR + (int) (RL_SpawnRand() % (RL_PROJ_FAR - RL_PROJ_NEAR + 1));
        angle_t an = (angle_t) (RL_SpawnRand() % 360) * (ANG90 / 90);
        fixed_t x = pmo->x + dist * finecosine[an >> ANGLETOFINESHIFT];
        fixed_t y = pmo->y + dist * finesine[an >> ANGLETOFINESHIFT];
        mobj_t *mo = P_SpawnMobj(x, y, ONFLOORZ, MT_SERGEANT);

        if (P_CheckPosition(mo, x, y) && P_CheckSight(pmo, mo)
            && mo->subsector->sector->ceilingheight - mo->floorz >= mo->height)
            ok++;
        P_RemoveMobj(mo);
    }
    RL_Emit("{\"event\":\"openspace\",\"ok\":%d,\"n\":%d,\"gametic\":%d}", ok, samples, gametic);
}

boolean RL_PracticeAcquired(mobj_t *mo)
{
    int si;
    if (!(mo->flags & MF_RLPRACTICE))
        return false;
    si = RL_SpawnedIndex(mo);
    if (si >= 0)
        rl_spawned[si] = NULL;
    printf("[RL] practice monster acquired the player: removed\n");
    P_RemoveMobj(mo);   // only marks the thinker: the caller's thinker walk stays valid
    T_RefreshTargets(); // the target list may hold it
    return true;
}

int rl_player_hits = 0;

// inview (2026-11-20, the env's view reward): the living monsters inside
// the player's 90-degree view cone, any distance, line of sight or not (one
// behind a pillar or around a corner counts); the one hit included.
static int RL_InView(void)
{
    mobj_t *pmo = players[consoleplayer].mo;
    thinker_t *th;
    int n = 0;
    if (pmo == NULL)
        return 0;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *m;
        int rel;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        m = (mobj_t *) th;
        if (m->player != NULL || m->health <= 0 || (m->flags & (MF_RLHIDDEN | MF_RLPRACTICE))
            || !((m->flags & MF_COUNTKILL) || m->type == MT_SKULL))
            continue;
        rel = RL_AngleDeg(R_PointToAngle2(pmo->x, pmo->y, m->x, m->y) - pmo->angle);
        if (rel <= 45 || rel >= 315)
            n++;
    }
    return n;
}

// The nearest living monster in line of sight within 2048 units, any
// direction, woken or not (the state line's foe_dist / foe_rel), or NULL;
// *dist its distance in map units, -1 with none.
static mobj_t *RL_NearestFoe(mobj_t *mo, int *dist_out)
{
    thinker_t *th;
    int best = -1;
    mobj_t *foe = NULL;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *m;
        int dist;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        m = (mobj_t *) th;
        if (m->player != NULL || m->health <= 0
            || (m->flags & (MF_RLHIDDEN | MF_RLPRACTICE))
            || !((m->flags & MF_COUNTKILL) || m->type == MT_SKULL))
            continue;
        dist = P_AproxDistance(m->x - mo->x, m->y - mo->y) >> FRACBITS;
        if (dist > 2048 || (best >= 0 && dist >= best))
            continue;
        if (!P_CheckSight(mo, m))
            continue;
        best = dist;
        foe = m;
    }
    *dist_out = best;
    return foe;
}

// The nearest living monster in sight within 2048 units and 40 degrees of the
// facing (the fence-depth probe's view_foe_dist), or NULL.
static mobj_t *RL_ViewFoe(mobj_t *mo, int *dist_out)
{
    thinker_t *th;
    int best = -1;
    mobj_t *foe = NULL;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *m;
        int dist, rel;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        m = (mobj_t *) th;
        if (m->player != NULL || m->health <= 0
            || (m->flags & (MF_RLHIDDEN | MF_RLPRACTICE))
            || !((m->flags & MF_COUNTKILL) || m->type == MT_SKULL))
            continue;
        dist = P_AproxDistance(m->x - mo->x, m->y - mo->y) >> FRACBITS;
        if (dist > 2048 || (best >= 0 && dist >= best))
            continue;
        rel = RL_AngleDeg(R_PointToAngle2(mo->x, mo->y, m->x, m->y) - mo->angle);
        if (rel > 180)
            rel -= 360;
        if (rel < -40 || rel > 40 || !P_CheckSight(mo, m))
            continue;
        best = dist;
        foe = m;
    }
    *dist_out = best;
    return foe;
}

static boolean rl_trace_fence;

static boolean RL_FenceCross(intercept_t *in)
{
    if (in->isaline && RL_Fence(in->d.line))
    {
        rl_trace_fence = true;
        return false;
    }
    return true;
}

static boolean RL_CrossesFence(mobj_t *a, mobj_t *b)
{
    rl_trace_fence = false;
    P_PathTraverse(a->x, a->y, b->x, b->y, PT_ADDLINES, RL_FenceCross);
    return rl_trace_fence;
}

#define RL_FENCE_RANGE 2048
static int rl_fence_dist;

static boolean RL_FenceAhead(intercept_t *in)
{
    line_t *li;
    if (!in->isaline)
        return true;
    li = in->d.line;
    if (RL_Fence(li))
    {
        rl_fence_dist = FixedMul(in->frac, RL_FENCE_RANGE * FRACUNIT) >> FRACBITS;
        return false;
    }
    if (li->backsector == NULL)
        return false;
    P_LineOpening(li);
    return openrange > 0;
}

static int RL_FenceDist(mobj_t *mo)
{
    int a = mo->angle >> ANGLETOFINESHIFT;
    rl_fence_dist = -1;
    P_PathTraverse(mo->x, mo->y,
                   mo->x + RL_FENCE_RANGE * finecosine[a], mo->y + RL_FENCE_RANGE * finesine[a],
                   PT_ADDLINES, RL_FenceAhead);
    return rl_fence_dist;
}

// Shots by pellet (2026-11-28, the env's aim by pellet): while the player's
// shot fires (P_FireDiabloWeapon: RL_PelletBegin .. RL_PelletEnd), each
// P_LineAttack the player makes is one pellet -- a bullet, a shotgun
// pellet, a punch or a saw bite -- with its angle and whether it hurt a
// monster (rl_player_hits rose: countable monsters and lost souls, never
// barrels or corpses).
#define RL_PELLET_MAX 32
boolean rl_pellet_rec = false;
static int rl_pellets, rl_pellet_hits, rl_pellet_misses;
static angle_t rl_pellet_miss_an[RL_PELLET_MAX];

void RL_PelletBegin(void)
{
    rl_pellet_rec = true;
    rl_pellets = rl_pellet_hits = rl_pellet_misses = 0;
}

void RL_Pellet(angle_t angle, boolean hit)
{
    rl_pellets++;
    if (hit)
        rl_pellet_hits++;
    else if (rl_pellet_misses < RL_PELLET_MAX)
        rl_pellet_miss_an[rl_pellet_misses++] = angle;
}

// How far beside foe a ray from mo at angle an passes at foe's distance,
// map units (dist * sin of the angle between them); -1 with no foe or past
// 45 degrees.
static int RL_MissBy(mobj_t *mo, mobj_t *foe, int dist, angle_t an)
{
    angle_t d;
    if (foe == NULL || dist < 0)
        return -1;
    d = R_PointToAngle2(mo->x, mo->y, foe->x, foe->y) - an;
    if (d > ANG180)
        d = 0 - d;
    if (d > ANG45)
        return -1;
    return FixedMul(dist << FRACBITS, finesine[d >> ANGLETOFINESHIFT]) >> FRACBITS;
}

// Ends the record and writes the shot event's pellet fields into buf
// (empty when the shot made no line attacks: a projectile): pellets,
// hits, miss (each missed pellet's RL_MissBy from the nearest monster in
// sight), center (the facing ray on a living monster at the weapon's
// reach: aim_on at the shot) and, off it, center_miss (RL_MissBy of the
// facing).
void RL_PelletEnd(player_t *p, char *buf, size_t n)
{
    mobj_t *mo = p->mo, *foe, *saved = linetarget;
    int dist, i, at;
    boolean on;
    rl_pellet_rec = false;
    buf[0] = '\0';
    if (rl_pellets == 0 || mo == NULL)
        return;
    foe = RL_NearestFoe(mo, &dist);
    on = RL_AimProbe(p, false) != NULL;
    linetarget = saved;
    at = snprintf(buf, n, ",\"pellets\":%d,\"hits\":%d,\"miss\":[", rl_pellets, rl_pellet_hits);
    for (i = 0; i < rl_pellet_misses && at > 0 && (size_t) at < n; i++)
        at += snprintf(buf + at, n - at, "%s%d", i ? "," : "", RL_MissBy(mo, foe, dist, rl_pellet_miss_an[i]));
    if (at > 0 && (size_t) at < n)
        snprintf(buf + at, n - at, "],\"center\":%s,\"center_miss\":%d", on ? "true" : "false",
                 on ? 0 : RL_MissBy(mo, foe, dist, mo->angle));
}

void RL_PlayerHit(mobj_t *t, int dealt)
{
    int max = t->info->spawnhealth;
    if (t->flags & MF_COUNTKILL)
        max = max * D_LoopHpMult() / 100;     // as P_SpawnMobj gave it
    max *= RL_DrillHpMult(t);                 // a drill monster's HP <mult> (2026-11-28)
    rl_player_hits++;
    RL_Emit("{\"event\":\"damage\",\"amount\":%d,\"max\":%d,\"kill\":%s,\"type\":%d,\"inview\":%d,\"gametic\":%d}",
            dealt, max, t->health <= 0 ? "true" : "false", (int) t->type, RL_InView(), gametic);
}


void RL_ProjSpawn(mobj_t *mo)
{
    int i;
    for (i = 0; i < RL_MAXPROJ; i++)
        if (rl_proj[i].mo == NULL)
        {
            rl_proj[i].mo = mo;
            rl_proj[i].n = 0;
            rl_proj[i].fired = gametic;
            rl_proj[i].self = 0;
            return;
        }
}

void RL_ProjHit(mobj_t *inflictor, mobj_t *target)
{
    int i, j;
    if (inflictor == NULL)
        return;
    for (i = 0; i < RL_MAXPROJ; i++)
        if (rl_proj[i].mo == inflictor)
        {
            for (j = 0; j < rl_proj[i].n; j++)
                if (rl_proj[i].vict[j] == target)
                    return;
            if (rl_proj[i].n < RL_PROJVICT)
                rl_proj[i].vict[rl_proj[i].n++] = target;
            return;
        }
}

// The player's own projectile hurt the player (direct or splash; 2026-11-23,
// the env's proj_self penalty).
void RL_ProjSelf(mobj_t *inflictor)
{
    int i;
    if (inflictor == NULL)
        return;
    for (i = 0; i < RL_MAXPROJ; i++)
        if (rl_proj[i].mo == inflictor)
        {
            rl_proj[i].self = 1;
            return;
        }
}

// near (2026-12-14, the env's proj_miss by distance): map units from where the
// projectile ended (exploded, or reached a sky) to the nearest living monster's
// edge, in 3D (its middle height), -1 with none.
static int RL_ProjNear(mobj_t *mo)
{
    thinker_t *th;
    double best = -1;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *m;
        double dx, dy, dz, d;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        m = (mobj_t *) th;
        if (m->player != NULL || m->health <= 0
            || (m->flags & (MF_RLHIDDEN | MF_RLPRACTICE))
            || !((m->flags & MF_COUNTKILL) || m->type == MT_SKULL))
            continue;
        dx = (m->x - mo->x) / (double) FRACUNIT;
        dy = (m->y - mo->y) / (double) FRACUNIT;
        dz = (m->z + m->height / 2 - mo->z) / (double) FRACUNIT;
        d = sqrt(dx * dx + dy * dy + dz * dz) - m->radius / (double) FRACUNIT;
        if (d < 0)
            d = 0;
        if (best < 0 || d < best)
            best = d;
    }
    return best < 0 ? -1 : (int) best;
}

void RL_ProjEnd(mobj_t *mo)
{
    int i;
    for (i = 0; i < RL_MAXPROJ; i++)
        if (rl_proj[i].mo == mo)
        {
            // RL_Emit("{\"event\":\"proj_end\",\"hits\":%d,\"self\":%d,\"type\":%d,\"fired\":%d,\"gametic\":%d}",
            //         rl_proj[i].n, rl_proj[i].self, (int) mo->type, rl_proj[i].fired, gametic);   (before near, 2026-12-14)
            RL_Emit("{\"event\":\"proj_end\",\"hits\":%d,\"self\":%d,\"type\":%d,\"fired\":%d,\"gametic\":%d,\"near\":%d}",
                    rl_proj[i].n, rl_proj[i].self, (int) mo->type, rl_proj[i].fired, gametic, RL_ProjNear(mo));
            rl_proj[i].mo = NULL;
            return;
        }
}

boolean rl_hitscan = false;

void RL_PlayerHurt(mobj_t *inflictor, mobj_t *source, int damage)
{
    boolean monster = source && source->player == NULL;
    const char *kind = inflictor && (inflictor->flags & MF_MISSILE) ? "proj"
                     : rl_hitscan ? "hitscan" : monster ? "melee" : "world";
    RL_Emit("{\"event\":\"hurt\",\"amount\":%d,\"monster\":%s,\"kind\":\"%s\",\"gametic\":%d}",
            damage, monster ? "true" : "false", kind, gametic);
}

void RL_Monsters(boolean hide)
{
    thinker_t *th;
    int n = 0;

    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *mo;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        mo = (mobj_t *) th;
        if (mo->player != NULL || mo->health <= 0
            || !((mo->flags & MF_COUNTKILL) || mo->type == MT_SKULL))
            continue;
        if (hide && !(mo->flags & MF_RLHIDDEN))
        {
            P_UnsetThingPosition(mo);
            mo->flags |= MF_RLHIDDEN;
            n++;
        }
        else if (!hide && (mo->flags & MF_RLHIDDEN))
        {
            mo->flags &= ~MF_RLHIDDEN;
            P_SetThingPosition(mo);
            n++;
        }
    }
    printf("[RL] MONSTERS %s: %d\n", hide ? "HIDE" : "SHOW", n);
    T_RefreshTargets();
}

// GIVEGUN <seed> (-rlenv, 2026-11-18, the env's rollout start): a
// random normal-tier gun (pistol, shotgun, chaingun, rocket launcher,
// plasma, BFG, super shotgun: no chainsaw) for this difficulty, or
// fists (the weapon slot emptied), evenly among the eight, equipped in the weapon slot at full durability in
// place of whatever was there. The old one is dropped, not stashed: a
// progress save carries the gun, so stashing would fill the backpack
// over the batches. Strength comes only from gear, so when the player
// lacks it for the gun (it would be on fists), strength gear goes on
// too, the most strength first from any tier (set and unique pieces;
// the lowest tier first before), one piece a slot (not the weapon or shield slots), until it is usable;
// a two-handed gun takes the shield off. seed picks it, never the game's
// RNG. kit (GIVEGUN <seed> KIT, 2026-11-20): every other slot emptied
// first, then RL_GiveKit fills the free ones.
// The kit's score for an item in slot s: fists take the most armour in
// the helm, armour and shield slots and the most strength elsewhere (+1
// fist damage per 4); an AD gun the most AD, an AP gun the most AP
// (a flat point counted as 5%); the BFG (mode 3, 2026-11-23) the most
// reload saved -- its 20-tic reload: 1% haste 0.2 tic, a flat CDR tic 1,
// an Energy point 0.5 (20 fit a second shot in the magazine) -- the most
// AP breaking ties and filling the rest.
static int RL_KitScore(const diablo_itemdef_t *g, int s, int mode)
{
    if (mode == 0)
        return (s == ESLOT_HELM || s == ESLOT_ARMOR || s == ESLOT_SHIELD) ? g->armor : g->str;
    if (mode == 3)
        return 1000 * (2 * g->haste + 10 * g->cd_flat + 5 * g->ene) + g->ap_pct + 5 * g->ap_flat;
    return mode == 1 ? g->ad_pct + 5 * g->ad_flat : g->ap_pct + 5 * g->ap_flat;
}

static void RL_GiveKit(player_t *pl, boolean *used, int mode)
{
    int s, t, i;
    for (s = 0; s < NUM_ESLOTS; s++)
    {
        int best = D_NOITEM, best_score = 0;
        if (used[s])
            continue;
        for (t = 0; t < NUM_TIERS; t++)
            for (i = 0; i < D_TierCount(t); i++)
            {
                const diablo_itemdef_t *g = D_GetItemDef(t, i);
                int sc;
                // Never vitality: max HP stays 100 (the frontier's 80% check).
                if (g == NULL || g->consumable || g->vit > 0 || g->diff_tier > D_DifficultyTier()
                    || !(g->slot == s || (s == ESLOT_RING2 && g->slot == ESLOT_RING1)))
                    continue;
                sc = RL_KitScore(g, s, mode);
                if (sc > best_score)
                {
                    best = D_MAKEITEM(t, i);
                    best_score = sc;
                }
            }
        if (best != D_NOITEM)
        {
            const diablo_itemdef_t *g = D_GetItemDef(D_ITEMTIER(best), D_ITEMIDX(best));
            used[s] = true;
            pl->diablo_equipped[s] = best;
            pl->diablo_equipped_dur[s] = D_ItemMaxDurability(g);
            printf("[RL] GIVEGUN KIT: + %s\n", g->name);
        }
    }
}

// MELEE (2026-11-24, the melee drill): fists or the chainsaw, evenly.
boolean RL_GiveGun(unsigned seed, boolean kit, boolean ranged, boolean hitscan, boolean proj, boolean melee)
{
    player_t *pl = &players[consoleplayer];
    int ids[64], n = 0, i, t, id;
    boolean used[NUM_ESLOTS];
    const diablo_itemdef_t *def;

    if (pl->mo == NULL || pl->health <= 0 || gamestate != GS_LEVEL)
        return false;
    if (kit)
        for (i = 0; i < NUM_ESLOTS; i++)
            if (i != ESLOT_WEAPON)
            {
                pl->diablo_equipped[i] = D_NOITEM;
                pl->diablo_equipped_dur[i] = 0;
            }
    for (i = 0; i < D_TierCount(TIER_NORMAL) && n < 64; i++)
    {
        def = D_GetItemDef(TIER_NORMAL, i);
        if (def && def->slot == ESLOT_WEAPON && def->diff_tier <= D_DifficultyTier()
            // && def->doomweapon != wp_fist && def->doomweapon != wp_chainsaw   (before MELEE)
            && def->doomweapon != wp_fist && (melee ? def->doomweapon == wp_chainsaw : def->doomweapon != wp_chainsaw)
            && def->doomweapon >= 0 && def->doomweapon < NUMWEAPONS
            && (!hitscan || def->doomweapon == wp_pistol || def->doomweapon == wp_shotgun
                || def->doomweapon == wp_chaingun || def->doomweapon == wp_supershotgun)
            && (!proj || def->doomweapon == wp_missile || def->doomweapon == wp_plasma
                || def->doomweapon == wp_bfg))
            ids[n++] = D_MAKEITEM(TIER_NORMAL, i);
    }
    // Fists count as one more choice (2026-11-18): the weapon slot left
    // empty. Not with ranged (2026-11-20, the combat drill).
    // HITSCAN (2026-11-22, the aim drill): pistol, shotgun, chaingun or
    // super shotgun only, never fists.
    // PROJ (2026-11-23, the proj drill): rocket launcher, plasma gun or BFG only, never fists.
    if ((ranged || hitscan || proj || melee) && n == 0)
        return false;
    // i = (int) ((seed * 2654435761u >> 8) % (unsigned) (ranged || hitscan || proj ? n : n + 1));   (before MELEE)
    if (melee)      // half fists (i == n), half a chainsaw
        i = (seed * 2654435761u >> 8) % 2u ? n : (int) ((seed * 2654435761u >> 9) % (unsigned) n);
    else
        i = (int) ((seed * 2654435761u >> 8) % (unsigned) (ranged || hitscan || proj ? n : n + 1));
    if (i == n)
    {
        pl->diablo_equipped[ESLOT_WEAPON] = D_NOITEM;
        pl->diablo_equipped_dur[ESLOT_WEAPON] = 0;
        if (kit)
        {
            for (i = 0; i < NUM_ESLOTS; i++)
                used[i] = (i == ESLOT_WEAPON);
            RL_GiveKit(pl, used, 0);
        }
        D_RecalcStats((struct player_s *) pl);
        printf("[RL] GIVEGUN: fists\n");
        return true;
    }
    id = ids[i];
    def = D_GetItemDef(D_ITEMTIER(id), D_ITEMIDX(id));
    if (D_IsTwoHandedWeapon(def->doomweapon))
        pl->diablo_equipped[ESLOT_SHIELD] = D_NOITEM;
    pl->diablo_equipped[ESLOT_WEAPON] = id;
    pl->diablo_equipped_dur[ESLOT_WEAPON] = D_ItemMaxDurability(def);
    for (i = 0; i < NUM_ESLOTS; i++)
        used[i] = (i == ESLOT_WEAPON || i == ESLOT_SHIELD);
    // Strength gear until the gun is usable.
    while (D_EquippedSlotStrDisabled((struct player_s *) pl, ESLOT_WEAPON))
    {
        int best = D_NOITEM, best_str = 0;
        for (t = 0; t < NUM_TIERS; t++)
            for (i = 0; i < D_TierCount(t); i++)
            {
                const diablo_itemdef_t *g = D_GetItemDef(t, i);
                if (g && g->str > best_str && !g->consumable && g->slot >= 0 && g->slot < NUM_ESLOTS
                    && !used[g->slot] && g->diff_tier <= D_DifficultyTier())
                {
                    best = D_MAKEITEM(t, i);
                    best_str = g->str;
                }
            }
        if (best == D_NOITEM)
            break;              // no more to give: on fists
        {
            const diablo_itemdef_t *g = D_GetItemDef(D_ITEMTIER(best), D_ITEMIDX(best));
            used[g->slot] = true;
            pl->diablo_equipped[g->slot] = best;
            pl->diablo_equipped_dur[g->slot] = D_ItemMaxDurability(g);
            printf("[RL] GIVEGUN: + %s (STR %d)\n", g->name, g->str);
        }
    }
    if (kit)
        // RL_GiveKit(pl, used, T_KitForWeapon(def->doomweapon)->ap_weapon ? 2 : 1);   (before the BFG's)
        RL_GiveKit(pl, used, def->doomweapon == wp_bfg ? 3 : T_KitForWeapon(def->doomweapon)->ap_weapon ? 2 : 1);
    D_RecalcStats((struct player_s *) pl);
    printf("[RL] GIVEGUN: %s%s\n", def->name,
           D_EquippedSlotStrDisabled((struct player_s *) pl, ESLOT_WEAPON) ? " (not enough strength)" : "");
    return true;
}

void RL_Consult(void)
{
    player_t *pl = &players[consoleplayer];
    thinker_t *th, *next;
    boolean combat;
    int removed = 0, killed = 0;

    if (pl->mo == NULL || pl->health <= 0)
        return;
    combat = !T_InExplore();
    for (th = thinkercap.next; th != &thinkercap; th = next)
    {
        mobj_t *mo;
        int si;
        next = th->next;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        mo = (mobj_t *) th;
        if (!(mo->flags & MF_COUNTKILL) || mo->health <= 0 || mo->player != NULL)
            continue;
        si = RL_SpawnedIndex(mo);
        if (si < 0)
            continue;       // only practice monsters, never the map's (under -rlenv too
                            // since 2026-11-18: the policy fights them)
        // A practice monster goes in or out of sight (2026-11-17).
        if (si < 0 && !P_CheckSight(pl->mo, mo) && !(combat && mo->target == pl->mo))
            continue;
        if (si >= 0 && !combat)
        {
            // Explore: nothing else holds it (the target list is
            // refreshed below, health bars validate against thinkers).
            rl_spawned[si] = NULL;
            P_RemoveMobj(mo);
            removed++;
        }
        else
        {
            // Combat may hold it (spotter, selection): kill it, the
            // corpse stays a valid mobj. No source: the player-damage
            // path would swap in a pending turn-attack damage override,
            // and a sourceless kill still counts (vanilla's
            // single-player branch).
            if (si >= 0)
                rl_spawned[si] = NULL;
            P_DamageMobj(mo, NULL, NULL, mo->health + 1000);
            killed++;
        }
    }
    printf("[RL] CONSULT: %d spawned removed, %d killed\n", removed, killed);
    T_RefreshTargets();
}

