"""Tests for drive.py (2026-12-02): acting, the inbox, and the farm's driver
on a real game (headless)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
import torch

from drive import AUTO_SLOT, SAVE_SLOT, Consult, DriveResult, Inbox, Struggle, _past_intermission, act, pick_actions, run_summary, save_slot, waypoint_to, write_png
from env.engine import DEFAULT_IWAD, Engine, EngineConfig
from model import DEFAULT_OBS_FRAMES, DEFAULT_OBS_GRAY, DEFAULT_OBS_OFFSETS, DEFAULT_OBS_SIZE, N_PRIV, Policy

HERE = Path(__file__).resolve().parents[1]


@pytest.fixture
def checkpoint(tmp_path) -> Path:
    path = tmp_path / "doom-runner.pt"
    torch.save({"policy": Policy().state_dict(), "iteration": 0, "obs_size": list(DEFAULT_OBS_SIZE), "obs_depth": True, "obs_frames": DEFAULT_OBS_FRAMES,
               "obs_offsets": list(DEFAULT_OBS_OFFSETS), "obs_gray": list(DEFAULT_OBS_GRAY)}, path)
    return path


def test_act_batch():
    """act: keys, their log-prob and an action for each observation of a
    batch; at temperature 0 the same keys every time."""
    policy = Policy().eval()
    w, h = policy.obs_size
    obs = np.random.default_rng(0).integers(0, 256, (3, policy.obs_channels, h, w), dtype=np.uint8)
    priv = np.zeros((3, N_PRIV), dtype=np.float32)
    a, lp, _ = act(policy, obs, priv, policy.initial_state(len(obs)), torch.device("cpu"), 0)
    assert lp.shape == (3,) and a.shape == (3,) and int(a.max()) < 2 ** policy.policy_head.out_features
    again, _, _ = act(policy, obs, priv, policy.initial_state(len(obs)), torch.device("cpu"), 0)
    assert torch.equal(a, again)
    assert torch.equal(pick_actions(torch.tensor([[1.0, -1.0]]), 0), torch.tensor([[1.0, 0.0]]))


def test_inbox(tmp_path):
    """Lines appended to the inbox are taken once, in order; a FIFO left by a
    plain game is replaced by a plain file."""
    path = tmp_path / "cmd.txt"
    os.mkfifo(path)
    box = Inbox(path)
    assert not path.exists() and box.take() == []
    with open(path, "a") as f:
        f.write("SAVE 0\n\nREPLAY\n")
    assert box.take() == ["SAVE 0", "REPLAY"]
    assert box.take() == []
    with open(path, "a") as f:
        f.write("QUIT\n")
    assert box.take() == ["QUIT"]


def test_note_look_gear(tmp_path):
    """An INVENTORY opened (2026-12-08): the game's [GEAR] lines written after
    log_from go into the next request (gear); closing it is no look; an
    INSPECT keeps only its [INSPECT] lines."""
    from types import SimpleNamespace
    work = tmp_path / "work"
    work.mkdir()
    log = work / "log.txt"
    log.write_text("[GEAR] WEAPON: old\n")
    engine = SimpleNamespace(workdir=work, log_path=log)
    c = Consult(tmp_path / "consult")
    start = log.stat().st_size
    with open(log, "a") as fh:
        fh.write("[GEAR] WEAPON affixes: needs 6 STR\nnoise\n[GEAR] TOTALS STR 16\n[INSPECT] x\n")
    c.note_look(engine, "INVENTORY", start, {"inventory": True})
    assert c.looks["inventory"] is True
    assert c.looks["gear"] == ["[GEAR] WEAPON affixes: needs 6 STR", "[GEAR] TOTALS STR 16"]
    c.looks = {}
    c.note_look(engine, "INVENTORY", start, {"inventory": False})
    assert c.looks == {}, "closing it is no look"
    c.note_look(engine, "INSPECT WEAPON", start)
    assert c.looks == {"inspect": ["[INSPECT] x"]}


def test_waypoint_to():
    """The VLM's single WAYPOINT x y is routed (WAYPOINT TO); other waypoint commands pass through."""
    assert waypoint_to("WAYPOINT 100 -250") == "WAYPOINT TO 100 -250"
    for line in ("WAYPOINT", "WAYPOINTS 1 2 3 4", "WAYPOINT FRONTIER", "WAYPOINT TO 1 2", "SAVE 3"):
        assert waypoint_to(line) == line


