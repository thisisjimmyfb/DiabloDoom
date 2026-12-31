#!/bin/bash
# DiabloDoom farm: Ralph-style vision-driven loop.
#
# On launch:
#   1. git pull --rebase from GitHub; if new changes, rebuild the game.
#   2. Launch the game.
#   3. Loop until timeout or game ends:
#      - Capture replay video via REPLAY driver command (15s H.264 + AAC)
#      - Feed replay video + PROMPT.md + game log to vision LLM
#      - Vision LLM decides action(s); send via FIFO
#      - Repeat
#
# The vision LLM integration is via the VISION_CMD env var: a command that
# takes (replay_path, prompt_path, log_path) and outputs the driver
# command(s) to send (e.g. "WAYPOINTS x y x y\n", "INVENTORY\n").
# Default: a subagent worker (see PROMPT.md) provides vision.
#
# VLM modes: --drive_loop [--file path] | --monitor_consult (see below).
# The workflow (scripts/workflows/diablo-doom-loop.js) drives the loop: the
# script only starts the policy driver, passes the VLM's commands to it and
# hands its consult requests back -- it never decides. Only a drive_loop that
# starts a driver pulls or rebuilds (on a VM); neither mode kills other games.
#
# Locally (off a Muse VM, 2026-12-02) the trained policy drives instead
# (DRIVER=policy, agent/rl/drive.py): no pull or rebuild, the repo the script
# is in, saves in the game's own ~/.local/share/chocolate-doom/savegames/<iwad>/ (one
# folder per IWAD, the VLM driver's too; ~/.local/share/diablodoom/policy-save for
# every IWAD until 2026-12-23), logs in
# ~/.local/state/diablodoom and /tmp/doom_hourly.log. E.g.
#   FARM_SECONDS=0 HEADLESS=0 agent/doom_loop.sh   # watch it in a window until Ctrl-C (saves on the way out)
#   agent/doom_loop.sh --iwad wad/UltimateDoom/DOOM.WAD --maps "1 2"   # the IWAD and the level (DOOM_WAD, WARP)
#
# Override paths via environment variables.

set -e

# --iwad PATH and --maps "E M" (2026-12-23): DOOM_WAD and WARP, read before the
# defaults below; they were ignored before. --maps is the start level (a loaded
# save overrides it, RESUME=1).
_prev=""
for _arg in "$@"; do
    case "$_prev" in
        --iwad) DOOM_WAD="$(realpath -m "$_arg")"; _prev=""; continue ;;
        --maps|--warp) WARP="$_arg"; _prev=""; continue ;;
    esac
    case "$_arg" in
        --iwad|--maps|--warp) _prev="$_arg" ;;
        --iwad=*) DOOM_WAD="$(realpath -m "${_arg#--iwad=}")" ;;
        --maps=*|--warp=*) WARP="${_arg#*=}" ;;
    esac
done
if [ -n "$_prev" ]; then
    echo "$0: $_prev needs a value" >&2
    exit 2
fi
if [ -n "${DOOM_WAD:-}" ] && [ ! -f "$DOOM_WAD" ]; then
    echo "$0: no IWAD at $DOOM_WAD" >&2
    exit 2
fi

# ==================== CONFIG ====================
# Muse VM or a local machine (2026-12-02): on a VM the farm's ~/workspace
# layout, pull + rebuild and the plain game's command file; locally the repo
# this script is in, no pull or rebuild, and the policy driver (DRIVER below).
if [[ "${JARVIS_FQDN:-}" == *"metaaivm.com"* ]]; then
    ON_MUSE_VM=true
else
    ON_MUSE_VM=false
fi
if [ "$ON_MUSE_VM" = true ]; then
    REPO="${REPO:-$HOME/workspace/DiabloDoom}"
    DOOM_WAD="${DOOM_WAD:-$HOME/workspace/doom/freedoom1.wad}"
    LOG="${LOG:-$HOME/workspace/doom_hourly.log}"
    SCREEN_DIR="${SCREEN_DIR:-$HOME/workspace/screenshots}"
else
    REPO="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
    DOOM_WAD="${DOOM_WAD:-$REPO/wad/FreedoomPhase1/FREEDOOM1.WAD}"
    LOCAL_STATE="${LOCAL_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/diablodoom}"
    LOG="${LOG:-$LOCAL_STATE/doom_hourly.log}"
    SCREEN_DIR="${SCREEN_DIR:-$LOCAL_STATE/screenshots}"
    mkdir -p "$(dirname "$LOG")"
fi
GAME="${GAME:-$REPO/build/src/chocolate-doom}"
GAME_LOG="${GAME_LOG:-/tmp/doom_hourly.log}"
# Written by pull_and_rebuild when the run will NOT be on pushed code (pull
# failed, dirty tree, rebuild failed); launch_driver stamps it into the run
# log so the report labels a stale-code run instead of continuing silently.
STALE_MARKER="/tmp/doom_stale_code.txt"
# Screenshots: /tmp on Muse VMs (ephemeral), $HOME/doomshots on local machines.
if [[ "${JARVIS_FQDN:-}" == *"metaaivm.com"* ]]; then
    SHOTDIR="${SHOTDIR:-/tmp/doomshots}"
else
    SHOTDIR="${SHOTDIR:-$HOME/doomshots}"
fi
# Avatar face: the game launches with the user's avatar PWAD.
# On a Muse VM the slot is ~/workspace/DiabloDoom/avatar/user.wad
# (seeded from the default Jolly face if empty; an existing user.wad
# is never overwritten). Elsewhere it is the committed default,
# $REPO/agent/jolly.wad, directly. Overridable via AVATAR_WAD, like
# the script's other paths.
if [[ "${JARVIS_FQDN:-}" == *"metaaivm.com"* ]]; then
    AVATAR_WAD="${AVATAR_WAD:-$HOME/workspace/DiabloDoom/avatar/user.wad}"
else
    AVATAR_WAD="${AVATAR_WAD:-$REPO/agent/jolly.wad}"
fi
CMDFILE="${CMDFILE:-/tmp/doom_cmd.txt}"
# Autosave location: chocolate-doom stores per-IWAD saves under
# savegames/<wad-basename>/; a legacy flat one may also exist. The autosave
# pair is auto slot 3: doomsav2.dsg + progress_auto3.dat, LOAD 2 (slot 1,
# doomsav0.dsg / LOAD 0, until 2026-12-07).
AUTOSAVE_DSG=doomsav2.dsg
# AUTOSAVE_DIR="$HOME/.local/share/chocolate-doom/savegames/$(basename "${DOOM_WAD:-$HOME/workspace/doom/freedoom1.wad}")"   (until 2026-12-23)
# The game names the folder in lower case (d_iwad.c D_SaveGameIWADName: doom.wad
# for DOOM.WAD and DOOM1.WAD, freedoom1.wad for FREEDOOM1.WAD).
save_iwad_name() {
    local n
    n="$(basename "$1" | tr '[:upper:]' '[:lower:]')"
    [ "$n" = doom1.wad ] && n=doom.wad
    echo "$n"
}
AUTOSAVE_DIR="$HOME/.local/share/chocolate-doom/savegames/$(save_iwad_name "${DOOM_WAD:-$HOME/workspace/doom/freedoom1.wad}")"
autosave_exists() {
    [ -f "$AUTOSAVE_DIR/$AUTOSAVE_DSG" ] || [ -f "$HOME/.local/share/chocolate-doom/$AUTOSAVE_DSG" ]
}
SETUP_LOCK="${SETUP_LOCK:-/tmp/doom_setup.lock}"
PROMPT="${PROMPT:-$REPO/agent/PROMPT.md}"
FARM_SECONDS="${FARM_SECONDS:-300}"

