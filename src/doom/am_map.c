//
// Copyright(C) 1993-1996 Id Software, Inc.
// Copyright(C) 2005-2014 Simon Howard
//
// This program is free software; you can redistribute it and/or
// modify it under the terms of the GNU General Public License
// as published by the Free Software Foundation; either version 2
// of the License, or (at your option) any later version.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU General Public License for more details.
//
//
// DESCRIPTION:  the automap code
//


#include <math.h>
#include <stdio.h>
#include <stdlib.h>   // qsort (AM_drawHurtFloors)

#include "deh_main.h"

#include "z_zone.h"
#include "doomkeys.h"
#include "doomdef.h"
#include "st_stuff.h"
#include "p_local.h"
#include "w_wad.h"

#include "m_cheat.h"
#include "m_controls.h"
#include "m_misc.h"
#include "i_system.h"
#include "i_timer.h"
#include "i_video.h"

// Needs access to LFB.
#include "v_video.h"

// State.
#include "doomstat.h"
#include "r_state.h"

// Data.
#include "dstrings.h"

#include "am_map.h"
#include "d_colors.h"
#include "d_waypoint.h"
#include "d_rlenv.h"     // RL_SwitchSeen (CONSULT_ON_SWITCH_SEEN, 2026-12-30)
#include "m_bbox.h"


// For use if I do walls with outsides/insides
#define REDS		(256-5*16)
#define REDRANGE	16
#define BLUES		(256-4*16+8)
#define BLUERANGE	8
#define GREENS		(7*16)
#define GREENRANGE	16
#define GRAYS		(6*16)
#define GRAYSRANGE	16
#define BROWNS		(4*16)
#define BROWNRANGE	16
#define YELLOWS		(256-32+7)
#define YELLOWRANGE	1
#define BLACK		0
#define WHITE		(256-47)

// Automap colors
#define BACKGROUND	BLACK
#define YOURCOLORS	WHITE
#define YOURRANGE	0
#define WALLCOLORS	REDS
#define WALLRANGE	REDRANGE
#define TSWALLCOLORS	GRAYS
#define TSWALLRANGE	GRAYSRANGE
#define FDWALLCOLORS	BROWNS
#define FDWALLRANGE	BROWNRANGE
#define CDWALLCOLORS	YELLOWS
#define CDWALLRANGE	YELLOWRANGE
#define THINGCOLORS	GREENS
#define THINGRANGE	GREENRANGE
#define SECRETWALLCOLORS WALLCOLORS
#define SECRETWALLRANGE WALLRANGE
#define GRIDCOLORS	(GRAYS + GRAYSRANGE/2)
#define GRIDRANGE	0
#define XHAIRCOLORS	GRAYS

// drawing stuff

#define AM_NUMMARKPOINTS 10

// scale on entry
#define INITSCALEMTOF (.2*FRACUNIT)
// how much the automap moves window per tic in frame-buffer coordinates
// moves 140 pixels in 1 second
#define F_PANINC	4
// how much zoom-in per tic
// goes to 2x in 1 second
#define M_ZOOMIN        ((int) (1.02*FRACUNIT))
// how much zoom-out per tic
// pulls out to 0.5x in 1 second
#define M_ZOOMOUT       ((int) (FRACUNIT/1.02))

// translates between frame-buffer and map distances
#define FTOM(x) FixedMul(((x)<<FRACBITS),scale_ftom)
#define MTOF(x) (FixedMul((x),scale_mtof)>>FRACBITS)
// translates between frame-buffer and map coordinates
#define CXMTOF(x)  (f_x + MTOF((x)-m_x))
#define CYMTOF(y)  (f_y + (f_h - MTOF((y)-m_y)))

// the following is crap
#define LINE_NEVERSEE ML_DONTDRAW

typedef struct
{
    int x, y;
} fpoint_t;

typedef struct
{
    fpoint_t a, b;
} fline_t;

typedef struct
{
    fixed_t		x,y;
} mpoint_t;

typedef struct
{
    mpoint_t a, b;
} mline_t;

typedef struct
{
    fixed_t slp, islp;
} islope_t;



//
// The vector graphics for the automap.
//  A line drawing of the player pointing right,
//   starting from the middle.
//
#define R ((8*PLAYERRADIUS)/7)
mline_t player_arrow[] = {
    { { -R+R/8, 0 }, { R, 0 } }, // -----
    { { R, 0 }, { R-R/2, R/4 } },  // ----->
    { { R, 0 }, { R-R/2, -R/4 } },
    { { -R+R/8, 0 }, { -R-R/8, R/4 } }, // >---->
    { { -R+R/8, 0 }, { -R-R/8, -R/4 } },
    { { -R+3*R/8, 0 }, { -R+R/8, R/4 } }, // >>--->
    { { -R+3*R/8, 0 }, { -R+R/8, -R/4 } }
};
#undef R

#define R ((8*PLAYERRADIUS)/7)
mline_t cheat_player_arrow[] = {
    { { -R+R/8, 0 }, { R, 0 } }, // -----
    { { R, 0 }, { R-R/2, R/6 } },  // ----->
    { { R, 0 }, { R-R/2, -R/6 } },
    { { -R+R/8, 0 }, { -R-R/8, R/6 } }, // >----->
    { { -R+R/8, 0 }, { -R-R/8, -R/6 } },
    { { -R+3*R/8, 0 }, { -R+R/8, R/6 } }, // >>----->
    { { -R+3*R/8, 0 }, { -R+R/8, -R/6 } },
    { { -R/2, 0 }, { -R/2, -R/6 } }, // >>-d--->
    { { -R/2, -R/6 }, { -R/2+R/6, -R/6 } },
    { { -R/2+R/6, -R/6 }, { -R/2+R/6, R/4 } },
    { { -R/6, 0 }, { -R/6, -R/6 } }, // >>-dd-->
    { { -R/6, -R/6 }, { 0, -R/6 } },
    { { 0, -R/6 }, { 0, R/4 } },
    { { R/6, R/4 }, { R/6, -R/7 } }, // >>-ddt->
    { { R/6, -R/7 }, { R/6+R/32, -R/7-R/32 } },
    { { R/6+R/32, -R/7-R/32 }, { R/6+R/10, -R/7 } }
};
#undef R

#define R (FRACUNIT)
mline_t triangle_guy[] = {
    { { (fixed_t)(-.867*R), (fixed_t)(-.5*R) }, { (fixed_t)(.867*R ), (fixed_t)(-.5*R) } },
    { { (fixed_t)(.867*R ), (fixed_t)(-.5*R) }, { (fixed_t)(0      ), (fixed_t)(R    ) } },
    { { (fixed_t)(0      ), (fixed_t)(R    ) }, { (fixed_t)(-.867*R), (fixed_t)(-.5*R) } }
};
#undef R

#define R (FRACUNIT)
mline_t thintriangle_guy[] = {
    { { (fixed_t)(-.5*R), (fixed_t)(-.7*R) }, { (fixed_t)(R    ), (fixed_t)(0    ) } },
    { { (fixed_t)(R    ), (fixed_t)(0    ) }, { (fixed_t)(-.5*R), (fixed_t)(.7*R ) } },
    { { (fixed_t)(-.5*R), (fixed_t)(.7*R ) }, { (fixed_t)(-.5*R), (fixed_t)(-.7*R) } }
};
#undef R




static int 	cheating = 0;
static int 	grid = 0;

boolean    	automapactive = false;
static int 	finit_width = SCREENWIDTH;
static int 	finit_height = SCREENHEIGHT - ST_HEIGHT;

// location of window on screen
static int 	f_x;
static int	f_y;

// size of window on screen
static int 	f_w;
static int	f_h;

static int 	lightlev; 		// used for funky strobing effect
static pixel_t*	fb; 			// pseudo-frame buffer
static int 	amclock;

static mpoint_t m_paninc; // how far the window pans each tic (map coords)
static fixed_t 	mtof_zoommul; // how far the window zooms in each tic (map coords)
static fixed_t 	ftom_zoommul; // how far the window zooms in each tic (fb coords)

static fixed_t 	m_x, m_y;   // LL x,y where the window is on the map (map coords)
static fixed_t 	m_x2, m_y2; // UR x,y where the window is on the map (map coords)