class _Between:
    """A fake engine between levels: a press and release of fire advances one
    screen, like the game's intermission; the last screen leads to `after`."""

    def __init__(self, screens: int, after: str):
        self.screens, self.after, self.sent, self.down = screens, after, [], False

    def command(self, line: str):
        self.sent.append(line)
        fire = "CTRL" in line
        if fire and not self.down:
            self.screens -= 1
        self.down = fire
        return {"mode": "INTERMISSION" if self.screens > 0 else self.after}, []

    def poll(self):
        return []


def test_past_intermission():
    """After the exit, fire (pressed and released) skips the intermission's
    screens until the next level -- whose start autosaves; the episode's end
    (FINALE) stops at once."""
    eng = _Between(3, "EXPLORE")
    d = _past_intermission(eng, {"mode": "EXPLORE"}, log=lambda s: None)    # the exit's own decision may still read EXPLORE
    assert d["mode"] == "EXPLORE" and eng.screens == 0
    assert sum("CTRL" in line for line in eng.sent) == 3 and len(eng.sent) <= 6
    eng = _Between(0, "FINALE")
    assert _past_intermission(eng, {"mode": "FINALE"}, log=lambda s: None)["mode"] == "FINALE" and eng.sent == []


def test_save_slot(tmp_path):
    """The slot to load: the newer of SAVE_SLOT and the autosave (AUTO_SLOT), else None."""
    assert save_slot(tmp_path) is None
    auto, mine = tmp_path / f"doomsav{AUTO_SLOT}.dsg", tmp_path / f"doomsav{SAVE_SLOT}.dsg"
    auto.write_bytes(b"a")
    assert save_slot(tmp_path) == AUTO_SLOT
    mine.write_bytes(b"m")
    os.utime(auto, (100, 100))
    os.utime(mine, (200, 200))
    assert save_slot(tmp_path) == SAVE_SLOT
    os.utime(auto, (300, 300))
    assert save_slot(tmp_path) == AUTO_SLOT


def test_engine_savedir(tmp_path):
    """EngineConfig.savedir (2026-12-23, drive.py --savedir) is the game's -savedir in place;
    unset, each instance gets its own folder under its workdir (training's instances never share)."""
    own = tmp_path / "doom.wad"
    assert Engine(EngineConfig(savedir=str(own)), tag="t1").savedir == own
    a, b = Engine(EngineConfig(), tag="t2"), Engine(EngineConfig(), tag="t3")
    a.workdir, b.workdir = tmp_path / "w2", tmp_path / "w3"
    assert a.savedir != b.savedir and a.savedir.is_relative_to(a.workdir)


def test_png(tmp_path):
    """write_png: a valid PNG of the image, each pixel scale x scale."""
    rgb = np.zeros((2, 3, 3), dtype=np.uint8)
    rgb[0, 0] = (255, 0, 0)
    write_png(tmp_path / "a.png", rgb, 2)
    data = (tmp_path / "a.png").read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and data[16:24] == (6).to_bytes(4, "big") + (4).to_bytes(4, "big")


def test_consult_folder(tmp_path):
    """Consult: requests an earlier driver left are marked answered (stale)
    and numbering goes on after them; the timer and the struggle meter
    trigger, never by default, none while a request is pending; answering
    marks the request."""
    (tmp_path / "request-4.json").write_text("{}")
    c = Consult(tmp_path)
    assert (tmp_path / "request-4.answered").exists() and c.n == 5
    res = DriveResult(tics=10 ** 6)
    assert c.due({}, [], res) is None, "never by default"
    c = Consult(tmp_path, every=10)
    assert c.due({}, [], DriveResult(tics=349)) is None and c.due({}, [], DriveResult(tics=350)) == "timer"
    c.pending = 5
    assert c.due({}, [], res) is None, "one pending at a time"
    assert c.answer() == 5 and (tmp_path / "request-5.answered").exists() and c.pending is None
    c = Consult(tmp_path, stuck=2)
    assert c.due({"rooms": 1}, [], DriveResult(tics=69)) is None and c.due({"rooms": 1}, [], DriveResult(tics=70)) == "stuck"


def test_consult_loot(tmp_path):
    """--consult-loot: a pickup of that tier or better asks; a lower tier, a
    practice item or another pickup kind doesn't; one picked up while a
    request is pending asks once it is answered."""
    pick = lambda tier, **kw: {"event": "pickup", "kind": "loot", "tier": tier, **kw}
    res = DriveResult(tics=100)
    c = Consult(tmp_path, loot=2)
    assert c.due({}, [pick(1), pick(3, practice=True), {"event": "pickup", "kind": "health"}], res) is None
    assert c.due({}, [pick(2)], res) == "loot"
    c = Consult(tmp_path, loot=2)
    c.pending = 1
    assert c.due({}, [pick(4)], res) is None, "one pending at a time"
    c.answer()
    assert c.due({}, [], res) == "loot" and c.picked == [4], "asks once answered"
    assert Consult(tmp_path).due({}, [pick(4)], res) is None, "never by default"


