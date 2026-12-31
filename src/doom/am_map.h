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
// DESCRIPTION:
//  AutoMap module.
//

#ifndef __AMMAP_H__
#define __AMMAP_H__

#include "d_event.h"
#include "m_cheat.h"
#include "m_fixed.h"

// Used by ST StatusBar stuff.
#define AM_MSGHEADER (('a'<<24)+('m'<<16))
#define AM_MSGENTERED (AM_MSGHEADER | ('e'<<8))
#define AM_MSGEXITED (AM_MSGHEADER | ('x'<<8))


// Called by main loop.
boolean AM_Responder (event_t* ev);

// Called by main loop.
void AM_Ticker (void);

// Called by main loop,
// called instead of view drawer if automap active.
void AM_Drawer (void);

// Called to force the automap to quit
// if the level is completed while it is up.
void AM_Stop (void);

// MAPSHOT's zoom: the scale (pixels per map unit, fixed point), and a
// zoom that fits the player's sector.
fixed_t AM_GetScale(void);
void AM_SetScale(fixed_t scale);
void AM_ZoomToSector(void);

// The view the last AM_Drawer drew (MAPSHOT's pixel-to-map numbers).
void AM_ViewInfo(double *x0, double *y0, double *upp, int *w, int *h);
void AM_ViewRotation(double *rot, double *cx, double *cy);   // the egocentric turn (degrees, counterclockwise) and its centre
void AM_DrawOffscreen(pixel_t *buf, int w, int h, int upp);   // the policy's map (RL_PublishFrame)
pixel_t *AM_DrawOverview(double upp_in, int maxdim, int *w, int *h, double *x0, double *y0, double *upp);   // MAPSHOT's overview (2026-12-20)
struct line_s;
void AM_SwitchSeen(struct line_s *li);   // log a switch line's first sighting (2026-12-21)
// void AM_LogMappedSwitches(void);  // log every mapped switch, on load (2026-12-21; removed 2026-12-30)
struct mobj_s;
void AM_KeySeen(struct mobj_s *mo);   // log a key's first sighting
// void AM_LogMappedKeys(void);          // log every seen key still in the world, on load (removed 2026-12-30)
void AM_ForgetKeySightings(void);     // a load: every key unseen again (2026-12-30)
// void AM_KeyPickedUp(struct mobj_s *mo); // log a key pickup (removed 2026-12-30)


extern cheatseq_t cheat_amap;


#endif
