//
// t_action.c — Turn-based mode: action implementations (gameplay bridge).
//
// Approved discrete commands into the existing player/world systems.
// Phase 1: MOVE (derived, collision-aware, facing-relative), USE, WAIT,
// END TURN (enemy phase). TP costs land in phase 2; attacks in phase 3.

#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#include "t_turn.h"
#include "t_combat.h"
#include "d_diablo.h"
#include "doomstat.h"
#include "d_player.h"
#include "g_game.h"
#include "i_system.h"

// Baseline movement execution delay, in tics (35/sec). Each queued
// step holds the progress phase this long; the movespeed modifier
// scales it down. Tune for game feel.
#define T_MOVE_BASE_TICS 12
#include "p_local.h"
#include "p_pspr.h"
#include "p_saveg.h"
#include "r_main.h"
#include "m_misc.h"
#include "tables.h"
#include "s_sound.h"
#include "w_wad.h"
#include "info.h"

// Movement-history sampler (defined with the tracking block below;
// T_GotoCancel above it records GOTO endpoints through it).

// ------------------------------------------------------------------
// Shared nearby-entity detection for WALK and COLLECT.
// Scans for enemies and loot within a radius of the player.
// ------------------------------------------------------------------

typedef struct {
    mobj_t *nearest_enemy;
    fixed_t enemy_dist;      // in map units (fixed point)
    mobj_t *nearest_loot;
    fixed_t loot_dist;       // in map units (fixed point)
    mobj_t *nearest_pickup;  // vanilla pickups (health, ammo, etc.)
    fixed_t pickup_dist;
} t_scan_result_t;

// Scan for nearby enemies, Diablo loot, and vanilla pickups.
// radius_units: search radius in map units (e.g. 256 = 8 grid cells).
// Returns a struct with the nearest of each type (NULL if none found).
// ignore/num_ignore: mobjs to skip for the loot/pickup categories
// (WALK's stop-once set). Enemies are never ignored. Pass NULL/0
// to disable (COLLECT does).
static t_scan_result_t T_ScanNearby(mobj_t *player_mo, int radius_units,
                                    mobj_t **ignore, int num_ignore)
{
    t_scan_result_t result = { NULL, 0x7fffffff, NULL, 0x7fffffff, NULL, 0x7fffffff };
    thinker_t *th;
    fixed_t radius = (fixed_t)radius_units * FRACUNIT;
    fixed_t radius_sq = (radius >> 16) * (radius >> 16);

    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        if (th->function.acp1 != (actionf_p1)P_MobjThinker)
            continue;
        {
            mobj_t *mo = (mobj_t *)th;
            fixed_t dx, dy, dist_sq;

            // Skip the player
            if (mo == player_mo)
                continue;
            // Skip dead/removed
            if (mo->health <= 0)
                continue;

            dx = mo->x - player_mo->x;
            dy = mo->y - player_mo->y;
            dist_sq = (dx >> 16) * (dx >> 16) + (dy >> 16) * (dy >> 16);
            if (dist_sq > radius_sq)
                continue;

            // Ignored items (WALK stop-once): skip loot/pickups the
            // walk has already stopped for once. Enemies never skip.
            if (ignore != NULL && !(mo->flags & MF_COUNTKILL))
            {
                int k;
                boolean skip = false;
                for (k = 0; k < num_ignore; k++)
                {
                    if (ignore[k] == mo)
                    {
                        skip = true;
                        break;
                    }
                }
                if (skip)
                    continue;
            }

            // Enemy: has MF_COUNTKILL flag (counts as a kill)
            if (mo->flags & MF_COUNTKILL)
            {
                if (dist_sq < (result.enemy_dist >> 16) * (result.enemy_dist >> 16))
                {
                    result.nearest_enemy = mo;
                    result.enemy_dist = P_AproxDistance(dx, dy);
                }
            }
            // Diablo loot
            else if (mo->type >= MT_LOOT_NORMAL && mo->type <= MT_LOOT_UNIQUE)
            {
                if (dist_sq < (result.loot_dist >> 16) * (result.loot_dist >> 16))
                {
                    result.nearest_loot = mo;
                    result.loot_dist = P_AproxDistance(dx, dy);
                }
            }
            // Vanilla pickups: check MF_SPECIAL flag (marks pickupable items).
            // This includes health, ammo, armor, weapons, keys — but not
            // decorations, corpses, or barrels.
            else if (mo->flags & MF_SPECIAL)
            {
                if (dist_sq < (result.pickup_dist >> 16) * (result.pickup_dist >> 16))
                {
                    result.nearest_pickup = mo;
                    result.pickup_dist = P_AproxDistance(dx, dy);
                }
            }
        }
    }
    return result;
}

// Step length: 4 sub-steps of 8 units = 32 units total, collision-aware
// (sub-steps avoid tunneling through thin lines).
#define STEP_SUB 4
#define STEP_LEN (24 * FRACUNIT)

// Movespeed-scaled step distance: higher movespeed = longer steps.
// Used by both T_PreviewMove and T_ExecMove so preview matches execution.
static fixed_t T_StepLen(player_t *player)
{
    return D_ScaleDisplacement(player, STEP_LEN);
}

// ------------------------------------------------------------------
// Phase 2: Tempo economy.
//
// Baseline action costs (SPEC). Selection and cancellation are always
// free. Queue model: TP is RESERVED when an action is enqueued (the
// queue can never hold more than tp_max worth of actions) and refunded
// on undo, clear, or a gracefully skipped entry. An action that cannot
// be afforded is refused at enqueue with a message and changes nothing.
// ------------------------------------------------------------------

// Derived attack cost (Phase 5): kit base TP, reduced by attack speed.
// Ranged weapons cost 0 TP -- ammo (or heat) is the limiter, so a round
// can dump the whole magazine. Melee (pistol-whip = no Diablo weapon, or
// chainsaw) costs TP.
int T_AttackCost(void)
{
    // All attacks are TP-free; the weapon's ammo system gates spam.
    return 0;
}

// Forward declaration: defined below.
static boolean T_Enqueue(turnaction_t action, int cost, angle_t moveangle,
                         mobj_t *target);

// Continuous weapons (chainsaw, chaingun, plasma) lock onto a target
// and keep firing until it dies or the player switches targets.
boolean T_IsContinuousWeapon(weapontype_t weapon)
{
    return weapon == wp_chainsaw || weapon == wp_chaingun
        || weapon == wp_plasma;
}

// Continuous fire: a setup function arms a flag on a target, and a
// tick function -- called every tic while game time runs -- performs
// the attack at the weapon's attack-speed interval, the way a held
// trigger would. The lock breaks on target death/removal, weapon
// switch, a full or empty magazine, or line of sight lost -- the
// weapon keeps firing until the target leaves sight, which makes
// continuous weapons strong in open ground and poor for corner
// peeking (the user's design, 2026-10-22).

static boolean T_ExecAttack(mobj_t *target, int cost,
                            boolean from_tick);

void T_ClearContinuousFire(void)
{
    turnctrl.locked_target = NULL;
    turnctrl.cont_fire_active = false;
    turnctrl.cont_fire_tics = 0;
}

// The interval between continuous-fire shots is T_AttackInterval
// (t_combat.c) -- the same firing-rate system queued attacks use.

// Setup: arm continuous fire on a target. Called when an attack with
// a continuous weapon (chainsaw/chaingun/plasma) is committed, from
// either commit path (F-key confirm, Ctrl-release). Non-continuous
// weapons never arm it.
void T_SetupContinuousFire(mobj_t *target)
{
    player_t *player = &players[consoleplayer];
    if (target == NULL || !T_IsContinuousWeapon(player->readyweapon))
        return;
    turnctrl.locked_target = target;
    turnctrl.cont_fire_active = true;
    // The first autofire shot lands one interval after the
    // committed shot.
    turnctrl.cont_fire_tics =
        T_AttackInterval(player, player->readyweapon);
    printf("[TURN] continuous fire locked on %s\n",
           T_TargetName(target));
}

// Continuous fire tick: while the lock is armed, count down to the
// next shot and perform the attack directly. Runs every tic of game
// time (called from T_PulseOneTic), never during planning.
void T_TickContinuousFire(void)
{
    player_t *player = &players[consoleplayer];
    mobj_t *lt;
    if (!turnctrl.cont_fire_active)
        return;
    lt = turnctrl.locked_target;
    if (lt == NULL || lt->health <= 0 || !(lt->flags & MF_SHOOTABLE))
    {
        // Target died or was removed: clear the lock.
        T_ClearContinuousFire();
        return;
    }
    if (!P_CheckSight(player->mo, lt))
    {
        // Line of sight broken: clear the lock. Continuous fire
        // holds only while the target stays in sight.
        player->message = "Line of sight lost - lock broken.";
        T_ClearContinuousFire();
        return;
    }
    if (!T_IsContinuousWeapon(player->readyweapon))
    {
        // Switched to a non-continuous weapon: clear the lock.
        T_ClearContinuousFire();
        return;
    }
    if (!T_KitCanFire(player->readyweapon))
    {
        // The one gate refuses (no ammo, no charges, or an inverted
        // magazine at capacity): clear the lock, with the gate's own
        // reason as the message.
        player->message = T_KitDenyReason(player->readyweapon);
        T_ClearContinuousFire();
        return;
    }
    if (turnctrl.cont_fire_tics > 0)
    {
        turnctrl.cont_fire_tics--;
        return;
    }
    T_ExecAttack(lt, 0, true);
    turnctrl.cont_fire_tics =
        T_AttackInterval(player, player->readyweapon);
}

int T_CostFor(turnaction_t action)
{
    switch (action)
    {
      case TA_MOVE_N: case TA_MOVE_S: case TA_MOVE_E: case TA_MOVE_W:
        return 1;
      case TA_USE:
        return 0;
      case TA_ATTACK:
        return T_AttackCost();
      case TA_TURN_L: case TA_TURN_R:
        // View turning is view control, not a game action: free, 0 TP.
        return 0;
      case TA_ABILITY: // per-kit costs land in phase 5
        return 3;
      case TA_POTION: // consumable use cost lands with the Diablo bridge
        return 2;
      case TA_SELECT_NUM:
      case TA_CANCEL:
      case TA_END_TURN:
      case TA_NONE:
      default:
        return 0;
    }
}

boolean T_CanAfford(turnaction_t action)
{
    return turnctrl.tp >= T_CostFor(action);
}

// Refuse an unaffordable action: message, no state change, no pulse.
static void T_RefuseTP(turnaction_t action)
{
    static char msg[64];
    int need = T_CostFor(action);
    M_snprintf(msg, sizeof(msg), "Need %d %s (have %d).", need,
               need == 1 ? "point" : "points", turnctrl.tp);
    players[consoleplayer].message = msg;
    printf("[TURN] refused action %d: need %d tp, have %d\n",
           action, need, turnctrl.tp);
}

// Refuse an attack the weapon's magazine can't afford: message, no state
// change, no pulse. Mirrors T_RefuseTP — ammo is validated at queue time
// against the current magazine, like TP. Inverted magazines (plasma)
// refuse at capacity instead: the counter is full, not empty.
static void T_RefuseMana(weapontype_t w)
{
    static char msg[64];
    const t_kitdef_t *kit = T_KitForWeapon(w);
    if (kit->ammo_inverted)
    {
        M_snprintf(msg, sizeof(msg), "AMMO FULL (%d/%d).",
                   T_KitAmmo(w), T_KitMaxAmmo(w));
        players[consoleplayer].message = msg;
        printf("[TURN] refused attack: ammo full %d/%d\n",
               T_KitAmmo(w), T_KitMaxAmmo(w));
        return;
    }
    {
        int need = kit->ammo_cost;
        int have = T_KitAmmo(w);
        M_snprintf(msg, sizeof(msg), "NEED %d AMMO (HAVE %d).", need, have);
        players[consoleplayer].message = msg;
        printf("[TURN] refused attack: need %d ammo, have %d\n", need, have);
    }
}

// Dead heroes take no actions. (Death/rebirth flow lands in a later phase.)
static boolean T_ActorAlive(void)
{
    player_t *player = &players[consoleplayer];
    if (player->mo == NULL || player->health <= 0)
    {
        player->message = "You are dead.";
        return false;
    }
    return true;
}

// ------------------------------------------------------------------
// Queued actions (FIFO). Planning enqueues; END TURN drains.
//
// Every enqueue runs the same validation the immediate model ran at
// commit (TP affordability, cooldowns, target validity) and RESERVES
// TP immediately, so the queue can never hold more than tp_max worth
// of actions. Unaffordable actions stay dimmed/unqueuable.
// ------------------------------------------------------------------

// 8-wind compass name for a world-space angle (for "STEP EAST" etc.).
static const char *T_CompassName(angle_t a)
{
    static const char *names[8] =
        { "E", "NE", "N", "NW", "W", "SW", "S", "SE" };
    return names[((a + ANG45 / 2) >> 29) & 7];
}

// Human-readable queue entry name for the HUD and messages.
void T_QueueEntryName(const t_queueentry_t *e, char *buf, size_t buflen)
{
    if (e == NULL || buf == NULL || buflen == 0)
        return;
    switch (e->action)
    {
      case TA_MOVE_N: case TA_MOVE_S: case TA_MOVE_E: case TA_MOVE_W:
        M_snprintf(buf, buflen, "STEP %s", T_CompassName(e->moveangle));
        break;
      case TA_ATTACK:
        M_snprintf(buf, buflen, "ATTACK %s", e->target_name);
        break;
      case TA_USE:
        M_snprintf(buf, buflen, "USE");
        break;
      default:
        M_snprintf(buf, buflen, "?");
        break;
    }
}

// Preview: move the player mobj along a world-space angle without any
// game logic (no pulse, no TP). Used during planning so the first-person
// camera reflects queued moves before END TURN commits them.
static void T_PreviewMove(angle_t moveangle);

// Append an action to the queue, reserving its TP. Snapshots (world-
// space move angle, target actor) are taken by the caller at queue time.
static boolean T_Enqueue(turnaction_t action, int cost, angle_t moveangle,
                         mobj_t *target)
{
    t_queueentry_t *e;
    char name[48];
    static char msg[64];

    if (!T_Active())
        return false;
    if (action == TA_ATTACK && target != NULL
        && (target->health <= 0 || !(target->flags & MF_SHOOTABLE)))
    {
        // Hard rule: an attack can never be QUEUED on an already dead
        // enemy. Target lists are snapshots and callers validate at
        // different times, so the check lives here, at the one choke
        // point every attack enqueue passes through. (An enemy that
        // dies AFTER being legally queued is a different case: the
        // executor skips that entry with a refund.)
        players[consoleplayer].message = "Target is already dead.";
        printf("[TURN] enqueue refused: target already dead\n");
        return false;
    }
    if (turnctrl.queue_len >= T_QUEUE_MAX)
    {
        players[consoleplayer].message = "Queue is full.";
        printf("[TURN] enqueue refused: queue full\n");
        return false;
    }
    if (turnctrl.queue_tp + cost > turnctrl.tp_max)
    {
        // Belt and braces: T_CanAfford should have gated this already.
        T_RefuseTP(action);
        return false;
    }
    e = &turnctrl.queue[turnctrl.queue_len++];
    e->action = action;
    e->cost = cost;
    e->moveangle = moveangle;
    e->target = target;
    if (action == TA_ATTACK && target != NULL)
        M_StringCopy(e->target_name, T_TargetName(target),
                     sizeof(e->target_name));
    else
        e->target_name[0] = '\0';
    // Reserve TP immediately.
    turnctrl.tp -= cost;
    turnctrl.queue_tp += cost;
    T_QueueEntryName(e, name, sizeof(name));
    M_snprintf(msg, sizeof(msg), "Queued %s (%d %s).", name, cost,
               cost == 1 ? "point" : "points");
    players[consoleplayer].message = msg;
    printf("[TURN] enqueued %s cost=%d tp_left=%d qlen=%d\n",
           name, cost, turnctrl.tp, turnctrl.queue_len);
    T_DumpState("enqueue");
    // Preview: reflect queued moves in the first-person camera immediately,
    // so the player sees where the queue goes before END TURN commits.
    if (action == TA_MOVE_N || action == TA_MOVE_S
        || action == TA_MOVE_E || action == TA_MOVE_W)
        T_PreviewMove(moveangle);
    return true;
}

// ------------------------------------------------------------------
// MOVE: facing-relative discrete step. Facing never changes here —
// W/S step forward/back, A/D strafe left/right, all relative to the
// current facing. View turning is a separate free action (arrow keys).
// dir: 0=N(forward) 1=E(right) 2=S(back) 3=W(left), relative to facing.
// Doom angles increase counterclockwise (+y is north), so strafing
// right is -90 degrees and strafing left is +90.
//
// Queue model: the world-space step direction is snapshotted NOW (from
// the facing at queue time), so the queue reads concretely even if the
// view turns later. Execution keeps the existing collision-aware
// partial-progress behavior.
// ------------------------------------------------------------------
//
// Queue model: the world-space step direction is snapshotted NOW (from
// the facing at queue time), so the queue reads concretely even if the
// view turns later. Execution keeps the existing collision-aware
// partial-progress behavior.
// ------------------------------------------------------------------

// Auto-loot pathfinding: BFS over the 32-unit grid to find the nearest
// Diablo loot and queue moves to reach it. Uses P_CheckPosition for
// non-destructive walkability tests.
// ------------------------------------------------------------------

