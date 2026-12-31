//
// t_turn.c — Turn-based (XCOM) mode: central turn controller.
//
// Owns the state machine, the bounded simulation pulse, round/enemy
// phases, and the test harnesses. This fork is turn-based by default:
// G_Ticker calls T_Ticker instead of P_Ticker unconditionally.

#include <string.h>
#include "config.h"     // HAVE_LIBPNG (MAPSHOT's overview)
#include <stdio.h>
#include <time.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <poll.h>

#include "hu_stuff.h"
#include "m_controls.h"
#include "t_turn.h"
#include "d_colors.h"
#include "t_combat.h"
#include "d_diablo.h"
#include "d_rlenv.h"
#include "d_waypoint.h"
#include "am_map.h"
#include "doomstat.h"
#include "doomdef.h"
#include "doomkeys.h"
#include "d_player.h"
#include "d_think.h"
#include "d_main.h"
#include "m_argv.h"
#include "p_tick.h"
#include "i_swap.h"
#include "g_game.h"
#include "d_replay.h"
#include "d_progress.h"
#include "d_diablo_ui.h"
#include "p_inter.h"
#include "p_saveg.h"
#include "st_stuff.h"
#include "i_system.h"
#include "i_sound.h"
#include "p_local.h"
#include "r_main.h"
#include "m_misc.h"
#include "s_sound.h"
#include "m_random.h"
#include "r_state.h"
#include "v_video.h"
#include "i_video.h"
#include "w_wad.h"
#include "deh_str.h"
#include "z_zone.h"

// Declared here once (their definitions' headers aren't included).
void AM_Start(void);   // am_map.c
// boolean D_UIIsOpen(void);   // d_diablo_ui.c    (d_diablo_ui.h and d_progress.h are included, 2026-12-26)
// void D_AutoSaveGame(void);   // d_progress.c
// void D_AutoSaveGameForce(void);

// Kill banner (defined near the kill counters below): forward declarations
// so T_Ticker and T_DrawHUD can use them before the definitions.
static void T_TickKillBanner(void);
static void T_DrawKillBanner(void);
// T_IsCombatant is defined with the target-list API below; the HUD marker
// loop uses it earlier.

// ------------------------------------------------------------------
// Explore-mode detection: combat triggers when an AI enemy acquires
// the player as its target -- not when the player merely sees an
// enemy. Monsters are frozen in explore mode (P_MobjThinker skips
// them), so this pass mirrors what A_Look would do if it ran: sight
// within the monster's front 180-degree arc, or hearing a shot for
// non-deaf monsters. That enables limited stealth: approaching from
// behind or outside line of sight never alerts them, while firing a
// weapon (P_NoiseAlert) wakes everything in earshot.
// ------------------------------------------------------------------

// Short display names for the "X spots you!" / "X is hunting you!"
// messages.
static const char *T_MobjShortName(mobj_t *mo)
{
    if (mo == NULL)
        return "Enemy";
    switch (mo->type)
    {
      case MT_POSSESSED: return "Zombieman";
      case MT_SHOTGUY:   return "Shotgunner";
      case MT_CHAINGUY:  return "Chaingunner";
      case MT_TROOP:     return "Imp";
      case MT_SERGEANT:  return "Demon";
      default:           return "Enemy";
    }
}

// Mirror of A_Look's "seeyou" block for one monster: record the
// acquisition, play the wake-up sound, and park the monster in its see
// state. P_SetMobjState cannot be used here: it would invoke the chase
// action immediately, but the explore world is frozen, so the state
// fields are assigned directly and the action runs on the first
// enemy-phase tick instead.
static void T_SpotPlayer(mobj_t *mo, boolean by_sight)
{
    player_t *player = &players[consoleplayer];
    int sound;

    mo->target = player->mo;
    mo->threshold = 0;

    // Wake-up sound, with vanilla's randomization for zombie grunts.
    sound = mo->info->seesound;
    if (sound == sfx_posit1 || sound == sfx_posit2 || sound == sfx_posit3)
        sound = sfx_posit1 + P_Random() % 3;
    else if (sound == sfx_bgsit1 || sound == sfx_bgsit2)
        sound = sfx_bgsit1 + P_Random() % 2;
    if (sound != sfx_None)
    {
        if (mo->type == MT_SPIDER || mo->type == MT_CYBORG)
            S_StartSound(NULL, sound); // full volume
        else
            S_StartSound(mo, sound);
    }
    printf("[TURN] detect: %s %s the player\n", T_MobjShortName(mo),
           by_sight ? "saw" : "heard");

    mo->state = &states[mo->info->seestate];
    mo->tics = mo->state->tics;
    mo->sprite = mo->state->sprite;
    mo->frame = mo->state->frame;
}

// Driver MAP (2026-11-14): the automap it opens closes by itself after
// T_MAP_SHOW_TICS game tics (T_MapTick, every explore tic). -1: no
// driver-opened map pending (Tab's map stays until toggled).
#define T_MAP_SHOW_TICS 18      // MAP's default: about half a second (35 tics/s)
#define T_MAP_MAX_TICS  350     // MAP <tics> is clamped to 1..this (10 s)
static int t_map_close_tic = -1;

static void T_MapClose(void)
{
    t_map_close_tic = -1;
    if (automapactive)
    {
        viewactive = true;
        AM_Stop();
    }
}

// Forced map glance (-rlenv/-rldrive, 2026-11-14): after every
// rl_fmap_every gameplay commands (WALK, turns, strafes, USE, CONSULT;
// a LOAD resets the count), the next decision point in explore mode
// opens the automap for rl_fmap_tics instead of publishing, runs that
// tic, and publishes the frame with the map on it ("forced_map":true).
// In the engine, not the driver, so no pipe round-trip and no lateness
// under -rldrive. Set by -rlforcemap <every> [tics] or the FORCEMAP
// driver command; 0 turns it off.
static int rl_fmap_every = -1;         // -1: -rlforcemap not parsed yet
static int rl_fmap_tics = 1;
static int rl_fmap_count = 0;
static boolean rl_fmap_frame = false;  // the next published decision shows a forced glance

boolean T_ForcedMapFrame(void)
{
    return rl_fmap_frame;
}

static void T_ForceMapParse(void)
{
    int p;
    if (rl_fmap_every >= 0)
        return;
    rl_fmap_every = 0;
    p = M_CheckParmWithArgs("-rlforcemap", 1);
    if (p > 0)
    {
        rl_fmap_every = atoi(myargv[p + 1]);
        if (p + 2 < myargc && myargv[p + 2][0] != '-')
            rl_fmap_tics = atoi(myargv[p + 2]);
    }
    if (rl_fmap_every < 0)
        rl_fmap_every = 0;
    if (rl_fmap_tics < 1)
        rl_fmap_tics = 1;
}

static void T_ForceMapNoteCommand(const char *cmd)
{
    // static const char *acts[] = { "WALK", "TURNL", "TURNR", "STRAFE_L", "STRAFE_R",
    //                               "PRESS", "USE", "CONSULT", NULL };   (the first five removed 2026-12-03)
    static const char *acts[] = { "PRESS", "USE", "CONSULT", NULL };
    int i;
    if (!strncmp(cmd, "LOAD", 4) && (cmd[4] == '\0' || cmd[4] == ' '))
    {
        rl_fmap_count = 0;
        return;
    }
    for (i = 0; acts[i] != NULL; i++)
    {
        size_t n = strlen(acts[i]);
        if (!strncmp(cmd, acts[i], n) && (cmd[n] == '\0' || cmd[n] == ' '))
        {
            rl_fmap_count++;
            return;
        }
    }
}

// At a decision point: if a forced glance is due, open the map and
// return true (publish at the next tic, with the map rendered).
static boolean T_ForceMapDue(void)
{
    player_t *pl = &players[consoleplayer];
    T_ForceMapParse();
    if (rl_fmap_every <= 0 || rl_fmap_count < rl_fmap_every || gamestate != GS_LEVEL
        || !T_InExplore() || automapactive || pl->mo == NULL || pl->health <= 0)
        return false;
    AM_Start();
    viewactive = false;
    t_map_close_tic = gametic + rl_fmap_tics;
    rl_fmap_count = 0;
    rl_fmap_frame = true;
    return true;
}

static void T_MapTick(void)
{
    if (t_map_close_tic < 0)
        return;
    if (!automapactive)
        t_map_close_tic = -1;        // closed some other way (combat, Tab)
    else if (gametic >= t_map_close_tic)
    {
        T_MapClose();
        printf("[MAP] automap off (timeout)\n");
    }
}

// Explore-mode detection pass. Returns the first monster that acquired
// the player this tick (NULL if none); every detector records the
// acquisition. A monster that already holds the player as its target
// (shot, heard, or saw the player earlier) re-triggers: being acquired
// IS the combat trigger.
static mobj_t *T_ExploreDetect(void)
{
    player_t *player = &players[consoleplayer];
    thinker_t *th;
    mobj_t *spotter = NULL;

    if (!T_Active() || player->mo == NULL || player->mo->health <= 0)
        return NULL;

    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *mo;
        angle_t an;

        if (th->function.acp1 != (actionf_p1)P_MobjThinker)
            continue;
        mo = (mobj_t *)th;
        if (mo == player->mo || mo->player != NULL)
            continue;
        if (!(mo->flags & MF_SHOOTABLE) || mo->health <= 0)
            continue;

        // -rlspawn practice monster: never a combat trigger. If it
        // would acquire the player (its front arc + line of sight, or
        // it already holds the player as target and can see it), it is
        // removed instead; otherwise skipped. Checked before
        // T_IsCombatant, which is false for it.
        if (mo->flags & MF_RLPRACTICE)
        {
            an = R_PointToAngle2(mo->x, mo->y,
                                 player->mo->x, player->mo->y) - mo->angle;
            if ((mo->target == player->mo || an <= ANG90 || an >= ANG270)
                && P_CheckSight(mo, player->mo))
                RL_PracticeAcquired(mo);
            continue;
        }
        if (!T_IsCombatant(mo)) // barrels etc. never trigger combat
            continue;

        // Already acquired (damaged, heard, or saw the player): the
        // acquisition itself is the trigger, but only if there's
        // current line of sight. Prevents entering combat through a
        // closed/half-open door when the monster can't actually see you.
        if (mo->target == player->mo)
        {
            if (!P_CheckSight(mo, player->mo))
                continue;
            if (spotter == NULL)
                spotter = mo;
            continue;
        }

        // Hearing (vanilla A_Look): a shot in this sector wakes
        // non-deaf monsters with no sight check. Hearing ALERTS the
        // monster (it gets the player as target and hunts in explore
        // mode) but does NOT trigger combat -- combat requires
        // acquisition via the LOS path. A heard-only monster that
        // rounds a corner and gains LOS enters combat through the
        // already-acquired branch above.
        if (!(mo->flags & MF_AMBUSH)
            && mo->subsector != NULL
            && mo->subsector->sector->soundtarget == player->mo)
        {
            T_SpotPlayer(mo, false);
            continue;
        }

        // Sight: front 180-degree arc + line of sight, exactly like
        // P_LookForPlayers(actor, false). Behind the monster's back
        // stays hidden.
        an = R_PointToAngle2(mo->x, mo->y,
                             player->mo->x, player->mo->y) - mo->angle;
        if (an > ANG90 && an < ANG270)
            continue;
        if (!P_CheckSight(mo, player->mo))
            continue;

        T_SpotPlayer(mo, true);
        if (spotter == NULL)
            spotter = mo;
    }
    return spotter;
}

// Passive-damage auto-trigger (2026-10-29): a health drop in
// explore mode enters mini-combat planning with no attack queued, no
// autosave, and no spotter message — the FREEZE-ESCAPE gear, without
// sending ATTACK. Damage-first: the check runs immediately after
// P_Ticker(), before any GOTO/WALK/COLLECT tick, so the world freezes
// at the damage position. No exclusions for now. The check lives only
// in T_ExploreTick, which T_Ticker calls only in explore mode, so it
// cannot fire during planning or the progress phase (already in
// combat then). Entering planning freezes GOTO/WALK by itself —
// T_Ticker stops calling their ticks in planning — so no explicit
// cancel is needed, and a paused GOTO/WALK resumes on return to
// explore unless the agent issues a new movement command.
static void T_EnterPassiveCombat(void);
static int passive_last_hp = -1;

// One explore-mode tick: run the world, then run throttled detection.
// Shared by T_Ticker and the test harness.
void T_ExploreTick(void)
{
    static int explore_sight_tic = 0;
    mobj_t *spotter;
    player_t *pl = &players[consoleplayer];
    int hp;

    P_Ticker();
    // Passive-damage trigger, damage-first (see above). A drop to
    // zero or below is a death, not a planning entry — let the
    // normal death path handle it.
    hp = pl->health;
    if (passive_last_hp < 0)
    {
        passive_last_hp = hp;
    }
    else if (hp < passive_last_hp && hp > 0 && !eval_mode && t_turnbased)
    {
        // --eval: no turn-based combat at all (2026-11-17), so
        // damage is just damage (the else branch re-baselines).
        printf("[PASSIVE] damage: HP %d -> %d, entering planning\n",
               passive_last_hp, hp);
        passive_last_hp = hp;
        T_EnterPassiveCombat();
        return;
    }
    else
    {
        passive_last_hp = hp;
    }
    // GOTO path stepping (explore mode only; cancelled on combat entry).
    T_GotoTick();
    // WALK persistent movement (explore mode only; stops on enemy/loot/blocked).
    T_WalkTick();
    // COLLECT autonomous walk to loot (explore mode only; cancelled
    // on combat entry; blocks FIFO input while active).
    T_CollectTick();
    RL_SpawnTick();              // -rlenv -rlspawn: CONSULT practice monsters
    RL_MoveTick();               // -rlenv -rlfast: count the fast tics
    T_MapTick();                 // driver MAP: close the map after 0.5 s
    if (++explore_sight_tic >= 7)
    {
        explore_sight_tic = 0;
        T_RefreshTargets();      // HUD markers: what the PLAYER sees
        spotter = T_ExploreDetect(); // what SEES the player
        if (spotter != NULL)
            T_EnterCombat(spotter);
    }
}

turnctrl_t turnctrl;
// Turn-based combat (2026-11-18: off by default, -turnbased turns it
// on): off, the game stays in explore mode and monsters fight in real
// time; the weapon kits (AD/AP, AS, CD, magazines) work in both.
boolean t_turnbased = false;

// Enemy health bars (2026-11-11): a window of the most recently
// attacked monsters. t_combat_end_tic is the gametic when combat
// last ended (set in T_EnterExplore); bars hide once more than
// T_HEALTHBAR_FADE_TICS have passed in explore mode. Initialised
// far in the past so no bars show before the first fight.
#define T_MAXHEALTHBAR 32
#define T_HEALTHBAR_FADE_TICS 350 // 10 seconds at 35 tics/sec
static mobj_t *t_healthbars[T_MAXHEALTHBAR];
static int t_healthbar_count = 0;
static int t_combat_end_tic = -1000000;

// Forward declaration (definition lives with the targeting code below).
static int t_numtargets;

static boolean t_ready = false;
static const char *t_script_path = NULL;
static boolean t_script_done = false;
static boolean t_arena_done = false;

// Enemy phase length: 70 tics = 2 seconds of monster action.
#define ENEMY_PHASE_TICS 70

boolean T_Ready(void)
{
    return t_ready;
}

boolean T_Active(void)
{
    return t_ready && gamestate == GS_LEVEL && !netgame;
}

// ------------------------------------------------------------------
// Init / guards
// ------------------------------------------------------------------

void T_Init(void)
{
    memset(&turnctrl, 0, sizeof(turnctrl));
    turnctrl.tp_max = 10;
    turnctrl.tp = turnctrl.tp_max;
    turnctrl.selected_target = -1;
    turnctrl.state = TS_OFF;
    t_turnbased = M_CheckParm("-turnbased") > 0;

    // Single-player only; no demos. This fork has no real-time mode to
    // fall back to, so netplay/demos are simply unsupported: warn and
    // keep turn mode armed (T_Active stays false while netgame, so the
    // legacy ticker runs instead).
    if (netgame
     || M_CheckParm("-playdemo") > 0
     || M_CheckParm("-timedemo") > 0
     || M_CheckParm("-record") > 0)
    {
        printf("Turn-based mode is single-player only: "
               "netplay and demos are not supported in this fork.\n");
    }
    else
    {
        turnctrl.state = TS_EXPLORE;
        t_script_path = NULL;
        {
            int p = M_CheckParmWithArgs("-tbscript", 1);
            if (p > 0)
                t_script_path = myargv[p + 1];
        }
        if (M_CheckParm("-tbarena") > 0)
            t_arena_done = false; // spawn on first level tick
        else
            t_arena_done = true;
        printf("DiabloDoom: explore freely (WASD); turn-based combat "
               "starts when an enemy spots you.\n");
        // Phase 8: load the standalone profile.
        T_ProfileLoad();
        // Gun cadence (cooldowns/heat/charges) starts fresh every game.
        T_KitResetCadence();
    }

    t_ready = true;
}

void T_NewGame(void)
{
    if (!t_ready)
        return;
    passive_last_hp = -1;
    t_healthbar_count = 0; // fresh window for the new game
    memset(&turnctrl, 0, sizeof(turnctrl));
    turnctrl.tp_max = 10;
    turnctrl.tp = turnctrl.tp_max;
    turnctrl.selected_target = -1;
    turnctrl.state = TS_EXPLORE;
    t_arena_done = (M_CheckParm("-tbarena") <= 0);
    t_script_done = false;
    // Fresh gun cadence for the new run (loaded games restore theirs).
    T_KitResetCadence();
}

void T_OnLoad(void)
{
    // A save captures the map, not the controller. Land in EXPLORE so
    // the player can move freely; combat triggers on sight.
    if (!T_Active())
        return;
    passive_last_hp = -1;
    t_healthbar_count = 0; // old window points at the previous level
    turnctrl.state = TS_EXPLORE;
    turnctrl.pulse_left = 0;
    turnctrl.queue_len = 0;
    turnctrl.queue_tp = 0;
    turnctrl.executing = false;
    turnctrl.aim_target = NULL;
    turnctrl.aim_pending = false;
    turnctrl.aim_tics = 0;
}

// ------------------------------------------------------------------
// Explore/combat mode split.
// ------------------------------------------------------------------

boolean T_InExplore(void)
{
    return T_Active() && turnctrl.state == TS_EXPLORE;
}

boolean T_InCombat(void)
{
    return T_Active() && turnctrl.state != TS_OFF
           && turnctrl.state != TS_EXPLORE;
}

// Passive-damage entry: mini-combat planning with no attack queued,
// no targeting, no autosave. Mirrors the Ctrl mini-combat entry's
// state setup, minus the targeting step. GOTO/WALK/COLLECT are NOT
// cancelled here (2026-10-29): entering planning freezes them
// by itself, and they resume on return to explore unless the agent
// issues a new movement command.
static void T_EnterPassiveCombat(void)
{
    player_t *player = &players[consoleplayer];

    if (turnctrl.state != TS_EXPLORE)
        return;
    if (player->mo == NULL || player->health <= 0)
        return;
    turnctrl.state = TS_PLANNING;
    turnctrl.tp = turnctrl.tp_max;
    turnctrl.queue_len = 0;
    turnctrl.queue_tp = 0;
    turnctrl.selected_target = -1;
    turnctrl.executing = false;
    turnctrl.mini_combat = true;
    // Passive-damage planning is combat: the explore-mode map hides.
    automapactive = false;
    if (player->mo != NULL)
    {
        turnctrl.turn_start_x = player->mo->x;
        turnctrl.turn_start_y = player->mo->y;
        turnctrl.turn_start_z = player->mo->z;
        turnctrl.turn_start_angle = player->mo->angle;
    }
    player->message =
        "Passive damage! Turn-based planning - queue moves to safety, then END.";
    T_DumpState("enter-passive-combat");
}

void T_EnterExplore(void)
{
    thinker_t *th;
    int i;

    // Health bars: combat just ended; bars stay visible for 10 s.
    {
        t_combat_end_tic = gametic;
    }
    turnctrl.state = TS_EXPLORE;
    turnctrl.queue_len = 0;
    turnctrl.queue_tp = 0;
    turnctrl.selected_target = -1;
    turnctrl.executing = false;
    turnctrl.pulse_left = 0;
    // Stale mini-combat flag leak fix (2026-10-29): a passive
    // entry that ends without a combatant must not leave the flag
    // set for the next fight. Also re-baseline the passive health
    // tracker, so damage taken during the progress phase alone does
    // not re-trigger planning on the first explore tic after a
    // safe escape — a fresh drop after P_Ticker() will still fire.
    turnctrl.mini_combat = false;
    passive_last_hp = players[consoleplayer].health;
    // The fight is over: the continuous-fire lock stands down too.
    T_ClearContinuousFire();
    // Stand down: the fight is over, so every monster forgets the
    // player -- otherwise the acquire==trigger rule would instantly
    // re-trigger combat on the next detection tick. Stale gunshot
    // noise is cleared for the same reason.
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *mo;
        if (th->function.acp1 != (actionf_p1)P_MobjThinker)
            continue;
        mo = (mobj_t *)th;
        if (mo->player == NULL)
        {
            mo->target = NULL;
            mo->threshold = 0;
        }
    }
    for (i = 0; i < numsectors; i++)
        sectors[i].soundtarget = NULL;
    players[consoleplayer].message = "Explore: WASD to move.";
    // Clear stale movement keys so we don't drift on combat exit.
    {
        G_ClearMovementKeys();
    }
    T_DumpState("enter-explore");
}