# The VLM's modes (2026-12-02; observe and act before): the policy driver
# (agent/rl/drive.py) runs in the background and freezes on a consult request.
#   --drive_loop [--file path]  start the driver if none runs; the file's commands
#                               answer the request monitor_consult handed out
#                               (ANSWER <id> + them + RESUME) -> JSON {ok}; none
#                               sent when that one is already answered
#   --monitor_consult           wait for the next request -> JSON {id, why, recent,
#                               mapshot, map_view, overview, overview_view, state}
#   --subagent setup            the plain game's (the VLM driving it), unused with these
# (--subagent drive_loop / monitor_consult work too.)
# Subagent mode never pulls, rebuilds, or kills the game.
SUBAGENT=false
SUBCMD=""
ACT_FILE=""
PREV=""
for arg in "$@"; do
    if [ "$PREV" = "--iwad" ] || [ "$PREV" = "--maps" ] || [ "$PREV" = "--warp" ]; then PREV=""; continue; fi   # read at the top
    if [ "$PREV" = "-s" ]; then START_MS="$arg"; PREV=""; continue; fi
    if [ "$PREV" = "-l" ]; then LIMIT_S="$arg"; PREV=""; continue; fi
    if [ "$PREV" = "--file" ]; then ACT_FILE="$arg"; PREV=""; continue; fi   # --file <path>, as SYSTEM_PROMPT.md writes it (2026-12-09)
    case "$arg" in
        --subagent) SUBAGENT=true ;;
        setup|drive_loop|monitor_consult) SUBCMD="$arg" ;;
        --drive_loop|--drive-loop) SUBAGENT=true; SUBCMD=drive_loop ;;
        --monitor_consult|--monitor-consult) SUBAGENT=true; SUBCMD=monitor_consult ;;
        --file) PREV="--file" ;;
        --file=*) ACT_FILE="${arg#--file=}" ;;
        --start-ms=*) START_MS="${arg#--start-ms=}" ;;
        --limit-s=*) LIMIT_S="${arg#--limit-s=}" ;;
        -s) PREV="-s" ;;
        -s=*) START_MS="${arg#-s=}" ;;
        -l) PREV="-l" ;;
        -l=*) LIMIT_S="${arg#-l=}" ;;
        --iwad|--maps|--warp) PREV="$arg" ;;
        --iwad=*|--maps=*|--warp=*) ;;
        *) echo "$0: ignoring unknown argument: $arg" >&2 ;;   # (silently until 2026-12-23)
    esac
done
WARP="${WARP:-1 1}"
SKILL="${SKILL:-1}"                       # 2026-12-03: easy ("I'm Too Young to Die" is 1); the game's default 3 before
GAME_WIDTH="${GAME_WIDTH:-960}"
GAME_HEIGHT="${GAME_HEIGHT:-600}"
# Vision command: takes screenshot, prompt, log; outputs driver commands.
# If unset, the loop pauses for manual/external vision input.
VISION_CMD="${VISION_CMD:-}"
# Who drives (2026-12-02): vlm, the plain game driven through its command
# file by the vision loop below (Muse VMs only: the game reads the file only
# there); policy, agent/rl/drive.py -- the trained policy drives a -rlenv game,
# reading outside commands (SAVE, QUIT, REPLAY, ...) from $CMDFILE as its
# inbox. Default: vlm on a VM, policy elsewhere.
if [ "$ON_MUSE_VM" = true ]; then
    DRIVER="${DRIVER:-vlm}"
else
    DRIVER="${DRIVER:-policy}"
fi
RL_DIR="${RL_DIR:-$REPO/agent/rl}"
RL_PY="${RL_PY:-$RL_DIR/.venv/bin/python}"
POLICY_CKPT="${POLICY_CKPT:-}"            # empty: drive.py's default, the newest agent/rl/runs/*/doom-runner.pt
# A Hugging Face model repo (2026-12-03, e.g. user/name): each driver launch
# drives its doom-runner.onnx, fetched when the repo's is newer (drive.py
# --hub-repo; the drive extra, no torch). Wins over POLICY_CKPT.
POLICY_HUB="${POLICY_HUB:-}"
# POLICY_SAVEDIR="${POLICY_SAVEDIR:-${XDG_DATA_HOME:-$HOME/.local/share}/diablodoom/policy-save}"   (every IWAD's, until 2026-12-23)
POLICY_SAVEDIR="${POLICY_SAVEDIR:-$AUTOSAVE_DIR}"   # the game's own per-IWAD folder, saved into in place (drive.py --savedir)
POLICY_SAVES="doomsav2.dsg progress_auto3.dat doomsav3.dsg"   # the driver's: the autosave pair and its SAVE slot (drive.py SAVE_SLOT)
POLICY_RUN="${POLICY_RUN:-$(dirname "$LOG")/doom_policy_run}"  # the run id the saves belong to (in the save folder as .run until 2026-12-23)
POLICY_ARGS="${POLICY_ARGS:-}"            # more drive.py arguments, e.g. "--temperature 0.5"
HEADLESS="${HEADLESS:-1}"                 # 0: a window to watch (no sound under -rlenv)
# CAPTURE="${CAPTURE:-0}"   (off until 2026-12-03)
CAPTURE="${CAPTURE:-1}"                   # 1: continuous 15 s replay segments into $SHOTDIR, listed in each consult request
REPLAY_WAYPOINT="${REPLAY_WAYPOINT:-1}"   # 1: the waypoint drawn into the replay MP4s (-replaywaypoint, 2026-12-04; the consult's recent frames too until 2026-12-23); 0 none
DRIVE_PIDFILE="${DRIVE_PIDFILE:-/tmp/doom_drive.pid}"
# The VLM's consult requests (drive.py --consult-dir) and their trigger (2026-12-02):
# CONSULT_STUCK struggle meter seconds (no new room, no waypoint progress) that ask,
# CONSULT_EVERY game seconds between timer requests; 0 never. CONSULT_LOOT the lowest
# picked-up item tier that asks (1 magic, 2 rare, 3 set, 4 unique; empty never),
# CONSULT_LOOT_RARITY 1: each such pickup asks with a chance from its tier's drop odds
# (unique always, set ~2/3, rare ~3/10, magic ~1/7; drive.py Consult.loot_chance); 0 every one.
# CONSULT_FULL 1 (2026-12-11): walking over an item with the backpack full asks; 0 never.
if [ "$ON_MUSE_VM" = true ]; then
    CONSULT_DIR="${CONSULT_DIR:-/tmp/doom_consult}"
else
    CONSULT_DIR="${CONSULT_DIR:-$LOCAL_STATE/consult}"
fi
RESUME="${RESUME:-1}"                     # 1 (2026-12-07): a new run resumes from the last run's saves; 0: a fresh game each run
CONSULT="${CONSULT:-1}"                   # 0 (2026-12-07): never consult -- no --consult-dir, so no waypoints either; the policy plays alone
# (with HEADLESS=0, N in the game window routes to a neighbouring sector, 2026-12-17: WAYPOINT NEIGHBOR)
CONSULT_EVERY="${CONSULT_EVERY:-0}"
# CONSULT_STUCK="${CONSULT_STUCK:-0}"   (off until 2026-12-03)
# CONSULT_STUCK="${CONSULT_STUCK:-20}"    # on (2026-12-03): 20 game seconds with no new room and no waypoint progress
CONSULT_STUCK="${CONSULT_STUCK:-30}"      # 2026-12-09: 30, fewer consults
# CONSULT_LOOT="${CONSULT_LOOT-2}"        # 2026-12-03: a rare or better pickup asks
CONSULT_LOOT="${CONSULT_LOOT-1}"          # 2026-12-05: a magic or better pickup asks
CONSULT_LOOT_RARITY="${CONSULT_LOOT_RARITY:-1}"   # 2026-12-09: by drop odds (every one before), fewer consults
CONSULT_FULL="${CONSULT_FULL:-1}"
DRIVE_LOOP_WAIT="${DRIVE_LOOP_WAIT:-0}"   # drive_loop's longest wait for a request, seconds (0: as long as it takes)
# ================== END CONFIG ==================

