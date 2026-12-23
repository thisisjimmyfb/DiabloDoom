"""One DiabloDoom process running under -rlenv.

Protocol (see src/diablo/d_rlenv.h): commands go in on a FIFO, one per
line; JSON events come out on another FIFO, one per line; the frame
lives in a POSIX shared-memory segment. Every command is answered by
exactly one "decision" event (other events, e.g. "exit" or "version",
may come before it). The engine blocks at each decision until the next
command, so the process uses no CPU while Python thinks.
"""

from __future__ import annotations

import json
import mmap
import os
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[3]
DEFAULT_GAME = Path(os.environ.get("DIABLODOOM_GAME") or REPO / "build" / "src" / "chocolate-doom")   # the env var: another build (2026-12-03)
DEFAULT_IWAD = REPO / "wad" / "FreedoomPhase1" / "FREEDOOM1.WAD"

SHM_MAGIC = 0x42464444  # 'DDFB'
SHM_HDR = 64
SHM_PREFIX = "/diablodoom_rl_"
WORKDIR_PREFIX = "diablodoom_rl_"


class EngineError(RuntimeError):
    pass


@dataclass
class EngineConfig:
    game: str = str(DEFAULT_GAME)
    iwad: str = str(DEFAULT_IWAD)
    warp: str = "1"                 # "1" for MAP01, "1 1" for E1M1
    skill: int = 3
    extra_args: list[str] = field(default_factory=list)   # e.g. ["-rlnocombat"]
    # Directory whose files are copied into the instance's -savedir at
    # start (prepared save slots: doomsav3.dsg ... and autosaves).
    savedir_template: str | None = None
    # A save directory the game uses in place (2026-12-23, drive.py --savedir: the
    # farm's per-IWAD folder): no per-instance copy, saves land there directly.
    # Training leaves it unset so its instances never share save files.
    savedir: str | None = None
    # Parent for per-instance working directories (fast local disk; on
    # WSL2 keep this on the Linux filesystem).
    work_root: str | None = None
    step_timeout: float = 30.0      # seconds to wait for a decision
    start_timeout: float = 60.0
    # Continuous replay capture: when set, the instance saves a 15 s
    # (game time, 35 fps) segment MP4 into this directory every 525
    # tics, named diablodoom_YYYYMMDD_HHMMSS_mmm.mp4. Segments run
    # across episode resets; the partial last one is flushed on close.
    capture_dir: str | None = None
    close_timeout: float = 60.0     # QUIT waits for capture encodes
    # drive: launch with -rldrive instead of -rlenv -- a normal, real-time
    # game that publishes decisions without blocking (eval.py --iwad). headless:
    # no window and no sound (SDL dummy drivers, -nosound); training
    # instances always are, a played game and eval.py's games usually
    # aren't. An -rlenv game in a window still has no sound.
    drive: bool = False
    headless: bool = True
    sound: bool = False             # keep the game's sound, so replays get audio (drive.py's, 2026-12-06)
    # Where the game's stdout goes (2026-12-21, the user's): its own file,
    # not the driver log. drive.py sets /tmp/doom_game.log and includes it
    # in every consult; training instances keep the temp workdir log.
    game_log: str | None = None