void T_EnterCombat(mobj_t *spotter)
{
    static char msg[96];
    // Movement keys that might be held from explore mode. Their key
    // repeats are stale -- the player must release and re-press to act.
    static const int move_keys[] = {
        'w', 'a', 's', 'd', 'W', 'A', 'S', 'D',
        KEY_UPARROW, KEY_DOWNARROW, KEY_LEFTARROW, KEY_RIGHTARROW
    };
    unsigned int i;
    // --eval turns turn-based combat off entirely (2026-11-17), and so
    // does running without -turnbased (2026-11-18).
    if (eval_mode || !t_turnbased)
        return;
    // A -rlspawn practice monster never starts combat (backstop: explore
    // detection already removes or skips it).
    if (spotter != NULL && (spotter->flags & MF_RLPRACTICE))
        return;
    // GOTO paths, WALK and the COLLECT walk are explore-mode only;
    // cancel on combat entry.
    T_GotoCancel();
    T_WalkCancel();
    T_CollectCancel();
    // The automap is an explore-mode tool: hide it the moment combat
    // starts (2026-10-31 — inverted from the old behavior,
    // where Tab was swallowed in explore and the map only worked
    // in turn mode).
    automapactive = false;
#if 0   // 2026-12-07: no autosave on entering combat
    // Auto-save before combat: don't lose the pre-fight state.
    // Saves both the Doom savegame (slots 7-9) and progress.dat.
    {
        D_AutoSaveGame();
    }
#endif

    turnctrl.state = TS_PLANNING;
    turnctrl.tp = turnctrl.tp_max;
    turnctrl.queue_len = 0;
    turnctrl.queue_tp = 0;
    turnctrl.selected_target = -1;
    turnctrl.executing = false;
    // Debug: why did combat trigger, and can the player see the spotter?
    // (Investigation 2026-10-19: combat re-triggering with no visible target.)
    if (spotter != NULL && players[consoleplayer].mo != NULL)
    {
        mobj_t *pmo = players[consoleplayer].mo;
        T_RefreshTargets();
        printf("[COMBAT] enter: spotter type=%d at (%d,%d,%d), player at (%d,%d,%d), dist=%d, player_sees_spotter=%d, visible_targets=%d\n",
               spotter->type, spotter->x >> 16, spotter->y >> 16, spotter->floorz >> 16,
               pmo->x >> 16, pmo->y >> 16, pmo->floorz >> 16,
               P_AproxDistance(spotter->x - pmo->x, spotter->y - pmo->y) >> 16,
               P_CheckSight(pmo, spotter) ? 1 : 0,
               t_numtargets);
    }
    // Anchor the preview at combat entry.
    if (players[consoleplayer].mo != NULL)
    {
        turnctrl.turn_start_x = players[consoleplayer].mo->x;
        turnctrl.turn_start_y = players[consoleplayer].mo->y;
        turnctrl.turn_start_z = players[consoleplayer].mo->z;
        turnctrl.turn_start_angle = players[consoleplayer].mo->angle;
    }
    // Stale-key guard: ignore held movement keys until released.
    memset(turnctrl.stale_keys, 0, sizeof(turnctrl.stale_keys));
    for (i = 0; i < sizeof(move_keys) / sizeof(move_keys[0]); i++)
        if (move_keys[i] >= 0 && move_keys[i] < 256)
            turnctrl.stale_keys[move_keys[i]] = true;
    // Fire key too (2026-11-05): Right Ctrl is both the fire button
    // and hold-to-target, so a fire key held into combat can stick
    // (its repeats would arm targeting after the pulse ends, and
    // the release is then swallowed). Mark it stale with the
    // movement keys so its repeats are ignored until released.
    if (key_fire >= 0 && key_fire < 256)
        turnctrl.stale_keys[key_fire] = true;
    // Clear Doom-level key states to prevent stuck movement.
    {
        G_ClearMovementKeys();
    }
    // The surprise, named: whoever acquired the player gets the callout.
    if (spotter != NULL)
        M_snprintf(msg, sizeof(msg),
                   "%s spots you! COMBAT! Round 1 - your move.",
                   T_MobjShortName(spotter));
    else
        M_snprintf(msg, sizeof(msg), "COMBAT! Round 1 - your move.");
    players[consoleplayer].message = msg;
    T_DumpState("enter-combat");
}

// Test harness: the script LOAD token runs G_DoLoadGame, which goes
// through G_InitNew -> G_DoLoadLevel -> T_NewGame. That zeroes the live
// controller (clearing sync mode) and resets the script/arena one-shot
// flags, so a script that continues after LOAD would run async and then
// re-run itself forever on the next tick (also re-spawning the arena).
// Re-assert the script context here; the load itself already restored
// round/TP/cooldowns via P_UnArchiveTurn.
void T_ScriptLoadFixup(void)
{
    turnctrl.sync = true;
    t_script_done = true;
    t_arena_done = true;
}

// ------------------------------------------------------------------
// Bounded simulation pulse
// ------------------------------------------------------------------

// View maintenance during frozen planning.
//
// P_Ticker never runs in turn mode, so the per-tic player upkeep the
// renderer depends on (viewz via P_CalcHeight, weapon sprite animation,
// damage/bonus palette decay) must happen explicitly. This is view-only:
// no movement, no sector damage, no pickups, no powerup ticks, no
// monster AI. The ticcmd is zeroed so accumulated analog input (e.g.
// mouse motion) cannot leak through.
//
// NOTE (Phase 5): P_MovePsprites advances the weapon state machine.
// Attack resolution must leave the weapon in a non-firing state at end
// of pulse, otherwise planning-time animation would keep firing.
#define T_INVERSECOLORMAP 32 // == INVERSECOLORMAP in p_user.c

static void T_MaintainView(void)
{
    int i;
    for (i = 0; i < MAXPLAYERS; i++)
    {
        player_t *pl = &players[i];
        if (!playeringame[i] || !pl->mo)
            continue;
        memset(&pl->cmd, 0, sizeof(pl->cmd));
        P_CalcHeight(pl);
        P_MovePsprites(pl);
        if (pl->damagecount)
            pl->damagecount--;
        if (pl->bonuscount)
            pl->bonuscount--;
        // Colormap handling, mirrored from P_PlayerThink.
        if (pl->powers[pw_invulnerability])
        {
            if (pl->powers[pw_invulnerability] > 4 * 32
                || (pl->powers[pw_invulnerability] & 8))
                pl->fixedcolormap = T_INVERSECOLORMAP;
            else
                pl->fixedcolormap = 0;
        }
        else if (pl->powers[pw_infrared])
        {
            if (pl->powers[pw_infrared] > 4 * 32
                || (pl->powers[pw_infrared] & 8))
                pl->fixedcolormap = 1;
            else
                pl->fixedcolormap = 0;
        }
        else
            pl->fixedcolormap = 0;
    }
}

static void T_EndPulse(void);

// Turn *cur toward target by at most rate angle units (shortest
// direction). Returns true when *cur reaches target (aligned).
// angle_t wraps, so the signed difference is the shortest turn.
static boolean T_TurnToward(angle_t *cur, angle_t target, angle_t rate)
{
    angle_t diff = target - *cur;
    int32_t sdiff = (int32_t)diff;
    if (sdiff == 0)
        return true;
    if (sdiff > 0)
    {
        if ((angle_t)sdiff <= rate)
        {
            *cur = target;
            return true;
        }
        *cur += rate;
    }
    else
    {
        if ((angle_t)(-sdiff) <= rate)
        {
            *cur = target;
            return true;
        }
        *cur -= rate;
    }
    return false;
}

// One world tic with optional monster freeze. Mirrors P_Ticker's
// structure; live monsters (MF_COUNTKILL, alive, not the player) are
// skipped when freeze_monsters is set — XCOM-style, they act on their
// own phase.
static void T_PulseOneTic(boolean freeze_monsters)
{
    int i;
    thinker_t *currentthinker, *nextthinker;

    if (paused)
        return;

    // Aim turning (2026-11-07): rotate the facing toward the aim
    // target at the AS-dependent rate; fire the pending shot on
    // alignment (or when the failsafe expires). The target angle is
    // re-derived each tic so a moving target is tracked.
    if (turnctrl.aim_pending)
    {
        player_t *pl = &players[consoleplayer];
        boolean aligned = false;
        if (pl->mo != NULL && turnctrl.aim_target != NULL)
        {
            angle_t want = R_PointToAngle2(pl->mo->x, pl->mo->y,
                                           turnctrl.aim_target->x,
                                           turnctrl.aim_target->y);
            aligned = T_TurnToward(&pl->mo->angle, want,
                                   turnctrl.aim_rate);
        }
        if (aligned || --turnctrl.aim_tics <= 0)
        {
            // Aligned (or failsafe expired): end the turn portion
            // and fire the pending shot; the attack interval follows.
            turnctrl.aim_pending = false;
            turnctrl.pulse_left = 0;
            T_FireAimShot();
        }
    }

    // Smooth combat movement: step toward the destination stored by
    // T_ExecMove. Speed eases out as we arrive (keyboard speed when far,
    // proportional when close) for a natural friction feel. Finishes when
    // within epsilon of the target; the failsafe cap prevents a stall.
    if (turnctrl.move_tics > 0)
    {
        player_t *pl = &players[consoleplayer];
        if (pl->mo != NULL)
        {
            fixed_t dx = turnctrl.move_tx - pl->mo->x;
            fixed_t dy = turnctrl.move_ty - pl->mo->y;
            fixed_t dist = P_AproxDistance(dx, dy);

            if (dist < 4 * FRACUNIT)
            {
                // Arrived: snap to target, finish the move and end the pulse.
                P_TryMove(pl->mo, turnctrl.move_tx, turnctrl.move_ty);
                P_ZMovement(pl->mo);
                turnctrl.move_tics = 0;
                turnctrl.pulse_left = 0;
            }
            else
            {
                fixed_t speed;
                fixed_t nx, ny;
                // Ease-out: full keyboard speed (8u/tic) when far,
                // proportional slowdown within 16 units.
                if (dist > 16 * FRACUNIT)
                    speed = 8 * FRACUNIT;
                else
                    speed = dist / 2;
                if (speed < FRACUNIT)
                    speed = FRACUNIT;
                nx = pl->mo->x + FixedDiv(FixedMul(dx, speed), dist);
                ny = pl->mo->y + FixedDiv(FixedMul(dy, speed), dist);
                if (!P_TryMove(pl->mo, nx, ny))
                {
                    pl->mo->momx = nx - pl->mo->x;
                    pl->mo->momy = ny - pl->mo->y;
                    P_SlideMove(pl->mo);
                    pl->mo->momx = pl->mo->momy = 0;
                }
                P_ZMovement(pl->mo);
                turnctrl.move_tics--;
                if (turnctrl.move_tics <= 0)
                {
                    // Failsafe: stop where we are.
                    turnctrl.move_tics = 0;
                }
            }
        }
        else
        {
            turnctrl.move_tics = 0;
        }
    }

    for (i = 0; i < MAXPLAYERS; i++)
        if (playeringame[i])
        {
            // No analog input during pulses: the discrete action already
            // moved/faced the player explicitly.
            memset(&players[i].cmd, 0, sizeof(ticcmd_t));
            // Turn-mode attacks hold the fire button for the pulse.
            if (turnctrl.firing && i == consoleplayer)
                players[i].cmd.buttons |= BT_ATTACK;
            P_PlayerThink(&players[i]);
        }

    currentthinker = thinkercap.next;
    while (currentthinker != &thinkercap)
    {
        if (currentthinker->function.acv == (actionf_v)(-1))
        {
            nextthinker = currentthinker->next;
            currentthinker->next->prev = currentthinker->prev;
            currentthinker->prev->next = currentthinker->next;
            Z_Free(currentthinker);
        }
        else
        {
            if (currentthinker->function.acp1)
            {
                boolean skip = false;
                if (freeze_monsters)
                {
                    mobj_t *mo = (mobj_t *)currentthinker;
                    // Only mobj thinkers can be monsters; the cast is
                    // safe because we check the function first.
                    if (currentthinker->function.acp1 == (actionf_p1)P_MobjThinker
                     && mo->player == NULL
                     && (mo->flags & MF_COUNTKILL)
                     && mo->health > 0)
                        skip = true;
                }
                if (!skip)
                    currentthinker->function.acp1(currentthinker);
            }
            nextthinker = currentthinker->next;
        }
        currentthinker = nextthinker;
    }

    // Pickup by presence, mirroring P_Ticker: collect specials within
    // reach of where each living player actually is, now that this
    // tic's movement has resolved. The progress phase never runs
    // P_Ticker, so without this the sweep never fires in combat and
    // loot the player walks over (or that drops at his feet) stays on
    // the ground (2026-10-22). This is position only -- input
    // stays locked during pulses, G included.
    for (i=0 ; i<MAXPLAYERS ; i++)
        if (playeringame[i] && players[i].mo && players[i].health > 0
            && players[i].playerstate == PST_LIVE)
            P_TouchNearbySpecials (players[i].mo);

    P_UpdateSpecials();
    P_RespawnSpecials();
    leveltime++;

    // (Ammo replenish is NOT here: the one cadence loop,
    // T_TickCadence, moves every magazine on every unfrozen game
    // tic from T_Ticker -- pulses included, since T_Ticker drives
    // them -- so no second regen path lives in the pulse simulator.)

    // Continuous weapon fire: while the lock is armed, the tick
    // performs the attack at the weapon's attack-speed interval --
    // the held-trigger behavior. Runs once per simulated tic.
    T_TickContinuousFire();
}

void T_BeginPulse(int tics, boolean freeze_monsters, boolean fast)
{
    // During queue execution (real-time mode), never freeze monsters:
    // the game unfreezes and enemies act while commands play out.
    if (turnctrl.executing)
        freeze_monsters = false;
    // Accumulate: a Move queued after an Attack must not cancel the
    // attack's delay. Each command's duration adds to the total.
    turnctrl.pulse_left += tics;
    turnctrl.pulse_freeze = freeze_monsters;
    turnctrl.pulse_fast = fast;
    // Do NOT clear pulse_enemy here: T_DoEndTurn sets it before starting
    // the enemy-phase pulse, and T_EndPulse clears it after consuming it.
    if (!turnctrl.sync)
        turnctrl.state = TS_PULSE;
    else
    {
        // Script harness: run to completion immediately, then normalize
        // state exactly as the async path would.
        while (turnctrl.pulse_left > 0)
        {
            T_PulseOneTic(freeze_monsters);
            turnctrl.pulse_left--;
        }
        T_EndPulse();
    }
}

boolean T_InPulse(void)
{
    return turnctrl.state == TS_PULSE || turnctrl.state == TS_REACTION;
}

// True while a target selection is open (TARGETING/CONFIRM). The menu
// uses this to let ESC fall through to the turn responder (cancel)
// instead of opening the menu and trapping the player in targeting.
boolean T_InSelection(void)
{
    return T_Active() &&
        (turnctrl.state == TS_TARGETING || turnctrl.state == TS_CONFIRM);
}

// Round bookkeeping when a pulse finishes.
static void T_EndPulse(void)
{
    // Fast-forward death animations: monsters killed during the pulse may
    // be mid-death-animation when the pulse ends. During planning the world
    // is frozen, so they'd stick in a half-fallen pose. Advance any dying
    // monster to its final corpse state (tics == -1) now.
    {
        thinker_t *th;
        for (th = thinkercap.next; th != &thinkercap; th = th->next)
        {
            if (th->function.acp1 == (actionf_p1)P_MobjThinker)
            {
                mobj_t *mo = (mobj_t *)th;
                if (mo->health <= 0 && mo->state != NULL && mo->state->tics != -1)
                {
                    int guard = 0;
                    // Advance through death states until the permanent corpse
                    // frame. Cap iterations to prevent a hang on malformed
                    // state cycles.
                    while (mo->state != NULL && mo->state->tics != -1 && guard++ < 32)
                    {
                        P_SetMobjState(mo, mo->state->nextstate);
                    }
                    mo->tics = -1;
                }
            }
        }
    }

    if (turnctrl.pulse_enemy)
    {
        // Enemy phase done: tick cooldowns (phase 5), TP refilled.
        turnctrl.pulse_enemy = false;
        turnctrl.tp = turnctrl.tp_max; // TP economy lands in phase 2
        T_KitTickCooldowns();
        // No per-round ammo grant (removed at the user's order,
        // 2026-10-22): magazines refill when their reload
        // finishes (2026-11-07), plus pickups and potions.
        turnctrl.state = TS_PLANNING;
        // Anchor the preview: turn start is the camera home for queue
        // previews, UNDO/CLEAR resets, and the END TURN teleport-back.
        if (players[consoleplayer].mo != NULL)
        {
            turnctrl.turn_start_x = players[consoleplayer].mo->x;
            turnctrl.turn_start_y = players[consoleplayer].mo->y;
            turnctrl.turn_start_z = players[consoleplayer].mo->z;
            turnctrl.turn_start_angle = players[consoleplayer].mo->angle;
        }
        // Combat exit: no visible combatants left -> back to explore.
        // Also exit when the player is dead (2026-11-07): a dead
        // player has no move, so staying in PLANNING wedges the
        // turn controller with no respawn path (the 10:00 run sat
        // 7+ minutes at hp 0 in PLANNING after dying mid-pulse).
        T_RefreshTargets();
        if (T_NumCombatants() == 0
            || players[consoleplayer].health <= 0)
        {
            T_EnterExplore();
        }
        else
        {
            // A continuous-fire lock stays armed across rounds; the
            // tick resumes firing in the next progress phase.
            static char msg[96];
#if 0 // G to loot, removed 2026-12-05 (the user)
            if (T_LootAvailable())
                M_snprintf(msg, sizeof(msg), "LOOT AVAILABLE! Press G.");
            else
#endif
                M_snprintf(msg, sizeof(msg), "Your move.");
            players[consoleplayer].message = msg;
        }
    }
    else if (turnctrl.executing)
    {
        // During queue execution: if the queue still has entries, continue
        // draining. If empty, this is the end of the progress phase —
        // back to planning (or explore if no combatants).
        if (turnctrl.queue_len > 0)
        {
            T_ExecuteNext();
        }
        else
        {
            // Continuous fire does NOT extend the progress phase
            // (2026-10-22): an attack command's execution
            // lasts its attack-speed interval (the pulse T_ExecAttack
            // began for the shot) and no longer -- execution must not
            // wait for the continuous stream to stop. The lock stays
            // armed across the phase boundary and T_TickContinuousFire
            // resumes it in the next progress phase, the way the
            // weapon animation carries on after the command itself
            // has executed.
            // End of progress phase. If the player died, stop here —
            // the death flow takes over. Exit combat first (2026-11-07):
            // staying in a turn state with a dead player wedges the
            // turn controller with no respawn path. Otherwise back to
            // planning.
            turnctrl.executing = false;
            if (players[consoleplayer].mo == NULL
                || players[consoleplayer].health <= 0)
            {
                // Dead: clear queue and exit combat so the death flow
                // (respawn) can run.
                turnctrl.queue_len = 0;
                turnctrl.queue_tp = 0;
                T_EnterExplore();
                return;
            }
            T_RefreshTargets();
            if (T_NumCombatants() == 0)
            {
                T_EnterExplore();
            }
            else
            {
                turnctrl.state = TS_PLANNING;
                turnctrl.tp = turnctrl.tp_max;
                                if (players[consoleplayer].mo != NULL)
                {
                    turnctrl.turn_start_x = players[consoleplayer].mo->x;
                    turnctrl.turn_start_y = players[consoleplayer].mo->y;
                    turnctrl.turn_start_z = players[consoleplayer].mo->z;
                    turnctrl.turn_start_angle = players[consoleplayer].mo->angle;
                }
                // A continuous-fire lock stays armed across rounds;
                // the tick resumes firing next progress phase.
            }
        }
    }
    else
    {
        turnctrl.state = TS_PLANNING;
    }
    T_DumpState("pulse-end");
}

// VM automation driver: persistent FIFO at /tmp/doom_cmd.txt.
// Only on Muse VMs (gated by D_OnMuseVM). The FIFO is created once,
// opened O_RDWR|O_NONBLOCK (never blocks, never EOF since we hold
// both ends), and kept open for the game's lifetime. Workers write
// commands with e.g. `echo "WALK" > /tmp/doom_cmd.txt`. Each tick we
// drain whatever's available without blocking.
static int cmdfd = -2;  // -2 = uninitialized, -1 = failed/disabled

// Command queue: the reader consumes the FIFO one complete line at
// a time (see cmd_drain) into this in-memory queue, and the game
// executes exactly one queued command per tick. A new line is only
// started while the queue has a free slot (backpressure): lines not
// yet started simply stay in the pipe, unconsumed and in order.
// No command is ever dropped for lack of room.
#define CMD_QUEUE_MAX 128
// #define CMD_LINE_MAX 256   (until 2026-12-26: a 64-point GOTO or WAYPOINTS line runs to ~780)
#define CMD_LINE_MAX 1024
#define VISITED_HEX_MAX 3900    // VISITED bitmask digits (RL_Emit holds 4096 bytes)
static char cmd_queue[CMD_QUEUE_MAX][CMD_LINE_MAX];
static int cmd_q_head = 0;   // slot of the next command to execute
static int cmd_q_count = 0;  // commands currently queued

// WAIT command state: while >0, cmd_drain counts down one per tick
// and dispatches NOTHING (diagnostics included) — the wait is what
// makes a batched USE, WAIT, GOTO sequence cross a door: the GOTO
// must not execute until the door has had time to open, and no
// agent round-trip (screenshot, vision, decision) fits inside a
// door's open window. One WAIT is a fixed beat (no scalar input,
// per the standing rule); stack WAITs for slower doors. The total
// is capped so a pathological batch can't park the driver for
// minutes (QUIT included — it waits like everything else).
#define CMD_WAIT_TICS 70        // 2 seconds at 35 tics/s
#define CMD_WAIT_MAX  350       // 10 seconds
static int cmd_wait_tics = 0;

// Smooth-turn state: TURNL/TURNR rotate the full 45 degrees at a
// fixed rate (5 degrees per tic, 9 tics) instead of snapping
// instantly, so the rotation reads as smooth motion in screenshots
// and replay segments. Fixed per-tic rate: deterministic, never
// frame-rate dependent. While a turn runs, cmd_drain steps the
// facing once per tick and dispatches NOTHING else (same
// serialization as the WAIT gate), so a turn never interleaves
// with the next command.
#define CMD_TURN_STEP (ANG45 / 9)  // 5 degrees per tic
#define CMD_TURN_TICS 9             // 45 degrees per turn command
static int cmd_turn_tics_left = 0;  // >0 while a smooth turn runs
static int cmd_turn_dir = 0;        // +1 left, -1 right

// PRESS <keys> (2026-11-15): the keys held for the next tic, the
// policy's per-tic input. Letters: W/S run forward/back, A/D strafe
// left/right, L/R turn left/right, CTRL
// fires the ready weapon (fists when none; 2026-11-18, the fire key)
// ("PRESS" alone holds nothing).
// G_BuildTiccmd adds T_DriverPress() to the ticcmd, so P_MovePlayer
// moves the player exactly as those keys held on a keyboard do (run
// speed, the run turn rate: 1280 angle units, about 7 degrees a tic).
// Under -rlenv a decision follows every tic, so the next PRESS
// replaces them; under -rldrive they stay held until the next
// command line. Any gameplay line releases them first (cmd_dispatch),
// so a line without PRESS (USE alone, WALK, ...) holds nothing, and
// several PRESS commands in one line (PRESS W; PRESS A) add up.
// Explore only.
static int press_forward = 0;       // +1 W, -1 S
static int press_side = 0;          // +1 D, -1 A
static int press_turn = 0;          // +1 L, -1 R
static boolean press_fire = false;  // CTRL

static void T_PressRelease(void)
{
    press_forward = press_side = press_turn = 0;
    press_fire = false;
}

static boolean T_IsPress(const char *cmd)
{
    return !strncmp(cmd, "PRESS", 5) && (cmd[5] == '\0' || cmd[5] == ' ');
}