# ---- Stage timing log (2026-10-20) ----
# Every loop stage (setup / observe / vision / act) writes timestamped
# lines to $LOG so per-stage durations can be read off afterwards:
#   [STAGE] <stage> start|mark|end ... ms=<elapsed>
# The vision stage runs inside the worker agent (between observe and
# act), so the script measures it as the gap: act.start - observe.end.
# Inter-call state (last stage end, epoch ms) lives in a small file.
STAGE_STATE="${STAGE_STATE:-/tmp/doom_loop_stage.env}"
stage_log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S.%3N')] [STAGE] $*" >> "$LOG"
}
now_ms() { date +%s%3N; }
stage_state_set() { # key value
    local tmp="${STAGE_STATE}.tmp.$$"
    grep -v "^$1=" "$STAGE_STATE" 2>/dev/null > "$tmp" || true
    echo "$1=$2" >> "$tmp"
    mv "$tmp" "$STAGE_STATE"
}
stage_state_get() { # key -> value or empty
    grep "^$1=" "$STAGE_STATE" 2>/dev/null | tail -1 | cut -d= -f2
}

pull_and_rebuild() {
    cd "$REPO"
    local before after last_built stale="" dirty
    last_built=$(cat "$REPO/build/.built_head" 2>/dev/null || echo "none")
    before=$(git rev-parse HEAD)
    echo "[$(date)] Pulling from GitHub..." >> "$LOG"
    if git pull --rebase 2>> "$LOG"; then
        after=$(git rev-parse HEAD)
        dirty=$(git status --porcelain --untracked-files=no)
        [ -n "$dirty" ] && stale="dirty tree at $after: $(echo "$dirty" | tr '\n' ';')"
        # Rebuild if the pull moved HEAD, OR if local commits (pushed from this
        # VM) left the binary behind — pull never moves HEAD for those.
        if [ "$before" != "$after" ] || [ "$after" != "$last_built" ]; then
            echo "[$(date)] Binary stale (built=$last_built, HEAD=$after), rebuilding..." >> "$LOG"
            cp "$GAME" ~/workspace/chocolate-doom.farm-backup 2>/dev/null || true
            # Install vendored dev headers (third_party/dev-debs) if the system
            # lost them (VM recycle wipes /usr). SDL2 itself falls back to
            # third_party/ via CMakeLists.txt; FluidSynth/SampleRate need debs.
            if [ ! -f /usr/include/fluidsynth.h ]; then
                sudo dpkg -i "$REPO/third_party/dev-debs/"*.deb >> "$LOG" 2>&1 || true
            fi
            cd "$REPO/build"
            # Re-run cmake (link.txt goes stale across VM recycles).
            cmake . >> "$LOG" 2>&1 || echo "cmake failed" >> "$LOG"
            if make -j2 chocolate-doom >> "$LOG" 2>&1; then
                echo "[$(date)] Rebuild successful" >> "$LOG"
                echo "$after" > "$REPO/build/.built_head"
                cp "$GAME" ~/workspace/chocolate-doom.farm-backup
            else
                echo "[$(date)] Rebuild FAILED, restoring backup" >> "$LOG"
                cp ~/workspace/chocolate-doom.farm-backup "$GAME" 2>/dev/null || true
                stale="rebuild failed at $after, restored backup binary"
            fi
            cd "$REPO"
        else
            echo "[$(date)] Binary already current ($after)" >> "$LOG"
        fi
    else
        echo "[$(date)] git pull failed, continuing with existing binary" >> "$LOG"
        stale="git pull failed, running existing code at $(git rev-parse HEAD)"
        dirty=$(git status --porcelain --untracked-files=no)
        [ -n "$dirty" ] && stale="$stale; dirty tree: $(echo "$dirty" | tr '\n' ';')"
    fi
    if [ -n "$stale" ]; then
        echo "[$(date)] $stale" > "$STALE_MARKER"
    else
        rm -f "$STALE_MARKER"
    fi
}


mkdir -p "$SCREEN_DIR" "$SHOTDIR"
echo "[$(date)] Starting DiabloDoom Ralph loop" >> "$LOG"

# 1. Pull latest from GitHub; rebuild if changed.
# Skipped entirely in --subagent mode (never pull, never rebuild), and off a
# Muse VM unless PULL=1 (2026-12-02: a local checkout is the user's to pull
# and build).
if [ "$SUBAGENT" != true ]; then
    if [ "$ON_MUSE_VM" = true ] || [ "${PULL:-0}" = 1 ]; then
        pull_and_rebuild
    else
        echo "[$(date)] Local run: no pull or rebuild (PULL=1 to pull and rebuild)" >> "$LOG"
    fi
fi # end: skip pull/rebuild in --subagent mode (except setup, see below)

# Pull from GitHub; rebuild the binary if anything changed.
# Backs up the live binary first (a failed link step can destroy it).
# 2. Check binary exists.
if [ ! -f "$GAME" ]; then
    echo "Game binary missing at $GAME" >> "$LOG"
    echo "Game binary missing at $GAME (build it: scripts/build.sh)" >&2
    exit 1
fi
# The plain game reads $CMDFILE only on a Muse VM (D_OnMuseVM), so off one
# only the policy driver can play.
if [ "$SUBAGENT" != true ] && [ "$DRIVER" = vlm ] && [ "$ON_MUSE_VM" != true ]; then
    echo "DRIVER=vlm needs a Muse VM (the game reads $CMDFILE only there); use DRIVER=policy" >&2
    exit 1
fi

# Seed the avatar slot from the default Jolly face if the user never
# customized it. An existing user.wad is left alone, always.
ensure_avatar_wad() {
    if [ -z "${AVATAR_WAD:-}" ] || [ -f "$AVATAR_WAD" ]; then
        return 0
    fi
    mkdir -p "$(dirname "$AVATAR_WAD")" 2>/dev/null || true
    if [ -f "$REPO/agent/jolly.wad" ] && cp "$REPO/agent/jolly.wad" "$AVATAR_WAD"; then
        echo "[$(date)] Avatar slot empty, copied default jolly.wad to $AVATAR_WAD" >> "$LOG"
    else
        echo "[$(date)] Avatar slot empty and default jolly.wad unavailable, launching without avatar" >> "$LOG"
        AVATAR_WAD=""
    fi
}

launch_game() {
    cd "$SHOTDIR"
    # Clear stale FIFO (game recreates it; avoids worker-written regular file race).
    rm -f "$CMDFILE"
    # Close the setup-lock fd in the game child so the lock releases when
    # this script exits (not when the game dies).
    # stdbuf -oL -eL: force line buffering so the game log is LIVE during
    # play. stdout to a file is fully buffered by default; without this the
    # log only lands in 4-8KB blocks and at exit, blinding the agent mid-run.
    ensure_avatar_wad
    local avatar_args=()
    if [ -n "${AVATAR_WAD:-}" ] && [ -f "$AVATAR_WAD" ]; then
        avatar_args=(-file "$AVATAR_WAD")
    fi
    local wp_args=()
    [ "$REPLAY_WAYPOINT" = 1 ] && wp_args=(-replaywaypoint)
    SDL_VIDEODRIVER=${SDL_VIDEODRIVER:-dummy} SDL_AUDIODRIVER=${SDL_AUDIODRIVER:-dummy} nohup stdbuf -oL -eL "$GAME" -iwad "$DOOM_WAD" \
        "${avatar_args[@]}" "${wp_args[@]}" \
        -width "$GAME_WIDTH" -height "$GAME_HEIGHT" -warp $WARP -skill "$SKILL" \
        --continuous-capture 9>&- > "$GAME_LOG" 2>&1 &
    disown
    sleep 15
}

# Ask any running game to save and shut itself down: SAVE (slot 0,
# the autosave pair), then QUIT (clean exit, buffered log flushed --
# a SIGKILL throws both away). QUIT itself never saves; the driver
# runs one command per tic, so the save lands before the quit.
# SIGKILL remains only as the fallback for a game too wedged to read
# its FIFO. Returns non-zero if a game is still alive at the end.
stop_all_games() {
    if ! pgrep -f "chocolate-doo[m]" > /dev/null; then
        return 0
    fi
    if [ -p "$CMDFILE" ]; then
        timeout 3 bash -c 'printf "SAVE\nQUIT\n" >> "$1"' _ "$CMDFILE" 2>/dev/null || true
        local waits=0
        while pgrep -f "chocolate-doo[m]" > /dev/null && [ $waits -lt 25 ]; do
            sleep 1
            waits=$((waits+1))
        done
    fi
    if pgrep -f "chocolate-doo[m]" > /dev/null; then
        pkill -9 -f "chocolate-doo[m]" 2>/dev/null || true
        local waits=0
        while pgrep -f "chocolate-doo[m]" > /dev/null && [ $waits -lt 10 ]; do
            sleep 1
            waits=$((waits+1))
        done
    fi
    ! pgrep -f "chocolate-doo[m]" > /dev/null
}