#define LOOT_GRID (32 * FRACUNIT)
#define BFS_MAX 4096  // max grid cells to explore

// Distance threshold for COLLECT targets and the "Loot nearby, press
// G to loot" prompt (2026-10-21): only loot/corpses within
// 512 map units (16 grid cells, cartesian) of the player are
// candidates. Both scans share this constant so the prompt and
// COLLECT stay in lockstep -- if it lights the prompt, COLLECT will
// consider it, and loot beyond the threshold does neither. The
// squared form matches the scans' dist^2 arithmetic (whole units).
#define T_LOOT_MAX_DIST 512
#define T_LOOT_MAX_DIST_SQ (T_LOOT_MAX_DIST * T_LOOT_MAX_DIST)

typedef struct {
    int gx, gy;      // grid coords
    int parent;      // index into bfs_nodes, -1 for start
    int dir_from_parent; // 0=N,1=E,2=S,3=W (direction moved to get here)
    fixed_t floorz;  // floor the player stands on at this cell
} bfs_node_t;

static bfs_node_t bfs_nodes[BFS_MAX];
static int bfs_visited[256][256]; // visited grid, offset by 128
static int bfs_q[BFS_MAX];

// Convert world coords to grid coords (centered at 0,0)
static void T_WorldToGrid(fixed_t x, fixed_t y, int *gx, int *gy)
{
    // Floor division, NOT C's truncating /: for negative coordinates
    // truncation registers the position one cell too high (world
    // y=-16 landed in the cell centred at +16 instead of -16), so
    // every grid consumer -- BFS start/target cells, walk aims --
    // reasoned about the wrong cell in negative territory. ( Part of
    // The user's COLLECT wedge at (2351,-16), 2026-10-21: the walk
    // aimed a full cell too far north, into the slit's far wall.)
    *gx = (x >= 0) ? (int)(x / LOOT_GRID)
                   : (int)((x - LOOT_GRID + 1) / LOOT_GRID);
    *gy = (y >= 0) ? (int)(y / LOOT_GRID)
                   : (int)((y - LOOT_GRID + 1) / LOOT_GRID);
}

// Check if the player could stand at an exact position
// (P_CheckPosition). On success, floor_out (if given) receives the
// floor the player would stand on there (tmfloorz).
static boolean T_PosWalkable(mobj_t *mo, fixed_t x, fixed_t y,
                             fixed_t *floor_out)
{
    if (!P_CheckPosition(mo, x, y))
        return false;
    // Fit rule -- the same one P_TryMove enforces: the body needs its
    // full height between floor and ceiling. P_CheckPosition never
    // looks at tmceilingz, so without this the BFS happily routes
    // through CLOSED DOORS (a shut door's sector ceiling sits on its
    // floor: zero gap) and other low ceilings that movement correctly
    // treats as walls -- the path said reachable, the walk wedged.
    if (tmceilingz - tmfloorz < mo->height)
        return false;
    if (floor_out != NULL)
        *floor_out = tmfloorz;
    return true;
}

// Check if a grid cell is walkable: the player must fit at its centre.
static boolean T_GridWalkable(mobj_t *mo, int gx, int gy, fixed_t *floor_out)
{
    fixed_t x = (fixed_t)gx * LOOT_GRID + LOOT_GRID / 2;
    fixed_t y = (fixed_t)gy * LOOT_GRID + LOOT_GRID / 2;
    return T_PosWalkable(mo, x, y, floor_out);
}

// Public: collect live Diablo loot mobjs into list (up to max). Returns count.
int T_GetLootList(mobj_t **list, int max)
{
    thinker_t *th;
    mobj_t *mo;
    int count = 0;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        if (th->function.acp1 != (actionf_p1)P_MobjThinker)
            continue;
        mo = (mobj_t *)th;
        if (mo->type < MT_LOOT_NORMAL || mo->type > MT_LOOT_UNIQUE)
            continue;
        if (mo->health <= 0)
            continue;
        if (count < max)
            list[count++] = mo;
    }
    return count;
}

// Forward declaration: grid BFS defined below (used by the loot alert).
static int T_FindPathTo(mobj_t *player_mo, fixed_t tx, fixed_t ty,
                        int *path_dirs, int max_steps);

// Public: check if any Diablo loot is REACHABLE (for the HUD prompt).
// The prompt means "COLLECT can get it": same rule as T_DoCollect --
// targets (loot drops AND player corpses) in distance order, first one
// with a BFS path counts. Unreachable targets (behind doors/walls,
// other floors) do NOT fire the alert -- corpses get no bypass: a
// corpse fires the prompt only if COLLECT could walk to it (// 2026-10-21). Throttled: the BFS runs at most once per 10 tics.
boolean T_LootAvailable(void)
{
    player_t *player = &players[consoleplayer];
    thinker_t *th;
    if (player->mo == NULL)
        return false;
    {
        static int last_check_tic = -100;
        static boolean last_result = false;
        if (leveltime - last_check_tic >= 10)
        {
            mobj_t *loot_list[32];
            fixed_t loot_dist[32];
            int loot_count = 0, li;
            mobj_t *pmo = player->mo;
            last_check_tic = leveltime;
            last_result = false;
            for (th = thinkercap.next; th != &thinkercap; th = th->next)
            {
                mobj_t *lmo;
                if (th->function.acp1 != (actionf_p1)P_MobjThinker)
                    continue;
                lmo = (mobj_t *)th;
                // Same candidate set as T_DoCollect: Diablo loot drops
                // AND player corpses (both recoverable via G/COLLECT).
                if (!((lmo->type >= MT_LOOT_NORMAL && lmo->type <= MT_LOOT_UNIQUE)
                      || lmo->is_player_corpse))
                    continue;
                if (lmo->health <= 0 && !lmo->is_player_corpse)
                    continue;
                if (loot_count >= 32)
                    break;
                {
                    fixed_t dx = lmo->x - pmo->x;
                    fixed_t dy = lmo->y - pmo->y;
                    fixed_t dist = (dx >> 16) * (dx >> 16) + (dy >> 16) * (dy >> 16);
                    if (dist > T_LOOT_MAX_DIST_SQ)
                        continue;
                    for (li = loot_count; li > 0 && loot_dist[li-1] > dist; li--)
                    {
                        loot_list[li] = loot_list[li-1];
                        loot_dist[li] = loot_dist[li-1];
                    }
                    loot_list[li] = lmo;
                    loot_dist[li] = dist;
                    loot_count++;
                }
            }
            for (li = 0; li < loot_count; li++)
            {
                int path_dirs[64];
                if (T_FindPathTo(pmo, loot_list[li]->x, loot_list[li]->y,
                                 path_dirs, 64) >= 0)
                {
                    last_result = true;
                    break;
                }
            }
        }
        return last_result;
    }
}

// BFS from player to target coords. Returns number of steps in path, or -1
// if no path. Fills path_dirs with directions (0=N,1=E,2=S,3=W).
// Z-aware (2026-10-20): every cell transition must respect the
// engine's step rule — the player climbs at most 24 units per step and
// falls any distance. A destination on a drastically different height
// (loot on a ledge 160 units up, say) has NO path, so the loot alert,
// COLLECT, and WALK's stop all correctly treat it as unreachable
// instead of promising a route physics can't walk.
static int T_FindPathTo(mobj_t *player_mo, fixed_t tx, fixed_t ty,
                        int *path_dirs, int max_steps)
{
    int pgx, pgy, tgx, tgy;
    int qhead = 0, qtail = 0;
    int i, found = -1;
    // The floor the target rests on (sector floor at the target point).
    fixed_t tfz = R_PointInSubsector(tx, ty)->sector->floorheight;
    // Direction offsets: N=(0,1), E=(1,0), S=(0,-1), W=(-1,0) in grid coords
    // Note: Doom Y increases north
    static const int dx[4] = { 0, 1, 0, -1 };
    static const int dy[4] = { 1, 0, -1, 0 };

    T_WorldToGrid(player_mo->x, player_mo->y, &pgx, &pgy);
    T_WorldToGrid(tx, ty, &tgx, &tgy);

    // Clear visited (offset by 128 to handle negative coords)
    memset(bfs_visited, 0, sizeof(bfs_visited));

    // Start node
    bfs_nodes[0].gx = pgx;
    bfs_nodes[0].gy = pgy;
    bfs_nodes[0].parent = -1;
    bfs_nodes[0].dir_from_parent = -1;
    bfs_nodes[0].floorz = player_mo->floorz;
    bfs_q[qtail++] = 0;
    bfs_visited[pgx + 128][pgy + 128] = 1;

    while (qhead < qtail && qtail < BFS_MAX)
    {
        int cur_idx = bfs_q[qhead++];
        bfs_node_t *cur = &bfs_nodes[cur_idx];

        // Check if we're adjacent to target (within 1 grid cell)
        // Pickup radius: allow stopping adjacent, not exactly on top.
        // The target's floor must also be steppable from here — being
        // one cell from loot that sits 160 units overhead is not
        // "adjacent" in any sense the player can act on.
        if (abs(cur->gx - tgx) <= 1 && abs(cur->gy - tgy) <= 1
            && tfz - cur->floorz <= 24 * FRACUNIT)
        {
            found = cur_idx;
            break;
        }

        // Explore neighbors
        for (i = 0; i < 4; i++)
        {
            int ngx = cur->gx + dx[i];
            int ngy = cur->gy + dy[i];
            int vix = ngx + 128, viy = ngy + 128;
            fixed_t nfz;

            if (vix < 0 || vix >= 256 || viy < 0 || viy >= 256)
                continue;
            if (bfs_visited[vix][viy])
                continue;
            if (!T_GridWalkable(player_mo, ngx, ngy, &nfz))
                continue;
            // Step rule: never climb more than 24 units in one cell
            // transition (the engine's own step limit in P_TryMove).
            // Drops are unrestricted — the player can fall any height.
            if (nfz - cur->floorz > 24 * FRACUNIT)
                continue;
            // Segment rule (2026-10-21): standable endpoints are
            // not enough -- the straight segment between the two
            // centres must be traversable too. A doorway is a partially
            // walled edge: both centres can be legal standing spots
            // while the line between them crosses wall, and
            // P_XYMovement, which sweeps the player's body along that
            // line, wedges against it. Sample the segment at its
            // QUARTER points with full position checks, chaining the
            // step rule across consecutive samples (start floor ->
            // s1 -> s2 -> s3 -> neighbour floor). A single midpoint
            // sample was not enough: a face sitting exactly on the
            // shared cell boundary is only TOUCHED by the start and
            // midpoint boxes (their extents end where the face's
            // begins, and the line check skips non-overlapping
            // extents), while the swept body genuinely overlaps it
            // mid-crossing. Quarter-point boxes overlap such a face
            // for real, so the check sees what physics sees.
            {
                // Segments run centre to centre. (Anchoring the
                // first segment at the player's actual position was
                // tried and reverted the same day: a player standing
                // off-centre across a face line poisons EVERY first
                // step -- his box straddles the line, so each
                // destination check inherits the line's zero opening
                // -- and the BFS could not leave the start cell at
                // all. The route itself is legal from his centre;
                // the walk's stall recovery re-centres him onto it.)
                fixed_t ccx = (fixed_t)cur->gx * LOOT_GRID + LOOT_GRID / 2;
                fixed_t ccy = (fixed_t)cur->gy * LOOT_GRID + LOOT_GRID / 2;
                fixed_t ncx = (fixed_t)ngx * LOOT_GRID + LOOT_GRID / 2;
                fixed_t ncy = (fixed_t)ngy * LOOT_GRID + LOOT_GRID / 2;
                fixed_t prev_fz = cur->floorz;
                boolean seg_blocked = false;
                int s;
                for (s = 1; s <= 3 && !seg_blocked; s++)
                {
                    fixed_t sx = (fixed_t)(((int64_t)ccx * (4 - s)
                                            + (int64_t)ncx * s) / 4);
                    fixed_t sy = (fixed_t)(((int64_t)ccy * (4 - s)
                                            + (int64_t)ncy * s) / 4);
                    fixed_t sfz;
                    if (!T_PosWalkable(player_mo, sx, sy, &sfz))
                        seg_blocked = true;
                    else if (sfz - prev_fz > 24 * FRACUNIT)
                        seg_blocked = true;
                    else
                        prev_fz = sfz;
                }
                if (seg_blocked)
                    continue;
                if (nfz - prev_fz > 24 * FRACUNIT)
                    continue;
            }

            bfs_visited[vix][viy] = 1;
            bfs_nodes[qtail].gx = ngx;
            bfs_nodes[qtail].gy = ngy;
            bfs_nodes[qtail].parent = cur_idx;
            bfs_nodes[qtail].dir_from_parent = i;
            bfs_nodes[qtail].floorz = nfz;
            bfs_q[qtail] = qtail;
            qtail++;
        }
    }

    if (found < 0)
        return -1;

    // Reconstruct path (reverse from found to start)
    {
        int path_len = 0;
        int cur = found;
        int rev_dirs[BFS_MAX];

        while (bfs_nodes[cur].parent >= 0 && path_len < BFS_MAX)
        {
            rev_dirs[path_len++] = bfs_nodes[cur].dir_from_parent;
            cur = bfs_nodes[cur].parent;
        }

        // Reverse into path_dirs (and cap at max_steps)
        {
            int n = path_len < max_steps ? path_len : max_steps;
            for (i = 0; i < n; i++)
                path_dirs[i] = rev_dirs[path_len - 1 - i];
            return n;
        }
    }
}

// ------------------------------------------------------------------
// GOTO driver command: pathfind to (x,y) and walk there over multiple
// tics. The worker sends "GOTO x y" (map units); the game BFS-pathfinds
// on the 32-unit grid and glides through waypoints on momentum
// (velocity set per tic, integrated by P_XYMovement). A new GOTO
// overrides; reaching the target clears the state.
// ------------------------------------------------------------------

#define GOTO_MAX_WP 64

static fixed_t goto_wp_x[GOTO_MAX_WP];
static fixed_t goto_wp_y[GOTO_MAX_WP];
static int goto_wp_count = 0;
static int goto_wp_index = 0;
static boolean goto_active = false;
// Momentum-movement bookkeeping (T_GotoTick drives via momx/momy and
// detects "blocked" as no displacement, since physics owns the move).
static fixed_t goto_last_x = 0, goto_last_y = 0;
static int goto_stuck_tics = 0;
static fixed_t goto_start_x = 0, goto_start_y = 0, goto_start_z = 0;
static int goto_recenter_tics = 0;
// Outcome of the current/last walk (GOTO_RES_* in t_turn.h). NONE
// while a walk is running; set when the walk ends so a caller that
// handed GOTO a destination (COLLECT) can decide what to do next.
static int goto_result = GOTO_RES_NONE;
// GOTO x1 y1 x2 y2 ... (2026-12-26, the user's): the driver's points walked in
// straight lines, no pathfinding -- the VLM plans, the game only steers. Each
// point reached logs [GOTO] reached i/n; it slows before a sharp turn, never
// re-centres onto the grid (a walkway's edge is no wall), and a killable
// monster's landed hit ends it (T_GotoHit), so it can't walk past enemies.
static boolean goto_straight = false;
// A leg that moves but never reaches its point (sliding along a wall,
// circling it) ends as blocked after its run time four times over plus 3 s.
static int goto_leg_tics = 0, goto_leg_max = 0;
#define GOTO_REACH 16                 // map units: a point reached
#define GOTO_SLOW_DIST 64             // map units before a sharp turn: walk speed
#define GOTO_SLOW_TURN 30             // degrees: a turn that sharp slows
#define GOTO_SLOW_SPEED (8 * FRACUNIT)   // per tic: above it in the slow zone, brake

boolean T_GotoActive(void)
{
    return goto_active;
}

int T_GotoResult(void)
{
    return goto_result;
}

// Stall recovery shared by the momentum walks (GOTO / COLLECT).
// If the player stands off his cell centre across a face line, his
// box STRADDLES the line, so every destination check inherits the
// line's (possibly zero) opening and physics refuses steps in all
// directions -- even though the route from his centre is legal.
// (E1M1's window slit at (2351,-16): the player 1 unit off-centre
// wedged both walks at 0 units moved; the user's report, 2026-10-21.)
// Physics judges only the destination, and his own centre is a
// clean destination, so steering there briefly frees the walk.
// Returns true (and fills the aim) while he is off centre at all.
static boolean T_RecenterAim(mobj_t *mo, fixed_t *aim_x, fixed_t *aim_y)
{
    int cellx, celly;
    fixed_t cx, cy;
    T_WorldToGrid(mo->x, mo->y, &cellx, &celly);
    cx = (fixed_t)cellx * LOOT_GRID + LOOT_GRID / 2;
    cy = (fixed_t)celly * LOOT_GRID + LOOT_GRID / 2;
    // No tolerance: a single unit off centre is exactly the
    // straddle in the slit case (2351 vs the centre 2352), so any
    // offset at all counts while a walk is stalled. The momentum
    // step is capped at the remaining distance, so the player lands
    // exactly on the centre and this returns false next tick.
    if (mo->x == cx && mo->y == cy)
        return false;
    *aim_x = cx;
    *aim_y = cy;
    return true;
}