// Adds keys to the held set (the line dispatcher releases them once at
// the start of each line). Opposite keys cancel, as on a keyboard.
static void T_PressAdd(const char *keys)
{
    const char *k;
    for (k = keys; *k != '\0'; k++)
    {
        if (!strncmp(k, "CTRL", 4))
        {
            press_fire = true;
            k += 3;
            continue;
        }
        switch (*k)
        {
            case 'W': press_forward += 1; break;
            case 'S': press_forward -= 1; break;
            case 'D': press_side += 1; break;
            case 'A': press_side -= 1; break;
            case 'L': press_turn += 1; break;
            case 'R': press_turn -= 1; break;
            case ' ': break;
            default:
                printf("[PRESS] unknown key '%c' (W A S D L R CTRL)\n", *k);
                break;
        }
    }
    press_forward = press_forward > 0 ? 1 : press_forward < 0 ? -1 : 0;
    press_side = press_side > 0 ? 1 : press_side < 0 ? -1 : 0;
    press_turn = press_turn > 0 ? 1 : press_turn < 0 ? -1 : 0;
}

// void T_DriverPress(int *forward, int *side, short *turn, byte *buttons)   (until 2026-12-18)
// kb_move (2026-12-18, the user's): a keyboard movement key is down, so the held
// movement keys are left out (still held for when it is up); fire still counts.
void T_DriverPress(int *forward, int *side, short *turn, byte *buttons, boolean kb_move)
{
    if (!(press_forward || press_side || press_turn || press_fire))
        return;
    // The intermission (2026-12-09): fire skips it, as a player's does, so
    // drive.py reaches the next level's start and its autosave.
    if (gamestate == GS_INTERMISSION)
    {
        if (press_fire)
            *buttons |= BT_ATTACK;
        return;
    }
    if (gamestate != GS_LEVEL || !T_InExplore()
     || players[consoleplayer].mo == NULL || players[consoleplayer].health <= 0)
    {
        T_PressRelease();
        return;
    }
    // *forward += press_forward * forwardmove[1];   (always until 2026-12-18)
    if (!kb_move)
    {
        *forward += press_forward * forwardmove[1];
        *side += press_side * sidemove[1];
        *turn += press_turn * angleturn[1];
    }
    if (press_fire)
        *buttons |= BT_ATTACK;
}

// SURVEY: one driver command for a full 360-degree survey spin.
// Same smooth-turn machinery as TURNL/TURNR, but at double the
// step (10 degrees per tic), so 36 tics for the full circle
// (~1 second at 35 tics/s), so
// the sweep finishes while a mechanism's effect is still unfolding
// -- a slow screenshot-by-screenshot survey finishes after the
// mechanism has already restored, and its effect is invisible.
// No argument (no scalar input); always left, always 360 degrees.
// SURVEY v2 (2026-10-26): the sweep dumps its own frames.
// After EACH 10-degree step the gate requests one framebuffer
// screenshot, named survey_<ts>_NN_AAAdeg.png (NN = 01..36 in rotation
// order, AAA = absolute facing angle in degrees at dump time, one
// shared timestamp stem per sweep), straight to the
// doomshots directory -- no video segment involved. The worker
// reviews those 36 dumped frames, in order; motion shows as
// change between consecutive frames. It cannot miss the effect
// by sampling the wrong segment or too sparsely, because the
// capture IS the frame set. (The 10:22 farm run reviewed the
// right segments but sampled frames and missed a lift lowering
// the human saw plainly in the clip.)
// The sweep is NOT uninterruptible: the gate's "atomic" property
// means it dispatches no other FIFO commands during the sweep --
// it does NOT block a combat-mode transition (combat entry is an
// engine event, not a FIFO command). If combat starts mid-sweep
// (e.g. the USE just opened a line of sight to a monster), the
// gate aborts at once: turning stops where it is, facing does
// NOT return to start, frames dumped so far stay as a partial
// set, and the log records the interrupt + the partial count.
// SURVEY v3 (2026-10-26): 36 tics at 10 degrees per tic
// (~1 second of game time at 35 tics/s). The blocking per-step
// dump stays as-is: PNG encode time is accepted overhead and
// does not count against the 1s sweep target.
#define CMD_SURVEY_TICS 36          // 360 degrees at 10 degrees per tic
#define CMD_SURVEY_STEP (ANG90 / 9)   // 10 degrees per tic; TURNL/TURNR keep CMD_TURN_STEP

// SURVEY v2 dump state: set at SURVEY dispatch, consumed by the
// smooth-turn gate, cleared at completion. cmd_survey_ts is the
// shared timestamp stem for one sweep's 36 frames.
static boolean cmd_turn_is_survey = false;
static char cmd_survey_ts[32] = "";
static int cmd_survey_frame = 0;
static int cmd_survey_first_deg = 0;
static int cmd_survey_last_deg = 0;

// Async screenshots (2026-10-26): the [SURVEY] frames line
// (and the interrupt line) must fire only after the screenshot
// queue drains, so every named file is actually on disk when the
// worker reads the line. Completion/interrupt snapshots its stem +
// count here; cmd_drain prints it once V_ScreenshotQueueEmpty().
// A normal completion HOLDS dispatch until drained (the worker's
// next command waits <1s); an interrupt NEVER holds dispatch
// (combat commands must not wait on a screenshot drain).
static boolean cmd_survey_log_pending = false;
static boolean cmd_survey_log_interrupted = false;
static char cmd_survey_log_ts[32] = "";
static int cmd_survey_log_count = 0;
static int cmd_survey_log_first_deg = 0;
static int cmd_survey_log_last_deg = 0;

// Returns false when the queue is full: the caller must leave the
// line unconsumed (it stays in the FIFO) rather than drop it.
static boolean cmd_queue_push(const char *line)
{
    int tail;
    if (cmd_q_count >= CMD_QUEUE_MAX)
        return false;
    tail = (cmd_q_head + cmd_q_count) % CMD_QUEUE_MAX;
    strncpy(cmd_queue[tail], line, CMD_LINE_MAX - 1);
    cmd_queue[tail][CMD_LINE_MAX - 1] = 0;
    cmd_q_count++;
    return true;
}

// Read-only/diagnostic commands: safe to run even while the
// COLLECT autonomous walk has gameplay input blocked. They don't
// move the player or change game state, so the walk keeps its
// input block while the worker keeps its eyes.
static boolean cmd_is_diagnostic(const char *cmd)
{
    static const char *diag[] = {
        "SCREENSHOT", "REPLAY", "CAPTURE", "VERSION",
        "INVENTORY", "KEYS", "SECTORS", "STATE", "VISITED", "MAPSHOT", "FRAMEDUMP", NULL
    };
    int i;
    for (i = 0; diag[i] != NULL; i++)
        if (!strcmp(cmd, diag[i]))
            return true;
    // INSPECT takes an argument, so the full line never equals the
    // bare command name; match the prefix instead.
    if (!strncmp(cmd, "INSPECT ", 8) || !strncmp(cmd, "FRAMEDUMP ", 10))
        return true;
    return false;
}

// Line assembly: bytes are fed one at a time and a line joins the
// queue only when its terminating newline arrives. Until then the
// partial bytes wait here -- never in the pipe again, and no new
// line starts before this one ends, so stream order is exact.
static char cmd_line[CMD_LINE_MAX];
static int cmd_line_len = 0;
static boolean cmd_line_overflow = false; // line longer than the buffer

// Feed one byte. Returns true when a complete line was queued.
static boolean cmd_feed_byte(char c)
{
    if (c == '\n' || c == '\r')
    {
        boolean done = false;
        if (cmd_line_len > 0 && !cmd_line_overflow)
        {
            cmd_line[cmd_line_len] = 0;
            done = cmd_queue_push(cmd_line);
            if (!done)
                printf("[CMD] queue full at line end, lost: %s\n", cmd_line);
        }
        cmd_line_len = 0;
        cmd_line_overflow = false;
        return done;
    }
    if (cmd_line_len < CMD_LINE_MAX - 1)
        cmd_line[cmd_line_len++] = c;
    else
        cmd_line_overflow = true; // discard the rest of this line
    return false;
}

static void cmd_init(void)
{
    struct stat st;
    static char early[4096];
    int early_len = 0;
    // -rlenv and -rldrive enable the driver anywhere, on its own
    // -cmdpipe path.
    const char *path = RL_CmdPipePath();

    if (!D_OnMuseVM() && !rldrive)
    {
        cmdfd = -1;
        return;
    }
    // Race fix: if a worker wrote commands before we created the FIFO,
    // the path will be a regular file (not a FIFO). Preserve any pending
    // commands from it before replacing with a real FIFO.
    if (stat(path, &st) == 0 && !S_ISFIFO(st.st_mode))
    {
        FILE *f = fopen(path, "r");
        if (f != NULL)
        {
            size_t r = fread(early, 1, sizeof(early), f);
            fclose(f);
            if (r > 0)
            {
                printf("[CMD] recovered %d bytes from early worker write\n", (int)r);
                early_len = (int)r;
            }
        }
        unlink(path);
    }
    if (mkfifo(path, 0666) != 0 && errno != EEXIST)
    {
        cmdfd = -1;
        return;
    }
    // O_RDWR: open never blocks and we never see EOF (we hold a write
    // end ourselves). O_NONBLOCK: reads never stall the game tick.
    cmdfd = open(path, O_RDWR | O_NONBLOCK);
    if (cmdfd < 0)
        cmdfd = -1;
    // Feed the recovered early write through the line assembler; a
    // trailing fragment stays in the assembler and completes when
    // its remainder arrives via the FIFO.
    if (early_len > 0 && cmdfd >= 0)
    {
        int i;
        for (i = 0; i < early_len; i++)
            cmd_feed_byte(early[i]);
    }
}

// Line protocol (no dropped commands, no reordering, no write-back):
// - Writers terminate every append with a newline, so the pipe only
//   ever holds complete lines, each delivered in a single write.
// - The reader's unit of work is the line: it reads one byte at a
//   time until the newline, and only then is the line consumed into
//   the queue. It never reads past a newline, so there is never an
//   unconsumed byte to put back -- bytes not yet read stay in the
//   pipe, in order, until their line is read.
// - Backpressure is simply not starting a new line while the queue
//   is full; the line waits in the pipe untouched.
// Because writers append whole newline-terminated lines atomically,
// a started line always has its newline already in the pipe. (If a
// writer ever broke the rule and the pipe ran dry mid-line, the
// partial bytes wait in the line assembler and the line resumes
// next tick -- still ahead of any later line, so order holds.)

static void cmd_ingest(void)
{
    // Ingest lines while the queue has room. A line is started only
    // when a slot is free for it (that slot is then spoken for:
    // nothing else pushes during ingest, so the newline's push
    // always succeeds). Reading stops exactly at each newline, and
    // stops entirely when the pipe runs dry (read fails) -- with a
    // line possibly mid-assembly in cmd_line, resumed next tick.
    while (cmd_q_count < CMD_QUEUE_MAX)
    {
        boolean line_done = false;
        boolean any_data = false;
        while (!line_done)
        {
            char c;
            ssize_t r = read(cmdfd, &c, 1);
            if (r <= 0)
                break; // pipe empty right now (EOF impossible: O_RDWR)
            any_data = true;
            cmd_feed_byte(c);
            if (c == '\n' || c == '\r')
                line_done = true;
        }
        if (!any_data)
            break; // nothing was available at all
        if (!line_done)
            break; // ran dry mid-line: resume it next tick
    }
}

// ------------------------------------------------------------------
// -rlenv decision points (agent/rl/SPEC.md). A decision is due
// when the driver is idle and the game is waiting on its next input:
// - EXPLORE: every tic (2026-11-15: the policy's input is per tic,
//   PRESS), unless a multi-tic command still runs -- a WAIT/turn/
//   survey gate or a WALK/GOTO/COLLECT -- and then on the tic it ends;
//   no queued command;
// - PLANNING / TARGETING / CONFIRM: waiting for planning input;
// - the player is dead, or the game is between levels.
// At a decision the engine publishes the frame, sends one "decision"
// STATE line, and blocks on the command pipe until a line arrives.
// ------------------------------------------------------------------
static void cmd_drain(void (*dispatch)(const char *));
static void cmd_dispatch(const char *cmd);
static int rl_last_decision_tic = 0;

static boolean rl_decision_due(void)
{
    player_t *pl = &players[consoleplayer];

    if (gamestate != GS_LEVEL)
        return true;
    // Nothing is drawn until the first level tic has run: the frame
    // published with a decision is the one rendered after the
    // previous tic.
    if (gametic < 1)
        return false;
    if (pl->mo == NULL || pl->playerstate == PST_DEAD || pl->health <= 0)
        return true;
    if (cmd_wait_tics > 0 || cmd_turn_tics_left > 0 || cmd_survey_log_pending)
        return false;
    // A GOTO walk withholds decisions again (2026-12-28, the user's): the
    // engine keeps real time under drive.py (-rlrealtime), so a lasting
    // command no longer runs unpaced. From 2026-12-27 until then decisions
    // kept coming, the policy's keys dropped:
    // if (T_InExplore())
    //     return !(T_WalkActive() || T_CollectActive());
    if (T_InExplore())
        return !(T_WalkActive() || T_GotoActive() || T_CollectActive());
    if ((turnctrl.state == TS_PLANNING || turnctrl.state == TS_TARGETING
         || turnctrl.state == TS_CONFIRM) && !turnctrl.executing)
        return true;
    return false;
}

// Called with the command queue empty. If a decision is due, publish
// it and block until the env sends the next line.
static void rl_decision_point(void)
{
    struct pollfd pfd;
    boolean paused = false;
    int n;

    if (!rl_decision_due())
        return;
    if (T_ForceMapDue())
        return;                     // the next tic renders the map, then publishes
    RL_PublishFrame();
    RL_EmitState("decision", gametic - rl_last_decision_tic);
    rl_fmap_frame = false;
    rl_last_decision_tic = gametic;
    RL_DecisionMade();
    RL_PaceWait(true, false);
    pfd.fd = cmdfd;
    pfd.events = POLLIN;
    while (cmd_q_count == 0)
    {
        pfd.revents = 0;
        // if (poll(&pfd, 1, -1) < 0 && errno != EINTR)   (sound played on through a wait, until 2026-12-06)
        n = poll(&pfd, 1, paused ? -1 : 100);
        if (n < 0 && errno != EINTR)
            break;
        if (n == 0)
        {
            I_PauseAudio(true);     // a consult wait: freeze sound and music with the game
            D_ReplayClockPause(1);  // and the replay's clock with them
            paused = true;
        }
        cmd_ingest();
    }
    if (paused)
    {
        I_PauseAudio(false);
        D_ReplayClockPause(0);
    }
    RL_PaceWait(false, paused);
}

// -rldrive: the same decision points, published without blocking -- the
// game keeps running in real time and the driver acts whenever its next
// command arrives. One decision per idle period, plus a fresh one when
// the game changes kind while idle (combat starts, the player dies, the
// level ends), so the driver always holds the screen it must act on.
// rl_published_kind is cleared whenever a command is dispatched.
static int rl_published_kind = -1;

static int rl_decision_kind(void)
{
    player_t *pl = &players[consoleplayer];

    if (gamestate != GS_LEVEL)
        return 1000 + (int) gamestate;
    if (pl->mo == NULL || pl->playerstate == PST_DEAD || pl->health <= 0)
        return 1;
    if (T_InExplore())
        return 0;
    return 10 + (int) turnctrl.state;
}

static void rl_decision_publish(void)
{
    int kind;

    if (!rl_decision_due())
        return;
    kind = rl_decision_kind();
    if (kind == rl_published_kind)
        return;
    if (T_ForceMapDue())
        return;                     // the next tic renders the map, then publishes
    RL_PublishFrame();
    RL_EmitState("decision", gametic - rl_last_decision_tic);
    rl_fmap_frame = false;
    rl_last_decision_tic = gametic;
    RL_DecisionMade();
    rl_published_kind = kind;
}

// Driver step for game states without T_Ticker (intermission,
// finale) under -rlenv, so LOAD and QUIT still work between levels.
void T_DriverTick(void)
{
    if (rldrive)
        cmd_drain(cmd_dispatch);
}

// Per-tick driver step: read complete lines from the FIFO into the
// in-memory queue (see the line protocol above), then execute
// exactly ONE queued command. One per tick lets the world respond
// between commands, the way it responds between key presses.
static void cmd_drain(void (*dispatch)(const char *))
{
    if (cmdfd == -2)
        cmd_init();
    if (cmdfd < 0)
        return;

    cmd_ingest();

    // Async screenshot drain: print a pending SURVEY log line once
    // its frames are actually on disk. Ingest above already ran,
    // so holding dispatch here loses no command -- lines keep
    // accumulating in cmd_queue until the drain finishes.
    if (cmd_survey_log_pending)
    {
        if (V_ScreenshotQueueEmpty())
        {
            if (cmd_survey_log_interrupted)
            {
                if (cmd_survey_log_count > 0)
                    printf("[SURVEY] interrupted by combat: frames dumped %d (partial sweep, stem doomshots/survey_%s_NN_AAAdeg.png, first doomshots/survey_%s_01_%03ddeg.png last doomshots/survey_%s_%02d_%03ddeg.png)\n",
                           cmd_survey_log_count, cmd_survey_log_ts,
                           cmd_survey_log_ts, cmd_survey_log_first_deg,
                           cmd_survey_log_ts, cmd_survey_log_count, cmd_survey_log_last_deg);
                else
                    printf("[SURVEY] interrupted by combat: frames dumped 0 (partial sweep, stem doomshots/survey_%s_NN_AAAdeg.png, no frames dumped)\n",
                           cmd_survey_log_ts);
            }
            else
            {
                printf("[TURN] done\n");
                printf("[SURVEY] frames: %d pattern doomshots/survey_%s_NN_AAAdeg.png first doomshots/survey_%s_01_%03ddeg.png last doomshots/survey_%s_%02d_%03ddeg.png\n",
                       cmd_survey_log_count, cmd_survey_log_ts,
                       cmd_survey_log_ts, cmd_survey_log_first_deg,
                       cmd_survey_log_ts, cmd_survey_log_count, cmd_survey_log_last_deg);
            }
            cmd_survey_log_pending = false;
        }
        else if (!cmd_survey_log_interrupted)
        {
            // Full sweep's frames still draining: hold dispatch.
            return;
        }
        // Interrupted + still draining: fall through -- combat
        // commands must never wait on a screenshot drain.
    }

    // Smooth-turn gate: while a TURNL/TURNR animation runs, step
    // the facing per tick (CMD_TURN_STEP, or CMD_SURVEY_STEP
    // for a survey) and dispatch NOTHING
    // else, so the turn completes before the next command runs.
    if (cmd_turn_tics_left > 0)
    {
        player_t *pl = &players[consoleplayer];
        if (cmd_turn_is_survey && !T_InExplore())
        {
            // Combat interrupted the sweep (2026-10-26):
            // the gate's "atomic" property only blocks FIFO
            // dispatch -- it must never delay or block a combat
            // entry, and turning must not continue inside combat
            // mode as if it were still explore. Stop where we
            // are: facing does NOT return to start. Frames dumped
            // so far stay on disk as a valid partial set; the
            // log says so explicitly, so the worker never expects
            // 36 frames or treats this as a complete 360 sweep.
            // (No [TURN] done: the turn did not complete.)
            // Async: do NOT print yet -- the partial frames may
            // still be queued. Snapshot + print on drain (above);
            // dispatch is never held for an interrupt.
            cmd_survey_log_pending = true;
            cmd_survey_log_interrupted = true;
            snprintf(cmd_survey_log_ts, sizeof(cmd_survey_log_ts),
                     "%s", cmd_survey_ts);
            cmd_survey_log_count = cmd_survey_frame;
            cmd_survey_log_first_deg = cmd_survey_first_deg;
            cmd_survey_log_last_deg = cmd_survey_last_deg;
            cmd_turn_tics_left = 0;
            cmd_turn_is_survey = false;
            return;
        }
        if (pl->mo != NULL)
            pl->mo->angle += cmd_turn_dir *
                (cmd_turn_is_survey ? CMD_SURVEY_STEP : CMD_TURN_STEP);
        cmd_turn_tics_left--;
        if (cmd_turn_is_survey)
        {
            // SURVEY v2 frame dump: one screenshot per step, in
            // rotation order. The named capture runs on the NEXT
            // tick's gameaction switch, after the new view renders,
            // so frame NN shows the view after step NN.
            char fname[256];
            int survey_deg;
            cmd_survey_frame++;
            // Absolute facing at dump time, in degrees (game angle
            // convention: left turns increase it, survey steps +10).
            // Frame NN shows the view after step NN, so frame 01 is
            // 10 degrees left of the sweep's start facing and frame
            // 36 returns to it.
            survey_deg = (int)((pl->mo->angle >> ANGLETOFINESHIFT) * 360 / 8192);
            if (cmd_survey_frame == 1)
                cmd_survey_first_deg = survey_deg;
            cmd_survey_last_deg = survey_deg;
            snprintf(fname, sizeof(fname),
                     "doomshots/survey_%s_%02d_%03ddeg.png",
                     cmd_survey_ts, cmd_survey_frame, survey_deg);
            G_ScreenShotFile(fname);
        }
        if (cmd_turn_tics_left == 0)
        {
            if (cmd_turn_is_survey)
            {
                // Async: the last step's screenshot was only
                // REQUESTED (queued); the [SURVEY] frames line must
                // wait until the queue drains, so snapshot + defer
                // to the drain check above. [TURN] done rides with
                // it (the turn is not "done" for the worker until
                // its frames are reviewable). Dispatch holds until
                // then (see the drain check).
                cmd_survey_log_pending = true;
                cmd_survey_log_interrupted = false;
                snprintf(cmd_survey_log_ts, sizeof(cmd_survey_log_ts),
                         "%s", cmd_survey_ts);
                cmd_survey_log_count = cmd_survey_frame;
                cmd_survey_log_first_deg = cmd_survey_first_deg;
                cmd_survey_log_last_deg = cmd_survey_last_deg;
                cmd_turn_is_survey = false;
            }
            else
                printf("[TURN] done\n");
        }
        return;
    }

    // WAIT gate: a dispatched WAIT holds every later command —
    // diagnostics too — until the beat elapses. The screenshot in
    // a USE, WAIT, SCREENSHOT sequence must show the door AFTER
    // the wait, not before it.
    if (cmd_wait_tics > 0)
    {
        cmd_wait_tics--;
        if (cmd_wait_tics == 0)
        {
            printf("[WAIT] elapsed\n");
            fflush(stdout);
        }
        return;
    }

    if (rlenv && cmd_q_count == 0)
        rl_decision_point();
    else if (rldrive && cmd_q_count == 0)
        rl_decision_publish();

    if (cmd_q_count > 0)
    {
        // While the COLLECT autonomous walk is running, gameplay input
        // is blocked: queued commands wait and execute once the walk
        // finishes (picked up, unreachable, timeout, or combat).
        // Diagnostic commands (SCREENSHOT/REPLAY/etc.) pass through so
        // the driver keeps its eyes during the walk.
        if (T_CollectActive() && T_InExplore()
            && !cmd_is_diagnostic(cmd_queue[cmd_q_head]))
            return;
        dispatch(cmd_queue[cmd_q_head]);
        rl_published_kind = -1;   // -rldrive: the next decision is new
        cmd_q_head = (cmd_q_head + 1) % CMD_QUEUE_MAX;
        cmd_q_count--;
    }
}