def test_consult_full(tmp_path):
    """--consult-full: the state's backpack_full turning on asks (also once
    answered, when it turned on while a request was pending); no more while
    the backpack is as full as at that request, again once it held fewer."""
    res = DriveResult(tics=100)
    full = lambda on, n=40: {"backpack_full": on, "bp_count": n}
    assert Consult(tmp_path).due(full(True), [], res) is None, "never by default"
    c = Consult(tmp_path, full=True)
    assert c.due(full(False), [], res) is None
    c.pending = 1
    assert c.due(full(True), [], res) is None, "one pending at a time"
    c.answer()
    assert c.due(full(True), [], res) == "full", "asks once answered"
    c.full_due, c.full_count = False, 40          # as ask() leaves it
    assert c.due(full(False), [], res) is None and c.due(full(True), [], res) is None, "the same full backpack"
    assert c.due(full(False, 39), [], res) is None   # a salvage
    assert c.due(full(True, 40), [], res) == "full"


def test_consult_trapped(tmp_path):
    """An emergency call (2026-12-28, the user's): hurt_trapped turning on asks
    (why: trapped) ahead of the other triggers, with where and the health in the
    request; once until it turns off; never during a GOTO walk (a walk that
    ends trapped asks then); a death drops it."""
    res = DriveResult(tics=100)
    on = lambda **k: {"hurt_trapped": True, "x": 5, "y": 6, "hp": 70, **k}
    c = Consult(tmp_path, full=True)
    assert c.due({"hurt_trapped": False}, [], res) is None
    assert c.due(on(backpack_full=True, bp_count=40), [], res) == "trapped", "first of the triggers"
    assert c.trapped == {"x": 5, "y": 6, "hp": 70}
    c.trapped = None                              # as ask() leaves it
    assert c.due(on(), [], res) == "full", "the same fall: no second call"
    c.full_due = False
    assert c.due({"hurt_trapped": False}, [], res) is None
    assert c.due(on(), [], res) == "trapped", "again after it got off"

    c = Consult(tmp_path)
    assert c.due(on(goto=True), [], res) is None, "the VLM is walking it"
    assert c.due(on(), [], res) == "trapped", "the walk ended trapped"
    c = Consult(tmp_path)
    c.pending = 1
    c.due(on(), [], res)
    c.due(on(), [{"event": "death", "x": 0, "y": 0, "cause": "damaging floor"}], res)
    c.answer()
    assert c.due(on(dead=True), [], res) is None, "a death drops it"


def test_consult_loot_rarity(tmp_path):
    """--consult-loot-rarity: a pickup asks with a chance from its tier's drop
    odds -- the rarest tier always, a commoner tier less often; without it,
    every one asks."""
    res = DriveResult(tics=100)
    asked = lambda tier, rarity=True: sum(Consult(tmp_path, loot=1, loot_rarity=rarity, seed=s).due(
        {}, [{"event": "pickup", "kind": "loot", "tier": tier}], res) == "loot" for s in range(400))
    rarest, commonest = min(Consult.TIER_ODDS, key=Consult.TIER_ODDS.get), 1
    assert asked(rarest) == 400 and asked(commonest, rarity=False) == 400
    assert 0 < asked(commonest) < asked(2) < 400
    assert Consult.loot_chance(rarest) == 1 and all(
        Consult.loot_chance(t) * Consult.TIER_ODDS[t] == Consult.TIER_ODDS[rarest] for t in Consult.TIER_ODDS)


def test_struggle():
    """The struggle meter: seconds since the last record. A new room, a
    nearer approach to the waypoint and reaching it are records; walking in
    circles, a new waypoint and a LOAD's smaller sector count are not."""
    g = Struggle.WP_GAIN
    s = Struggle()
    at = lambda x, rooms=1, sectors=1, wp=(1000, 0): {"x": x, "y": 0, "rooms": rooms, "sectors": sectors,
                                                      "waypoint": list(wp) if wp else None}
    s.update(at(0), [], 0)
    s.update(at(2 * g), [], 35)
    assert s.seconds(35) == 0, "nearer the waypoint"
    for t in range(2, 6):             # circling: back and forth, never nearer than the best
        s.update(at(0 if t % 2 else 2 * g), [], 35 * t)
    assert s.seconds(35 * 5) == 4
    s.update(at(0, wp=(0, 1000)), [], 35 * 6)
    assert s.seconds(35 * 6) == 5, "a new waypoint isn't progress"
    s.update(at(0, sectors=9, wp=(0, 1000)), [], 35 * 7)
    assert s.seconds(35 * 7) == 6, "new sectors inside one room aren't progress"
    s.update(at(0, rooms=2, wp=(0, 1000)), [], 35 * 7)
    assert s.seconds(35 * 7) == 0, "a new room"
    s.update(at(0, wp=None), [{"event": "waypoint_reached"}], 35 * 8)
    assert s.seconds(35 * 8) == 0 and s.rooms == 1, "reached; a LOAD's smaller count isn't a record"
    s.update(at(0, rooms=2, wp=None), [], 35 * 9)
    assert s.seconds(35 * 9) == 0, "back up past the LOAD's count is a new room"
    s.reset(35 * 20, at(0, rooms=5))
    assert s.seconds(35 * 21) == 1 and s.rooms == 5