//
// width/height of window on map (map coords)
//
static fixed_t 	m_w;
static fixed_t	m_h;

// based on level size
static fixed_t 	min_x;
static fixed_t	min_y; 
static fixed_t 	max_x;
static fixed_t  max_y;

static fixed_t 	max_w; // max_x-min_x,
static fixed_t  max_h; // max_y-min_y

// based on player size
static fixed_t 	min_w;
static fixed_t  min_h;


static fixed_t 	min_scale_mtof; // used to tell when to stop zooming out
static fixed_t 	max_scale_mtof; // used to tell when to stop zooming in

// old stuff for recovery later
static fixed_t old_m_w, old_m_h;
static fixed_t old_m_x, old_m_y;

// old location used by the Follower routine
static mpoint_t f_oldloc;

// used by MTOF to scale from map-to-frame-buffer coords
static fixed_t scale_mtof = (fixed_t)INITSCALEMTOF;
// used by FTOM to scale from frame-buffer-to-map coords (=1/scale_mtof)
static fixed_t scale_ftom;

static player_t *plr; // the player represented by an arrow

// Egocentric maps (2026-12-03): every map -- Tab's, MAPSHOT's, the policy's --
// was turned about the player so its facing points up. Since 2026-12-30 only the
// policy's (turned) is; Tab's, MAPSHOT's and the overview are north up, as vanilla.
// am_rot is the turn (ANG90 - facing, or 0), set each draw by AM_setRotation.
static angle_t am_rot;
static fixed_t am_rcx, am_rcy;        // the turn's centre: the player
void AM_rotate(fixed_t *x, fixed_t *y, angle_t a);
static void AM_setRotation(boolean turned)
{
    // am_rot = ANG90 - plr->mo->angle;   (every map, before 2026-12-30)
    am_rot = turned ? ANG90 - plr->mo->angle : 0;
    am_rcx = plr->mo->x;
    am_rcy = plr->mo->y;
}
static void AM_rotatePoint(fixed_t *x, fixed_t *y)
{
    fixed_t dx = *x - am_rcx, dy = *y - am_rcy;

    AM_rotate(&dx, &dy, am_rot);
    *x = am_rcx + dx;
    *y = am_rcy + dy;
}

static patch_t *marknums[10]; // numbers used for marking by the automap
static mpoint_t markpoints[AM_NUMMARKPOINTS]; // where the points are
static int markpointnum = 0; // next point to be assigned

static int followplayer = 1; // specifies whether to follow the player around

cheatseq_t cheat_amap = CHEAT("iddt", 0);

static boolean stopped = true;

// Calculates the slope and slope according to the x-axis of a line
// segment in map coordinates (with the upright y-axis n' all) so
// that it can be used with the brain-dead drawing stuff.

void
AM_getIslope
( mline_t*	ml,
  islope_t*	is )
{
    int dx, dy;

    dy = ml->a.y - ml->b.y;
    dx = ml->b.x - ml->a.x;
    if (!dy) is->islp = (dx<0?-INT_MAX:INT_MAX);
    else is->islp = FixedDiv(dx, dy);
    if (!dx) is->slp = (dy<0?-INT_MAX:INT_MAX);
    else is->slp = FixedDiv(dy, dx);

}

//
//
//
void AM_activateNewScale(void)
{
    m_x += m_w/2;
    m_y += m_h/2;
    m_w = FTOM(f_w);
    m_h = FTOM(f_h);
    m_x -= m_w/2;
    m_y -= m_h/2;
    m_x2 = m_x + m_w;
    m_y2 = m_y + m_h;
}

//
//
//
void AM_saveScaleAndLoc(void)
{
    old_m_x = m_x;
    old_m_y = m_y;
    old_m_w = m_w;
    old_m_h = m_h;
}

//
//
//
void AM_restoreScaleAndLoc(void)
{

    m_w = old_m_w;
    m_h = old_m_h;
    if (!followplayer)
    {
	m_x = old_m_x;
	m_y = old_m_y;
    } else {
	m_x = plr->mo->x - m_w/2;
	m_y = plr->mo->y - m_h/2;
    }
    m_x2 = m_x + m_w;
    m_y2 = m_y + m_h;

    // Change the scaling multipliers
    scale_mtof = FixedDiv(f_w<<FRACBITS, m_w);
    scale_ftom = FixedDiv(FRACUNIT, scale_mtof);
}

//
// adds a marker at the current location
//
void AM_addMark(void)
{
    markpoints[markpointnum].x = m_x + m_w/2;
    markpoints[markpointnum].y = m_y + m_h/2;
    markpointnum = (markpointnum + 1) % AM_NUMMARKPOINTS;

}

//
// Determines bounding box of all vertices,
// sets global variables controlling zoom range.
//
void AM_findMinMaxBoundaries(void)
{
    int i;
    fixed_t a;
    fixed_t b;

    min_x = min_y =  INT_MAX;
    max_x = max_y = -INT_MAX;
  
    for (i=0;i<numvertexes;i++)
    {
	if (vertexes[i].x < min_x)
	    min_x = vertexes[i].x;
	else if (vertexes[i].x > max_x)
	    max_x = vertexes[i].x;
    
	if (vertexes[i].y < min_y)
	    min_y = vertexes[i].y;
	else if (vertexes[i].y > max_y)
	    max_y = vertexes[i].y;
    }
  
    max_w = max_x - min_x;
    max_h = max_y - min_y;

    min_w = 2*PLAYERRADIUS; // const? never changed?
    min_h = 2*PLAYERRADIUS;

    a = FixedDiv(f_w<<FRACBITS, max_w);
    b = FixedDiv(f_h<<FRACBITS, max_h);
  
    min_scale_mtof = a < b ? a : b;
    max_scale_mtof = FixedDiv(f_h<<FRACBITS, 2*PLAYERRADIUS);

}


//
//
//
void AM_changeWindowLoc(void)
{
    if (m_paninc.x || m_paninc.y)
    {
	followplayer = 0;
	f_oldloc.x = INT_MAX;
    }

    m_x += m_paninc.x;
    m_y += m_paninc.y;

    if (m_x + m_w/2 > max_x)
	m_x = max_x - m_w/2;
    else if (m_x + m_w/2 < min_x)
	m_x = min_x - m_w/2;
  
    if (m_y + m_h/2 > max_y)
	m_y = max_y - m_h/2;
    else if (m_y + m_h/2 < min_y)
	m_y = min_y - m_h/2;

    m_x2 = m_x + m_w;
    m_y2 = m_y + m_h;
}


//
//
//
void AM_initVariables(void)
{
    int pnum;
    static event_t st_notify = { ev_keyup, AM_MSGENTERED, 0, 0 };

    automapactive = true;
    fb = I_VideoBuffer;

    f_oldloc.x = INT_MAX;
    amclock = 0;
    lightlev = 0;

    m_paninc.x = m_paninc.y = 0;
    ftom_zoommul = FRACUNIT;
    mtof_zoommul = FRACUNIT;

    m_w = FTOM(f_w);
    m_h = FTOM(f_h);

    // find player to center on initially
    if (playeringame[consoleplayer])
    {
        plr = &players[consoleplayer];
    }
    else
    {
        plr = &players[0];

	for (pnum=0;pnum<MAXPLAYERS;pnum++)
        {
	    if (playeringame[pnum])
            {
                plr = &players[pnum];
		break;
            }
        }
    }

    m_x = plr->mo->x - m_w/2;
    m_y = plr->mo->y - m_h/2;
    AM_changeWindowLoc();

    // for saving & restoring
    old_m_x = m_x;
    old_m_y = m_y;
    old_m_w = m_w;
    old_m_h = m_h;

    // inform the status bar of the change
    ST_Responder(&st_notify);

}

//
// 
//
void AM_loadPics(void)
{
    int i;
    char namebuf[9];
  
    for (i=0;i<10;i++)
    {
	DEH_snprintf(namebuf, 9, "AMMNUM%d", i);
	marknums[i] = W_CacheLumpName(namebuf, PU_STATIC);
    }

}

void AM_unloadPics(void)
{
    int i;
    char namebuf[9];
  
    for (i=0;i<10;i++)
    {
	DEH_snprintf(namebuf, 9, "AMMNUM%d", i);
	W_ReleaseLumpName(namebuf);
    }
}

