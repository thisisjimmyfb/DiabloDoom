//
// d_waypoint.c — the WAYPOINT marker (d_waypoint.h).
//
// Part of the DiabloDoom mod (GPL-2.0-or-later, like Chocolate Doom).


#include "d_waypoint.h"
#include "d_rlenv.h"
#include "doomstat.h"
#include "i_video.h"
#include "p_local.h"
#include "r_main.h"
#include "r_state.h"
#include "t_turn.h"
#include "v_video.h"
#include "deh_str.h"
#include "i_swap.h"
#include "v_patch.h"
#include "w_wad.h"
#include "z_zone.h"

// Reached as a pickup is touched (2026-11-19; within 64 units before):
// the boxes of the player and a WP_RADIUS thing overlap, its floor at
// most 8 units below the player's feet and not above the player's head.
#define WP_RADIUS  20       // map units: as the pickup things'
#define WP_MIN_W   6        // px: at least 2 px of the policy's 128-wide frame

static boolean wp_on = false;
static fixed_t wp_x, wp_y;
// The route's next point (2026-11-30), drawn a darker greenish yellow beside
// the current one (green), so one stays on screen while the current slides off to the side
// as it is reached; never touched, only shown.
static boolean wp_next_on = false;
static fixed_t wp_nx, wp_ny;

void D_WaypointSet(int x, int y)
{
    wp_on = true;
    wp_x = x << FRACBITS;
    wp_y = y << FRACBITS;
}

void D_WaypointClear(void)
{
    wp_on = false;
    wp_next_on = false;
}

void D_WaypointSetNext(int x, int y)
{
    wp_next_on = true;
    wp_nx = x << FRACBITS;
    wp_ny = y << FRACBITS;
}

void D_WaypointClearNext(void)
{
    wp_next_on = false;
}

boolean D_WaypointGetNext(int *x, int *y)
{
    if (!wp_next_on)
        return false;
    *x = wp_nx >> FRACBITS;
    *y = wp_ny >> FRACBITS;
    return true;
}

boolean D_WaypointGet(int *x, int *y)
{
    if (!wp_on)
        return false;
    *x = wp_x >> FRACBITS;
    *y = wp_y >> FRACBITS;
    return true;
}

void D_WaypointTick(void)
{
    mobj_t *mo = players[consoleplayer].mo;
    fixed_t block, dz;

    if (!wp_on || mo == NULL)
        return;
    block = mo->radius + (WP_RADIUS << FRACBITS);
    dz = R_PointInSubsector(wp_x, wp_y)->sector->floorheight - mo->z;
    if (abs(mo->x - wp_x) >= block || abs(mo->y - wp_y) >= block
        || dz > mo->height || dz < -8 * FRACUNIT)
        return;
    wp_on = false;
    RL_Emit("{\"event\":\"waypoint_reached\",\"x\":%d,\"y\":%d,\"gametic\":%d}",
            wp_x >> FRACBITS, wp_y >> FRACBITS, gametic);
}

// Drawn as the menu skull (2026-11-18: M_SKULL1 / M_SKULL2, each IWAD's
// own, blinking as in the menu, 8 tics a frame), at WP_SCALE map units a
// pixel (2 before 2026-11-19: now about a pickup's size), standing on the floor and over everything, so it shows through
// walls. Before: the item respawn fog (IFOG); a pillar textured with
// the status bar, see-through and dashed behind walls at first; flat
// green, white with a black outline and an edge arrow before that.
#define WP_SCALE   1
#define WP_FRAME   8        // tics per frame, as M_Ticker
#define WP_MAX_H   100      // px
static const char *const wp_frames[2] = { "M_SKULL1", "M_SKULL2" };

// Green (2026-11-18; the art's own colours before): each colour
// mapped to the entry of the palette's green ramp (112-127, the green
// marine's) nearest its brightness. 2026-11-30: a route's next point too, a
// darker greenish yellow -- the palette's dark olives and golden yellows at
// 0.6 of the brightness -- so apart from the current's green in the policy's
// grayscale as well. (Earlier that day the other way round: the current a
// bright greenish yellow, the next green.)
static byte wp_trans[256];          // the current point: green
static byte wp_trans_next[256];     // the next: a darker greenish yellow
static boolean wp_trans_ok = false;

static byte WP_Nearest(const byte *pal, int lum, const int *ramp, int n)
{
    int k, best = ramp[0], bd = -1;
    for (k = 0; k < n; k++)
    {
        int g = ramp[k], d = pal[g * 3] * 3 + pal[g * 3 + 1] * 6 + pal[g * 3 + 2] - lum;
        if (d < 0)
            d = -d;
        if (bd < 0 || d < bd)
        {
            bd = d;
            best = g;
        }
    }
    return (byte) best;
}