@pytest.mark.game
def test_load_asks_spawn(tmp_path, checkpoint):
    """The VLM's LOAD (2026-12-31): once the answer ends, a spawn request comes from
    the loaded game, before the policy moves -- it plans from there."""
    consult, inbox = tmp_path / "consult", tmp_path / "cmd.txt"
    p = subprocess.Popen([sys.executable, "drive.py", "--iwad", str(DEFAULT_IWAD), "--checkpoint", str(checkpoint),
                          "--device", "cpu", "--inbox", str(inbox), "--consult-dir", str(consult),
                          "--savedir", str(tmp_path / "save"), "--seed", "1"],
                         cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def request(n):
        for _ in range(120):
            if (consult / f"request-{n}.json").exists():
                return json.loads((consult / f"request-{n}.json").read_text())
            time.sleep(1)
        raise AssertionError(f"no request {n}")
    try:
        assert request(1)["why"] == "spawn"
        inbox.write_text("SAVE\nLOAD\nRESUME\n")
        req = request(2)
        assert req["why"] == "spawn" and req["frozen"], req["why"]
        assert req["state"]["game_seconds"] < 10, "asked at once, not by the struggle meter"
    finally:
        p.kill()
        out = p.communicate()[0]
    assert "inbox: LOAD 3" in out, out[-2000:]


@pytest.mark.game
def test_consult_freeze(tmp_path, checkpoint):
    """drive.py with --consult-dir: a spawn request first (2026-12-04), then a timer request (the recent frames, the
    automap and its view, the replay segments so far, the state) freezes the driver until RESUME arrives
    in the inbox, the VLM's commands before it. An answer resumes the game first (2026-12-28, the user's), the
    automap shown unless the inventory is open, then its lines run in order; one with SURVEY, INSPECT or
    INVENTORY (opening it) gets a request of its own at its RESUME, with the frames or the
    [INSPECT] lines; a plain answer closes an open inventory and drives on. An answer headed ANSWER <id>
    for a request not open is dropped whole (2026-12-09)."""
    consult, inbox = tmp_path / "consult", tmp_path / "cmd.txt"
    p = subprocess.Popen([sys.executable, "drive.py", "--iwad", str(DEFAULT_IWAD), "--checkpoint", str(checkpoint),
                          "--device", "cpu", "--inbox", str(inbox), "--consult-dir", str(consult),
                          "--consult-every", "3", "--seed", "1", "--capture-dir", str(tmp_path / "shots")],
                         cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(120):
            if (consult / "request-1.json").exists():
                break
            time.sleep(1)
        req = json.loads((consult / "request-1.json").read_text())
        assert req["why"] == "spawn" and req["frozen"] and req["state"]["game_seconds"] == 0, "the spawn asks first (2026-12-04)"
        assert "replays" not in req, "a spawn request has no replays (2026-12-06)"
        def next_request(n):
            for _ in range(60):
                if (consult / f"request-{n}.json").exists():
                    return json.loads((consult / f"request-{n}.json").read_text())
                time.sleep(1)
            raise AssertionError(f"no request {n}")
        time.sleep(3)
        assert not (consult / "request-2.json").exists(), "frozen: no game time passes"
        inbox.write_text("RESUME\n")
        req = next_request(2)
        assert req["why"] == "timer" and req["frozen"] and req["state"]["game_seconds"] >= 3
        assert Path(req["recent"][-1]).read_bytes()[:4] == b"\x89PNG" and Path(req["mapshot"]).exists()
        assert {"x0", "y0", "upp", "w", "h"} <= set(req["map_view"])
        # the overview (2026-12-20): the mapshot's scale; both north up (2026-12-30), no turn to undo
        assert Path(req["overview"]).read_bytes()[:4] == b"\x89PNG"
        ov, mv = req["overview_view"], req["map_view"]
        assert ov["upp"] == pytest.approx(mv["upp"], rel=1e-3)
        assert not {"rot", "cx", "cy"} & (set(ov) | set(mv))
        # assert "replays" in req and all(Path(f).exists() for f in req["replays"]), "the newest segments (none before the first 15 s)"
        assert "replays" not in req, "the VLM gets FRAMEDUMP frames, never replay MP4s (2026-12-25)"
        assert req["recent"] and all(Path(f).exists() for f in req["recent"]), "the last seconds as frames (FRAMEDUMP)"
        # inbox.write_text("SCREENSHOT\nRESUME\n")   (until 2026-12-03: a look is its own consult now)
        inbox.write_text("SURVEY\nRESUME\n")
        req = next_request(3)
        assert (consult / "request-2.answered").exists() and req["why"] == "survey"
        assert len(req["survey"]) == 36 and all(Path(f).exists() for f in req["survey"]), "the spin's frames, in turn order"
        assert req["recent"] and "screenshot" not in req, "the recent frames replace the screenshot"
        # assert req["state"]["game_seconds"] < 3 + 3, "still frozen: the look didn't resume play"   (until 2026-12-28)
        assert req["state"]["game_seconds"] < 3 + 6, "the look ran in play, the map's 2 s and the spin's second"
        inbox.write_text("INVENTORY\nRESUME\n")                  # opening the inventory is a look too (2026-12-04)
        req = next_request(4)
        assert req["why"] == "inventory" and req["inventory"] is True
        inbox.write_text("INSPECT WEAPON\nRESUME\n")
        req = next_request(5)
        assert req["why"] == "inspect" and req["inspect"] and all(l.startswith("[INSPECT]") for l in req["inspect"])
        assert req["state"]["episode"] == 1 and req["state"]["map"] == 1
        inbox.write_text("ANSWER 4\nSURVEY\nRESUME\n")          # a late answer to request 4 (2026-12-09): dropped whole
        time.sleep(3)
        assert not (consult / "request-5.answered").exists() and not (consult / "request-6.json").exists()
        inbox.write_text("ANSWER 5\nRESUME\n")
        assert next_request(6)["why"] == "timer", "a plain answer drives on"
        with open(inbox, "a") as f:
            f.write("QUIT\n")
        out, _ = p.communicate(timeout=120)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0 and "consult 2 answered with a look; consult 3 (survey)" in out, out[-3000:]
    assert "closing the inventory left open" in out and "consult 5 answered; driving on" in out, out[-3000:]
    assert "dropped an answer to request 4: request 5 is open" in out and "consult 6 (survey)" not in out, out[-3000:]
    shown = [int(m) for m in re.findall(r"the automap shown (\d+) tics", out)]
    assert shown and all(n > 0 for n in shown), "an answered consult shows the map, the game running (2026-12-20)"


@pytest.mark.game
def test_farm_driver(tmp_path, checkpoint):
    """drive.py as the farm's driver: it drives, a SAVE from the inbox lands
    in --savedir (SAVE 0 goes to SAVE_SLOT: -rlenv's SAVE 0 writes nothing),
    QUIT stops it with a last save, and a second run loads it. The game saves in
    --savedir in place (2026-12-23): a player's own save there is left as it is."""
    save, inbox = tmp_path / "save", tmp_path / "cmd.txt"
    save.mkdir()
    player = save / "doomsav0.dsg"
    player.write_bytes(b"a player's save")
    args = [sys.executable, "drive.py", "--iwad", str(DEFAULT_IWAD), "--checkpoint", str(checkpoint), "--device", "cpu",
            "--savedir", str(save), "--inbox", str(inbox), "--seed", "1"]
    p = subprocess.Popen(args, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(20)
        inbox.write_text("SAVE 0\n")      # the farm's slot: the driver's own under -rlenv
        for _ in range(60):
            if (save / f"doomsav{SAVE_SLOT}.dsg").exists():
                break
            time.sleep(1)
        assert (save / f"doomsav{SAVE_SLOT}.dsg").exists(), "the inbox SAVE reached --savedir"
        with open(inbox, "a") as f:
            f.write("QUIT\n")
        out, _ = p.communicate(timeout=120)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0, out[-3000:]
    assert f"inbox: SAVE {SAVE_SLOT}" in out and ": QUIT;" in out, out[-3000:]
    out2 = subprocess.run(args[:-2] + ["--max-decisions", "20"], cwd=HERE,
                          capture_output=True, text=True, timeout=300).stdout
    assert f"loading slot {SAVE_SLOT}" in out2 and "stopped after 20 decisions" in out2, out2[-3000:]
    assert "saves 0," in out2 and "SAVE" not in out2.split("stopped after")[1], "the driver never saves on its own"
    assert player.read_bytes() == b"a player's save", "a player's save in --savedir untouched"


@pytest.mark.game
def test_consult_done_resumes(tmp_path, checkpoint):
    """A done call is a normal consult (2026-12-27, the user's): an answer's lines
    run after its RESUME and the map (2026-12-28, the user's: MAP and WAIT, then
    the GOTO in the scene), and the done call comes when the walk ends -- its
    answer can send GOTO and CONSULT_ON_DONE again. The walk is paced: it takes
    about its game time on the wall clock (the engine's -rlrealtime)."""
    import math
    consult, inbox = tmp_path / "consult", tmp_path / "cmd.txt"
    p = subprocess.Popen([sys.executable, "drive.py", "--iwad", str(DEFAULT_IWAD), "--checkpoint", str(checkpoint),
                          "--device", "cpu", "--inbox", str(inbox), "--consult-dir", str(consult),
                          "--consult-every", "1000", "--seed", "1", "--capture-dir", str(tmp_path / "shots")],
                         cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def next_request(n):
        for _ in range(120):
            if (consult / f"request-{n}.json").exists():
                return json.loads((consult / f"request-{n}.json").read_text())
            time.sleep(1)
        raise AssertionError(f"no request {n}")
    try:
        st = next_request(1)["state"]
        a = math.radians(st["angle"])
        ahead = (round(st["x"] + 48 * math.cos(a)), round(st["y"] + 48 * math.sin(a)))
        pts = [ahead, (st["x"], st["y"])] * 8 + [ahead]
        inbox.write_text(f"ANSWER 1\nGOTO {' '.join(f'{x} {y}' for x, y in pts)}\nCONSULT_ON_DONE\nRESUME\n")
        req = next_request(2)
        assert req["why"] == "done"
        assert math.hypot(req["state"]["x"] - ahead[0], req["state"]["y"] - ahead[1]) < 24, "walked before the call"
        game = req["state"]["game_seconds"] - st["game_seconds"]
        wall = (consult / "request-2.json").stat().st_mtime - (consult / "request-1.answered").stat().st_mtime
        assert game > 3 and wall >= 0.8 * game, f"paced: {wall:.1f} s on the wall clock for {game:.1f} game seconds"
        inbox.write_text(f"ANSWER 2\nGOTO {st['x']} {st['y']}\nCONSULT_ON_DONE\nRESUME\n")
        req = next_request(3)
        assert req["why"] == "done", "a done call's answer can ask again"
        with open(inbox, "a") as f:
            f.write("QUIT\n")
        out, _ = p.communicate(timeout=120)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0, out[-3000:]
    assert "consult 2 (done)" in out and "consult 3 (done)" in out, out[-3000:]
    for n in (1, 2):
        part = out.split(f"consult {n} answered; driving on")[1]
        assert part.index("the automap shown") < part.index("inbox: GOTO") < part.index("GOTO walked"), part[:2000]


@pytest.mark.game
def test_consult_arrived(tmp_path, checkpoint):
    """CONSULT_ON_ARRIVE (2026-12-30, the user's): the game's arrival brings a call of
    its own (why: arrived) with the armed point and side and where the player stood --
    when a walk in the answer comes to it, before the policy moves, and at once for one
    armed where the player already is."""
    import math
    sides = ["EAST", "NORTHEAST", "NORTH", "NORTHWEST", "WEST", "SOUTHWEST", "SOUTH", "SOUTHEAST"]
    consult, inbox = tmp_path / "consult", tmp_path / "cmd.txt"
    p = subprocess.Popen([sys.executable, "drive.py", "--iwad", str(DEFAULT_IWAD), "--checkpoint", str(checkpoint),
                          "--device", "cpu", "--inbox", str(inbox), "--consult-dir", str(consult),
                          "--consult-every", "1000", "--seed", "1", "--capture-dir", str(tmp_path / "shots")],
                         cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def next_request(n):
        for _ in range(120):
            if (consult / f"request-{n}.json").exists():
                return json.loads((consult / f"request-{n}.json").read_text())
            time.sleep(1)
        raise AssertionError(f"no request {n}")
    try:
        st = next_request(1)["state"]
        k = round(st["angle"] / 45) % 8
        u = (math.cos(math.radians(45 * k)), math.sin(math.radians(45 * k)))
        a = math.radians(st["angle"])
        near = (round(st["x"] - 80 * u[0]), round(st["y"] - 80 * u[1]))
        ahead = (round(st["x"] + 48 * math.cos(a)), round(st["y"] + 48 * math.sin(a)))
        inbox.write_text(f"ANSWER 1\nCONSULT_ON_ARRIVE {near[0]} {near[1]} {sides[k]}\nGOTO {ahead[0]} {ahead[1]}\nRESUME\n")
        req = next_request(2)
        assert req["why"] == "arrived", req["why"]
        assert req["arrived"]["at"] == list(near) and req["arrived"]["side"] == sides[k]
        px, py = req["arrived"]["player"]
        assert (px - near[0]) * u[0] + (py - near[1]) * u[1] >= 96, "where it fired, mid-walk"
        assert math.hypot(req["state"]["x"] - ahead[0], req["state"]["y"] - ahead[1]) < 16, "at the walk's end, before the policy moved"
        st = req["state"]
        far = (round(st["x"] - 400 * u[0]), round(st["y"] - 400 * u[1]))
        inbox.write_text(f"ANSWER 2\nCONSULT_ON_ARRIVE {far[0]} {far[1]} {sides[k]}\nRESUME\n")
        req = next_request(3)
        assert req["why"] == "arrived" and req["arrived"]["at"] == list(far), "armed where the player is: at once"
        with open(inbox, "a") as f:
            f.write("QUIT\n")
        out, _ = p.communicate(timeout=120)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0 and "consult 2 (arrived)" in out and "consult 3 (arrived)" in out, out[-3000:]


def test_consult_switch_seen(tmp_path, checkpoint):
    """CONSULT_ON_SWITCH_SEEN (2026-12-30, the user's): a switch face seen after it
    is armed brings a call of its own (why: switch_seen) with where the player stood
    -- before the policy moves. E1M3, a map with switches; the answer's SPOT SWITCH
    stands for the walk that comes into sight of one."""
    import math
    consult, inbox = tmp_path / "consult", tmp_path / "cmd.txt"
    p = subprocess.Popen([sys.executable, "drive.py", "--iwad", str(DEFAULT_IWAD), "--checkpoint", str(checkpoint),
                          "--device", "cpu", "--inbox", str(inbox), "--consult-dir", str(consult), "--warp", "1 3",
                          "--consult-every", "1000", "--seed", "1", "--capture-dir", str(tmp_path / "shots")],
                         cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def next_request(n):
        for _ in range(120):
            if (consult / f"request-{n}.json").exists():
                return json.loads((consult / f"request-{n}.json").read_text())
            time.sleep(1)
        raise AssertionError(f"no request {n}")
    try:
        next_request(1)
        inbox.write_text("ANSWER 1\nCONSULT_ON_SWITCH_SEEN\nSPOT SWITCH 1 64 192 0\nRESUME\n")
        req = next_request(2)
        assert req["why"] == "switch_seen", req["why"]
        st = req["state"]
        assert math.hypot(req["switch_seen"]["player"][0] - st["x"], req["switch_seen"]["player"][1] - st["y"]) < 16, \
            "the stand, before the policy moved"
        with open(inbox, "a") as f:
            f.write("QUIT\n")
        out, _ = p.communicate(timeout=120)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0 and "consult 2 (switch_seen)" in out, out[-3000:]


def test_consult_key_seen(tmp_path, checkpoint):
    """The key_seen call (2026-12-30, the user's): always on, no command -- a key's
    first sighting brings a call of its own (why: key_seen) with where the player
    stood, before the policy moves. The answer's SPOT KEY stands for the walk that
    comes into sight of one (E1M1's blue keycard)."""
    import math
    consult, inbox = tmp_path / "consult", tmp_path / "cmd.txt"
    p = subprocess.Popen([sys.executable, "drive.py", "--iwad", str(DEFAULT_IWAD), "--checkpoint", str(checkpoint),
                          "--device", "cpu", "--inbox", str(inbox), "--consult-dir", str(consult),
                          "--consult-every", "1000", "--seed", "1", "--capture-dir", str(tmp_path / "shots")],
                         cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def next_request(n):
        for _ in range(120):
            if (consult / f"request-{n}.json").exists():
                return json.loads((consult / f"request-{n}.json").read_text())
            time.sleep(1)
        raise AssertionError(f"no request {n}")
    try:
        assert "key_seen" not in next_request(1), "no key in view at the start"
        inbox.write_text("ANSWER 1\nSPOT KEY 1 64 192 0\nRESUME\n")
        req = next_request(2)
        assert req["why"] == "key_seen", req["why"]
        st = req["state"]
        assert math.hypot(req["key_seen"]["player"][0] - st["x"], req["key_seen"]["player"][1] - st["y"]) < 16, \
            "the stand, before the policy moved"
        with open(inbox, "a") as f:
            f.write("QUIT\n")
        out, _ = p.communicate(timeout=120)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0 and "consult 2 (key_seen)" in out, out[-3000:]


def test_run_summary():
    """run_summary (2026-12-05): inference time a decision and a tic from the
    run's sums, the VLM's wait taken out of the pace, consults by why."""
    res = DriveResult(n=100, tics=400, infers=110, late=3, consults={"timer": 2, "spawn": 1}, inbox=4, reloads=1)
    res.timing.update(infer=0.22, obs=0.1, engine=0.3, sleep=10.0, frozen=30.0, wall=42.0)
    text = "\n".join(run_summary(res))
    assert "110 inferences, 2.00 ms each, 0.55 ms a tic (4.0 tics a decision)" in text
    assert "playing 12.0 s + waiting for the VLM 30.0 s" in text and "0.95x game speed" in text
    assert "3/100 steps behind" in text
    assert "consults 3 (spawn 1, timer 2), 10.0 s average wait" in text



def test_slot_line(tmp_path):
    """The VLM's SAVE goes to the driver's slot and its bare LOAD (2026-12-31) to
    the newest of the driver's saves; a LOAD with none is dropped (None)."""
    import os
    from drive import AUTO_SLOT, SAVE_SLOT, slot_line
    assert slot_line("SAVE", tmp_path) == f"SAVE {SAVE_SLOT}"
    assert slot_line("LOAD", tmp_path) is None
    assert slot_line("LOAD 2", tmp_path) == "LOAD 2", "a slot given stays"
    (tmp_path / f"doomsav{SAVE_SLOT}.dsg").write_bytes(b"x")
    (tmp_path / f"doomsav{AUTO_SLOT}.dsg").write_bytes(b"x")
    os.utime(tmp_path / f"doomsav{SAVE_SLOT}.dsg", (1, 1))
    assert slot_line("LOAD", tmp_path) == f"LOAD {AUTO_SLOT}", "the newer save"
    os.utime(tmp_path / f"doomsav{AUTO_SLOT}.dsg", (0, 0))
    assert slot_line("LOAD", tmp_path) == f"LOAD {SAVE_SLOT}"


def test_consult_death(tmp_path):
    """A "death" event goes into the next request's looks, from a policy step
    (due) or an inbox command (note_route)."""
    res = DriveResult(tics=100)
    c = Consult(tmp_path)
    c.due({}, [{"event": "death", "x": 5, "y": -7, "cause": "damaging floor", "gametic": 9}], res)
    assert c.looks["death"] == {"x": 5, "y": -7, "cause": "damaging floor"}
    c = Consult(tmp_path)
    c.note_route([{"event": "death", "x": 1, "y": 2, "cause": "killed by IMP"}])
    assert c.looks["death"]["cause"] == "killed by IMP"
    c = Consult(tmp_path)
    c.due({}, [{"event": "pickup", "kind": "health"}], res)
    assert "death" not in c.looks


def test_consult_on_done(tmp_path):
    """CONSULT_ON_DONE (2026-12-27): the driver's line, never the game's; armed,
    the call (done_now) is due once nothing is in flight -- no waypoint or
    route set, so a GOTO's walk (its decision comes when it ends) and a route
    reached or dropped both finish it -- with no request open; once. Only a
    death drops it; a call in between doesn't."""
    res = DriveResult(tics=100)
    c = Consult(tmp_path)
    assert c.note_line("WAYPOINT 1 2") is False
    assert c.done_now({}) is False, "not armed"
    assert c.note_line("CONSULT_ON_DONE") is True
    assert c.done_now({"waypoint": [1, 2]}) is False, "the route in flight"
    assert c.done_now({"waypoint": None}) is True
    assert c.done_now({"waypoint": None}) is False, "once"

    c = Consult(tmp_path)
    c.note_line("CONSULT_ON_DONE")
    assert c.done_now({"x": 5, "y": 6}) is True, "after a GOTO alone: at once (its decision comes when it ends)"

    c = Consult(tmp_path)
    c.note_line("CONSULT_ON_DONE")
    c.pending = 1
    assert c.done_now({}) is False, "a request open"
    c.answer()
    assert c.done_now({}) is True, "asks once it is answered"

    c = Consult(tmp_path)
    c.note_line("CONSULT_ON_DONE")
    assert c.done_now({"dead": True}) is False
    c.due({}, [{"event": "death", "x": 0, "y": 0, "cause": "killed by IMP"}], res)
    assert c.done_now({}) is False, "a death drops it"