void AM_clearMarks(void)
{
    int i;

    for (i=0;i<AM_NUMMARKPOINTS;i++)
	markpoints[i].x = -1; // means empty
    markpointnum = 0;
}

//
// should be called at the start of every level
// right now, i figure it out myself
//
void AM_LevelInit(void)
{
    f_x = f_y = 0;
    f_w = finit_width;
    f_h = finit_height;

    AM_clearMarks();

    AM_findMinMaxBoundaries();
    scale_mtof = FixedDiv(min_scale_mtof, (int) (0.7*FRACUNIT));
    if (scale_mtof > max_scale_mtof)
	scale_mtof = min_scale_mtof;
    scale_ftom = FixedDiv(FRACUNIT, scale_mtof);
}




//
//
//
void AM_Stop (void)
{
    static event_t st_notify = { 0, ev_keyup, AM_MSGEXITED, 0 };

    AM_unloadPics();
    automapactive = false;
    ST_Responder(&st_notify);
    stopped = true;
}

//
//
//
void AM_Start (void)
{
    static int lastlevel = -1, lastepisode = -1;

    if (!stopped) AM_Stop();
    stopped = false;
    if (lastlevel != gamemap || lastepisode != gameepisode)
    {
	AM_LevelInit();
	lastlevel = gamemap;
	lastepisode = gameepisode;
    }
    AM_initVariables();
    AM_loadPics();
}

// MAPSHOT's zoom (2026-11-18): the scale, and a scale that fits the
// player's sector with a margin round it (at least 256 units each way
// of the player), centred on the player. The sector's lines farther
// than 1024 units away are left out: id's maps often share one sector
// between rooms far apart.
fixed_t AM_GetScale(void)
{
    return scale_mtof;
}

void AM_SetScale(fixed_t scale)
{
    if (scale < min_scale_mtof)
        scale = min_scale_mtof;
    if (scale > max_scale_mtof)
        scale = max_scale_mtof;
    scale_mtof = scale;
    scale_ftom = FixedDiv(FRACUNIT, scale_mtof);
    AM_activateNewScale();
}

void AM_ZoomToSector(void)
{
    sector_t *sec;
    double px, py, hx = 0, hy = 0;
    int i;

    if (plr == NULL || plr->mo == NULL)
        return;
    sec = plr->mo->subsector->sector;
    px = (double) plr->mo->x / FRACUNIT;
    py = (double) plr->mo->y / FRACUNIT;
    for (i = 0; i < sec->linecount; i++)
    {
        const fixed_t *b = sec->lines[i]->bbox;
        double l = px - (double) b[BOXLEFT] / FRACUNIT, r = (double) b[BOXRIGHT] / FRACUNIT - px;
        double d = py - (double) b[BOXBOTTOM] / FRACUNIT, u = (double) b[BOXTOP] / FRACUNIT - py;
        double nx = -l > -r ? -l : -r, ny = -d > -u ? -d : -u;   // >0: that far outside the line's box
        if ((nx > 0 ? nx : 0) > 1024 || (ny > 0 ? ny : 0) > 1024)
            continue;
        if (l > hx) hx = l;
        if (r > hx) hx = r;
        if (d > hy) hy = d;
        if (u > hy) hy = u;
    }
    if (hx < hy) hx = hy;             // 2026-12-03: the map turns with the facing, so
    hy = hx;                          // the same reach every way
    hx = hx * 1.25 + 64;
    hy = hy * 1.25 + 64;
    if (hx < 256)
        hx = 256;
    if (hy < 256)
        hy = 256;
    hx = f_w / (2 * hx);
    hy = f_h / (2 * hy);
    AM_SetScale((fixed_t) ((hx < hy ? hx : hy) * FRACUNIT));
}

// The view the last AM_Drawer drew (2026-11-18, MAPSHOT): the map
// coordinates of the window's lower left corner, map units per pixel,
// and the window size in pixels. A pixel (px, py) is the map point
// (x0 + px * upp, y0 + (h - py) * upp).
void AM_ViewRotation(double *rot, double *cx, double *cy)
{
    *rot = (double) am_rot * 360.0 / 4294967296.0;
    *cx = (double) am_rcx / FRACUNIT;
    *cy = (double) am_rcy / FRACUNIT;
}

void AM_ViewInfo(double *x0, double *y0, double *upp, int *w, int *h)
{
    *x0 = (double) m_x / FRACUNIT;
    *y0 = (double) m_y / FRACUNIT;
    *upp = (double) FRACUNIT / scale_mtof;
    *w = f_w;
    *h = f_h;
}

//
// set the window scale to the maximum size
//
void AM_minOutWindowScale(void)
{
    scale_mtof = min_scale_mtof;
    scale_ftom = FixedDiv(FRACUNIT, scale_mtof);
    AM_activateNewScale();
}

//
// set the window scale to the minimum size
//
void AM_maxOutWindowScale(void)
{
    scale_mtof = max_scale_mtof;
    scale_ftom = FixedDiv(FRACUNIT, scale_mtof);
    AM_activateNewScale();
}


//
// Handle events (user inputs) in automap mode
//
boolean
AM_Responder
( event_t*	ev )
{

    int rc;
    static int bigstate=0;
    static char buffer[20];
    int key;

    rc = false;

    if (ev->type == ev_joystick && joybautomap >= 0
        && (ev->data1 & (1 << joybautomap)) != 0)
    {
        joywait = I_GetTime() + 5;

        if (!automapactive)
        {
            AM_Start ();
            viewactive = false;
        }
        else
        {
            bigstate = 0;
            viewactive = true;
            AM_Stop ();
        }

        return true;
    }

    if (!automapactive)
    {
	if (ev->type == ev_keydown && ev->data1 == key_map_toggle)
	{
	    AM_Start ();
	    viewactive = false;
	    rc = true;
	}
    }
    else if (ev->type == ev_keydown)
    {
	rc = true;
        key = ev->data1;

        if (key == key_map_east)          // pan right
        {
            if (!followplayer) m_paninc.x = FTOM(F_PANINC);
            else rc = false;
        }
        else if (key == key_map_west)     // pan left
        {
            if (!followplayer) m_paninc.x = -FTOM(F_PANINC);
            else rc = false;
        }
        else if (key == key_map_north)    // pan up
        {
            if (!followplayer) m_paninc.y = FTOM(F_PANINC);
            else rc = false;
        }
        else if (key == key_map_south)    // pan down
        {
            if (!followplayer) m_paninc.y = -FTOM(F_PANINC);
            else rc = false;
        }
        else if (key == key_map_zoomout)  // zoom out
        {
            mtof_zoommul = M_ZOOMOUT;
            ftom_zoommul = M_ZOOMIN;
        }
        else if (key == key_map_zoomin)   // zoom in
        {
            mtof_zoommul = M_ZOOMIN;
            ftom_zoommul = M_ZOOMOUT;
        }
        else if (key == key_map_toggle)
        {
            bigstate = 0;
            viewactive = true;
            AM_Stop ();
        }
        else if (key == key_map_maxzoom)
        {
            bigstate = !bigstate;
            if (bigstate)
            {
                AM_saveScaleAndLoc();
                AM_minOutWindowScale();
            }
            else AM_restoreScaleAndLoc();
        }
        else if (key == key_map_follow)
        {
            followplayer = !followplayer;
            f_oldloc.x = INT_MAX;
            if (followplayer)
                plr->message = DEH_String(AMSTR_FOLLOWON);
            else
                plr->message = DEH_String(AMSTR_FOLLOWOFF);
        }
        else if (key == key_map_grid)
        {
            grid = !grid;
            if (grid)
                plr->message = DEH_String(AMSTR_GRIDON);
            else
                plr->message = DEH_String(AMSTR_GRIDOFF);
        }
        else if (key == key_map_mark)
        {
            M_snprintf(buffer, sizeof(buffer), "%s %d",
                       DEH_String(AMSTR_MARKEDSPOT), markpointnum);
            plr->message = buffer;
            AM_addMark();
        }
        else if (key == key_map_clearmark)
        {
            AM_clearMarks();
            plr->message = DEH_String(AMSTR_MARKSCLEARED);
        }
        else
        {
            rc = false;
        }

        if ((!deathmatch || gameversion <= exe_doom_1_8)
         && cht_CheckCheat(&cheat_amap, ev->data2))
        {
            rc = false;
            cheating = (cheating + 1) % 3;
        }
    }
    else if (ev->type == ev_keyup)
    {
        rc = false;
        key = ev->data1;

        if (key == key_map_east)
        {
            if (!followplayer) m_paninc.x = 0;
        }
        else if (key == key_map_west)
        {
            if (!followplayer) m_paninc.x = 0;
        }
        else if (key == key_map_north)
        {
            if (!followplayer) m_paninc.y = 0;
        }
        else if (key == key_map_south)
        {
            if (!followplayer) m_paninc.y = 0;
        }
        else if (key == key_map_zoomout || key == key_map_zoomin)
        {
            mtof_zoommul = FRACUNIT;
            ftom_zoommul = FRACUNIT;
        }
    }

    return rc;

}