# 3. Stop any old game, start fresh (KEEP progress.dat for continuous progress).
# Full-loop mode only: --subagent dispatches below and must NOT stop here.
if [ "$SUBAGENT" != true ] && [ "$DRIVER" != policy ]; then
stop_all_games || true
launch_game
fi

# 4. Ralph loop: screenshot -> vision -> act -> repeat.
END_TIME=$(($(date +%s) + FARM_SECONDS))
ITER=0

send_cmd() {
    # Append, never overwrite: commands the game hasn't consumed yet
    # must survive this write (before the game creates the FIFO the
    # path can be a plain file, where ">" would erase queued input).
    # The game reads the FIFO every tick (35 Hz), so a healthy write
    # drains immediately; a block means no reader right now. Retry
    # for a while (the game may be mid-relaunch) instead of dropping
    # the command -- only give up after ~30s of attempts.
    # Line protocol: every write must end with a newline; add one if
    # the caller forgot (payloads use printf %b escapes, so the check
    # is for a literal trailing "\n").
    local payload="$1"
    case "$payload" in
        *'\n') ;;
        *) payload="$payload\\n" ;;
    esac
    local attempt
    for attempt in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
        if timeout 2 bash -c 'printf "%b" "$1" >> "$2"' _ "$payload" "$CMDFILE"; then
            sleep 2
            return 0
        fi
        echo "[$(date)] send_cmd attempt $attempt blocked (FIFO not draining), retrying: $1" >> "$LOG"
        sleep 1
    done
    echo "[$(date)] send_cmd FAILED after 15 attempts, command NOT delivered: $1" >> "$LOG"
    return 1
}

# Wait until the game is actually draining the command FIFO (up to ~60s).
# Checks the path is a FIFO AND a live game process holds that exact inode
# open — this also detects the deleted-inode ghost (path inode won't match).
wait_for_fifo() {
    local timeout_s=${1:-60}
    local tries=0
    while [ $tries -lt $timeout_s ]; do
        if [ -p "$CMDFILE" ]; then
            local ino=$(stat -c %i "$CMDFILE" 2>/dev/null)
            if [ -n "$ino" ]; then
                for pid in $(pgrep -f "chocolate-doo[m]" 2>/dev/null); do
                    # Named-FIFO fds show as "-> /tmp/doom_cmd.txt", not
                    # "pipe:[ino]" (that pattern only matches anonymous
                    # pipes), so compare each fd's target inode instead.
                    for fd in /proc/$pid/fd/*; do
                        if [ "$(stat -L -c %i "$fd" 2>/dev/null)" = "$ino" ]; then
                            return 0
                        fi
                    done
                done
            fi
        fi
        sleep 1
        tries=$((tries+1))
    done
    return 1
}

# Load the autosave (auto slot 3) if it exists (resume where the last cycle left off).
# Doom savegame slot 2 + progress_auto3.dat.
# Full-loop mode only: --subagent dispatches below and must NOT send here.
# The policy driver loads its own saves (drive.py --savedir).
if [ "$SUBAGENT" != true ] && [ "$DRIVER" != policy ]; then
if autosave_exists; then
    echo "[$(date)] Autosave found, loading auto slot 3" >> "$LOG"
    send_cmd "LOAD 2\n"
    sleep 5
else
    echo "[$(date)] No autosave found, starting new game with autosave slot 3" >> "$LOG"
    # Initialize the autosave immediately.
    send_cmd "SAVE 0\n"
    sleep 5
fi
fi

take_screenshot() {
    local ts=$(date +%Y%m%d_%H%M%S)
    local out="$SCREEN_DIR/doom_ralph_${ts}_${ITER}.png"
    local before=$(ls -t "$SHOTDIR"/DOOM*.png "$SHOTDIR"/doomshots/*.png 2>/dev/null | head -1)
    send_cmd "SCREENSHOT\n"
    # Screenshots render at dispatch (~1 frame); poll briefly for the
    # new file instead of the old fixed 4s sleep.
    local newest=""
    for i in $(seq 1 8); do
        sleep 0.5
        newest=$(ls -t "$SHOTDIR"/DOOM*.png "$SHOTDIR"/doomshots/*.png 2>/dev/null | head -1)
        if [ -n "$newest" ] && [ "$newest" != "$before" ]; then
            break
        fi
        newest=""
    done
    if [ -n "$newest" ]; then
        # Upscale 3x nearest-neighbor to match display size.
        python3 - "$newest" "$out" >> "$LOG" 2>&1 <<'PYEOF' || echo "screenshot failed" >> "$LOG"
import sys
from PIL import Image
src, dst = sys.argv[1], sys.argv[2]
Image.open(src).convert("RGB").resize((960, 600), Image.NEAREST).save(dst)
print("SHOT-OK", dst)
PYEOF
        rm -f "$SHOTDIR"/DOOM*.png
        echo "$out"
    else
        echo ""
    fi
}

capture_replay() {
    local ts=$(date +%Y%m%d_%H%M%S)
    local out="$SCREEN_DIR/doom_ralph_${ts}_${ITER}.mp4"
    local before=$(ls -t "$SHOTDIR"/*.mp4 2>/dev/null | head -1)
    local newest=""
    send_cmd "REPLAY\n"
    # Async encode lands in ~2-9s; poll (exit on arrival) instead of
    # the fixed 18s sleep from the synchronous-encode era.
    for i in $(seq 1 12); do
        sleep 1
        newest=$(ls -t "$SHOTDIR"/*.mp4 2>/dev/null | head -1)
        if [ -n "$newest" ] && [ "$newest" != "$before" ]; then
            break
        fi
        newest=""
    done
    if [ -n "$newest" ]; then
        mv "$newest" "$out"
        echo "$out"
    else
        echo ""
    fi
}

# ---------------- policy driver (DRIVER=policy and drive_loop, 2026-12-02) ----------------
# agent/rl/drive.py owns the game: it launches it under -rlenv, drives it with
# the trained policy and reads $CMDFILE as its inbox (send_cmd works as
# ever). This loop only supervises: relaunch a driver that died, end the run
# after FARM_SECONDS (0: until Ctrl-C), when the driver reaches the level's
# exit (exit code 3; past the intermission first, so the next level's start autosaves, 2026-12-09), when the
# game is quit (exit code 4: the player closed it) or the driver stops any
# other way, then SAVE + QUIT through the inbox. Only a game error (exit code
# 5: the game crashed or stopped answering) is relaunched. Only the driver this script started is ever
# stopped -- never other games (training's, a player's).
DRIVE_PID=""

# RESUME=1 (2026-12-07): a new run keeps the last run's saves and drive.py
# loads the newest. RESUME=0: a new run starts a fresh game (2026-12-03): the
# driver's saves ($POLICY_SAVES; the whole folder until 2026-12-23, now the game's
# own, with a player's saves) move aside to $POLICY_SAVEDIR/.prev (replacing those there),
# so drive.py finds none and starts at $WARP on $SKILL. A relaunch within the
# same run ($1, its id: the same id as $POLICY_RUN's) keeps them, so
# it resumes from what the VLM saved this run. No id: always fresh.
fresh_policy_save() {
    local run="${1:-}" f
    if [ -n "$run" ] && [ "$(cat "$POLICY_RUN" 2>/dev/null)" = "$run" ]; then
        return 0
    fi
    [ -f "$GAME_LOG" ] && mv -f "$GAME_LOG" "$GAME_LOG.prev"   # a new run, a new driver log
    if [ "$RESUME" = 1 ] && ls "$POLICY_SAVEDIR"/doomsav[23].dsg >/dev/null 2>&1; then
        echo "[$(date)] New run: resuming from the saves in $POLICY_SAVEDIR (RESUME=1)" >> "$LOG"
    elif [ -d "$POLICY_SAVEDIR" ]; then
        rm -rf "$POLICY_SAVEDIR/.prev"
        mkdir -p "$POLICY_SAVEDIR/.prev"
        for f in $POLICY_SAVES; do
            if [ -f "$POLICY_SAVEDIR/$f" ]; then mv "$POLICY_SAVEDIR/$f" "$POLICY_SAVEDIR/.prev/"; fi
        done
        echo "[$(date)] New run: the driver's saves moved to $POLICY_SAVEDIR/.prev; starting a fresh game" >> "$LOG"
    fi
    mkdir -p "$POLICY_SAVEDIR"
    [ -n "$run" ] && echo "$run" > "$POLICY_RUN"
    return 0
}

launch_driver() {
    if [ ! -x "$RL_PY" ]; then
        echo "[$(date)] No Python at $RL_PY (set up agent/rl: see its README)" >> "$LOG"
        echo "No Python at $RL_PY (set up agent/rl: see its README)" >&2
        exit 1
    fi
    local args=(drive.py --iwad "$DOOM_WAD" --warp "$WARP" --skill "$SKILL" --savedir "$POLICY_SAVEDIR" --inbox "$CMDFILE")
    if [ "$CONSULT" = 1 ]; then
        args+=(--consult-dir "$CONSULT_DIR" --consult-every "$CONSULT_EVERY" --consult-stuck "$CONSULT_STUCK")
        [ -n "$CONSULT_LOOT" ] && args+=(--consult-loot "$CONSULT_LOOT")
        [ -n "$CONSULT_LOOT" ] && [ "$CONSULT_LOOT_RARITY" = 1 ] && args+=(--consult-loot-rarity)
        [ "$CONSULT_FULL" = 1 ] && args+=(--consult-full)
    fi
    if [ -n "$POLICY_HUB" ]; then
        args+=(--hub-repo "$POLICY_HUB")
    elif [ -n "$POLICY_CKPT" ]; then
        args+=(--checkpoint "$POLICY_CKPT")
    fi
    [ "$HEADLESS" = 1 ] || args+=(--no-headless)
    [ "$CAPTURE" = 1 ] && args+=(--capture-dir "$SHOTDIR")
    [ "$REPLAY_WAYPOINT" = 1 ] && args+=(--replay-waypoint)
    # shellcheck disable=SC2206
    [ -n "$POLICY_ARGS" ] && args+=($POLICY_ARGS)
    rm -f "$CMDFILE"
    if [ -f "$STALE_MARKER" ]; then
        echo "[pull] STALE CODE: $(cat "$STALE_MARKER")" >> "$GAME_LOG"
    fi
    echo "[$(date)] Launching the policy driver: ${args[*]}" >> "$LOG"
    if [ "${1:-}" = detached ]; then
        # drive_loop's: its own session, so it outlives this call (the VLM's turn).
        # 9>&-: the lock's descriptor stays here, or the driver would hold the lock for its whole life.
        (cd "$RL_DIR" && exec setsid stdbuf -oL -eL "$RL_PY" "${args[@]}") >> "$GAME_LOG" 2>&1 < /dev/null 9>&- &
        DRIVE_PID=$!
        disown "$DRIVE_PID" 2>/dev/null || true
    else
        (cd "$RL_DIR" && exec stdbuf -oL -eL "$RL_PY" "${args[@]}") >> "$GAME_LOG" 2>&1 9>&- &
        DRIVE_PID=$!
    fi
    echo "$DRIVE_PID" > "$DRIVE_PIDFILE"
}

driver_alive() {
    [ -n "$DRIVE_PID" ] && kill -0 "$DRIVE_PID" 2>/dev/null
}

# The driver an earlier call started (its pid file), if it is still a drive.py.
find_driver() {
    DRIVE_PID=$(cat "$DRIVE_PIDFILE" 2>/dev/null || true)
    if [ -n "$DRIVE_PID" ] && ! grep -q "drive.py" "/proc/$DRIVE_PID/cmdline" 2>/dev/null; then
        DRIVE_PID=""
    fi
}

# The oldest consult request not yet answered (its number), or nothing (one is pending at a time).
pending_request() {
    local f n
    # CONSULT=0 (2026-12-17): the driver never asks, and with no Consult it never marks an
    # earlier driver's open request stale, so one left in $CONSULT_DIR would be handed out.
    [ "$CONSULT" = 1 ] || return 0
    for f in $(ls "$CONSULT_DIR"/request-*.json 2>/dev/null | sort -t- -k2 -n); do
        n="${f##*/request-}"; n="${n%.json}"
        if [ ! -f "$CONSULT_DIR/request-$n.answered" ]; then
            echo "$n"
            return
        fi
    done
}