// ------------------------------------------------------------------
// SNAP_WALL: face the nearest wall head-on (2026-11-01).
// GOTO arrival facing is the last path direction and TURNL/TURNR
// move in 45-degree steps, so neither can guarantee the agent faces
// a mechanism's face normal before USE -- and a USE ray 180 degrees
// off hits the wall behind, not the mechanism. SNAP_WALL removes the
// lottery: it finds the closest linedef to the player and faces
// the opposite of the line normal pointing toward the player --
// that is, toward the closest point on the line, head-on. (The
// normal itself points from the line toward the player, so facing
// along it looks AWAY from the wall; the original code did exactly
// that, and every SNAP_WALL+USE rayed backward. Fixed 2026-11-01.)
// It does NOT identify the wall as the mechanism -- plain
// wall sections carry no engine property that says "mechanism".
// Procedure: WALK until blocked (flush, so the nearest line is the
// face you are against), SNAP_WALL, USE.
// ------------------------------------------------------------------

// Report state for the USE ray probe below: what the 64-unit USE
// ray would first meet, so the log says what actually happened
// instead of claiming a line was used.
static int use_ray_line = -1;
static int use_ray_special = 0;
static int use_ray_dist = 0;
static int use_ray_hit = 0; // 0 = nothing in range, 1 = special line, 2 = solid wall

// Traverse callback mirroring P_UseLines: a special line is what USE
// would act on; a solid non-special line stops the ray with nothing
// activated; an opening is traced through.
static boolean T_UseRayTraverse(intercept_t *in)
{
    line_t *li;

    if (!in->isaline)
        return true;
    li = in->d.line;
    if (li->special)
    {
        use_ray_line = (int)(li - lines);
        use_ray_special = li->special;
        use_ray_dist = (int)(FixedMul(in->frac, USERANGE) >> FRACBITS);
        use_ray_hit = 1;
        return false;
    }
    P_LineOpening(li);
    if (openrange <= 0)
    {
        use_ray_line = (int)(li - lines);
        use_ray_special = 0;
        use_ray_dist = (int)(FixedMul(in->frac, USERANGE) >> FRACBITS);
        use_ray_hit = 2;
        return false;
    }
    return true;
}

#if 0 // SNAP_WALL's, removed 2026-12-03
static void T_SnapToNearestWall(void)
{
    player_t *pl = &players[consoleplayer];
    mobj_t *mo;
    double px, py, best2;
    int i, bestline;
    double bx1, by1, bx2, by2, bcx, bcy;

    if (pl->mo == NULL)
        return;
    mo = pl->mo;
    px = (double)(mo->x >> FRACBITS);
    py = (double)(mo->y >> FRACBITS);
    best2 = 1e30;
    bestline = -1;
    bx1 = by1 = bx2 = by2 = bcx = bcy = 0.0;
    for (i = 0; i < numlines; i++)
    {
        double x1 = (double)(lines[i].v1->x >> FRACBITS);
        double y1 = (double)(lines[i].v1->y >> FRACBITS);
        double x2 = (double)(lines[i].v2->x >> FRACBITS);
        double y2 = (double)(lines[i].v2->y >> FRACBITS);
        double dx = x2 - x1, dy = y2 - y1;
        double d2 = dx * dx + dy * dy;
        double tt, ccx, ccy, ddx, ddy, dist2;
        if (d2 <= 0.0)
            continue;
        tt = ((px - x1) * dx + (py - y1) * dy) / d2;
        if (tt < 0.0)
            tt = 0.0;
        if (tt > 1.0)
            tt = 1.0;
        ccx = x1 + tt * dx;
        ccy = y1 + tt * dy;
        ddx = px - ccx;
        ddy = py - ccy;
        dist2 = ddx * ddx + ddy * ddy;
        if (dist2 < best2)
        {
            best2 = dist2;
            bestline = i;
            bx1 = x1;
            by1 = y1;
            bx2 = x2;
            by2 = y2;
            bcx = ccx;
            bcy = ccy;
        }
    }
    if (bestline < 0)
    {
        return;
    }
    {
        // Line normal, then face the wall with it: the raw normal
        // (-dy, dx) points to one side of the line. Pick the side
        // OPPOSITE the player -- the normal pointing from the player
        // toward the line -- so facing along it looks at the wall.
        // (The old code picked the player side, which faces away
        // from the wall and sent every USE ray backward.)
        double ldx = bx2 - bx1, ldy = by2 - by1;
        double m = ldx >= 0.0 ? ldx : -ldx;
        double m2 = ldy >= 0.0 ? ldy : -ldy;
        double nx, ny, dot;
        fixed_t tx, ty;
        angle_t snap;
        if (m2 > m)
            m = m2;
        if (m <= 0.0)
        {
            return;
        }
        nx = -ldy / m * 64.0;
        ny = ldx / m * 64.0;
        dot = nx * (px - bcx) + ny * (py - bcy);
        if (dot > 0.0)
        {
            nx = -nx;
            ny = -ny;
        }
        tx = mo->x + (fixed_t)(nx * FRACUNIT);
        ty = mo->y + (fixed_t)(ny * FRACUNIT);
        snap = R_PointToAngle2(mo->x, mo->y, tx, ty);
        mo->angle = snap;
        // Status message like the other driver commands (2026-11-07):
        // the snap used to be silent on success, so the log showed
        // the agent sent SNAP_WALL but never whether it squared up
        // or what it faced. Report the line and the new facing
        // (same units as the [TURN] angle= field).
        printf("[SNAP_WALL] snapped to line %d, facing %u\n",
               bestline, (unsigned)(snap >> 24));
    }
}

#endif
// Dispatch a single driver command line from the FIFO (2026-11-15):
// commands joined with ';' all run in this tic, in order, with no gate
// between them ("PRESS W; PRESS A; USE": run, strafe and use on one
// tic). Separate lines still run one per tic, so a USE, WAIT, GOTO
// batch keeps its spacing. Per line, not per command: the forced-map
// count (once, by the line's first command) and the PRESS key release
// (any gameplay line starts from nothing held).
static void cmd_dispatch_one(const char *cmd);

// The CMD echo for a command the policy also sees in production
// (WAYPOINT, MAPSHOT; 2026-11-18): under -rlenv too, where the general
// echo is off, so training shows what -rldrive shows.
static void T_EchoUnderRlenv(const char *cmd)
{
    static char msg[96];
    if (!rlenv)
        return;
    M_snprintf(msg, sizeof(msg), "CMD %s", cmd);
    players[consoleplayer].message = msg;
}

static void cmd_dispatch(const char *line)
{
    char buf[CMD_LINE_MAX];
    char *part, *next;

    T_ForceMapParse();
    T_ForceMapNoteCommand(line);
    if (!cmd_is_diagnostic(line))
        T_PressRelease();
    M_StringCopy(buf, line, sizeof(buf));
    for (part = buf; part != NULL; part = next)
    {
        char *end;
        next = strchr(part, ';');
        if (next != NULL)
            *next++ = '\0';
        while (*part == ' ' || *part == '\t')
            part++;
        end = part + strlen(part);
        while (end > part && (end[-1] == ' ' || end[-1] == '\t'))
            *--end = '\0';
        // Empty pieces (";;", a trailing ';') are skipped; an empty
        // line still dispatches as before.
        if (*part != '\0' || (part == buf && next == NULL))
            cmd_dispatch_one(part);
    }
}

