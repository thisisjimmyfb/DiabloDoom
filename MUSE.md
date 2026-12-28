# MUSE.md — Working on DiabloDoom from a Muse VM

> For a Muse building or running this repo on its VM. Gameplay
> instructions for the farm/policy agent are `agent/SYSTEM_PROMPT.md` and
> `agent/PROMPT.md`; avatar integration is `agent/MUSE.md`; repo rules
> are `AGENTS.md`. This file is VM operations only.

## Audio breaks after every VM recycle — fix it without losing audio

**Prefer the audio-preserving fix.** Installing the real libraries is
the fix. Stub libraries, `-nosound`, `-nomusic`, or disabling music in
config are last resorts to get a run started, never the end state — if
you resort to one, say so plainly in your report so it gets repaired.

### How it breaks

A VM recycle wipes everything outside the home directory: `/usr`,
`/usr/local/lib`, and usually `/var/cache/apt/archives`. The home
directory persists, so the vendored libraries in
`third_party/runtime-libs/` (SDL2, SDL2_mixer, SDL2_net, FluidSynth)
survive — but their transitive dependencies lived in `/usr` and are
gone:

- SDL2_mixer needs **libmodplug** (tracker music) and **libopusfile**
  (Opus music).
- FluidSynth needs **libinstpatch** (soundfont loading), **libjack**,
  and **libpipewire** (plus `libspa` modules).

Symptoms, in the order you usually meet them:

- `ldd build/src/chocolate-doom` shows `not found` for the libraries
  above, and the game will not start.
- The game starts but dies with `symbol lookup error: undefined
  symbol: ModPlug_…` / `ipatch_…` / `pw_…` — a stub or partial library
  is present.
- Rebuilding fails at link time with undefined `ModPlug_*` references
  from `libSDL2_mixer.so`, even though the old binary ran.
- The game runs but replays have no music: a stub library satisfied
  the loader and silently killed that audio path (see below).

### The stub trap

A ~15 KB `.so` exporting a handful of symbols is a stub, not a
library. It satisfies `ldd` and lets the game start, but every call
into it returns 0: a libmodplug or libopusfile stub means no tracker /
Opus music, a libinstpatch stub means FluidSynth cannot load a
soundfont. `agent/doom_loop.sh` (`restore_stub_libs`) generates such
stubs automatically so a scheduled run is not lost to a recycle —
that is a tourniquet, not a repair. The one harmless stub is
libjack (and the empty libpipewire): under the headless
`SDL_AUDIODRIVER=dummy` those drivers are never selected, and replay
capture records the game's internal mix, so they cost no audio. Still
prefer the real packages when apt works.

Check what you actually have before trusting `ldd`:

```sh
ldd build/src/chocolate-doom | grep -E 'not found|modplug|opusfile|instpatch|jack|pipewire'
ls -l /usr/local/lib/libmodplug.so.1 /usr/lib/x86_64-linux-gnu/libinstpatch-1.0.so.2
```

Real libraries are hundreds of KB with hundreds of exported symbols
(`nm -D <lib> | grep -c ' T '`); stubs are ~15 KB with ~10.

### The audio-preserving fix

Install the real runtime packages:

```sh
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
  libsdl2-mixer-2.0-0 libsdl2-net-2.0-0 libfluidsynth3 \
  libmodplug1 libopusfile0 libinstpatch-1.0-2 \
  libpipewire-0.3-0t64 libspa-0.2-modules
sudo ldconfig
```

If `.deb`s survive in `/var/cache/apt/archives`, `dpkg -i` on them is
faster and works offline; use `--force-depends` for libfluidsynth3
when only libjack is missing, and stub libjack alone (above).

For a rebuild, the `-dev` headers are wiped too. They are vendored:
`third_party/dev-debs/install.sh`. Back up
`build/src/chocolate-doom` before rebuilding — a failed link deletes
the existing binary — then re-run `cmake .` in the build directory,
because the old `link.txt` goes stale across recycles.

### apt on this VM

- `/etc/apt/sources.list.d/ubuntu.sources` must list the **azure**
  mirror only. Recycles restore a second mirror (cogentco) that makes
  `apt-get update` hang for many minutes and exit with half-written
  lists; the symptom is `no installation candidate` for packages that
  exist. Trim it back to azure, then update again. If the file is
  owned by `nobody:nogroup` and unwritable in place, `sudo rm` it and
  write a fresh azure-only one.
- A partial `apt-get update` (slow mirror, timeout) leaves partial
  lists and `no candidate` errors. Retry the update until it
  completes before concluding a package is unavailable; download in
  small batches if the mirror crawls.
- Backgrounded apt runs can orphan `apt-get` children that hold the
  lists lock. Kill them by exact PID, never `pkill -f apt-get` (it
  matches your own shell).
- Never use `apt --fix-broken install` for game-library recovery: its
  dependency cleanup removes pipewire/FluidSynth/SDL2_mixer again.
- dpkg status can survive a recycle while the files do not: apt may
  call a package "already the newest version" with its libraries
  missing. Trust `ldd` and the files on disk, not apt's word.

### Verify audio, not just startup

A clean `ldd` proves the loader is satisfied, not that audio works.
After the fix: no `not found` lines, real library sizes, a smoke
launch with no `symbol lookup error`, and a capture segment whose
audio track actually carries sound/music. Report which libraries are
real and which, if any, are still stubs.