# Why the driver last stopped, from its log ("[drive] stopped after ...: why; ...").
# A consult request (its number) as a plain-language call for help: why it
# asks and where its recent frames, mapshot and survey frames are.
consult_message() {
    python3 - "$CONSULT_DIR/request-$1.json" "${NOTEBOOK:-$HOME/workspace/MEMORY.md}" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
why = {"stuck": "the policy is stuck (no new room, no waypoint progress)", "loot": "the policy picked up a rare or better item",
       "timer": "a timed check-in", "survey": "the survey you asked for", "inspect": "the inspect you asked for",
       "done": "the commands you sent with CONSULT_ON_DONE have finished",
       "trapped": "the player is on a damaging floor with no walk off it",
       "arrived": "the player reached the side of the point you armed with CONSULT_ON_ARRIVE",
       "switch_seen": "the player saw a switch, as you armed with CONSULT_ON_SWITCH_SEEN",
       "key_seen": "the player saw a key"}
print(f"HELP: consult {r.get('id')} needs your decision: {' and '.join(why.get(w, w) for w in str(r.get('why')).split('+'))}. "
      "The game is frozen until --drive_loop answers.")
for p in r.get("recent") or []:
    print(f"  recent:     {p}")
print(f"  mapshot:    {r.get('mapshot')}")
if r.get("overview"):
    print(f"  overview:   {r['overview']}")
if r.get("survey"):
    print(f"  survey:     {len(r['survey'])} frames, {r['survey'][0]} ...")
print(f"  request:    {sys.argv[1]}")
# The notebook with every call (2026-12-28, the user's): its destination, last try and
# notes in front of each decision, not only at a run's first request.
try:
    notebook = open(sys.argv[2], encoding="utf-8", errors="replace").read().rstrip()
except OSError:
    notebook = ""
if notebook:
    print(f"NOTEBOOK ({sys.argv[2]}):")
    print(notebook)
PY
}

driver_stop_reason() {
    grep -a "^\[drive\] stopped after" "$GAME_LOG" 2>/dev/null | tail -1 | sed 's/^[^:]*: \([^;]*\);.*/\1/'
}

# A driver left by an earlier run of this script (its pid file), never any other process.
stop_stale_driver() {
    local pid
    pid=$(cat "$DRIVE_PIDFILE" 2>/dev/null || true)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && grep -q "drive.py" "/proc/$pid/cmdline" 2>/dev/null; then
        echo "[$(date)] Stopping the policy driver left running (pid $pid)" >> "$LOG"
        DRIVE_PID="$pid"
        stop_driver
    fi
    rm -f "$DRIVE_PIDFILE"
}

# QUIT through the inbox, then SIGTERM, then SIGKILL; drive.py copies the game's last autosave out on QUIT and SIGTERM.
stop_driver() {
    driver_alive || return 0
    printf 'QUIT\n' >> "$CMDFILE"
    local waits=0
    while driver_alive && [ $waits -lt 60 ]; do sleep 1; waits=$((waits+1)); done
    if driver_alive; then
        kill -TERM "$DRIVE_PID" 2>/dev/null || true
        waits=0
        while driver_alive && [ $waits -lt 30 ]; do sleep 1; waits=$((waits+1)); done
    fi
    driver_alive && kill -KILL "$DRIVE_PID" 2>/dev/null || true
    wait "$DRIVE_PID" 2>/dev/null || true
    rm -f "$DRIVE_PIDFILE"
}