// One driver command.
static void cmd_dispatch_one(const char *cmd)
{
    // Any driver command counts as activity for the idle Zug Zug timer.
    {
        D_UINoteActivity();
    }
    // Log every command with the current mode for debugging.
    {
        const char *mode_str = "UNKNOWN";
        if (T_InExplore())
            mode_str = "EXPLORE";
        else if (turnctrl.state == TS_PLANNING)
            mode_str = "PLANNING";
        else if (turnctrl.state == TS_PULSE)
            mode_str = "PULSE";
        else if (turnctrl.state == TS_TARGETING)
            mode_str = "TARGETING";
        else if (turnctrl.state == TS_CONFIRM)
            mode_str = "CONFIRM";
        else if (turnctrl.state == TS_REACTION)
            mode_str = "REACTION";
        else if (turnctrl.state == TS_OFF)
            mode_str = "OFF";
        // PRESS comes every tic: no log line (it would flood the log).
        if (!T_IsPress(cmd))
            printf("[CMD] %s (mode=%s)\n", cmd, mode_str);
    }
    // Show the executed command as an on-screen status message
    // (2026-10-24): the vanilla message pipeline -- HU_Ticker
    // picks plyr->message up next tic and shows it for HU_MSGTIMEOUT
    // (4 s), so the command is visible in screenshots and replay
    // segments, not just the log. Static buffer: the pointer must
    // stay valid until HU_Ticker consumes it. Every executed
    // command shows, diagnostics included; WAIT-held commands show
    // only when they actually execute.
    // Not under -rlenv: the echo would put the policy's last action
    // into its own observation and churn the HUD message line.
    if (cmd[0] != '\0' && !rlenv && !T_IsPress(cmd))
    {
        static char cmd_msg[96];
        M_snprintf(cmd_msg, sizeof(cmd_msg), "CMD %s", cmd);
        players[consoleplayer].message = cmd_msg;
    }
#if 0 // removed 2026-12-03 (the user): the VLM only sets waypoints, the policy moves
    if (!strcmp(cmd, "ATTACK"))
    {
        T_StartCtrlTargeting();
        T_ConfirmCtrlTarget();
    }
    else if (!strcmp(cmd, "UNDO"))
    {
        // Backspace parity (2026-10-23): remove the last
        // queued action and refund its TP. The standing rule is
        // that the driver supports whatever the keyboard supports;
        // UNDO was keyboard-only until now.
        T_DoUndoQueue();
    }
    else if (!strcmp(cmd, "END"))
        T_DoEndTurn();
    else if (!strncmp(cmd, "WALK", 4) && (cmd[4] == '\0' || cmd[4] == ' '))
    {
        // Persistent walk: keep moving forward until enemy nearby,
        // loot nearby, combat starts, or blocked. The worker sends WALK
        // once; the game handles the rest. A manual WALK cancels GOTO.
        // (Also cancels any active walk and restarts it.)
        // WALK <angle>: turn by that relative angle first
        // (-90..+90 degrees; negative turns left, positive turns
        // right), then walk forward a small fixed distance instead
        // of until a stop condition (2026-10-23).
        int deg;
        if (sscanf(cmd + 4, "%d", &deg) == 1)
            T_WalkStartStep(deg);
        else if (cmd[4] == '\0')
            T_WalkStart();
        else
            printf("[WALK] usage: WALK [angle_degrees]\n");
    }
#endif
    if (!strcmp(cmd, "USE"))
    {
        // Use the line in front of the player (door, switch) — the
        // same P_UseLines the spacebar and the TA_USE turn action run.
        // Explore mode only: turn mode already has USE as a queued
        // action, and firing it immediately there would bypass the
        // queue. This is the farm's door opener (added 2026-10-20 at
        // The user's order; the driver had no USE handler before, so
        // workers could never open doors in explore mode).
        // Truthful ray report (2026-11-01): the old print
        // claimed a line was used even when the ray hit nothing or
        // a plain wall, so "USE-responsive" proved nothing. Trace
        // the same 64-unit ray first and report what it meets; then
        // run P_UseLines itself. A ray that hits a solid wall with
        // no special, or nothing within 64, is a void attempt.
        player_t *pl = &players[consoleplayer];
        if (T_InExplore() && pl->mo != NULL && pl->health > 0)
        {
            int angle;
            fixed_t x1, y1, x2, y2;
            use_ray_line = -1;
            use_ray_special = 0;
            use_ray_dist = 0;
            use_ray_hit = 0;
            angle = pl->mo->angle >> ANGLETOFINESHIFT;
            x1 = pl->mo->x;
            y1 = pl->mo->y;
            x2 = x1 + (USERANGE>>FRACBITS)*finecosine[angle];
            y2 = y1 + (USERANGE>>FRACBITS)*finesine[angle];
            P_PathTraverse(x1, y1, x2, y2, PT_ADDLINES,
                           T_UseRayTraverse);
            if (use_ray_hit == 1)
                printf("[USE] ray hit line %d special %d dist %d\n",
                       use_ray_line, use_ray_special, use_ray_dist);
            else if (use_ray_hit == 2)
                printf("[USE] ray hit solid wall line %d dist %d (no special)\n",
                       use_ray_line, use_ray_dist);
            else
                printf("[USE] ray hit nothing within 64\n");
            P_UseLines(pl);
        }
        else
            printf("[USE] ignored (explore mode only)\n");
    }
#if 0 // removed 2026-12-03 (the user): the VLM only sets waypoints, the policy moves
    else if (!strcmp(cmd, "SNAP_WALL"))
    {
        // Face the nearest wall head-on (2026-11-01): snap
        // facing to point at the closest point on the closest
        // linedef. Explore mode only, like USE: this is
        // the trial procedure's squaring step. Send SNAP_WALL after the
        // flush WALK and before USE; unlike TURNL/TURNR (45-degree
        // steps) and GOTO arrival facing (last path direction), the
        // snap is exact, so the following USE ray runs along the
        // wall normal. It does not identify the wall as the
        // mechanism -- that stays a screenshot check.
        player_t *pl = &players[consoleplayer];
        if (T_InExplore() && pl->mo != NULL && pl->health > 0)
            T_SnapToNearestWall();
        else
            printf("[SNAP_WALL] ignored (explore mode only)\n");
    }
#endif
    // WAIT back (2026-12-28, the user's): the engine keeps real time under
    // drive.py now (-rlrealtime), so its beat lasts its 2 s there too.
    else if (!strcmp(cmd, "WAIT"))
    {
        // Hold all later commands for one fixed beat while the
        // world keeps ticking (2026-10-22): doors open over
        // seconds and don't stay open, so crossing one is a batched
        // sequence — USE, WAIT, GOTO — with no vision round-trip in
        // between. First encounter with a door: USE, WAIT, SCREENSHOT
        // to confirm by vision that it opened. No argument: the beat
        // is fixed (no scalar input); send WAIT again to wait longer.
        cmd_wait_tics += CMD_WAIT_TICS;
        if (cmd_wait_tics > CMD_WAIT_MAX)
            cmd_wait_tics = CMD_WAIT_MAX;
        printf("[WAIT] holding %d tics\n", cmd_wait_tics);
        fflush(stdout);
    }
    // GOTO back (2026-12-26, the user's): straight lines through the VLM's
    // points, for crossings the policy's drift falls off.
    else if (!strncmp(cmd, "GOTO", 4))
    {
        // GOTO x y: move to ABSOLUTE map coordinates (explore mode
        // only) -- the user, 2026-10-22: no facing-relative form. The
        // coordinates an agent may use are the ones the game itself
        // stamps in the log (its own position trail, corpse and loot
        // positions it has seen stamped). The game pathfinds there
        // and walks the path over multiple tics. A new GOTO overrides.
        // GOTO x1 y1 x2 y2 ... (2026-12-26, the user's): straight lines
        // through the points, no pathfinding (T_GotoPoints); the policy
        // has no input until the walk ends.
        player_t *pl = &players[consoleplayer];
#if 0   // until 2026-12-26: one point, pathfound (T_GotoStart)
        if (pl->mo != NULL && T_InExplore())
        {
            int x, y;
            if (sscanf(cmd + 4, "%d %d", &x, &y) == 2)
            {
                T_GotoStart((fixed_t)x * FRACUNIT, (fixed_t)y * FRACUNIT);
            }
            else
            {
                printf("[GOTO] usage: GOTO x y (absolute map coordinates)\n");
            }
        }
#endif
        if (pl->mo != NULL && T_InExplore())
        {
            int xs[64], ys[64], n = 0, used;
            const char *p = cmd + 4;
            while (n < 64 && sscanf(p, "%d %d%n", &xs[n], &ys[n], &used) == 2)
            {
                n++;
                p += used;
            }
            if (n > 0)
                T_GotoPoints(xs, ys, n);
            else
                printf("[GOTO] usage: GOTO x1 y1 [x2 y2 ...] (absolute map coordinates)\n");
        }
        else
        {
            printf("[GOTO] blocked: explore mode only\n");
        }
    }
#if 0 // removed 2026-12-03 (the user): the VLM only sets waypoints, the policy moves
    else if (!strcmp(cmd, "TURNL"))
    {
        player_t *pl = &players[consoleplayer];
        if (pl->mo != NULL && T_Active())
        {
            // Start a smooth turn: the facing steps 5 degrees per
            // tick in cmd_drain until the full 45 degrees lands.
            cmd_turn_tics_left = CMD_TURN_TICS;
            cmd_turn_dir = +1;
        }
    }
    else if (!strcmp(cmd, "TURNR"))
    {
        player_t *pl = &players[consoleplayer];
        if (pl->mo != NULL && T_Active())
        {
            cmd_turn_tics_left = CMD_TURN_TICS;
            cmd_turn_dir = -1;
        }
    }
#endif
    else if (T_IsPress(cmd))
    {
        // PRESS <keys>: the keys held for the next tic (see
        // T_DriverPress). Explore only; a press cancels a running
        // WALK / GOTO, the way a key press takes the player back --
        // only a running one: cancelling a GOTO zeroes the momentum,
        // which on every tic would pin the player in place.
        player_t *pl = &players[consoleplayer];
        if (T_InExplore() && pl->mo != NULL && pl->health > 0)
        {
            if (T_WalkActive())
                T_WalkCancel();
            if (T_GotoActive())
                T_GotoCancel();
            T_PressAdd(cmd + 5);
#if 0       // 2026-12-27 to 12-28: a GOTO walk dropped the policy's keys
            if (!T_GotoActive())
                T_PressAdd(cmd + 5);
#endif
        }
        else if (gamestate == GS_INTERMISSION)
            T_PressAdd(cmd + 5);    // fire skips it (T_DriverPress, 2026-12-09)
    }
    else if (!strcmp(cmd, "SURVEY"))
    {
        // Full 360-degree survey spin (2026-10-26): reuse
        // the smooth-turn gate -- 36 tics at 10 degrees per tic,
        // left -- so the sweep is atomic (no FIFO round-trips
        // between steps). Explore mode only, like USE: a survey
        // spin is an explore observation, not a combat action.
        // v2: stamp the shared timestamp stem for this sweep's
        // 36 frame dumps (see the gate above).
        player_t *pl = &players[consoleplayer];
        if (T_InExplore() && pl->mo != NULL && pl->health > 0)
        {
            time_t now = time(NULL);
            struct tm *tm = localtime(&now);
            snprintf(cmd_survey_ts, sizeof(cmd_survey_ts),
                     "%04d%02d%02d_%02d%02d%02d",
                     tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
                     tm->tm_hour, tm->tm_min, tm->tm_sec);
            cmd_survey_frame = 0;
            cmd_survey_first_deg = 0;
            cmd_survey_last_deg = 0;
            cmd_turn_is_survey = true;
            cmd_turn_tics_left = CMD_SURVEY_TICS;
            cmd_turn_dir = +1;
        }
        else
            printf("[SURVEY] ignored (explore mode only)\n");
    }
#if 0 // COLLECT, removed 2026-12-03 (the user): pickups are walked over
    else if (!strcmp(cmd, "COLLECT"))
    {
        T_DoCollect();
    }
#endif
#if 0 // removed 2026-12-03 (the user): the VLM only sets waypoints, the policy moves
    else if (!strcmp(cmd, "MOVE_FWD"))
    {
        // Combat movement: step forward (1 TP). Works in combat.
        T_DoMove(0);
    }
    else if (!strcmp(cmd, "MOVE_BACK"))
    {
        // Combat movement: step back (1 TP). Works in combat.
        // Kiting: back away from melee attackers.
        T_DoMove(2);
    }
    else if (!strcmp(cmd, "STRAFE_L") || !strcmp(cmd, "STRAFE_R"))
    {
        // Combat movement: strafe (1 TP). Works in combat.
        // -rlenv in explore (SPEC.md §4): a fixed sideways step
        // without turning, like WALK <angle>, instead of queueing a
        // TP-costing combat move that only previews until END TURN.
        boolean left = !strcmp(cmd, "STRAFE_L");
        if (rlenv && T_InExplore())
            T_WalkStartStrafe(left ? -1 : 1);
        else
            T_DoMove(left ? 3 : 1);
    }
#endif
    else if (!strcmp(cmd, "RESPAWN"))
    {
        // Manual respawn after death (requires confirmation).
        // Player stays dead at 0% until this is sent.
        if (P_DoCorpseRespawn())
        {
            printf("[AGENT] RESPAWN confirmed - player reborn\n");
            RL_LogCorpses();    // where its gear now lies (2026-12-28)
        }
        else
            printf("[AGENT] RESPAWN failed - no dead player found (pending_corpse=%p, playerstate=%d)\n",
                   (void *) pending_corpse, players[consoleplayer].playerstate);
    }
    else if (!strcmp(cmd, "SCREENSHOT"))
    {
        G_ScreenShot(true);
    }
    else if (!strcmp(cmd, "CAPTURE"))
    {
        // Dedicated capture: 15s replay video + screenshot in one command.
        // Saves the replay FIRST, before the screenshot, so no screenshot
        // message text can land in the replay buffer and appear in the video.
        {
            char filename[256];
            D_ReplayNextFilename(filename, sizeof(filename));
            if (D_ReplaySaveMP4(filename) == 0)
            {
                printf("[CAPTURE] video: %s\n", filename);
            }
        }
        G_ScreenShot(true);
        printf("[CAPTURE] screenshot taken\n");
    }
    else if (!strcmp(cmd, "INVENTORY"))
    {
        if (D_UIIsOpen())
            D_UIClose();
        else
        {
            D_UIOpen();
            D_DumpEquippedGear();   // the equipped set, its STR needs and the totals, for the VLM (2026-12-08)
            fflush(stdout);
        }
    }
    else if (!strncmp(cmd, "INSPECT ", 8))
    {
        // INSPECT <slot|backpack_index>: dump one item's stats and
        // modifiers to the game log as [INSPECT] lines and show its
        // page on screen. Slot names: HELM, ARMOR, WEAPON, SHIELD,
        // RING1, RING2, AMULET, BOOTS, GLOVES, BELT, CLIPS. A numeric
        // argument is a flat backpack index. Only works while the
        // inventory is open.
        player_t *pl = &players[consoleplayer];
        const char *arg = cmd + 8;
        int bpi;
        while (*arg == ' ')
            arg++;
        if (!D_UIIsOpen())
        {
            printf("[INSPECT] ignored (inventory closed)\n");
        }
        else if (sscanf(arg, "%d", &bpi) == 1)
        {
            // Numeric: flat backpack index.
            int id;
            char label[32];
            if (bpi < 0 || bpi >= D_BACKPACK_MAX)
            {
                printf("[INSPECT] backpack %d: (bad index)\n", bpi);
            }
            else
            {
                id = pl->diablo_backpack[bpi];
                snprintf(label, sizeof(label), "backpack %d", bpi);
                if (id == D_NOITEM)
                    printf("[INSPECT] %s: (empty)\n", label);
                else
                {
                    D_DumpItem(id, pl->diablo_backpack_dur[bpi], false, label);
                    D_UISelectBackpack(bpi);
                }
            }
        }
        else
        {
            // Slot name.
            static const char *slotnames[NUM_ESLOTS] =
            {
                "HELM", "ARMOR", "WEAPON", "SHIELD", "RING1", "RING2",
                "AMULET", "BOOTS", "GLOVES", "BELT", "CLIPS"
            };
            int slot = -1;
            int i;
            for (i = 0; i < NUM_ESLOTS; i++)
            {
                if (!strcmp(arg, slotnames[i]))
                {
                    slot = i;
                    break;
                }
            }
            if (slot < 0)
            {
                printf("[INSPECT] unknown slot '%s'\n", arg);
            }
            else
            {
                int id = pl->diablo_equipped[slot];
                if (id == D_NOITEM)
                    printf("[INSPECT] %s: (empty)\n", slotnames[slot]);
                else
                {
                    boolean disabled = D_EquippedSlotStrDisabled((struct player_s *)pl, slot);
                    D_DumpItem(id, pl->diablo_equipped_dur[slot], disabled, slotnames[slot]);
                    D_UISelectSlot(slot);
                }
            }
        }
        printf("[INSPECT] gear STR %d (the equipped, enabled items' total; a requirement above it disables the item)\n",
               D_Stat((struct player_s *) pl, DSTAT_STR));
        fflush(stdout);   // the driver reads the [INSPECT] lines for the VLM's next consult (2026-12-03)
    }
    else if (!strcmp(cmd, "KEYS"))
    {
        // Log which keycards the player possesses (for door/key logic).
        player_t *pl = &players[consoleplayer];
        printf("[KEYS] red=%d blue=%d yellow=%d\n",
               pl->cards[it_redcard] || pl->cards[it_redskull],
               pl->cards[it_bluecard] || pl->cards[it_blueskull],
               pl->cards[it_yellowcard] || pl->cards[it_yellowskull]);
    }
    else if (!strcmp(cmd, "MAP") || !strncmp(cmd, "MAP ", 4))
    {
        // MAP [tics]: open the automap like Tab (am_map.c's
        // AM_Responder: AM_Start and the 3D view off) for <tics> game
        // tics (default T_MAP_SHOW_TICS, 0.5 s; clamped to
        // 1..T_MAP_MAX_TICS), then T_MapTick closes it; MAP (with or
        // without tics) while it is open closes it at once. Explore mode
        // only -- combat hides the map on entry (T_EnterCombat), so in
        // combat MAP does nothing.
        int show = T_MAP_SHOW_TICS;
        if (cmd[3] == ' ' && sscanf(cmd + 4, "%d", &show) == 1)
        {
            if (show < 1)
                show = 1;
            if (show > T_MAP_MAX_TICS)
                show = T_MAP_MAX_TICS;
        }
        if (!T_InExplore())
        {
            printf("[MAP] blocked: explore mode only\n");
        }
        else if (!automapactive)
        {
            AM_Start();
            viewactive = false;
            t_map_close_tic = gametic + show;
            printf("[MAP] automap on (closes in %d tics)\n", show);
        }
        else
        {
            T_MapClose();
            printf("[MAP] automap off\n");
        }
    }
    else if (!strcmp(cmd, "MAPSHOT"))
    {
        // MAPSHOT (2026-11-18): the automap drawn into the frame buffer
        // and saved as a PNG within this tic, then closed again; the 3D
        // view is drawn over it before the frame is shown or published,
        // so the screen never shows the map. It is zoomed to fit the
        // player's sector and shows the WAYPOINT. The mapshot event
        // carries the file and what turns a pixel into map coordinates.
        mobj_t *mo = players[consoleplayer].mo;
        T_EchoUnderRlenv(cmd);
        if (gamestate != GS_LEVEL || mo == NULL)
        {
            printf("[MAPSHOT] blocked: not in a level\n");
        }
        else
        {
            boolean was_open = automapactive;
            char name[128];
            double x0, y0, upp, rot, rcx, rcy;
            int w, h;
            time_t now = time(NULL);
            struct tm *tm = localtime(&now);

            fixed_t scale;

            if (!was_open)
                AM_Start();
            scale = AM_GetScale();
            AM_ZoomToSector();       // the player's sector fills the shot
            AM_Drawer();
            D_EnsureDoomshotsDir();
            snprintf(name, sizeof(name), "doomshots/mapshot_%04d%02d%02d_%02d%02d%02d_%d.png",
                     tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
                     tm->tm_hour, tm->tm_min, tm->tm_sec, gametic);
            // V_ScreenShotFile(name);   (stretched to 1600x1200 by aspect_ratio_correct, before 2026-12-09)
            V_ScreenShotFileNative(name);
            AM_ViewInfo(&x0, &y0, &upp, &w, &h);
            AM_ViewRotation(&rot, &rcx, &rcy);
            AM_SetScale(scale);      // Tab's map keeps its own zoom
            if (!was_open)
                AM_Stop();
            printf("[MAPSHOT] %s\n", name);
            // The overview (2026-12-20, the user's): the mapshot's scale (north up, 2026-12-30) on a
            // canvas grown to every seen wall, at most 4096 pixels a side (AM_DrawOverview),
            // written now; "overview" in the event.
            {
                char oname[160] = "";
                double ox0 = 0, oy0 = 0, oupp = 0;
                int ow = 0, oh = 0;
#ifdef HAVE_LIBPNG
                pixel_t *ob = AM_DrawOverview(upp, 4096, &ow, &oh, &ox0, &oy0, &oupp);
                if (ob != NULL)
                {
                    snprintf(oname, sizeof(oname), "doomshots/overview_%04d%02d%02d_%02d%02d%02d_%d.png",
                             tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
                             tm->tm_hour, tm->tm_min, tm->tm_sec, gametic);
                    if (V_WritePNG(oname, ob, ow, oh, W_CacheLumpName(DEH_String("PLAYPAL"), PU_CACHE), 1, 1) != 0)
                        oname[0] = '\0';
                    free(ob);
                }
#endif
                RL_Emit("{\"event\":\"mapshot\",\"file\":\"%s\",\"gametic\":%d,"
                        "\"x0\":%.3f,\"y0\":%.3f,\"upp\":%.5f,\"w\":%d,\"h\":%d,"
                        "\"rot\":%.3f,\"cx\":%.3f,\"cy\":%.3f,"
                        "\"x\":%d,\"y\":%d,\"angle\":%d,"
                        "\"overview\":\"%s\",\"ox0\":%.3f,\"oy0\":%.3f,\"oupp\":%.5f,\"ow\":%d,\"oh\":%d}",
                        name, gametic, x0, y0, upp, w, h, rot, rcx, rcy,
                        mo->x >> FRACBITS, mo->y >> FRACBITS,
                        (int) ((double) mo->angle * 360.0 / 4294967296.0),
                        oname, ox0, oy0, oupp, ow, oh);
            }
        }
    }
    else if (!strcmp(cmd, "CONSULT_ON_ARRIVE") || !strncmp(cmd, "CONSULT_ON_ARRIVE ", 18))
    {
        // CONSULT_ON_ARRIVE x y <side> (2026-12-30): arm the arrival check
        // (RL_ArriveSet); alone, clear it.
        int x, y;
        char side[16];
        if (cmd[17] == '\0')
        {
            RL_ArriveClear();
            printf("[ARRIVE] cleared\n");
        }
        else if (sscanf(cmd + 18, "%d %d %15s", &x, &y, side) != 3 || !RL_ArriveSet(x, y, side))
            printf("[ARRIVE] ignored: CONSULT_ON_ARRIVE x y <side>, the side EAST, NORTHEAST, NORTH, "
                   "NORTHWEST, WEST, SOUTHWEST, SOUTH or SOUTHEAST\n");
        fflush(stdout);
    }
    else if (!strcmp(cmd, "CONSULT_ON_SWITCH_SEEN") || !strcmp(cmd, "CONSULT_ON_SWITCH_SEEN OFF"))
    {
        // CONSULT_ON_SWITCH_SEEN (2026-12-30): a call at the next switch face
        // seen (RL_SwitchSeen); OFF clears it.
        RL_SwitchArm(cmd[22] == '\0');
        printf(cmd[22] == '\0' ? "[SWITCH] call armed\n" : "[SWITCH] call cleared\n");
        fflush(stdout);
    }
    else if (!strcmp(cmd, "WAYPOINTS") || !strncmp(cmd, "WAYPOINTS ", 10))
    {
        // WAYPOINTS x y x y ... (2026-11-29): a route, only its current point drawn,
        // the next on reaching it, the nearest reachable one when off course
        // (RL_RouteTick); WAYPOINTS ROUTE [max]: the engine's own to the nearest
        // unvisited room, corners at most max apart (default 384; eval's);
        // WAYPOINTS ROUTE EXIT [max] (2026-12-19): to the exit, a key on the way first
        // (RL_RouteExit); WAYPOINTS alone clears it. route events (why: set, next, switch, lost, done).
        T_EchoUnderRlenv(cmd);
        if (!strncmp(cmd, "WAYPOINTS ROUTE EXIT", 20) && (cmd[20] == '\0' || cmd[20] == ' '))
        {
            int max = 384, n;
            sscanf(cmd + 20, "%d", &max);
            n = RL_RouteExit(max);
            if (n == 0)
                RL_Emit("{\"event\":\"route\",\"why\":\"none\",\"i\":0,\"n\":0,\"gametic\":%d}", gametic);
        }
        else if (!strncmp(cmd, "WAYPOINTS ROUTE", 15) && (cmd[15] == '\0' || cmd[15] == ' '))
        {
            int max = 384, n;
            sscanf(cmd + 15, "%d", &max);
            n = RL_RouteBuild(max);
            printf("[WAYPOINTS] route of %d\n", n);
            if (n == 0)
                RL_Emit("{\"event\":\"route\",\"why\":\"none\",\"i\":0,\"n\":0,\"gametic\":%d}", gametic);
        }
        else if (cmd[9] == '\0')
        {
            RL_RouteClear();
            D_WaypointClear();
        }
        else
        {
            int xs[64], ys[64], n = 0, used;
            const char *q = cmd + 9;
            while (n < 64 && sscanf(q, "%d %d%n", &xs[n], &ys[n], &used) == 2)
            {
                n++;
                q += used;
            }
            RL_RouteSet(xs, ys, n);
            printf("[WAYPOINTS] %d points\n", n);
        }
    }
    else if (!strcmp(cmd, "WAYPOINT") || !strncmp(cmd, "WAYPOINT ", 9))
    {
        // WAYPOINT <x> <y> (2026-11-18): one point in map units, drawn
        // until the player reaches it (d_waypoint.c); WAYPOINT clears it.
        // WAYPOINT RANDOM <seed> [min] (training): a random point of the
        // player's current sector, min (default 0) or more away.
        int x, y;
        unsigned seed;
        RL_RouteClear();             // a single waypoint replaces a route (2026-11-29)
        T_EchoUnderRlenv(cmd);
        // (WAYPOINT VIEW / WAYPOINT DOOR, a point in view and one past a door in
        // view, the waypoint drill's 2026-11-24 to 11-29, removed 2026-12-03.)
        // WAYPOINT FRONTIER (2026-11-25, the mixed rollouts'): on the walking path to
        // the nearest unvisited room, just past the first door on it, else in the room,
        // else 12 cells on the way (RL_FrontierPoint); a frontierpoint event (door: its
        // sector, -1 none; far: 1 for a waypoint on the way).
        // WAYPOINT CORNER [max] (2026-11-29, eval's): on the same path, the next point
        // where it turns, at most max map units away (default 384; 0 no cap), past a
        // closed door blocking it (RL_CornerPoint); a cornerpoint event (door: its
        // sector, -1 none).
        if (!strncmp(cmd, "WAYPOINT CORNER", 15) && (cmd[15] == '\0' || cmd[15] == ' '))
        {
            int door = -1, max = 384;
            sscanf(cmd + 15, "%d", &max);
            if (RL_CornerPoint(max, &x, &y, &door))
            {
                D_WaypointSet(x, y);
                printf("[WAYPOINT] corner %d %d (door %d)\n", x, y, door);
                RL_Emit("{\"event\":\"cornerpoint\",\"door\":%d}", door);
            }
            else
                printf("[WAYPOINT] corner: no path to an unvisited room\n");
        }
        else if (!strcmp(cmd, "WAYPOINT FRONTIER"))
        {
            int door = -1;
            boolean far = false;
            if (RL_FrontierPoint(&x, &y, &door, &far))
            {
                D_WaypointSet(x, y);
                printf("[WAYPOINT] frontier %d %d (door %d%s)\n", x, y, door, far ? ", on the way" : "");
                RL_Emit("{\"event\":\"frontierpoint\",\"door\":%d,\"far\":%d}", door, far ? 1 : 0);
            }
            else
                printf("[WAYPOINT] frontier: no path to an unvisited room\n");
        }
        else if (!strncmp(cmd, "WAYPOINT RING ", 14))
        {
            // WAYPOINT RING <seed> <min> <max> [floor] (2026-12-05, the aim and proj
            // drills'): a point the player can walk to, min..max away, else among the
            // farthest at least floor (default min) away (RL_RingPoint); none clears the
            // waypoint (a lure left in place could be walked to).
            int lo = 0, hi = 0, fl = -1, got = sscanf(cmd + 14, "%u %d %d %d", &seed, &lo, &hi, &fl);
            if (got >= 3 && RL_RingPoint(seed, lo, hi, got >= 4 ? fl : lo, &x, &y))
            {
                D_WaypointSet(x, y);
                printf("[WAYPOINT] ring %d %d\n", x, y);
            }
            else
            {
                D_WaypointClear();
                printf("[WAYPOINT] ring: no point %d..%d away, cleared\n", lo, hi);
            }
        }
        else if (cmd[8] != '\0' && !strncmp(cmd + 9, "RANDOM ", 7) && sscanf(cmd + 16, "%u", &seed) == 1)
        {
            int min = 0;
            sscanf(cmd + 16, "%*u %d", &min);
            if (RL_SectorPoint(seed, min, &x, &y))
            {
                D_WaypointSet(x, y);
                printf("[WAYPOINT] random %d %d\n", x, y);
            }
            else
                printf("[WAYPOINT] random: no point %d+ away in this sector\n", min);
        }
        else if (!strcmp(cmd, "WAYPOINT NEIGHBOR"))
        {
            // WAYPOINT NEIGHBOR (2026-12-17): a route to a sector next to the player's
            // (RL_RouteNeighbor), the next one each time; the N key's.
            RL_RouteNeighbor(NULL);
        }
        else if (!strncmp(cmd, "WAYPOINT TO ", 12) && sscanf(cmd + 12, "%d %d", &x, &y) == 2)
        {
            // WAYPOINT TO <x> <y> (2026-12-08, the farm's): a route there by the
            // walking path (RL_RouteTo), clamped to the nearest reachable spot;
            // no walk at all, the plain point.
            D_WaypointClear();
            if (RL_RouteTo(x, y) == 0)
            {
                D_WaypointSet(x, y);
                printf("[WAYPOINT] to %d %d: no walk from here, set as it is\n", x, y);
            }
        }
        else if (cmd[8] == '\0')
        {
            D_WaypointClear();
            printf("[WAYPOINT] cleared\n");
        }
        else if (sscanf(cmd + 9, "%d %d", &x, &y) == 2)
        {
            D_WaypointSet(x, y);
            printf("[WAYPOINT] %d %d\n", x, y);
        }
        else
        {
            printf("[WAYPOINT] usage: WAYPOINT [<x> <y>]\n");
        }
    }
    else if (!strcmp(cmd, "SECTORS"))
    {
        // Log sector traversal progress: current sector, visited count,
        // total. The visited set is tracked continuously by
        // T_TrackTick (the old poll-time static array only marked the
        // sector the player stood in when SECTORS was queried, so the
        // count barely moved and read as broken).
        player_t *pl = &players[consoleplayer];
        if (pl->mo != NULL && pl->mo->subsector != NULL)
        {
            int cur = pl->mo->subsector->sector - sectors;
            printf("[SECTORS] current=%d visited=%d total=%d\n",
                   cur, T_VisitedCount(), numsectors);
        }
    }
    else if (!strncmp(cmd, "EQUIP ", 6))
    {
        // EQUIP <backpack_index> <slot>: equip item from backpack to paperdoll.
        // Slot: 0=HELM,1=ARMOR,2=WEAPON,3=SHIELD,4=RING1,5=RING2,6=AMULET,7=BOOTS,8=GLOVES,9=BELT,10=CLIPS
        // Uses the shared equip path (D_EquipBackpackItem, same as the
        // E key) — no driver-specific equip code. A rejected EQUIP
        // leaves the item in the backpack.
        int bpi, slot;
        player_t *pl = &players[consoleplayer];
        if (sscanf(cmd + 6, "%d %d", &bpi, &slot) == 2
            && bpi >= 0 && bpi < D_BACKPACK_MAX && slot >= 0 && slot <= 10)
        {
            if (D_EquipBackpackItem((struct player_s *)pl, bpi, slot))
                printf("[AGENT] EQUIPPED backpack[%d] -> slot[%d]\n", bpi, slot);
            else
            {
                int id = pl->diablo_backpack[bpi];
                if (id != -1)
                {
                    const diablo_itemdef_t *def =
                        D_GetItemDef(D_ITEMTIER(id), D_ITEMIDX(id));
                    char name[128];
                    D_ItemDisplayName(def, name, sizeof(name));
                    printf("[AGENT] EQUIP rejected: %s doesn't fit slot %d or no room\n",
                           name, slot);
                }
            }
        }
    }
    else if (!strncmp(cmd, "UNEQUIP ", 8))
    {
        // UNEQUIP <slot>: move equipped item back to backpack.
        // Uses the shared unequip path (D_UnequipSlot, same as the
        // Q key) — no driver-specific unequip code.
        int slot;
        player_t *pl = &players[consoleplayer];
        if (sscanf(cmd + 8, "%d", &slot) == 1 && slot >= 0 && slot <= 10)
        {
            if (D_UnequipSlot((struct player_s *)pl, slot))
                printf("[AGENT] UNEQUIPPED slot[%d] -> backpack\n", slot);
        }
    }
    else if (!strncmp(cmd, "SALVAGE ", 8))
    {
        // SALVAGE <backpack_index>: turn backpack item into essence.
        int bpi;
        player_t *pl = &players[consoleplayer];
        if (sscanf(cmd + 8, "%d", &bpi) == 1 && bpi >= 0 && bpi < D_BACKPACK_MAX)
        {
            int id = pl->diablo_backpack[bpi];
            if (id != -1)
            {
                int tier = ((id >> 8) & 0xff); // D_ITEMTIER macro
                int essence = 1;
                switch (tier)
                {
                  case 1: essence = 1; break;  // TIER_NORMAL
                  case 2: essence = 3; break;  // TIER_MAGIC
                  case 3: essence = 8; break;  // TIER_RARE
                  case 4: essence = 15; break; // TIER_SET
                  case 5: essence = 25; break; // TIER_UNIQUE
                }
                D_BackpackRemoveAt((struct player_s *)pl, bpi);
                pl->diablo_essence += essence;
                printf("[ESSENCE] salvaged backpack[%d] tier %d -> +%d (total %d)\n",
                       bpi, tier, essence, pl->diablo_essence);
            }
        }
    }
    else if (!strncmp(cmd, "REPAIR ", 7))
    {
        // REPAIR <slot|backpack_index> (2026-12-26): repair one item to
        // full durability for Essence (D_RepairCost), as the character
        // screen's R key does, but by name: a slot name (HELM, ARMOR,
        // ... CLIPS) repairs an equipped piece in place, a number a
        // flat backpack index. Logs [ESSENCE] repaired, or [REPAIR] why not.
        static const char *slotnames[NUM_ESLOTS] =
        {
            "HELM", "ARMOR", "WEAPON", "SHIELD", "RING1", "RING2",
            "AMULET", "BOOTS", "GLOVES", "BELT", "CLIPS"
        };
        player_t *pl = &players[consoleplayer];
        const char *arg = cmd + 7;
        int *durp = NULL;
        int id = D_NOITEM;
        int bpi, i;
        char label[32];
        while (*arg == ' ')
            arg++;
        if (sscanf(arg, "%d", &bpi) == 1)
        {
            snprintf(label, sizeof(label), "backpack %d", bpi);
            if (bpi >= 0 && bpi < D_BACKPACK_MAX)
            {
                id = pl->diablo_backpack[bpi];
                durp = &pl->diablo_backpack_dur[bpi];
            }
        }
        else
        {
            snprintf(label, sizeof(label), "%.16s", arg);
            for (i = 0; i < NUM_ESLOTS; i++)
                if (!strcmp(arg, slotnames[i]))
                {
                    id = pl->diablo_equipped[i];
                    durp = &pl->diablo_equipped_dur[i];
                }
        }
        if (durp == NULL)
            printf("[REPAIR] %s: (bad slot or index)\n", label);
        else if (id == D_NOITEM)
            printf("[REPAIR] %s: (empty)\n", label);
        else
        {
            int max = D_ItemMaxDurability(D_GetItemDef(D_ITEMTIER(id), D_ITEMIDX(id)));
            int cost = D_RepairCost(id, *durp);
            if (max <= 0)
                printf("[REPAIR] %s: no durability\n", label);
            else if (cost <= 0)
                printf("[REPAIR] %s: already full\n", label);
            else if (pl->diablo_essence < cost)
                printf("[REPAIR] %s: need %d Essence (have %d)\n",
                       label, cost, pl->diablo_essence);
            else
            {
                pl->diablo_essence -= cost;
                *durp = max;
                printf("[ESSENCE] repaired %s -> -%d (total %d)\n",
                       label, cost, pl->diablo_essence);
            }
        }
        fflush(stdout);   // the VLM reads the outcome in the game log
    }
    else if (!strcmp(cmd, "CONSULT"))
    {
        // CONSULT (-rlenv only): the training stand-in for the hand-off
        // to Muse's VLM (agent/rl/SPEC.md §5.4) -- removes what
        // the policy consulted about. See RL_Consult. On the farm
        // CONSULT never reaches the game: doom_loop.sh hands off instead.
        // Anywhere else (-rldrive: play.py, 2026-11-16) it does nothing
        // but show "CONSULT" as the status message, so a watcher sees
        // the policy asked for the hand-off (no VLM is attached there).
        // The message shows under -rlenv too (2026-11-17), and under
        // -rldrive it removes the practice monsters in sight (2026-11-17).
        players[consoleplayer].message = "CMD CONSULT";   // "CONSULT" before 2026-11-18
        if (rldrive)
            RL_Consult();
    }
    else if (rlenv && (!strcmp(cmd, "MONSTERS HIDE") || !strcmp(cmd, "MONSTERS SHOW")))
    {
        // MONSTERS HIDE / SHOW (-rlenv, 2026-11-18): the env's no-combat
        // rollouts take every living map monster out of the world.
        RL_Monsters(cmd[9] == 'H');
    }
    else if (rlenv && !strncmp(cmd, "ITEMS ", 6))
    {
        // ITEMS <period> [unique %] (-rlenv, 2026-11-20): the waypoint
        // drill's practice items (RL_Items).
        int period, unique = -1;
        if (sscanf(cmd + 6, "%d %d", &period, &unique) >= 1)
            RL_Items(period, unique);
    }
    else if (rlenv && (!strcmp(cmd, "DRILL ON") || !strcmp(cmd, "DRILL OFF")))
    {
        // DRILL ON / OFF (-rlenv, 2026-11-20): the training env's combat
        // drill groups (RL_Drill).
        RL_Drill(cmd[7] == 'N');
    }
    else if (rlenv && !strncmp(cmd, "DRILL ON AIM", 12))
    {
        // DRILL ON AIM [pct] (-rlenv, 2026-11-22): the aim drill (RL_DrillAim):
        // the drill's monster never attacks and takes pct% damage (10).
        // STILL (2026-11-27, the melee drill's): its monsters never walk.
        // HP <mult> (2026-11-28): its monsters spawn with mult x HP.
        int pct = 10, hp = 1;
        const char *h;
        sscanf(cmd + 12, "%d", &pct);
        RL_Drill(true);
        RL_DrillAim(pct);
        RL_DrillStillSet(strstr(cmd + 12, "STILL") != NULL);
        // GROUP <n> (2026-12-18): n monsters at once, before AMBUSH's slot.
        if ((h = strstr(cmd + 12, " GROUP ")) != NULL)
        {
            int n = 1;
            sscanf(h + 7, "%d", &n);
            RL_DrillGroupSet(n);
        }
        {
            // AMBUSH [first lo] [first hi] [lo] [hi] (2026-12-16): one attacking monster behind
            // the player, first lo..first hi tics in, then lo..hi tics after each one dies.
            int amb[4] = { 35, 175, 175, 525 };
            if ((h = strstr(cmd + 12, "AMBUSH")) != NULL)
                sscanf(h + 6, "%d %d %d %d", &amb[0], &amb[1], &amb[2], &amb[3]);
            RL_DrillAmbushSet(h != NULL, amb[0], amb[1], amb[2], amb[3]);
        }
        // if ((h = strstr(cmd + 12, "HP ")) != NULL)   (before PLAYERHP: " HP " now, so PLAYERHP's doesn't match)
        if ((h = strstr(cmd + 12, " HP ")) != NULL)
            sscanf(h + 4, "%d", &hp);
        RL_DrillHpSet(hp);
        hp = 1;                                 // PLAYERHP <mult> (2026-11-28): the player's max HP
        if ((h = strstr(cmd + 12, "PLAYERHP ")) != NULL)
            sscanf(h + 9, "%d", &hp);
        RL_DrillPlayerHpSet(hp);
        hp = 0;                                 // HIGH <dz> (2026-12-18): elevated monsters
        if ((h = strstr(cmd, " HIGH ")) != NULL)
            sscanf(h + 6, "%d", &hp);
        RL_DrillHighSet(hp);
    }
    else if (rlenv && !strncmp(cmd, "DRILL ON PROJ", 13))
    {
        // DRILL ON PROJ [pct] [self] (-rlenv, 2026-11-23): the proj drill (RL_DrillProj):
        // 5 monsters (10 before) that never attack, far off; pct% damage (1000, 10x, for crowd control; 10, 100, 10000 before),
        // self% of the player's to itself (1; pct before).
        // HP <mult> (2026-11-28): its monsters spawn with mult x HP; PLAYERHP <mult> the player.
        int pct = 1000, self = 1, hp = 1;
        const char *h;
        sscanf(cmd + 13, "%d %d", &pct, &self);
        RL_Drill(true);
        RL_DrillProj(pct, self);
        // if ((h = strstr(cmd + 13, "HP ")) != NULL)   (before PLAYERHP: " HP " now, so PLAYERHP's doesn't match)
        if ((h = strstr(cmd + 13, " HP ")) != NULL)
            sscanf(h + 4, "%d", &hp);
        RL_DrillHpSet(hp);
        hp = 1;                                 // PLAYERHP <mult> (2026-11-28): the player's max HP
        if ((h = strstr(cmd + 13, "PLAYERHP ")) != NULL)
            sscanf(h + 9, "%d", &hp);
        RL_DrillPlayerHpSet(hp);
        hp = 0;                                 // HIGH <dz> (2026-12-18): elevated monsters
        if ((h = strstr(cmd, " HIGH ")) != NULL)
            sscanf(h + 6, "%d", &hp);
        RL_DrillHighSet(hp);
    }
    else if (rlenv && !strncmp(cmd, "PLAYERHP ", 9))
    {
        // PLAYERHP <mult> (-rlenv, 2026-12-04): the player's max HP x mult
        // outside a drill (RL_PlayerHpCmd; the waypoint drill's damaging floors).
        int mult = 1;
        sscanf(cmd + 9, "%d", &mult);
        RL_PlayerHpCmd(mult);
    }
    else if (rlenv && !strcmp(cmd, "DRILLDIST"))
        RL_DrillDist();   // DRILLDIST (-rlenv, 2026-11-23): the proj drill maps' crowd test
    else if (rlenv && !strncmp(cmd, "OPENSPACE", 9))
    {
        // OPENSPACE [samples] (-rlenv, 2026-11-23): the proj drill's map scan (RL_OpenSpace).
        int samples = 1000;
        sscanf(cmd + 9, "%d", &samples);
        RL_OpenSpace(samples < 1 ? 1 : samples > 100000 ? 100000 : samples);
    }
    else if (rlenv && !strncmp(cmd, "DOORSPOT ", 9))
    {
        // DOORSPOT <seed> [min] [max] [jitter] (-rlenv, 2026-11-24): the door
        // drill's teleport in front of a closed door (RL_DoorSpot).
        unsigned seed = 0;
        int min = 96, max = 256, jitter = 20;
        if (sscanf(cmd + 9, "%u %d %d %d", &seed, &min, &max, &jitter) >= 1
            && !RL_DoorSpot(seed, min, max, jitter < 0 ? 0 : jitter > 90 ? 90 : jitter))
        {
            printf("[DOORSPOT] no closed door with a spot %d-%d in front\n", min, max);
            RL_Emit("{\"event\":\"doorspot\",\"line\":-1}");
        }
    }
    else if (rlenv && !strncmp(cmd, "HIGHSPOT ", 9))
    {
        // HIGHSPOT <seed> [min] [max] [dz] (-rlenv, 2026-12-18): the aim and proj
        // drills' teleport to a spot looking at a floor dz units off (RL_HighSpot).
        unsigned seed = 0;
        int min = 128, max = 768, dz = 48;
        if (sscanf(cmd + 9, "%u %d %d %d", &seed, &min, &max, &dz) >= 1)
            RL_HighSpot(seed, min, max, dz == 0 ? 48 : dz);   // dz > 0 above, < 0 below
    }
    else if (rlenv && !strncmp(cmd, "SPOT ", 5))
    {
        // SPOT <kind> <seed> [min] [max] [jitter] (-rlenv, 2026-11-30): the
        // id drill's teleport in front of one map object (RL_Spot).
        char kind[16];
        unsigned seed = 0;
        int min = 48, max = 128, jitter = 10, k;
        if (sscanf(cmd + 5, "%15s %u %d %d %d", kind, &seed, &min, &max, &jitter) >= 2
            && (k = RL_SpotKind(kind)) >= 0)
            RL_Spot(k, seed, min, max, jitter < 0 ? 0 : jitter > 90 ? 90 : jitter);
        else
            RL_Emit("{\"event\":\"spot\",\"kind\":\"?\",\"ok\":0,\"n\":0}");
    }
    else if (rldrive && !strncmp(cmd, "GIVEGUN ", 8))
    {
        // GIVEGUN <seed> [KIT] (-rlenv, and -rldrive for eval.py --iwad;
        // 2026-11-18): a random gun equipped at each rollout's start
        // (RL_GiveGun; KIT, 2026-11-20: with gear for it; RANGED, 2026-11-20:
        // never fists, for the combat drill).
        unsigned seed;
        if (sscanf(cmd + 8, "%u", &seed) == 1)
            RL_GiveGun(seed, strstr(cmd + 8, "KIT") != NULL, strstr(cmd + 8, "RANGED") != NULL,
                       strstr(cmd + 8, "HITSCAN") != NULL,    // HITSCAN (2026-11-22): the aim drill's
                       strstr(cmd + 8, "PROJ") != NULL,       // PROJ (2026-11-23): the proj drill's
                       strstr(cmd + 8, "MELEE") != NULL);     // MELEE (2026-11-24): the melee drill's, fists or chainsaw
    }
    else if (!strcmp(cmd, "VERSION"))
    {
        // Print the git commit hash this binary was built from.
        // Workers compare with `git rev-parse HEAD` to detect stale binaries.
        printf("[VERSION] " GIT_COMMIT_HASH "\n");
        RL_Emit("{\"event\":\"version\",\"commit\":\"%s\",\"gametic\":%d}",
                GIT_COMMIT_HASH, gametic);
    }
    else if (rlenv && !strncmp(cmd, "FORCEMAP", 8) && (cmd[8] == '\0' || cmd[8] == ' '))
    {
        // FORCEMAP <every> [tics] (-rlenv): set the forced map glance
        // (see T_ForceMapDue); FORCEMAP 0 turns it off.
        int every = 0, tics = rl_fmap_tics;
        if (sscanf(cmd + 8, "%d %d", &every, &tics) >= 1)
        {
            rl_fmap_every = every < 0 ? 0 : every;
            rl_fmap_tics = tics < 1 ? 1 : (tics > T_MAP_MAX_TICS ? T_MAP_MAX_TICS : tics);
            rl_fmap_count = 0;
            printf("[FORCEMAP] every %d actions, %d tics\n", rl_fmap_every, rl_fmap_tics);
        }
        else
        {
            printf("[FORCEMAP] usage: FORCEMAP <every> [tics]\n");
        }
    }
    else if (rlenv && !strcmp(cmd, "VISITED"))
    {
        // VISITED (-rlenv): the visited sectors as a hex bitmask, one
        // digit per 4 sectors, lowest sector in the digit's lowest bit:
        // {"event":"visited","n":<numsectors>,"hex":"..."}. With VISIT,
        // a progress save carries its visited list across a LOAD.
        static char hex[VISITED_HEX_MAX + 1];
        int i, nd = (numsectors + 3) / 4;
        if (nd > VISITED_HEX_MAX)
            nd = VISITED_HEX_MAX;
        for (i = 0; i < nd; i++)
        {
            int b, v = 0;
            for (b = 0; b < 4; b++)
                if (T_SectorVisited(4 * i + b))
                    v |= 1 << b;
            hex[i] = "0123456789abcdef"[v];
        }
        hex[nd] = 0;
        RL_Emit("{\"event\":\"visited\",\"n\":%d,\"hex\":\"%s\"}", numsectors, hex);
    }
    else if (rlenv && !strncmp(cmd, "VISIT ", 6))
    {
        // VISIT <digit offset> <hex> (-rlenv): mark the sectors set in
        // this piece of a VISITED bitmask (sent in pieces: a command
        // line holds 255 characters).
        int off, i, n = 0;
        char *p;
        if (sscanf(cmd + 6, "%d", &off) == 1 && off >= 0
            && (p = strchr(cmd + 6, ' ')) != NULL)
        {
            for (p++, i = 0; p[i] != 0; i++)
            {
                int b, v;
                char c = p[i];
                v = (c >= '0' && c <= '9') ? c - '0'
                  : (c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1;
                if (v < 0)
                    break;
                for (b = 0; b < 4; b++)
                    if (v & (1 << b))
                    {
                        T_MarkVisited(4 * (off + i) + b);
                        n++;
                    }
            }
            printf("[VISIT] marked %d sectors (visited %d)\n", n, T_VisitedCount());
        }
        else
        {
            printf("[VISIT] usage: VISIT <digit offset> <hex>\n");
        }
    }
    else if (!strcmp(cmd, "STATE"))
    {
        // One STATE line now (the regular decision line still follows
        // at the next decision point).
        RL_EmitState("state", gametic - rl_last_decision_tic);
    }
    else if (!strncmp(cmd, "SEED ", 5))
    {
        // SEED n (0-255): set the gameplay RNG index (P_Random,
        // which also rolls Diablo loot, affixes and defense). Sent
        // right after LOAD: savegames don't store prndindex and
        // loading doesn't reset it, so without SEED the RNG position
        // after a load depends on the process's history. A discrete
        // index into the 256-entry table, not an aim.
        // Also sets rndindex (M_Random): it isn't saved either, and
        // it drives the status-bar face's idle glances, which are on
        // screen -- without it two identical runs differ in the face.
        int n;
        if (sscanf(cmd + 5, "%d", &n) == 1 && n >= 0 && n <= 255)
        {
            prndindex = n;
            rndindex = n;
            RL_SpawnSeed(n);
            {
                ST_ResetFace();
            }
            printf("[SEED] prndindex/rndindex %d\n", n);
            RL_Emit("{\"event\":\"seed\",\"prndindex\":%d}", n);
        }
        else
            printf("[SEED] usage: SEED <0-255>\n");
    }
    else if (!strncmp(cmd, "REPLAYSKIP ", 11))
    {
        // REPLAYSKIP 1|0 (2026-12-06, drive.py's consults): frames kept for
        // FRAMEDUMP but left out of the replay MP4s.
        D_ReplaySkip(atoi(cmd + 11) != 0);
    }
    else if (!strcmp(cmd, "REPLAY"))
    {
        // Dump the last 15 seconds of gameplay to MP4 (MJPEG).
        char filename[256];
        // Save to the current working directory (doomshots/)
        D_ReplayNextFilename(filename, sizeof(filename));
        printf("[REPLAY] capturing %d frames...\n", D_ReplayFrameCount());
        if (D_ReplaySaveMP4(filename) == 0)
            printf("[REPLAY] saved to %s\n", filename);
        else
            printf("[REPLAY] failed\n");
    }
    else if (!strncmp(cmd, "FRAMEDUMP", 9) && (cmd[9] == '\0' || cmd[9] == ' '))
    {
        // FRAMEDUMP [count] [frames] (2026-12-04): count frames (default 4)
        // spread evenly over the replay buffer's last frames (default the
        // whole buffer, 525: 15 s), oldest first, the newest last, as
        // doomshots/framedump_<stamp>_NN.png (640x400). The replay and
        // continuous capture are untouched.
        int count = 4, span = REPLAY_MAXFRAMES, n;
        char stem[128];
        time_t now = time(NULL);
        struct tm *tm = localtime(&now);
        sscanf(cmd + 9, "%d %d", &count, &span);
        if (span < 1 || span > REPLAY_MAXFRAMES)
            span = REPLAY_MAXFRAMES;
        D_EnsureDoomshotsDir();
        snprintf(stem, sizeof(stem), "doomshots/framedump_%04d%02d%02d_%02d%02d%02d_%d",
                 tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
                 tm->tm_hour, tm->tm_min, tm->tm_sec, gametic);
        n = D_ReplayDumpFrames(stem, count, span);
        if (n < 0)
            printf("[FRAMEDUMP] unavailable (no replay buffer)\n");
        else
            printf("[FRAMEDUMP] %d frames: %s_NN.png\n", n, stem);
        fflush(stdout);
    }
    else if (!strncmp(cmd, "SAVE", 4)
             && (cmd[4] == '\0' || cmd[4] == ' '))
    {
        // Driver save -- these handlers did not exist before, so the
        // farm's SAVE 0 was silently ignored. SAVE 0 is the farm's
        // autosave: D_AutoSaveGame writes progress_auto3.dat plus
        // doomsav2.dsg (auto slot 3, LOAD 2; auto slot 1 until
        // 2026-12-07), the same save loot pickups already trigger.
        // Slots 3-5 are plain Doom savegames, like the menu's manual
        // slots. No rotation, by design.
        int n = 0;
        const char *unsafe;
        if (sscanf(cmd + 4, "%d", &n) != 1)
            n = 0;
        // The autosave's safety checks (2026-12-27, the user's): a save
        // on a damaging floor, in a fight or on low health reloads a
        // death into the same trouble. Refused, not postponed.
        unsafe = gamestate == GS_LEVEL ? D_SaveUnsafe() : NULL;
        if (unsafe != NULL)
        {
            printf("[SAVE] refused: %s; nothing saved\n", unsafe);
        }
        else if (n == 0)
        {
            // D_AutoSaveGame();
            D_AutoSaveGameForce();      // an explicit save never waits (2026-12-08)
            printf("[SAVE] autosave saved (progress_auto3.dat + doomsav2.dsg)\n");
        }
        else if (n >= 3 && n <= 5 && gamestate == GS_LEVEL)
        {
            G_DoSaveGameSlot(n, "DRIVER");
            printf("[SAVE] Doom savegame written to slot %d\n", n);
        }
        else
        {
            printf("[SAVE] slot %d not writable (0 = autosave, 3-5 = manual)\n",
                   n);
        }
        fflush(stdout);
    }
    else if (!strncmp(cmd, "LOAD", 4)
             && (cmd[4] == '\0' || cmd[4] == ' '))
    {
        // Mirror of the load menu (M_LoadSelect): auto slots 0-2
        // restore Diablo progress + the Doom savegame, manual slots
        // 3-5 load the plain Doom savegame.
        //
        // A driver load restarts continuous capture (no segment
        // straddles a load cut) -- except under -rlenv, where the env
        // loads at every episode reset: restarting there would drop
        // every episode's tail (its death or exit) and every episode
        // shorter than a segment. RL segments run across resets.
        int n = 0;
        if (sscanf(cmd + 4, "%d", &n) != 1)
            n = 0;
        if (n >= 0 && n <= 2)
        {
            printf("[LOAD] auto slot %d\n", n + 1);
            if (!rlenv)
                D_ReplayRequestRestartOnLoad();
            D_ProgressLoadAutoSlot(n + 1);
        }
        else if (n >= 3 && n <= 5)
        {
            printf("[LOAD] manual slot %d\n", n);
            if (!rlenv)
                D_ReplayRequestRestartOnLoad();
            G_LoadGame(P_SaveGameFile(n));
        }
        else
        {
            printf("[LOAD] slot %d out of range (0-5)\n", n);
        }
    }
    else if (!strcmp(cmd, "QUIT") || !strncmp(cmd, "QUIT ", 5))
    {
        // Clean shutdown from inside the game (the user's order,
        // replacing the pkill -9 the farm used to rely on: SIGKILL
        // throws away the buffered log, while a clean exit flushes
        // it). QUIT never saves (2026-11-13: the save moved out into
        // SAVE, so a save is always an explicit command); the farm
        // sends SAVE then QUIT. The old "QUIT n" form still quits,
        // but says so, so a caller relying on its save sees why
        // nothing was written.
        //
        // show_endoom must be off before I_Quit: the ENDOOM exit
        // screen waits for a keypress (I_Endoom loops on TXT_GetChar),
        // which a driver-run game never gets -- I_Quit would hang in
        // its exit chain forever. A human quitting from the menu
        // still sees ENDOOM; only this driver quit skips it.
        if (cmd[4] == ' ')
            printf("[QUIT] QUIT no longer saves; send SAVE %s before QUIT\n",
                   cmd + 5);
        if (rlenv)
        {
            // A capturing instance flushes its partial segment and
            // waits for the encodes first.
            D_ReplayFlushCapture();
        }
        printf("[QUIT] shutting down (no save)\n");
        fflush(NULL);
        // Async screenshots: drain the PNG queue before exiting,
        // so a final screenshot (or pending survey frames) queued
        // just before QUIT still lands on disk.
        {
            V_ScreenshotFlush();
        }
        show_endoom = 0;
        I_Quit();
    }
    else
    {
        // No handler matched. Say so in the log: a command that was
        // delivered but matches nothing must never vanish silently --
        // the driver deserves to learn its command went nowhere.
        printf("[CMD] unknown command (no handler): %s\n", cmd);
    }
}

void T_Ticker(void)
{
    int i, n;

    // VM automation driver: drain the FIFO first, before any early-return.
    // If T_Active() is false we still want to process VERSION/LOAD/etc.
    cmd_drain(cmd_dispatch);

    if (!T_Active())
        return;

    // Continuous visited-sector tracking (both modes: presence is
    // presence). Feeds SECTORS.
    T_TrackTick();
    D_WaypointTick();            // WAYPOINT: reached? (any mode)
    RL_RouteTick();              // WAYPOINTS: the next point, or back on course (2026-11-29)
    RL_ArriveTick();             // CONSULT_ON_ARRIVE: at the destination? (2026-12-30)
    RL_SwitchTick();             // CONSULT_ON_SWITCH_SEEN: a switch face seen? (2026-12-30)
    RL_KeyTick();                // a key seen: the key_seen call (2026-12-30)

    // Kill banner counts down in real time, independent of turn state.
    T_TickKillBanner();

    // Floating combat text (MISS, etc.) ticks down.
    T_TickFloatText();

    // World-space MISS numbers (old target-marker system) tick down.
    // (The old single damage number is gone; hit damage uses the
    // floating combat text system, ticked above.)
    {
        if (t_last_miss_tics > 0)
            t_last_miss_tics--;
    }

    // Time-based cadence (charges, cooldowns, heat): independent of
    // rounds, but frozen during the planning phase -- nothing about
    // the player's weapons improves while they plan (2026-10-22).
    // (The reload refill is not cadence: it fires when the reload
    // animation runs, which is during pulses, not planning.)
    if (turnctrl.state != TS_PLANNING && turnctrl.state != TS_TARGETING &&
        turnctrl.state != TS_CONFIRM)
    {
        T_TickCadence();
    }

    // VM progress persistence: write the save every 120 tics.
    {
        D_ProgressTick();
    }

    // Deferred test-harness startup: arena + script on first level tick.
    // Runs in both explore and combat modes.
    if (!t_arena_done)
    {
        t_arena_done = true;
        T_SpawnArena();
    }
    if (t_script_path && !t_script_done)
    {
        t_script_done = true;
        T_RunScript(t_script_path);
    }

    // EXPLORE mode: free real-time movement. The normal Doom ticker
    // runs the world; P_MobjThinker freezes enemies while exploring.
    // Combat triggers when an enemy AI acquires the player as its
    // target (T_ExploreTick); the player seeing enemies only drives
    // the HUD markers.
    if (turnctrl.state == TS_EXPLORE)
    {
        T_ExploreTick();
        return;
    }

    // Belt and braces: no real-time input may leak into pulses.
    for (i = 0; i < MAXPLAYERS; i++)
        if (playeringame[i])
            memset(&players[i].cmd, 0, sizeof(ticcmd_t));

    if (paused)
        return;

    // Planning/targeting/confirm: the world is frozen, but the player's
    // view (viewz, weapon sprite, palette) must be maintained or the
    // renderer shows a broken frame.
    if (turnctrl.state == TS_PLANNING || turnctrl.state == TS_TARGETING
        || turnctrl.state == TS_CONFIRM || turnctrl.state == TS_ROUND_END)
    {
        T_MaintainView();
    }

    if (turnctrl.state == TS_PULSE || turnctrl.state == TS_REACTION)
    {
        n = turnctrl.pulse_fast ? 4 : 1;
        while (n-- > 0 && turnctrl.pulse_left > 0)
        {
            T_PulseOneTic(turnctrl.pulse_freeze);
            turnctrl.pulse_left--;
        }
        if (turnctrl.pulse_left <= 0)
            T_EndPulse();
    }
    // PLANNING / TARGETING / CONFIRM: the world is frozen. Nothing runs.
}

// ------------------------------------------------------------------
// HUD
// ------------------------------------------------------------------

// Minimal text drawer using the already-loaded HU font (STCFN033+).
static int T_TextWidth(const char *s)
{
    int w = 0;
    while (*s)
    {
        unsigned char c = (unsigned char)*s++;
        if (c == ' ')
        {
            w += 5;
            continue;
        }
        if (c < '!' || c > '_') // hu_font covers '!'..'_' only (no lowercase)
            continue;
        w += SHORT(hu_font[c - '!']->width) + 1;
    }
    return w;
}

// ------------------------------------------------------------------
// Combat-menu font: the status-message font, STCFN033+, in its native
// red — exactly as HUlib draws player messages, not remapped to gold.
// Normal text is the patch as-is (red ramp 176-191); unaffordable
// actions draw in the dark end of the same ramp, and highlights in
// the pink/red ramp (168-175), so normal/dim/highlight stay distinct
// while the whole menu keeps the Doom/Diablo red feel. Layout is the
// original left-aligned layout (action list and queue at x=8, 9px
// rows), unchanged from before the 8x16 console-font experiment.
//
// The video API has no translated-patch draw, so at first HUD draw we
// clone each HU font glyph and remap its pixel runs in place for the
// dim/highlight variants only.
// ------------------------------------------------------------------

static patch_t *t_font_red[HU_FONTSIZE];
static patch_t *t_font_reddim[HU_FONTSIZE];
static patch_t *t_font_redhi[HU_FONTSIZE];
static boolean t_fonts_ready = false;

static void T_BuildTintTables(byte *red, byte *dim, byte *hi)
{
    int i;
    for (i = 0; i < 256; i++)
        red[i] = dim[i] = hi[i] = (byte)i;
    // Normal: identity — native STCFN red, as status messages draw it.
    // Disabled: dark end of the red ramp (184-191).
    for (i = 0; i < 16; i++)
        dim[176 + i] = (byte)(184 + i / 2);
    // Highlight: pink/red ramp (168-175). Used for the selected
    // target and the queue total — still red, just the lightest tier,
    // so it pops against normal and dim red.
    for (i = 0; i < 16; i++)
        hi[176 + i] = (byte)(168 + i / 2);
    // Pink/white highlight ramp (168-175) in the source, if any:
    // keep it for normal, darken it for dim, keep it bright for hi.
    for (i = 168; i <= 175; i++)
    {
        dim[i] = (byte)(184 + (i - 168) / 2);
        hi[i] = (byte)i;
    }
}

// Remap every pixel run of a patch through a 256-entry table.
static void T_RemapPatch(patch_t *patch, const byte *table)
{
    int x, w = SHORT(patch->width);
    for (x = 0; x < w; x++)
    {
        byte *p = (byte *)patch + LONG(patch->columnofs[x]);
        for (;;)
        {
            int len, k;
            byte *px;
            if (p[0] == 0xFF)
                break;
            len = p[1];
            px = p + 3;
            for (k = 0; k < len; k++)
                px[k] = table[px[k]];
            p = px + len + 1;
        }
    }
}

static void T_TintFonts(void)
{
    byte red[256], dim[256], hi[256];
    char name[16];
    int i;

    if (t_fonts_ready)
        return;
    T_BuildTintTables(red, dim, hi);
    for (i = 0; i < HU_FONTSIZE; i++)
    {
        int lump, len;
        patch_t *src, *g, *d, *h;
        M_snprintf(name, sizeof(name), "STCFN%.3d", HU_FONTSTART + i);
        lump = W_GetNumForName(name);
        len = W_LumpLength(lump);
        src = (patch_t *)W_CacheLumpNum(lump, PU_STATIC);
        g = (patch_t *)Z_Malloc(len, PU_STATIC, NULL);
        d = (patch_t *)Z_Malloc(len, PU_STATIC, NULL);
        h = (patch_t *)Z_Malloc(len, PU_STATIC, NULL);
        memcpy(g, src, len);
        memcpy(d, src, len);
        memcpy(h, src, len);
        T_RemapPatch(g, red);
        T_RemapPatch(d, dim);
        T_RemapPatch(h, hi);
        t_font_red[i] = g;
        t_font_reddim[i] = d;
        t_font_redhi[i] = h;
    }
    t_fonts_ready = true;
}

static void T_DrawTextF(int x, int y, const char *s, patch_t **font)
{
    while (*s)
    {
        unsigned char c = (unsigned char)*s++;
        if (c == ' ')
        {
            x += 5;
            continue;
        }
        if (c < '!' || c > '_') // hu_font covers '!'..'_' only (no lowercase)
            continue;
        {
            patch_t *p = font[c - '!'];
            int w = SHORT(p->width);
            int h = SHORT(p->height);
            // Clamp into the framebuffer; never trip V_DrawPatch rangecheck.
            if (x < 0)
                x = 0;
            if (x + w <= 320 && y >= 0 && y + h <= 200)
                V_DrawPatch(x, y, p);
            x += w + 1;
        }
    }
}

static void T_DrawText(int x, int y, const char *s)
{
    T_DrawTextF(x, y, s, t_font_red);
}

static void T_DrawTextDim(int x, int y, const char *s)
{
    T_DrawTextF(x, y, s, t_font_reddim);
}

static void T_DrawTextHi(int x, int y, const char *s)
{
    T_DrawTextF(x, y, s, t_font_redhi);
}

static void T_DrawTextCenteredHi(int y, const char *s)
{
    T_DrawTextHi((320 - T_TextWidth(s)) / 2, y, s);
}

static void T_DrawTextCentered(int y, const char *s)
{
    T_DrawText((320 - T_TextWidth(s)) / 2, y, s);
}

// Depth scale for world-space overlays (health bars, floating text,
// MISS text): the overlay shrinks as the monster gets farther from
// the camera, like the sprite itself. Full size at T_DEPTH_REF map
// units; clamped so it never becomes unreadably small or absurdly
// large. (My picks — correctable.)
#define T_DEPTH_REF 256.0
#define T_DEPTH_MIN_SCALE 0.5
#define T_DEPTH_MAX_SCALE 1.5
static double T_DepthScale(double tz)
{
    double s;
    if (tz <= 0.0)
        return T_DEPTH_MAX_SCALE;
    s = T_DEPTH_REF / tz;
    if (s < T_DEPTH_MIN_SCALE)
        s = T_DEPTH_MIN_SCALE;
    if (s > T_DEPTH_MAX_SCALE)
        s = T_DEPTH_MAX_SCALE;
    return s;
}

// Project a target's head to 320x200 screen space. False if behind.
// Matches the engine's own R_ProjectSprite math (r_things.c): tx is
// tr_x*sin - tr_y*cos (NOT its negation — the mirror bug), and the
// vertical center is the real centery (viewheight/2 = 84 with the
// status bar), not the hardcoded 100.
// Returns the raw head-top position (no fixed offset); callers apply
// their own depth-scaled offset above the head. If depth is non-NULL,
// stores the forward distance (tz) in map units for depth scaling.
static boolean T_ProjectTarget(mobj_t *mo, int *sx, int *sy, double *depth)
{
    if (mo == NULL || sx == NULL || sy == NULL)
        return false;
    return T_ProjectPoint(mo->x, mo->y, mo->z + mo->height, sx, sy, depth);
}

// A world point (map coordinates, fixed point) to 320x200 screen space,
// the same math (2026-11-18: split out of T_ProjectTarget for the
// waypoint marker). False if behind.
boolean T_ProjectPoint(fixed_t x, fixed_t y, fixed_t z, int *sx, int *sy, double *depth)
{
    double dx, dy, dz, tz, tx;
    double va, rad;

    dx = (double)(x - viewx) / FRACUNIT;
    dy = (double)(y - viewy) / FRACUNIT;
    dz = (double)(z - viewz) / FRACUNIT;
    va = (double)viewangle * 360.0 / 4294967296.0;
    rad = va * 3.141592653589793 / 180.0;
    tz = dx * cos(rad) + dy * sin(rad);
    tx = dx * sin(rad) - dy * cos(rad);
    if (tz < 16.0)
        return false;
    if (depth != NULL)
        *depth = tz;
    *sx = (int)(160.0 + (tx / tz) * 160.0);
    *sy = (int)((double)centery - (dz / tz) * 160.0);
    return true;
}

// Floating combat text (hit damage numbers above the enemy's health
// bar). Spawned by combat events (the Diablo damage callback), drawn
// at the target's projected head position, rising and fading over
// ~1 second. Each hit gets its own number; multiple hits on the same
// monster stack upward so they never overlap.
#define T_MAXFLOAT 8
#define T_FLOATTEXT_TICS 35 // 1 second at 35 tics/sec
#define T_FLOATTEXT_STACK 10 // px between stacked numbers on one monster
typedef struct {
    mobj_t *mo;          // target (may become NULL if died/removed)
    char text[16];
    int tics;            // remaining
    int yoff;            // vertical stagger (0, -10, -20...) for same-monster stacks
} t_floattext_t;
static t_floattext_t t_floattexts[T_MAXFLOAT];

void T_SpawnFloatText(mobj_t *mo, const char *text)
{
    int i, oldest = 0, stack = 0;
    if (mo == NULL || text == NULL)
        return;
    // Find free slot, or reuse oldest.
    for (i = 0; i < T_MAXFLOAT; i++)
    {
        if (t_floattexts[i].tics <= 0)
        {
            oldest = i;
            break;
        }
        if (t_floattexts[i].tics < t_floattexts[oldest].tics)
            oldest = i;
    }
    // Stack above earlier live numbers on the same monster so a
    // multi-pellet hit (shotgun/chaingun) shows separate numbers
    // instead of one overlapped blob. The slot being reused is not
    // counted (it is about to be overwritten).
    for (i = 0; i < T_MAXFLOAT; i++)
    {
        if (i != oldest && t_floattexts[i].tics > 0
            && t_floattexts[i].mo == mo)
            stack++;
    }
    t_floattexts[oldest].mo = mo;
    M_snprintf(t_floattexts[oldest].text, sizeof(t_floattexts[oldest].text), "%s", text);
    t_floattexts[oldest].tics = T_FLOATTEXT_TICS;
    t_floattexts[oldest].yoff = -stack * T_FLOATTEXT_STACK;
}

void T_TickFloatText(void)
{
    int i;
    for (i = 0; i < T_MAXFLOAT; i++)
    {
        if (t_floattexts[i].tics > 0)
            t_floattexts[i].tics--;
    }
}

// A float text's target is safe to draw only while it is a live
// thinker with health > 0. A freed mobj pointer must never be
// dereferenced on health alone (same rule as the health-bar window):
// the thinker-list check makes the pointer safe, and the health
// check drops the text when the monster dies instead of lingering
// on the corpse.
static boolean T_FloatTextLive(mobj_t *mo)
{
    thinker_t *th;
    if (mo == NULL)
        return false;
    // Thinker list first: only then is mo safe to dereference.
    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        if (th->function.acp1 != (actionf_p1)P_MobjThinker)
            continue;
        if ((mobj_t *)th == mo)
            return mo->health > 0;
    }
    return false;
}

