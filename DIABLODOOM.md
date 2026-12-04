# DiabloDoom — Diablo-style loot in Chocolate Doom

A mod of Chocolate Doom 3.1.1 that adds Diablo-style loot, equipment,
and a character screen to Doom.

## Phase 1: Loot backend (done)

- Every monster kill has a 70% chance to drop loot.
- 5 rarity tiers: normal, magic, rare, set, unique (~6% unique).
- 42 data-driven item definitions with Diablo names (Stone of Jordan,
  Harlequin Crest, etc.), equipment slots, grid sizes, and stats.
- Stats: weapon damage, strength, defense, life steal, vitality,
  magic find, movement speed.
- E: equip/use most recent item. Q: unequip all.

## Phase 2: Character screen (done)

Press **C** to open the character screen (single-player only). The game
pauses while the screen is open.

### Layout

- **Paperdoll** (left): helm, armor, weapon, shield, 2 rings, amulet,
  boots, gloves, belt, plus a **CLIPS** slot — passive, non-consumable
  clips (Piercing Rounds, Incendiary Shells, …) that grant stat
  bonuses to the equipped weapon.
- **Backpack** (right): 10×7 grid per page (70 cells), 1 page by
  default. Every vanilla backpack pickup unlocks one more page,
  up to 4 pages (280 cells total). Items occupy their grid_w ×
  grid_h footprint on exactly one page. Weapons lie horizontal,
  shaped like their sprites:
  pistol 2×1, shotgun/Super Shotgun/chainsaw 3×1, chaingun/rocket
  launcher/plasma rifle/BFG 3×2; potions 1×1.
- **Item icons**: guns show the loaded WAD's own pickup sprite (the
  art lying in the world) when the WAD carries one, so the screen
  matches the WAD in use; guns the WAD cannot supply — the pistol,
  which has no pickup sprite anywhere, and the super shotgun on
  Doom 1 / Freedoom 1, where SGN2A0 is missing — use embedded
  patches with real patch transparency, drawn through the same
  path as the WAD sprites; other items use the built-in icons.
- **Stats** (bottom): damage, defense, strength, dexterity, vitality,
  energy, resistances, life steal, magic find, movement speed,
  crit chance, crit damage.

### Mouse controls (two-click)

The UI uses click-to-pick-up / click-to-place (not hold-and-drag):

- **Left-click** an item: pick it up (cursor holds it).
- **Left-click** a valid equipment slot: equip it. If the slot is
  occupied, the items swap.
- **Left-click** a backpack cell: place the held item (top-left at the
  clicked cell). If the cell is occupied, the items swap Diablo-style:
  the blocking item comes onto the cursor and the held item takes its
  place, provided it fits the vacated space; otherwise nothing moves.
- **Left-click** empty space: nothing.
- **Right-click**: if holding a consumable, use it. Else if holding an
  item, cancel (stash it back). Else close the screen.
- **Hover**: tooltip shows name, rarity, damage, defense, durability,
  attributes, resistances, life steal, magic find, movement speed.
- **ESC** or **C**: close (stashes any held item).
- **Tab**: cycle backpack pages, then gear slots, then back to
  page 1 (with one page unlocked, this is just backpack <-> gear).

### Rarity colors

- Normal: white/gray
- Magic: blue
- Rare: yellow
- Set: green
- Unique: gold/purple

### Fallbacks

- **E**: equip/use most recent backpack item (Phase 1 behavior).
- **Q**: unequip all to backpack.

### Limitations (Phase 2)

- Placeholder visuals: items are rarity-colored boxes with the item's
  initial letter. Custom 2D art is Phase 3.
- Two-click interaction, not drag-and-drop.
- Single-player only. The screen does not open in multiplayer.
- Equipment resets on save/load and new game (Phase 1 limitation).
- No boot/glove items in the loot pool yet.

## Phase 3 (planned)

- Original 2D art/icons for every loot item.
- Convert and pack artwork into Doom-compatible assets.

## Ammo

Every weapon carries its own magazine and needs ammo to fire: pistol 10
(1/shot), shotgun 20 (2/shot), chaingun 10 (1/shot), chainsaw 6 (1/shot),
except fists, which carry no magazine and need no ammo,
rocket 20 (10/shot), Super Shotgun 8 (8/shot), BFG 20 (20/shot). Plasma
has no magazine — its heat *is* the ammo. Ammo is infinite
(2026-11-07): a magazine refills to full at once when its reload
finishes. The reload happens only when the magazine is empty —
Energy scales the capacity (base +1 per point of gear Energy),
so Energy sets how many shots fit before the reload animation:
the reload animation's duration IS the weapon's cooldown in tics
(2026-11-07: the kit's `cooldown` field is the number of tics,
so a cooldown of 0 reloads instantly and the magazine refills
the moment it empties). Plasma's heat still drains over time,
and rocket charges still regenerate. Ammo pickups are gone entirely: every map-placed
ammo pickup now spawns a random Diablo item instead, and Mana Potions
no longer drop from kills (any you already carry still works). The status bar's left AMMO area shows your
ready weapon's current magazine (remaining heat capacity for plasma).

### Implementation notes (moved from AGENTS.md 2026-12-04)

Every weapon with a magazine requires ammo to fire (`T_KitCanFire`, deny
`NO AMMO`), spent per shot (`T_KitSpendAmmo`).

- Capacities/costs: pistol 10/1, shotgun 12/2, chaingun 10/1, chainsaw
  6/1, rocket 20/10, SSG 8/8, BFG 20/20, plasma 125/20 (a normal magazine:
  about 6 shots, then the reload; the `ammo_inverted` kit field and its
  code stay, unused). Energy adds +1 capacity per point (`T_KitMaxAmmo`).
- A magazine refills to full at once when its reload finishes, and the
  reload happens only when it is empty (`T_KitRefillAmmo`, when the reload
  animation reaches the ready state, or at once on the emptying shot for
  0-cooldown weapons). Guns with no reload segment (chaingun, rocket,
  chainsaw) hold the chain on the fire state for the cooldown on the
  emptying shot. The magazine counter (`t_ammo`) resets to full on a weapon change
  (`T_KitOnWeaponChange`).