# ---------------- subagent subcommands ----------------
# Restore stub shared libraries wiped by VM recycles. The farm's vendored
# audio libs (fluidsynth, SDL_mixer) need libinstpatch, libopusfile, and
# libpipewire, which don't survive in /usr. Regenerate functional stubs
# from the vendored libs' undefined symbols (the game never calls these).
restore_stub_libs() {
    local bindir="$HOME/workspace/DiabloDoom/build/src"
    local vendored="$HOME/workspace/DiabloDoom/third_party/runtime-libs"
    local needed=0

    # Check if binary loads cleanly
    if ! ldd "$bindir/chocolate-doom" 2>/dev/null | grep -q "not found"; then
        # Also verify no symbol lookup errors on the vendored libs
        if "$bindir/chocolate-doom" --help 2>&1 | grep -q "symbol lookup error"; then
            needed=1
        fi
    else
        needed=1
    fi
    [ "$needed" -eq 0 ] && return 0

    # Generate libinstpatch stub (fluidsynth needs ipatch_* + pw_* symbols)
    if [ -f "$vendored/libfluidsynth.so.3" ]; then
        nm -D "$vendored/libfluidsynth.so.3" 2>/dev/null | grep " U " | \
            grep -E "ipatch|pw_" | awk '{print $2}' > /tmp/inst_syms.txt
        if [ -s /tmp/inst_syms.txt ]; then
            python3 -c "
import sys
with open('/tmp/inst_syms.txt') as f:
    syms = [l.strip() for l in f if l.strip()]
with open('/tmp/stub_inst.c', 'w') as out:
    for s in syms:
        out.write(f'void* {s}(void) {{ return 0; }}\n')
"
            gcc -shared -fPIC -o /usr/lib/x86_64-linux-gnu/libinstpatch-1.0.so.2 \
                /tmp/stub_inst.c 2>/dev/null || \
            sudo gcc -shared -fPIC -o /usr/lib/x86_64-linux-gnu/libinstpatch-1.0.so.2 \
                /tmp/stub_inst.c 2>/dev/null || true
        fi
    fi

    # Generate libopusfile stub (SDL_mixer needs op_* symbols)
    if [ -f "$vendored/libSDL2_mixer-2.0.so.0" ]; then
        nm -D "$vendored/libSDL2_mixer-2.0.so.0" 2>/dev/null | grep " U " | \
            grep "op_" | awk '{print $2}' > /tmp/opus_syms.txt
        if [ -s /tmp/opus_syms.txt ]; then
            python3 -c "
with open('/tmp/opus_syms.txt') as f:
    syms = [l.strip() for l in f if l.strip()]
with open('/tmp/stub_opus.c', 'w') as out:
    for s in syms:
        out.write(f'void* {s}(void) {{ return 0; }}\n')
"
            gcc -shared -fPIC -o /usr/lib/x86_64-linux-gnu/libopusfile.so.0 \
                /tmp/stub_opus.c 2>/dev/null || \
            sudo gcc -shared -fPIC -o /usr/lib/x86_64-linux-gnu/libopusfile.so.0 \
                /tmp/stub_opus.c 2>/dev/null || true
        fi
    fi

    # Empty libpipewire stub (fluidsynth links it, never used)
    echo '// empty' > /tmp/stub_pw.c
    gcc -shared -fPIC -o /usr/lib/x86_64-linux-gnu/libpipewire-0.3.so.0 \
        /tmp/stub_pw.c 2>/dev/null || \
    sudo gcc -shared -fPIC -o /usr/lib/x86_64-linux-gnu/libpipewire-0.3.so.0 \
        /tmp/stub_pw.c 2>/dev/null || true

    # Reinstall libmodplug from saved deb if missing
    if ! ldconfig -p 2>/dev/null | grep -q "libmodplug.so.1"; then
        sudo dpkg -i --force-all "$HOME/workspace/doom/modplug.deb" 2>/dev/null || true
    fi

    sudo ldconfig 2>/dev/null || true
}

# setup: ensure the game is running (launch only if needed), then
# LOAD 2 if the autosave (auto slot 3) exists, else SAVE 0 to initialize it.
# ensure_notebook_level: automate the "New level = cleared notebook"
# prompt rule without asking the agent to do it. Called from
# subagent_setup after any stale game is stopped (so the save on
# disk is final) and before launch_game. The agent reads the notebook
# only after setup returns, so a swap here is always in time.
# Level signal: the savegame the run will LOAD (header: description
# 24 bytes + version 16 bytes, then gameskill/gameepisode/gamemap at
# offsets 40/41/42 -- see src/doom/p_saveg.c), falling back to WARP
# ("episode map") when no save exists. Never blocks setup on failure:
# returns 1 with a warning and the prompt rule remains the backstop.
ensure_notebook_level() {
    local template="$REPO/agent/MEMORY_TEMPLATE.md"
    local notebook="${NOTEBOOK:-$HOME/workspace/MEMORY.md}"
    local save_file="" level="" current="" ep="" mp="" warp_ep="" warp_map=""
    local autosave_dir="$HOME/.local/share/chocolate-doom/savegames/$(basename "${DOOM_WAD:-$HOME/workspace/doom/freedoom1.wad}")"
    if [ -f "$autosave_dir/$AUTOSAVE_DSG" ]; then
        save_file="$autosave_dir/$AUTOSAVE_DSG"
    elif [ -f "$HOME/.local/share/chocolate-doom/$AUTOSAVE_DSG" ]; then
        save_file="$HOME/.local/share/chocolate-doom/$AUTOSAVE_DSG"
    fi
    if [ -n "$save_file" ] && [ "$(stat -c %s "$save_file" 2>/dev/null || echo 0)" -ge 43 ]; then
        ep="$(od -An -tu1 -j41 -N1 "$save_file" 2>/dev/null | tr -d ' ')"
        mp="$(od -An -tu1 -j42 -N1 "$save_file" 2>/dev/null | tr -d ' ')"
        if [ -n "$ep" ] && [ -n "$mp" ] && [ "$ep" -ge 1 ] 2>/dev/null && [ "$ep" -le 9 ] 2>/dev/null \
           && [ "$mp" -ge 1 ] 2>/dev/null && [ "$mp" -le 99 ] 2>/dev/null; then
            level="E${ep}M${mp}"
        fi
    fi
    if [ -z "$level" ]; then
        read -r warp_ep warp_map <<< "${WARP:-1 1}"
        if [ -n "$warp_ep" ] && [ -n "$warp_map" ] \
           && [ "$warp_ep" -ge 1 ] 2>/dev/null && [ "$warp_ep" -le 9 ] 2>/dev/null \
           && [ "$warp_map" -ge 1 ] 2>/dev/null && [ "$warp_map" -le 99 ] 2>/dev/null; then
            level="E${warp_ep}M${warp_map}"
        fi
    fi
    if [ -z "$level" ]; then
        stage_log "setup mark notebook WARNING could-not-determine-level untouched"
        return 1
    fi
    if [ ! -f "$notebook" ]; then
        if ! cp "$template" "$notebook"; then
            stage_log "setup mark notebook WARNING template-copy-failed untouched"
            return 1
        fi
        sed -i "s|^Level: .*|Level: $level|" "$notebook"
        stage_log "setup mark notebook created-for-$level"
        return 0
    fi
    current="$(grep -m1 '^Level:' "$notebook" | sed 's/^Level:[[:space:]]*//;s/[[:space:]]*$//')"
    if [ -z "$current" ]; then
        stage_log "setup mark notebook WARNING no-Level-line untouched"
        return 1
    fi
    if [ "$current" = "$level" ]; then
        stage_log "setup mark notebook already-$level untouched"
        return 0
    fi
    if ! cp "$template" "$notebook"; then
        stage_log "setup mark notebook WARNING template-copy-failed untouched"
        return 1
    fi
    sed -i "s|^Level: .*|Level: $level|" "$notebook"
    stage_log "setup mark notebook swapped $current->$level"
    return 0
}