class Engine:
    """Spawn and talk to one -rlenv (or -rldrive) game process."""

    def __init__(self, cfg: EngineConfig, tag: str = "0"):
        self.cfg = cfg
        self.tag = f"{os.getpid()}_{tag}"
        self.proc: subprocess.Popen | None = None
        self.workdir: Path | None = None
        self._sfd = -1
        self._cfd = -1
        self._buf = b""
        self._shm: mmap.mmap | None = None
        self.shm_name = f"{SHM_PREFIX}{self.tag}"
        self.last_decision: dict | None = None

    # -- lifecycle -------------------------------------------------
    def start(self) -> dict:
        """Launch the game and return its first decision."""
        self.close()
        root = self.cfg.work_root or tempfile.gettempdir()
        self.workdir = Path(tempfile.mkdtemp(prefix=f"{WORKDIR_PREFIX}{self.tag}_", dir=root))
        # savedir = self.workdir / "save"   (before EngineConfig.savedir, 2026-12-23)
        # savedir.mkdir()
        savedir = self.savedir
        savedir.mkdir(parents=True, exist_ok=True)
        if self.cfg.savedir_template and not self.cfg.savedir:
            for f in Path(self.cfg.savedir_template).iterdir():
                if f.is_file():
                    shutil.copy2(f, savedir / f.name)
        cmd_path, state_path = self.workdir / "cmd", self.workdir / "state"
        os.mkfifo(cmd_path)
        os.mkfifo(state_path)

        args = [self.cfg.game, "-iwad", self.cfg.iwad, "-skill", str(self.cfg.skill),
                "-warp", *self.cfg.warp.split(), "-savedir", str(savedir),
                "-rldrive" if self.cfg.drive else "-rlenv",
                "-cmdpipe", str(cmd_path), "-statepipe", str(state_path),
                "-shm", self.shm_name, *self.cfg.extra_args]
        # if self.cfg.headless or not self.cfg.drive:   (before sound, 2026-12-06)
        if not self.cfg.sound and (self.cfg.headless or not self.cfg.drive):
            # -rlenv runs as fast as it can: no sound even in a window.
            args.append("-nosound")
        if self.cfg.capture_dir:
            cap = Path(self.cfg.capture_dir).resolve()
            cap.mkdir(parents=True, exist_ok=True)
            args += ["--continuous-capture", "-capturedir", str(cap)]
        env = dict(os.environ)
        if self.cfg.headless:
            env.update(SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy")
        elif not self.cfg.drive and not self.cfg.sound:
            env.update(SDL_AUDIODRIVER="dummy")
        self.log_path = Path(self.cfg.game_log) if self.cfg.game_log else self.workdir / "log.txt"
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(args, cwd=self.workdir, env=env, stdout=self._log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        # Non-blocking read end: lets the engine's blocking open of the
        # write end complete. O_RDWR on the command FIFO never blocks.
        self._sfd = os.open(state_path, os.O_RDONLY | os.O_NONBLOCK)
        self._cfd = os.open(cmd_path, os.O_RDWR)
        self._buf = b""
        d, _ = self._read_until_decision(self.cfg.start_timeout)
        self._map_shm()
        return d

    @property
    def savedir(self) -> Path:
        """The instance's -savedir (savegames doomsav<slot>.dsg)."""
        # return self.workdir / "save"   (before EngineConfig.savedir, 2026-12-23)
        return Path(self.cfg.savedir) if self.cfg.savedir else self.workdir / "save"

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.write(self._cfd, b"QUIT\n")
                self.proc.wait(timeout=self.cfg.close_timeout if self.cfg.capture_dir else 3)
            except (OSError, subprocess.TimeoutExpired):
                self._kill()
        self.proc = None
        for fd in (self._sfd, self._cfd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._sfd = self._cfd = -1
        if self._shm is not None:
            self._shm.close()
            self._shm = None
        try:
            os.unlink(f"/dev/shm{self.shm_name}")
        except FileNotFoundError:
            pass
        if getattr(self, "_log", None):
            self._log.close()
            self._log = None
        if self.workdir is not None:
            shutil.rmtree(self.workdir, ignore_errors=True)
            self.workdir = None

    def detach(self) -> None:
        """Let go of the game but leave it running (eval.py --iwad at the end of a
        drive: the window stays open for a human). Closes this side's pipes
        and shared memory and removes the working directory -- so
        cleanup_stale never mistakes it for a crashed run's game."""
        self.proc = None
        self.close()

    def _kill(self) -> None:
        if self.proc is None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    # -- protocol --------------------------------------------------
    def command(self, line: str) -> tuple[dict, list[dict]]:
        """Send one command; return (decision, events before it)."""
        if self.proc is None or self.proc.poll() is not None:
            raise EngineError(f"engine not running (rc={self.proc and self.proc.returncode})")
        os.write(self._cfd, (line.strip() + "\n").encode())
        return self._read_until_decision(self.cfg.step_timeout)

    def send(self, line: str) -> None:
        """Send one command without waiting for its decision (-rldrive)."""
        os.write(self._cfd, (line.strip() + "\n").encode())

    def wait_decision(self, timeout: float | None = None) -> tuple[dict, list[dict]]:
        """The next decision, and the events before it."""
        return self._read_until_decision(self.cfg.step_timeout if timeout is None else timeout)

    def poll(self) -> list[dict]:
        """Every complete state line already waiting, without blocking.
        Under -rldrive a decision can arrive unprompted (the game changed
        kind while idle: combat, death, level end)."""
        try:
            while True:
                chunk = os.read(self._sfd, 1 << 16)
                if not chunk:
                    break
                self._buf += chunk
        except BlockingIOError:
            pass
        out = []
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            if line.strip():
                ev = json.loads(line)
                if ev.get("event") == "decision":
                    self.last_decision = ev
                out.append(ev)
        return out

    def _read_until_decision(self, timeout: float) -> tuple[dict, list[dict]]:
        others: list[dict] = []
        deadline = time.monotonic() + timeout
        while True:
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                if not line.strip():
                    continue
                ev = json.loads(line)
                if ev.get("event") == "decision":
                    self.last_decision = ev
                    return ev, others
                others.append(ev)
            left = deadline - time.monotonic()
            if self.proc.poll() is not None:
                raise EngineError(f"engine exited (rc={self.proc.returncode}); log: {self.log_tail()}")
            if left <= 0:
                raise EngineError(f"no decision within {timeout}s; log: {self.log_tail()}")
            r, _, _ = select.select([self._sfd], [], [], min(left, 1.0))
            if r:
                try:
                    chunk = os.read(self._sfd, 1 << 16)
                except BlockingIOError:
                    continue
                self._buf += chunk

    def log_tail(self, n: int = 15) -> str:
        try:
            lines = (self.workdir / "log.txt").read_text(errors="replace").splitlines()
            return "\n".join(lines[-n:])
        except Exception:
            return "<no log>"

    # -- frame -----------------------------------------------------
    def _map_shm(self) -> None:
        fd = os.open(f"/dev/shm{self.shm_name}", os.O_RDONLY)
        try:
            self._shm = mmap.mmap(fd, 0, prot=mmap.PROT_READ)
        finally:
            os.close(fd)
        magic, ver, w, h = struct.unpack_from("<4I", self._shm, 0)
        if magic != SHM_MAGIC or ver not in (1, 2, 3, 4):
            raise EngineError(f"bad shm header {magic:#x} v{ver}")
        self.width, self.height = w, h
        # Version 2 (2026-11-22): a depth buffer after the palette, at the
        # offset in header word 24; version 1 has none.
        self.depth_ofs = struct.unpack_from("<I", self._shm, 24)[0] if ver >= 2 else 0
        # Version 3 (2026-12-03): the automap drawn offscreen every frame, at the
        # offset in header word 28, word 32 its map units a pixel; earlier ones have none.
        self.map_ofs, self.map_upp = struct.unpack_from("<2I", self._shm, 28) if ver >= 3 else (0, 0)
        # Version 4 (2026-12-14): the map at its own size (the policy's, 128 x 80), words
        # 36 and 40; before, the screen's.
        self.map_w, self.map_h = struct.unpack_from("<2I", self._shm, 36) if ver >= 4 else (w, h)

    def frame(self) -> tuple[np.ndarray, np.ndarray, int]:
        """(indices HxW uint8, palette 256x3 uint8, gametic). Safe to call
        at a decision: the engine is blocked, so the frame is stable."""
        m = self._shm
        seq, tic = struct.unpack_from("<2I", m, 16)
        if seq & 1:
            raise EngineError("frame read while the engine was writing it")
        w, h = self.width, self.height
        pix = np.frombuffer(m, dtype=np.uint8, count=w * h, offset=SHM_HDR).reshape(h, w).copy()
        pal = np.frombuffer(m, dtype=np.uint8, count=768, offset=SHM_HDR + w * h).reshape(256, 3).copy()
        return pix, pal, tic

    def depth(self) -> np.ndarray | None:
        """The frame's depth, HxW uint16 map units along the view direction
        (65535: nothing drawn, the sky; 0: outside the 3D view and the
        player's weapon), or None from an engine without it (shm v1)."""
        if not self.depth_ofs:
            return None
        w, h = self.width, self.height
        return np.frombuffer(self._shm, dtype=np.uint16, count=w * h, offset=self.depth_ofs).reshape(h, w).copy()

    def automap(self) -> np.ndarray | None:
        """The frame's automap, HxW palette indices (the frame's palette):
        the seen walls and the waypoint (the player's arrow until 2026-12-09), egocentric (turned so the facing points up), map_upp map
        units a pixel, drawn whether or not Tab's map is
        open; None from an engine without it (shm before v3)."""
        if not self.map_ofs:
            return None
        # w, h = self.width, self.height   (the screen's size, before shm v4)
        w, h = self.map_w, self.map_h
        return np.frombuffer(self._shm, dtype=np.uint8, count=w * h, offset=self.map_ofs).reshape(h, w).copy()

    def frame_rgb(self) -> np.ndarray:
        pix, pal, _ = self.frame()
        return pal[pix]


def cleanup_stale() -> None:
    """Remove leftovers of crashed runs: orphaned shm segments and work
    directories whose owner process is gone, and their game processes
    (SPEC.md §7.4)."""
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    for f in Path("/dev/shm").glob(SHM_PREFIX.lstrip("/") + "*"):
        pid = int(f.name[len(SHM_PREFIX) - 1:].split("_")[0])
        if not alive(pid):
            f.unlink(missing_ok=True)
    for d in Path(tempfile.gettempdir()).glob(WORKDIR_PREFIX + "*"):
        pid = int(d.name[len(WORKDIR_PREFIX):].split("_")[0])
        if not alive(pid):
            # Kill any game still running in it, then remove it.
            # "--": the pattern starts with "-", which pkill would read as options.
            subprocess.run(["pkill", "-9", "-f", "--", f"-cmdpipe {d}/cmd"], check=False)
            shutil.rmtree(d, ignore_errors=True)