- The reload animation's duration IS the weapon's cooldown in tics (the
  kit's `cooldown` field): tune the field to tune the reload. The chain is
  split at the fire state: attack frames scale with the AS stat (the kit's
  tp_cost, by tp_cost / 4; 4 is vanilla speed), reload frames with the
  cooldown. The reload segment plays only on the emptying shot; a normal
  shot goes straight from the fire state to the ready state, replicating
  the skipped ReFire's refire bookkeeping. The shotgun's pump is its
  reload. Ladder (tics): chainsaw 9, chaingun 9, pistol 9, rocket 21,
  plasma 20, shotgun 34, BFG 20, SSG 52.
- Dexterity tightens the spread: the shotgun cone, the chaingun's refire
  cone and the pistol's refire spread scale by `100 / (100 + 2*Dex)`
  (effective Dex = 10 + gear). The pistol's first shot and the SSG's own
  spread are untouched.
- No raw ammo exists in the world: map-placed ammo is replaced by a random
  Diablo item at spawn, and monster drops are only `P_DropDiabloLoot`
  (70%). "Ammo" survives as the passive FOCUS paperdoll slot (Piercing
  Rounds, Incendiary Shells, …), stat bonuses for the equipped weapon.

## Weapon pickups

Walking over a Doom weapon (map-placed or dropped by an enemy)
grants a Diablo item **of that same weapon type**, rolled on the
usual rarity table — Normal through Unique, with your magic find
applied — first acquisition or duplicate alike. So a shotgun on
the ground might become a plain Shotgun, a magic Vampiric Shotgun,
or a rare Splitting Shotgun. The tier tables have gaps: not every
weapon type has a Set or Unique variant yet (there is no unique
pistol), and a roll that lands on a missing tier is re-rolled, so
those weapons simply can't produce that tier for now. If the
backpack has no room for the item, the weapon stays on the ground.
This matters because magazines refill on reload: the classic "walk
over a duplicate for its ammo" almost never applies here, so
without the item grant a repeat pickup would do nothing at all.

Weapon item names follow the WAD being played: when a WAD renames
a Doom weapon in its DEHACKED strings, item names built around
that weapon inherit the new name — under Freedoom the chaingun is
the "minigun" and the chainsaw the "ripsaw", so you get Miniguns
and Vampiric Ripsaws. Two of Freedoom's names are shortened for
display because they're too long to sit inside an item name:
"SKAG 1337" shows as just SKAG (so, a Wizard's SKAG),
"Pump-Action Shotgun" as just Shotgun, "Double-Barrelled
Shotgun" as Dbl Shotgun, "Polaric Energy Weapon" (and "Polaric
Energy Cannon" in WADs that call it that) as Nrg Cannon, and
"Angle Grinder" as Grinder. Bespoke names
(Unmaker, Old Painless) and all non-weapon items (helms, boots,
rings…) keep their Diablo names, and the pistol keeps its name
too — it has no pickup string to inherit from.

**Ram Altman** is a Unique amulet that sustains its wearer with life
leech and replenish — and every kill the wearer makes raises a
previously killed enemy back to life, never the one just killed.
The first kill on a level raises nothing: there is no older corpse
yet. An enemy raised by the amulet drops no loot when killed again.
It is the wasted-RAM joke made into an item.

## Explore / combat

Since 2026-11-18 combat is real-time by default: monsters fight as in
Doom and Right Ctrl fires; your gear's AD/AP, attack speed, cooldown and
magazines still apply. Launch with `-turnbased` for the turn-based
combat below.

With `-turnbased`, the game is not always turn-based. **Explore** freely with WASD + arrows
(real-time movement); walking over loot picks it up. When an enemy
**spots you**, the game switches to **turn-based combat**: queue actions
(W/S/A/D move, F attack, Space use), then press **T** to execute them
in order, then enemies act. Clear all visible enemies to return to
exploring. Barrels never start combat but can still be targeted with
Tab. **G** auto-paths to the nearest loot during combat (walk to loot
while exploring).

## Enemy health bars

Attacking a monster puts it in a 32-entry window of the most recently
attacked monsters — including one the player shot at but missed (its
bar shows at full HP, since no damage was dealt). The **lowest 4 by absolute HP** get a health bar
drawn **above the monster's head** in the game view — a dark box with
a fill proportional to HP (green above 50%, yellow 25–50%, red below
25%). Bars show in **both turn and explore mode**, and disappear
**10 seconds after combat ends**. Killing a monster removes its bar;
bars never show on barrels. The bar **shrinks with distance** — it
scales with the monster's depth from the camera, like the sprite
itself, so it reads as a 3D object rather than a fixed-size overlay,
and its gap above the head scales with it.

When the player damages a monster, the damage number also appears
as **floating text above the health bar**: it rises and fades out
over about a second. Each hit shows its own number, so quick
successive hits show separate numbers. Like the bar, the number only
appears for monsters the player damaged, and it disappears when the
monster dies.

## Essence (salvage / repair)

Junk loot is salvage fuel. **S** in the character screen salvages the
held (or selected backpack) item into **Essence** — Normal 1, Magic 3,
Rare 8, Set 15, Unique 25. **R** repairs the held (or
selected backpack) item to full durability, pro-rated by tier and how
much durability is missing. Your Essence total shows in the inventory
header and is saved with your game.

## Defense & durability

Armor works like Diablo 2. Your helm, armor, boots, gloves and belt
each carry a **Defense** value (hundreds to thousands on good gear);
the total is your Defense rating. It doesn't reduce damage — it makes
monsters **miss**: the tougher the monster and the lower your Defense,
the more often it hits, and a landed hit deals full damage. Shields
don't add Defense. Dexterity also feeds Defense: your rating gets
Dex / 4 on top of gear (Diablo 2's base Defense Rating).

Those five pieces also wear out. Every hit that lands on you knocks
1 point off a random worn piece. At 0 durability a piece is broken:
it keeps its other stats (+Strength, resists, ...) but adds no
Defense until repaired. Repair with **R** for Essence — or pick up a
vanilla Doom armor suit (green or blue) or a megasphere, which
restores every equipped piece to full for free. The +1 armor bonus
shards don't repair. Hover any piece in the character screen to see
its durability.

A successful **green** armor pickup also grants one random
armor-slot item (helm, armor, boots, gloves, or belt — shields
excluded) straight into the backpack, rolled with the kill-drop
rarity table. If the backpack cannot fit it, the item spawns at
your feet instead, collectable after freeing space. Blue armor and
megaspheres repair only; they grant no loot. Vanilla armorpoints
themselves are unchanged for now.

## Building

```sh
mkdir build && cd build
cmake -DCMAKE_BUILD_TYPE=Release ..
make -j$(nproc) chocolate-doom
```

Run with a Doom IWAD (e.g., FreeDoom):
```sh
./src/chocolate-doom -iwad freedoom1.wad
```

## Driver Command System

DiabloDoom on Muse VMs (`D_OnMuseVM()` — `JARVIS_FQDN` contains `metaaivm.com`) uses a persistent FIFO (named pipe) at `/tmp/doom_cmd.txt` for automation. The game creates the FIFO at startup via `mkfifo()` (only on Muse VMs), opens it `O_RDWR|O_NONBLOCK`, and keeps the fd open for its lifetime. Workers write commands with e.g. `echo "WALK" > /tmp/doom_cmd.txt`; each tick the game drains available bytes without blocking, splits on newlines, and executes each command.

No polling, no file creation/deletion per tick — just a pipe.

### Commands

> Note (2026-11-03): this table is the original command set. The driver has since grown (GOTO, USE, SNAP_WALL, SURVEY, WAIT, KEYS, EQUIP, UNEQUIP, SAVE, LOAD, QUIT, and more); the full current command reference is in `agent/SYSTEM_PROMPT.md` under Command Reference.


#### Explore Mode Only
These work only in explore mode (`T_InExplore()`). Ignored in combat.

| Command | Action |
|---------|--------|
| `WALK` | Walk forward until an enemy, loot, block, or combat stops it; `WALK <angle>` (-90..+90, negative left) turns first, then steps 96 units. Triggers `P_TouchSpecialThing` for overlapping pickups (walk-over loot). |
| `TURNL` | Turn left 45 degrees. |
| `TURNR` | Turn right 45 degrees. |

#### Combat Mode Only
These work in turn-based combat (when `T_Active()`). They queue actions (1 point each for moves, variable for attacks).

| Command | Action | Point Cost |
|---------|--------|---------|
| `ATTACK` | Queue attack on selected target. | Varies by weapon |
| `MOVE_FWD` | Step forward (facing-relative). Kiting: use to close distance. | 1 point |
| `MOVE_BACK` | Step back (facing-relative). Kiting: back away from melee attackers. | 1 point |
| `STRAFE_L` | Strafe left (facing-relative, no camera turn). | 1 point |
| `STRAFE_R` | Strafe right (facing-relative, no camera turn). | 1 point |
| `END` | End turn. Executes the queued actions, then advances the turn. | — |

#### Both Modes

| Command | Action |
|---------|--------|
| `COLLECT` | Auto-loot nearest Diablo loot (pathfind + pick up). |
| `SCREENSHOT` | Capture a timestamped screenshot (`diablodoom_<ts>_NN.png` under `doomshots/`) from the game framebuffer. |
| `INVENTORY` | Toggle character/inventory screen (C key equivalent). |
| `RESPAWN` | Confirm respawn after death (manual corpse-run). Player stays dead at 0% until this is sent. |
| `SAVE` | Save the game. `SAVE` (or `SAVE 0`) writes the autosave slot 0 (`progress_auto1.dat` + `doomsav0.dsg`); `SAVE n` with n = 3–5 writes manual Doom savegame slot n (only inside a level). Other slots are refused with a log line. The autosave is skipped when there is nothing to save — outside a level (intermission, finale, title) or during a load. |
| `QUIT` | Quit without saving: a clean shutdown from inside the game (use it instead of killing the process, which throws away the buffered log). It flushes the log and any queued screenshots and exits, skipping the ENDOOM screen (which would wait forever for a keypress). To save first, send `SAVE` (or `SAVE n`) before `QUIT`: the driver runs one command per tic, so the save lands before the quit. The old `QUIT n` form still quits, but saves nothing and logs that `SAVE n` must come first. Under `-rlenv` a capturing instance writes its last replay segment first. |

### Combat Movement (Kiting)

In turn-based combat, use movement commands to kite melee attackers:

- **Guns only**: Keep distance from melee enemies. `MOVE_BACK` to create space, `ATTACK` to shoot, repeat. Never let a Demon reach melee range.
- **Fists**: Do not fight. `MOVE_BACK` / `STRAFE_*` to disengage, then explore for a weapon.
- Movement costs 1 point per step. Queue moves + attacks, then `END` to execute.

### Examples

```
# Explore: walk forward, turn, walk
WALK
WALK
TURNL
WALK

# Combat: kite a Demon with a pistol
MOVE_BACK
ATTACK
ATTACK
END

# Combat: disengage with fists (run away)
MOVE_BACK
MOVE_BACK
END

# Death: screenshot, then respawn
SCREENSHOT
RESPAWN

# End of session: save slot 0, then quit
SAVE
QUIT

# Save manual slot 3, then quit
SAVE 3
QUIT
```

### Implementation

- Driver FIFO: `src/diablo/t_turn.c` — `cmd_init()` creates `/tmp/doom_cmd.txt` via `mkfifo()` (Muse VM only), opens `O_RDWR|O_NONBLOCK`; `cmd_drain()` reads available bytes each tick without blocking; `cmd_dispatch()` executes each line.
- Explore movement: `WALK` teleports + manual `P_TouchSpecialThing` check (see `cmd_dispatch` WALK handler).
- Combat movement: `T_DoMove(dir)` in `src/diablo/t_action.c` — queues `TA_MOVE_*` actions.
- Combat attacks: `T_DoAttack()` in `src/diablo/t_action.c`.
- Loot: `T_DoCollect()` in `src/diablo/t_action.c`.
- Respawn: `P_DoCorpseRespawn()` in `src/doom/p_inter.c`.
- Death exits combat (2026-11-07): when the player dies, the turn controller calls `T_EnterExplore()` — both at the end of the progress phase and at the end of the enemy phase — so a death mid-pulse does not leave the game wedged in PLANNING at hp 0 with no respawn path (the 10:00 run sat 7+ minutes that way). The player stays dead at 0% in EXPLORE until RESPAWN is sent.

## DiabloDoom — Turn Based Combat Mode Spec

> Distilled from the September 2026 build plan. This section is the turn-based
design record (formerly SPEC.md, merged into this file 2026-11-03).
> Status note (2026-11-03): turn-based combat has shipped and runs daily;
> the phased build sequence and pre-implementation gates below are historical,
> not pending work. Edit this section directly — it is meant to be edited.

### Pitch

**First-person XCOM.** A turn-based looter-shooter inside DiabloDoom with
persistent Diablo-style character growth and a public Threads progression
history — without manual aiming.

Select a visible enemy, preview the odds, confirm the action. Every input
is discrete; every drop develops one named hero across levels and sessions.

### What stays / what changes

**Keep:** Doom maps, first-person presentation, the Diablo
inventory/equipment system.

**Add:** numbered targets, Tempo turns, equipment-based progression,
persistent loadouts, tactical reactions.

**Prove first:** one complete map, six weapons, one named hero, one public
character history.

### Status bar Diablo-fication

The classic status bar is being converted to Diablo character readouts,
one panel at a time. The bar stays; only the panels change.

- **ARMS → equipped weapon panel** (done, `ee1ee623`). The classic 2–7
  weapon ownership boxes are retired. The ARMS section now shows only the
  weapon equipped in the Diablo inventory: item icon + aggregated damage
  range, or the fist sprite when the slot is empty, holds a disabled
  gun, or holds a non-weapon item (a ring, an amulet — fists are the
  fighting weapon then). See `ST_drawDiabloWeapon` in
  `src/doom/st_stuff.c`.
- **AMMO → classic restored** (done). The left ammo readout is back to
  classic Doom: baked-in `AMMO` label with big red numbers showing the
  ready weapon's Diablo magazine counter (not a vanilla pool), via the
  `w_ready` widget in `src/doom/st_stuff.c`. No custom text rendering.
- **Right ammo counts → AD/AP/AS/CD panel** (done). The four per-type ammo
  counters (and their `BULL`/`SHELL`/`RCKT`/`CELL` labels, painted over)
  are replaced by a stat block, `ST_drawTurnKits`: damage (`AD x-y` for
  AD guns, `AP x` for AP guns — never both), attack speed (`AS x`), and
  cooldown (`CD x`, the reload duration in tics), each on its own row.
  The defense rating (the total Defense rating: gear Defense plus Dex/4)
  moved out of the panel (2026-11-07) and was then dropped entirely
  (2026-11-07): the armor panel is too narrow to fit both the
  durability and DEF clear of the key slots, so DEF is not shown
  rather than crammed in. The armor durability is just the tallnum
  widget again (2026-11-07): with DEF dropped and no DUR label, it
  is a single number, so the large digits are back (the small-text
  DUR/DEF stack was tried and reverted the same night). Transparent
  background (2026-11-07) — just the text on the status bar, no
  black box. No gate row: plasma shows no heat entry, and rocket
  charges are gone (2026-11-07). Text is single-pass (no shadow) for
  crispness.

### Five design pillars

1. **Selection, not aiming.** Choose a numbered visible enemy, inspect the
   outcome, confirm. No free-aim shooting, manual turning, or
   crosshair-derived hit chance.
2. **Weapon identity.** AD, AP, attack speed, charge, ammo, and cooldowns
   explain how a gun plays.
3. **Loot changes tactics.** Affixes alter costs, scaling, reactions, or
   cooldown timing — not just damage.
4. **One persistent hero.** Name, equipment, inventory, and
   lifetime feats survive every session.
5. **Doom remains Doom.** First-person camera, maps, monsters, and
   sounds stay intact.

### Explicit non-goals (v1)

- No ground-target cursor; offensive actions always name an enemy.
- No true anatomical hitboxes; aimed choices modify the resolved attack.
- No squad turns, netplay, demo compatibility, or multiplayer sync.
- No automatic Threads bio edits (no API endpoint exists).
- No campaign-wide rebalance before the core loop proves itself.

### Difficulties

Three Diablo-style difficulties, replacing Doom's five skill levels:

| Menu | Internal skill | Behavior |
|------|---------------|----------|
| NORMAL | `sk_medium` | Standard. |
| NIGHTMARE | `sk_hard` | Harder monsters. |
| HELL | `sk_nightmare` | Fast, respawning monsters (keeps the confirm prompt). |

The New Game menu shows text labels (`M_DrawNewGame` in
`src/doom/m_menu.c`); `-skill 1/2/3` maps to the same three levels.

### Hard input rule

**No action may require scalar, analog, cursor, or crosshair input.**
Turn mode accepts discrete choices only: directions and actor IDs.
Mouse position, stick angle, turn duration, and crosshair placement never
affect an action's target or hit chance. If the player ever needs to steer
a reticle, rotate manually, or choose a ground point, the input contract
has failed.

---

### Explore mode / turn based combat mode split

The game is **not** always turn-based. Two modes:

**explore mode** — free real-time movement (WASD + arrows, Chocolate Doom's
default bindings). The normal Doom ticker runs; enemies are frozen solid
(`P_MobjThinker` skips non-player `MF_COUNTKILL` mobjs). Barrels, loot,
doors, and the world tick normally. Walking over loot picks it up via the
standard touch path. The HUD shows a minimal `EXPLORE` header; no points, no
queue, no action list. G (auto-loot pathing) is disabled in explore mode —
walk to the loot instead. F/Tab targeting is disabled: there is nothing
to fight.

**Automap: explore-only, inverted (2026-10-31).** The player can
toggle the automap in explore mode (Tab, the vanilla map key — the
turn input layer passes it through instead of swallowing it, as it
used to). The moment turn-based combat starts, the map hides:
`T_EnterCombat`, the mini-combat entry (`T_StartCtrlTargeting`
from explore), and the passive-damage planning entry
(`T_EnterPassiveCombat`) all clear `automapactive`. The map is an
explore-mode tool; combat planning needs the 3D view, not the map
overlay.

**turn based combat mode** — exactly as described in Core loop below.
Triggered the moment an enemy AI **acquires the player as its target via
line of sight** (`T_ExploreDetect()`): sight within the monster's front
180-degree arc, or an already-acquired monster regaining LOS. The player
merely *seeing* an enemy only drives the HUD target markers; it never
starts combat. The HUD flips to `TURN MODE - ROUND 1` with a "X spots
you!" callout, and the player plans with 10 points. Enemies that acquired
the player but are not visible get an "X is hunting you!" telegraph
before the first progress phase. When the queue drains with no
combatants left, the game returns to EXPLORE — and every monster
forgets the player (targets and stale gunshot noise are cleared), so
the next encounter starts from a clean detection state.

**Hearing alerts but never starts combat** (changed 2026-10-19): a
monster that hears the player (sector `soundtarget`, vanilla `A_Look`
hearing — no sight check) is alerted exactly as before — it takes the
player as its target and plays its wake sound (`[TURN] detect: X
heard the player`). Explore-mode monsters stay frozen, so it does not
move until a fight starts — but it *begins* that fight already
targeting the player. Combat itself only begins when acquisition
happens through the LOS path: the player comes into the alerted
monster's view and the already-acquired branch triggers the fight
with a target the player can actually see. Before this change,
hearing alone started combat through walls, and the player faced an
empty target list while the fight re-triggered in a loop.

**What counts as a combatant:** `T_IsCombatant()` — the mobj's type has a
melee or missile attack state in `mobjinfo`. Barrels and other shootable
props with no attack are **not** combatants: they never trigger combat,
never get numbered markers, never telegraph. They remain in the Tab
target list so the player can still shoot them deliberately.

**Voluntary fights:** hold Ctrl in explore mode to enter mini-combat
targeting — a single-turn attack on a barrel, prop, or enemy without
starting a full fight. Releasing Ctrl with no target fires in the facing
direction (for shootable walls/secrets that aren't targetable mobjs).
The FIFO driver's `ATTACK` is the same entry (start + confirm in one):
in explore it queues the target-less attack and holds planning. Since
2026-10-23 the entry cannot abort on an attack refusal (kit cannot
fire / points / ammo): the refusal message stands, nothing is queued, and
planning holds — ATTACK from explore doubles as the agent's freeze
against passive damage (damaging floors tick in real time while the
vision loop thinks; planning replaces the world tick entirely). The
agent deletes the queued attack with the FIFO `UNDO` command
(Backspace parity, added the same day), queues movement to 0 points, and
ENDs to execute its way out. Passive damage never cancels a GOTO —
the walk rides out the ticks at run speed (forwardmove[1]) — so a
plain GOTO to the last safe stamp is the sprint-out gear, and the
freeze-escape is for exits that need thought.

**Passive-damage auto-trigger (2026-10-29):** a health drop in explore
mode now enters mini-combat planning on its own, damage-first
immediately after `P_Ticker()` in `T_ExploreTick()`, with no attack
queued, no autosave, no spotter message, and no exclusions for now.
It fires only on landed damage (blocks, godmode, and invulnerability
do not drop health, so they do not fire), never at health zero or
below (deaths take the normal path), and never during planning or
the progress phase — the check lives only in `T_ExploreTick()`, which
runs only in explore mode. Entering planning freezes a running
GOTO/WALK by itself (their ticks stop in planning); it does not
cancel them, so they resume on return to explore unless the agent
issues a new movement command. The agent must never END with an
empty queue while standing on a hazard, or it will return to
explore, take damage again, and re-enter planning. `T_EnterExplore()`
clears the stale `mini_combat` flag, and re-baselines the health
tracker so damage taken during the progress phase alone does not
re-trigger on the first explore tic after a safe escape.

**Design intent:** the Diablo farm loop (walk room to room, grab loot,
build the character) stays frictionless; the XCOM tactical layer appears
only when an enemy spots the player. Combat entry is on acquisition,
combat exit is on clear (no combatants left when the queue drains).

---

### Core loop

#### Tempo

Each round begins with **10 Tempo Points**. ("Tempo" avoids colliding
with the League-style AP stat.) The player commits actions until points are
exhausted or chooses End Turn. Status effects advance once per round;
weapon cooldowns, charges, and inverted-ammo drain tick on wall-clock time instead —
every game tic via `T_TickCadence`, independent of round boundaries
(1 round = 10 seconds = 350 tics). Each committed action resolves
through a bounded simulation pulse.

#### Baseline action costs

| Action              | Points                          |
|---------------------|-----------------------------|
| Select / cycle target | 0                         |
| Facing-relative step (WASD) | 1                  |
| Use / interact     | 2                           |
| Attack selected enemy | Derived from attack speed |
| Undo last queued action (Backspace) | 0 (refunds points) |
| Clear queue (Z)     | 0 (refunds all points)          |
| Inventory / character screen (C) | 0 (free; owns input while open) |
| End turn            | 0 (always legal; listed last as the exit row) |

`attack_cost = clamp(2, 8, ceil(base_cost / attack_speed))`

#### Turn flow (queued actions, FIFO execution)

1. **Acquire** — every line-of-sight enemy gets a stable number + list entry.
2. **Select** — cycle or press a number; inspect hit chance, damage, cost,
   HP, cover.
3. **Queue** — planning actions (move, use, attack) ENQUEUE and
   reserve points immediately. The queue shows each entry with its cost and
   the total reserved points. Unaffordable actions are dimmed and cannot be
   queued. Backspace removes the last entry (refunds points); Z clears the
   whole queue (refunds all points).
4. **Progress** — Enter (or T) unfreezes the world into the *progress
   phase*: the queue drains FIFO in real time while the game runs —
   enemies move, shoot, and die around the player. There is no enemy
   phase; the player's queued commands simply play out inside the
   running game. The queue panel stays visible, entries popping off as
   they execute. When the queue is empty, a fixed 0.5 s (18-tic) settle
   runs, then the game returns to planning — or to explore, if no
   combatants remain. END TURN still teleports the camera back to the
   turn start first. T with an empty queue still runs a brief
   progress/settle phase, so it always advances the game. Dying clears
   the queue immediately and ends the phase; the death flow takes over.
   WoW Forever event: until end of Wednesday 2026-11-11 PT, the
   player being idle for more than 30 seconds of real time plays an
   original "zug zug" grunt (DSZUGZUG in the avatar wad), once per
   idle period, as a Warcraft-style idle acknowledgement. Any
   keyboard/mouse input or driver command counts as activity and
   re-arms it; it only fires in a live single-player level. The date
   gate in `D_UITickIdle` self-expires, so the sound simply stops
   after the event. The play is guarded: DSZUGZUG exists only in
   the avatar wad, so the code checks the lump is loaded and
   silently skips the sound when running without `-file` (an
   unguarded play would `I_Error` out of the game on the missing
   lump).
5. **Preview** — during planning, the first-person camera follows queued
   moves (no game logic, just the view), so the player sees where the
   queue goes before committing. UNDO steps the camera back; Z clears
   the queue and resets the camera to the turn start.

**Queue rules:**
- Movement entries snapshot their world-space direction at queue time
  (e.g. STEP E); turning the view afterward does not change them.
- Attack entries snapshot the target actor; at execution the target is
  revalidated — if it died or became invalid, the attack skips gracefully,
  refunds its points, and the drain continues.
- Movement uses `P_XYMovement` (the normal game movement code) with wall
  sliding (`P_SlideMove`), matching explore-mode behavior. Blocked moves
  slide along walls instead of stopping dead. `P_ZMovement` runs after
  each turn-based step so stairs climb the same as explore mode.
- **Step distance is 24 units × the movespeed multiplier**, and steps
  **animate smoothly** over the pulse at keyboard run speed instead of
  teleporting: the preview
  landing spot and the executed landing spot are the same computed
  target. Preview z-snaps at most one step (24 units); larger drops
  fall via gravity. (Movement rework, 2026-10-19.)
- Every movement path — turn steps, GOTO, WALK, and keyboard thrust —
  takes its displacement from the one shared scaling function
  `D_ScaleDisplacement` (d_diablo.c), so the movespeed modifier means
  the same thing everywhere; step duration scales by the same factor
  inverted (`D_ScaleMoveTics`). (WALK ignored the modifier until
  2026-10-22, when the scaling was unified.)
- GOTO movement is momentum-based (2026-10-22): the walker thrusts
  with the keyboard's own `P_Thrust` (run increment
  `forwardmove[1] * 2048`, scaled inside P_Thrust) and ground
  friction shapes the velocity — it spools up over ~10 tics, cruises
  at the keyboard's ~16.7 u/tic terminal, and brakes by thrust
  reversal past a waypoint, exactly like manual play. (It previously
  assigned a flat 16 u/tic velocity, which read as unnaturally fast
  on the short hops G-to-loot makes.)
- Input locks while the queue drains.
- Dying clears the queue immediately and ends the progress phase.

**Resolution rule:** An attack turns to face its snapshotted target at
execution — not an instant snap, but an aim turn at an AS-dependent
rate (2026-11-07): the facing rotates toward the target at
`T_AimTurnRate` (ANG90 in 10 tics at tp_cost 4, scaled by 4/tp_cost,
so faster AS turns faster), and the gun fires only when the facing
is aligned with the target. The turn adds real time (turn time +
attack interval); a target that dies or is removed mid-turn skips
the shot with a TP refund. Steps are facing-relative (W/S
forward/back, A/D strafe) and never change facing. The left/right
arrows rotate the view 45 degrees for free — that is view control,
not aiming: targeting is still numbered selection, so the no-aiming
contract holds. View turning is immediate and never queued.
Selection, cancellation, undo, and clear are free; Points are
reserved at queue time, so browsing targets never changes world
state.

**Inventory rule:** opening the character screen costs no points. Equipping or
consuming an item does. Grid organization stays free.

**Auto-loot rule:** the HUD shows "Loot nearby, press G to loot"
when loot is in reach — or "Loot nearby, but backpack full" when
`D_BackpackFull` says the pack can take no item of any size, since
inviting a COLLECT that can only refuse the loot would be a lie. **COLLECT -- the contract.** COLLECT is an autonomous walk to loot,
never an instant move or a teleport. Explore mode only.

1. **Reachability first.** `T_DoCollect` (setup) gathers up to 32
   candidates -- Diablo loot drops and player corpses -- nearest
   first, and runs the grid pathfinder (`T_FindPathTo`) on each in
   that order (an unreachable candidate is skipped: "[COLLECT] loot
   N unreachable, trying next"). Candidates are limited by a
   **distance threshold of 512 units** (16 grid cells, cartesian;
   `T_LOOT_MAX_DIST`): loot beyond it is not a COLLECT target, and
   the "Loot nearby, press G to loot" prompt applies the same
   threshold (shared scan rule), so the two never disagree about
   range. If no Diablo candidate is
   reachable, it tries the nearest vanilla pickup within 512 units
   the same way -- except an ammo cache when no magazine has room
   for it: `P_GiveAmmo` would refuse it on arrival (magazines
   refill on reload, so full is the steady state), so a
   useless cache is not a target and COLLECT returns false. If the
   magazines fill during the walk itself, the walk ends on arrival
   with "MAGAZINES FULL." instead of the stuck watchdog. **Every
   candidate with a path is queued**, nearest first; COLLECT hands
   them to the GOTO walker one at a time (point 2). **If none has
   a path, `T_DoCollect` returns false** and
   nothing else happens: no walk starts, the HUD shows "NO
   REACHABLE LOOT.", and the caller ignores the request. (The loot
   prompt shares this scan -- it lights only for loot COLLECT could
   actually path to.)
2. **COLLECT delegates the walk to GOTO** (2026-10-22). COLLECT
   owns target selection only; all movement belongs to the GOTO
   walker. Setup hands the first candidate's position to
   `T_GotoStart` as a destination: GOTO pathfinds once, stores the
   waypoints (the last one is the exact destination, not its cell
   centre, so the walk ends standing on the item), and glides
   through them on momentum. `T_CollectTick` runs once per game
   tick (from `T_ExploreTick`, after the world tick) as a mission
   monitor, reading how each leg ended via `T_GotoResult`
   (arrived / blocked / no path / cancelled). A blocked leg is
   re-planned once from where the player stands; a leg that fails
   again -- or finds no path -- advances COLLECT to the next
   queued candidate.
3. **The walk owns the player.** While a walk is active, movement
   input is blocked on both channels: the local player's movement
   keys do nothing (`P_MovePlayer` returns early while a walk is
   active), so held keys can't fight the walk or keep resetting its
   stuck watchdog, and queued driver commands wait -- only
   diagnostic commands (SCREENSHOT, CAPTURE, VERSION, ...) pass
   through. COLLECT cancels GOTO and WALK when it starts; only one
   autonomous walk runs at a time.
4. **The walk ends.** On pickup (the target leaves the world:
   "LOOT COLLECTED."); on arrival with the target still in the
   world (the pickup sweep refused it -- backpack full, armor not
   an upgrade, or a filled ammo cache: "MAGAZINES FULL."); when
   every queued candidate's leg has failed ("CAN'T REACH LOOT." --
   a leg physics refuses aborts after ~1 second without progress:
   the BFS said walkable, physics disagrees); on a 20-second hard
   cap ("COLLECT TIMED OUT."); and **immediately when combat is
   encountered** -- combat entry cancels the walk, as do leaving
   explore mode or dying. Cancelling zeroes the player's velocity:
   no coasting.

**Pathfinding rule** (2026-10-21): the BFS tests what movement
tests. A step between cells requires the segment between the two
centres to be standable at its quarter points as well as at both
centres, with the 24-unit step rule chained across consecutive
samples, and every sampled position must fit the player's full
height between floor and ceiling -- the fit rule `P_TryMove`
enforces but `P_CheckPosition` alone ignores, whose absence let
the BFS route through closed doors (zero ceiling gap) that the
walk then wedged against. (Quarter points, not just the midpoint:
a face sitting exactly on the shared cell boundary is only touched
by the centre and midpoint boxes, never overlapped, so the checks
passed while the swept body wedged on it.) The walk steers to cell
*centres* -- the same points the BFS samples; an earlier aim
expression overflowed to the cell corner and wedged walks against
wall junctions (fixed 2026-10-21; GOTO waypoints had the same bug).
World-to-grid conversion is floor division: C's truncating `/`
registered negative coordinates one cell too high, so every grid
consumer reasoned about the wrong cell in negative territory.

**Stall recovery** (2026-10-21): if a GOTO or COLLECT walk makes
no progress for ~0.4s, it briefly steers to the centre of the
player's current cell before resuming. A player standing off-centre
across a face line straddles it with his box, so every destination
check inherits the line's (possibly zero) opening and physics
refuses steps in all directions -- even though the route from his
centre is legal (E1M1's window slit at (2351,-16): 1 unit off-centre
wedged both walks at 0 units moved). Physics judges only the
destination, and his own centre is a clean one, so re-centring
frees the walk; the usual stuck watchdog still gives up if even
that fails.

**Pickup rule** (2026-10-21): items are picked up by presence, in
the game loop — `P_TouchNearbySpecials` runs once per tic from
`P_Ticker`, after movement resolves, and collects every special
within a *circle* around where the player actually is (reach =
player radius + item radius; `P_TouchSpecialThing`'s vertical gate
still applies). Since 2026-10-22 the same sweep also runs once per
tic in the combat progress phase (`T_PulseOneTic`, same placement —
after that tic's movement resolves): the progress phase never runs
`P_Ticker`, so loot the player walked over, or that dropped at his
feet, during a pulse was left on the ground. Input stays locked
during pulses, G included — the sweep is position only, never an
input path (2026-10-22). When several items are in reach on the same tic
they are picked up in **ascending cartesian distance** order —
nearest first — so backpack space goes to the closest loot, not
to thinker-list order (2026-10-21). `PIT_CheckThing` no longer touches specials: the
old test fired at the *candidate* position inside movement/probe
checks, so it collected from spots physics never let the player
reach, reached ~51 units on the diagonal against 36 head-on (a
square test), and the COLLECT pathfinder's probes picked items up
instantly, before the walk moved. **The loot alert uses the same reachability rule** (changed
2026-10-19): the "Loot nearby, press G to loot" prompt fires only
when the nearest loot in distance order has a BFS path — loot
elsewhere on the map no
longer lights the prompt. The prompt also shares COLLECT's
512-unit distance threshold (`T_LOOT_MAX_DIST`), so distant loot
stays dark. Player corpses are candidates under the
same rule: a corpse lights the prompt only when COLLECT could path
to it (an earlier existence-only corpse clause bypassed the path
test; removed 2026-10-21 at the user's order). The prompt itself is delivered through
the vanilla message system (set the player message; re-issued
every 3 seconds while loot remains, since a message lives 4) —
changed 2026-10-21 after the original hand-drawn prompt turned
out to be invisible: it was drawn from the status bar at rows
160-170, and the 3D view, rendered after the bar, painted over
it every frame.

**Inventory presentation** (2026-10-22): gun items draw the loaded
WAD's own pickup sprite (`D_ItemWadSpriteName`: SHOTA0, MGUNA0,
LAUNA0, PLASA0, BFUGA0, CSAWA0, SGN2A0 where present) in the
backpack, paperdoll, and status-bar weapon panel, so the
inventory matches the WAD in use; the built-in 32x32 icons remain
the fallback (the SSG's sprite is Doom II only, and non-gun items
keep their icons). The pistol has no pickup sprite in any Doom WAD
(the player starts holding it), so it uses an embedded patch
instead (`D_ItemBuiltinPatch` / `d_pistol_sprite.c`, generated by
`assets/make_pistol_sprite.py` from the icon art): 48x18 -- the
one-handed pickup family, cf. SHOTA0 38x13 and CSAWA0 47x19 --
with real patch transparency, drawn through the same patch path
as the WAD sprites (added 2026-10-23; before that the pistol fell
back to the opaque icon and showed a black box around the gun).
The sprite is stretched to fill the item's whole footprint in the
grid (a 3x1 shotgun spans all 3 cells) and the whole status-bar
weapon panel next to the face — pickup sprites are wide and short,
so an aspect-preserving fit shrank them to a sliver.
Weapon footprints are horizontal, shaped like those sprites:
pistol 2x1, shotgun/SSG/chainsaw 3x1, chaingun/rocket/plasma/BFG
3x2; non-gun footprints are unchanged. Footprints live in the def
tables, not in saves, so loading runs `D_RepairBackpackLayout`,
which first-fit re-places only the items a footprint change has
left out of bounds or overlapping. Placing a held item onto an
occupied backpack cell swaps Diablo-style: the blocking item
comes onto the cursor and the held item takes its place when it
fits the vacated space (blocker's anchor first, then the clicked
cell); otherwise nothing moves.

**Corpse recovery** (2026-10-21): death stores the whole inventory
(equipped, backpack, essence) on the corpse; respawn clears the
player. While the player is dead the system message reads "Press
any key to respawn" (set at death in P_KillMobj, re-issued by the
status-bar prompt tick in place of the loot prompt -- the corpse
below the camera holds the player's gear and would otherwise
stomp it with "Loot nearby" within seconds). Touching the corpse (walk-over, or COLLECT) recovers it
**one item at a time, like Diablo** -- never a wholesale overwrite
(the old code replaced the player's inventory with the corpse
snapshot, deleting anything looted on the corpse run). Order:
essence first (it always transfers), then equipped pieces slot by
slot -- a piece re-equips if its slot is empty, otherwise it goes
through the normal backpack add -- then the corpse's packed items,
each re-placed on the player's own grid by the normal add.
Whatever doesn't fit **stays on the corpse**, which remains in the
world ("Backpack full -- corpse keeps the rest.") so the player
can junk something and come back; only a fully emptied corpse is
removed.

**Ammo conversion & monster drops** (the user's rules, 2026-10-21):
there is no raw ammo pickup in the world, and no vanilla monster
drop. Map-placed ammo (clips, shell and rocket boxes, cells)
converts at spawn into a roll: a random item from the kill-drop
rarity table (loop magic find) spawns in its place, logged as
`[LOOT] map-spawn ... (was <ammo>)`. Monster drops are exclusively
the Diablo mechanic -- `P_DropDiabloLoot` (70% chance, killer's
magic find) is the only thing a death can spawn. The vanilla drop
switch (zombiemen -> clip, shotgun guy -> shotgun, chaingun guy
-> chaingun) is **deleted, not converted**: a kill drops a Diablo
item or nothing. Rationale: magazines refill on reload, so
raw ammo is redundant -- and as a magazine cache it was worse
than redundant, since `P_GiveAmmo` refuses a cache when every
magazine is full, which in explore is the steady state: the clip
the user stood on could never be picked up at all. A map-placed
*weapon* is placement, not a drop: it stays a weapon and converts
at pickup via `P_GiveWeapon`'s Diablo item grant. (The
magazine-cache path in `P_GiveAmmo` remains only as a backstop
for ammo mobjs in pre-conversion saves, and COLLECT still refuses
to target a cache no magazine has room for.)

**Navigation awareness (2026-10-21):** the agent drives from
screenshots and the log, so the engine reports where movement
actually went. WALK and GOTO results are position-stamped (start
position, end position, net units moved). **GOTO takes absolute map
coordinates** (2026-10-22, the user's order — the facing-relative form
is removed), the
coordinates an agent may navigate to are the ones the game itself
stamps — its own position trail and stamped event positions (corpse,
loot) — plus positions estimated from what the agent sees, never
unearned map data. SCAN is removed (2026-10-24, the user's order — it
reported keys map-wide through walls, which felt like cheating);
keys are found by vision only. A movement-history ring
buffer and its `HISTORY` diagnostic command were removed
(2026-10-24, the user's order — the log itself is history).
Visited sectors are tracked continuously (every tick,
from the player's real position — the old `SECTORS` count only
marked the sector occupied when polled), so the visited count is
a truthful scoreboard for preferring new ground over re-treading
old ground. The tracker resets when the level's sector array changes.
(A `FRONTIER` diagnostic that reported the nearest unvisited
sectors with bearings shipped and was removed the same day,
2026-10-21 — the user ruled it cheating. The agent finds new ground
the honest way: a 360° survey spin followed by a replay CAPTURE,
whose rolling buffer holds the whole panorama for review against
its own movement history.)

---

### Combat language

#### Stats

| Stat   | Meaning              | Effect                                                  |
|--------|----------------------|---------------------------------------------------------|
| AD     | Attack Damage        | Scales ballistic, explosive, melee. Strength does NOT feed AD (guns) — it gates equipment and scales fists only. |
| AP     | Ability Power        | Scales plasma, BFG, status, charged effects. Energy feeds AP. |
| AS     | Attack Speed         | Reduces melee attack point cost; ranged attacks are point-free (ammo-gated). |
| Haste  | Cooldown recovery    | Cooldown-reduction percent (cap 50%): applied when a cooldown is set, then flat reduction, minimum 1 tic. |
| Crit   | Chance + damage      | Gear-inherent (Diablo-style): weapons/items grant crit chance and bonus crit damage. Base crits deal x2; each crit-damage point adds 1%. Chance caps at 50%. Crit is rolled exactly once per attack inside `T_DiabloDamageCallback` (once-per-attack pellet semantics); the legacy `P_DamageMobj` crit hook is bypassed in turn mode so crits can never double-roll. |
| Defense | Diablo 2-style rating | Sum of the five durability slots' armor values (rescaled into the thousands), plus Dex / 4. Lowers a monster's chance to hit; no damage reduction. |
| MR     | Magic resistance     | Reduces AP-tagged plasma, occult, status damage.        |
| Move   | Movement efficiency  | Boots/effects can reduce step cost, never below 1 point.   |

Damage: `damage = base + (AD × ratio_AD) + (AP × ratio_AP)` — most weapons
have one dominant scaling path; hybrid is a special build, not the default.
The preview shows the final damage range before firing.

Defense (Diablo 2-style, since 2026-10-21): a monster's chance to hit is
`CTH = 200 * AR / (AR + Defense)`, clamped to [5, 95], where the
attacker's rating is `AR = 60 + spawn health`. A landed hit deals full
damage (elemental resists and vanilla Doom armor absorption still apply
afterwards). Defense comes from the helm, armor, boots, gloves and belt
slots, plus Dex / 4 (Diablo 2's base Defense Rating); shields and other
slots do not add Defense.

Block (Diablo 2-style, since 2026-11-06; replaces dodge): while a shield
is equipped, Dexterity gives a chance to block a monster's attack
entirely — `block% = Dex * 100 / (Dex + 100)`, capped at 75% (Diablo 2's
block cap). A successful block avoids the hit entirely, same feedback as
a Defense miss (damage flash, no health lost). Without a shield, Dexterity
gives no block chance. Block is rolled before Defense in `P_DamageMobj`.

Tooltip order (ground loot, backpack, equipped — all identical):
damage range; AD/AP ratios; point cost; attack speed; charge/ammo state;
cooldown; crit; special trait.

#### Hero attributes (the existing four)

- **Strength** — AD, knockback resistance, heavy-weapon handling.
- **Dexterity** — hit chance, attack-speed point cost, block (with a shield), Defense (Dex / 4), and cone-spread tightening: the shotgun/chaingun spread scales by `100 / (100 + 2*Dex)`, so the spread is quartered (the sniper point) at Dex 150.
- **Energy** — AP, charge efficiency, potion and status power.
- **Vitality** — max health, physical resilience, recovery. Max health is 100 + 5 per point (2026-11-20; 200 + 5 before); stimpacks, medikits, health bonuses and soulspheres all stop there.

Level-ups are gone (see XP and levels below): the four attributes keep
their base values and shift only through gear.

---

### Gun base types (AD/AP)

The Diablo weapon loot is 8 Doom gun base types. Equipping a gun syncs the
Doom `readyweapon`, so the first-person sprite, ground pickup sprite, and
turn-mode kit all follow the gun. Fist is the unarmed fallback (no gun
equipped), not loot.

| Gun | Type | LoL mechanic | Reload | Identity |
|-----|------|--------------|-----------|----------|
| Pistol | AD | **Magazine 10** (1/shot) | cd 9 tics, when empty | Reliable sidearm. |
| Shotgun | AD | **Magazine 12** (2/shot) | cd 34 tics, when empty | Positioning reward, pellet spread. |
| Chaingun | AD | **Magazine 10** (1/shot) | cd 9 tics, when empty | point-hungry DPS hose. |
| Chainsaw | AD | **Magazine 6** (1/shot) + **30% inherent leech** | cd 9 tics, when empty | High risk, constant uptime; leech sustains close-range fighting. |
| Plasma Rifle | AP | **Ammo** | reload | A normal magazine since 2026-11-18: 125, 20 a shot (about 6 shots), refilled by the 20-tic reload. Before, inverted: the ammo counter represented heat: starts at 0, +20 per shot, fires while the count is below the 125 capacity, and drains at the replenish rate continuously — the drain is the reload period. No separate heat resource (2026-10-22). |
| Rocket Launcher | AP | **Magazine 10** (10/shot) | cd 21 tics, when empty | Punctuated splash. One shot empties the magazine; no charges (removed 2026-11-07) — the small magazine is the limiter. |
| Super Shotgun | AP | **Magazine 8** (8/shot) + **knockback** | cd 52 tics, when empty | Breach tool: shoves target 1 tile. One shot empties the magazine; firing sets a 52-tic cooldown, which drives the reload animation, and the magazine refills to full when the reload finishes. |
| BFG9000 | AP | **Magazine 20** (20/shot) | cd 20 tics, when empty | Ultimate: highest damage. One shot empties the magazine; firing sets a 20-tic cooldown, which drives the reload animation, and the magazine refills to full when the reload finishes. The ball splashes a cluster (2026-11-23, `P_BFGSphere`): wherever it lands, a monster, a wall or the floor, every monster within 32 units of the impact (to its edge) and in its sight takes the ball's full hit too, no falloff (that day's first versions: 128, then 64 units; then only on a direct hit) -- a single target before. Not BF Storm's cone. |

**Strength requirements (2026-11-04).** Every item has a strength
requirement from its type, not its tier: guns need strength by weapon
type, lightest to heaviest — fist 0, pistol 0, plasma rifle 0,
shotgun 2, double shotgun 4, chainsaw 5, rocket launcher 6, chaingun
8, BFG 10; everything else 0 — rarity never raises a requirement.
Strength for the check is exactly the sum of the strength
bonuses of equipped gear — the only way to get strength is gear, so
there is no base attribute in this sum. An item whose requirement
exceeds that sum is disabled: it stays in its slot but contributes
nothing (no stats, no armor, no mechanics), and a disabled gun falls
back to fists. Because a disabled item stops granting strength, the
check iterates to a fixed point: sum the strength of still-enabled
items, disable anything unmet, repeat until nothing changes. The
loop is bounded (each pass disables at least one item or exits, at
most one pass per equipment slot) — no recursion, no unbounded
iteration. `INSPECT` marks a disabled item with the STR needed.
The paperdoll marks a disabled slot with a red border and
its tooltip names the STR needed, and the arms panel shows the fist
sprite when the equipped gun is disabled. Strength does not scale
gun damage: a gun deals its own
damage range (plus AD% / flat bonuses), and strength's only roles
are the requirement check and fist damage. Every equip and unequip
re-runs the full check from scratch — the disabled set is never
stored — so equipping strength gear immediately re-enables items
that now meet their requirement, and unequipping it can disable
items again.

**Cooldown is the reload duration, in tics (unified, 2026-11-01; tics 2026-11-07).** The `cooldown` value in a kit
definition is one number with one meaning: it IS the reload animation's
duration in tics. Firing the weapon sets its live cooldown counter to
the effective cooldown (base minus Haste %, then flat CDR, minimum 1
tic) for the reload animation, and separately to the same value
converted to rounds (12 tics per round, rounded up) for the live
counter, which gates the inverted magazine's heat drain: no heat drain
while the counter runs. The counter is in rounds (1 round = 10 s =
350 tics); the reload animation is in tics. There is no special
treatment by weapon class: kits with cooldown 0 (fists) never set the
counter, so they stay limited by attack speed alone. Current ladder
(in tics, 2026-11-07, vanilla reload-segment totals so every gun's
reload plays at vanilla speed, 1:1, no stretch -- attack + reload
equals the old chain total at base stats): chainsaw
9 (fastest), chaingun 9, pistol 9, rocket 21, plasma 20, shotgun
34, BFG 20, SSG 52 (slowest) — plasma is the fast AP weapon with a
moderate cooldown (longer bursts want more Energy for capacity),
chaingun is one of the fastest reloads (its vanilla chain is short),
SSG the slowest (its breach reload is the longest chain),
BFG), BFG the slow AP weapon with the longest reload (wants cooldown
reduction). Firing refreshes the counter. Cooldown never blocks a shot
— ammo is still the firing limiter (`T_KitCanFire`); it only sets the
reload length and pauses the heat drain. Attack speed is the command execution delay
(`attack_tics` in the kit): pistol 15, shotgun 40, chaingun 16, rocket 80,
plasma 16, BFG 80, chainsaw 12, SSG 50, fists 6 tics (35 tics = 1 second).
Fists are the unarmed default: no weapon equipped means fists, with very
high attack speed and no ammo cost.

**Continuous fire** (chainsaw/chaingun/plasma, 2026-10-22): committing
an attack with a continuous weapon arms a lock on the target via
`T_SetupContinuousFire` — called from BOTH commit paths (F-key confirm
and Ctrl-release; the Ctrl path previously never armed it, so
continuous weapons fired exactly one shot per round). While game time
runs, `T_TickContinuousFire` (called per tic from `T_PulseOneTic`)
performs the attack directly at `T_AttackInterval` — the ONE
firing-rate system (kit `attack_tics` scaled by the derived
attack-speed stat: interval = attack_tics × attack_tp / 4), shared
with queued attacks, whose executor pulses for the same interval
per shot. Damage likewise resolves through the single executor
(`T_ExecAttack`) for both — the held-trigger behavior. An attack
command's execution lasts only that interval pulse (2026-10-22): the progress phase does NOT stay alive for the lock —
execution never waits for the continuous stream to stop. The lock
stays armed across phase boundaries and the tick resumes it in the
next progress phase, the way the weapon animation carries on after
the command itself has executed. Tick-fired shots are pulse-neutral
(they begin no interval pulse of their own): an earlier build let
each autofire shot add its interval back, so any phase that lived
one tic past the countdown — a second queued command, a settle —
self-sustained until the target died (~10s for one minigun command
against a demon). The one exception to pulse-neutrality is the kill
beat: a shot that kills begins the 70-tic kill pulse, whether it was
queued or tick-fired. The kill flag behind it (`t_last_kill`) is
per-shot state and is reset before every shot (`T_ClearLastKill`,
called from `T_ExecAttack` alongside the other per-shot hit
tracking): it originally latched for the whole session after the
first kill, so every later shot took the kill-beat branch — and
tick shots each added a fresh 70 tics against a 16-tic countdown,
holding the progress phase open indefinitely while the stream ran
and the player stood under fire from other enemies (2026-10-22: attacked by an imp while chaingun-firing another
enemy, command resolution never ended). The lock breaks
on target death/removal, weapon switch, a full or empty magazine,
target switch, combat exit, or line of sight lost — the tick checks
`P_CheckSight` every tic and clears the lock the tic sight breaks
(the user's design, 2026-10-22: continuous fire holds only while the
target stays in sight, so continuous weapons are strong in open
ground and a poor choice for corner peeking).

**No vanilla weapon auto-switch** (2026-10-19): Doom's `P_CheckAmmo`
no longer picks a new weapon when the current one runs dry, and the
Berserk pack no longer forces a switch to fists — the ready weapon
changes only through the Diablo equip paths. (The vanilla auto-switch
set `pendingweapon` directly, silently swapping the weapon and its
Diablo stats with no equip log line.)

**Base kits are deliberately weak.** Kit damage is ~1/3 of the original
values (e.g. BFG 10–18 instead of 30–50, Pistol 2–4 instead of 6–13), so
the looted gun's Diablo stats are the real damage source. Hunting better
gear is the progression; a naked gun does chip damage.

**Two-handed weapons.** A weapon is two-handed iff its backpack
footprint takes up 2 rows (2026-10-22) — with the horizontal
footprints that is the 3x2 guns (chaingun, rocket launcher, plasma
rifle, BFG9000); the 1-row guns (pistol, shotgun, super shotgun,
chainsaw) are one-handed. `D_IsTwoHandedWeapon` derives this from
the base item's `grid_h`, so reshaping a footprint reclassifies the
weapon. A two-handed gun occupies both hands: no shield slot while
one is equipped. Equipping a two-handed
gun unequips the shield (stashed in the backpack on direct equip, or
held on the cursor in the inventory UI); equipping a shield while a
two-handed gun is equipped unequips the gun the same way.

Damage model:

- **AD gun:** `dmg = kit_base + gun_dmg_range + STR/2..STR`, then × (1 + AD%).
  Gated by points and its magazine (auto-replenished; see below).
- **AP gun:** `dmg = kit_base + AP/4..AP/2`, then × (1 + AP%).
  STR does not scale AP guns; ENE does.
- Kit damage **stacks with** the gun's Diablo stats instead of overwriting
  them, so the looted gun and its affixes move real damage.

Cadence plumbing:

- Cooldowns, charges, and magazine movement tick on wall-clock
  time, every game tic (`T_TickCadence`, called from `T_Ticker`) —
  ONE code path replenishes every gun: firing a weapon sets its
  cooldown counter to its effective cooldown (base minus Haste %,
  then flat CDR, minimum 1 round), cooldowns count down 1 round
  per 10 seconds (350 tics), and a weapon's magazine does not
  trickle while its counter is running — the trickle resumes when
  it reaches 0 (unified cooldown, 2026-11-01; kits with cooldown 0
  never set the counter). Rocket charges regenerate 1 per
  2 seconds (70 tics) and load one attack's worth of ammo each,
  normal magazines trickle UP +1 per replenish interval (all
  weapons, not just the ready one), and inverted magazines
  (plasma) drain toward 0 in the same loop — all at the weapon's
  one replenish rate (`T_KitReplenishTics`; the inverted drain
  accumulates fractionally) and all independent of round
  boundaries. No other over-time regen path exists: no per-round
  grant, no refill-on-cooldown-complete (`T_RefillOnCooldownReady`
  is a no-op; `T_KitTickCooldowns` likewise, kept for save
  compatibility). **Frozen during the planning phase**
  (2026-10-22): the cadence does not run
  in TS_PLANNING / TS_TARGETING / TS_CONFIRM — no charge regen,
  cooldown progress, magazine trickle, or inverted-ammo drain while the player plans.
  It runs in explore and during the progress phase. (Until
  2026-10-23 the trickle-up lived only in the progress-pulse
  simulator, so explore-heavy play never refilled any magazine —
  a BFG sat at 7/20, below its 20-ammo shot cost, across whole
  farm cycles with no combat. The user's order: one code path.)
- `T_KitCanFire` is THE gate for every weapon: charges > 0 **and**
  the magazine rule — normal magazines need ammo_cost in the
  counter, inverted magazines need the counter below capacity.
  There is no per-weapon gate code anywhere else: queue validation,
  the attack executor, and the continuous-fire tick all ask this
  one function (via `T_HasAmmoForKit` for the magazine half), and
  real-time fire asks it too (`P_FireWeapon`, see below).
- Fire-denied messages name the gate:
  `AMMO FULL` (inverted at capacity) / `NO CHARGES` / `NO AMMO`.
- The rounds overlay kit line shows gate state: charge count or
  cooldown count. Plasma has no gate entry of its own — its counter
  is the AMMO readout.
- Inventory tooltips show AD or AP typing and the mechanic
  (e.g. "AP weapon — Ammo: +20/shot, inverted").

**Ammo: per-weapon magazines, auto-replenished by AD/AP type.** Every
weapon with a magazine requires ammo to fire (`T_KitCanFire` checks it;
`NO AMMO` deny). Costs are validated when the attack is queued
(`NEED n AMMO (HAVE m).` on failure) and deducted when it executes
(`T_KitSpendAmmo`); `T_HasAmmoForKit` is the affordability check. During
planning, the AMMO display previews the deduction queued attacks will
cause (display-only; the actual spend happens on execute), so the player
can see when further attacks would be no-ops — inverted magazines
preview the counter rising toward capacity instead.

- **Replenish — one code path for every gun** (2026-10-23; cooldown
  gate added 2026-11-01): while
  game time runs, `T_TickCadence` moves every magazine at its kit's
  replenish rate — there is no per-round ammo grant (the
  round-boundary `T_KitRegenAmmo` top-up was removed 2026-10-22)
  and no separate AD/AP regen path. A weapon's magazine does not
  trickle while its cooldown counter is running (firing sets it;
  see Cooldown above) — kits with cooldown 0 trickle ungated.
  Ranged attacks cost
  0 points -- ammo is the limiter,
  so a round can dump the whole magazine; the magazine is a burst
  buffer (e.g. Reaper points refunds). Melee (fists, chainsaw) still costs
  points per attack, reduced by attack speed. Normal magazines trickle
  UP +1 per interval for ALL weapons: cooldown-driven kits 1 per
  effective `cooldown` in tics (SSG 52, BFG 20 — haste/CDR gear
  speeds the refill), attack-speed kits 1 per `tp_cost` × 2 tics
  (clamped 3–20 tics: pistol 8, shotgun 4, chaingun 3). The rocket
  additionally loads one attack's worth of ammo per regenerated
  charge, in the same loop.
- Plasma's magazine is **inverted**
  (2026-10-22): the ammo counter represents heat — it starts at 0,
  each shot adds 20, the weapon fires while the count is below its
  125 capacity, and the count drains at the replenish rate
  (~43 per 10 s) in the same cadence loop, which is its reload period. One counter, one gate,
  one spend, one rate system — the direction is kit data
  (`ammo_inverted`), not a plasma code path. The old separate heat
  value survives only as a save-format slot that aliases plasma's
  counter, so pre-change saves load their plasma state.
- Map-placed ammo pickups are replaced by random Diablo item drops
  (same rarity table as kill drops); Mana Potions no longer appear in
  the drop pool (magazines replenish on their own).
- The status bar's left AMMO readout shows the ready weapon's current
  magazine counter — plasma's included (it counts up as the gun
  fires). The kit attribute panel shows no heat-capacity entry for
  plasma (removed 2026-10-22 — heat capacity is not an attribute;
  plasma's capacity is its max ammo). The panel always shows both
  AS and CD for every gun, AP and AD alike (2026-10-22) — both
  attributes affect all guns: attack speed paces the fire interval
  and cooldown drives the ammo replenish rate. The CLIPS paperdoll slot
  (equippable ammo items granting passive weapon stats) is unchanged.
**Energy raises maximum ammo (2026-10-31).** Maximum magazine
capacity is the kit base plus gear Energy: **+1 max ammo per point
of gear ENE**, for every weapon with a magazine — the ammo analog
of Vitality's +5 max HP per point. (Energy already fed ability
power and potion effectiveness; this gives it a Doom-world pool
effect.) Plasma's gear capacity bonus stacks on top. Fists have
no magazine and gain nothing; rocket charges are unchanged.
Capacity flows through the one function, `T_KitMaxAmmo`, so the
gate, the trickle, the rocket-charge load, pickups, refills, and
the HUD preview all see the same number. Existing counters are
not retroactively raised on equip — the trickle fills toward the
new max over time — and a counter above a lowered max after
unequipping simply does not trickle until it is spent below it,
the same way HP behaves against a lowered max.

- Magazines persist in saves (TUR3 format; older saves load full).

**No ammo top-up on combat entry — turn combat freezes time
(2026-10-31).** Entering turn-based combat tops up no ammo pool,
and planning tops up nothing either. Combat entry freezes time:
the world tick stops in planning (cadence frozen, weapon state
machine frozen), so no vanilla state machine can fail, auto-switch,
or starve while the player plans. The protection is the freeze,
not a refill. There is no `T_TopUpAmmo` — it was removed, not
extended: topping pools up to paper over native ammo checks was
the wrong fix for a magazine-paid shot.

**All guns route through Diablo magazines, in both modes
(2026-10-31).** The magazine is the only ammo economy. There is
one fire path: `P_FireDiabloWeapon` (2026-11-06; single fire path
2026-11-07). The turn executor calls it directly, and `P_FireWeapon`
delegates to it in Diablo mode — so explore's button press
(`A_WeaponReady`) and re-fire (`A_ReFire`) use it too. It owns the
gate (`T_KitCanFire`), the spend (`T_KitSpendAmmo`, charges via
`T_KitOnFire`), the synchronous fire, and the weapon animation.
It fires the shot synchronously by calling the `A_Fire*` functions
directly, so the turn executor's hit resolution still reads the
result right after the call; the old `T_NativeFire` fired
synchronously but never set the weapon psprite, so no weapon showed
its attack animation in turn mode. `P_FireDiabloWeapon` sets the
psprite to the weapon's attack state, so the attack animation
plays in both modes, on EVERY shot, not just on reload (2026-11-07:
previously it returned early when the magazine still had ammo, so
most shots landed with no animation at all — the chaingun drum
rotation and the chainsaw sawing only ever played as a reload).
The reload segment (after the fire state, including the SSG's
breach frames and the shotgun pump) plays only on the emptying
shot (2026-11-08, option A): on a normal shot the chain goes
straight from the fire state to the weapon's readystate, so every
gun fires faster between shots. The direct fire sets a
chain-fire suppression flag before the psprite is set, so the state
chain's `A_Fire*` call returns early and the shot never
double-fires; the flag clears when the weapon returns to ready
(`A_WeaponReady`). The reload flag is set only when the magazine is
empty, so the refill triggers on chain completion. Guns with no
reload segment at all (chaingun, rocket, chainsaw — only a 0-tic
ReFire after the fire state) hold the chain on the fire state for
the cooldown on the emptying shot (2026-11-08), so the magazine
refills only after the cooldown finishes, never before it. A
cooldown of 0 (fists) no longer skips the animation — the punch
chain plays at
vanilla speed. Because the flag is set in both modes, a magazine
emptied in explore refills when its reload animation completes,
just as in turn mode — before the unification, explore never set
the flag, so a magazine emptied in real-time never refilled. The reload animation
is tied to the weapon's cooldown (2026-11-06): its total duration
is the weapon's effective cooldown (rounds, after Haste/CDR) times
12 tics, the same 12-tics-per-round rate the cooldown-driven
replenish uses. Each attack frame's tics are scaled by
(target / vanilla chain total), so the relative timing of the
frames is preserved. The cooldown is therefore the single tunable
knob for reload speed on every weapon: tune the kit's `cooldown`
field to tune its reload. Vanilla has a reload sequence only for
the shotgun (pump) and SSG (breach); the other guns have none,
so their reload is the recovery frames (the unfireable state)
stretched to fill the cooldown — a compromise, not a fake reload.
Chainsaw: attack plays S_SAW2 (the cutting frame); reload goes
back to S_SAW1 (the atkstate). Vanilla ammo pools are
a shadow: native fire never gates on them in Diablo mode
(`A_FireCGun`'s empty-clip early return is bypassed while the
turn system is active; no other native fire function gates), and
the HUD never displays them in Diablo mode. Vanilla mode is
untouched: its native gates and pools behave exactly as before.

**CLIPS slot.** "Ammo" survives as a paperdoll inventory slot renamed
CLIPS (from FOCUS): equippable clips (Piercing Rounds, Incendiary Shells, Swift
Cartridges, Spotter Rounds) that are never consumed and passively grant
stat bonuses to the equipped weapon. One shared slot; layout unchanged,
no profile-version bump.

#### Rare affixes grant mechanics

Hand-authored mechanic flags on `diablo_itemdef_t` — no dynamic affix
composer (deferred; revisit only if hand-authored affixes feel flat).
~14 rare guns, two signature affixes per gun. Every affix is a flag plus
one small hook; no new subsystems except where noted.

**Plasma Rifle (Inverted Ammo)**

| Affix | Effect |
|-------|--------|
| of the Phoenix | Kills vent 50 ammo (kill-reset). |
| Overclocked | +25 ammo dissipation per 10 seconds. |
| Caldera | Reaching max ammo detonates a fire nova around you instead of locking the weapon, then vents to 0. |

**Rocket Launcher (Charges)**

| Affix | Effect |
|-------|--------|
| Voltaic | Explosions chain 50% damage to a nearby enemy. |
| Bandolier | +1 max charge (4 total). |
| Siege | Direct hits knock enemies back 1 tile. |

**BFG9000 (Cooldown + Mana)**

| Affix | Effect |
|-------|--------|
| Hungry | Kills reduce remaining cooldown by 1 round. |
| Event Horizon | The blast drags enemies 1 tile toward its center. |

**Super Shotgun (Cooldown — reload)**

| Affix | Effect |
|-------|--------|
| Breacher | Kills refund the reload cooldown instantly. |
| of the Bull | Firing shoves *you* 1 tile backward (recoil repositioning). |

**AD guns**

| Affix | Effect |
|-------|--------|
| Splitting | Shotgun/Chaingun fire +2 pellets. |
| of the Reaper | Kills refund 2 points (signature on the Chainsaw). |
| Lucky | Every 3rd pistol shot is a guaranteed crit. |
| of the Glacier | Hits slow enemies: they act 1 round later. **Stretch goal** — needs an enemy-phase hook. |

**Loot rule:** common affixes bend numbers; rare/unique traits bend
mechanics.

**Visibility:** active mechanics from equipped gear are listed in the
POWERS panel below the backpack on the character screen (C). Stat boosts
stay in STATS; POWERS shows only special mechanics (and future granted
skills). `D_ActiveMechs()` ORs the `MECH_*` bits across all equipped

#### Combat affix families (magic tier)

Diablo-style prefixes (flat/constant boosts) and suffixes (percentage
boosts) for the core combat stats. These spawn on magic weapons and can
also appear on rings, amulets, gloves, and clips.

**Suffixes — percentage boosts:**

| Suffix | Effect | Guns |
|--------|--------|------|
| of Slaying | +15% AD | Pistol, Shotgun, Chaingun, Chainsaw |
| of the Magus | +15% AP | Plasma Rifle, Rocket Launcher, SSG, BFG9000 |
| of Haste | +20% haste (cooldown reduction) | SSG, BFG9000 |
| of the Furnace | +30 plasma max ammo | Plasma Rifle |

**Prefixes — flat/constant boosts:**

| Prefix | Effect | Guns |
|--------|--------|------|
| Soldier's | +4–5 flat AD | Pistol, Shotgun, Chaingun, Chainsaw |
| Wizard's | +8–12 flat AP | Plasma Rifle, Rocket Launcher, SSG, BFG9000 |
| Quick | −1 cooldown round | SSG, BFG9000 |
| Vampiric | +5% lifesteal (10% on Chainsaw) | All 8 guns |

Flat AD/AP are added *before* the percentage multiplier, so they scale
with % boosts. Flat cooldown applies after haste % (min 1 round).

**Non-weapon affixes:** combat stats also spawn on jewelry and gloves:
Ring/Amulet of Slaying (+10% AD), of the Magus (+10% AP), of Haste (+10%
haste), Vampiric Ring (+5% leech); Gloves of Slaying (+3 flat AD), Gloves
of Haste; Cooling Rounds clips (+20 plasma max ammo).

**Affix difficulty tiers.** Higher difficulties drop stronger affix
variants (`diff_tier` field, filtered by `D_DifficultyTier()`):

| Tier | Difficulty | Example upgrades |
|------|-----------|------------------|
| 0 | Normal | Base affixes (above) |
| 1 | Nightmare / NG+1 | of Slaughter (+25% AD), of the Archmagus (+25% AP), of Speed (+30% haste), Veteran's (+8 flat AD), Sorcerer's (+14 flat AP), Bloodthirsty (+8% leech), of the Inferno (+50 plasma max ammo) |
| 2 | Hell / NG+2 | of Carnage (+40% AD), of the Godslayer (+40% AP), of Lightning (+45% haste), Champion's (+12 flat AD), Archmage's (+20 flat AP), Soulrender (+12% leech), of the Sun (+80 plasma max ammo) |
slots; `D_MechDesc()` provides the one-line display text.

#### Essence: salvage and repair

Junk loot feeds a Diablo 3-style crafting loop instead of cluttering the
backpack. Essence is a per-player currency (`diablo_essence` on
`player_t`, persisted in savegames), shown in the inventory header
("Essence: N" next to BACKPACK; SOUL_CAGE icon art is the planned
display, text for now).

- **S (salvage):** destroys the held item — or the keyboard-selected
  backpack item — and grants Essence by tier: Normal 1, Magic 3, Rare 8,
  Set 15, Unique 25.
- **R (repair):** restores the held (or keyboard-selected backpack)
  item to full durability for Essence, pro-rated by tier and missing
  durability (`D_RepairCost`: full-repair base Normal 2, Magic 4,
  Rare 8, Set 12, Unique 20).

**Design intent:** every drop is either an upgrade or salvage —
the farm loop never dead-ends in a full backpack.

#### Durability

The five Defense slots (helm, armor, boots, gloves, belt) carry
per-instance durability, `20 + Defense/20` points per piece
(`diablo_equipped_dur[]` / `diablo_backpack_dur[]` on `player_t`). Each
landed monster hit wears one random worn piece by 1
(`D_WearRandomPiece`, called from `P_DamageMobj` after the block and
defense rolls pass). At 0 the piece stays equipped and keeps its other
stats, but contributes no Defense until repaired. Durability travels
with the item through the backpack, equip swaps, the corpse
snapshot/recovery and savegames (format DIB3; DIB2 saves load with
every piece at full; a corpse in a loaded world also returns at full —
durability is not stored in the mobj stream). Picking up a vanilla
Doom armor suit (green/blue) or a megasphere restores every equipped
piece to full, free (`D_RepairAllEquipped`). The status-bar ARMOR
readout shows the total remaining durability of the equipped defense
pieces (`D_EquippedDurabilitySum`, 2026-10-23) — vanilla
armorpoints are no longer displayed there, though vanilla absorption
still applies underneath in `P_DamageMobj`.

---
### Selection combat

#### Target acquisition

Every living enemy in line of sight gets a **stable number** for the
current planning state, a screen-space marker, and a list entry (name, hit
chance, distance, HP). If markers overlap or leave the viewport, the list
is authoritative. Sorting is deterministic: threat, then distance, then
actor ID. The selected target's marker is bracketed (`>[N]<`) and its list
row highlighted; markers are projected with the engine's own sprite math
so each number sits above its enemy's head.

#### Visual language

Turn-system chrome renders in **gold**: the TURN MODE header, points readout,
action list, and help line. **Red stays Diablo's color** — inventory
screens, item rarity accents, and Diablo stat readouts. Actions the player
cannot afford render **dimmed gold** with their point cost shown and cannot be
selected. END TURN is always the final action-list row, visually separated
as the exit (`>>T END TURN 0 points<<`).

**Kill moment:** a kill triggers a ~2 s death beat — living monsters freeze
while the corpse's death animation plays out under a screenshot-able kill
banner (title + sub, drawn last over everything, ~2.5 s real time),
plus a brief kill flash. The queue drain resumes when the beat ends.

#### Select → preview → confirm (enqueues)

- `Tab` / `]` next target, `[` previous, number keys select directly.
- ATTACK shows hit chance, damage, point cost, range, cover, target HP.
- Confirm enqueues the attack and reserves its points; it executes FIFO when
  the progress phase starts (Enter/T), auto-facing the snapshotted target.
  Cancel returns to selection for free. Selection never advances time.
  In CONFIRM state, Enter still confirms the attack.
- If the enemy becomes invalid before commitment, the action cancels
  without reserving points. If it becomes invalid before execution, the
  queued attack skips gracefully and refunds its points.

#### Enemy-targeted abilities

Charged rockets and the BFG ultimate use the same contract as ATTACK:
choose an enemy, preview the radius around that actor, confirm. There is
no world cursor or ground coordinate.

#### Cover and telegraphs

- **Cover:** multi-point traces apply an accuracy penalty; full blockage
  removes the enemy from legal attack targets.

**Fairness:** melee, hitscan, and projectile enemies keep recognizable
behavior and visible telegraphs. Newly alerted enemies show a state change
before attacking; unseen enemies get no free shots.

#### Hit resolution

Vanilla Doom has no miss chance; the hit formula is a Diablo-style
addition.

- **Hit chance** = accuracy − distance penalty − cover penalty, clamped
  5–95%. Distance bands: −10 / −20 / −30 beyond 192 / 384 / 576 map
  units — pistols are exempt from the distance penalty. Cover: −10 for
  one blocked trace, −25 for two; three blocked traces is full blockage
  and the target is not legal.
- A d100 roll decides each hit; every shotgun pellet rolls separately.
- A miss shows a floating `MISS` above the enemy for 2 s (long enough to
  survive the queue drain). Floating target numbers on enemy heads were
  removed.

---

### Engine plan

One rules layer owns time, input, and resolution. Do **not** scatter
`if (turn_based)` checks through every weapon and monster.

| Layer             | Owns                                              | Guard                    |
|-------------------|---------------------------------------------------|--------------------------|
| Input adapter     | Keyboard tokens → typed actions: MOVE(dir), SELECT(id), ATTACK(id, mode), ABILITY(id), USE, POTION, END | Discrete values only |
| Target service    | LOS set, stable numbers, markers, sorted list, actor-ID validation at commit | No crosshair query |
| Turn controller   | Phase, points, round, selected actor, queued action, charge, cooldowns, "stable enough for next input" | Single-player only |
| Action resolver   | Cost/preview, derived facing, revalidation, bounded pulse | Deterministic seed path |
| Gameplay bridge   | Approved movement/attack commands into existing player, weapon, projectile, thinker systems | Real-time path unchanged |
| Presentation      | HUD markers, target list, preview, weapon state, turn log, audio — reads controller state | No rules in UI |
| Persistence       | Doom saves own map + turn state; separate versioned character profile owns identity/progression | Atomic write + clean migration |

**State machine:** PLANNING → TARGETING → CONFIRM → PULSE → PLANNING
(or EXPLORE when no combatants remain). Targeting and confirmation are
reversible; points are reserved when an action is queued. There is no enemy
phase — monsters act in real time while the queue drains in PULSE.

**Compatibility:** real-time play bypasses the controller via the stock
tic path. Turn mode disables demo recording/playback and netplay with a
clear message.

**Core invariant:** no turn-mode action reads mouse position, analog
magnitude, crosshair overlap, or a manually chosen world coordinate.

---

### Persistent progression

#### NG+ loop (New Game+)

Beating the final map (MAP30) loops back to MAP01 with stronger enemies —
the Diablo endgame. The player's gear and stats are kept; only the
world resets.

- `d_loop` counter: 0 = first playthrough, 1 = NG+, 2 = NG++, etc.
- Enemy HP: +50% per loop (`D_LoopHpMult`). Enemy damage: +25% per loop
  (`D_LoopDmgMult`).
- Loot: +10% magic find per loop (`D_LoopMagicFind`).
- Affix tiers: loop 1 unlocks Nightmare affixes, loop 2+ unlocks Hell
  affixes (see Combat affix families).
- Trigger: completing MAP30 sets `d_loop_warp`, warps to MAP01 via
  `G_DoWorldDone`, increments `d_loop` via `D_BeatGame()`.
- Message: "LOOP N - enemies grow stronger!" announces the new loop.

#### Standalone character profile

Separate from Doom saves, versioned, loaded at startup and saved
atomically on every level exit and normal quit. A failed write keeps the
previous valid profile and shows a clear error.

```
profile_version
name
level, current_xp, unspent_points   (kept for save compatibility; unused —
                                    progression is equipment-only)
base_stats {str, dex, energy, vit}
allocated_points {str, dex, energy, vit}
equipment[10]
backpack[]
session_count, total_kills, uniques_found
```

Item instances reuse the Phase 4 equipment/backpack serialization
(unique IDs, grid positions, rolled affixes, durability/charges).

**Separation rule:** loading a Doom save may restore map position and
turn state but must never silently replace the newer standalone
character. Profile reconciliation is explicit, versioned, and tested.

#### Diablo progress file (as built 2026-10-17)

The Diablo state — gear, inventory, Essence, progression — persists in a
separate mmap'd file, never inside the Doom savegame:

- `progress.dat` — farm/legacy default (slot 0).
- `progress_slotN.dat` — the slot the player picks at New Game
  (`CHOOSE SAVE SLOT` → `D_ProgressInitSlot(slot)`).
- `progress_auto1/2/3.dat` — auto-save rotation, independent of the
  manual slot.

Paths resolve from the working directory (`./progress.dat`), so they
work on any checkout — the old `$HOME/workspace/DiabloDoom/` assumption
silently disabled persistence wherever the repo lived elsewhere. The
file holds a header (magic `DDPG`, version, active slot, checksums) plus
two 4MB slots; a failed write keeps the previous valid slot.

**Auto-save is event-driven, not periodic** (`D_ProgressTick` is a
no-op). `D_AutoSaveGame()` snapshots the whole progress file into the
next rotation slot on:

- combat entry (`T_EnterCombat`),
- loot drop (`P_DropDiabloLoot`),
- inventory change — equip, unequip, or moving gear between slots
  (character-screen inventory actions),
- level completion (`G_DoCompleted`),
- level start (`G_DoLoadLevel`).

Auto-save never fires from a demo or a netgame (2026-10-22):
`D_AutoSaveGame` returns immediately while `demoplayback`, `netdemo`,
or `netgame` is set, and `G_DoCompleted` likewise skips its profile
save. The trigger events all occur during demo playback, and the
Freedoom IWAD's attract demos DEMO2/DEMO3 were recorded as netgames —
an unattended title screen overwrote the player's real slot-1 pair
with demo state before this gate existed.

**Load Game menu:** auto-save slots list first (positions 1–3), then
manual slots (positions 4–6 = Doom slots 3–5). An auto-save is a
**pair**: `progress_autoN.dat` (Diablo state) plus `doomsav(N-1).dsg`
(full world state), written together by `D_AutoSaveGame` (with
`SAVEGAMESIZE` at 4MB the old buffer-overrun rationale is gone).
Loading an auto slot restores both halves
(`D_ProgressLoadAutoSlot` → `G_LoadGame`). The auto-save keeps a
**single slot** (slot 1), so slots 2–3 have no pair and **refuse to
load** — "auto slot N has no saved world." There is no
progress-only fallback: the old warp fallback (load the gear file
alone, start a fresh level, teleport the player in) silently
resurrected every monster in the level and was removed 2026-10-21
after the user's "saved games are reviving dead monsters" report —
slots 2/3 always took it, since their `.dsg` partners are never
written, while stale `progress_auto2/3.dat` files from the
rotating era made the fake load look real.

#### XP and levels (removed 2026-10-16)

The XP/leveling system was scrapped: progression is now purely
equipment-based — the Diablo loot grind is the character growth.

- `T_GainXP` is a no-op: no XP accumulation, no level-ups.
- `T_AddStatPoint` is disabled (prints that progression is
  equipment-based).
- `T_CountKill` only increments the kill counter; kills no longer
  award XP.
- The `xp`, `level`, `stat_points` fields remain in the save struct for
  compatibility but are unused.

---

### Public character sheet (Threads)

The Threads timeline becomes the hero's history. Posts are automatic;
profile-bio edits are not.

- **First session:** chat vote to name the shared hero. Start unnamed,
  collect allowlisted candidates, run one bounded vote, sanitize the
  winner, lock it before the first combat session is published. The name
  is stored in the profile and used in posts, screenshots, save
  diagnostics, and the generated bio. Renaming requires an explicit later
  vote.
- **Publish triggers:** session end, unique drop. Write a
  character-sheet snapshot and queue one post (hero name, equipped
  weapon, armor summary, total kills). Aggregate same-action events into
  one snapshot/post. Event IDs prevent duplicate publication.
- **Post payload:** `event_id, event_type, timestamp, name,
  weapon, armor_summary, total_kills, uniques_found,
  session_number, screenshot_path`. The game exports the package; a
  separate publisher formats and posts it. Combat never waits on the
  network.
- **Bio:** after each session the game writes `threads_bio.txt` (UTF-8,
  ≤150 chars, deterministic field-shortening order). Updating the live
  bio is a manual paste — Threads exposes no bio-edit endpoint.

---

### Build sequence

Every phase ends in a playable gate. No phase begins by assuming the
previous one "mostly works."

#### Foundation

| Phase | Work | Gate |
|-------|------|------|
| 0 | Baseline. Turn controller wired as the unconditional default — no flag, no real-time mode. Capture Doom save behavior and the existing rebirth gear-preservation path. | Inventory, save/load, death, level transitions unchanged. |
| 1 | Turn kernel + derived movement. PLANNING/PULSE states, bounded simulation, round counter, discrete facing-relative MOVE (W/S step, A/D strafe, arrows turn view free). | Navigate and interact via MOVE, USE, END — no analog input; view turning is a free arrow-key action, not aiming. |
| 2 | Tempo economy. 10 points, action costs, free target browsing, legal-action checks, round refresh. | No action overspends points; cycling/canceling spend zero; save/load restores decision state. |
| 3 | Target service + ATTACK contract. Visible-enemy enumeration, numbered markers, target list, Tab/`[`/`]`/number keys, auto-face, preview, confirm. | Every legal enemy has one stable number; ATTACK always resolves against the confirmed actor ID. |
| 4 | Combat stats + hit preview. AD, AP, AS, Haste, crit, Armor, MR, range, cover, derived effects from the four attributes. | Fixed-seed tests reproduce displayed hit, damage, points, cooldown, health, defense. |

**Checkpoint after 4:** clear the same room by keyboard and by scripted
actions. If the player ever needs a reticle, manual rotation, or a ground
point, the input contract has failed.

#### Tactics, identity, social

| Phase | Work | Gate |
|-------|------|------|
| 5 | Weapon kits + enemy-targeted abilities. All six kits; rockets/BFG select an enemy and preview splash around it. | All six kits distinct; no attack or ability accepts a ground point or crosshair target. |
| 6 | Cover and telegraphs. Multi-point cover traces, telegraphs. | Full cover blocks attacks; newly alerted enemies telegraph before acting. |
| 7 | Tactical loot pass. Affixes for AD/AP ratios, AS, Haste, charge, inverted ammo, move thresholds; selected unique traits. | Tooltips explain every change; equip/unequip reverses state exactly. |

**Combat checkpoint:** finish the complete one-map tactical loop before
persistence begins. The same fixed-seed encounter must support distinct
AD, AP, and defensive builds.

#### Progression and publishing

| Phase | Work | Gate |
|-------|------|------|
| 8 | Persistent profile, XP, levels. Reuse Phase 4 item serialization; startup load; level-exit/quit saves; tier XP; thresholds; stat points; lifetime counters; naming state. | Relaunch preserves the full profile; death/map transitions preserve gear; threshold edges and multi-level awards pass. |
| 9 | Encounter balance. Target readability, telegraphs, projectile speed, melee threat, cooldown cadence, tier XP, drops, one full map. | Map supports multiple builds; crowded fights stay readable; XP pacing has no dead/runaway bands. |
| 10 | Social identity + publication. Name vote, structured action logs, snapshots, character-sheet posts, event dedup, screenshots, 150-char bio generator. | Session-end, level-up, unique events yield one correct post; bio always fits; live bio editing remains manual. |

#### Required test harnesses

- **Fixed-seed arena** — same monsters, positions, items, RNG every run.
- **Action replay** — text action scripts drive the controller without
  mouse events.
- **State dump** — round, points, health, effects, cooldowns, inventory after
  each action.

#### Quality gates (every phase)

- No action requires scalar, analog, cursor, or crosshair input.
- Doom saves and the standalone profile round-trip their own state
  without overwriting each other.
- Displayed values match resolved values; no action leaves the controller
  stuck; fixed-seed replays stay deterministic.
- Post snapshots match the committed profile; bio output ≤150 chars.

---

### Release target (v1.0)

The smallest complete tactical loop: single-player turn-based
mode with Tab/`[`/`]`/number selection, preview, confirm, auto-facing; six
enemy-targeted weapon kits; 10-point rounds with discrete controls only;
numbered markers + target list (name, hit, distance, HP); AD/AP/AS/Haste/
crit/Armor/MR + four allocatable attributes; cover,
tactical affixes, selected uniques; tier-scaled XP, thresholds,
stat points, one rebalanced map; standalone profile; first-session name
vote, character-sheet posts, manual-paste bio text.

**Success test:** a new player selects any visible enemy, understands the
weapon state, and predicts the cost and likely result before confirming —
never needing to aim, rotate, or place a cursor. After the session,
quit + relaunch restores the same named hero and loadout; the exported
character sheet matches the profile; the bio fits 150 characters.

**Three proof encounters:** hallway breach (cover, telegraphed hitscan) · projectile arena (movement pulses, rockets in
flight, charge timing, plasma drain) · boss room (cooldown planning, BFG
commitment, build identity).

**Post-slice order:** chainsaw + super shotgun, wider unique pool, more
maps, then expanded command grammar and public-session cadence.

---

### Decisions to lock before implementation

| Decision | Recommendation / rule |
|----------|----------------------|
| Pulse boundary | Define exactly which weapon, projectile, monster, and world thinkers advance per action pulse. |
| Movement unit | Short fixed-distance, collision-aware step. WASD is facing-relative at commit (W/S step, A/D strafe); the view never auto-faces. |
| Round timing | **Decided Oct 6:** weapon cooldowns, charges, and heat tick on wall-clock time (1 round = 10 s = 350 tics, via `T_TickCadence`, independent of round boundaries); status effects still advance once per round. |
| Target identity | Display numbers stable while planning state is unchanged; resolve through actor IDs; rebuild + visibly renumber only after world state changes. |
| Failure handling | Action invalid after commitment → refund points, return to planning, unless world state already changed. |
| Profile authority | Standalone profile owns identity, progression, loadout, backpack, counters; Doom saves own map + turn state. |
| Publishing boundary | Game exports immutable snapshots, never blocks on Threads; separate publisher dedups event IDs and records success/failure. |

Freeze these before content tuning. Any later change to profile ownership,
event identity, or threshold semantics requires a version bump + migration
test.

### Risks

| Risk | Containment |
|------|-------------|
| Tick coupling → freezes / double actions | Central controller, fixed-seed replays, explicit stable-state checks. |
| Too many stats obscure decisions | Progressive HUD, consistent tooltip order, inspectable math. |
| Original maps become unfair | Balance one map first; telegraph hitscan; tune activation. |
| Target numbers churn / markers collide | Stable actor IDs, deterministic renumbering, list-first fallback, overlap-aware marker offsets. |
| Profile corruption / save conflict | Version field, validation, atomic temp-file rename, previous-good backup, explicit ownership per save domain. |
| Duplicate / stale public updates | Immutable snapshots, unique event IDs, durable publish status, same-action aggregation. |
| Bio automation mistaken for supported | Generate text only; label manual paste clearly. |

**Recommended next move:** prototype Phases 0–3 on a branch. Go/no-go:
one room cleared through MOVE and ATTACK-style commands only, with stable
numbering, preview, confirmation, and derived facing. Continue if the
pulse is deterministic and every enemy is selectable without scalar
input; rework if target identity drifts, markers go ambiguous, camera
steering affects accuracy, saves resume wrong, or real-time regresses.
