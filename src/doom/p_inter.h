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
//
//


#ifndef __P_INTER__
#define __P_INTER__




boolean	P_GivePower(player_t*, int);

// Spawn a loot pickup for a specific Diablo item id at (x, y).
// Used by player-initiated drops from the inventory.
mobj_t *P_SpawnDiabloLootAt(fixed_t x, fixed_t y, int item_id);

// Roll a random Diablo item id (kill-drop rarity table). magic_find
// shifts rarity. Returns -1 if nothing is valid. Used by kill drops
// and by map-ammo conversion.
int P_RollDiabloItemDrop(int magic_find);

boolean P_DoCorpseRespawn(void);
extern mobj_t *pending_corpse;



#endif