//
// Zooming
//
void AM_changeWindowScale(void)
{

    // Change the scaling multipliers
    scale_mtof = FixedMul(scale_mtof, mtof_zoommul);
    scale_ftom = FixedDiv(FRACUNIT, scale_mtof);

    if (scale_mtof < min_scale_mtof)
	AM_minOutWindowScale();
    else if (scale_mtof > max_scale_mtof)
	AM_maxOutWindowScale();
    else
	AM_activateNewScale();
}


//
//
//
void AM_doFollowPlayer(void)
{

    if (f_oldloc.x != plr->mo->x || f_oldloc.y != plr->mo->y)
    {
	m_x = FTOM(MTOF(plr->mo->x)) - m_w/2;
	m_y = FTOM(MTOF(plr->mo->y)) - m_h/2;
	m_x2 = m_x + m_w;
	m_y2 = m_y + m_h;
	f_oldloc.x = plr->mo->x;
	f_oldloc.y = plr->mo->y;

	//  m_x = FTOM(MTOF(plr->mo->x - m_w/2));
	//  m_y = FTOM(MTOF(plr->mo->y - m_h/2));
	//  m_x = plr->mo->x - m_w/2;
	//  m_y = plr->mo->y - m_h/2;

    }

}

//
//
//
void AM_updateLightLev(void)
{
    static int nexttic = 0;
    //static int litelevels[] = { 0, 3, 5, 6, 6, 7, 7, 7 };
    static int litelevels[] = { 0, 4, 7, 10, 12, 14, 15, 15 };
    static int litelevelscnt = 0;
   
    // Change light level
    if (amclock>nexttic)
    {
	lightlev = litelevels[litelevelscnt++];
	if (litelevelscnt == arrlen(litelevels)) litelevelscnt = 0;
	nexttic = amclock + 6 - (amclock % 6);
    }

}


//
// Updates on Game Tick
//
void AM_Ticker (void)
{

    if (!automapactive)
	return;
    // No player to follow (2026-12-05): a training game crashed here, in
    // AM_doFollowPlayer, with plr or plr->mo NULL.
    if (plr == NULL || plr->mo == NULL)
	return;

    amclock++;

    if (followplayer)
	AM_doFollowPlayer();

    // Change the zoom if necessary
    if (ftom_zoommul != FRACUNIT)
	AM_changeWindowScale();

    // Change x,y location
    if (m_paninc.x || m_paninc.y)
	AM_changeWindowLoc();

    // Update light level
    // AM_updateLightLev();

}


//
// Clear automap frame buffer.
//
void AM_clearFB(int color)
{
    memset(fb, color, f_w*f_h*sizeof(*fb));
}


//
// Automap clipping of lines.
//
// Based on Cohen-Sutherland clipping algorithm but with a slightly
// faster reject and precalculated slopes.  If the speed is needed,
// use a hash algorithm to handle  the common cases.
//
boolean
AM_clipMline
( mline_t*	ml,
  fline_t*	fl )
{
    enum
    {
	LEFT	=1,
	RIGHT	=2,
	BOTTOM	=4,
	TOP	=8
    };
    
    register int	outcode1 = 0;
    register int	outcode2 = 0;
    register int	outside;
    
    fpoint_t	tmp;
    int		dx;
    int		dy;

    
#define DOOUTCODE(oc, mx, my) \
    (oc) = 0; \
    if ((my) < 0) (oc) |= TOP; \
    else if ((my) >= f_h) (oc) |= BOTTOM; \
    if ((mx) < 0) (oc) |= LEFT; \
    else if ((mx) >= f_w) (oc) |= RIGHT;

    
    // do trivial rejects and outcodes
    if (ml->a.y > m_y2)
	outcode1 = TOP;
    else if (ml->a.y < m_y)
	outcode1 = BOTTOM;

    if (ml->b.y > m_y2)
	outcode2 = TOP;
    else if (ml->b.y < m_y)
	outcode2 = BOTTOM;
    
    if (outcode1 & outcode2)
	return false; // trivially outside

    if (ml->a.x < m_x)
	outcode1 |= LEFT;
    else if (ml->a.x > m_x2)
	outcode1 |= RIGHT;
    
    if (ml->b.x < m_x)
	outcode2 |= LEFT;
    else if (ml->b.x > m_x2)
	outcode2 |= RIGHT;
    
    if (outcode1 & outcode2)
	return false; // trivially outside

    // transform to frame-buffer coordinates.
    fl->a.x = CXMTOF(ml->a.x);
    fl->a.y = CYMTOF(ml->a.y);
    fl->b.x = CXMTOF(ml->b.x);
    fl->b.y = CYMTOF(ml->b.y);

    DOOUTCODE(outcode1, fl->a.x, fl->a.y);
    DOOUTCODE(outcode2, fl->b.x, fl->b.y);

    if (outcode1 & outcode2)
	return false;

    while (outcode1 | outcode2)
    {
	// may be partially inside box
	// find an outside point
	if (outcode1)
	    outside = outcode1;
	else
	    outside = outcode2;
	
	// clip to each side
	if (outside & TOP)
	{
	    dy = fl->a.y - fl->b.y;
	    dx = fl->b.x - fl->a.x;
	    tmp.x = fl->a.x + (dx*(fl->a.y))/dy;
	    tmp.y = 0;
	}
	else if (outside & BOTTOM)
	{
	    dy = fl->a.y - fl->b.y;
	    dx = fl->b.x - fl->a.x;
	    tmp.x = fl->a.x + (dx*(fl->a.y-f_h))/dy;
	    tmp.y = f_h-1;
	}
	else if (outside & RIGHT)
	{
	    dy = fl->b.y - fl->a.y;
	    dx = fl->b.x - fl->a.x;
	    tmp.y = fl->a.y + (dy*(f_w-1 - fl->a.x))/dx;
	    tmp.x = f_w-1;
	}
	else if (outside & LEFT)
	{
	    dy = fl->b.y - fl->a.y;
	    dx = fl->b.x - fl->a.x;
	    tmp.y = fl->a.y + (dy*(-fl->a.x))/dx;
	    tmp.x = 0;
	}
        else
        {
            tmp.x = 0;
            tmp.y = 0;
        }

	if (outside == outcode1)
	{
	    fl->a = tmp;
	    DOOUTCODE(outcode1, fl->a.x, fl->a.y);
	}
	else
	{
	    fl->b = tmp;
	    DOOUTCODE(outcode2, fl->b.x, fl->b.y);
	}
	
	if (outcode1 & outcode2)
	    return false; // trivially outside
    }

    return true;
}
#undef DOOUTCODE


