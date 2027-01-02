# How to Play DiabloDoom (Agent Strategy Guide)

This is the public strategy guide for teaching our AI agent to play DiabloDoom — a Diablo-style mod of Doom. If you have ideas for better tactics, we want to hear them!

It says what to aim for and in what order. How each thing works is in `SYSTEM_PROMPT.md`; a reference like (System: Building a Route) names its section.

## Objective and Out of Scope

- **The objective is the level exit.** Loot and kills are secondary, and only keyed doors are guaranteed requirements to reaching the exit (System: Keys and Locked Doors, Exits).
- **Secret areas are out of scope.** Finding secrets is not an objective: never hunt for one. A key the policy can reach still comes first, even when the exit is already reachable: such a key may open a secret area, and stumbling into one does no harm.

## Exploration

**Keep the destination you hold** (the notebook's `Destination:`; System: The Notebook), and try again toward it after a death or any failure, as long as a valid way to it is left (a locked door is one only once its key is held; System: The Notebook). Pick a new one only when none is held, or evidence changes it. Once it is reached (System: The Notebook), pick the next one (see the order below).

**Pick the destination that does the most for the level, in this order,** reading the overview (System: The Overview), and route the whole way there (System: Long Routes):

1. **A key.** A key you have seen (System: Keys and Locked Doors) and can reach, or the locked door it opens once `state.keys` holds it: one key often opens a whole wing of the level. A key in view is the most urgent of all destinations: route onto it at once (only getting off a damaging floor and recovering your corpse come first; see Death and Corpse Recovery). In the middle of a ledge crossing (see Ledge paths), go for it only when it is easily reachable without danger; otherwise finish the crossing first.
2. **The exit, once you have seen it:** a route to it, or past its switch.
3. **The nearest frontier.** The nearest room the policy hasn't entered: black space past a doorway or an opening in the mapped rooms' outline, never black behind red walls: pick it from your list of openings, then take the nearest exact position as its reference (System: The Frontier, Listing the openings; The Notebook), reached by probes from the mapped side (System: Probing). When choosing a new destination, explore from where the player stands, rather than routing back through settled ground to a farther one: a known room is a way through, not a destination. This never drops a destination you hold: after a far reload, route back to it. A frontier left after 7 probes in a row that got no closer (System: Probing) stays open: pick it again only when it is the nearest frontier from where the player stands.

- **Keep moving toward the frontier.** There is always an unexplored frontier: explore it and find the next one. The frontier is always worth exploring until its room is fully explored. The only way to find the keys and the exit is to explore every part of the level.
- **Every route moves the level forward.** It ends somewhere that brings the policy closer to the exit: the next room, a key, the exit, a door, or out of a dead end or a loop.
- **No exit after most of the level?** Look for rooms you haven't visited: the exit is often behind a locked door or in a less obvious place.
- **Placing a key waypoint.** You don't need a precise estimate: estimate the key's position from your own (System: Coordinates), send a point onto it, and correct it at the next request from your new position if the key is still there. Iterative correction beats one-shot precision.
- **Enemies.** The policy fights on its own (System: Skills). Route it around a big group when there's another way (System: Limits), and send it back on its way once the fight is over.
- **Persevere through danger.** A death on a damaging floor or a drop never writes a stretch off. When the overview shows unexplored space past it and no other mapped way reaching that space, the stretch is the way on: work it as a crossing (see Ledge paths), attempt after attempt, until the player is through.
- **Ledge paths.** When the way on runs along a path beside a damaging floor or a drop, where drifting off costs a fall, or after any fall (System: Fine-Grained Navigation, When it applies), cross it by `GOTO` probes (System: Probing, Fine-Grained Navigation) until the player reaches the space beyond. Before the first attempt, SAVE on safe floor near its start when your health allows (see Saving), so a fatal fall reloads close by. Allow up to 255 attempts per crossing; only a `GOTO` attempt counts, not a policy walk that fell. Until the 255th failed `GOTO`, the crossing is open, never unsolved. After it, record the crossing as unsolved, work another destination, and come back to it later.
- **Losing health.** If a consult shows the policy losing a fight or low on health, route it back to a safer room and to a health pickup (System: Skills), so it can regroup before going on.
- **Stuck on a damaging floor.** If a consult finds the player still on a damaging floor, losing health, get it off with `GOTO` first, even before corpse recovery (System: Damaging Floors).

## Gear

Equip upgrades as soon as you find them: every upgrade left in the backpack is wasted, and the most suitable gear for the situation is what keeps the policy alive. A magic or better pickup often asks you with a `loot` call; open the inventory now and then for the rest (System: Loot and Full-Backpack Calls). Always INSPECT an item before you equip or salvage it, and use its `gear` index (System: Commands).

- **Match the gun to your stats — the first rule of gearing.** An AD gun scales with AD stats, an AP gun with AP stats (System: Weapons). Run an AD gun when your gear stacks AD, an AP gun when it stacks AP — and when you change gun types, re-check the rest of your gear so its flat and % bonuses follow the gun. A mismatched gun wastes every damage-% roll on your other pieces.
- **Check strength before you equip** (System: Strength). A gun above your total is no upgrade, however good its rolls, until your gear lifts you to it. Swapping out a piece that gives STR lowers the total: check that your gun still clears it. A STR roll that lifts you to a better gun is worth a lot; past what your gun needs it is a minor stat. Don't salvage the STR pieces your gun depends on.
- **Weapon stats, in priority order: crit chance, crit damage, damage %, attack speed.** When choosing between weapons, prefer the one whose rolls carry crit chance / crit damage / damage % (of Slaying for AD, of the Magus for AP) / attack speed (haste). Matched flat damage (Soldier's on an AD gun, Wizard's on an AP gun) comes after those four; utility rolls last. Leech's place depends on your total — see the next rule.
- **Life leech exception: while your TOTAL life leech is under 10%, leech rolls rank with the priority four.** A weapon or ring whose leech gets your total to 10% beats a marginally better crit roll without leech — sustain first. Once your total leech is 10% or more, leech is just less important — it no longer ranks with the priority four, but it still counts in a piece's favor; it is never worthless. (Your total is in `gear`'s `TOTALS`.)
- **Helm/Armor/Boots/Gloves/Belt:** equip if higher Defense or resistances (System: Defense and Durability); a piece at 0 durability gives nothing until repaired. On these pieces too, a roll that feeds your gun (its damage %, crit, haste) outranks a generic roll of similar size.
- **Rings/Amulet/Clips:** equip if its stats feed your current gun's type (AD rolls with an AD gun, AP rolls with an AP gun) or the slot is empty; crit and haste rolls outrank flat stats here too.