boolean T_GotoStart(fixed_t tx, fixed_t ty)
{
    player_t *pl = &players[consoleplayer];
    int path_dirs[GOTO_MAX_WP];
    int steps, i;
    int gx, gy;

    goto_active = false;
    goto_straight = false;
    goto_wp_count = 0;
    goto_wp_index = 0;
    // GOTO overrides WALK.
    T_WalkCancel();

    if (pl->mo == NULL)
    {
        goto_result = GOTO_RES_CANCELLED;
        return false;
    }

    // Clamp target to nearest walkable position: if (tx,ty) is inside a
    // wall, step back along the ray from player to target until walkable.
    // This lets the worker say "GOTO 1000 0" (move far forward) without
    // needing to know where the wall is.
    {
        int clamp_steps;
        fixed_t cx = tx, cy = ty;
        int tgx, tgy;
        T_WorldToGrid(cx, cy, &tgx, &tgy);
        for (clamp_steps = 0; clamp_steps < 32; clamp_steps++)
        {
            if (T_GridWalkable(pl->mo, tgx, tgy, NULL))
                break;
            // Step back 16 units toward player
            {
                fixed_t dx = pl->mo->x - cx;
                fixed_t dy = pl->mo->y - cy;
                fixed_t dist = P_AproxDistance(dx, dy);
                if (dist <= 0)
                    break;
                cx += FixedDiv(FixedMul(dx, 16 * FRACUNIT), dist);
                cy += FixedDiv(FixedMul(dy, 16 * FRACUNIT), dist);
                T_WorldToGrid(cx, cy, &tgx, &tgy);
            }
        }
        if (clamp_steps > 0)
        {
            printf("[GOTO] target clamped to (%d,%d,%d)\n", cx >> 16, cy >> 16,
                   R_PointInSubsector(cx, cy)->sector->floorheight >> 16);
            tx = cx;
            ty = cy;
        }
    }

    steps = T_FindPathTo(pl->mo, tx, ty, path_dirs, GOTO_MAX_WP);
    if (steps < 0)
    {
        printf("[GOTO] no path to (%d,%d,%d)\n", tx >> 16, ty >> 16,
               R_PointInSubsector(tx, ty)->sector->floorheight >> 16);
        goto_result = GOTO_RES_NOPATH;
        return false;
    }

    // Convert direction steps to world-coordinate waypoints.
    T_WorldToGrid(pl->mo->x, pl->mo->y, &gx, &gy);
    {
        static const int dx[4] = { 0, 1, 0, -1 };
        static const int dy[4] = { 1, 0, -1, 0 };
        for (i = 0; i < steps; i++)
        {
            gx += dx[path_dirs[i]];
            gy += dy[path_dirs[i]];
            goto_wp_x[i] = (fixed_t)gx * LOOT_GRID + LOOT_GRID / 2;
            goto_wp_y[i] = (fixed_t)gy * LOOT_GRID + LOOT_GRID / 2;
        }
    }
    // The last waypoint is the destination itself, not its cell
    // centre: the walk ends standing on the requested point (a loot
    // item sits anywhere in its cell, and the cell centre can be out
    // of pickup reach). A zero-step path (already in the target
    // cell) still gets that one waypoint, so the walker steps onto
    // the point instead of declaring arrival from across the cell.
    if (steps == 0)
    {
        goto_wp_x[0] = tx;
        goto_wp_y[0] = ty;
        steps = 1;
    }
    else
    {
        goto_wp_x[steps - 1] = tx;
        goto_wp_y[steps - 1] = ty;
    }
    goto_wp_count = steps;
    goto_wp_index = 0;
    goto_active = true;
    goto_result = GOTO_RES_NONE;
    goto_stuck_tics = 0;
    goto_recenter_tics = 0;
    if (players[consoleplayer].mo != NULL)
    {
        goto_last_x = players[consoleplayer].mo->x;
        goto_last_y = players[consoleplayer].mo->y;
        goto_start_x = players[consoleplayer].mo->x;
        goto_start_y = players[consoleplayer].mo->y;
        goto_start_z = players[consoleplayer].mo->floorz;
    }
    printf("[GOTO] path to (%d,%d,%d): %d waypoints\n", tx >> 16, ty >> 16,
           R_PointInSubsector(tx, ty)->sector->floorheight >> 16, steps);
    return true;
}

// End the GOTO walk and record how it ended (GOTO_RES_*).
static void goto_finish(int result)
{
    mobj_t *mo = players[consoleplayer].mo;
    if (goto_active)
    goto_result = result;
    goto_active = false;
    goto_wp_count = 0;
    goto_wp_index = 0;
    goto_stuck_tics = 0;
    goto_recenter_tics = 0;
    goto_straight = false;
    fflush(stdout);
    // Momentum movement: kill the GOTO-driven velocity so the player
    // stops instead of coasting on friction.
    if (mo != NULL)
    {
        mo->momx = 0;
        mo->momy = 0;
    }
}

void T_GotoCancel(void)
{
    goto_finish(GOTO_RES_CANCELLED);
}

static void T_GotoLegStart(fixed_t fx, fixed_t fy)
{
    int len = P_AproxDistance(goto_wp_x[goto_wp_index] - fx, goto_wp_y[goto_wp_index] - fy) >> 16;
    goto_leg_tics = 0;
    goto_leg_max = len / 4 + 3 * TICRATE;
}

boolean T_GotoPoints(const int *xs, const int *ys, int n)
{
    mobj_t *mo = players[consoleplayer].mo;
    int i;
    goto_active = false;
    goto_straight = false;
    T_WalkCancel();
    if (mo == NULL || n <= 0)
    {
        goto_result = GOTO_RES_CANCELLED;
        return false;
    }
    if (n > GOTO_MAX_WP)
        n = GOTO_MAX_WP;
    for (i = 0; i < n; i++)
    {
        goto_wp_x[i] = (fixed_t) xs[i] * FRACUNIT;
        goto_wp_y[i] = (fixed_t) ys[i] * FRACUNIT;
    }
    goto_wp_count = n;
    goto_wp_index = 0;
    goto_active = true;
    goto_straight = true;
    goto_result = GOTO_RES_NONE;
    goto_stuck_tics = 0;
    goto_recenter_tics = 0;
    goto_last_x = goto_start_x = mo->x;
    goto_last_y = goto_start_y = mo->y;
    goto_start_z = mo->floorz;
    T_GotoLegStart(mo->x, mo->y);
    printf("[GOTO] %d point%s from (%d,%d)\n", n, n == 1 ? "" : "s", mo->x >> 16, mo->y >> 16);
    fflush(stdout);
    return true;
}

void T_GotoHit(mobj_t *source)
{
    mobj_t *mo = players[consoleplayer].mo;
    if (!goto_active || !goto_straight || mo == NULL)
        return;
    printf("[GOTO] interrupted by %s at (%d,%d), point %d/%d\n", T_TargetName(source),
           mo->x >> 16, mo->y >> 16, goto_wp_index + 1, goto_wp_count);
    fflush(stdout);
    goto_finish(GOTO_RES_HIT);
}

// A sighting that calls the VLM (2026-12-30, the user's: key_seen, always; switch_seen,
// armed) ends a straight GOTO too, so the call comes where the player saw it.
void T_GotoSighted(const char *what)
{
    mobj_t *mo = players[consoleplayer].mo;
    if (!goto_active || !goto_straight || mo == NULL)
        return;
    printf("[GOTO] interrupted by a %s in sight at (%d,%d), point %d/%d\n", what,
           mo->x >> 16, mo->y >> 16, goto_wp_index + 1, goto_wp_count);
    fflush(stdout);
    goto_finish(GOTO_RES_SEEN);
}

// The thrust toward a straight GOTO's point: run, but before a turn sharper
// than GOTO_SLOW_TURN, within GOTO_SLOW_DIST, brake to walk speed (the back
// key's thrust while faster than GOTO_SLOW_SPEED, then the walk's).
static void T_GotoStraightThrust(player_t *pl, angle_t aim, fixed_t dist)
{
    mobj_t *mo = pl->mo;
    int i = goto_wp_index;
    boolean slow = false;
    if (i + 1 < goto_wp_count && dist < GOTO_SLOW_DIST * FRACUNIT)
    {
        angle_t next = R_PointToAngle2(goto_wp_x[i], goto_wp_y[i], goto_wp_x[i + 1], goto_wp_y[i + 1]);
        angle_t d = next - aim;
        slow = d > ANG1 * GOTO_SLOW_TURN && d < ANG1 * (360 - GOTO_SLOW_TURN);
    }
    if (i + 1 == goto_wp_count && dist < GOTO_SLOW_DIST * FRACUNIT)
        slow = true;                // the last point: arrive, don't coast past it
    if (!slow)
        P_Thrust(pl, aim, forwardmove[1] * 2048);
    else if (P_AproxDistance(mo->momx, mo->momy) > GOTO_SLOW_SPEED)
        P_Thrust(pl, R_PointToAngle2(0, 0, mo->momx, mo->momy) + ANG180, forwardmove[1] * 2048);
    else
        P_Thrust(pl, aim, forwardmove[0] * 2048);
}

// ------------------------------------------------------------------
// WALK: persistent forward movement until interesting.
// The worker sends WALK once; the game keeps moving forward each tick
// until: combat starts, an enemy is nearby, loot is nearby, or blocked.
// A loot/pickup stop fires only ONCE per item — the item joins the
// stop-once set and later walks ignore it until it's gone.
// Uses the shared T_ScanNearby for detection.
// ------------------------------------------------------------------

// ------------------------------------------------------------------
// Visited-sector tracking (2026-10-21).
//
// The farm agent navigates from screenshots and the game log, and
// explore-mode movement used to report no positions at all --
// "[WALK] blocked, stopping" never said where the player ended up,
// so the agent could not tell it was trapped in a corner revisiting
// the same few units for a whole cycle. The SECTORS visited count
// had the same problem: it only marked the sector the player was
// standing in when SECTORS happened to be polled.
//
// The engine now keeps a continuous visited-sector set, marked
// every tick from the player's real position and read by SECTORS,
// so the visited count is a truthful exploration scoreboard. (A
// FRONTIER command that reported unvisited sectors was removed the
// day it shipped, 2026-10-21: the user ruled it cheating -- the agent
// finds new ground with its own eyes, not an oracle.) A
// movement-history ring buffer and its HISTORY driver command were
// removed 2026-10-24 (the user's order -- the log itself is history).
// The tracker resets when the level's sector array changes (new
// level or save load), detected by the sectors pointer.
// ------------------------------------------------------------------

static sector_t *track_sector_base = NULL;

#define VISITED_MAX 4096
static boolean visited_sectors[VISITED_MAX];
static int visited_count = 0;

static void T_TrackResetIfLevelChanged(void)
{
    if (track_sector_base != sectors)
    {
        track_sector_base = sectors;
        memset(visited_sectors, 0, sizeof(visited_sectors));
        visited_count = 0;
    }
}

// Unconditional reset (-rlenv calls it at every level setup).
void T_TrackReset(void)
{
    track_sector_base = sectors;
    memset(visited_sectors, 0, sizeof(visited_sectors));
    visited_count = 0;
}

// Mark the player's current sector visited. Called every tick from
// the turn driver (explore and combat alike: presence is presence).
void T_TrackTick(void)
{
    player_t *pl = &players[consoleplayer];
    int idx;
    if (sectors == NULL)
        return;
    T_TrackResetIfLevelChanged();
    if (pl->mo == NULL || pl->mo->subsector == NULL)
        return;
    idx = pl->mo->subsector->sector - sectors;
    if (idx >= 0 && idx < VISITED_MAX && idx < numsectors
        && !visited_sectors[idx])
    {
        visited_sectors[idx] = true;
        visited_count++;
    }
}

int T_VisitedCount(void)
{
    T_TrackResetIfLevelChanged();
    return visited_count;
}

// -rlenv VISIT: mark a sector visited (a progress save's visited list
// replayed after its LOAD; savegames don't store the list).
void T_MarkVisited(int idx)
{
    T_TrackResetIfLevelChanged();
    if (idx >= 0 && idx < VISITED_MAX && idx < numsectors && !visited_sectors[idx])
    {
        visited_sectors[idx] = true;
        visited_count++;
    }
}

boolean T_SectorVisited(int idx)
{
    T_TrackResetIfLevelChanged();
    return idx >= 0 && idx < VISITED_MAX && idx < numsectors && visited_sectors[idx];
}

static boolean walk_active = false;
static int walk_blocked_tics = 0;
static fixed_t walk_last_x = 0;
static fixed_t walk_last_y = 0;
static fixed_t walk_start_x = 0;
static fixed_t walk_start_y = 0;
static fixed_t walk_start_z = 0;

// Step mode (WALK <angle>, 2026-10-23): > 0 = the walk stops
// once it has covered this much forward displacement, instead of
// walking until a stop condition. Bare WALK leaves it 0.
static fixed_t walk_step_target = 0;
#define WALK_STEP_DIST 96   // units: a small step, 3 grid cells

// Strafe step (-rlenv explore strafes, 2026-11-12): thrust direction
// offset from the facing, so a step moves sideways without turning.
// 0 for every forward walk; set only by T_WalkStartStrafe.
static angle_t walk_thrust_off = 0;

// Stop-once set (2026-10-20): WALK stops for a given item
// exactly once; the item is then ignored by later walks until it is
// collected or removed. One stray drop (a zombie's ammo clip) must
// not become a permanent parking brake. Enemies are never in this
// set — the enemy stop always fires. Entries are validated against
// the live thinker list (pointer + type + position) before use, so
// a freed-and-reused mobj is never mistaken for the old item.
#define WALK_IGNORE_MAX 16
static mobj_t *walk_ignore[WALK_IGNORE_MAX];
static mobjtype_t walk_ignore_type[WALK_IGNORE_MAX];
static fixed_t walk_ignore_x[WALK_IGNORE_MAX];
static fixed_t walk_ignore_y[WALK_IGNORE_MAX];
static int walk_ignore_next = 0;

static void T_WalkIgnorePrune(void)
{
    int i;
    for (i = 0; i < WALK_IGNORE_MAX; i++)
    {
        thinker_t *th;
        boolean alive = false;
        if (walk_ignore[i] == NULL)
            continue;
        for (th = thinkercap.next; th != &thinkercap; th = th->next)
        {
            mobj_t *mo;
            if (th->function.acp1 != (actionf_p1)P_MobjThinker)
                continue;
            mo = (mobj_t *)th;
            if (mo == walk_ignore[i] && mo->type == walk_ignore_type[i]
                && mo->x == walk_ignore_x[i] && mo->y == walk_ignore_y[i]
                && mo->health > 0)
            {
                alive = true;
                break;
            }
        }
        if (!alive)
            walk_ignore[i] = NULL;
    }
}

static void T_WalkIgnoreAdd(mobj_t *mo)
{
    int i, slot = -1;
    T_WalkIgnorePrune();
    for (i = 0; i < WALK_IGNORE_MAX; i++)
    {
        if (walk_ignore[i] == mo)
            return; // already remembered
        if (walk_ignore[i] == NULL && slot < 0)
            slot = i;
    }
    if (slot < 0)
    {
        slot = walk_ignore_next;
        walk_ignore_next = (walk_ignore_next + 1) % WALK_IGNORE_MAX;
    }
    walk_ignore[slot] = mo;
    walk_ignore_type[slot] = mo->type;
    walk_ignore_x[slot] = mo->x;
    walk_ignore_y[slot] = mo->y;
}

static void T_WalkBegin(fixed_t step_target)
{
    player_t *pl = &players[consoleplayer];
    if (pl->mo == NULL || !T_InExplore())
        return;
    // Cancel any active GOTO path.
    T_GotoCancel();
    // Drop stop-once entries whose items are gone (collected,
    // removed, or left behind by a level change / save load).
    T_WalkIgnorePrune();
    walk_active = true;
    walk_blocked_tics = 0;
    walk_step_target = step_target;
    walk_thrust_off = 0;
    walk_last_x = pl->mo->x;
    walk_last_y = pl->mo->y;
    walk_start_x = pl->mo->x;
    walk_start_y = pl->mo->y;
    walk_start_z = pl->mo->floorz;
    printf("[WALK] started at (%d,%d,%d)\n",
           pl->mo->x >> 16, pl->mo->y >> 16, pl->mo->floorz >> 16);
}

boolean T_WalkActive(void)
{
    return walk_active;
}

void T_WalkStart(void)
{
    T_WalkBegin(0);
}

// WALK <angle>: turn first -- a RELATIVE turn of -90..+90 degrees
// (negative turns left, positive turns right; clamped to that
// range) -- then walk forward a small fixed distance instead of
// walking until a stop condition (2026-10-23). The turn is
// instant, the same way T_FaceTarget snaps facing. Doom angles
// increase counterclockwise, so a right (positive) turn subtracts.
void T_WalkStartStep(int degrees)
{
    player_t *pl = &players[consoleplayer];
    int deg = degrees;
    if (pl->mo == NULL || !T_InExplore())
        return;
    if (deg < -90)
        deg = -90;
    if (deg > 90)
        deg = 90;
    // degrees -> angle_t: a full turn is 2^32, computed in 16.16
    // fixed point to stay in 32-bit arithmetic.
    pl->mo->angle -= (angle_t) (((deg << 16) / 360) << 16);
    T_WalkBegin(WALK_STEP_DIST * FRACUNIT);
    printf("[WALK] turned %+d degrees (%s), stepping %d units\n",
           deg, deg < 0 ? "left" : "right", WALK_STEP_DIST);
}