//
// Classic Bresenham w/ whatever optimizations needed for speed
//
void
AM_drawFline
( fline_t*	fl,
  int		color )
{
    register int x;
    register int y;
    register int dx;
    register int dy;
    register int sx;
    register int sy;
    register int ax;
    register int ay;
    register int d;
    
    static int fuck = 0;

    // For debugging only
    if (      fl->a.x < 0 || fl->a.x >= f_w
	   || fl->a.y < 0 || fl->a.y >= f_h
	   || fl->b.x < 0 || fl->b.x >= f_w
	   || fl->b.y < 0 || fl->b.y >= f_h)
    {
        DEH_fprintf(stderr, "fuck %d \r", fuck++);
	return;
    }

#define PUTDOT(xx,yy,cc) fb[(yy)*f_w+(xx)]=(cc)

    dx = fl->b.x - fl->a.x;
    ax = 2 * (dx<0 ? -dx : dx);
    sx = dx<0 ? -1 : 1;

    dy = fl->b.y - fl->a.y;
    ay = 2 * (dy<0 ? -dy : dy);
    sy = dy<0 ? -1 : 1;

    x = fl->a.x;
    y = fl->a.y;

    if (ax > ay)
    {
	d = ay - ax/2;
	while (1)
	{
	    PUTDOT(x,y,color);
	    if (x == fl->b.x) return;
	    if (d>=0)
	    {
		y += sy;
		d -= ax;
	    }
	    x += sx;
	    d += ay;
	}
    }
    else
    {
	d = ax - ay/2;
	while (1)
	{
	    PUTDOT(x, y, color);
	    if (y == fl->b.y) return;
	    if (d >= 0)
	    {
		x += sx;
		d -= ay;
	    }
	    y += sy;
	    d += ax;
	}
    }
}


//
// Clip lines, draw visible part sof lines.
//
void
AM_drawMline
( mline_t*	ml,
  int		color )
{
    static fline_t fl;
    mline_t r = *ml;                  // 2026-12-03: turned to the player's facing (AM_rotatePoint)

    AM_rotatePoint(&r.a.x, &r.a.y);
    AM_rotatePoint(&r.b.x, &r.b.y);
    if (AM_clipMline(&r, &fl))
	AM_drawFline(&fl, color); // draws it on frame buffer using fb coords
}



//
// Draws flat (floor/ceiling tile) aligned grid lines.
//
void AM_drawGrid(int color)
{
    fixed_t x, y;
    fixed_t start, end;
    mline_t ml;

    // Figure out start of vertical gridlines
    start = m_x;
    if ((start-bmaporgx)%(MAPBLOCKUNITS<<FRACBITS))
	start += (MAPBLOCKUNITS<<FRACBITS)
	    - ((start-bmaporgx)%(MAPBLOCKUNITS<<FRACBITS));
    end = m_x + m_w;

    // draw vertical gridlines
    ml.a.y = m_y;
    ml.b.y = m_y+m_h;
    for (x=start; x<end; x+=(MAPBLOCKUNITS<<FRACBITS))
    {
	ml.a.x = x;
	ml.b.x = x;
	AM_drawMline(&ml, color);
    }

    // Figure out start of horizontal gridlines
    start = m_y;
    if ((start-bmaporgy)%(MAPBLOCKUNITS<<FRACBITS))
	start += (MAPBLOCKUNITS<<FRACBITS)
	    - ((start-bmaporgy)%(MAPBLOCKUNITS<<FRACBITS));
    end = m_y + m_h;

    // draw horizontal gridlines
    ml.a.x = m_x;
    ml.b.x = m_x + m_w;
    for (y=start; y<end; y+=(MAPBLOCKUNITS<<FRACBITS))
    {
	ml.a.y = y;
	ml.b.y = y;
	AM_drawMline(&ml, color);
    }

}

//
// Determines visible lines, draws them.
// This is LineDef based, not LineSeg based.
//
// A switch (2026-12-20, the user's): a line whose front side has a switch texture
// (p_switch.c's switchlist, pressed or not), as P_ChangeSwitchTexture finds it, and
// still an action: a used one-shot switch has lost its special and draws as a wall.
static boolean AM_isSwitch(const line_t *li)
{
    const side_t *sd = &sides[li->sidenum[0]];
    int i;
    if (li->special == 0)
        return false;
    for (i = 0; i < numswitches * 2; i++)
        if (switchlist[i] == sd->toptexture || switchlist[i] == sd->midtexture
            || switchlist[i] == sd->bottomtexture)
            return true;
    return false;
}

// Switch sightings in the log (2026-12-21, the user's): switches draw as
// plain walls on every map (the blue line of 2026-12-20 is gone -- the log
// line makes it unnecessary), and the first time a switch line is seen
// (ML_MAPPED set in R_RenderWallRange) the log records where the player
// stood -- never the switch's own coordinates. That stand is a point the
// VLM can send a trial waypoint back to; the switch itself it finds from
// there. A switch already mapped in a loaded save never gets a first
// sighting, so AM_LogMappedSwitches notes its existence on load, with no
// position: the player is not standing where it was seen.
// Since 2026-12-30 the sighting is of the switch's face, its front side, the side
// USE works from (r_segs.c): the back of a two-sided switch line drawn first (a
// low console seen from the far side) no longer logs a stand facing the blank side.
// Kept per level load (line_t frontseen), so a switch seen again after a load
// logs a stand again.
// No log line since 2026-12-30 (the user's): CONSULT_ON_SWITCH_SEEN's call
// (RL_SwitchSeen) tells the VLM instead; [SWITCH] mapped on load went with it.
void AM_SwitchSeen(line_t *li)
{
    mobj_t *mo = players[consoleplayer].mo;
    li->frontseen = true;
    if (!(li->flags & LINE_NEVERSEE) && AM_isSwitch(li))
    {
#if 0
        printf("[SWITCH] first seen: player at (%d, %d)\n",
               mo ? (int) (mo->x >> FRACBITS) : 0,
               mo ? (int) (mo->y >> FRACBITS) : 0);
        fflush(stdout);
#endif
        if (mo)
            RL_SwitchSeen(mo->x >> FRACBITS, mo->y >> FRACBITS);
    }
}

#if 0   // [SWITCH] mapped on load, until 2026-12-30
void AM_LogMappedSwitches(void)
{
    int i;
    for (i = 0; i < numlines; i++)
        if ((lines[i].flags & ML_MAPPED) && !(lines[i].flags & LINE_NEVERSEE)
            && AM_isSwitch(&lines[i]))
        {
            printf("[SWITCH] mapped: a switch has been seen\n");
            fflush(stdout);
        }
}
#endif

// Key sightings in the log, the same way as switches: keys draw on no
// map, and the first time a key sprite is projected on screen the log
// records which key and where the player stood -- never the key's own
// coordinates. That stand is a point the VLM can send the policy back
// to; the key itself it finds from there. A key already seen in a
// loaded save never gets a first sighting, so AM_LogMappedKeys notes
// its existence on load, with no position. A pickup is logged too, so
// a sighting lead can be closed.
// No key log lines since 2026-12-30 (the user's: logging the world's state
// felt like cheating): a first sighting brings the VLM's key_seen call
// instead (RL_KeySeen), and a load forgets the sightings (AM_ForgetKeySightings),
// so a key still lying there calls again once seen anew.
static const char *AM_KeyName(const mobj_t *mo)
{
    switch (mo->sprite)
    {
      case SPR_BKEY: return "blue keycard";
      case SPR_YKEY: return "yellow keycard";
      case SPR_RKEY: return "red keycard";
      case SPR_BSKU: return "blue skull key";
      case SPR_YSKU: return "yellow skull key";
      case SPR_RSKU: return "red skull key";
      default:       return NULL;
    }
}

void AM_KeySeen(mobj_t *mo)
{
    const char *name = AM_KeyName(mo);
    mobj_t *player = players[consoleplayer].mo;
    if (name && !(mo->flags & MF_KEYSEEN))
    {
        mo->flags |= MF_KEYSEEN;
#if 0
        printf("[KEY] first seen: %s, player at (%d, %d)\n", name,
               player ? (int) (player->x >> FRACBITS) : 0,
               player ? (int) (player->y >> FRACBITS) : 0);
        fflush(stdout);
#endif
        if (player)
            RL_KeySeen(player->x >> FRACBITS, player->y >> FRACBITS);
    }
}

void AM_ForgetKeySightings(void)
{
    thinker_t *th;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
        if (th->function.acp1 == (actionf_p1) P_MobjThinker)
            ((mobj_t *) th)->flags &= ~MF_KEYSEEN;
}

#if 0   // [KEY] mapped on load and [KEY] picked up, until 2026-12-30
void AM_LogMappedKeys(void)
{
    thinker_t *th;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *mo;
        const char *name;
        if (th->function.acp1 != (actionf_p1) P_MobjThinker)
            continue;
        mo = (mobj_t *) th;
        name = AM_KeyName(mo);
        if (name && (mo->flags & MF_KEYSEEN))
        {
            printf("[KEY] mapped: a %s has been seen\n", name);
            fflush(stdout);
        }
    }
}