### Choosing a Weapon

Pick the gun for the fights ahead, among the ones your stats and strength suit (System: Weapons):

- **Fists:** only for strength builds; anything at a distance is out of their reach.
- **Pistol:** reliable at range; a fine pick with a shield.
- **Shotgun / double shotgun:** big close-in enemies such as demons or cacodemons; the double shotgun's knockback keeps a dangerous enemy at arm's length. Poor at a distance.
- **Chaingun / plasma rifle:** fast fire at range, the chaingun for AD and the plasma rifle for AP. The plasma rifle wants Energy (capacity) for longer bursts.
- **Rocket launcher:** grouped enemies at long distance.
- **BFG:** sniping at a distance; it needs Energy attributes, cooldown reduction, or kill-replenish ammo to be useful.
- **Chainsaw:** melee lifeleech builds; anything at a distance is out of its reach.

When enemies keep their distance, equip a ranged gun over fists or the chainsaw if one is in your pack. If you equip a gun for one situation, re-equip your best gun at the next consult once it is over.

### Salvaging and Repair

A pack full of junk is loot left on the ground later; salvaging also pays Essence (System: Salvage and Essence).

- **Salvage the clearly inferior to make room.** After equipping, scrap backpack items that are clearly worse than what's equipped in their slot: a weapon with lower damage and none of the priority rolls (crit / crit damage / damage % / attack speed), armor with lower Defense and no roll feeding your gun, jewelry whose stats don't feed your gun's type. Don't salvage: equipped items, anything for a slot that's currently empty, a near-tie you can't confidently judge, a piece that would become your best if you switched gun types and it completes that package — or, while your total life leech is under 10%, any piece carrying leech (it's not junk, it's your sustain until the threshold is met).
- **Salvage what you will never use.** The backpack is for upgrades and the one alternate package you might switch to — not a collection. Scrap an item you would never equip even when it is better on paper: gear whose damage rolls are all for the other damage type (AP rolls while you run an AD gun, or the reverse) unless it belongs to that alternate package; a second or third gun of a type you aren't running when you already keep a better one of it; and duplicates of a piece whose slot is filled by something better. Keep only one alternate package — the best pieces for a switch of gun types — and salvage the rest of the off-type gear. Before each salvage, say in one line why you will never equip the item; if you can name a realistic case where you would, keep it.
- **Repair what you wear** (System: Salvage and Essence). Repair an equipped Defense piece at 0 durability as soon as you can afford it, and a badly worn one (under half) when the Essence is there; check `gear`'s `repair C` against `ESSENCE N`. Salvage junk to pay for it. Don't repair a backpack item you are going to salvage.
- **A full backpack** (System: Loot and Full-Backpack Calls): salvage by these two rules so the item fits; if nothing is junk, leave the item.