void T_DrawFloatText(void)
{
    int i, sx, sy;
    double depth, scale;
    player_t *player = &players[consoleplayer];

    if (!T_Active())
        return;
    if (player->mo == NULL || player->mo->health <= 0)
        return;
    if (automapactive)
        return;
    for (i = 0; i < T_MAXFLOAT; i++)
    {
        if (t_floattexts[i].tics <= 0)
            continue;
        if (!T_FloatTextLive(t_floattexts[i].mo))
        {
            // Target gone or dead: drop the text.
            t_floattexts[i].tics = 0;
            t_floattexts[i].mo = NULL;
            continue;
        }
        if (!T_ProjectTarget(t_floattexts[i].mo, &sx, &sy, &depth))
            continue;
        // Above the health bar: the bar sits 2*scale above the head
        // top (3*scale px tall), so the text starts with its bottom
        // 10*scale px above the bar top, then rises as it fades. The
        // 12 px (10 text gap + 2 bar offset) scales with depth so the
        // text stays above the bar; the 8 px font height is fixed
        // (the font is fixed-size, so the text itself does not shrink).
        // Clamp to the top of the screen: at point-blank range the
        // monster's head is at the top edge and the text would
        // otherwise draw off-screen (T_DrawTextF skips y < 0 entirely).
        scale = T_DepthScale(depth);
        sy -= (int)(12 * scale) + 8 + (T_FLOATTEXT_TICS - t_floattexts[i].tics) / 2;
        sy += t_floattexts[i].yoff;
        if (sy < 0)
            sy = 0;
        T_DrawTextHi(sx - T_TextWidth(t_floattexts[i].text) / 2, sy,
                     t_floattexts[i].text);
    }
}