static void WP_BuildTrans(void)
{
    // static const int yellow[9] = { 160, 161, 162, 163, 164, 165, 166, 167, 231 };
    // static const int yellow[12] = { 160, 227, 228, 229, 230, 231, 112, 113, 114, 115, 116, 117 };
    // static const int yellow[8] = { 160, 227, 228, 229, 230, 231, 112, 113 };
    // The next point's darker greenish yellow (later 2026-11-30): the palette's dark
    // olives (9-12, 157-159) and golden yellows (161, 162); it has no mid-bright
    // yellow-green.
    static const int yellow[9] = { 12, 11, 10, 9, 159, 158, 157, 162, 161 };
    int green[16];
    byte *pal = W_CacheLumpName(DEH_String("PLAYPAL"), PU_STATIC);
    int i;

    for (i = 0; i < 16; i++)
        green[i] = 112 + i;
    for (i = 0; i < 256; i++)
    {
        int lum = pal[i * 3] * 3 + pal[i * 3 + 1] * 6 + pal[i * 3 + 2];   // 0 .. 2550
        // wp_trans[i] = WP_Nearest(pal, lum, green, 16);   (green, before 2026-11-30)
        // wp_trans[i] = WP_Nearest(pal, 1275 + lum / 2, yellow, 12);
        // wp_trans_next[i] = WP_Nearest(pal, lum / 2, green, 16);   (lost against dark floors)
        // wp_trans[i] = WP_Nearest(pal, 1800 + lum * 3 / 10, yellow, 8);
        // wp_trans_next[i] = WP_Nearest(pal, lum * 4 / 5, green, 16);
        // Swapped (later 2026-11-30): the current green as before, the next a darker greenish yellow.
        wp_trans[i] = WP_Nearest(pal, lum, green, 16);
        wp_trans_next[i] = WP_Nearest(pal, lum * 3 / 5, yellow, 9);
    }
    W_ReleaseLumpName(DEH_String("PLAYPAL"));
    wp_trans_ok = true;
}

#if 0   // (WP_Patch and WP_DrawAt in one, until 2026-12-23: WP_PlaceAt + WP_DrawPlaced)
static patch_t *WP_Patch(void)
{
    int lump = W_CheckNumForName(DEH_String(wp_frames[(gametic / WP_FRAME) & 1]));

    return lump >= 0 ? W_CacheLumpNum(lump, PU_CACHE) : NULL;
}

static pixel_t *wp_dest;     // the buffer WP_DrawAt draws into (2026-12-03: the replay's copy)

static void WP_DrawAt(fixed_t wx, fixed_t wy, const byte *trans)
{
    subsector_t *ss;
    patch_t *pat;
    fixed_t floor;
    int sx, sbot, stop, pw, ph, w, h, x0, x;
    double depth;

    pat = WP_Patch();
    if (pat == NULL)
        return;
    pw = SHORT(pat->width);
    ph = SHORT(pat->height);
    ss = R_PointInSubsector(wx, wy);
    floor = ss->sector->floorheight;
    if (!T_ProjectPoint(wx, wy, floor, &sx, &sbot, &depth)
        || !T_ProjectPoint(wx, wy, floor + ((ph * WP_SCALE) << FRACBITS), &sx, &stop, NULL))
        return;
    h = sbot - stop;
    if (h > WP_MAX_H)
        h = WP_MAX_H;
    w = h * pw / ph;
    if (w < WP_MIN_W)          // far away: kept readable, the aspect kept
    {
        w = WP_MIN_W;
        h = w * ph / pw;
    }
    stop = sbot - h;
    x0 = sx - w / 2;
    for (x = x0; x < x0 + w; x++)
    {
        column_t *col;
        if (x < viewwindowx || x >= viewwindowx + scaledviewwidth)
            continue;
        col = (column_t *) ((byte *) pat + LONG(pat->columnofs[(x - x0) * pw / w]));
        while (col->topdelta != 0xff)
        {
            byte *src = (byte *) col + 3;
            int y = stop + col->topdelta * h / ph, end = stop + (col->topdelta + col->length) * h / ph;
            for (; y < end; y++)
                if (y >= viewwindowy && y < viewwindowy + viewheight)
                {
                    // I_VideoBuffer[y * SCREENWIDTH + x] = trans[src[(y - stop) * ph / h - col->topdelta]];
                    wp_dest[y * SCREENWIDTH + x] = trans[src[(y - stop) * ph / h - col->topdelta]];
                    if (wp_dest == I_VideoBuffer)
                        RL_DepthPixel(x, y, depth);     // 2026-11-24: in the depth input too, at its own distance
                }
            col = (column_t *) ((byte *) col + col->length + 4);
        }
    }
}
#endif

static int WP_PatchLump(void)
{
    return W_CheckNumForName(DEH_String(wp_frames[(gametic / WP_FRAME) & 1]));
}

static pixel_t *wp_dest;     // the buffer WP_DrawAt draws into (2026-12-03: the replay's copy)

