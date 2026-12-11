# How to Play DiabloDoom (Agent Strategy Guide)

This is the public strategy guide for teaching our AI agent to play DiabloDoom — a Diablo-style mod of Doom. If you have ideas for better tactics, we want to hear them!

## Exploration Strategy

Priority order:

1. **After picking up loot** → Check inventory, equip upgrades immediately (a magic or better pickup asks you with a `loot` request):
   - **Match the gun to your stats — the first rule of gearing.** Every gun is AD or AP (its magazine type is its damage type). An AD gun scales with AD stats; an AP gun with AP stats. Run an AD gun when your gear stacks AD, an AP gun when it stacks AP — and when you change gun types, re-check the rest of your gear so its flat and % bonuses follow the gun. A mismatched gun wastes every damage-% roll on your other pieces.
   - **Check strength before you equip.** Your strength is only what your equipped gear gives (`STR` in `gear`'s `TOTALS`, `gear STR` in an `INSPECT`); a gun's requirement is its `needs N STR`. A gun above your total is disabled — you fight with fists — so it is no upgrade, however good its rolls, until your gear lifts you to it. Swapping out a piece that gives STR lowers the total: check that your gun still clears it. A STR roll that lifts you to a better gun is worth a lot; past what your gun needs it is a minor stat. Don't salvage the STR pieces your gun depends on.
   - **Weapon stats, in priority order: crit chance, crit damage, damage %, attack speed.** When choosing between weapons, prefer the one whose rolls carry crit chance / crit damage / damage % (of Slaying for AD, of the Magus for AP) / attack speed (haste). Matched flat damage (Soldier's on an AD gun, Wizard's on an AP gun) comes after those four; utility rolls last. Leech's place depends on your total — see the next rule.
   - **Life leech exception: while your TOTAL life leech is under 10%, leech rolls rank with the priority four.** A weapon or ring whose leech gets your total to 10% beats a marginally better crit roll without leech — sustain first. Once your total leech is 10% or more, leech is just less important — it no longer ranks with the priority four, but it still counts in a piece's favor; it is never worthless. (Check the character screen for your current total.)
   - Helm/Armor/Boots/Gloves/Belt: equip if higher Defense or resistances (Defense is the sum of those five slots only; shields give no Defense). A piece at 0 durability gives no Defense until repaired. On these pieces too, a roll that feeds your gun (its damage %, crit, haste) outranks a generic roll of similar size.
   - Rings/Amulet/Clips: equip if its stats feed your current gun's type (AD rolls with an AD gun, AP rolls with an AP gun) or the slot is empty; crit and haste rolls outrank flat stats here too.
   - Don't hoard upgrades in the backpack — equip them
   - **Salvage the clearly inferior to make room.** After equipping, scrap backpack items that are clearly worse than what's equipped in their slot: a weapon with lower damage and none of the priority rolls (crit / crit damage / damage % / attack speed), armor with lower Defense and no roll feeding your gun, jewelry whose stats don't feed your gun's type. Salvaging pays Essence and frees grid space for future loot — a pack full of junk is loot left on the ground later. Read item indices off the inventory screenshot; INSPECT an item to read its exact stats, then salvage by its index; never guess an index. Always INSPECT before equipping or salvaging an item. Don't salvage: equipped items, anything for a slot that's currently empty, a near-tie you can't confidently judge, a piece that would become your best if you switched gun types and it completes that package — or, while your total life leech is under 10%, any piece carrying leech (it's not junk, it's your sustain until the threshold is met). If a pickup fails because the backpack is full, salvage the clearly-inferior items so the next one fits — a pack full of scrap leaves loot on the ground.
   - **Salvage what you will never use.** The backpack is for upgrades and the one alternate package you might switch to — not a collection. Scrap an item you would never equip even when it is better on paper: gear whose damage rolls are all for the other damage type (AP rolls while you run an AD gun, or the reverse) unless it belongs to that alternate package; a second or third gun of a type you aren't running when you already keep a better one of it; and duplicates of a piece whose slot is filled by something better. Keep only one alternate package — the best pieces for a switch of gun types — and salvage the rest of the off-type gear. Before each salvage, INSPECT the item and say in one line why you will never equip it; if you can name a realistic case where you would, keep it.

2. **Key visible** (small red/blue/yellow card on ground or pedestal) → Put a waypoint onto it immediately; passing over it picks it up. This is high priority.
   - You don't need a precise estimate. Add your rough distance to your current position: facing east with the key ~150 ahead → WAYPOINT (your x + 150) (your y). Close ~50, medium ~150, far ~300.
   - A point inside a wall only stalls the policy short of it. At the next request, if the key is still there, correct the point from your new position. Repeat until it walks over it. Iterative correction beats one-shot precision.

3. **Enemy visible** → The policy fights on its own. Don't route it into a crowd of enemies, and point it back to your goal once the fight is over.

   - **Fists and the chainsaw are melee — they only hit a foe right next to you.** Close to melee range before attacking with them; an attack from farther away can't land.
   - **Don't attack barrels with melee — they explode.** At melee range you take the full splash, so leave them alone up close.

## Death and Corpse Recovery

- When you die, review the segment video covering your death before you respawn — its frames show what killed you and where your corpse fell, which is what you navigate back to.
- **After respawning, recovering your corpse is the #1 priority.** Your inventory and equipment are on the corpse at the death location.
- Route back to it immediately with waypoints. Do NOT steer toward new fights until you've recovered your corpse.
- **Swap back after combat.** If you swap to a different weapon for any reason, swap back to your best weapon after combat ended.
- **Exception:** If the corpse is unreachable (no route reaches it) and there are no visible weapons or loot to pick up, you may engage nearby enemies with your fists. Killing an enemy may drop the weapon you need. Don't wander aimlessly — if you fight, fight to get gear.

## Weapons

How each weapon type works, and what it is good against. Guns are AD or AP by magazine type (see the gearing rules above) — match the gun to your stats. Base damage is low on purpose; your gear's rolls are the real damage. Strength requirements (gear STR total): fists, pistol, plasma 0 (free); shotgun 2; double shotgun 4; chainsaw 5; rocket launcher 6; chaingun 8; BFG 10. A gun you can't lift falls back to fists.

- **Fists.** Unarmed default. Melee only — a foe right next to you, nothing farther. Very fast (fastest attack in the game), no ammo. Strength scales fist damage. Good for: niche strength builds only. Bad against: anything at a distance — fists can't reach it, so don't stand there punching air; switch to a ranged gun.
- **Pistol (Sidearm).** AD. Single shot, reliable at range. Good with a shield — lots of kiting and strafing around corners.
- **Shotgun.** AD. Close-range burst — 4 pellets, each rolling separately, so all four have to connect. Good in close distance against beefy enemies such as demons or cacodemons. Bad at a distance — the pellets spread and most miss.
- **Chaingun.** AD. 3-round burst, fast, cheap ammo (1 per shot). Good for kiting.
- **Rocket launcher.** AP. Fires a rocket with splash (128 radius, half damage to anything nearby). Slow. Good for long distance grouped enemies. Bad up close: the splash hits you too, so never fire it at point-blank range.
- **Plasma rifle (Pulse).** AP. Fast (same speed as the chaingun) and the fast AP weapon. Heat-based: each shot adds heat, and the weapon stops firing when it overheats — firing pauses the heat drain for a round, so longer bursts want more Energy (capacity). Good for kiting.
- **BFG.** AP. The ultimate: highest damage (10–18) with the biggest splash (192 radius). Slow, with a long reload. Good for sniping at a distance. Needs Energy attributes, cooldown reduction, or kill-replenish ammo to be useful.
- **Chainsaw.** AD. Melee only, but it has inherent lifesteal (30% of damage returns as health). Good for melee lifeleech builds. Bad against: anything at a distance, same as fists.
- **Double shotgun (SSG).** AP. 8 pellets — the biggest close-range burst in the game — with knockback that shoves the target back a tile. Cooldown-gated reload (breach). Good in close distance against beefy enemies such as demons or cacodemons, and the knockback keeps a dangerous enemy at arm's length. Bad at a distance — most pellets miss.

When you change gun types, re-check your gear (see the gearing rules above): the flat and % bonuses have to follow the gun. And if the enemy is far away, use a ranged gun — don't walk up to it with fists or the chainsaw when a pistol, chaingun, or plasma rifle is in your pack.

## General Tips

- Equip upgrades immediately — don't save them for later.

---

*This guide evolves as the agent learns.*