// ------------------------------------------------------------------
// Death screen (2026-12-31): the view darkens and YOU HAVE DIED shows
// while the player lies dead, as in Diablo.
// ------------------------------------------------------------------

#define T_DEATH_SCALE 2
#define T_DEATH_FADE_TICS 20
// #define T_DEATH_DIM 22     // colormap level the view fades to (0 full bright, 31 darkest)   (until 2026-12-31)
#define T_DEATH_DIM 19     // colormap level the view fades to (0 full bright, 31 darkest): 60% dark

static int t_death_tic = -1;

// One font patch at an integer scale; colour < 0 keeps its own pixels.
static void T_DrawPatchScaled(int x, int y, patch_t *p, int scale, int colour)
{
    int w = SHORT(p->width), col;
    for (col = 0; col < w; col++)
    {
        column_t *c = (column_t *)((byte *)p + LONG(p->columnofs[col]));
        while (c->topdelta != 0xff)
        {
            byte *src = (byte *)c + 3;
            int i, dx, dy;
            for (i = 0; i < c->length; i++)
                for (dy = 0; dy < scale; dy++)
                    for (dx = 0; dx < scale; dx++)
                    {
                        int px = x + col * scale + dx;
                        int py = y + (c->topdelta + i) * scale + dy;
                        if (px >= 0 && px < SCREENWIDTH && py >= 0 && py < SCREENHEIGHT)
                            I_VideoBuffer[py * SCREENWIDTH + px] = colour < 0 ? src[i] : colour;
                    }
            c = (column_t *)((byte *)c + c->length + 4);
        }
    }
}

static void T_DrawTextScaled(int x, int y, const char *s, int scale, int colour)
{
    while (*s)
    {
        unsigned char c = (unsigned char)*s++;
        if (c == ' ')
        {
            x += 5 * scale;
            continue;
        }
        if (c < '!' || c > '_')
            continue;
        T_DrawPatchScaled(x, y, t_font_redhi[c - '!'], scale, colour);
        x += (SHORT(t_font_redhi[c - '!']->width) + 1) * scale;
    }
}

void T_DrawDeathScreen(void)
{
    static const char text[] = "YOU HAVE DIED";
    player_t *player = &players[consoleplayer];
    int bottom, level, i, x, y, h;

    if (gamestate != GS_LEVEL || player->playerstate != PST_DEAD)
    {
        t_death_tic = -1;
        return;
    }
    if (t_death_tic < 0)
        t_death_tic = gametic;
    T_TintFonts();
    level = (gametic - t_death_tic) * T_DEATH_DIM / T_DEATH_FADE_TICS;
    if (level > T_DEATH_DIM)
        level = T_DEATH_DIM;
    bottom = viewheight == SCREENHEIGHT ? SCREENHEIGHT : ST_Y;
    if (level > 0)
        for (i = 0; i < bottom * SCREENWIDTH; i++)
            I_VideoBuffer[i] = colormaps[level * 256 + I_VideoBuffer[i]];
    h = SHORT(t_font_redhi[0]->height) * T_DEATH_SCALE;
    x = (SCREENWIDTH - T_TextWidth(text) * T_DEATH_SCALE) / 2;
    y = (bottom - h) / 2;
    T_DrawTextScaled(x + T_DEATH_SCALE, y + T_DEATH_SCALE, text, T_DEATH_SCALE, D_Color(DC_BG));
    T_DrawTextScaled(x, y, text, T_DEATH_SCALE, -1);
}

// ------------------------------------------------------------------
// Enemy health bars (2026-11-11)
// ------------------------------------------------------------------
// A 32-entry window of the most recently attacked monsters; bars for
// the lowest 4 by absolute HP, drawn world-space above the monster's
// head, in both turn and explore mode, fading 10 s after combat ends.
// The bar fill is the HP fraction (health / spawnhealth); the RANKING
// is by absolute HP. Barrels are not monsters and never get a bar.

#define T_HEALTHBAR_SHOW 4
#define T_HEALTHBAR_W 24
#define T_HEALTHBAR_H 3

static int t_hb_bg = -1, t_hb_green = -1, t_hb_yellow = -1, t_hb_red = -1;

static void T_ResolveHealthBarColors(void)
{
    if (t_hb_bg >= 0)
        return;
    t_hb_bg = D_Color(DC_HB_BG);     // the scheme: d_colors.c
    t_hb_green = D_Color(DC_HB_GREEN);
    t_hb_yellow = D_Color(DC_HB_YELLOW);
    t_hb_red = D_Color(DC_HB_RED);
}

// Record a monster just attacked: move it to the front of the window
// (most recent), dropping the least recently attacked if full.
// Called by the Diablo damage callback; the monster is alive here
// (it is being damaged), so the pointer is safe to store.
void T_RecordHealthBar(mobj_t *mo)
{
    int i, j;
    if (mo == NULL || mo->health <= 0)
        return;
    if (mo->type == MT_BARREL)
        return; // barrels are not monsters
    if (!t_turnbased)
        t_combat_end_tic = gametic;   // real time: the bars fade 10 s after the last attack
    for (i = 0; i < t_healthbar_count; i++)
    {
        if (t_healthbars[i] == mo)
        {
            for (j = i; j > 0; j--)
                t_healthbars[j] = t_healthbars[j - 1];
            t_healthbars[0] = mo;
            return;
        }
    }
    if (t_healthbar_count < T_MAXHEALTHBAR)
        t_healthbar_count++;
    for (j = t_healthbar_count - 1; j > 0; j--)
        t_healthbars[j] = t_healthbars[j - 1];
    t_healthbars[0] = mo;
}

// Drop window entries whose monster is gone or dead. The thinker
// check makes the pointer safe to dereference: a freed mobj's memory
// could be reused for another allocation, so a health check alone is
// not enough. A dead monster (health <= 0) is also dropped, so its
// bar disappears when it dies instead of lingering on the corpse.
static void T_PruneHealthBars(void)
{
    int i, w = 0;
    for (i = 0; i < t_healthbar_count; i++)
    {
        mobj_t *mo = t_healthbars[i];
        thinker_t *th;
        boolean live = false;
        if (mo == NULL)
            continue;
        for (th = thinkercap.next; th != &thinkercap; th = th->next)
        {
            if (th->function.acp1 != (actionf_p1)P_MobjThinker)
                continue;
            if ((mobj_t *)th == mo)
            {
                live = true;
                break;
            }
        }
        if (!live || mo->health <= 0)
            continue;
        t_healthbars[w++] = mo;
    }
    t_healthbar_count = w;
}

void T_DrawHealthBars(void)
{
    int i, n = 0;
    mobj_t *lowest[T_HEALTHBAR_SHOW];
    player_t *player = &players[consoleplayer];

    if (!T_Active())
        return;
    if (player->mo == NULL || player->mo->health <= 0)
        return;
    if (automapactive)
        return;
    // Visible in combat, and for 10 s after combat ends.
    if (!T_InCombat())
    {
        if (!T_InExplore()
            || gametic - t_combat_end_tic >= T_HEALTHBAR_FADE_TICS)
            return;
    }
    T_ResolveHealthBarColors();
    T_PruneHealthBars();
    if (t_healthbar_count <= 0)
        return;
    // Select the lowest 4 by absolute HP (insertion into a sorted list).
    for (i = 0; i < t_healthbar_count; i++)
    {
        mobj_t *mo = t_healthbars[i];
        int k, m;
        for (k = 0; k < n; k++)
        {
            if (mo->health < lowest[k]->health)
                break;
        }
        if (k < T_HEALTHBAR_SHOW)
        {
            if (n < T_HEALTHBAR_SHOW)
                n++;
            for (m = n - 1; m > k; m--)
                lowest[m] = lowest[m - 1];
            lowest[k] = mo;
        }
    }
    // Draw each bar above its monster's head. T_ProjectTarget returns
    // the raw head-top position; the bar sits 2*scale above it (my
    // pick, correctable — tight against the head), and its width/height
    // scale with depth so it shrinks as the monster gets farther away,
    // like the sprite itself.
    for (i = 0; i < n; i++)
    {
        mobj_t *mo = lowest[i];
        int sx, sy, barw, barh, fill, c, frac;
        double depth, scale;
        if (!T_ProjectTarget(mo, &sx, &sy, &depth))
            continue;
        scale = T_DepthScale(depth);
        sy -= (int)(2 * scale);
        barw = (int)(T_HEALTHBAR_W * scale);
        if (barw < 1)
            barw = 1;
        barh = (int)(T_HEALTHBAR_H * scale);
        if (barh < 1)
            barh = 1;
        // frac = mo->health * 100 / mo->info->spawnhealth;   (before the drills' HP <mult>, 2026-11-28)
        frac = mo->health * 100 / (mo->info->spawnhealth * RL_DrillHpMult(mo));
        if (frac > 100)
            frac = 100;
        if (frac < 0)
            frac = 0;
        fill = (barw * frac) / 100;
        if (mo->health > 0 && fill <= 0)
            fill = 1; // a living monster always shows at least 1 px
        V_DrawFilledBox(sx - barw / 2, sy,
                        barw, barh, t_hb_bg);
        if (fill > 0)
        {
            if (frac > 50)
                c = t_hb_green;
            else if (frac >= 25)
                c = t_hb_yellow;
            else
                c = t_hb_red;
            V_DrawFilledBox(sx - barw / 2, sy,
                            fill, barh, c);
        }
    }
}

// Placeholder hit chance for the phase-3 preview (phase 4 derives the
// ------------------------------------------------------------------
// Target service (phase 3)
// ------------------------------------------------------------------