void AM_KeyPickedUp(mobj_t *mo)
{
    const char *name = AM_KeyName(mo);
    mobj_t *player = players[consoleplayer].mo;
    if (name)
    {
        printf("[KEY] picked up: %s, player at (%d, %d)\n", name,
               player ? (int) (player->x >> FRACBITS) : 0,
               player ? (int) (player->y >> FRACBITS) : 0);
        fflush(stdout);
    }
}
#endif

void AM_drawWalls(void)
{
    int i;
    static mline_t l;

    for (i=0;i<numlines;i++)
    {
	l.a.x = lines[i].v1->x;
	l.a.y = lines[i].v1->y;
	l.b.x = lines[i].v2->x;
	l.b.y = lines[i].v2->y;
	if (cheating || (lines[i].flags & ML_MAPPED))
	{
	    if ((lines[i].flags & LINE_NEVERSEE) && !cheating)
		continue;
	    if (!lines[i].backsector)
	    {
		AM_drawMline(&l, WALLCOLORS+lightlev);
	    }
	    else
	    {
		if (lines[i].special == 39)
		{ // teleporters
		    AM_drawMline(&l, WALLCOLORS+WALLRANGE/2);
		}
		else if (lines[i].flags & ML_SECRET) // secret door
		{
		    if (cheating) AM_drawMline(&l, SECRETWALLCOLORS + lightlev);
		    else AM_drawMline(&l, WALLCOLORS+lightlev);
		}
		else if (lines[i].backsector->floorheight
			   != lines[i].frontsector->floorheight) {
		    AM_drawMline(&l, FDWALLCOLORS + lightlev); // floor level change
		}
		else if (lines[i].backsector->ceilingheight
			   != lines[i].frontsector->ceilingheight) {
		    AM_drawMline(&l, CDWALLCOLORS+lightlev); // ceiling level change
		}
		else if (cheating) {
		    AM_drawMline(&l, TSWALLCOLORS+lightlev);
		}
	    }
	}
	else if (plr->powers[pw_allmap])
	{
	    if (!(lines[i].flags & LINE_NEVERSEE)) AM_drawMline(&l, GRAYS+3);
	}
    }
}


// Damaging floors filled solid orange (2026-12-04): nukage, slime, lava and
// the exit floor (sector specials 4, 5, 7, 11, 16; d_rlenv.c's RL_HurtFloor),
// under the walls, so the walls still show their edges. Each of the
// sector's subsectors (convex) filled as the hull of its segs' vertices; a
// subsector shown once the player has seen one of its lines, as the walls are.
// In the policy's grayscale map input it is gray 167, the only filled area and
// apart from every line: background 0, walls' red 76, waypoint 101, browns and
// grays up to 138, yellow 226, white 239. Dark red (REDS + 10) was gray 38,
// about a downscaled wall line's.
// #define HURTCOLORS	(REDS + 10)   (dark red, the first try that day)
#define HURTCOLORS	214             // orange: 255, 143, 59

static boolean AM_hurtFloor(const sector_t *s)
{
    return s->special == 4 || s->special == 5 || s->special == 7 || s->special == 11 || s->special == 16;
}

static int AM_hullCmp(const void *a, const void *b)
{
    const double *p = a, *q = b;
    return p[2] < q[2] ? -1 : p[2] > q[2];
}

static void AM_drawHurtFloors(void)
{
    int i, j, k, n, px, py;
    double pt[64][3], cx, cy, minx, maxx, miny, maxy;

    for (i = 0; i < numsubsectors; i++)
    {
        subsector_t *ss = &subsectors[i];
        boolean seen = cheating != 0;
        if (ss->sector == NULL || !AM_hurtFloor(ss->sector) || ss->numlines < 2)
            continue;
        n = 0;
        for (j = 0; j < ss->numlines && n < 62; j++)
        {
            seg_t *sg = &segs[ss->firstline + j];
            vertex_t *v[2];
            v[0] = sg->v1;
            v[1] = sg->v2;
            if (sg->linedef != NULL && (sg->linedef->flags & ML_MAPPED))
                seen = true;
            for (k = 0; k < 2; k++)
            {
                fixed_t x = v[k]->x, y = v[k]->y;
                AM_rotatePoint(&x, &y);
                pt[n][0] = f_x + (double) FixedMul(x - m_x, scale_mtof) / FRACUNIT;
                pt[n][1] = f_y + f_h - (double) FixedMul(y - m_y, scale_mtof) / FRACUNIT;
                n++;
            }
        }
        if (!seen && !plr->powers[pw_allmap])
            continue;
        cx = cy = 0;
        for (k = 0; k < n; k++)
        {
            cx += pt[k][0];
            cy += pt[k][1];
        }
        cx /= n;
        cy /= n;
        minx = maxx = pt[0][0];
        miny = maxy = pt[0][1];
        for (k = 0; k < n; k++)
        {
            pt[k][2] = atan2(pt[k][1] - cy, pt[k][0] - cx);   // around the centre: the convex outline in order
            if (pt[k][0] < minx) minx = pt[k][0];
            if (pt[k][0] > maxx) maxx = pt[k][0];
            if (pt[k][1] < miny) miny = pt[k][1];
            if (pt[k][1] > maxy) maxy = pt[k][1];
        }
        if (maxx < f_x || minx >= f_x + f_w || maxy < f_y || miny >= f_y + f_h)
            continue;
        qsort(pt, n, sizeof(pt[0]), AM_hullCmp);
        if (minx < f_x) minx = f_x;
        if (maxx > f_x + f_w - 1) maxx = f_x + f_w - 1;
        if (miny < f_y) miny = f_y;
        if (maxy > f_y + f_h - 1) maxy = f_y + f_h - 1;
        for (py = (int) floor(miny); py <= (int) ceil(maxy) && py < f_y + f_h; py++)
            for (px = (int) floor(minx); px <= (int) ceil(maxx) && px < f_x + f_w; px++)
            {
                double sx = px + 0.5, sy = py + 0.5;
                boolean in = true;
                for (k = 0; k < n && in; k++)
                {
                    const double *a = pt[k], *b = pt[(k + 1) % n];
                    in = (b[0] - a[0]) * (sy - a[1]) - (b[1] - a[1]) * (sx - a[0]) >= -1e-6;
                }
                if (in && px >= f_x && py >= f_y)
                    fb[py * f_w + px] = HURTCOLORS;
            }
    }
}

//
// Rotation in 2D.
// Used to rotate player arrow line character.
//
void
AM_rotate
( fixed_t*	x,
  fixed_t*	y,
  angle_t	a )
{
    fixed_t tmpx;

    tmpx =
	FixedMul(*x,finecosine[a>>ANGLETOFINESHIFT])
	- FixedMul(*y,finesine[a>>ANGLETOFINESHIFT]);
    
    *y   =
	FixedMul(*x,finesine[a>>ANGLETOFINESHIFT])
	+ FixedMul(*y,finecosine[a>>ANGLETOFINESHIFT]);

    *x = tmpx;
}

void
AM_drawLineCharacter
( mline_t*	lineguy,
  int		lineguylines,
  fixed_t	scale,
  angle_t	angle,
  int		color,
  fixed_t	x,
  fixed_t	y )
{
    int		i;
    mline_t	l;

    for (i=0;i<lineguylines;i++)
    {
	l.a.x = lineguy[i].a.x;
	l.a.y = lineguy[i].a.y;

	if (scale)
	{
	    l.a.x = FixedMul(scale, l.a.x);
	    l.a.y = FixedMul(scale, l.a.y);
	}

	if (angle)
	    AM_rotate(&l.a.x, &l.a.y, angle);

	l.a.x += x;
	l.a.y += y;

	l.b.x = lineguy[i].b.x;
	l.b.y = lineguy[i].b.y;

	if (scale)
	{
	    l.b.x = FixedMul(scale, l.b.x);
	    l.b.y = FixedMul(scale, l.b.y);
	}

	if (angle)
	    AM_rotate(&l.b.x, &l.b.y, angle);
	
	l.b.x += x;
	l.b.y += y;

	AM_drawMline(&l, color);
    }
}