subagent_setup() {
    local game_count launched save_status
    local t_setup_start=$(now_ms)
    stage_log "setup start"
    # Restore stub libs wiped by VM recycles before anything else.
    restore_stub_libs
    stage_log "setup mark libs-restored ms=$(( $(now_ms) - t_setup_start ))"
    # Singleton: only one setup/launch at a time. A second concurrent setup
    # would interleave pkill/rm/launch and create FIFO ghosts + duplicate
    # games. Non-blocking: fail fast so the caller can retry or stand down.
    exec 9>"$SETUP_LOCK"
    if ! flock -n 9; then
        echo '{"ok": false, "error": "another setup is already in progress"}'
        exit 1
    fi
    # Pull latest and rebuild if anything changed, so the fresh game
    # always runs the newest binary.
    pull_and_rebuild
    stage_log "setup mark pull-rebuild-done ms=$(( $(now_ms) - t_setup_start ))"
    game_count=$(pgrep -c -f "chocolate-doo[m]" 2>/dev/null || true); game_count=${game_count:-0}
    if [ "$game_count" -gt 0 ]; then
        # A game is already running (possibly stale: stuck pre-GS_LEVEL or
        # holding a deleted FIFO). Ask it to save + quit itself via the
        # SAVE and QUIT driver commands (stop_all_games falls back to
        # SIGKILL only if the game ignores QUIT). Poll until actually dead before
        # touching the FIFO.
        if ! stop_all_games; then
            echo '{"ok": false, "error": "could not kill existing game"}'
            exit 1
        fi
    fi
    # Automate the new-level notebook swap (no agent judgment needed):
    # the save on disk names the level this run will LOAD; if the
    # notebook names another level, replace it from the template.
    # Failure never blocks setup -- the prompt rule is the backstop.
    ensure_notebook_level || true
    launch_game
    launched=1
    stage_log "setup mark game-launched ms=$(( $(now_ms) - t_setup_start ))"
    # Don't touch the FIFO until the game is confirmed draining it.
    if ! wait_for_fifo 60; then
        stage_log "setup end ok=false error=fifo-never-live ms=$(( $(now_ms) - t_setup_start ))"
        echo '{"ok": false, "error": "game launched but FIFO never became live (stuck boot or ghost)"}'
        exit 1
    fi
    stage_log "setup mark fifo-live ms=$(( $(now_ms) - t_setup_start ))"
    save_status="fresh"
    if autosave_exists; then
        send_cmd "LOAD 2\n"
        sleep 5
        save_status="loaded"
    else
        send_cmd "SAVE 0\n"
        sleep 5
        save_status="initialized"
    fi
    cycle_start_ms=$(now_ms)
    LAUNCHED="$launched" KILLED="$game_count" SAVE_STATUS="$save_status" CYCLE_START_MS="$cycle_start_ms" python3 - <<'PYEOF'
import json, os
print(json.dumps({
    "ok": True,
    "launched": os.environ.get("LAUNCHED") == "1",
    "killed": int(os.environ.get("KILLED", 0) or 0),
    "save": os.environ.get("SAVE_STATUS", ""),
    "s": int(os.environ.get("CYCLE_START_MS", 0) or 0),
    "notes": "setup complete"
}))
PYEOF
    stage_log "setup end ok=true save=$save_status ms=$(( $(now_ms) - t_setup_start ))"
}

# The run's time limit (--start-ms / --limit-s, at most 1200 s): true once past it.
time_up() {
    [ -n "${START_MS:-}" ] || return 1
    local eff_limit_s=${LIMIT_S:-1200}
    if [ "$eff_limit_s" -gt 1200 ]; then eff_limit_s=1200; fi
    [ $(( $(now_ms) - START_MS )) -gt $(( eff_limit_s * 1000 )) ]
}

# --drive_loop (2026-12-02; act before): the VLM's turn ends here. Starts the
# policy driver in the background when none is running (on a VM after pull +
# rebuild), hands it the VLM's commands from --file followed by RESUME -- the
# answer to the consult request monitor_consult handed out, which it has been
# frozen on, headed ANSWER <id> (2026-12-09) -- and returns once it is answered
# -> JSON {ok, launched, answered}; {ok: false} with nothing sent when that
# request is already answered (a retry) or none was handed out. Past the run's time
# limit it sends SAVE + QUIT instead -> {quit: true}.
subagent_drive_loop() {
    local t0=$(now_ms) prev="" launched=false
    stage_log "drive_loop start"
    exec 9>"$SETUP_LOCK"
    if ! flock -n 9; then
        echo '{"ok": false, "error": "another drive_loop is running"}'
        exit 1
    fi
    find_driver
    if time_up; then
        stage_log "drive_loop mark time-limit reached: SAVE + QUIT"
        stop_driver
        echo '{"ok": true, "quit": true, "reason": "time limit reached"}'
        return
    fi
    if ! driver_alive; then
        if [ "$ON_MUSE_VM" = true ]; then
            restore_stub_libs
            pull_and_rebuild
        fi
        fresh_policy_save "${START_MS:-}"   # the VLM's run: its start time (-s)
        launch_driver detached
        launched=true
        stage_log "drive_loop mark driver-launched pid=$DRIVE_PID ms=$(( $(now_ms) - t0 ))"
    fi
    if [ -n "$ACT_FILE" ]; then
        if [ ! -f "$ACT_FILE" ]; then
            echo '{"ok": false, "error": "no command file"}'
            exit 1
        fi
        # prev=$(pending_request)   (whatever request was open, until 2026-12-09)
        # The request monitor_consult handed out (2026-12-09), tagged ANSWER <id>: a
        # retried or late answer never lands on a request the VLM hasn't seen.
        prev=$(cat "$CONSULT_DIR/handed" 2>/dev/null || true)
        if [ -z "$prev" ] || [ -f "$CONSULT_DIR/request-$prev.answered" ] || [ ! -f "$CONSULT_DIR/request-$prev.json" ]; then
            stage_log "drive_loop end not-sent: no handed-out request open (handed ${prev:-none})"
            echo "{\"ok\": false, \"launched\": $launched, \"error\": \"commands not sent: the request you were handed is already answered (or none was); run --monitor_consult for the open one\"}"
            return
        fi
        stage_log "drive_loop mark cmds: $(tr '\n' ' ' < "$ACT_FILE") (answering $prev)"
        # { cat "$ACT_FILE"; [ -z "$(tail -c 1 "$ACT_FILE" | tr -d '\n')" ] || echo; echo "RESUME"; } >> "$CMDFILE"   (untagged, until 2026-12-09)
        { echo "ANSWER $prev"; cat "$ACT_FILE"; [ -z "$(tail -c 1 "$ACT_FILE" | tr -d '\n')" ] || echo; echo "RESUME"; } >> "$CMDFILE"
        # The answer lands before this returns, so a monitor_consult right after
        # never hands back the request just answered.
        while [ -n "$prev" ] && [ ! -f "$CONSULT_DIR/request-$prev.answered" ] && driver_alive; do
            sleep 0.5
        done
        rm -f "$CONSULT_DIR/handed"
    fi
    stage_log "drive_loop end ms=$(( $(now_ms) - t0 ))"
    echo "{\"ok\": true, \"launched\": $launched, \"answered\": ${prev:-null}}"
}