// Explore strafe (-rlenv, SPEC.md §4): a fixed sideways step of the
// same distance as WALK <angle>, without turning. dir < 0 = left,
// dir > 0 = right.
void T_WalkStartStrafe(int dir)
{
    player_t *pl = &players[consoleplayer];
    if (pl->mo == NULL || !T_InExplore())
        return;
    T_WalkBegin(WALK_STEP_DIST * FRACUNIT);
    walk_thrust_off = dir < 0 ? ANG90 : (angle_t) -ANG90;
    printf("[WALK] strafing %s, stepping %d units\n",
           dir < 0 ? "left" : "right", WALK_STEP_DIST);
}

void T_WalkCancel(void)
{
    if (walk_active)
    {
        player_t *pl = &players[consoleplayer];
        if (pl->mo != NULL)
        {
            int moved = P_AproxDistance(pl->mo->x - walk_start_x,
                                        pl->mo->y - walk_start_y)
                        >> 16;
            printf("[WALK] stopped at (%d,%d,%d), moved %d from (%d,%d,%d)\n",
                   pl->mo->x >> 16, pl->mo->y >> 16, pl->mo->floorz >> 16, moved,
                   walk_start_x >> 16, walk_start_y >> 16, walk_start_z >> 16);
        }
        else
        {
            printf("[WALK] stopped\n");
        }
    }
    walk_active = false;
    walk_blocked_tics = 0;
    walk_step_target = 0;
    walk_thrust_off = 0;
}

// Called each tick in explore mode. Moves forward until stop condition.
void T_WalkTick(void)
{
    player_t *pl = &players[consoleplayer];
    mobj_t *mo;

    if (!walk_active)
        return;
    if (pl->mo == NULL || !T_InExplore())
    {
        T_WalkCancel();
        return;
    }
    mo = pl->mo;

    // Step mode: the distance budget is the stop condition, checked
    // first -- reaching it ends the walk even before the scanners.
    if (walk_step_target > 0)
    {
        int moved = P_AproxDistance(mo->x - walk_start_x,
                                    mo->y - walk_start_y) >> 16;
        if (moved >= (walk_step_target >> 16))
        {
            printf("[WALK] step complete at (%d,%d,%d), moved %d from (%d,%d,%d)\n",
                   mo->x >> 16, mo->y >> 16, mo->floorz >> 16, moved,
                   walk_start_x >> 16, walk_start_y >> 16, walk_start_z >> 16);
            mo->momx = 0;
            mo->momy = 0;
            walk_active = false;
            walk_blocked_tics = 0;
            walk_step_target = 0;
            return;
        }
    }

    // Check for nearby enemies or loot using shared scanner.
    // Items in the stop-once set are skipped (see T_WalkIgnoreAdd).
    {
        t_scan_result_t scan = T_ScanNearby(mo, 192, walk_ignore,
                                            WALK_IGNORE_MAX); // 192 units = 6 cells
        if (scan.nearest_enemy != NULL)
        {
            printf("[WALK] enemy nearby (%d units), stopping\n",
                   scan.enemy_dist >> 16);
            T_WalkCancel();
            return;
        }
        if (scan.nearest_loot != NULL || scan.nearest_pickup != NULL)
        {
            mobj_t *found = scan.nearest_loot != NULL ? scan.nearest_loot : scan.nearest_pickup;
            fixed_t d = scan.nearest_loot != NULL ? scan.loot_dist : scan.pickup_dist;
            // Only stop for loot we can actually reach: the scan is
            // straight-line, so loot behind a wall or in a pit would
            // stop WALK even though COLLECT can never get to it (and
            // the player would stand there looping). If the grid BFS
            // finds no path, ignore this loot and keep walking.
            int path_dirs[64];
            int steps = T_FindPathTo(mo, found->x, found->y, path_dirs, 64);
            if (steps >= 0)
            {
                printf("[WALK] loot nearby (%d units), stopping [type=%d at (%d,%d,%d)]\n",
                       d >> 16, found->type, found->x >> 16, found->y >> 16, found->floorz >> 16);
                // Stop ONCE for this item; later walks ignore it.
                T_WalkIgnoreAdd(found);
                T_WalkCancel();
                return;
            }
        }
    }

    // Check if we're stuck (not moving).
    {
        fixed_t dx = mo->x - walk_last_x;
        fixed_t dy = mo->y - walk_last_y;
        fixed_t moved = P_AproxDistance(dx, dy) >> 16;
        if (moved < 2) // Less than 2 units per tick = stuck
        {
            walk_blocked_tics++;
            if (walk_blocked_tics > 35) // 1 second stuck
            {
                printf("[WALK] blocked, stopping\n");
                T_WalkCancel();
                return;
            }
        }
        else
        {
            walk_blocked_tics = 0;
        }
        walk_last_x = mo->x;
        walk_last_y = mo->y;
    }

    // Keep moving forward: inject momentum in facing direction,
    // scaled by the shared movespeed displacement scaling.
    {
        angle_t ang = mo->angle + walk_thrust_off;
        fixed_t thrust = D_ScaleDisplacement(pl, FRACUNIT / 2);
        mo->momx += FixedMul(thrust, finecosine[ang >> ANGLETOFINESHIFT]);
        mo->momy += FixedMul(thrust, finesine[ang >> ANGLETOFINESHIFT]);
    }
}

// Called each tick in explore mode. Steps toward the current waypoint.
void T_GotoTick(void)
{
    player_t *pl = &players[consoleplayer];
    mobj_t *mo;
    fixed_t wx, wy, dx, dy;
    fixed_t dist_sq;

    if (!goto_active)
        return;
    if (pl->mo == NULL)
    {
        goto_finish(GOTO_RES_CANCELLED);
        return;
    }
    mo = pl->mo;

    if (goto_wp_index >= goto_wp_count)
    {
        int moved;
        if (goto_straight)
            fflush(stdout);
        moved = P_AproxDistance(mo->x - goto_start_x,
                                    mo->y - goto_start_y) >> 16;
        printf("[GOTO] arrived at (%d,%d,%d), moved %d from (%d,%d,%d)\n",
               mo->x >> 16, mo->y >> 16, mo->floorz >> 16, moved,
               goto_start_x >> 16, goto_start_y >> 16, goto_start_z >> 16);
        goto_finish(GOTO_RES_ARRIVED);
        return;
    }

    wx = goto_wp_x[goto_wp_index];
    wy = goto_wp_y[goto_wp_index];
    // Stall recovery: while re-centring, aim at the cell centre
    // instead of the waypoint (see T_RecenterAim).
    if (goto_recenter_tics > 0)
    {
        fixed_t ax, ay;
        goto_recenter_tics--;
        if (T_RecenterAim(mo, &ax, &ay))
        {
            wx = ax;
            wy = ay;
        }
        else
            goto_recenter_tics = 0;
    }
    dx = wx - mo->x;
    dy = wy - mo->y;
    dist_sq = (dx >> 16) * (dx >> 16) + (dy >> 16) * (dy >> 16);

    // Within 16 units: advance to next waypoint.
    if (goto_recenter_tics == 0 && dist_sq < GOTO_REACH * GOTO_REACH)
    {
        if (goto_straight)
        {
            printf("[GOTO] reached %d/%d at (%d,%d)\n", goto_wp_index + 1, goto_wp_count,
                   mo->x >> 16, mo->y >> 16);
            fflush(stdout);
        }
        goto_wp_index++;
        if (goto_straight && goto_wp_index < goto_wp_count)
            T_GotoLegStart(goto_wp_x[goto_wp_index - 1], goto_wp_y[goto_wp_index - 1]);
        return;
    }
    if (goto_straight && ++goto_leg_tics > goto_leg_max)
    {
        printf("[GOTO] blocked at (%d,%d) on the way to point %d/%d (not reached in %d s)\n",
               mo->x >> 16, mo->y >> 16, goto_wp_index + 1, goto_wp_count, goto_leg_max / TICRATE);
        goto_finish(GOTO_RES_BLOCKED);
        return;
    }

    // Move toward the waypoint the way the keyboard does: THRUST,
    // never velocity assignment (2026-10-22 — the old code
    // set momx/momy to a flat 16 u/tic, so a GOTO/COLLECT walk was
    // at full speed from the first tic and read as unnaturally fast
    // next to manual play). P_Thrust adds the keyboard's own run
    // increment (forwardmove[1] * 2048, movespeed-scaled inside
    // P_Thrust) to the player's momentum, and P_XYMovement's ground
    // friction (0xE800) decays it — so the walk spools up over
    // ~10 tics, cruises at the keyboard's ~16.7 u/tic terminal, and
    // coasts like manual play. The aim is recomputed every tic:
    // once the player crosses the waypoint the thrust reverses and
    // brakes, so arrival settles inside the <16u advance radius
    // instead of overshooting forever. Ground only, exactly like
    // P_MovePlayer's thrust gate.
    {
        angle_t aim = R_PointToAngle2(mo->x, mo->y, wx, wy);
        if (mo->z <= mo->floorz && goto_straight)
            T_GotoStraightThrust(pl, aim, P_AproxDistance(dx, dy));
        else if (mo->z <= mo->floorz)
            P_Thrust(pl, aim, forwardmove[1] * 2048);
        // Face movement direction for the viewmodel/HUD.
        mo->angle = aim;
    }

    // Blocked: physics owns the move now, so a wall shows up as no
    // displacement. Abort after ~1s of grinding on the spot.
    {
        fixed_t moved = P_AproxDistance(mo->x - goto_last_x,
                                        mo->y - goto_last_y);
        if (moved < 2 * FRACUNIT)
        {
            if (goto_stuck_tics == 12 && goto_recenter_tics == 0 && !goto_straight)
            {
                fixed_t ax, ay;
                if (T_RecenterAim(mo, &ax, &ay))
                {
                    goto_recenter_tics = 35;
                    printf("[GOTO] stalled off-centre; re-centring to (%d,%d,%d)\n",
                           ax >> 16, ay >> 16,
                           R_PointInSubsector(ax, ay)->sector->floorheight >> 16);
                }
            }
            if (++goto_stuck_tics > 35)
            {
                int moved = P_AproxDistance(mo->x - goto_start_x,
                                            mo->y - goto_start_y) >> 16;
                if (goto_straight)
                    printf("[GOTO] blocked at (%d,%d) on the way to point %d/%d\n",
                           mo->x >> 16, mo->y >> 16, goto_wp_index + 1, goto_wp_count);
                else
                printf("[GOTO] blocked at waypoint %d, aborting"
                       " at (%d,%d,%d), moved %d from (%d,%d,%d)\n",
                       goto_wp_index, mo->x >> 16, mo->y >> 16, mo->floorz >> 16,
                       moved, goto_start_x >> 16, goto_start_y >> 16, goto_start_z >> 16);
                goto_finish(GOTO_RES_BLOCKED);
                return;
            }
        }
        else
        {
            goto_stuck_tics = 0;
            goto_last_x = mo->x;
            goto_last_y = mo->y;
        }
    }
}

// ------------------------------------------------------------------
// COLLECT: autonomous walk to loot, driven by the game ticker.
// COLLECT owns target selection only (2026-10-22): T_DoCollect
// filters the loot in range into a distance-ordered candidate list
// (Diablo drops and player corpses the grid BFS can reach, then the
// vanilla-pickup fallback) and hands each candidate's position to
// the GOTO walker as a destination, one at a time. T_CollectTick is
// the mission monitor: it watches the current candidate and the
// GOTO walk's outcome -- picked up (success), arrived but refused
// by the pickup sweep, blocked (one re-plan retry, then the next
// candidate) -- under a 20-second cap. All movement, pathfinding,
// and stall recovery live in the GOTO walker. While the walk is
// active the FIFO driver dispatches nothing but diagnostics (input
// blocked), and combat entry cancels it (see T_EnterCombat).
// ------------------------------------------------------------------

#define COLLECT_MAX_TICS (35 * 20)  // 20-second hard cap
#define COLLECT_MAX_CANDS 32

static boolean collect_active = false;
static mobj_t *collect_cands[COLLECT_MAX_CANDS];
static int collect_cand_count = 0;
static int collect_cand_index = 0;  // candidate the GOTO walk is on
static int collect_leg_retries = 0; // re-plans tried for this candidate
static int collect_tics = 0;

boolean T_CollectActive(void)
{
    return collect_active;
}

void T_CollectCancel(void)
{
    if (collect_active)
    {
        printf("[COLLECT] walk cancelled\n");
    }
    collect_active = false;
    collect_cand_count = 0;
    collect_cand_index = 0;
    collect_leg_retries = 0;
    // The GOTO walker owns the movement: stop it too (this also
    // kills the walk velocity so the player doesn't coast).
    T_GotoCancel();
}

// Is this loot still in the world (not yet picked up)?
static boolean collect_mo_present(mobj_t *target)
{
    thinker_t *th;
    if (target == NULL)
        return false;
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        if ((mobj_t *)th == target)
            return true;
    }
    return false;
}

// Hand the current candidate's position to the GOTO walker and
// announce the target. Returns false when GOTO can't start (no
// path -- the candidate went stale between filtering and start).
static boolean collect_start_leg(void)
{
    player_t *player = &players[consoleplayer];
    mobj_t *loot = collect_cands[collect_cand_index];

    if (!T_GotoStart(loot->x, loot->y))
        return false;

    {
        const diablo_itemdef_t *def;
        int item_id = loot->diablo_loot_id;
        static char msg[64];
        def = D_GetItemDef(D_ITEMTIER(item_id), D_ITEMIDX(item_id));
        if (def)
        {
            char namebuf[96];
            D_ItemDisplayName(def, namebuf, sizeof(namebuf));
            snprintf(msg, sizeof(msg), "COLLECTING: %.51s", namebuf);   // fits msg[64]
        }
        else
            snprintf(msg, sizeof(msg), "COLLECTING LOOT...");
        player->message = msg;
    }
    printf("[COLLECT] walking to loot at (%d,%d,%d)\n",
           loot->x >> 16, loot->y >> 16, loot->floorz >> 16);
    return true;
}

// Setup only: filter the reachable loot into the candidate list and
// hand the first candidate's position to the GOTO walker. Movement
// is GOTO's from here; T_CollectTick monitors the mission. Returns
// true when a walk started. Returns false when COLLECT is blocked
// (combat, pulse, dead) or when no candidate has a path -- the
// caller then ignores the request; nothing was set in motion.
boolean T_DoCollect(void)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo = player->mo;
    int path_dirs[64];
    int steps = -1;

    if (!T_Active() || mo == NULL)
    {
        printf("[COLLECT] blocked: T_Active=%d mo=%p\n", T_Active(), (void*)mo);
        return false;
    }
    if (!T_ActorAlive())
    {
        printf("[COLLECT] blocked: actor not alive\n");
        return false;
    }
    if (T_InPulse() || turnctrl.executing)
    {
        printf("[COLLECT] blocked: in_pulse=%d executing=%d\n",
               T_InPulse(), turnctrl.executing);
        return false;
    }
    // COLLECT only works in explore mode, not during turn-based combat.
    if (!T_InExplore())
    {
        printf("[COLLECT] blocked: not in explore mode (state=%d)\n",
               turnctrl.state);
        return false;
    }

    printf("[COLLECT] attempting: player at (%d,%d,%d)\n",
           mo->x >> 16, mo->y >> 16, mo->floorz >> 16);

    // Filter loot targets in order of distance: every one the grid
    // BFS can reach becomes a candidate destination for GOTO.
    {
        // Collect all loot, sorted by distance (simple insertion sort,
        // max 32 items).
        mobj_t *loot_list[32];
        fixed_t loot_dist[32];
        int loot_count = 0;
        thinker_t *th;
        mobj_t *lmo;
        int li;

        for (th = thinkercap.next; th != &thinkercap; th = th->next)
        {
            if (th->function.acp1 != (actionf_p1)P_MobjThinker)
                continue;
            lmo = (mobj_t *)th;
            // Include Diablo loot drops AND player corpses (both recoverable via G/COLLECT).
            if (!((lmo->type >= MT_LOOT_NORMAL && lmo->type <= MT_LOOT_UNIQUE) || lmo->is_player_corpse))
                continue;
            if (lmo->health <= 0 && !lmo->is_player_corpse)
                continue;
            if (loot_count >= 32)
                break;
            {
                fixed_t dx = lmo->x - mo->x;
                fixed_t dy = lmo->y - mo->y;
                fixed_t dist = (dx >> 16) * (dx >> 16) + (dy >> 16) * (dy >> 16);
                if (dist > T_LOOT_MAX_DIST_SQ)
                    continue;
                // Insertion sort by distance
                for (li = loot_count; li > 0 && loot_dist[li-1] > dist; li--)
                {
                    loot_list[li] = loot_list[li-1];
                    loot_dist[li] = loot_dist[li-1];
                }
                loot_list[li] = lmo;
                loot_dist[li] = dist;
                loot_count++;
            }
        }

        collect_cand_count = 0;
        for (li = 0; li < loot_count; li++)
        {
            steps = T_FindPathTo(mo, loot_list[li]->x, loot_list[li]->y, path_dirs, 64);
            if (steps >= 0)
                collect_cands[collect_cand_count++] = loot_list[li];
            else
                printf("[COLLECT] loot %d unreachable, trying next\n", li);
        }
    }

    // Fall back to the nearest vanilla pickup if no Diablo loot path.
    if (collect_cand_count == 0)
    {
        t_scan_result_t scan = T_ScanNearby(mo, T_LOOT_MAX_DIST, NULL, 0);
        if (scan.nearest_pickup != NULL)
        {
            // An ammo cache is only worth the walk when a magazine
            // has room for it: P_GiveAmmo refuses it otherwise, so
            // it can never be picked up (magazines auto-replenish in
            // explore, making "full" the steady state -- the walk
            // used to go stand on a clip forever). A useless cache
            // is no target: COLLECT returns false and it is ignored.
            if (P_IsAmmoCache(scan.nearest_pickup)
                && !P_AmmoCacheHasRoom())
            {
                printf("[COLLECT] nearest pickup is an ammo cache, "
                       "magazines full -- ignoring\n");
            }
            else
            {
                steps = T_FindPathTo(mo, scan.nearest_pickup->x,
                                     scan.nearest_pickup->y, path_dirs, 64);
                if (steps >= 0)
                    collect_cands[collect_cand_count++] = scan.nearest_pickup;
            }
        }
    }

    if (collect_cand_count == 0)
    {
        player->message = "NO REACHABLE LOOT.";
        printf("[COLLECT] no reachable loot\n");
        return false;
    }

    // One autonomous walk at a time: it overrides GOTO and WALK.
    T_GotoCancel();
    T_WalkCancel();
    collect_cand_index = 0;
    collect_leg_retries = 0;
    collect_tics = 0;
    collect_active = true;

    // Start the first leg; a candidate that went stale between the
    // filter and now is skipped for the next one.
    while (collect_cand_index < collect_cand_count
           && !collect_start_leg())
    {
        printf("[COLLECT] candidate %d would not start, trying next\n",
               collect_cand_index);
        collect_cand_index++;
    }
    if (collect_cand_index >= collect_cand_count)
    {
        collect_active = false;
        collect_cand_count = 0;
        player->message = "NO REACHABLE LOOT.";
        printf("[COLLECT] no reachable loot\n");
        return false;
    }
    return true;
}