// The player on the map (2026-12-03): a filled triangle along the facing, len
// pixels nose to tail and 2 * half wide at any zoom, its centroid on the player
// -- solid, so it survives the policy's area resize where the 1-pixel line
// arrow doesn't. Every map draws it at 7 x 6 (the policy's at 24 x 18 and
// Tab's at 10 x 8 before); on the egocentric (policy's) map it always points up.
static void AM_drawFilledArrow(fixed_t x, fixed_t y, angle_t angle, int color, int len, int half)
{
    double a, cx, cy, fx, fy;
    double vx[3], vy[3], minx, maxx, miny, maxy;
    int i, px, py;

    AM_rotatePoint(&x, &y);
    a = (double) (angle_t) (angle + am_rot) * (2 * 3.14159265358979 / 4294967296.0);
    cx = CXMTOF(x);
    cy = CYMTOF(y);
    fx = cos(a);
    fy = -sin(a);                     // fb y grows down

    vx[0] = cx + fx * len * 2 / 3;                 // the nose
    vy[0] = cy + fy * len * 2 / 3;
    vx[1] = cx - fx * len / 3 - fy * half;
    vy[1] = cy - fy * len / 3 + fx * half;
    vx[2] = cx - fx * len / 3 + fy * half;
    vy[2] = cy - fy * len / 3 - fx * half;
    minx = maxx = vx[0];
    miny = maxy = vy[0];
    for (i = 1; i < 3; i++)
    {
        if (vx[i] < minx) minx = vx[i];
        if (vx[i] > maxx) maxx = vx[i];
        if (vy[i] < miny) miny = vy[i];
        if (vy[i] > maxy) maxy = vy[i];
    }
    for (py = (int) floor(miny); py <= (int) ceil(maxy); py++)
    {
        if (py < f_y || py >= f_y + f_h)
            continue;
        for (px = (int) floor(minx); px <= (int) ceil(maxx); px++)
        {
            double sx = px + 0.5, sy = py + 0.5;            // the pixel's centre in all three edges' half planes
            double e0 = (vx[1] - vx[0]) * (sy - vy[0]) - (vy[1] - vy[0]) * (sx - vx[0]);
            double e1 = (vx[2] - vx[1]) * (sy - vy[1]) - (vy[2] - vy[1]) * (sx - vx[1]);
            double e2 = (vx[0] - vx[2]) * (sy - vy[2]) - (vy[0] - vy[2]) * (sx - vx[2]);
            if (px < f_x || px >= f_x + f_w)
                continue;
            if ((e0 >= 0 && e1 >= 0 && e2 >= 0) || (e0 <= 0 && e1 <= 0 && e2 <= 0))
                fb[py * f_w + px] = color;
        }
    }
}

void AM_drawPlayers(void)
{
    int		i;
    player_t*	p;
    static int 	their_colors[] = { GREENS, GRAYS, BROWNS, REDS };
    int		their_color = -1;
    int		color;

    if (!netgame)
    {
	// 2026-12-03: the filled arrow, as the policy's map draws it
	// (AM_drawFilledArrow); the line arrow (cheat_player_arrow under
	// IDDT, player_arrow otherwise) before. A netgame keeps the line arrows.
	AM_drawFilledArrow(plr->mo->x, plr->mo->y, plr->mo->angle, WHITE, 7, 3);   // 10, 4 before; 16, 6 before that
	return;
    }

    for (i=0;i<MAXPLAYERS;i++)
    {
	their_color++;
	p = &players[i];

	if ( (deathmatch && !singledemo) && p != plr)
	    continue;

	if (!playeringame[i])
	    continue;

	if (p->powers[pw_invisibility])
	    color = 246; // *close* to black
	else
	    color = their_colors[their_color];
	
	AM_drawLineCharacter
	    (player_arrow, arrlen(player_arrow), 0, p->mo->angle,
	     color, p->mo->x, p->mo->y);
    }

}

void
AM_drawThings
( int	colors,
  int 	colorrange)
{
    int		i;
    mobj_t*	t;

    for (i=0;i<numsectors;i++)
    {
	t = sectors[i].thinglist;
	while (t)
	{
	    AM_drawLineCharacter
		(thintriangle_guy, arrlen(thintriangle_guy),
		 16<<FRACBITS, t->angle, colors+lightlev, t->x, t->y);
	    t = t->snext;
	}
    }
}

void AM_drawMarks(void)
{
    int i, fx, fy, w, h;

    for (i=0;i<AM_NUMMARKPOINTS;i++)
    {
	if (markpoints[i].x != -1)
	{
	    fixed_t mx = markpoints[i].x, my = markpoints[i].y;
	    //      w = SHORT(marknums[i]->width);
	    //      h = SHORT(marknums[i]->height);
	    w = 5; // because something's wrong with the wad, i guess
	    h = 6; // because something's wrong with the wad, i guess
	    AM_rotatePoint(&mx, &my);
	    fx = CXMTOF(mx);
	    fy = CYMTOF(my);
	    if (fx >= f_x && fx <= f_w - w && fy >= f_y && fy <= f_h - h)
		V_DrawPatch(fx, fy, marknums[i]);
	}
    }

}

// The WAYPOINT (2026-11-18): a black-outlined square in the marker colour (DC_WP_CORE);
// 2026-12-03 a filled dark green square, WP_DISC_W x WP_DISC_H pixels at any zoom (square
// on screen, whose pixels show 1.2 times as tall as wide; a circle at first, too small
// to see in the policy's 128x80), written to fb
// (V_DrawFilledBox writes the screen, never the offscreen map's buffer).
// #define WP_DISC_W 8
// #define WP_DISC_W 6
#define WP_DISC_W 7
// #define WP_DISC_H 7
// #define WP_DISC_H 5
#define WP_DISC_H 6
// The policy's map (AM_DrawOffscreen at the policy's size, 2026-12-14): a 3 x 3
// square there, where 7 x 6 was 2.8 x 2.4 policy pixels after the env's resize.
// #define WP_DISC_SMALL 3
// One pixel since 2026-12-15 (the user's): the 3 x 3 square hid the walls beside it,
// a turn's gap, and its gray (111) was a wall colour's too (GRAYS+3). Drawn in
// palette index 4 (white in Doom's and Freedoom's PLAYPAL, no wall's colour); the
// env's map preprocessing (obs.MAP_WP_INDEX) makes that index 255 under any palette
// tint and every other colour at most 254, so 255 is the waypoint alone.
#define WP_DISC_SMALL 1
#define WP_POLICY_INDEX 4
static int wp_disc_w = WP_DISC_W, wp_disc_h = WP_DISC_H, wp_disc_color = -1;
static void AM_drawWaypoint(void)
{
    int wx, wy, fx, fy, i, j;

    fixed_t mx, my;

    if (!D_WaypointGet(&wx, &wy))
        return;
    mx = wx << FRACBITS;
    my = wy << FRACBITS;
    AM_rotatePoint(&mx, &my);
    fx = CXMTOF(mx);
    fy = CYMTOF(my);
    // if (fx < f_x + 3 || fx > f_x + f_w - 4 || fy < f_y + 3 || fy > f_y + f_h - 4)
    fx -= wp_disc_w / 2;
    fy -= wp_disc_h / 2;
    if (fx < f_x || fx + wp_disc_w > f_x + f_w || fy < f_y || fy + wp_disc_h > f_y + f_h)
        return;
    for (j = 0; j < wp_disc_h; j++)
        for (i = 0; i < wp_disc_w; i++)
            // fb[(fy + j) * f_w + fx + i] = D_Color(DC_WP_CORE);   (the policy's map too, until 2026-12-15)
            fb[(fy + j) * f_w + fx + i] = wp_disc_color >= 0 ? wp_disc_color : D_Color(DC_WP_CORE);
    // The circle's test, per pixel: dx = 2i+1-W, dy = 2j+1-H, drawn where
    // dx*dx*H*H + dy*dy*W*W <= W*W*H*H.
    // V_DrawFilledBox(fx - 3, fy - 3, 7, 7, D_Color(DC_WP_EDGE));
    // V_DrawFilledBox(fx - 2, fy - 2, 5, 5, D_Color(DC_WP_CORE));
}