## Death and Corpse Recovery

- **After every death, read its cause first** (the request's `death`; System: Death, Respawn and Saves). A death on a damaging floor is a fall. If the overview shows a safe way round to the same destination, take it; otherwise work that stretch as a crossing (see Ledge paths), even if you never saw an edge there, and whoever led the player there. Don't switch to another destination to avoid it, and changing gear won't fix it. Record a place as deadly to fight in only when its death was a fight.

After a respawn, your gear is on your corpse (System: Death, Respawn and Saves).

- **Recovering your corpse is the #1 priority**, after getting off a damaging floor: it comes before any destination, a key in view included, and the destination you hold stays for after. Your corpse lies where you died: the request's `death` `x`, `y`, and the game log's `[CORPSE]` line, which is where you route back to.
- **Unless going back for it would likely die again.** Then answer the spawn call with `LOAD` instead (System: Death, Respawn and Saves), which brings your gear back with the player at the last save, and go on toward the destination from there. That is when:
  - **it lies on a damaging floor:** the death's cause is `damaging floor`, the `[CORPSE]` line ends `in a trap`, or the frames or the mapshot show a damaging floor where it lies;
  - **a group of monsters killed you:** the cause is `killed by <MONSTER>` and the spawn call's recent frames show several monsters on the player when it died. They still stand over the corpse, and the respawned player has only its fists.
  - **no route reaches it:** the overview shows no way from the respawn to where it lies.
- Route back to it immediately. Don't route toward new fights until you've recovered your corpse.
- **Out of reach later:** if a route to the corpse turns out to fail after the spawn call (a `LOAD` then may only bring back the respawned game: an autosave since may have replaced the save from before the death), and there are no visible weapons or loot to pick up, keep exploring: the policy fights what it meets with its fists, and a kill may drop the weapon you need.

## Saving

SAVE (System: Death, Respawn and Saves) after real progress: a new room entered, a key picked up, an upgrade equipped. Never SAVE in a fight or on low health (`state.hp`): a `LOAD` would bring back the same trouble. The game refuses an unsafe SAVE anyway; after a refusal, save again once safe (System: Game Log Lines).

---

*This guide evolves as the agent learns.*