// Per-tick collect monitor (explore mode). COLLECT delegates all
// movement to the GOTO walker; this only watches the mission: the
// 20-second cap, success when the current candidate leaves the
// world (the pickup sweep got it), and the GOTO leg outcomes --
// arrived (sweep refused it, or a filled ammo cache), blocked (one
// re-plan retry, then the next candidate), no path / cancelled
// (next candidate). Ends when a candidate is collected, when a
// refusal is final, or when the candidates run out.
void T_CollectTick(void)
{
    player_t *pl = &players[consoleplayer];
    mobj_t *target;

    if (!collect_active)
        return;
    if (pl->mo == NULL || !T_InExplore() || !T_ActorAlive())
    {
        T_CollectCancel();
        return;
    }

    if (++collect_tics > COLLECT_MAX_TICS)
    {
        printf("[COLLECT] timed out after %d tics\n", collect_tics);
        pl->message = "COLLECT TIMED OUT.";
        T_CollectCancel();
        return;
    }

    target = collect_cands[collect_cand_index];

    // Picked up (the presence sweep removed it from the world) or gone.
    if (!collect_mo_present(target))
    {
        printf("[COLLECT] done: loot picked up\n");
        pl->message = "LOOT COLLECTED.";
        T_CollectCancel();
        return;
    }

    if (T_GotoActive())
        return; // the GOTO walker is still walking to it

    // The leg ended; its outcome decides what happens next.
    switch (T_GotoResult())
    {
    case GOTO_RES_ARRIVED:
        // Standing on it, but it is still in the world: the pickup
        // sweep refused it. An ammo cache the magazines no longer
        // have room for gets its own message (they can fill during
        // the walk); anything else (backpack full, armor not an
        // upgrade) already printed its refusal -- just end the walk.
        if (!(target->type >= MT_LOOT_NORMAL
              && target->type <= MT_LOOT_UNIQUE)
            && !target->is_player_corpse
            && P_IsAmmoCache(target)
            && !P_AmmoCacheHasRoom())
        {
            printf("[COLLECT] ammo cache unusable: magazines full\n");
            pl->message = "MAGAZINES FULL.";
        }
        else
        {
            printf("[COLLECT] arrived, but the loot was not picked up\n");
        }
        T_CollectCancel();
        return;

    case GOTO_RES_BLOCKED:
        // Physics refused a route the grid believes in (a door that
        // closed again, a prop in the way). Re-plan the same
        // candidate once from where we stand before giving up on it;
        // if the retry starts, the mission continues on it.
        if (collect_leg_retries == 0)
        {
            collect_leg_retries++;
            printf("[COLLECT] leg blocked; re-planning to the same loot\n");
            if (collect_start_leg())
                return;
        }
        break;

    default: // NOPATH / CANCELLED / NONE: this candidate is done
        break;
    }

    // Advance to the next candidate, if any.
    collect_cand_index++;
    collect_leg_retries = 0;
    while (collect_cand_index < collect_cand_count)
    {
        if (collect_start_leg())
            return;
        printf("[COLLECT] candidate %d would not start, trying next\n",
               collect_cand_index);
        collect_cand_index++;
    }
    printf("[COLLECT] no candidate could be walked to\n");
    pl->message = "CAN'T REACH LOOT.";
    T_CollectCancel();
}

void T_DoMove(int dir)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo = player->mo;
    angle_t moveangle;
    static const angle_t diroff[4] = { 0, (angle_t)-ANG90, ANG180, ANG90 };
    static const turnaction_t kinds[4] =
        { TA_MOVE_N, TA_MOVE_E, TA_MOVE_S, TA_MOVE_W };

    if (!T_Active() || mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    if (T_InPulse() || turnctrl.executing)
        return;
    if (dir < 0 || dir > 3)
        return;
    if (!T_CanAfford(TA_MOVE_N))
    {
        T_RefuseTP(TA_MOVE_N);
        return;
    }

    // No auto-facing: steps are facing-relative and never rotate the
    // view. A/D strafe without swinging the camera; arrows turn it.
    moveangle = mo->angle + diroff[dir];
    T_Enqueue(kinds[dir], T_CostFor(TA_MOVE_N), moveangle, NULL);
}

// Preview: move the player mobj along a world-space angle without any
// game logic (no pulse, no TP). Used during planning so the first-person
// camera reflects queued moves before END TURN commits them.
static void T_PreviewMove(angle_t moveangle)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo = player->mo;
    fixed_t dx, dy;

    if (mo == NULL)
        return;
    {
        fixed_t step = T_StepLen(player);
        dx = FixedMul(step, finecosine[moveangle >> ANGLETOFINESHIFT]);
        dy = FixedMul(step, finesine[moveangle >> ANGLETOFINESHIFT]);
    }
    // Preview the destination T_ExecMove will animate toward: scaled STEP_LEN
    // in the move direction, with wall sliding. Matches the smooth execution.
    if (!P_TryMove(mo, mo->x + dx, mo->y + dy))
    {
        mo->momx = dx;
        mo->momy = dy;
        P_SlideMove(mo);
        mo->momx = mo->momy = 0;
    }
    mo->momz = 0;
    // Snap z to the new floor, but limited to one step (24 units). P_TryMove
    // updates floorz but not z; without a snap the preview floats over
    // declining slopes. But snapping the full drop teleports through
    // multi-step stairs and wedges the player inside stair geometry.
    // A single-step snap handles slopes and one stair; larger drops are left
    // for the execution's gravity (P_ZMovement) to settle naturally.
    if (mo->z > mo->floorz)
    {
        fixed_t drop = mo->z - mo->floorz;
        if (drop <= 24 * FRACUNIT)
            mo->z = mo->floorz;
        // else: leave z; the smooth execution will fall during its tics.
    }
    else if (mo->z < mo->floorz)
    {
        // Stepping up: snap up (P_TryMove already validated the step).
        mo->z = mo->floorz;
    }
    // Run z-physics for good measure (viewheight smoothing).
    P_ZMovement(mo);
}

// Executor: step along a snapshotted world-space angle. Collision-
// aware with partial progress (sub-steps avoid tunneling through thin
// lines). Returns true: a settle pulse was begun.
static boolean T_ExecMove(angle_t moveangle)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo = player->mo;

    if (mo == NULL)
        return false;

    // Smooth movement: don't teleport. Destination is STEP_LEN in the move
    // direction from the current position — the same target T_PreviewMove
    // shows during planning. T_PulseOneTic animates toward it each tick at
    // keyboard speed, easing out on arrival, and ends the pulse when within
    // epsilon. The pulse lasts until arrival (or the failsafe cap), so the
    // player loses control for the full move.
    {
        int tics = D_ScaleMoveTics(player, T_MOVE_BASE_TICS);
        fixed_t dx, dy;
        dx = FixedMul(T_StepLen(player), finecosine[moveangle >> ANGLETOFINESHIFT]);
        dy = FixedMul(T_StepLen(player), finesine[moveangle >> ANGLETOFINESHIFT]);
        turnctrl.move_tx = mo->x + dx;
        turnctrl.move_ty = mo->y + dy;
        turnctrl.move_tics = tics * 3; // failsafe: 3x the nominal duration
        // Note: do NOT touch mo->angle here. The move direction is already
        // baked into move_tx/move_ty; facing stays as the player set it.
        // Strafing and backing up must not rotate the view.
    }

    // Run z-physics (stairs, floor snap, smooth viewheight). P_TryMove
    // updates floorz but not z; without this, z lags behind on stairs
    // and the 24-unit step check fails.
    P_ZMovement(mo);

    // Settle pulse: lasts until the smooth move arrives (T_PulseOneTic ends
    // it early on arrival) or the failsafe cap hits. Monsters stay frozen.
    // Movement speed modifier shortens the cap.
    {
        int tics = D_ScaleMoveTics(player, T_MOVE_BASE_TICS);
        T_BeginPulse(tics * 3, true, false);
    }
    T_DumpState("exec-move");
    return true;
}

// ------------------------------------------------------------------
// TURN: free view rotation. Arrow keys rotate the player's facing by a
// fixed 45-degree increment (8 presses per full rotation — the classic
// Doom snap feel). This is view control, not a game action: 0 TP, no
// pulse, legal in PLANNING/TARGETING/CONFIRM. The target list is
// refreshed so markers track the new facing.
// dir: -1 = turn left (counterclockwise), +1 = turn right.
// ------------------------------------------------------------------
void T_DoTurn(int dir)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo = player->mo;

    if (!T_Active() || mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    if (T_InPulse() || turnctrl.executing)
        return;

    // Queue the turn: it costs 0 TP (view control) but participates in the
    // turn order. Execution is instant (no smooth animation).
    // Preview: apply the angle immediately so planning shows the result;
    // execution resets to turn_start and re-applies in order.
    T_Enqueue(dir < 0 ? TA_TURN_L : TA_TURN_R, 0, 0, NULL);
    if (dir < 0)
        mo->angle += ANG45;
    else
        mo->angle -= ANG45;
    T_RefreshTargets();
    T_ValidateSelection();
    T_DumpState("turn-queued");
}

// Executor: instant 45-degree turn. No pulse, no animation — the view
// snaps, matching the planning preview.
static boolean T_ExecTurn(boolean left)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo = player->mo;

    if (mo == NULL)
        return false;

    if (left)
        mo->angle += ANG45; // counterclockwise = left
    else
        mo->angle -= ANG45; // clockwise = right

    T_RefreshTargets();
    T_ValidateSelection();
    T_DumpState("exec-turn");
    return false; // no pulse: instant
}