# --monitor_consult (2026-12-02): waits for the driver's next consult request
# (the oldest unanswered one, at once if one is waiting) and prints it -> a HELP
# message (consult_message: why, the files' paths), then JSON
# {id, why, frozen, mapshot, map_view, state, recent}. Also returns when the
# driver stops or none runs ({driver_stopped: true, why}; the next drive_loop
# relaunches it from its last save), past the run's time limit
# (SAVE + QUIT, {quit: true}), or after DRIVE_LOOP_WAIT seconds when set
# ({why: "no consult yet"}). The VLM may think as long as it likes after: the
# driver stays frozen until drive_loop answers.
subagent_monitor_consult() {
    local t0=$(now_ms) req="" waited=0
    stage_log "monitor_consult start"
    find_driver
    while true; do
        if ! driver_alive; then       # a request it left is stale (the next driver marks it so)
            local why
            why=$(driver_stop_reason)
            stage_log "monitor_consult end driver-stopped why=$why ms=$(( $(now_ms) - t0 ))"
            WHY="$why" python3 -c 'import json, os; print(json.dumps({"ok": True, "driver_stopped": True, "why": os.environ["WHY"] or "no driver running (run --drive_loop)"}))'
            return
        fi
        req=$(pending_request)
        [ -n "$req" ] && break
        if time_up; then
            stage_log "monitor_consult mark time-limit reached: SAVE + QUIT"
            stop_driver
            echo '{"ok": true, "quit": true, "reason": "time limit reached"}'
            return
        fi
        if [ "$DRIVE_LOOP_WAIT" -gt 0 ] && [ "$waited" -ge "$DRIVE_LOOP_WAIT" ]; then
            stage_log "monitor_consult end no-request waited=${waited}s"
            echo '{"ok": true, "why": "no consult yet"}'
            return
        fi
        sleep 1
        waited=$((waited + 1))
    done
    stage_log "monitor_consult end request=$req ms=$(( $(now_ms) - t0 ))"
    echo "$req" > "$CONSULT_DIR/handed"     # the one drive_loop may answer (2026-12-09)
    consult_message "$req"
    cat "$CONSULT_DIR/request-$req.json"
    echo
}

if [ "$SUBAGENT" = true ]; then
    case "$SUBCMD" in
        setup) subagent_setup ;;
        drive_loop) subagent_drive_loop ;;
        monitor_consult) subagent_monitor_consult ;;
        *)
            echo "usage: $0 --drive_loop [--file path] | --monitor_consult | --subagent setup" >&2
            exit 1
            ;;
    esac
    exit 0
fi

# ---------------- policy driver run (DRIVER=policy, 2026-12-02) ----------------
# Full-loop mode with the policy driver (functions above the subagent commands).
if [ "$SUBAGENT" != true ] && [ "$DRIVER" = policy ]; then
    exec 9>"$SETUP_LOCK"
    if ! flock -n 9; then
        echo "Another doom_loop.sh run holds $SETUP_LOCK" >&2
        exit 1
    fi
    stop_stale_driver
    trap 'echo "[$(date)] Interrupted: stopping the policy driver" >> "$LOG"; stop_driver; exit 130' INT TERM
    echo "[$(date)] Policy driver run: ${FARM_SECONDS}s (0: until stopped), saves in $POLICY_SAVEDIR, log $GAME_LOG" >> "$LOG"
    echo "Policy driver running; log: $GAME_LOG (Ctrl-C stops it with a save)"
    fresh_policy_save "loop-$$-$(date +%s)"
    launch_driver
    told=""
    while [ "$FARM_SECONDS" -le 0 ] || [ "$(date +%s)" -lt "$END_TIME" ]; do
        sleep 5
        req=$(pending_request)
        if [ -n "$req" ] && [ "$req" != "$told" ]; then
            consult_message "$req"
            told="$req"
        fi
        if ! driver_alive; then
            rc=0
            wait "$DRIVE_PID" 2>/dev/null || rc=$?
            # Relaunch only after a game error (drive.py's exit code 5: the game
            # crashed or stopped answering); any other stop ends the run.
            if [ "$rc" != 5 ]; then
                case "$rc" in
                    3) echo "[$(date)] The policy reached the level's exit; ending the run" >> "$LOG" ;;
                    4) echo "[$(date)] The game was quit; ending the run" >> "$LOG" ;;
                    *) echo "[$(date)] The policy driver stopped (exit code $rc, $(driver_stop_reason)); ending the run" >> "$LOG" ;;
                esac
                break
            fi
            echo "[$(date)] The game failed (driver exit code 5); relaunching" >> "$LOG"
            sleep 2
            launch_driver
        fi
    done
    stop_driver
    trap - INT TERM
    echo "[$(date)] Policy driver run complete" >> "$LOG"
    exit 0
fi

# Full-loop mode owns the game for its run: take the setup lock (blocking)
# so a concurrent --subagent setup fails fast instead of racing our launch.
exec 9>"$SETUP_LOCK"
flock 9

while [ $(date +%s) -lt $END_TIME ]; do
    ITER=$((ITER + 1))
    echo "[$(date)] --- Iteration $ITER ---" >> "$LOG"
    ITER_START_MS=$(now_ms)
    stage_log "loop iteration=$ITER start"

    # Check game alive.
    if ! pgrep -f "chocolate-doo[m]" > /dev/null; then
        echo "Game died, restarting..." >> "$LOG"
        launch_game
        continue
    fi

    # Check for BFG (goal reached).
    if grep -ai "bfg" "$GAME_LOG" 2>/dev/null | grep -ai "pickup\|got\|acquired" | grep -q .; then
        echo "BFG FOUND! Ending loop." >> "$LOG"
        break
    fi

    # Capture replay video for vision.
    stage_log "loop iteration=$ITER observe start"
    REPLAY=$(capture_replay)
    stage_log "loop iteration=$ITER observe end ms=$(( $(now_ms) - ITER_START_MS ))"
    if [ -z "$REPLAY" ]; then
        echo "Replay capture failed, skipping iteration" >> "$LOG"
        sleep 5
        continue
    fi

    # Get recent log context (last 50 lines).
    LOGCTX=$(tail -50 "$GAME_LOG" 2>/dev/null)

    # Vision LLM decides action.
    stage_log "loop iteration=$ITER vision start"
    if [ -n "$VISION_CMD" ]; then
        # VISION_CMD takes: replay_path prompt_path log_context
        # Outputs: driver command(s) to send (e.g. "WAYPOINT x y\n")
        ACTION=$($VISION_CMD "$REPLAY" "$PROMPT" "$LOGCTX" 2>> "$LOG")
        stage_log "loop iteration=$ITER vision end"
        stage_log "loop iteration=$ITER act start"
        if [ -n "$ACTION" ]; then
            echo "[$(date)] Vision action: $(echo "$ACTION" | tr '\n' ' ')" >> "$LOG"
            send_cmd "$ACTION"
        else
            # echo "[$(date)] Vision returned empty, defaulting to WALK" >> "$LOG"
            # send_cmd "WALK\n"   (WALK removed 2026-12-03)
            echo "[$(date)] Vision returned empty, nothing sent" >> "$LOG"
        fi
        stage_log "loop iteration=$ITER act end total_ms=$(( $(now_ms) - ITER_START_MS ))"
    else
        # No vision command configured: save replay + context for
        # external vision agent (e.g. cron worker subagent reads PROMPT.md).
        # Default to a safe exploratory action.
        echo "[$(date)] No VISION_CMD; replay $REPLAY awaiting external vision" >> "$LOG"
        # Write state file for external agent pickup.
        cat > /tmp/doom_ralph_state.json <<EOF
{
    "iteration": $ITER,
    "replay": "$REPLAY",
    "prompt": "$PROMPT",
    "log_tail": $(echo "$LOGCTX" | python3 -c "import sys,json; print(json.dumps(sys.stdin.read()))"),
    "timestamp": "$(date -Iseconds)"
}
EOF
        # Default action while waiting: cautious explore.
        # send_cmd "WALK\n"   (WALK removed 2026-12-03: nothing is sent)
        sleep 3
    fi

    # Brief pause between iterations (vision needs time to process).
    sleep 5
done

KILLS=$(grep -ac "exec-attack-kill" "$GAME_LOG" 2>/dev/null || true)
echo "[$(date)] Ralph loop complete: $ITER iterations, $KILLS kills" >> "$LOG"

# Rotate screenshots: keep newest 500.
ls -t "$SCREEN_DIR"/doom_ralph_*.png 2>/dev/null | tail -n +501 | xargs -r rm -f
ls -t "$SCREEN_DIR"/doom_ralph_*.mp4 2>/dev/null | tail -n +101 | xargs -r rm -f