// Where a skull goes in this frame (2026-12-23, split out of WP_DrawAt): the
// replay keeps it per frame and draws it into the video's copy only.
static boolean WP_PlaceAt(fixed_t wx, fixed_t wy, wp_place_t *pl, double *depth)
{
    subsector_t *ss;
    patch_t *pat;
    fixed_t floor;
    int sx, sbot, stop, pw, ph, w, h;

    pl->lump = WP_PatchLump();
    if (pl->lump < 0)
        return false;
    pat = W_CacheLumpNum(pl->lump, PU_CACHE);
    pw = SHORT(pat->width);
    ph = SHORT(pat->height);
    ss = R_PointInSubsector(wx, wy);
    floor = ss->sector->floorheight;
    if (!T_ProjectPoint(wx, wy, floor, &sx, &sbot, depth)
        || !T_ProjectPoint(wx, wy, floor + ((ph * WP_SCALE) << FRACBITS), &sx, &stop, NULL))
    {
        pl->lump = -1;
        return false;
    }
    h = sbot - stop;
    if (h > WP_MAX_H)
        h = WP_MAX_H;
    w = h * pw / ph;
    if (w < WP_MIN_W)          // far away: kept readable, the aspect kept
    {
        w = WP_MIN_W;
        h = w * ph / pw;
    }
    pl->x0 = sx - w / 2;
    pl->top = sbot - h;
    pl->w = w;
    pl->h = h;
    pl->vx = viewwindowx;
    pl->vw = scaledviewwidth;
    pl->vy = viewwindowy;
    pl->vh = viewheight;
    return true;
}

static void WP_DrawPlaced(pixel_t *dest, const wp_place_t *pl, const byte *trans, double depth)
{
    patch_t *pat;
    int pw, ph, x;

    if (pl->lump < 0 || pl->w <= 0 || pl->h <= 0)
        return;
    pat = W_CacheLumpNum(pl->lump, PU_CACHE);
    pw = SHORT(pat->width);
    ph = SHORT(pat->height);
    for (x = pl->x0; x < pl->x0 + pl->w; x++)
    {
        column_t *col;
        if (x < pl->vx || x >= pl->vx + pl->vw)
            continue;
        col = (column_t *) ((byte *) pat + LONG(pat->columnofs[(x - pl->x0) * pw / pl->w]));
        while (col->topdelta != 0xff)
        {
            byte *src = (byte *) col + 3;
            int y = pl->top + col->topdelta * pl->h / ph, end = pl->top + (col->topdelta + col->length) * pl->h / ph;
            for (; y < end; y++)
                if (y >= pl->vy && y < pl->vy + pl->vh)
                {
                    dest[y * SCREENWIDTH + x] = trans[src[(y - pl->top) * ph / pl->h - col->topdelta]];
                    if (dest == I_VideoBuffer)
                        RL_DepthPixel(x, y, depth);     // 2026-11-24: in the depth input too, at its own distance
                }
            col = (column_t *) ((byte *) col + col->length + 4);
        }
    }
}

static void WP_DrawAt(fixed_t wx, fixed_t wy, const byte *trans)
{
    wp_place_t pl;
    double depth;

    if (WP_PlaceAt(wx, wy, &pl, &depth))
        WP_DrawPlaced(wp_dest, &pl, trans, depth);
}

void D_WaypointDraw(void)
{
    mobj_t *pmo = players[consoleplayer].mo;

    if (pmo == NULL || gamestate != GS_LEVEL || automapactive)
        return;
    if (!wp_trans_ok)
        WP_BuildTrans();
    wp_dest = I_VideoBuffer;
    if (wp_next_on)
        WP_DrawAt(wp_nx, wp_ny, wp_trans_next);     // under the current where they overlap
    if (wp_on)
        WP_DrawAt(wp_x, wp_y, wp_trans);
}

// The replay's copy of a frame (2026-12-03, D_ReplayTick): the current point's skull,
// never the screen, so the policy's frame and depth stay without it.
void D_WaypointDrawTo(pixel_t *buf)
{
    if (!wp_on || players[consoleplayer].mo == NULL || gamestate != GS_LEVEL || automapactive)
        return;
    if (!wp_trans_ok)
        WP_BuildTrans();
    wp_dest = buf;
    WP_DrawAt(wp_x, wp_y, wp_trans);
}

boolean D_WaypointPlace(wp_place_t *pl)
{
    double depth;

    pl->lump = -1;
    if (!wp_on || players[consoleplayer].mo == NULL || gamestate != GS_LEVEL || automapactive)
        return false;
    return WP_PlaceAt(wp_x, wp_y, pl, &depth);
}

void D_WaypointDrawPlaced(pixel_t *buf, const wp_place_t *pl)
{
    if (!wp_trans_ok)
        WP_BuildTrans();
    WP_DrawPlaced(buf, pl, wp_trans, 0.0);
}