static mobj_t *t_targets[T_MAXTARGETS];
static int t_numtargets = 0;

// Level setup (a new level or a loaded save) frees every mobj, so the
// list's pointers are stale until the next T_RefreshTargets (up to 7
// tics later in explore). Readers in between -- the -rlenv state line,
// the HUD markers -- would read freed memory; empty the list instead.
void T_ClearTargets(void)
{
    t_numtargets = 0;
}

// Test/script tooling: mobj of the current selection, or NULL.
mobj_t *T_SelectedMobj(void)
{
    if (turnctrl.selected_target < 0 ||
        turnctrl.selected_target >= t_numtargets)
        return NULL;
    return t_targets[turnctrl.selected_target];
}

void T_RefreshTargets(void)
{
    player_t *player = &players[consoleplayer];
    thinker_t *th;
    t_numtargets = 0;
    if (!T_Active() || player->mo == NULL)
        return;

    for (th = thinkercap.next; th != &thinkercap; th = th->next)
    {
        mobj_t *mo;
        if (th->function.acp1 != (actionf_p1)P_MobjThinker)
            continue;
        mo = (mobj_t *)th;
        if (mo == player->mo)
            continue;
        // Shootable, living, countable enemies only.
        if (!(mo->flags & MF_SHOOTABLE) || (mo->flags & MF_RLHIDDEN))
            continue;
        if (mo->health <= 0)
            continue;
        if (mo->player != NULL)
            continue; // never target players
        if (!P_CheckSight(player->mo, mo))
            continue;
        // Full cover blockage (Phase 6): all three traces blocked means
        // the enemy is not a legal attack target.
        if (T_CoverBlocked(player, mo) >= 3)
            continue;
        if (t_numtargets < T_MAXTARGETS)
            t_targets[t_numtargets++] = mo;
    }
}

const char *T_TargetName(mobj_t *mo)
{
    if (mo == NULL)
        return "?";
    switch (mo->type)
    {
      case MT_POSSESSED: return "ZOMBIE";
      case MT_SHOTGUY:   return "SHOTGUN";
      case MT_CHAINGUY:  return "CHAING";
      case MT_TROOP:     return "IMP";
      case MT_SERGEANT:  return "DEMON";
      case MT_SHADOWS:   return "SPECTRE";
      case MT_HEAD:      return "CACO";
      case MT_BRUISER:   return "BARON";
      case MT_KNIGHT:    return "KNIGHT";
      case MT_SKULL:     return "SOUL";
      case MT_SPIDER:    return "SPIDER";
      case MT_BABY:      return "ARACH";
      case MT_CYBORG:    return "CYBER";
      case MT_PAIN:      return "PAIN";
      default:           return "FOE";
    }
}

// Action availability for the HUD: an action is enabled when it can be
// afforded right now. ATTACK additionally needs a ready (off-cooldown)
// kit. UNDO/CLEAR need a non-empty queue. END TURN costs 0 TP, so it is
// always enabled — the player always has a legal move.
static boolean T_ActionEnabled(turnaction_t action)
{
    if (action == TA_ATTACK)
        return T_CanAfford(TA_ATTACK)
            && T_KitCanFire(players[consoleplayer].readyweapon);
    if (action == TA_UNDO)
        return turnctrl.queue_len > 0;
    return T_CanAfford(action);
}

// One action row: key, name, points cost. Unaffordable rows draw dim red.
// Rows scrolled above the text area (y < 18) are skipped but still
// advance y: the title at y=2 (7px tall, ends at 9) keeps its gap to
// the text area even when a long queue scrolls the menu up — the
// first visible row is always at y=18 or below, never at y=9.
static void T_DrawActionRow(int x, int *y, const char *key, const char *name,
                            turnaction_t action, const char *coststr)
{
    char line[64];
    if (*y >= 18)
    {
        M_snprintf(line, sizeof(line), "%s %-8s %s", key, name, coststr);
        if (T_ActionEnabled(action))
            T_DrawText(x, *y, line);
        else
            T_DrawTextDim(x, *y, line);
    }
    *y += 9;
}

// Gate state for the target-preview line: " CD2", " CHG 1/2",
// " AMMO!", or "" when the kit can fire. Plasma needs no entry of
// its own: its counter is the AMMO readout, and a full inverted
// magazine reports through the AMMO! branch like any empty one.
static void T_KitGateStr(weapontype_t w, char *buf, int bufsz)
{
    const t_kitdef_t *kit = T_KitForWeapon(w);
    int cd = T_KitCooldown(w);
    buf[0] = '\0';
    if (cd > 0)
        M_snprintf(buf, bufsz, " CD%d", cd);
    else if (kit->max_charges > 0)
        M_snprintf(buf, bufsz, " CHG %d/%d", T_KitCharges(w),
                   T_KitMaxCharges(w));
    else if (!T_HasAmmoForKit(w))
        M_snprintf(buf, bufsz, " AMMO!");
}

// Planning-time action list with per-action points costs. Disabled
// (unaffordable) actions render dim red and their keypresses are
// refused with a "Need N points" message — they are never selectable.
// END TURN is always the final row, separated as the exit: a dim
// divider above it and a bright-red bracketed row so it reads as
// the way out, not just another action.
static void T_DrawActionList(int start_y)
{
    char cost[16];
    int x = 8, y = start_y;
    player_t *pl = &players[consoleplayer];

    T_DrawActionRow(x, &y, "WASD", "MOVE/STRF", TA_MOVE_N, "1 point");
    T_DrawActionRow(x, &y, "<>", "TURN", TA_TURN_L, "FREE");
    T_DrawActionRow(x, &y, "SPC", "USE", TA_USE, "FREE");
    if (!T_KitCanFire(pl->readyweapon))
    {
        // Gated: show the specific gate, not a generic "CD".
        const char *reason = T_KitDenyReason(pl->readyweapon);
        const char *shortr = "CD";
        if (reason != NULL)
        {
            if (!strcmp(reason, "OVERHEATED"))
                shortr = "HEAT";
            else if (!strcmp(reason, "NO CHARGES"))
                shortr = "CHG";
            else if (!strcmp(reason, "NO MANA"))
                shortr = "MANA";
        }
        T_DrawActionRow(x, &y, "CTRL", "TARGET", TA_ATTACK, shortr);
    }
    else
    {
        {
            int acost = T_CostFor(TA_ATTACK);
            M_snprintf(cost, sizeof(cost), "%d %s", acost,
                       acost == 1 ? "point" : "points");
        }
        T_DrawActionRow(x, &y, "CTRL", "TARGET", TA_ATTACK, cost);
    }
    T_DrawActionRow(x, &y, "BKSP", "UNDO", TA_UNDO, "FREE");
    // The exit: END TURN as a simple action row, consistent with the rest.
    // (C inventory is hidden from the menu but still works during combat.)
    T_DrawActionRow(x, &y, "ENTER", "END TURN", TA_END_TURN, "0 points");
}

// Queued-action panel: FIFO order with per-action costs and the total
// reserved points. Drawn below the action list while planning (and while
// targeting, so the queue stays visible). Hidden when empty.
static int T_DrawQueuePanelAt(int start_y)
{
    char line[64], name[48];
    int x = 8, y = start_y, i;

    if (turnctrl.queue_len == 0)
        return y;
    // Show the queue during execution so commands visibly pop off as
    // they run.
    if (y >= 18)
        T_DrawText(x, y, "QUEUE");
    y += 9;
    // Show ALL queued commands (no collapsing). The unified scrolling
    // in T_DrawPlanningUI ensures the bottom-most are visible.
    for (i = 0; i < turnctrl.queue_len; i++)
    {
        t_queueentry_t *e = &turnctrl.queue[i];
        T_QueueEntryName(e, name, sizeof(name));
        M_snprintf(line, sizeof(line), "%d %s %d %s", i + 1, name, e->cost,
                   e->cost == 1 ? "point" : "points");
        if (y >= 18)
            T_DrawText(x, y, line);
        y += 9;
    }
    M_snprintf(line, sizeof(line), "%d ACTS %d %s RSVD",
               turnctrl.queue_len, turnctrl.queue_tp,
               turnctrl.queue_tp == 1 ? "point" : "points");
    if (y >= 18)
        T_DrawTextHi(x, y, line);
    y += 9;
    return y + 9; // gap before the menu
}

// Unified planning UI: menu and queue act as one scrolling text area.
// Only the bottom-most lines are visible; older content scrolls off
// the top as new commands are queued. No collapsing. Scrolling never
// closes the title gap: rows above y=18 are skipped, so the first
// visible row stays at y=18 even with a long queue.
static void T_DrawPlanningUI(void)
{
    // Menu is ~8 rows. Queue is 1 (header) + N (items) + 1 (total) + 1 (gap).
    // Visible area: y=18 to y=160 = ~15 rows. Scroll so bottom is visible.
    int menu_rows = 8;
    int queue_rows = 0;
    int total_rows, max_rows, scroll_rows, start_y;

    if (turnctrl.queue_len > 0)
    {
        queue_rows = 1 + turnctrl.queue_len + 1 + 1;
    }

    total_rows = menu_rows + queue_rows;
    max_rows = 15; // (160 - 18) / 9
    scroll_rows = total_rows > max_rows ? total_rows - max_rows : 0;
    start_y = 18 - scroll_rows * 9;

    // Draw menu at the scrolled position (it clips when off-screen).
    T_DrawActionList(start_y);

    // Draw queue below the menu.
    T_DrawQueuePanelAt(start_y + menu_rows * 9);
}

void T_DrawHUD(void)
{
    char line[96];
    int i;
    player_t *player = &players[consoleplayer];

    if (!T_Active())
        return;
    // Hide turn UI when the player is dead.
    if (player->mo == NULL || player->mo->health <= 0)
        return;
    T_TintFonts();

    // EXPLORE mode: no turn UI. Combat UI appears only once an enemy is
    // spotted. (The level-start controls hint was removed 2026-11-18: it
    // covered the HUD message line.)
    if (turnctrl.state == TS_EXPLORE)
        return;

    // Points readout shows reserved (queued) points separately:
    // "4/10 points" is spendable now, "(6 IN QUEUE)" is already
    // committed.
    if (turnctrl.queue_len > 0)
        M_snprintf(line, sizeof(line),
                   "TURN MODE - %d/%d points (%d IN QUEUE)",
                   turnctrl.tp, turnctrl.tp_max, turnctrl.queue_tp);
    else
        M_snprintf(line, sizeof(line), "TURN MODE - %d/%d points",
                   turnctrl.tp, turnctrl.tp_max);
    T_DrawTextCentered(2, line);

    if (turnctrl.state == TS_REACTION)
        T_DrawTextCentered(12, "ENEMY PHASE...");
    else if (turnctrl.state == TS_PULSE)
    {
        T_DrawTextCentered(12, "RESOLVING");
        // Keep the queue visible during the progress phase so commands
        // visibly pop off one by one as they execute.
        T_DrawQueuePanelAt(24);
    }
    else if (turnctrl.state == TS_PLANNING)
        T_DrawPlanningUI();
    else
    {
        // TARGETING / CONFIRM: the action list keeps drawing (left
        // column): it repaints the border-zone pixels every frame and
        // keeps costs/disabled states visible while targeting. The
        // old footer hint (T END TURN / BKSP UNDO / Z CLEAR / <> TURN
        // / ESC BACK) was removed 2026-10-29 as outdated and redundant:
        // the action list already shows END TURN, UNDO and TURN.
        T_DrawPlanningUI();
    }

    // Target markers removed: no floating numbers on enemy heads.
    // (Targeting is via Ctrl hold/release; the target list on the
    // right side shows options during targeting.)

    // Hit damage numbers now use the floating combat text system
    // (T_DrawFloatText, called from HU_Drawer so it shows in both
    // modes, above the health bar). The old single-number display
    // below is gone; MISS stays on the old system.
    {
        // MISS text: same system.
        {
            if (t_last_miss_mobj != NULL && t_last_miss_tics > 0)
            {
                int sx, sy;
                double depth;
                if (T_ProjectTarget(t_last_miss_mobj, &sx, &sy, &depth))
                {
                    sy -= (int)(8 * T_DepthScale(depth)) + (25 - t_last_miss_tics) / 2;
                    T_DrawTextHi(sx - T_TextWidth("MISS") / 2, sy, "MISS");
                }
            }
        }
    }

    // Target list (right side) and preview (bottom) while targeting.
    if (turnctrl.state == TS_TARGETING || turnctrl.state == TS_CONFIRM)
    {
        int y = 44;
        T_DrawText(224, y, "TARGETS");
        y += 10;
        for (i = 0; i < t_numtargets && i < 9; i++)
        {
            mobj_t *mo = t_targets[i];
            if (mo == NULL)
                continue;
            if (i == turnctrl.selected_target)
            {
                // Selected entry: bright highlight, chevron brackets,
                // cursor-shifted left so the shape change is visible.
                M_snprintf(line, sizeof(line), ">[%d:%s %d]<",
                           i + 1, T_TargetName(mo), mo->health);
                T_DrawTextHi(216, y, line);
            }
            else
            {
                M_snprintf(line, sizeof(line), "%d:%s %d",
                           i + 1, T_TargetName(mo), mo->health);
                T_DrawTextDim(224, y, line);
            }
            y += 9;
        }
        // Preview panel for the selected target (above status bar).
        {
            mobj_t *mo = T_TargetMobj(turnctrl.selected_target);
            if (mo != NULL)
            {
                t_combatstats_t st;
                int dist, dmin, dmax;
                player_t *pl = &players[consoleplayer];
                T_DeriveStats(pl, &st);
                dist = P_AproxDistance(
                    mo->x - pl->mo->x,
                    mo->y - pl->mo->y) / FRACUNIT;
                T_DamageRange(pl, mo, &st, &dmin, &dmax);
                {
                    const t_kitdef_t *kit = T_KitForWeapon(pl->readyweapon);
                    char gate[24];
                    T_KitGateStr(pl->readyweapon, gate, sizeof(gate));
                    if (kit->splash_radius > 0)
                        M_snprintf(line, sizeof(line),
                                   "[%d]%s HP%d R%d H%d%% D%d-%d SPLASH %d %s%s",
                                   turnctrl.selected_target + 1,
                                   T_TargetName(mo), mo->health, dist,
                                   T_HitChance(pl, mo, &st),
                                   dmin, dmax,
                                   T_CostFor(TA_ATTACK),
                                   T_CostFor(TA_ATTACK) == 1 ? "point" : "points",
                                   gate);
                    else
                        M_snprintf(line, sizeof(line),
                                   "[%d]%s HP%d R%d H%d%% D%d-%d %d %s%s",
                                   turnctrl.selected_target + 1,
                                   T_TargetName(mo), mo->health, dist,
                                   T_HitChance(pl, mo, &st),
                                   dmin, dmax,
                                   T_CostFor(TA_ATTACK),
                                   T_CostFor(TA_ATTACK) == 1 ? "point" : "points",
                                   gate);
                }
                T_DrawTextCenteredHi(148, line);
                if (turnctrl.state == TS_CONFIRM)
                    T_DrawTextCenteredHi(158,
                        "CONFIRM: F FIRE  ESC CANCEL");
            }
        }
    }

    // Kill banner draws last: on top of everything.
    T_DrawKillBanner();
}


int T_NumTargets(void)
{
    return t_numtargets;
}

// True if this mobj is a real combatant: has a melee or missile attack
// state. Shootable props with no attack (barrels) return false — they
// stay selectable as targets but never trigger combat markers/telegraphs.
boolean T_IsCombatant(mobj_t *mo)
{
    const mobjinfo_t *mi;
    if (mo == NULL)
        return false;
    // -rlspawn practice monsters are frozen sightings, never combatants:
    // one on screen neither starts nor prolongs a fight.
    if (mo->flags & MF_RLPRACTICE)
        return false;
    mi = &mobjinfo[mo->type];
    return mi->meleestate != S_NULL || mi->missilestate != S_NULL;
}

// Number of current targets that are real combatants (excludes barrels).
int T_NumCombatants(void)
{
    int i, n = 0;
    for (i = 0; i < t_numtargets; i++)
        if (T_IsCombatant(t_targets[i]))
            n++;
    return n;
}

mobj_t *T_TargetMobj(int idx)
{
    if (idx < 0 || idx >= t_numtargets)
        return NULL;
    return t_targets[idx];
}

void T_ValidateSelection(void)
{
    // Drop the selection if the target died, left sight, or the list
    // shrank. Called after pulses and turn changes.
    if (turnctrl.selected_target < 0
        || turnctrl.selected_target >= t_numtargets)
    {
        turnctrl.selected_target = -1;
        if (turnctrl.state == TS_TARGETING || turnctrl.state == TS_CONFIRM)
            turnctrl.state = TS_PLANNING;
        return;
    }
    {
        mobj_t *mo = t_targets[turnctrl.selected_target];
        if (mo == NULL || mo->health <= 0)
        {
            turnctrl.selected_target = -1;
            if (turnctrl.state == TS_TARGETING
                || turnctrl.state == TS_CONFIRM)
                turnctrl.state = TS_PLANNING;
        }
    }
}

// ------------------------------------------------------------------
// State dump (test harness)
// ------------------------------------------------------------------

void T_DumpState(const char *why)
{
    player_t *p = &players[consoleplayer];
    static const char *names[] = {
        "OFF", "EXPLORE", "PLANNING", "TARGETING", "CONFIRM",
        "PULSE", "REACTION", "ROUND_END"
    };
    const char *st = (turnctrl.state >= 0 && turnctrl.state <= TS_ROUND_END)
                     ? names[turnctrl.state] : "?";

    printf("[TURN] %-10s tp=%d/%d qlen=%d qtp=%d exec=%d state=%s sel=%d hp=%d pos=(%d,%d,%d) floor=%d ceil=%d angle=%u\n",
           why ? why : "-",
           turnctrl.tp, turnctrl.tp_max,
           turnctrl.queue_len, turnctrl.queue_tp, turnctrl.executing ? 1 : 0,
           st,
           turnctrl.selected_target,
           p->mo ? p->health : -1,
           p->mo ? p->mo->x >> FRACBITS : 0,
           p->mo ? p->mo->y >> FRACBITS : 0,
           p->mo ? p->mo->z >> FRACBITS : 0,
           p->mo ? p->mo->floorz >> FRACBITS : 0,
           p->mo ? p->mo->ceilingz >> FRACBITS : 0,
           p->mo ? (unsigned)(p->mo->angle >> 24) : 0);
    fflush(stdout);
}

// ------------------------------------------------------------------
// Phase 8: versioned standalone profile.
// ------------------------------------------------------------------

t_profile_t t_profile;

const char *T_ProfilePath(void)
{
    static char path[256];
    // Use the savegame directory if set, else current directory.
    // For the turn-based build, this is typically the working dir.
    M_snprintf(path, sizeof(path), "turn_profile_v%d.dat", T_PROFILE_VERSION);
    return path;
}

void T_ProfileInit(void)
{
    memset(&t_profile, 0, sizeof(t_profile));
    t_profile.version = T_PROFILE_VERSION;
    M_snprintf(t_profile.name, sizeof(t_profile.name), "HERO");
    t_profile.level = 1;
}

void T_ProfileLoad(void)
{
    FILE *f;
    t_profile_t tmp;
    const char *path = T_ProfilePath();
    f = fopen(path, "rb");
    if (!f)
    {
        // No profile yet; use defaults.
        T_ProfileInit();
        return;
    }
    if (fread(&tmp, sizeof(tmp), 1, f) != 1)
    {
        fclose(f);
        T_ProfileInit();
        return;
    }
    fclose(f);
    if (tmp.version != T_PROFILE_VERSION)
    {
        // Version mismatch; start fresh (future: migrate).
        printf("[TURN] profile version %d != %d; resetting.\n",
               tmp.version, T_PROFILE_VERSION);
        T_ProfileInit();
        return;
    }
    // Ensure name is NUL-terminated.
    tmp.name[T_PROFILE_NAME_LEN - 1] = '\0';
    t_profile = tmp;
    printf("[TURN] profile loaded: %s L%d XP%d\n",
           t_profile.name, t_profile.level, t_profile.xp);
}

void T_ProfileSave(void)
{
    const char *path = T_ProfilePath();
    char tmp_path[256];
    FILE *f;
    M_snprintf(tmp_path, sizeof(tmp_path), "%s.tmp", path);
    f = fopen(tmp_path, "wb");
    if (!f)
    {
        printf("[TURN] profile save failed: cannot write %s\n", tmp_path);
        return;
    }
    t_profile.version = T_PROFILE_VERSION;
    if (fwrite(&t_profile, sizeof(t_profile), 1, f) != 1)
    {
        fclose(f);
        printf("[TURN] profile save failed: write error\n");
        return;
    }
    fclose(f);
    // Atomic: rename temp to final.
    if (rename(tmp_path, path) != 0)
        printf("[TURN] profile save failed: rename error\n");
    else
        printf("[TURN] profile saved: %s L%d\n", t_profile.name, t_profile.level);
}

void T_GainXP(int amount)
{
    // XP/leveling scrapped: progression is purely equipment-based.
    (void)amount;
    return;
}

void T_AddStatPoint(const char *stat)
{
    // Stat points scrapped: progression is purely equipment-based.
    (void)stat;
    printf("[TURN] stat points disabled (equipment-based progression)\n");
    return;
}

void T_CountKill(mobj_t *target)
{
    t_profile.lifetime_kills++;
    // XP/leveling scrapped: progression is purely equipment-based.
    // (t_profile.xp/level/stat_points retained in struct for save compat,
    // but no longer used.)
}

// ------------------------------------------------------------------
// Kill banner: the screenshot-able kill moment. Latched on the first
// kill of an attack; the ticker counts it down in real time and the
// HUD draws it big over the game view. The death beat (see T_ExecAttack)
// freezes living monsters for ~2s so the death animation plays out
// underneath the banner.
// ------------------------------------------------------------------
static int t_killbanner_tics;
static char t_killbanner_title[32];
static char t_killbanner_sub[64];

void T_KillBanner(const char *title, const char *sub)
{
    // Always latch the newest kill: T_ResolveKill already keeps the
    // first kill of a multi-kill attack, so a fresh attack replaces a
    // stale banner instead of showing the old text.
    M_snprintf(t_killbanner_title, sizeof(t_killbanner_title), "%s", title);
    M_snprintf(t_killbanner_sub, sizeof(t_killbanner_sub), "%s", sub);
    t_killbanner_tics = 90; // ~2.5s at 35 tics/sec
}


static void T_TickKillBanner(void)
{
    if (t_killbanner_tics > 0)
        t_killbanner_tics--;
}

static void T_DrawKillBanner(void)
{
    if (t_killbanner_tics <= 0)
        return;
    T_DrawTextCenteredHi(70, t_killbanner_title);
    T_DrawTextCentered(82, t_killbanner_sub);
}

void T_CountDamage(int dmg)
{
    if (dmg > 0)
        t_profile.lifetime_damage += dmg;
}

