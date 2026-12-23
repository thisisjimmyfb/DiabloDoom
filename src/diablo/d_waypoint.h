//
// d_waypoint.h — the WAYPOINT marker (2026-11-18): one point on the map,
// set by the driver's WAYPOINT command (the VLM in production, the
// training env in training), drawn in the scene as the menu skull (green)
// that shows through walls, until the player comes within reach of it.
//
// Part of the DiabloDoom mod (GPL-2.0-or-later, like Chocolate Doom).

#ifndef __D_WAYPOINT__
#define __D_WAYPOINT__

#include "doomtype.h"

void D_WaypointSet(int x, int y);       // map units
void D_WaypointClear(void);
boolean D_WaypointGet(int *x, int *y);  // false when none is set
// The route's next point (2026-11-30): drawn a darker greenish yellow, the current green; never touched.
void D_WaypointSetNext(int x, int y);
void D_WaypointClearNext(void);
boolean D_WaypointGetNext(int *x, int *y);

// Every tic: clears the waypoint once the player is within reach, with a
// "waypoint_reached" event.
void D_WaypointTick(void);

// From HU_Drawer: the marker (not called since 2026-12-03; the automap draws the waypoint).
void D_WaypointDraw(void);
// The current point's skull into a copy of the frame: the replay's (2026-12-03).
void D_WaypointDrawTo(pixel_t *buf);
// The current point's skull placed in this frame, drawn later (2026-12-23): the replay
// keeps one per frame and draws it into the MP4's copy only, never the ring FRAMEDUMP reads.
typedef struct
{
    short lump;                 // the skull frame's lump; -1: none in this frame
    short x0, top, w, h;        // where, in screen pixels
    short vx, vw, vy, vh;       // the view window it is clipped to
} wp_place_t;
boolean D_WaypointPlace(wp_place_t *pl);
void D_WaypointDrawPlaced(pixel_t *buf, const wp_place_t *pl);

#endif