// ------------------------------------------------------------------
// USE: interact with the line in front (doors, switches).
// Queue model: enqueued with the same affordability validation;
// executes from the player's position at drain time.
// ------------------------------------------------------------------
void T_DoUse(void)
{
    if (!T_Active() || players[consoleplayer].mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    if (T_InPulse() || turnctrl.executing)
        return;
    if (!T_CanAfford(TA_USE))
    {
        T_RefuseTP(TA_USE);
        return;
    }

    T_Enqueue(TA_USE, T_CostFor(TA_USE), 0, NULL);
}

// Executor: use whatever line is in front at execution time.
// Returns true: a settle pulse was begun.
static boolean T_ExecUse(void)
{
    player_t *player = &players[consoleplayer];

    if (player->mo == NULL)
        return false;
    P_UseLines(player);
    T_BeginPulse(6, true, true);
    T_DumpState("exec-use");
    return true;
}

// Executors (defined below): return true when a settle pulse was
// begun (drain pauses until T_EndPulse), false on a graceful skip
// (drain continues inline, TP refunded). T_ExecMove/T_ExecUse are
// defined above.

// ------------------------------------------------------------------
// END TURN: drain the queued actions FIFO — each entry executes through
// its normal implementation with its settle pulse — then the enemy
// phase runs as before, then enemy-phase bookkeeping. An empty queue skips
// straight to the enemy phase. END TURN is always legal (0 TP) from
// every state.
// ------------------------------------------------------------------
void T_DoEndTurn(void)
{
    if (!T_Active())
        return;
    if (T_InPulse() || turnctrl.executing)
        return;
    if (!T_ActorAlive())
        return;

    // Leaving a selection state: drop the target, back to planning.
    turnctrl.selected_target = -1;
    if (turnctrl.state == TS_TARGETING || turnctrl.state == TS_CONFIRM)
        turnctrl.state = TS_PLANNING;

    if (turnctrl.queue_len == 0)
    {
        // Empty queue: run a short 0.5s settle phase to let the
        // game breathe, then back to planning. This ensures T always
        // does something visible.
        turnctrl.executing = true;
        // (Ammo refills when the reload animation completes during
        // the pulse (P_MovePsprites/A_WeaponReady), not batch.
        // Cooldowns/charges tick every game tic via T_TickCharges,
        // not on turn end.)
        T_BeginPulse(18, false, false);
        players[consoleplayer].message = "Waiting...";
    }
    else
    {
        player_t *player = &players[consoleplayer];
        turnctrl.executing = true;
        // (Ammo refills when the reload animation completes during
        // the pulse (P_MovePsprites/A_WeaponReady), not batch.
        // Cooldowns/charges tick every game tic via T_TickCharges,
        // not on turn end.)
        // First-person replay: teleport back to the turn start, then
        // replay the queue. Unlink/relink the mobj so the sector link
        // stays valid for P_TryMove during the replay.
        if (player->mo != NULL)
        {
            P_UnsetThingPosition(player->mo);
            player->mo->x = turnctrl.turn_start_x;
            player->mo->y = turnctrl.turn_start_y;
            player->mo->z = turnctrl.turn_start_z;
            player->mo->angle = turnctrl.turn_start_angle;
            P_SetThingPosition(player->mo);
            // Refresh cached floor/ceiling: P_SetThingPosition relinks the
            // sector but leaves mo->floorz/ceilingz stale (from the planning
            // end position). Stale floorz makes P_ZMovement think the player
            // is airborne and fall through the real floor.
            player->mo->floorz = player->mo->subsector->sector->floorheight;
            player->mo->ceilingz = player->mo->subsector->sector->ceilingheight;
            turnctrl.replay_start_x = turnctrl.turn_start_x;
            turnctrl.replay_start_y = turnctrl.turn_start_y;
            turnctrl.replay_start_angle = turnctrl.turn_start_angle;
        }
        turnctrl.replay_tic = 0;
        players[consoleplayer].message = "Replaying queued actions...";
        // Drain via the original pulse mechanism: T_ExecuteNext processes
        // one entry, settle pulses (3 tics) make each step visible.
        T_ExecuteNext();
    }
    T_DumpState("end-turn");
}

// Drain one queue entry: shift it off and run its executor. Entries
// that begin a settle pulse return true and the drain pauses until
// T_EndPulse; gracefully skipped entries return false and the drain
// continues inline. When the queue is fully drained, the enemy phase
// begins. Called from T_DoEndTurn and T_EndPulse.
// Execute a single queue entry. Returns true if it started a settle
// pulse (drain pauses until T_EndPulse), false otherwise. When the
// queue is empty, ends the replay and begins the enemy phase.
boolean T_ExecuteOne(void)
{
    t_queueentry_t e;
    int i;
    boolean pulsed;

    // Player died: stop executing, clear the queue.
    if (!T_ActorAlive())
    {
        turnctrl.queue_len = 0;
        turnctrl.queue_tp = 0;
        turnctrl.executing = false;
        return false;
    }

    if (turnctrl.queue_len == 0)
    {
        turnctrl.executing = false;
        // Queue empty: check if combat should end.
        T_RefreshTargets();
        if (T_NumCombatants() == 0)
        {
            T_EnterExplore();
        }
        else
        {
            turnctrl.state = TS_PLANNING;
            turnctrl.tp = turnctrl.tp_max;
        }
        return false;
    }

    e = turnctrl.queue[0];
    for (i = 1; i < turnctrl.queue_len; i++)
        turnctrl.queue[i - 1] = turnctrl.queue[i];
    turnctrl.queue_len--;
    // TP was reserved at enqueue; the reservation now funds this
    // execution. A skipped action refunds it (see executors).
    turnctrl.queue_tp -= e.cost;

    switch (e.action)
    {
      case TA_MOVE_N: case TA_MOVE_S:
      case TA_MOVE_E: case TA_MOVE_W:
        pulsed = T_ExecMove(e.moveangle);
        break;
      case TA_TURN_L:
        pulsed = T_ExecTurn(true);
        break;
      case TA_TURN_R:
        pulsed = T_ExecTurn(false);
        break;
      case TA_ATTACK:
        pulsed = T_ExecAttack(e.target, e.cost, false);
        break;
      case TA_USE:
        pulsed = T_ExecUse();
        break;
      default:
        pulsed = false;
        break;
    }
    return pulsed;
}

void T_ExecuteNext(void)
{
    while (turnctrl.queue_len > 0)
    {
        if (T_ExecuteOne())
            return; // T_EndPulse resumes the drain
    }
    // Queue drained: run a short 0.5s (18 tics) settle phase to let
    // attacks play out, then exit to planning/explore.
    T_BeginPulse(18, false, false);
    players[consoleplayer].message = "Executing...";
}

// ------------------------------------------------------------------
// UNDO (Backspace): remove the last queued action and refund its TP.
// CLEAR (Z): drop the whole queue and refund all reserved TP.
// Both are free and legal whenever planning input is live.
// ------------------------------------------------------------------
void T_DoUndoQueue(void)
{
    t_queueentry_t *e;
    char name[48];
    static char msg[64];

    if (!T_Active())
        return;
    if (T_InPulse() || turnctrl.executing)
        return;
    if (turnctrl.queue_len == 0)
    {
        players[consoleplayer].message = "Queue is empty.";
        return;
    }
    e = &turnctrl.queue[--turnctrl.queue_len];
    turnctrl.tp += e->cost;
    turnctrl.queue_tp -= e->cost;
    T_QueueEntryName(e, name, sizeof(name));
    M_snprintf(msg, sizeof(msg), "Undid %s (+%d %s).", name, e->cost,
               e->cost == 1 ? "point" : "points");
    players[consoleplayer].message = msg;
    printf("[TURN] undo %s refund=%d tp=%d qlen=%d\n",
           name, e->cost, turnctrl.tp, turnctrl.queue_len);
    // Preview: reverse the undone move so the camera steps back.
    if (e->action == TA_MOVE_N || e->action == TA_MOVE_S
        || e->action == TA_MOVE_E || e->action == TA_MOVE_W)
        T_PreviewMove(e->moveangle + ANG180);
    // Preview: reverse the undone turn.
    if (players[consoleplayer].mo != NULL)
    {
        if (e->action == TA_TURN_L)
            players[consoleplayer].mo->angle -= ANG45;
        else if (e->action == TA_TURN_R)
            players[consoleplayer].mo->angle += ANG45;
    }
    T_DumpState("undo");
}

void T_DoClearQueue(void)
{
    int refund;
    static char msg[64];

    if (!T_Active())
        return;
    if (T_InPulse() || turnctrl.executing)
        return;
    if (turnctrl.queue_len == 0)
    {
        players[consoleplayer].message = "Queue is empty.";
        return;
    }
    refund = turnctrl.queue_tp;
    turnctrl.tp += refund;
    turnctrl.queue_tp = 0;
    turnctrl.queue_len = 0;
    // Preview: teleport the camera back to the turn start.
    // Unlink/relink so the sector link stays valid.
    if (players[consoleplayer].mo != NULL)
    {
        mobj_t *mo = players[consoleplayer].mo;
        P_UnsetThingPosition(mo);
        mo->x = turnctrl.turn_start_x;
        mo->y = turnctrl.turn_start_y;
        mo->z = turnctrl.turn_start_z;
        mo->angle = turnctrl.turn_start_angle;
        P_SetThingPosition(mo);
        // Refresh cached floor/ceiling (see T_DoEndTurn).
        mo->floorz = mo->subsector->sector->floorheight;
        mo->ceilingz = mo->subsector->sector->ceilingheight;
    }
    M_snprintf(msg, sizeof(msg), "Queue cleared (+%d %s).", refund,
               refund == 1 ? "point" : "points");
    players[consoleplayer].message = msg;
    printf("[TURN] clear queue refund=%d tp=%d\n", refund, turnctrl.tp);
    T_DumpState("clear-queue");
}

// ------------------------------------------------------------------
// Target selection (phase 3): free, reversible. Tab / ] cycle forward,
// [ cycles back, number keys jump directly. Selecting enters TARGETING
// with a preview; ESC cancels back to PLANNING.
// ------------------------------------------------------------------
static void T_EnterTargeting(int idx)
{
    T_RefreshTargets();
    if (T_NumTargets() == 0)
    {
        // Enter targeting mode even with no targets — the player can
        // hold Ctrl and navigate as targets appear.
        turnctrl.selected_target = -1;
        turnctrl.state = TS_TARGETING;
        players[consoleplayer].message = "No visible targets. (arrows to scan)";
        T_DumpState("select-empty");
        return;
    }
    if (idx < 0)
        idx = 0;
    if (idx >= T_NumTargets())
        idx = T_NumTargets() - 1;
    turnctrl.selected_target = idx;
    turnctrl.state = TS_TARGETING;
    T_DumpState("select");
}

void T_DoSelectNext(void)
{
    int n;
    if (!T_Active() || players[consoleplayer].mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    if (T_InPulse())
        return;
    T_RefreshTargets();
    n = T_NumTargets();
    if (n == 0)
    {
        players[consoleplayer].message = "No visible targets.";
        return;
    }
    if (turnctrl.selected_target < 0)
        T_EnterTargeting(0);
    else
        T_EnterTargeting((turnctrl.selected_target + 1) % n);
}

// ------------------------------------------------------------------
// Hold-Ctrl targeting: hold Ctrl to enter targeting mode, arrows
// navigate (camera snaps to each target), release Ctrl to confirm.
// ------------------------------------------------------------------
static void T_FaceTarget(mobj_t *target);

void T_StartCtrlTargeting(void)
{
    mobj_t *target;
    if (!T_Active() || players[consoleplayer].mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    // Switching targets breaks the continuous-weapon lock.
    T_ClearContinuousFire();
    // --eval: no turn-based combat at all (2026-11-17), so no
    // explore mini-combat either (Ctrl / ATTACK do nothing in explore).
    if (turnctrl.state == TS_EXPLORE && (eval_mode || !t_turnbased))
        return;
    // Mini-combat: allow hold-Ctrl in explore mode for barrels/props.
    if (turnctrl.state == TS_EXPLORE)
    {
        // Initialize a single-turn combat. No spotter, no telegraph.
        turnctrl.state = TS_PLANNING;
        turnctrl.tp = turnctrl.tp_max;
        turnctrl.queue_len = 0;
        turnctrl.queue_tp = 0;
        turnctrl.selected_target = -1;
        turnctrl.executing = false;
        turnctrl.mini_combat = true;
        // Mini-combat is combat: the explore-mode map hides.
        automapactive = false;
        if (players[consoleplayer].mo != NULL)
        {
            turnctrl.turn_start_x = players[consoleplayer].mo->x;
            turnctrl.turn_start_y = players[consoleplayer].mo->y;
            turnctrl.turn_start_z = players[consoleplayer].mo->z;
            turnctrl.turn_start_angle = players[consoleplayer].mo->angle;
        }
        players[consoleplayer].message = "Mini-combat: targeting...";
    }
    else if (turnctrl.state != TS_PLANNING)
    {
        return;
    }
    T_RefreshTargets();
    // Enter targeting mode even with no targets — the player can hold
    // Ctrl to look for targets, arrows scan as they appear.
    turnctrl.ctrl_held = true;
    turnctrl.ctrl_targeting = true;
    T_EnterTargeting(0);
    // Snap camera to the first target (if any).
    target = T_TargetMobj(turnctrl.selected_target);
    if (target != NULL)
        T_FaceTarget(target);
    if (turnctrl.selected_target < 0)
        players[consoleplayer].message = "Targeting... (no targets, arrows to scan, release CTRL to cancel)";
    else
        players[consoleplayer].message = "Targeting... (arrows navigate, release CTRL to fire)";
}

void T_CtrlTargetNavigate(int dir)
{
    mobj_t *target;
    int n;
    if (!turnctrl.ctrl_targeting)
        return;
    T_RefreshTargets();
    n = T_NumTargets();
    if (n == 0)
        return;
    if (dir > 0)
        T_EnterTargeting((turnctrl.selected_target + 1) % n);
    else
        T_EnterTargeting((turnctrl.selected_target - 1 + n) % n);
    // Snap camera to the new target.
    target = T_TargetMobj(turnctrl.selected_target);
    if (target != NULL)
        T_FaceTarget(target);
}

void T_ConfirmCtrlTarget(void)
{
    mobj_t *target;
    player_t *player = &players[consoleplayer];
    boolean was_mini;
    turnctrl.ctrl_held = false;
    if (!turnctrl.ctrl_targeting)
        return;
    turnctrl.ctrl_targeting = false;
    was_mini = turnctrl.mini_combat;
    if (!T_Active() || player->mo == NULL)
    {
        if (was_mini) { turnctrl.mini_combat = false; turnctrl.state = TS_EXPLORE; }
        return;
    }
    if (!T_ActorAlive())
    {
        if (was_mini) { turnctrl.mini_combat = false; turnctrl.state = TS_EXPLORE; }
        return;
    }
    // Validate and queue directly, skipping the CONFIRM state.
    // The camera snap was the preview.
    T_ValidateSelection();
    if (turnctrl.selected_target < 0)
    {
        // Mini-combat with no target: allow firing in the facing direction.
        // This lets the player shoot walls (secrets) that aren't targetable
        // mobjs. The vanilla hitscan will hit whatever is in front.
        // Queues the attack but does NOT auto-end — user presses Enter.
        if (was_mini)
        {
            // Queue an untargeted attack. Entry into turn-based
            // combat must not abort when the attack itself is
            // refused (2026-10-23): ATTACK from explore is
            // also the agent's way to freeze the world against
            // passive damage, and the equipped kit is often the
            // one that cannot fire (a BFG under a full charge).
            // The refusal message stands, no attack is queued,
            // and planning HOLDS -- the agent UNDOs nothing,
            // queues its moves, and ends the turn as usual.
            if (!T_KitCanFire(player->readyweapon))
            {
                player->message = T_KitDenyReason(player->readyweapon);
                printf("[TURN] ATTACK entry: kit cannot fire - planning holds, no attack queued\n");
                turnctrl.state = TS_PLANNING;
                return;
            }
            if (!T_CanAfford(TA_ATTACK))
            {
                T_RefuseTP(TA_ATTACK);
                printf("[TURN] ATTACK entry: attack TP unaffordable - planning holds, no attack queued\n");
                turnctrl.state = TS_PLANNING;
                return;
            }
            if (!T_HasAmmoForKit(player->readyweapon))
            {
                T_RefuseMana(player->readyweapon);
                printf("[TURN] ATTACK entry: no ammo for kit - planning holds, no attack queued\n");
                turnctrl.state = TS_PLANNING;
                return;
            }
            T_Enqueue(TA_ATTACK, T_CostFor(TA_ATTACK), 0, NULL);
            player->message = "Queued attack (no target) — press Enter to fire.";
            // Stay in planning; do NOT auto-end. User presses Enter.
            turnctrl.ctrl_targeting = false;
            turnctrl.ctrl_held = false;
            turnctrl.state = TS_PLANNING;
            return;
        }
        if (was_mini) { turnctrl.mini_combat = false; turnctrl.state = TS_EXPLORE; }
        else turnctrl.state = TS_PLANNING;
        return;
    }
    target = T_TargetMobj(turnctrl.selected_target);
    if (target == NULL)
    {
        player->message = "Target lost.";
        if (was_mini) { turnctrl.mini_combat = false; turnctrl.state = TS_EXPLORE; }
        else turnctrl.state = TS_PLANNING;
        return;
    }
    if (!T_KitCanFire(player->readyweapon))
    {
        player->message = T_KitDenyReason(player->readyweapon);
        if (was_mini) { turnctrl.mini_combat = false; turnctrl.state = TS_EXPLORE; }
        else turnctrl.state = TS_PLANNING;
        return;
    }
    if (!T_CanAfford(TA_ATTACK))
    {
        T_RefuseTP(TA_ATTACK);
        if (was_mini) { turnctrl.mini_combat = false; turnctrl.state = TS_EXPLORE; }
        else turnctrl.state = TS_PLANNING;
        return;
    }
    if (!T_HasAmmoForKit(player->readyweapon))
    {
        T_RefuseMana(player->readyweapon);
        if (was_mini) { turnctrl.mini_combat = false; turnctrl.state = TS_EXPLORE; }
        else turnctrl.state = TS_PLANNING;
        return;
    }
    // Commit: enqueue the attack.
    T_Enqueue(TA_ATTACK, T_CostFor(TA_ATTACK), 0, target);
    // Continuous weapons lock onto the target: arm the continuous
    // fire tick (this path previously never armed it -- the lock
    // only existed on the F-key confirm path).
    T_SetupContinuousFire(target);
    turnctrl.selected_target = -1;
    turnctrl.state = TS_PLANNING;
    // Mini-combat: do NOT auto-end. User presses Enter to fire.
    // (mini_combat flag stays set; cleared on turn end.)
}

void T_DoSelectPrev(void)
{
    int n;
    if (!T_Active() || players[consoleplayer].mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    if (T_InPulse())
        return;
    T_RefreshTargets();
    n = T_NumTargets();
    if (n == 0)
    {
        players[consoleplayer].message = "No visible targets.";
        return;
    }
    if (turnctrl.selected_target < 0)
        T_EnterTargeting(n - 1);
    else
        T_EnterTargeting((turnctrl.selected_target - 1 + n) % n);
}

void T_DoSelectNum(int num)
{
    if (!T_Active() || players[consoleplayer].mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    if (T_InPulse())
        return;
    // Numbers are 1-based for the player.
    T_EnterTargeting(num - 1);
}

void T_DoCancel(void)
{
    if (!T_Active())
        return;
    if (T_InPulse())
        return;
    if (turnctrl.state == TS_TARGETING || turnctrl.state == TS_CONFIRM)
    {
        turnctrl.selected_target = -1;
        turnctrl.state = TS_PLANNING;
        players[consoleplayer].message = "Targeting cancelled.";
        T_DumpState("cancel");
    }
}

// ------------------------------------------------------------------
// ATTACK (phase 3): preview -> confirm -> auto-face -> pulse.
// F/Enter in TARGETING enters CONFIRM; F/Enter in CONFIRM fires.
// The attack resolves against the confirmed actor ID via the real
// weapon state machine after auto-facing the target.
// ------------------------------------------------------------------
static void T_FaceTarget(mobj_t *target)
{
    player_t *player = &players[consoleplayer];
    angle_t ang;

    if (player->mo == NULL || target == NULL)
        return;
    ang = R_PointToAngle2(player->mo->x, player->mo->y,
                          target->x, target->y);
    player->mo->angle = ang;
}

// Invalidate queued attack targets pointing to a removed mobj.
// Called from P_RemoveMobj to prevent dangling-pointer SIGSEGV when
// the queued attack later executes.
void T_InvalidateTarget(mobj_t *mo)
{
    int i;
    if (mo == NULL || !T_Active())
        return;
    for (i = 0; i < turnctrl.queue_len; i++)
    {
        if (turnctrl.queue[i].target == mo)
        {
            turnctrl.queue[i].target = NULL;
            printf("[TURN] queued target invalidated (mobj removed)\n");
        }
    }
    // Clear the continuous-weapon lock if its target was removed.
    if (turnctrl.locked_target == mo)
    {
        T_ClearContinuousFire();
        printf("[TURN] locked target invalidated (mobj removed)\n");
    }
    // Clear the pending aim-turn target if it was removed: the shot
    // is skipped (T_FireAimShot refunds) instead of firing at a
    // dangling pointer.
    if (turnctrl.aim_target == mo)
    {
        turnctrl.aim_target = NULL;
        printf("[TURN] aim target invalidated (mobj removed)\n");
    }
}

void T_DoAttack(void)
{
    player_t *player = &players[consoleplayer];
    mobj_t *target;

    if (!T_Active() || player->mo == NULL)
        return;
    if (!T_ActorAlive())
        return;
    if (T_InPulse() || turnctrl.executing)
        return;

    if (turnctrl.state == TS_TARGETING)
    {
        // Preview -> confirm. No TP spent yet — but never enter CONFIRM
        // for an attack that cannot fire: reject here with a clear
        // message so the player is not trapped confirming the
        // unaffordable.
        T_ValidateSelection();
        if (turnctrl.selected_target < 0)
            return;
        target = T_TargetMobj(turnctrl.selected_target);
        if (target != NULL && !T_KitCanFire(player->readyweapon))
        {
            player->message = T_KitDenyReason(player->readyweapon);
            printf("[TURN] attack refused: %s %s\n",
                   T_KitForWeapon(player->readyweapon)->name,
                   T_KitDenyReason(player->readyweapon));
            return;
        }
        if (!T_CanAfford(TA_ATTACK))
        {
            T_RefuseTP(TA_ATTACK);
            return;
        }
        if (!T_HasAmmoForKit(player->readyweapon))
        {
            T_RefuseMana(player->readyweapon);
            return;
        }
        turnctrl.state = TS_CONFIRM;
        player->message = "Confirm attack: F fire, ESC cancel.";
        T_DumpState("confirm");
        return;
    }

    if (turnctrl.state != TS_CONFIRM)
        return;

    T_ValidateSelection();
    target = T_TargetMobj(turnctrl.selected_target);
    if (target == NULL)
    {
        player->message = "Target lost.";
        turnctrl.state = TS_PLANNING;
        return;
    }
    if (!T_KitCanFire(player->readyweapon))
    {
        player->message = T_KitDenyReason(player->readyweapon);
        printf("[TURN] attack refused: %s %s\n",
               T_KitForWeapon(player->readyweapon)->name,
               T_KitDenyReason(player->readyweapon));
        return;
    }
    if (!T_CanAfford(TA_ATTACK))
    {
        T_RefuseTP(TA_ATTACK);
        return;
    }
    if (!T_HasAmmoForKit(player->readyweapon))
    {
        T_RefuseMana(player->readyweapon);
        return;
    }

    // Commit: snapshot the target actor and enqueue. TP is reserved
    // now; at drain time the attack auto-faces and resolves with the
    // turn-based combat math. The selection is consumed: back to
    // planning so more actions can be queued.
    if (!T_Enqueue(TA_ATTACK, T_CostFor(TA_ATTACK), 0, target))
    {
        // Refused (e.g. target already dead): no lock, stay in planning.
        turnctrl.selected_target = -1;
        turnctrl.state = TS_PLANNING;
        return;
    }
    // Continuous weapons lock onto the target: arm the continuous
    // fire tick. Movement does not break it.
    T_SetupContinuousFire(target);
    turnctrl.selected_target = -1;
    turnctrl.state = TS_PLANNING;
}

// Executor: resolve a queued attack against its snapshotted target.
// The target is validated live: an earlier queued action may have
// killed it (or the weapon may have gone on cooldown), in which case
// the attack skips gracefully with a message and a TP refund.
// A successful shot begins an attack_tics pulse and returns true, so
// the drain pauses until the fire animation has played out before
// the next queued entry executes.
// Fire the shot: the T_ExecAttack fire path (hit/miss resolution,
// kill handling, attack-interval pulse). Called directly by
// T_ExecAttack (untargeted / continuous-fire tick) and by
// T_FireAimShot once the aim-turn aligns (2026-11-07). Assumes the
// target and ammo were already validated by the caller.
static boolean T_FireAttackShot(mobj_t *target, int cost,
                                boolean from_tick)
{
    player_t *player = &players[consoleplayer];
    boolean untargeted = (target == NULL);

    // Natural simulation: Doom's hitscan/projectile determines hit/miss.
    // The Diablo damage callback (installed in T_KitResetCadence) computes
    // AD/AP damage on hit.
    // For hitscan weapons, set the weapon (synchronous; cleared after).
    // Projectiles store it on the mobj (see P_SpawnPlayerMissile).
    {
        weapontype_t w = player->readyweapon;
        boolean is_hitscan = (w == wp_fist || w == wp_pistol || w == wp_shotgun ||
                              w == wp_chaingun || w == wp_chainsaw ||
                              w == wp_supershotgun);
        if (is_hitscan)
            d_diablo_hitscan_weapon = w;
    }
    // Reset hit tracking before Diablo fire; the damage callback sets it.
    // The kill flag gets the same reset: it must describe THIS shot
    // only, or it latches after the session's first kill and every
    // later shot -- queued or continuous-fire tick -- takes the
    // 70-tic kill-beat pulse (2026-10-22).
    t_last_hit_mobj = NULL;
    t_last_damage = 0;
    t_last_crit = 0;
    T_ClearLastKill();
    // Diablo fire: gates, spends ammo, fires synchronously, and plays
    // the weapon animation (P_FireDiabloWeapon, 2026-11-06). A false
    // return means the gate failed after validation (should not
    // happen); refund the points like the other skip paths.
    if (!P_FireDiabloWeapon(player))
    {
        turnctrl.tp += cost;
        T_DumpState("exec-attack-skip");
        return false;
    }
    d_diablo_hitscan_weapon = -1;

    // Enemy health bars: a targeted attack records its target in the
    // most-recently-attacked window even when the shot misses — the
    // player shot AT it, so its bar shows (at full HP). A hit is
    // already recorded by the damage callback (synchronously for
    // hitscan, on impact for projectiles); recording here covers the
    // miss, and the projectile case, which has no miss resolution at
    // fire time. Barrels stay excluded: T_RecordHealthBar drops
    // MT_BARREL. Untargeted attacks have no target to record.
    if (!untargeted)
        T_RecordHealthBar(target);

    // For hitscan, the callback ran synchronously; t_last_damage > 0 means hit.
    // For projectiles, the hit happens later (callback fires on impact).
    {
        const t_kitdef_t *kit = T_KitForWeapon(player->readyweapon);
        boolean is_hitscan = (player->readyweapon == wp_fist ||
                              player->readyweapon == wp_pistol ||
                              player->readyweapon == wp_shotgun ||
                              player->readyweapon == wp_chaingun ||
                              player->readyweapon == wp_chainsaw ||
                              player->readyweapon == wp_supershotgun);
        if (is_hitscan)
        {
            if (t_last_damage <= 0)
            {
                player->message = "MISS!";
                printf("[TURN] attack resolved: MISS (natural)\n");
                // World-space floating MISS (old target-marker system).
                {
                    // Use the attack's target (not t_last_hit_mobj, which is
                    // NULL on a clean miss).
                    if (target != NULL)
                    {
                        t_last_miss_mobj = target;
                        t_last_miss_tics = 25;
                    }
                }
            }
            else
            {
                printf("[TURN] attack resolved: hits=1 dmg=%d crit=%d (natural)\n",
                       t_last_damage, t_last_crit);
                if (t_last_crit)
                    player->message = "CRITICAL HIT!";
                else
                    player->message = "HIT!";
                // (The floating damage number is spawned by the
                // damage callback itself, so it shows in both modes.)
                // Untargeted attacks: use the mobj actually hit (tracked by
                // the damage callback). If it died, resolve the kill for
                // loot. Walls have no mobj, so no kill resolution.
                // Barrels (and other non-monster shootables) explode but
                // don't count as kills — skip T_ResolveKill to avoid
                // use-after-free on the removed mobj.
                if (untargeted)
                {
                    mobj_t *hit = t_last_hit_mobj;
                    if (hit && hit->type != MT_BARREL && hit->health <= 0)
                    {
                        T_ResolveKill(player, hit, t_last_damage, kit->name);
                    }
                    t_last_hit_mobj = NULL;
                }
                else if (target->type != MT_BARREL && target->health <= 0)
                {
                    T_ResolveKill(player, target, t_last_damage, kit->name);
                }
            }
        }
        else
        {
            // Projectile: in flight. Damage/kill handled on impact via callback.
            player->message = "FIRED!";
            printf("[TURN] projectile fired (natural simulation)\n");
        }
    }

    // The world changed; rebuild targets for the HUD.
    T_RefreshTargets();
    // Kill moment: a death beat freezes living monsters for ~2s (their AI
    // stays down) while the corpse's death animation plays out under the
    // kill banner — screenshot-able. The drain resumes at T_EndPulse.
    if (T_LastKill())
    {
        player->damagecount = 10; // kill flash; decays during the beat
        T_BeginPulse(70, true, false);
        T_DumpState("exec-attack-kill");
        return true;
    }
    // Attack speed delay: each shot occupies T_AttackInterval tics --
    // the same firing-rate system the continuous-fire tick uses, so
    // queued and continuous attacks pace identically (attack speed
    // modifiers included). The pulse was begun, so the drain MUST
    // pause until it plays out: return true. (Returning false here
    // made T_ExecuteNext fire every queued attack in the same tic;
    // the pulses just stacked into one long pause afterwards --
    // commands looked like they all resolved at once instead of one
    // at a time.) Tick-fired shots skip the pulse entirely (below):
    // for them the interval is just the countdown to the next shot.
    if (!from_tick)
    {
        int interval = T_AttackInterval(player, player->readyweapon);
        if (interval > 0)
        {
            T_BeginPulse(interval, true, false);
            T_DumpState("exec-attack");
            return true;
        }
    }
    // Tick-fired shots (continuous autofire) begin NO pulse: the
    // stream is the animation carrying on after the command has
    // executed, and each shot adding its interval back is what kept
    // the progress phase alive until the target died -- one attack
    // command 'executing' for ~10s while the player stood under
    // fire (2026-10-22). Execution duration belongs to
    // commands, not to the stream.
    T_DumpState("exec-attack");
    return false;
}

static boolean T_ExecAttack(mobj_t *target, int cost,
                            boolean from_tick)
{
    player_t *player = &players[consoleplayer];
    boolean untargeted = (target == NULL);

    if (!untargeted)
    {
        if (target->health <= 0 || !(target->flags & MF_SHOOTABLE))
        {
            players[consoleplayer].message = "Target down - attack skipped.";
            printf("[TURN] queued attack skipped: target invalid (+%d TP)\n",
                   cost);
            turnctrl.tp += cost;
            T_DumpState("exec-attack-skip");
            return false;
        }
    }
    // Untargeted attacks (mini-combat, no target) skip validation and fire
    // in the facing direction. Used for shootable walls/secrets.
    if (!T_KitCanFire(player->readyweapon))
    {
        players[consoleplayer].message = T_KitDenyReason(player->readyweapon);
        printf("[TURN] queued attack skipped: %s (+%d TP)\n",
               T_KitDenyReason(player->readyweapon), cost);
        turnctrl.tp += cost;
        T_DumpState("exec-attack-skip");
        return false;
    }

    // Ammo is spent on firing: applied at execution, not at queue
    // time. An earlier queued action may have moved the magazine
    // since validation; skip gracefully with a TP refund like the
    // other skip paths. Affordability is THE gate's test
    // (T_HasAmmoForKit) -- direction-aware, so inverted magazines
    // (plasma) skip at capacity, not at empty. The spend itself
    // (T_KitSpendAmmo) and the kit setup (T_KitOnFire: charge
    // consumption, cooldown) happen inside P_FireDiabloWeapon, the
    // single choke point — not here, or the ammo/cooldown would be
    // spent twice. (2026-11-06)
    {
        const t_kitdef_t *kit = T_KitForWeapon(player->readyweapon);
        if (kit->ammo_cost > 0)
        {
            if (!T_HasAmmoForKit(player->readyweapon))
            {
                players[consoleplayer].message = kit->ammo_inverted
                    ? "Ammo full - skipped."
                    : "Not enough ammo - skipped.";
                printf("[TURN] queued attack skipped: ammo %d/%d (%s) (+%d TP)\n",
                       T_KitAmmo(player->readyweapon),
                       T_KitMaxAmmo(player->readyweapon),
                       kit->ammo_inverted ? "full" : "empty", cost);
                turnctrl.tp += cost;
                T_DumpState("exec-attack-skip");
                return false;
            }
        }
    }

    // Aim turning (2026-11-07): a queued attack turns the facing
    // toward the target at the AS-dependent rate instead of snapping,
    // and fires only when aligned. Untargeted attacks and the
    // continuous-fire tick fire in the current facing (no turn).
    if (!untargeted && !from_tick)
    {
        angle_t want = R_PointToAngle2(player->mo->x, player->mo->y,
                                       target->x, target->y);
        angle_t rate = T_AimTurnRate(player);
        angle_t diff = want - player->mo->angle;
        int32_t sdiff = (int32_t)diff;
        angle_t adiff = sdiff < 0 ? (angle_t)(-sdiff) : (angle_t)sdiff;
        int turn_tics = adiff / rate + 1;
        if (turn_tics < 1)
            turn_tics = 1;
        turnctrl.aim_target = target;
        turnctrl.aim_rate = rate;
        turnctrl.aim_pending = true;
        turnctrl.aim_cost = cost;
        turnctrl.aim_tics = turn_tics + 5; // failsafe margin
        // Turn pulse: lasts until the facing aligns (T_PulseOneTic
        // fires the shot and ends it early) or the failsafe cap.
        T_BeginPulse(turnctrl.aim_tics, true, false);
        T_DumpState("exec-attack-aim");
        return true;
    }

    // Untargeted or continuous-fire tick: face instantly (the lock
    // already faces the target) and fire now.
    if (!untargeted)
        T_FaceTarget(target);
    return T_FireAttackShot(target, cost, from_tick);
}

// Fire the pending aim-turn shot (2026-11-07): called by
// T_PulseOneTic when the facing aligns with the aim target.
// Re-validates the target; refunds TP and returns false if it died
// or was removed during the turn.
boolean T_FireAimShot(void)
{
    mobj_t *target = turnctrl.aim_target;
    int cost = turnctrl.aim_cost;
    turnctrl.aim_target = NULL;
    turnctrl.aim_pending = false;
    turnctrl.aim_tics = 0;
    if (target == NULL || target->health <= 0
        || !(target->flags & MF_SHOOTABLE))
    {
        players[consoleplayer].message = "Target down - attack skipped.";
        printf("[TURN] aim attack skipped: target invalid (+%d TP)\n", cost);
        turnctrl.tp += cost;
        T_DumpState("exec-attack-aim-skip");
        return false;
    }
    return T_FireAttackShot(target, cost, false);
}

// ------------------------------------------------------------------
// Fixed arena (test harness): deterministic encounter for gates.
// Spawns a fixed set of monsters at fixed offsets from the player.
// Same monsters and positions every run; combat rolls use t_combat's
// fixed-seed RNG.
// ------------------------------------------------------------------
void T_SpawnArena(void)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo;
    fixed_t px, py;
    int i;

    if (!T_Active() || player->mo == NULL)
        return;

    px = player->mo->x;
    py = player->mo->y;

    // 2 zombiemen + 2 imps at fixed offsets (map units).
    {
        struct { mobjtype_t type; int dx, dy; } spawns[] = {
            { MT_POSSESSED,  256,  128 },
            { MT_POSSESSED,  256, -128 },
            { MT_TROOP,      288,  128 },
            { MT_TROOP,      288, -128 },
        };
        for (i = 0; i < 4; i++)
        {
            mo = P_SpawnMobj(px + spawns[i].dx * FRACUNIT,
                             py + spawns[i].dy * FRACUNIT,
                             ONFLOORZ, spawns[i].type);
            if (mo)
            {
                // Face the player; leave AI to the enemy phase.
                mo->angle = R_PointToAngle2(mo->x, mo->y, px, py);
            }
        }
    }

    players[consoleplayer].message = "Arena: 4 hostiles. Turn mode live.";
    T_DumpState("arena");
}

// Test: remove every monster (simulates killing them all).
static void T_TestKillAll(void)
{
    thinker_t *th, *next;

    for (th = thinkercap.next; th != &thinkercap; th = next)
    {
        mobj_t *mo;
        next = th->next;
        if (th->function.acp1 != (actionf_p1)P_MobjThinker)
            continue;
        mo = (mobj_t *)th;
        if (mo->player != NULL)
            continue;
        if (!(mo->flags & MF_COUNTKILL))
            continue;
        P_RemoveMobj(mo);
    }
    printf("[TURN] test: all monsters removed\n");
}

// Test: stealth arena. Clears every monster, then spawns a single imp
// 256 units north of the player FACING AWAY (north). The player stands
// directly behind it: with the acquire==trigger rule, explore detection
// must never fire no matter how many ticks pass.
static void T_TestSneakArena(void)
{
    player_t *player = &players[consoleplayer];
    mobj_t *mo;

    if (!T_Active() || player->mo == NULL)
        return;

    T_TestKillAll();

    mo = P_SpawnMobj(player->mo->x, player->mo->y + 256 * FRACUNIT,
                     ONFLOORZ, MT_TROOP);
    if (mo != NULL)
        mo->angle = ANG90; // facing north, back to the player
    players[consoleplayer].message = "Sneak arena: 1 imp, facing away.";
    printf("[TURN] sneak arena spawned\n");
    T_DumpState("sneak-arena");
}

// ------------------------------------------------------------------
// Action replay (test harness): text scripts drive the controller with
// no mouse events. One token per line:
//
//   MOVE_N | MOVE_E | MOVE_S | MOVE_W | USE | END | DUMP | QUIT
//   UNDO | CLEAR
//   ASSERT_TP n                      (gate check; print PASS/FAIL)
//   ASSERT_QUEUE n | ASSERT_QTP n    (queue length / reserved TP)
//   ASSERT_SEL n | ASSERT_TGT n      (selection / target count checks)
//   ASSERT_CRIT n                   (last attack crit: 1/0)
//   SAVE n | LOAD n                  (slots 0-7; synchronous)
//   TGTNAME                       (test: print selected target's name)
//   TURN_L | TURN_R                (test: arrow-key view turn, 45 deg)
//   GIVEWEAPON n                    (test: grant kit weapon n)
//   GIVEITEM t i                    (test: grant Diablo item, equip it)
//   SELECT_NEXT | SELECT_PREV | SELECT_NUM n | ATTACK | CANCEL
//   ARENA_SNEAK                     (test: 1 imp facing away from player)
//   KILLALL                         (test: remove every monster)
//   ACQUIRE                         (test: force a stale player acquisition)
//   FORCE_EXPLORE                   (test: leave combat, clearing targets)
//   TICK_EXPLORE n                   (test: run n explore ticks synchronously)
//   ASSERT_EXPLORE | ASSERT_COMBAT   (test: still exploring / in combat)
//
// Queue model: MOVE/USE/ATTACK enqueue; END drains the queue FIFO
// then runs the enemy phase. Pulses run synchronously so scripts are
// fast and deterministic.
// ------------------------------------------------------------------
static void T_ScriptAssertTP(int want)
{
    if (turnctrl.tp == want)
        printf("[TURN] ASSERT_TP %d: PASS\n", want);
    else
        printf("[TURN] ASSERT_TP %d: FAIL (have %d)\n", want, turnctrl.tp);
}

void T_RunScript(const char *path)
{
    FILE *f;
    char line[64];

    if (!T_Active() || path == NULL)
        return;

    f = fopen(path, "r");
    if (!f)
    {
        printf("[TURN] script not found: %s\n", path);
        return;
    }

    printf("[TURN] running script %s\n", path);
    turnctrl.sync = true;

    while (fgets(line, sizeof(line), f))
    {
        int n, m;
        unsigned int u;
        // Skip comment lines.
        if (line[0] == '#')
            continue;
        // strip trailing newline
        line[strcspn(line, "\r\n")] = 0;

        if (!strcmp(line, "MOVE_N"))      T_DoMove(0);
        else if (!strcmp(line, "MOVE_E")) T_DoMove(1);
        else if (!strcmp(line, "MOVE_S")) T_DoMove(2);
        else if (!strcmp(line, "MOVE_W")) T_DoMove(3);
        else if (!strcmp(line, "USE"))    T_DoUse();
        else if (!strcmp(line, "END"))    T_DoEndTurn();
        else if (!strcmp(line, "UNDO"))   T_DoUndoQueue();
        else if (!strcmp(line, "CLEAR"))   T_DoClearQueue();
        else if (sscanf(line, "ASSERT_QUEUE %d", &n) == 1)
        {
            if (turnctrl.queue_len == n)
                printf("[TURN] ASSERT_QUEUE %d: PASS\n", n);
            else
                printf("[TURN] ASSERT_QUEUE %d: FAIL (have %d)\n",
                       n, turnctrl.queue_len);
        }
        else if (sscanf(line, "ASSERT_QTP %d", &n) == 1)
        {
            if (turnctrl.queue_tp == n)
                printf("[TURN] ASSERT_QTP %d: PASS\n", n);
            else
                printf("[TURN] ASSERT_QTP %d: FAIL (have %d)\n",
                       n, turnctrl.queue_tp);
        }
        else if (sscanf(line, "NAME %31s", t_profile.name) == 1)
        {
            printf("[TURN] name set to '%s'\n", t_profile.name);
            T_DumpState("name");
        }
        else if (!strncmp(line, "ADDSTAT ", 8))
        {
            char statname[32];
            if (sscanf(line + 8, "%31s", statname) == 1)
                T_AddStatPoint(statname);
        }
        else if (!strcmp(line, "PROFILE"))
        {
            printf("[TURN] PROFILE: name='%s' L%d XP=%d SP=%d kills=%d dmg=%d\n",
                   t_profile.name, t_profile.level, t_profile.xp,
                   t_profile.stat_points, t_profile.lifetime_kills,
                   t_profile.lifetime_damage);
        }
        else if (!strcmp(line, "DUMP"))   T_DumpState("script");
        else if (!strcmp(line, "CADENCE"))
        {
            // Test: print per-weapon cadence state (cooldown / ammo /
            // charges / shots fired).
            int w;
            static const char *wnames[] = {
                "FIST", "PISTOL", "SHOTGUN", "CHAINGUN", "ROCKET",
                "PLASMA", "BFG", "SAW", "SSG"
            };
            for (w = 0; w < NUMWEAPONS; w++)
                printf("[TURN] CADENCE %-7s cd=%d ammo=%d chg=%d shots=%d\n",
                       wnames[w], T_KitCooldown(w), T_KitAmmo(w),
                       T_KitCharges(w), T_KitShots(w));
        }
        else if (sscanf(line, "ASSERT_TP %d", &n) == 1) T_ScriptAssertTP(n);
        else if (sscanf(line, "SAVE %d", &n) == 1 && n >= 0 && n < 8)
        {
            char desc[32];
            M_snprintf(desc, sizeof(desc), "tb gate");
            G_DoSaveGameSlot(n, desc);
            printf("[TURN] saved slot %d\n", n);
        }
        else if (sscanf(line, "GIVEWEAPON %d", &n) == 1
                 && n >= wp_pistol && n <= wp_bfg)
        {
            players[consoleplayer].weaponowned[n] = true;
            printf("[TURN] gave weapon %d (test)\n", n);
        }
        else if (sscanf(line, "SPAWNPICKUP %d", &n) == 1)
        {
            // Test helper: spawn a real ammo pickup at the player's feet.
            // n: 0=clip, 1=clipbox, 2=shells, 3=cell, 4=backpack.
            mobjtype_t types[5] = { MT_CLIP, MT_MISC17, MT_MISC22, MT_MISC20,
                                     MT_MISC24 };
            mobj_t *mo = players[consoleplayer].mo;
            if (n >= 0 && n < 5 && mo)
            {
                // 32 units ahead of the player: stepping forward (MOVE_N)
                // touches it through the normal P_TryMove path.
                fixed_t nx = mo->x + FixedMul(32*FRACUNIT,
                    finecosine[mo->angle >> ANGLETOFINESHIFT]);
                fixed_t ny = mo->y + FixedMul(32*FRACUNIT,
                    finesine[mo->angle >> ANGLETOFINESHIFT]);
                P_SpawnMobj(nx, ny, ONFLOORZ, types[n]);
            }
        }
        else if (sscanf(line, "SETMANA %d", &n) == 1)
        {
            player_t *pl = &players[consoleplayer];
            pl->ammo[am_clip] = n;
            if (pl->ammo[am_clip] > pl->maxammo[am_clip])
                pl->ammo[am_clip] = pl->maxammo[am_clip];
            if (pl->ammo[am_clip] < 0)
                pl->ammo[am_clip] = 0;
            printf("[TURN] set ammo %d (test)\n", pl->ammo[am_clip]);
        }
        else if (sscanf(line, "ASSERT_MAXMANA %d", &n) == 1)
        {
            int have = players[consoleplayer].maxammo[am_clip];
            printf("[TURN] ASSERT_MAXMANA %d: %s (have %d)\n",
                   n, have == n ? "PASS" : "FAIL", have);
        }
        else if (sscanf(line, "ASSERT_MANA %d", &n) == 1)
        {
            int have = players[consoleplayer].ammo[am_clip];
            if (have == n)
                printf("[TURN] ASSERT_MANA %d: PASS\n", n);
            else
                printf("[TURN] ASSERT_MANA %d: FAIL (have %d)\n", n, have);
        }
        else if (sscanf(line, "QUAFF %d", &n) == 1)
        {
            // Test: use the backpack item at index n through the real
            // consumable path (D_UseConsumable).
            D_UseBackpackItem((struct player_s *)&players[consoleplayer], n);
            printf("[TURN] quaffed backpack slot %d (test)\n", n);
        }
        else if (sscanf(line, "GIVEITEM %d %d", &n, &m) == 2)
        {
            // Test: grant a Diablo item (tier idx) and equip it via
            // the real backpack/equip path.
            player_t *pl = &players[consoleplayer];
            if (n >= TIER_NORMAL && n <= TIER_UNIQUE
                && D_ValidItem(n, m)
                && D_BackpackAdd((struct player_s *)pl, n, m))
            {
                D_EquipRecent((struct player_s *)pl);
                printf("[TURN] gave item tier=%d idx=%d (test)\n", n, m);
            }
            else
                printf("[TURN] GIVEITEM failed: tier=%d idx=%d\n", n, m);
        }
        else if (sscanf(line, "LOAD %d", &n) == 1 && n >= 0 && n < 8)
        {
            char *sn = P_SaveGameFile(n);
            M_StringCopy(savename, sn, sizeof(savename));
            free(sn);
            G_DoLoadGame();
            T_ScriptLoadFixup();
            printf("[TURN] loaded slot %d\n", n);
        }
        else if (!strcmp(line, "SELECT_NEXT")) T_DoSelectNext();
        else if (!strcmp(line, "SELECT_PREV")) T_DoSelectPrev();
        else if (sscanf(line, "SELECT_NUM %d", &n) == 1) T_DoSelectNum(n);
        else if (!strcmp(line, "ATTACK"))  T_DoAttack();
        else if (!strcmp(line, "CANCEL"))  T_DoCancel();
        else if (!strcmp(line, "TURN_L"))   T_DoTurn(-1);
        else if (!strcmp(line, "TURN_R"))   T_DoTurn(1);
        else if (!strcmp(line, "TGTNAME"))
        {
            // Test: print the display name + HP of the current selection.
            mobj_t *tgmo = T_SelectedMobj();
            printf("[TURN] TGTNAME sel=%d name=%s hp=%d\n",
                   turnctrl.selected_target, T_TargetName(tgmo),
                   tgmo ? tgmo->health : -999);
        }
        else if (sscanf(line, "ASSERT_SEL %d", &n) == 1)
        {
            if (turnctrl.selected_target == n - 1)
                printf("[TURN] ASSERT_SEL %d: PASS\n", n);
            else
                printf("[TURN] ASSERT_SEL %d: FAIL (have %d)\n",
                       n, turnctrl.selected_target + 1);
        }
        else if (sscanf(line, "ASSERT_TGT %d", &n) == 1)
        {
            T_RefreshTargets();
            if (T_NumTargets() == n)
                printf("[TURN] ASSERT_TGT %d: PASS\n", n);
            else
                printf("[TURN] ASSERT_TGT %d: FAIL (have %d)\n",
                       n, T_NumTargets());
        }
        else if (sscanf(line, "ASSERT_THP_LT %d %d", &n, &m) == 2)
        {
            mobj_t *mo;
            int hp;
            T_RefreshTargets();
            mo = (n >= 1) ? T_TargetMobj(n - 1) : NULL;
            hp = mo ? mo->health : -999;
            if (mo && hp < m)
                printf("[TURN] ASSERT_THP_LT %d %d: PASS (hp=%d)\n",
                       n, m, hp);
            else
                printf("[TURN] ASSERT_THP_LT %d %d: FAIL (hp=%d)\n",
                       n, m, hp);
        }
        else if (sscanf(line, "SETSEED %u", &u) == 1)
        {
            T_SetCombatSeed(u);
            printf("[TURN] SETSEED %u: seed=%u\n", u, T_GetCombatSeed());
        }
        else if (sscanf(line, "PREVIEW %d", &n) == 1)
        {
            // Print the previewed hit% and damage range for target n.
            // The resolver uses the same functions, so these are the
            // resolved values.
            mobj_t *mo = (n >= 1) ? T_TargetMobj(n - 1) : NULL;
            if (mo)
            {
                t_combatstats_t st;
                int dmin, dmax;
                player_t *pl = &players[consoleplayer];
                T_DeriveStats(pl, &st);
                T_DamageRange(pl, mo, &st, &dmin, &dmax);
                printf("[TURN] PREVIEW %d: HIT=%d DMG=%d-%d TP=%d\n",
                       n, T_HitChance(pl, mo, &st), dmin, dmax,
                       T_CostFor(TA_ATTACK));
            }
            else
                printf("[TURN] PREVIEW %d: FAIL (no target)\n", n);
        }
        else if (sscanf(line, "ASSERT_LASTHIT %d", &n) == 1)
        {
            // Verify the last attack outcome: 1 hit, 0 miss.
            if (t_last_hit == n)
                printf("[TURN] ASSERT_LASTHIT %d: PASS (dmg=%d crit=%d)\n",
                       n, t_last_damage, t_last_crit);
            else
                printf("[TURN] ASSERT_LASTHIT %d: FAIL (have %d)\n",
                       n, t_last_hit);
        }
        else if (strncmp(line, "STATS", 5) == 0)
        {
            // Print derived combat stats for verification.
            t_combatstats_t st;
            player_t *pl = &players[consoleplayer];
            T_DeriveStats(pl, &st);
            printf("[TURN] STATS: AD=%d-%d AP=%d ATKTP=%d CRIT=%d%%x%d "
                   "ARMOR=%d MR=%d ACC=%d HASTE=%d%%\n",
                   st.ad_min, st.ad_max, st.ap, st.attack_tp,
                   st.crit_chance, st.crit_mult,
                   st.armor, st.mr, st.accuracy, st.haste);
        }
        else if (sscanf(line, "ASSERT_CRIT %d", &n) == 1)
        {
            // Verify the last attack's crit: 1 crit, 0 not.
            if (t_last_crit == n)
                printf("[TURN] ASSERT_CRIT %d: PASS (dmg=%d)\n",
                       n, t_last_damage);
            else
                printf("[TURN] ASSERT_CRIT %d: FAIL (have %d)\n",
                       n, t_last_crit);
        }
        else if (sscanf(line, "ASSERT_LASTDMG %d %d", &n, &m) == 2)
        {
            // Verify the last damage was within [n, m].
            if (t_last_damage >= n && t_last_damage <= m)
                printf("[TURN] ASSERT_LASTDMG %d %d: PASS (dmg=%d)\n",
                       n, m, t_last_damage);
            else
                printf("[TURN] ASSERT_LASTDMG %d %d: FAIL (dmg=%d)\n",
                       n, m, t_last_damage);
        }
        else if (sscanf(line, "ASSERT_THP_EQ %d %d", &n, &m) == 2)
        {
            mobj_t *mo;
            int hp;
            T_RefreshTargets();
            mo = (n >= 1) ? T_TargetMobj(n - 1) : NULL;
            hp = mo ? mo->health : -999;
            if (mo && hp == m)
                printf("[TURN] ASSERT_THP_EQ %d %d: PASS\n", n, m);
            else
                printf("[TURN] ASSERT_THP_EQ %d %d: FAIL (hp=%d)\n",
                       n, m, hp);
        }
        else if (!strcmp(line, "ARENA_SNEAK")) T_TestSneakArena();
        else if (!strcmp(line, "KILLALL")) T_TestKillAll();
        else if (!strcmp(line, "FORCE_EXPLORE"))
        {
            // Test: leave combat directly (exercises the stand-down
            // clearing: every monster forgets the player).
            T_EnterExplore();
            printf("[TURN] FORCE_EXPLORE done\n");
        }
        else if (!strcmp(line, "ACQUIRE"))
        {
            // Test: force the first living monster to hold the player
            // as its target (a stale acquisition from an old fight).
            thinker_t *th;
            boolean done = false;
            for (th = thinkercap.next; th != &thinkercap && !done;
                 th = th->next)
            {
                mobj_t *mo;
                if (th->function.acp1 != (actionf_p1)P_MobjThinker)
                    continue;
                mo = (mobj_t *)th;
                if (mo->player != NULL || mo->health <= 0)
                    continue;
                if (!(mo->flags & MF_COUNTKILL))
                    continue;
                mo->target = players[consoleplayer].mo;
                mo->threshold = 0;
                printf("[TURN] ACQUIRE: forced acquisition\n");
                done = true;
            }
            if (!done)
                printf("[TURN] ACQUIRE: no living monster found\n");
        }
        else if (sscanf(line, "TICK_EXPLORE %d", &n) == 1)
        {
            // Test: run n explore ticks synchronously (world sim +
            // throttled detection). Stops early if combat triggers.
            // Mirrors a real explore tick: T_Ticker runs the cadence
            // loop before the explore tick, so TICK_EXPLORE runs it
            // too — otherwise script time would never replenish
            // ammo, regen charges, or tick cooldowns, and rig
            // measurements of cadence behavior would read stale
            // state (found 2026-11-01 while rig-testing the unified
            // cooldown gate). Same freeze guard as T_Ticker.
            int k;
            for (k = 0; k < n && T_InExplore(); k++)
            {
                T_ExploreTick();
                if (T_InExplore() && turnctrl.state != TS_PLANNING &&
                    turnctrl.state != TS_TARGETING &&
                    turnctrl.state != TS_CONFIRM)
                    T_TickCadence();
            }
            printf("[TURN] TICK_EXPLORE %d: ran %d ticks, %s\n", n, k,
                   T_InExplore() ? "still exploring" : "combat triggered");
        }
        else if (!strcmp(line, "ASSERT_EXPLORE"))
        {
            if (T_InExplore())
                printf("[TURN] ASSERT_EXPLORE: PASS\n");
            else
                printf("[TURN] ASSERT_EXPLORE: FAIL (in combat)\n");
        }
        else if (!strcmp(line, "ASSERT_COMBAT"))
        {
            if (!T_InExplore())
                printf("[TURN] ASSERT_COMBAT: PASS\n");
            else
                printf("[TURN] ASSERT_COMBAT: FAIL (still exploring)\n");
        }
        else if (!strcmp(line, "QUIT"))   { fclose(f); turnctrl.sync = false; printf("[TURN] script done.\n"); fflush(stdout); T_ProfileSave(); exit(0); }
        else if (line[0] == 0 || line[0] == '#') continue;
        else printf("[TURN] unknown script token: %s\n", line);
    }

    fclose(f);
    turnctrl.sync = false;
    printf("[TURN] script done.\n");
    T_DumpState("script-done");
}