void AM_drawCrosshair(int color)
{
    fb[(f_w*(f_h+1))/2] = color; // single point for now

}

// The policy's map (2026-12-03, RL_PublishFrame): the automap as Tab draws it
// -- the seen walls and the waypoint (the player as a filled arrow until 2026-12-09) -- into buf, w x h at
// upp map units a pixel, centred on the player, egocentric (facing up), every published
// frame whether or not Tab's map is open; the Tab map's own view is kept.
void AM_DrawOffscreen(pixel_t *buf, int w, int h, int upp)
{
    pixel_t *old_fb = fb;
    player_t *old_plr = plr;
    int old_f[4] = { f_x, f_y, f_w, f_h };
    fixed_t old_m[6] = { m_x, m_y, m_w, m_h, m_x2, m_y2 };
    fixed_t old_scale[2] = { scale_mtof, scale_ftom };
    int old_light = lightlev;

    if (!playeringame[consoleplayer] || players[consoleplayer].mo == NULL)
    {
        memset(buf, BACKGROUND, w * h * sizeof(*buf));
        return;
    }
    fb = buf;
    plr = &players[consoleplayer];
    f_x = f_y = 0;
    f_w = w;
    f_h = h;
    lightlev = 0;
    scale_ftom = upp << FRACBITS;
    scale_mtof = FixedDiv(FRACUNIT, scale_ftom);
    m_w = FTOM(f_w);
    m_h = FTOM(f_h);
    m_x = plr->mo->x - m_w / 2;
    m_y = plr->mo->y - m_h / 2;
    m_x2 = m_x + m_w;
    m_y2 = m_y + m_h;
    V_UseBuffer(buf);

    AM_setRotation(true);
    AM_clearFB(BACKGROUND);
    AM_drawHurtFloors();
    AM_drawWalls();
    // AM_drawWaypoint();   (under the arrow, until 2026-12-09: hidden within ~40 units, where touch needs it)
    // No player marker (2026-12-09): the map is centred on the player and turned to
    // its facing, so a marker always sat at the centre pointing up and told the
    // policy nothing; it covered the waypoint and walls right at the player.
    // AM_drawFilledArrow(plr->mo->x, plr->mo->y, plr->mo->angle, WHITE, 7, 3);   // 24, 9 before   (the arrow, until 2026-12-09)
    if (w < SCREENWIDTH)
    {
        wp_disc_w = wp_disc_h = WP_DISC_SMALL;
        wp_disc_color = WP_POLICY_INDEX;
    }
    AM_drawWaypoint();
    wp_disc_w = WP_DISC_W;
    wp_disc_h = WP_DISC_H;
    wp_disc_color = -1;

    V_RestoreBuffer();
    fb = old_fb;
    plr = old_plr;
    f_x = old_f[0]; f_y = old_f[1]; f_w = old_f[2]; f_h = old_f[3];
    m_x = old_m[0]; m_y = old_m[1]; m_w = old_m[2]; m_h = old_m[3]; m_x2 = old_m[4]; m_y2 = old_m[5];
    scale_mtof = old_scale[0]; scale_ftom = old_scale[1];
    lightlev = old_light;
}

// MAPSHOT's overview (2026-12-20, the user's: the room mapshot showed a stuck consult
// none of the frontier): the mapshot at its own scale (upp map units a pixel) and turn
// (north up since 2026-12-30; the facing up before), on a canvas grown to every seen wall, the player and the waypoint,
// with a 64-unit margin; past maxdim pixels a side, coarser to fit. A malloc'ed w x h
// buffer (NULL without a player); x0, y0 and upp as AM_ViewInfo's, the turn AM_ViewRotation's.
static void AM_overviewGrow(fixed_t x, fixed_t y, double *b)
{
    AM_rotatePoint(&x, &y);
    if (x / 65536.0 < b[0]) b[0] = x / 65536.0;
    if (y / 65536.0 < b[1]) b[1] = y / 65536.0;
    if (x / 65536.0 > b[2]) b[2] = x / 65536.0;
    if (y / 65536.0 > b[3]) b[3] = y / 65536.0;
}

pixel_t *AM_DrawOverview(double upp_in, int maxdim, int *w, int *h, double *x0, double *y0, double *upp)
{
    pixel_t *buf, *old_fb = fb;
    player_t *old_plr = plr;
    int old_f[4] = { f_x, f_y, f_w, f_h };
    fixed_t old_m[6] = { m_x, m_y, m_w, m_h, m_x2, m_y2 };
    fixed_t old_scale[2] = { scale_mtof, scale_ftom };
    int old_light = lightlev, i, wx, wy;
    double b[4], u = upp_in;
    mobj_t *mo;

    if (!playeringame[consoleplayer] || (mo = players[consoleplayer].mo) == NULL)
        return NULL;
    plr = &players[consoleplayer];
    AM_setRotation(false);
    b[0] = b[2] = mo->x / 65536.0;
    b[1] = b[3] = mo->y / 65536.0;
    if (D_WaypointGet(&wx, &wy))
        AM_overviewGrow(wx << FRACBITS, wy << FRACBITS, b);
    for (i = 0; i < numlines; i++)
        if (cheating || ((lines[i].flags & ML_MAPPED) && !(lines[i].flags & LINE_NEVERSEE)))
        {
            AM_overviewGrow(lines[i].v1->x, lines[i].v1->y, b);
            AM_overviewGrow(lines[i].v2->x, lines[i].v2->y, b);
        }
    b[0] -= 64; b[1] -= 64; b[2] += 64; b[3] += 64;
    if (u < 1)
        u = 1;
    if ((b[2] - b[0]) / u > maxdim)
        u = (b[2] - b[0]) / maxdim;
    if ((b[3] - b[1]) / u > maxdim)
        u = (b[3] - b[1]) / maxdim;
    *w = (int) ((b[2] - b[0]) / u + 1);
    *h = (int) ((b[3] - b[1]) / u + 1);
    if (*w > maxdim) *w = maxdim;
    if (*h > maxdim) *h = maxdim;
    buf = malloc(*w * *h * sizeof(*buf));
    if (buf == NULL)
    {
        plr = old_plr;
        return NULL;
    }

    fb = buf;
    f_x = f_y = 0;
    f_w = *w;
    f_h = *h;
    lightlev = 0;
    scale_ftom = (fixed_t) (u * FRACUNIT);
    scale_mtof = FixedDiv(FRACUNIT, scale_ftom);
    m_x = (fixed_t) (b[0] * FRACUNIT);
    m_y = (fixed_t) (b[1] * FRACUNIT);
    m_w = FTOM(f_w);
    m_h = FTOM(f_h);
    m_x2 = m_x + m_w;
    m_y2 = m_y + m_h;
    V_UseBuffer(buf);

    AM_clearFB(BACKGROUND);
    AM_drawHurtFloors();
    AM_drawWalls();
    AM_drawPlayers();
    AM_drawWaypoint();
    *x0 = (double) m_x / FRACUNIT;
    *y0 = (double) m_y / FRACUNIT;
    *upp = (double) scale_ftom / FRACUNIT;

    V_RestoreBuffer();
    fb = old_fb;
    plr = old_plr;
    f_x = old_f[0]; f_y = old_f[1]; f_w = old_f[2]; f_h = old_f[3];
    m_x = old_m[0]; m_y = old_m[1]; m_w = old_m[2]; m_h = old_m[3]; m_x2 = old_m[4]; m_y2 = old_m[5];
    scale_mtof = old_scale[0]; scale_ftom = old_scale[1];
    lightlev = old_light;
    return buf;
}

void AM_Drawer (void)
{
    if (!automapactive) return;
    if (plr == NULL || plr->mo == NULL) return;   // as AM_Ticker (2026-12-05)

    AM_setRotation(false);
    AM_clearFB(BACKGROUND);
    if (grid)
	AM_drawGrid(GRIDCOLORS);
    AM_drawHurtFloors();
    AM_drawWalls();
    AM_drawPlayers();
    if (cheating==2)
	AM_drawThings(THINGCOLORS, THINGRANGE);
    AM_drawCrosshair(XHAIRCOLORS);

    AM_drawMarks();
    AM_drawWaypoint();

    V_MarkRect(f_x, f_y, f_w, f_h);

}
