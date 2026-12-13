"""The process CommunicationMod spawns (its config's ``command``): reads the job that
``sts_bridge.launch`` wrote, speaks CommunicationMod's protocol on stdin/stdout, and writes
``result.json`` when done.

The protocol: the agent prints ``ready``; the game then sends a state JSON whenever it is stable
and waiting for a command (``ready_for_command``), and the agent answers each with one command.
stdout carries commands only: logs go to ``agent.log`` (stderr lands in the game directory's
``communication_mod_errors.log``).
"""

from __future__ import annotations

import copy
import json
import math
import queue
import sys
import threading
import time
import traceback
from collections import Counter
from pathlib import Path

from .search_torch import SearchFailed  # (torch-free: the full search's stop, `search_torch` module docs)


# The settle loop of the shadow's comparison: up to MAX_WAITS ``wait WAIT_FRAMES`` before a
# difference counts (about 3 s of game time at 60 fps).
MAX_WAITS = 10
WAIT_FRAMES = 20

# Calling Bell's tip (J:ui/buttons/ProceedButton.java:145-159, 255-269): Proceed on a reward screen
# holding three relic items, the first time in an act, shows an FtueTip instead of proceeding. The
# engine's `confirm` there is one composite input (Proceed, the tip's "Got it", Proceed again;
# `calling_bell_tip` in crates/sts-engine/src/ui/proceed_button.rs). CommunicationMod has no
# command for the tip (`screen_name` FTUE, only key/click/wait/state), so a run's bridge clicks the
# button: GotItButton sits at the tip's centre (the screen's) plus (120, -160) scaled, which is
# (1080, 700) in the 1920x1080 coordinates of CommunicationMod's `click` (y from the top). That
# holds for a 16:9 window, where `Settings.scale` is both WIDTH/1920 and HEIGHT/1080: the pinned
# profile's 1280x720 (`gamedir`, data/profile/profile.json's display config). Another aspect ratio
# letterboxes the screen and moves the button.
TIP_GOT_IT = "click Left 1080 700"
TIP_CLICKS = 3

# Secret Portal's gate (J:dungeons/AbstractDungeon.java:2062-2064): TheBeyond's shrine roll offers
# it only once `CardCrawlGame.playtime` reaches 800 s; the engine takes the gate as true (DEVIATIONS
# R-PORTAL; the oracle pins playtime). The real game's playtime is the frame time since Exordium was
# built (the act title screens pause it), so before a run's map choice of a `?` room in Act 3 the
# bridge waits on the map until it is past the gate: by the game's own clock (the bridge mod's
# `playtime`) with PORTAL_MARGIN["game"], else by the wall clock since the run's first state, which
# runs ahead of the game's, with PORTAL_MARGIN["wall"].
PORTAL_PLAYTIME = 800.0
PORTAL_MARGIN = {"game": 1.0, "wall": 30.0}
PORTAL_WAIT_FRAMES = 300  # the longest single `wait` (5 s at 60 fps)
PORTAL_LOG_EVERY = 30.0  # seconds between the hold's log lines after its first (launch echoes them)

# The screens a player opens to look at something, from which the game returns to where it stood (CommunicationMod's
# ``screen_name``, `AbstractDungeon.CurrentScreen`): the advisor's pause loop waits on them (`_play`'s `advise`).
PEEK_SCREENS = frozenset({"MASTER_DECK_VIEW", "SETTINGS", "INPUT_SETTINGS", "GAME_DECK_VIEW", "DISCARD_VIEW",
                          "EXHAUST_VIEW", "MAP", "CARD_REWARD", "FTUE"})

# The bridge mod's first version with the HUD's overlay (java/bridge-mod HudOverlay); an older one
# just drops the packets.
HUD_MOD_VERSION = 5
# The first version with the win-probability panel (`sts_bridge.wtrack`); an older one drops its datagrams.
W_MOD_VERSION = 10
# The bridge mod's version that reports the cards whose soul has not landed (``selfsts.souls``: `PileResets`).
SOULS_MOD_VERSION = 11
# The bridge mod's version whose ``selfsts.souls`` lists the cards an ExhaustCardEffect still holds (`PileResets`' exhaust
# pile: Exhume under Corruption).
EXHAUST_MOD_VERSION = 12
# The bridge mod's version that reports the other characters' state CommunicationMod leaves out (``selfsts.stance``,
# ``max_orbs``, ``mantra_gained``, ``channeled``, ``last_card_type``: `compare.mod_fields`); an older one leaves the
# stance seen only through energy, intents and damage.
CHARS_MOD_VERSION = 18
# The bridge mod's version that writes the game's state in the canonical format when asked (`sts_bridge.recover`'s
# wire: the recovery after losing track, ``launch --recover-check`` and ``--recover-adopt-every``). Version 21 speaks the
# same wire at more moments (`recover.WIDE_MOD_VERSION`, `recover.may_report`): an older mod recovers at fewer.
CANON_MOD_VERSION = 20
# Polls (``wait`` of the advisor's POLL_FRAMES) the agent gives the game's reply at a decision of its own: a state check
# or adoption under autoplay (``--recover-check``, ``--recover-adopt-every``), the recovery after a divergence under
# autoplay (``recover: always``). A reply that has not come by then is "no reply".
PROBE_POLLS = 5
RECOVER_POLLS = 30
# With a bridge mod of `recover.WIDE_MOD_VERSION` on, the recovery's polls are ``state`` commands (`_play`'s ``poll``),
# answered at once whatever the game is doing: polls more that a reply's wait goes on while the newest answer says the
# game is not ready (`recover.ready`), so that such an answer is not left as the game's last message.
SETTLE_POLLS = 20
# The advisor panel's last line while the agent is lost and asks the game for its state (`advisor.Advisor.lost`): the
# game answers at a moment it can report (a human may stand in an event or a shop for minutes).
ASKING = "Waiting for the game to report its state, to follow it again"
# Why the agent asks for the game's state at a screen where it says no loss (`_play`'s `advise`: `PEEK_SCREENS`), and the
# two of those screens that can be a decision of the game's own, where alone it asks (the others, a deck, pile or
# settings view, are a look and nothing else: the mod says nothing under them, and a request there would only be
# sent again and again and answered once the view closes).
PEEKED = "the game shows a state the agent cannot explain (at a screen the player may only be looking at)"
PEEK_ASK = frozenset({"MAP", "CARD_REWARD"})
# A resumed run (``launch --resume``, ``--resume-save``; the job's ``attach``): the bridge mod's first version that presses
# the main menu's Continue (its ``ContinuePress``, under ``-Dselfsts.continue=on``).
ATTACH_MOD_VERSION = 23
# The agent's ``state`` polls at the main menu while the game loads the save (`attach_run`): one every ATTACH_MENU_PACE
# seconds, at most ATTACH_MENU_POLLS of them (two minutes) before the run ends as one that never loaded.
ATTACH_MENU_PACE = 0.1
ATTACH_MENU_POLLS = 1200
# Polls (``state``, POLL_FRAMES apart) the attach gives the game's reply under autoplay, where nobody moves the game: a
# reply that has not come by then never will (a screen the mod writes no state at), and the run ends saying so.
ATTACH_POLLS = 300
# The result's ``why`` (class ``attach``) when a resumed save opens where the engine's reader cannot take the game's state
# (an event's dialog of a class or page it does not rebuild yet) and nobody is there to play it.
# The job's ``resume`` keys the result repeats (``resumed``): no path (launch prints the result).
RESUMED_KEYS = ("name", "floor", "kind", "room", "sha256")
UNREADABLE = ("the resumed save opens at a screen the bot cannot read yet ({where}: an event's dialog): use "
              "--advise and play it; the bot takes over at the next decision it can read")


class _Adopted(BaseException):
    """The shadow adopted the game's state (`sts_bridge.recover`; `_play`'s ``adopt_reply``): `_play`'s loop starts
    again at the adopted decision, the game's newest message ``msg`` in hand; ``lost`` (why) when the adopted state
    does not explain that message (the adoption's own mismatch, or the game moved on after it wrote its state), so the
    agent is still lost there; ``held``: the adoption came out of a loss under the human's hand. A key pressed while
    the agent was lost hands the run to the network, which plays on after a clean adoption; what stays out of the
    network's hands is the env's auto chain at the adopted decision (sent by the human's rules), an env's own end there
    (a cap: `lost_run`) and a still-lost adoption (`lost_run`): nothing on that path closes the game. A BaseException, so
    that no ``except Exception`` between the raise and the loop takes it for a failure."""

    def __init__(self, msg: dict, lost: str | None = None, held: bool = False):
        super().__init__(lost)
        self.msg, self.lost, self.held = msg, lost, held


def start_command(character: str, ascension: int, seed: str) -> str:
    """CommunicationMod's ``start`` of the job's run: ``start CLASS A SEED``, the class as the env names it (``ironclad``,
    ``silent``, ``defect``, ``watcher``: CommunicationMod matches ``PlayerClass`` names without case and takes ``silent``
    for ``THE_SILENT``, its CommandExecutor.java:330-338, confirmed on the Mac 2026-11-24)."""
    return f"start {character} {ascension} {seed}"


def soul_bound(gs: dict) -> set[str]:
    """The cards of the bridge mod's ``selfsts.souls`` (a soul not yet landed, an add or exhaust effect not yet over)
    whose pending reset can matter. The reset sets the card's turn cost back to its cost
    (J:cards/AbstractCard.java:2522-2532 ``resetAttributes``; its damage, block and magic number are recomputed by
    the next ``applyPowers`` either way), which differs from the engine's (souls landed at once, R-SOUL) only when
    something changed the turn cost meanwhile. A card that cannot be played (cost -2: a Dazed, a Wound, a Burn, a
    Void, a curse) has no turn cost to change (``setCostForTurn`` and ``modifyCostForCombat`` act on a cost of 0 or
    more, :2484-2519; Confusion and the cards that set costs likewise), so its reset is nothing on either side and
    nothing the bridge plays before it lands can make it something: it is left out, and neither the comparison nor a
    pile's hold waits for it (the user's report, 2026-11-19: every Reckless Charge, Wild Strike and play under the
    Chosen's Hex stood still ~1.6 s for its Dazed or Wound). The game's piles say the cost (CommunicationMod's
    ``cost`` is ``costForTurn``); a listed card found in no pile counts."""
    souls = set((gs.get("selfsts") or {}).get("souls") or [])
    if not souls:
        return souls
    cs = gs.get("combat_state") or {}
    unplayable = {c.get("uuid") for k in ("hand", "draw_pile", "discard_pile", "exhaust_pile") for c in cs.get(k) or []
                  if c.get("cost") == -2}
    return souls - unplayable


# The commands that only ask what the game shows (`Record`).
POLLS = ("wait", "state")


class Record:
    """``messages.ndjson``: every command sent and every message received, in order (``{"t", "to_game"}``, ``{"t",
    "from_game"}``), but for **a poll that showed nothing new** (the user, 2026-12-05): a ``wait`` or ``state``
    command whose reply is the last message recorded, apart from its ``game_state.playtime``, is left out together
    with that reply. While a human plays the agent polls ten times a second (the advisor's pause loop) and each reply
    is the whole state, 9 to 20 KB: about 160 MB an hour of a record that says one thing; one such run of 2026-11-18
    shrinks from 50 MB to 5. Nothing the game showed is lost: a reply that differs in anything but the playtime is
    recorded with its command, and so is every message that answers another command or comes by itself. The next
    record written says how many polls were left out before it (``skipped``), and every `BEAT` of them in a row
    leave a record of their own (``{"t", "skipped"}``: about one a minute, so a run that ends while nothing moves
    still shows the agent polled to the end). The run's table reads the same from it (`summary.phases` takes nothing
    from a poll, and a state seen twice tells it nothing new)."""

    BEAT = 600  # polls left out in a row before a record says so by itself

    def __init__(self, path: Path):
        self.f = open(path, "a", buffering=1)
        self.poll: dict | None = None  # a poll's record, held until its reply says whether it showed anything new
        self.last: str | None = None  # the last message recorded, as JSON without its playtime
        self.skipped = 0

    def _write(self, rec: dict) -> None:
        if self.skipped:
            rec, self.skipped = {**rec, "skipped": self.skipped}, 0
        self.f.write(json.dumps(rec) + "\n")

    def flush(self) -> None:
        """A poll still held is written (its reply never came, or another command follows it)."""
        if self.poll is not None:
            rec, self.poll = self.poll, None
            self._write(rec)

    def command(self, t: float, command: str) -> None:
        self.flush()
        rec = {"t": t, "to_game": command}
        if command.split()[:1] and command.split()[0] in POLLS:
            self.poll = rec
        else:
            self._write(rec)

    def message(self, t: float, msg) -> None:
        gs = msg.get("game_state") if isinstance(msg, dict) else None
        key = json.dumps({**msg, "game_state": {k: v for k, v in gs.items() if k != "playtime"}} if isinstance(gs, dict) else msg)
        if self.poll is not None and key == self.last:
            self.poll, self.skipped = None, self.skipped + 1
            if self.skipped >= self.BEAT:
                self._write({"t": t})
            return
        self.flush()
        self._write({"t": t, "from_game": msg})
        self.last = key


class Link:
    """CommunicationMod's stdin/stdout, logged to ``messages.ndjson`` (`Record`: every command and message but a poll
    that showed nothing new). A thread reads stdin into a queue:
    `recv` takes the oldest message as before, and `drain` the newest of those already there (the advisor's pause
    loop: CommunicationMod also reports a state the human's click settles into, beside the answers to commands).
    Every reply of the recovery's wire a message carries (``selfsts.canon``: `sts_bridge.recover`) is kept in
    ``canons`` (seq -> the reply and its message), whichever loop reads the message, `drain` dropping it or not."""

    def __init__(self, out: Path):
        self.messages = Record(out / "messages.ndjson")
        self.log_file = open(out / "agent.log", "a", buffering=1)
        self.t0 = time.monotonic()
        self.t_recv: float | None = None  # the wall clock when the last message arrived (`SoulRace`)
        self.inbox: queue.Queue = queue.Queue()
        self.canons: dict[int, tuple[dict, dict]] = {}
        self.eof = threading.Event()  # the game closed stdin (`closed`: the performer's gate looks while it holds)
        threading.Thread(target=self._read, name="link", daemon=True).start()

    def _read(self) -> None:
        while True:
            try:
                line = sys.stdin.readline()
            except Exception:  # noqa: BLE001 - a read that fails ends the run as a closed stdin does, never a hang
                line = ""
            if not line:
                self.eof.set()
            self.inbox.put((time.monotonic(), line))
            if not line:
                return

    def closed(self) -> bool:
        """Whether the game closed stdin (read or not yet): `sts_bridge.performer`'s gate ends its hold on it."""
        return self.eof.is_set()

    def log(self, msg: str) -> None:
        self.log_file.write(f"[{time.monotonic() - self.t0:8.2f}] {msg}\n")

    def send(self, command: str) -> None:
        self.messages.command(round(time.monotonic() - self.t0, 3), command)
        sys.stdout.write(command + "\n")
        sys.stdout.flush()

    def pace(self, seconds: float) -> None:
        """Lets the game run ``seconds`` before the next ``state`` poll (the agent's own clock: a ``state`` is answered
        in the frame it arrives, where a ``wait N`` is answered N frames later)."""
        time.sleep(max(0.0, seconds))

    def _take(self, item: tuple[float, str]) -> dict | None:
        t, line = item
        if not line:
            self.inbox.put(item)  # the game closed stdin: every later `recv` says so too
            self.messages.flush()
            return None
        self.t_recv = t
        msg = json.loads(line)
        self.messages.message(round(t - self.t0, 3), msg)
        from .recover import canon_of

        canon = canon_of(msg)
        if canon is not None:
            self.canons[canon["seq"]] = (canon, msg)
        return msg

    def recv(self) -> dict | None:
        return self._take(self.inbox.get())

    def drain(self, msg: dict | None = None) -> dict | None:
        """The newest message already received, or ``msg`` when none waits (each one read goes to the record)."""
        while True:
            try:
                item = self.inbox.get_nowait()
            except queue.Empty:
                return msg
            got = self._take(item)
            if got is None:
                return msg
            msg = got


def run_log(job: dict, link: Link) -> dict:
    """G1: start the seeded run from the main menu, log the states until the first decision in the
    run (Neow), and stop."""
    started = False
    while True:
        msg = link.recv()
        if msg is None:
            return {"ok": False, "why": "the game closed stdin"}
        if "error" in msg:
            link.log(f"error from the game: {msg['error']}")
            return {"ok": False, "why": f"game error: {msg['error']}"}
        cmds = msg.get("available_commands", [])
        gs = msg.get("game_state") or {}
        link.log(f"state: in_game={msg.get('in_game')} ready={msg.get('ready_for_command')} commands={cmds} "
                 f"screen={gs.get('screen_type')} floor={gs.get('floor')}")
        if not msg.get("in_game"):
            if started:
                link.send("wait 30")
                continue
            if "start" not in cmds:
                link.send("state")
                continue
            link.send(start_command(job.get("character", "ironclad"), job["ascension"], job["seed"]))
            started = True
            continue
        got = gs.get("seed")
        return {
            "ok": got == job["seed_long"] and gs.get("ascension_level") == job["ascension"],
            "seed": got,
            "ascension": gs.get("ascension_level"),
            "screen": gs.get("screen_type"),
            "floor": gs.get("floor"),
            "hp": [gs.get("current_hp"), gs.get("max_hp")],
            "gold": gs.get("gold"),
        }


def start_run(job: dict, link: Link, character: str = "ironclad") -> dict | None:
    """From the main menu, starts the job's seeded run as ``character`` (the shadow's class: `start_command`); returns
    the first in-run state."""
    while True:
        msg = link.recv()
        if msg is None:
            return None
        if msg.get("in_game"):
            return msg
        if "start" in msg.get("available_commands", []):
            link.send(start_command(character, job["ascension"], job["seed"]))
        else:
            link.send("state")


def attach_run(job: dict, link: Link) -> tuple[dict | None, str | None]:
    """A resumed run's start (the job's ``attach``; `start_run`'s counterpart): the bridge mod presses the main menu's
    Continue on the save launch put in the game folder, and the agent polls (``state``, `ATTACH_MENU_PACE` apart) until
    the game reports the loaded run. Returns its first message, or None and why: the game closed stdin, or it stayed out
    of a run for `ATTACH_MENU_POLLS` polls (an older mod jar, or a save the game refused: its log says which)."""
    pace = getattr(link, "pace", time.sleep)
    for polls in range(ATTACH_MENU_POLLS + 1):
        msg = link.recv()
        if msg is None:
            return None, "the game closed stdin before the resumed run loaded"
        if msg.get("in_game"):
            link.log(f"attach: the game loaded the resumed run after {polls} polls at the main menu")
            return msg, None
        if polls == 0:
            link.log("attach: waiting at the main menu for the bridge mod to press Continue on the resumed save")
        pace(ATTACH_MENU_PACE)
        link.send("state")
    return None, (f"the game stayed at the main menu for {ATTACH_MENU_POLLS * ATTACH_MENU_PACE:.0f} s: the bridge mod (version "
                  f"{ATTACH_MOD_VERSION}, -Dselfsts.continue=on) did not press Continue, or the game refused the save "
                  "(game.log says which; java/bridge-mod/build.sh rebuilds the mod)")


def at_tip(msg: dict | None) -> bool:
    """The game shows a first-time tip (an FtueTip: CommunicationMod's `screen_name` FTUE)."""
    return ((msg or {}).get("game_state") or {}).get("screen_name") == "FTUE"


def dismiss_tip(link: Link, msg: dict, proceed_again: bool) -> dict | None:
    """The rest of the engine's composite input at Calling Bell's tip (`TIP_GOT_IT`): "Got it"
    (clicked again while the tip stays up, at most TIP_CLICKS times), then, when the input was the
    Proceed the tip interrupted, Proceed again. Returns the game's next message (None: the game
    closed stdin)."""
    for _ in range(TIP_CLICKS):
        link.send(TIP_GOT_IT)
        msg = link.recv()
        if msg is None or not at_tip(msg):
            break
    if msg is None or at_tip(msg) or not proceed_again or "proceed" not in msg.get("available_commands", []):
        return msg
    link.send("proceed")
    return link.recv()


def enters_beyond_event(kind: str, eng: dict, inp: str, msg: dict) -> bool:
    """Whether engine input ``inp`` is a map choice of a `?` room in TheBeyond (Act 3), where the
    shrine roll reads Secret Portal's playtime gate. The game's ``next_nodes`` list the choices in
    the order of its ``choose`` (and the engine's ``opt``); an unknown target counts as a `?`."""
    if kind != "MAP" or eng["ui"]["screen"] != "MAP" or eng["run"]["act"] != 3 or not inp.startswith("opt "):
        return False
    ss = (msg.get("game_state") or {}).get("screen_state") or {}
    if ss.get("boss_available"):
        return False
    nodes = ss.get("next_nodes") or []
    i = int(inp.split()[1])
    return i >= len(nodes) or nodes[i].get("symbol") == "?"


def portal_open(msg: dict) -> bool:
    """Whether the game runs with Secret Portal's playtime gate open: the bridge mod's
    ``portal_open`` (version 8 under ``-Dselfsts.portal=open``, `launch`'s default; the simulator's
    R-PORTAL), so no hold is needed (`hold_for_portal`)."""
    return bool(((msg.get("game_state") or {}).get("selfsts") or {}).get("portal_open"))


def playtime(msg: dict, t_run: float) -> tuple[float, str]:
    """The game's playtime: the bridge mod's ``playtime`` (``"game"``), else the wall clock since
    the run's first state (``"wall"``)."""
    pt = (msg.get("game_state") or {}).get("playtime")
    if isinstance(pt, (int, float)):
        return float(pt), "game"
    return time.monotonic() - t_run, "wall"


def left_floor(msg: dict, floor) -> bool:
    """Whether the game has left the map's ``floor`` during `hold_for_portal`: out of the run, or on
    another floor (a room clicked in the game window). Another screen on the same floor (the deck
    view, the settings) is not: the hold waits for the map."""
    return not msg.get("in_game", True) or (msg.get("game_state") or {}).get("floor") != floor


def hold_for_portal(link: Link, msg: dict, t_run: float, fps: int) -> tuple[dict | None, float]:
    """Waits on the map (``wait``) until the game's playtime is past Secret Portal's gate (module
    constants) and the game shows the map, or until the game refuses ``wait`` (``error``) or leaves
    the map's floor (`left_floor`): the caller reports those. Returns the game's last message (None:
    the game closed stdin) and the seconds waited. Logs the hold when it starts and every
    PORTAL_LOG_EVERY seconds (launch prints the agent's log: the game sits on the map meanwhile)."""
    t0 = time.monotonic()
    floor = (msg.get("game_state") or {}).get("floor")
    said = None
    while True:
        if "error" in msg or left_floor(msg, floor):
            return msg, time.monotonic() - t0
        screen = msg["game_state"].get("screen_type")
        pt, clock = playtime(msg, t_run)
        left = PORTAL_PLAYTIME + PORTAL_MARGIN[clock] - pt
        if left <= 0 and screen == "MAP":
            return msg, time.monotonic() - t0
        now = time.monotonic()
        if said is None:
            link.log(f"Secret Portal's gate: holding on the map until the game's playtime passes "
                     f"{PORTAL_PLAYTIME + PORTAL_MARGIN[clock]:.0f} s (now {pt:.0f} s, {clock} clock): about "
                     f"{left:.0f} s. A room clicked in the game window ends the run")
            said = now
        elif now - said >= PORTAL_LOG_EVERY:
            link.log(f"Secret Portal's gate: playtime {pt:.0f} s ({clock} clock), {max(left, 0):.0f} s to go"
                     + ("" if screen == "MAP" else f"; the game shows {screen}, waiting for the map"))
            said = now
        # Past the gate off the map: CommunicationMod's `wait` answers early on a state change.
        frames = math.ceil(left * fps) if left > 0 else PORTAL_WAIT_FRAMES
        link.send(f"wait {max(2, min(PORTAL_WAIT_FRAMES, frames))}")
        nxt = link.recv()
        if nxt is None:
            return None, time.monotonic() - t0
        msg = nxt


def _floor_wins(wtrack) -> dict | None:
    """The win probability at each floor's end so far (`summary.floor_wins` of the run's series), for the log panel;
    None without the series or on any failure (display only)."""
    try:
        from .summary import floor_wins

        return None if wtrack is None else floor_wins(list(wtrack.points))
    except Exception:  # noqa: BLE001
        return None


def run_shadow(job: dict, link: Link) -> dict:
    """G2/G4: the shadow engine at the job's seed. Each env decision's action (``job["policy"]``:
    ``random``, uniform over the env's legal actions from ``policy_seed``) goes to the env; each
    engine input it produces is sent to the game and replayed on the engine replica, and the two
    states are compared after every input. ``job["stop"]`` (default ``act_end``) is where the
    shadow stops: ``act_end`` plays Act 1 from Neow, ``none`` the whole run (`shadow` module docs).
    Stops at the run's end (DEATH; ACT_END, or a run's VICTORY), when the env truncates the
    episode, or at the first difference (``divergence.json`` holds the repro).

    A run (``none``) also handles what only later acts show: Calling Bell's tip after the boss
    chest's Proceed (`dismiss_tip`) and Secret Portal's playtime gate in TheBeyond
    (`hold_for_portal`).

    **The class** (the multi-character port's bridge): a network plays its export's class (``agent.json``'s
    ``env_config.sts.character``, absent the Ironclad; a job's ``character`` that names another is refused, class
    ``class``), the other policies the job's ``character`` (``launch --character``; absent the Ironclad). The game is
    started as that class (`start_command`), and every comparison checks the game's ``class`` against it, the orbs, the
    bridge mod's stance and counters (version 18, `CHARS_MOD_VERSION`) and every card's ``misc`` (`compare`'s module
    docs). A W or V export of another class than the shadow's is dropped from the display with a log line
    (`wtrack.from_job`). An Ironclad job is the job of before: the same commands, its comparisons stricter by ``misc``
    and, with the mod's version 18, ``last_card_type`` (its other new checks hold for an Ironclad whatever happens).

    **Discovery's generations** (DEVIATIONS §5, DESIGN V20): the real game's DiscoveryAction draws a
    set of three cards from ``cardRandomRng`` at every frame of its 0.25 s and shows the first (16
    sets at 60 fps), the engine the three of its tick, so after the pick or skip of such a screen
    the game's stream stands further on. When the stream is the only difference the engine takes the
    game's (`resync_streams`: nothing drew it again inside the input). When other fields differ too
    (the stream was drawn again before the next decision: the Discovery card under Dead Branch,
    whose card comes from the drifted stream), the input is replayed with the stream moved on first
    (`discovery_replay`): the game's extra sets are draws thrown away, so the engine at the right
    offset draws what the game drew after them. Accepted only when the replayed state equals the
    game's message in full, every stream included; else the divergence stands as it was found. The
    prediction (``predicted``) makes the engine's own three sets, so a run may leave it after such
    an input, as after any resync.

    ``job["hud_port"]`` (``launch --hud``; left out by default since 2026-10-08): the HUD (`sts_bridge.hud`):
    before each action the free-kill set (the detector run on a copy of the shadow's env, whose own
    config never runs it) and the win estimates' snapshots go
    to the HUD's thread, which feeds the bridge mod's overlay over UDP. It changes no play
    (tests/test_hud.py).

    ``job["w_model"]`` (``launch --w-model``, by default the default display's W export, `launch.DEFAULT_W_MODEL`): the
    win-probability display (`sts_bridge.wtrack`): at every map selection screen a second numpy network's W(y) on
    the shadow's observation, recorded in ``w.ndjson`` and sent to the bridge mod's overlay at ``job["w_port"]``
    (version 10 draws it); with ``job["v_model"]`` (``launch --v-model``, by default the default display's
    win-probability V) also at the start of each of the player's turns in a fight, from that third network, and
    the run's own end as the last point. Display only: it changes no play (tests/test_wtrack.py).

    ``job["take_free_kills"]`` (``launch``'s default; ``--no-take-free-kills`` off; the network's
    policy only): the bridge plays a free kill where the network's action would draw the
    training's free-kill penalty (`sts_bridge.take`), in the prediction too. Each take is logged,
    marked in its step (``free_kill_taken``) and listed in the result (``free_kills_taken``).

    ``job["final_act"]`` (default off; ``launch``'s default on, ``--act3-only`` off): a heart run,
    the shadow under the final act (`shadow` module docs) against a game whose profile turned it on
    (`gamedir`'s ``_WIN`` overlay). It needs a network with encoding draft 10
    (`net.heart_run_refusal`) and the bridge mod's version 4 (the Surrounded facing patch and the
    final act's fields). The keys, Recall, the key rewards, SpireHeart's door and TheEnding need no
    command of their own: the translator's ``choose``/``proceed`` cover them, the door's animation
    sends no state (the next message is TheEnding's map), and the Heart's death ends the run at the
    TrueVictoryRoom, whose cutscene sends none either (the next message is the VictoryScreen).
    The result then says ``heart_killed``.

    ``job["search"]`` (``launch --search``, which writes the network's own trained setting by
    default; with ``--policy net``): the play-time search (`sts_bridge.search`: the trainer's
    lookahead on copies of the shadow's env, with the numpy network): ``combat``, ``all`` or a kind
    list; absent or ``off``, the network alone (the bridge as before); ``search_k``,
    ``search_beta``, ``search_macro_beta``, ``search_max_plies``, ``search_macro_max_plies``,
    ``search_combat_k`` and ``search_horizon_turns`` override the export's settings (`search.configure`; a job's
    ``search_macro_complete``, ``search_macro_act_expanded`` and ``search_macro_top_fixed`` from before 2026-11-06 are
    ignored: every legal option is searched), ``search_procs``
    worker processes run a root's lines, ``search_seed`` seeds the determinizations. The free-kill
    taker applies after the search's choice (the user's rule: where the action played would pass up a
    free kill, the kill). A search failure plays the network's action for that decision (logged and
    counted); a search that cannot start leaves the run to the network (logged). The result's
    ``search`` holds the settings and the cost per decision kind; the step of a searched decision's
    first input says ``search`` (its seconds, and whether it changed the network's choice). With the
    search on, the prediction (below) is skipped unless ``job["predict"]``: it would search the whole
    run before the game starts.

    **The Courier** (DEVIATIONS R-COURIER): a colored card bought under The Courier is restocked
    by the real game's unseeded ``MathUtils.random``; when the shop's cards then differ,
    `courier_resync` finds the game's value of the draw, the replica takes it and the env is
    rebuilt from its actions with it (``resyncs``' class ``courier``), and the run goes on. The
    prediction (``predicted``, the simulator's run before the game starts) knows only the engine's
    own draws, so a run with a Courier resync may end elsewhere.

    **A fight end's tail cut** (DEVIATIONS §1 class 2): when the real game's death timer expires
    while the queue behind a kill is still busy, ``endBattle`` drops the rest of it (Reaper's heal
    behind two Thorns hits and Charon's Ashes: bridge_1794871073), where the engine drains the
    queue first. When the states differ after an input that ended a fight, `tail_cut_resync`
    replays the input with the queue cut at each point until the replica equals the game's
    message in full; the replica takes that cut and the env is rebuilt from its actions with it
    (``resyncs``' class ``tail_cut``), and the run goes on. The prediction knows only the engine's
    uncut fight ends, so a run with such a resync may end elsewhere too."""
    import numpy as np

    from .recover import decision_index
    from .shadow import Shadow, character_of, simulate, with_character
    from .take import Taker

    out = Path(job["out"])
    policy = job.get("policy", "random")
    stop = job.get("stop", "act_end")
    full = stop == "none"
    final_act = bool(job.get("final_act", False))
    take = policy == "net" and bool(job.get("take_free_kills", False))
    seen_logits: list = [None]  # under the performer: (decision, masked logits) of the network's last pass
    env_base = job.get("env_config")  # a replay job may carry the env config its actions were recorded under
    if policy == "net" and final_act:
        from .net import heart_run_refusal

        why = heart_run_refusal(job["model"])
        if why:
            return {"ok": False, "why": why, "class": "draft"}
    if policy == "net":
        # G4: the trained network, greedy (``Net.greedy``'s tie rule: notes/design.md), in
        # numpy, under the env config its run trained with (``agent.json``).
        from .net import Net, greedy_action, model_files

        net = Net.load(job["model"])
        meta = json.loads(model_files(job["model"])[0].read_text())
        env_base = meta["env_config"]
        trained = tuple(meta["schema"]["version"])
        exported = character_of(env_base)
        if job.get("character", exported) != exported:
            return {"ok": False, "class": "class",
                    "why": f"the job's class {job['character']} is not the network's ({exported}: its agent.json's "
                           "env_config.sts.character)"}

        def choose(sh) -> int:
            return int(net.greedy(sh.observation(), sh.mask()))

        if job.get("performer"):
            # Ghostlight (`sts_bridge.performer`): the same action (`Net.greedy` is `greedy_action` of these logits),
            # with the pass's logits kept for the decision's probabilities, which then cost no second pass.
            def choose(sh) -> int:  # noqa: F811
                z = net.logits(sh.observation(), sh.mask())
                seen_logits[0] = (decision_index(sh), z)
                return int(greedy_action(z))

        logits = net.logits
    else:
        rng = np.random.default_rng(job.get("policy_seed", 0))
        # ``replay``: the job's actions first (a repro), then the biased random policy.
        script = list(job.get("actions") or []) if policy == "replay" else []

        def choose(sh) -> int:
            d = decision_index(sh)  # (the run's decisions, across an adoption: `shadow.decision_index`)
            if d < len(script):
                return script[d]
            return choose_random("biased" if policy == "replay" else policy, sh.mask(), rng)

        # The job's class (``launch --character``; absent: the base's, the Ironclad's by default).
        env_base = with_character(env_base, job.get("character", character_of(env_base)))

    search_kw = None
    if policy == "net" and job.get("search") == "full":
        # The full-strength search by the trainer's own code (`search_torch`'s module docs; torch: this interpreter is
        # ``launch --search-python``'s): the same player surface; no prediction of its own (it would play the run twice).
        search_kw = ("full",)
    elif policy == "net" and job.get("search", "off") != "off":
        from .search import configure

        try:
            search_kw = configure(meta, job.get("search"), job.get("search_k"), job.get("search_beta"),
                                  job.get("search_macro_beta"), job.get("search_max_plies"), job.get("search_macro_max_plies"),
                                  job.get("search_combat_k"), job.get("search_horizon_turns"))
        except Exception as e:  # noqa: BLE001 - a search that cannot start leaves the run to the network
            link.log(f"search off: {type(e).__name__}: {e}")
        if search_kw is not None and search_kw != ("full",) and search_kw[1] is None:
            search_kw = None  # "default" for a network that never searched: off
    # The run's player first: a search that cannot start leaves the run to the network, and then the
    # prediction is on by default as without the search. The full search's never does: the run stops before its first
    # decision (`search_torch` module docs "A failure stops the run").
    try:
        player = _search_player(job, net, search_kw, final_act, stop, env_base, link) if search_kw is not None else None
    except SearchFailed as e:
        return search_stopped(e, out, link)
    predict = job.get("predict")
    predict = player is None if predict is None else bool(predict)
    if job.get("attach"):
        predict = False  # (a resumed run: the simulator's own play starts at the seed's Neow)
    predicted = None
    if policy == "net" and predict:
        # The simulator's prediction for this seed (greedy and the search are deterministic): with a
        # faithful shadow the real run must end the same way (the free kills taken alike, by a taker
        # of its own; the search with the run's seeds, by a player of its own).
        ahead_choose = choose
        if player is not None:
            try:
                ahead_choose = _search_player(job, net, search_kw, final_act, stop, env_base, link, prediction=True) or choose
            except SearchFailed as e:  # (the full search's own stop, here before the prediction's first decision)
                player.close()
                return search_stopped(e, out, link)
        try:  # a failing prediction ends the run (as before the search): its workers and the run's stop first
            ahead = Taker(ahead_choose, logits) if take else ahead_choose
            predicted = simulate(job["seed_long"], job["ascension"], ahead, env_base=env_base, stop=stop,
                                 final_act=final_act, free_kill=False)
            if take:
                # The decisions of its takes (the run's must be the same), and any that did not end a fight.
                predicted["free_kills_taken"] = [t["decision"] for t in ahead.taken]
                predicted["free_kills_unended"] = sum(t["ended"] is False for t in ahead.taken)
            if ahead_choose is not choose:
                predicted["search"] = {k: ahead_choose.summary()[k] for k in ("searched", "changed", "seconds", "failures")}
        except SearchFailed as e:  # (the full search failed in the prediction: the run's stop, as in the run itself)
            if player is not None:
                player.close()
            return search_stopped(e, out, link)
        except BaseException:
            if player is not None:
                player.close()
            raise
        finally:
            if ahead_choose is not choose:
                ahead_choose.close()
        link.log(f"predicted: {predicted}")
    elif policy == "net":
        link.log("no prediction: " + ("a resumed run (the simulator's own play starts at Neow)" if job.get("attach") else
                                      "the search would play the whole run before the game starts (launch --predict computes it)"
                                      if player is not None else "off unless asked for (launch --predict)"))
    if player is not None:
        choose = player
    taker = Taker(choose, logits, log=link.log) if take else None
    hud_on = bool(job.get("hud_port"))
    # The shadow's env never runs the free-kill detector, whatever the checkpoint's config says: the
    # HUD and the taker run it on copies (`take.detect`), so the env the network plays is the same
    # with the HUD on and off by construction (the review, 2026-10-07; the HUD off, the default, means no extra work).
    sh = Shadow(job["seed_long"], job["ascension"], env_base=env_base, stop=stop, final_act=final_act,
                free_kill=False)
    if policy == "net":
        # Schema minors only append (notes/design.md "Interface freeze"): an older checkpoint
        # reads a newer env's tables at its own offsets. Values can still move: 1.20 changes
        # `paths.green_key` under Wing Boots (a node is reachable when its flights fit the charges
        # left), which a 1.19 draft-11 network (ts_map's) never saw.
        from sts_env import VecEnv

        live = tuple(VecEnv(num_envs=1, num_threads=1, seed=0, config=sh.cfg).schema().version)
        if live[0] != trained[0] or live[1] < trained[1]:
            return {"ok": False, "why": f"the env's schema {live} cannot feed a checkpoint of schema {trained}"}
        if (meta.get("encoding") or {}).get("paths") and live > trained:
            link.log(f"the network's schema {trained} is older than the env's {live}: it reads the map paths at its own "
                     "columns (since 1.20 green_key counts Wing Boots' charges, which it never saw)")
    steps = open(out / "steps.ndjson", "a", buffering=1)
    hud = None
    if hud_on:
        from .hud import from_job

        try:
            hud = from_job(job, sh, link)
        except Exception:  # the HUD is for watching: never stop the run over it
            link.log("HUD off: " + traceback.format_exc())
    wtrack = None
    if job.get("w_model"):
        from .wtrack import from_job as w_from_job

        try:
            wtrack = w_from_job(job, sh, link)
        except Exception:  # the display is for watching: never stop the run over it
            link.log("W display off: " + traceback.format_exc())
    adv = None
    if job.get("advisor"):
        from .advisor import from_job as adv_from_job

        try:
            adv = adv_from_job(job, net if policy == "net" else None, link)
        except Exception:  # the advisor is the watcher's: never stop the run over it
            link.log("advisor off: " + traceback.format_exc())
    perf = None
    if job.get("performer"):
        # Ghostlight (`sts_bridge.performer`): an outside director paces the network's decisions. Unlike the HUD it is
        # not optional once asked for: a stream that loses its pacing would play on unnarrated, so the run stops instead.
        from .performer import from_job as perf_from_job

        try:
            perf = perf_from_job(job, net if policy == "net" else None, link)
            perf.logits_of = lambda: seen_logits[0]
        except Exception:  # noqa: BLE001
            link.log("performer: cannot start: " + traceback.format_exc())
            if player is not None:
                player.close()
            return {"ok": False, "class": "performer", "why": "the performer could not reach its director (agent.log)"}
    result = {"ok": False, "why": "the agent stopped"}
    try:
        result = _play(job, link, sh, taker or choose, taker, hud, out, steps, full, final_act, predicted, player, wtrack,
                       adv, perf)
    finally:
        if perf is not None:
            perf.finish(result)
        if job.get("resume"):
            # (launch --resume, --resume-save: where the run was joined. Launch prints the result on the terminal, which a
            # streamer may show: no paths here; job.json keeps them.)
            result["resumed"] = {k: job["resume"][k] for k in RESUMED_KEYS if k in job["resume"]}
        if adv is not None:
            try:
                result["advisor"] = adv.summary()
                adv.close()
            except Exception:  # noqa: BLE001 - the record must never cost the result
                link.log("advisor summary failed: " + traceback.format_exc())
        if wtrack is not None:
            wtrack.finish(result)
        if player is not None:
            try:
                result["search"] = player.summary()
                player.close()
            except Exception:  # noqa: BLE001 - the record must never cost the result
                link.log("search summary failed: " + traceback.format_exc())
        if hud is not None:
            hud.finish(result)
    return result


def search_stopped(e: "SearchFailed", out: Path, link, sh=None, taker=None) -> dict:
    """The run's result when the full search failed or could not start (`search_torch.SearchFailed`): class
    ``search``, the error and its traceback in ``search_failure.json``, the reason in the log (and so in the launch's
    terminal)."""
    link.log(f"{e}: the run stops (search_failure.json)")
    try:
        (out / "search_failure.json").write_text(json.dumps(e.record(), indent=1) + "\n")
    except OSError:
        pass
    res = {"ok": False, "why": str(e), "class": "search"}
    if sh is not None:
        from .recover import decision_index

        res["decisions"] = decision_index(sh)
    if taker is not None:
        res["free_kills_taken"] = taker.finish(sh)
    return res


def _search_player(job: dict, net, search_kw: tuple, final_act: bool, stop: str, env_base, link, prediction: bool = False):
    """The play-time search's `search.Player` for the job (`run_shadow`'s docs), on the shadow's env
    config; None (logged) when it cannot start, so the run plays the network alone."""
    from .search import Player
    from .shadow import env_config

    cfg = env_config(job["ascension"], env_base, stop, final_act, False)
    if search_kw == ("full",):  # the trainer's own search (torch): `search_torch`
        try:
            from .search_torch import from_job

            player = from_job(job, cfg, log=link.log)
        except BaseException as e:  # noqa: BLE001 - the run stops on it, never plays on without the search it was asked for
            if isinstance(e, KeyboardInterrupt):  # (a SystemExit from the checkpoint's loader, a Rust panic: the stop)
                raise
            error = f"{type(e).__name__}: {e}"
            raise SearchFailed(f"the full search cannot start: {error}", None, None, error,
                               traceback.format_exc()[-6000:]) from e
        if not prediction:
            link.log(f"search: full (the trainer's Lookahead on {player.device}, float32 eager passes; recipe "
                     f"{job.get('search_recipe')}, kinds {player.kinds_spec}, seed {player.seed})")
        return player
    kw, kinds, src = search_kw
    procs = int(job.get("search_procs", 0) or 0)
    try:
        player = Player(net, kw, cfg, kinds, seed=int(job.get("search_seed", 0) or 0), procs=procs, model=job["model"],
                        game_seed=job["seed_long"], log=link.log, source=src,
                        log_path=Path(job["out"]) / "search_workers.log" if job.get("out") else None)
    except Exception as e:  # noqa: BLE001
        link.log(f"search off: {type(e).__name__}: {e}")
        return None
    if not prediction:
        turns = int(kw.get("horizon_turns") or 1)  # the combat lines' turns (the turn horizon's N)
        link.log(f"search: {kinds} (settings from the {src}: beta {kw.get('beta')}, macro beta "
                 f"{kw.get('macro_beta') if kw.get('macro_beta') is not None else kw.get('beta')}, K {kw.get('macro_k')}, "
                 f"combat K {int(kw.get('combat_k') or 1)}, chains {kw.get('chains') or 'step'} (c_w "
                 f"{float(1.0 if kw.get('c_w') is None else kw['c_w'])}, macro HP scale {float(kw.get('macro_hp_scale') or 0.0)}"
                 + (f", combat exit {kw['combat_exit']} C {player.la.exit_const} resetting {','.join(player.la.exit.items)}"
                    if player.la.exit is not None else "") + "), "
                 f"{kw.get('horizon')} horizon {kw.get('max_plies')} plies"
                 f"{f' over {turns} turns' if turns > 1 else ''}, "
                 f"out-of-combat {kw.get('macro_max_plies')} plies, "
                 f"take free kills {bool(kw.get('take_free_kills'))}, close on win {bool(kw.get('close_on_win'))}), "
                 f"{procs} worker process{'es' if procs != 1 else ''}, seed {int(job.get('search_seed', 0) or 0)}")
    return player


def _play(job, link, sh, choose, taker, hud, out, steps, full, final_act, predicted, player=None, wtrack=None,
          adv=None, perf=None) -> dict:
    """`run_shadow`'s loop (its docs), with the HUD (``hud``, or None) and the W display (``wtrack``, or None)
    told of each decision and the free kills ``choose`` took (``taker``, the `take.Taker` it is, or None) and the
    search's decisions (``player``, the `search.Player` inside ``choose``, or None) recorded.

    **The advisor** (``adv``, `advisor.Advisor`, or None: the loop as before): at each decision the game's
    ``selfsts.autoplay`` (the bridge mod's hotkey, version 13) says who plays. False: the agent sends nothing, shows
    the network's recommendation and waits for the human's click (`advise`, below): the env action whose own engine
    input turns the replica into the state the game then reports. That action steps the shadow as the network's
    would, its first input taken as played (no command; the game's message is the one already received) and the
    env's auto-steps after it sent as ever, so every check and resync below runs on a human's input as on the
    agent's. A state no input explains is waited on (the human may be looking at the map or the deck); one that a
    move outside the env's rules explains, or that stays unexplained, is said on the panel (the agent has lost
    track: it follows no further, and reports when the run ends in the game).

    **The recovery** (``job["recover"]``: ``human``, launch's default with the advisor; ``always``, ``launch
    --recover``; absent or ``off``, ``--no-recover``: the loop as before; the bridge mod's version 20; `sts_bridge.recover`
    holds the wire and `take`): where the agent has lost track of a run the human holds (the pause loop's lost state,
    `lost_run`: a click before the bridge's own step, a divergence after a human's input, the env's own end on a cap
    while the game plays on), and under ``always`` at a divergence under autoplay too (`recover_autoplay`), it asks the
    game for its state (one request on the overlay's port, ``job["canon_port"]``), keeps polling as before, and takes
    the reply when it comes (`adopt_reply`): adopted, the game's message must equal the adopted replica (else it stays
    lost), and the loop starts again at the adopted decision (`_Adopted`): the env's auto chain there is sent as after
    any step, the panel's lost lines go, the human's moves are followed again, autoplay plays on. **Where:** a mod of
    version 20 writes the state at a fight's plain turn and at the map between rooms, so a loss elsewhere waits for
    one of the two (said once in the log); a mod of version 21 (`recover.WIDE_MOD_VERSION`) at every settled decision,
    so the loss is recovered where the game stands (the shop screen and the merchant's room, the reward screen and a
    card reward, a rest site, a chest, the boss relics, a card grid outside a fight: what the engine's reader takes),
    asked about at once and polled by ``state`` commands, which CommunicationMod always answers (`poll`). A state
    outside the reader's scope (a screen up in a fight, an event's dialog) is asked again once the game shows another; anything else
    (a hash or digest that does not match, ``malformed``, the mod's error, an adoption that does not explain the
    game) is recorded and asked again, at most `recover.MAX_FAILURES` times in a row (at a kind a mod of version 21
    alone answers at it is not counted, and is asked again only once the game shows another state: a reply that fails
    the same way at every poll of one unchanged shop must not switch the recovery off for the fights that follow). An
    answer that holds no state is believed only when a second one says the same (the frame between two acts), and
    the env's first step of its own after an adoption under the human's hand is sent only after one more look at
    the game (`before_auto`'s ``fresh``). ``recover.ndjson`` holds every
    request and outcome; the result the adoptions (``adopted``, ``adoptions``: `Shadow.adoptions`) and the outcomes'
    counts (``recover``). Every index of a record stays the run's own across an adoption (`shadow.decision_index`,
    `shadow.input_index`). **For verifying the mod's state writer** (under autoplay, at every Nth decision, the
    shadow and the game in step: `probe`): ``job["recover_check"]`` compares the mod's state with the replica's
    and its side values (``extras``) with the replica's (``recover_check.ndjson``; the result's ``canon_checks``,
    ``canon_diffs``, ``canon_extras_diffs``, ``canon_no_reply``) and changes no play;
    ``job["recover_adopt_every"]`` adopts it. Both act at every decision kind the mod answers at
    (`recover.may_report`: with version 21 the shops, reward screens, rest sites, chests, boss relics, grids, hand
    selects, card choices and events too; a state the reader refuses is recorded ``unsupported`` and play goes on)."""
    from .advisor import (ADVISOR_MOD_VERSION, DECK_MOD_VERSION, HAND_WAITS, LOG_MOD_VERSION, LOST_POLLS, POLL_FRAMES, THOUGHT,
                          WIN_MOD_VERSION, WINIF_MOD_VERSION, Pace, autoplay,
                          extra_diffs, hinted, hinted_pair, idle, moves, pct, same_state, two_steps)
    from . import recover
    from .recent import Recent
    from .compare import card_costs, compare
    from .recover import decision_index, input_index
    from .translate import Translator, Unsupported, offered

    # A resumed run (the job's ``attach``: `attach_run`, then the attach below): the bridge mod presses Continue on the
    # save and the shadow adopts the loaded game's state; else the job's seeded run from Neow (`start_run`).
    attach = bool(job.get("attach"))
    if attach:
        msg, why = attach_run(job, link)
        if msg is None:
            return {"ok": False, "class": "attach", "why": why}
    else:
        msg = start_run(job, link, sh.character)
        if msg is None:
            return {"ok": False, "why": "the game closed stdin before the run started"}
    t_run = time.monotonic()  # the run's first state: the wall clock's playtime (`playtime`)
    portal_wait = 0.0

    hazards: list[dict] = []
    tracker = HazardTracker()
    ethereal = EtherealOrder()
    soul = SoulRace()
    # The autoplay's delay between the network's actions (``job["delay"]``: launch --delay; the mod's [ and ] keys
    # once it reports one): `advisor.Pace`.
    pace = Pace(float(job.get("delay") or 0.0), log=link.log)
    paced = [False]  # (the launch's marker written: ``out/paced``)
    resets = (PileResets("discard"), PileResets("exhaust"))
    if "rng" not in (msg.get("game_state") or {}):
        return {"ok": False, "why": "the game reports no RNG streams: is SelfStsBridge.jar loaded? (java/bridge-mod)"}
    mod = (msg.get("game_state") or {}).get("selfsts") or {}  # java/bridge-mod's version 2 on
    if attach:
        from .compare import PLAYER_CLASS

        loaded = msg["game_state"]
        if mod.get("version", 1) < ATTACH_MOD_VERSION:
            return {"ok": False, "class": "mod",
                    "why": f"a resumed run needs the bridge mod's version {ATTACH_MOD_VERSION} (it presses Continue); the "
                           f"game runs version {mod.get('version', 1)}: rebuild it with java/bridge-mod/build.sh"}
        floor = (job.get("resume") or {}).get("floor")
        want = (job["seed_long"], job["ascension"], PLAYER_CLASS.get(sh.character), floor)
        got = (loaded.get("seed"), loaded.get("ascension_level"), loaded.get("class"),
               loaded.get("floor") if floor is not None else None)
        if got != want:
            return {"ok": False, "class": "attach",
                    "why": f"the game loaded another run (seed {got[0]}, A{got[1]}, {got[2]}, floor {got[3]}) than the "
                           f"save's (seed {want[0]}, A{want[1]}, {want[2]}, floor {want[3]})"}
    if final_act and mod.get("version", 1) < 4:
        return {"ok": False, "class": "mod",
                "why": f"a heart run needs the bridge mod's version 4 (the Surrounded facing patch, the final act's fields); "
                       f"the game runs version {mod.get('version', 1)}: rebuild it with java/bridge-mod/build.sh"}
    if full and "playtime" not in msg["game_state"]:
        link.log("the bridge mod reports no playtime (an older build: rebuild it with java/bridge-mod/build.sh); "
                 "Secret Portal's gate is timed by the wall clock")
    if full and job.get("open_portal") and not mod.get("portal_open"):
        link.log(f"the bridge mod is version {mod.get('version', 1)}: Secret Portal's gate stays shut and the agent holds "
                 "on the Act-3 map for it (version 8 opens it: rebuild with java/bridge-mod/build.sh)")
    if hud is not None and mod.get("version", 1) < HUD_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: no overlay in the game window (the HUD needs "
                 f"version {HUD_MOD_VERSION}: rebuild it with java/bridge-mod/build.sh); the run plays on")
    if wtrack is not None and mod.get("version", 1) < W_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: no win-probability panel in the game window (it "
                 f"needs version {W_MOD_VERSION}: rebuild it with java/bridge-mod/build.sh); w.ndjson records the series, "
                 "the run plays on")
    if adv is not None and mod.get("version", 1) < ADVISOR_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: no advisor (the key that hands the run to you and "
                 f"the network's recommendation need version {ADVISOR_MOD_VERSION}: rebuild it with "
                 "java/bridge-mod/build.sh); the network plays the whole run")
        adv = None
    if adv is not None and mod.get("version", 1) < LOG_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: no log panel of the last rooms (it needs version "
                 f"{LOG_MOD_VERSION}: rebuild it with java/bridge-mod/build.sh); the run plays on")
    if adv is not None and mod.get("version", 1) < DECK_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: no deck panel (it needs version "
                 f"{DECK_MOD_VERSION}: rebuild it with java/bridge-mod/build.sh); the run plays on")
    if adv is not None and wtrack is not None and LOG_MOD_VERSION <= mod.get("version", 1) < WIN_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: the log panel without each floor's win probability "
                 f"(it needs version {WIN_MOD_VERSION}: rebuild it with java/bridge-mod/build.sh); the run plays on")
    if adv is not None and adv.win is not None and ADVISOR_MOD_VERSION <= mod.get("version", 1) < WINIF_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: while you play, the win rate if an option is taken "
                 f"shows in the advisor's panel alone, not on the marks (they need version {WINIF_MOD_VERSION}: rebuild it "
                 "with java/bridge-mod/build.sh); the run plays on")
    if sh.character != "ironclad" and mod.get("version", 1) < CHARS_MOD_VERSION:
        link.log(f"the bridge mod is version {mod.get('version', 1)}: the stance, the orb slots, Mantra gained, the orbs "
                 f"channelled and the last card's type are not compared (version {CHARS_MOD_VERSION} reports them: rebuild "
                 "it with java/bridge-mod/build.sh); the class, the orbs and the cards' misc are, and the run plays on")
    # The run's last rooms for the overlay's log panel (`sts_bridge.recent`): fed every command and state below.
    recent = Recent() if adv is not None else None
    if recent is not None:
        recent.state(msg)
    # The recovery (`sts_bridge.recover`; `_play`'s docs): ``recover`` ``human`` (while a human holds the run: launch's
    # default with the advisor), ``always`` (a divergence under autoplay too), absent or ``off``; the state checks and
    # adoptions at every Nth decision under autoplay, for verifying the mod's state writer.
    recovery = job.get("recover") or "off"
    check_every = int(job.get("recover_check") or 0)
    adopt_every = int(job.get("recover_adopt_every") or 0)
    # How many polls a check or a scheduled adoption gives the reply (``launch --recover-check-polls``: a real-game run
    # that waits longer tells "the mod answers a little later" from "a blocker that never clears").
    probe_polls = max(1, int(job.get("recover_check_polls") or PROBE_POLLS))
    # The refusal's resync under autoplay (`refusal`): its own switch, apart from ``recover`` (launch's
    # ``--refusal-resync``, `recover.REFUSAL_RESYNC` its default; a job without the key: off).
    refusal_on = bool(job.get("refusal_resync"))
    rq = None
    fields_digest = None
    if recovery != "off" or check_every or adopt_every or attach or refusal_on:
        ask = getattr(link, "canon_request", None)  # (the fake game's end of the wire: tests/fake_game.py)
        if ask is None and job.get("canon_port"):
            from .hud import Sender

            ask = Sender(job["canon_port"]).send
        if mod.get("version", 1) < CANON_MOD_VERSION:
            link.log(f"the bridge mod is version {mod.get('version', 1)}: it cannot write the game's state (version "
                     f"{CANON_MOD_VERSION}: rebuild it with java/bridge-mod/build.sh): no recovery after losing track, no "
                     "state checks; the run plays on")
        elif ask is None:
            link.log("no overlay port for the requests of the game's state (job canon_port): no recovery, no state checks")
        else:
            try:
                from sts_env._native import canonical_fields_json

                fields_digest = canonical_fields_json()[1]
            except (ImportError, AttributeError) as e:  # (a native build older than the reader's)
                link.log(f"the engine's build has no canonical_fields_json ({type(e).__name__}: {e}): no recovery, no "
                         "state checks; the run plays on")
            else:
                rq = recover.Requests(ask, link, out, link.log)
                link.log(f"recover: {recovery}" + (f", the game's state checked every {check_every} decisions" if check_every else "")
                         + (f", adopted every {adopt_every} decisions" if adopt_every else "")
                         + (", a refused command resynced (refusal_resync)" if refusal_on else ""))
                if mod.get("version", 1) < recover.WIDE_MOD_VERSION:
                    # (Said once: an older mod simply recovers at fewer moments.)
                    link.log(f"recover: the bridge mod is version {mod.get('version', 1)}: it writes the game's state only at a "
                             "fight's turn and at the map between rooms, so a recovery waits for one of the two (version "
                             f"{recover.WIDE_MOD_VERSION} answers at every settled decision, a shop or a reward screen too: "
                             "rebuild it with java/bridge-mod/build.sh)")
    if rq is None and attach:
        return {"ok": False, "class": "attach",
                "why": "joining a resumed run needs the game's state from the bridge mod (the overlay's port, the engine's "
                       "canonical_fields_json): the log says what is missing"}
    if rq is None:
        recovery, check_every, adopt_every = "off", 0, 0
    # A mod that answers at every settled decision (`recover.may_report`): the recovery's polls are ``state`` commands
    # (`poll`), and a loss under the human's hand is asked about at once.
    wide = rq is not None and mod.get("version", 1) >= recover.WIDE_MOD_VERSION

    # The game's static screens the shadow has had as its screen in this run (`recover.STATIC_SCREENS`): until it opens
    # one, the game's fields of that screen are what its session left (`recover.check_diffs`' ``unopened``). An adoption
    # loads the game's own, so nothing is a leftover after one.
    opened: set[str] = set()

    def saw_screens(ui: dict) -> None:
        opened.update(recover.STATIC_SCREENS[k] for k in (ui.get("screen"), ui.get("previous_screen"))
                      if k in recover.STATIC_SCREENS)

    reports = [0]  # the divergence records written so far (`report`)

    def report(why: str, **extra) -> dict:
        """The run's report of a divergence (or a loss): returned, and its evidence written, the first as
        ``divergence.json``, later ones (a run the recovery took on) as ``divergence_2.json``, ``divergence_3.json``, ...;
        after an adoption a record carries the base's three texts (``base``: `Shadow.base`), so it can be replayed."""
        rep = {
            "ok": False,
            "why": why,
            "class": classify(msg, sh.replica_state(), hazards, extra.get("diffs"), ethereal.active),
            "hazards": hazards,
            "seed": job["seed"],
            "ascension": job["ascension"],
            **({"character": sh.character} if sh.character != "ironclad" else {}),
            "decisions": decision_index(sh),
            "inputs_applied": input_index(sh),
            "engine_kind": sh.replica.kind,
            **({"free_kills_taken": taker.finish(sh)} if taker is not None else {}),
            **(rq.result(sh, bool(check_every)) if rq is not None else {}),
            **extra,
        }
        reports[0] += 1
        base = getattr(sh, "base", None)
        (out / ("divergence.json" if reports[0] == 1 else f"divergence_{reports[0]}.json")).write_text(json.dumps({
            **rep,
            # (After an adoption: the actions since the base, ``base_at`` decisions into the run, and the base itself.)
            **({"base_at": sh.offset, "base": {"state": base[0], "extras": base[1], "hints": base[2]}}
               if base is not None else {}),
            "actions": sh.actions,
            "unmasked": {str(k): list(v) for k, v in sh.unmasked.items()},
            "inputs": sh.inputs,
            "resyncs": sh.resyncs,
            "engine_state": sh.replica_state(),
            "engine_legal": sh.replica.legal,
            "game_message": msg,
            # The env's actions as an export line (sts-diff --inputs-file); a run with resyncs
            # replays without them.
            "export_line": export_line(),
        }, indent=1) + "\n")
        return rep

    def export_line():
        if getattr(sh, "base", None) is not None:
            return ("not available: the shadow adopted the game's state (the recovery: `adoptions`, the record's "
                    "`base`), so the env's actions since do not start from Neow")
        if sh.unmasked:
            return ("no export line: the run holds a human's moves the env's own actions do not spell "
                    "(`unmasked`: the action's index, whether it was taken unmasked, the input in place of its own)")
        try:
            from sts_env import export_episode

            return json.loads(export_episode(sh.cfg, sh.seed_u64, sh.actions))
        except Exception as e:
            return f"export failed: {e}"

    courier_failed: str | None = None  # why the last `courier_resync` could not resync
    tail_failed: str | None = None  # why the last `tail_cut_resync` found no cut
    soul_failed: str | None = None  # why the last `soul_race_repair` could not repair
    replay_failed: str | None = None  # why the last `discovery_replay` found no offset
    # How many inputs the replica had applied when the env took its last action: the input at that
    # index is the action's own (the env stood at its decision), the later ones are auto-applied.
    action_start: int | None = None
    # The agent's own last action has not reached the game yet (its input not sent, or refused): an adoption then does
    # not count it among the run's decisions (`Shadow.adopt`'s ``unsent``).
    unsent_own = False

    def cost_owned(eng: dict) -> set[str]:
        """The game's card uuids whose cost another rule owns (`compare.card_costs`' ``skip``): the soul race's window
        cards (`SoulRace`: its repair adopts the game's cost or reports it) and the cards the bridge mod reports with a
        soul not yet landed whose reset can matter (`soul_bound`: the game resets them when it lands; an unplayable
        card's cost is compared like any other)."""
        owned = {c.get("uuid") for _, _, c, _ in soul.window(eng, msg, ethereal.active)} if soul.open else set()
        return owned | soul_bound(msg.get("game_state") or {})

    def costs(st: dict, kind: str) -> list[str]:
        """`compare.card_costs` of the engine state ``st`` at decision ``kind`` against the game's last message, none at
        the run's end (a TERMINAL: the play is over, and `compare` checks a death's screen alone, while the game's last
        message still lists the piles)."""
        return [] if kind == "TERMINAL" else card_costs(st, msg, cost_owned(st))

    def souls_pending(st: dict) -> bool:
        """Whether a hand or draw-pile card of the game's message is one the bridge mod reports with a soul not yet
        landed whose reset can matter (`soul_bound`; `cost_owned` leaves its cost out of the comparison: the comparison
        waits for it instead)."""
        gs = msg.get("game_state") or {}
        souls = soul_bound(gs)
        cs = gs.get("combat_state") or {}
        return bool(souls) and any(c.get("uuid") in souls for k in ("hand", "draw_pile") for c in cs.get(k) or [])

    def differs(ep, any_order: bool | None = None) -> list[str]:
        """The differences between engine episode ``ep``'s state and the game's last message
        (``any_order``: the exhaust pile's tolerance, `EtherealOrder`'s as it stands by default), the hand's and the draw
        pile's turn costs among them (`costs`)."""
        st = json.loads(ep.state_json())
        return compare(st, ep.kind, ep.outcome, msg, legal=ep.legal, seed=job["seed_long"],
                       exhaust_any_order=ethereal.active if any_order is None else any_order,
                       character=sh.character) + costs(st, ep.kind)

    def settled_diffs(hazard: str | None = None, courier: tuple | None = None,
                      replay: tuple | None = None, tail: dict | None = None, hand: int = 0) -> tuple[list[str], int]:
        """Compares; while the states differ, lets the game run a few frames (``wait``) and
        compares again. The engine completes the DEFERRED effects (turn 1's intents, cards
        flying to a pile) at the decision boundary (DESIGN §4.7, O12); the real game completes
        them on its timers, and CommunicationMod may report before. When the only differences
        are RNG streams the input's frame-time ``hazard`` moves (``HAZARD_STREAMS``), the engine
        takes the game's streams instead (`resync_streams`), without waiting: frames would only
        draw more. After a colored card bought under The Courier (``courier``: the replica's
        copy before the purchase and the input, `courier_purchase`), when the shop's cards are
        the only difference, the replica and the env take the game's restock (`courier_resync`),
        or the difference stands at once (the restock never changes with frames). After the pick or
        skip of a Discovery screen (``replay``: the replica's copy before the input, the input, the
        action count before it, the state before it and the trackers as they stood before the input's
        end), when ``cardRandomRng`` is the one stream that differs and other fields differ with it
        (`replay_wanted`), the input is replayed with the stream moved on (`discovery_replay`, each
        copy compared under the exhaust pile's tolerance of before the input or the one the copy's
        own end turns on) and the trackers are told of the input's end as it then is
        (`replay_trackers`); while no offset gives the game's state the differences
        stand and the wait goes on (the game may not have settled), each wait followed by one more
        try. After an input that ended a fight (``tail``: the replica's copy before the input, the
        input and the action count before its action), while the states differ, the input is
        replayed with the queue behind the kill cut where the game's death timer cut it
        (`tail_cut_resync`: a full match or nothing); while no cut gives the game's state the
        differences stand and the wait goes on, each wait followed by one more try. In the window of
        a soul race (`SoulRace`), when the comparator finds nothing, a window card's cost the
        soul's reset explains is repaired (`soul_race_repair`, once), one it does not explain is a
        difference, and an equal cost the race can still change waits for the game's frames.

        ``hand`` (a run the human holds: `_play`'s docs): nothing waits for a cost that may still change (the human
        may click meanwhile, and the pause loop compares again), and while the states differ the game is polled as
        the pause loop polls it (``wait POLL_FRAMES``, the newest message taken) until ``hand`` messages of a game
        standing still differed: a result reported late, or a surplus message read first, settles within a poll or
        two."""
        allowed = HAZARD_STREAMS.get(hazard, frozenset())
        nonlocal msg, courier_failed, soul_failed, replay_failed, tail_failed
        waits, still = 0, 0
        resynced: set[str] = set()
        repaired = False
        while True:
            eng = sh.replica_state()
            diffs = compare(eng, sh.replica.kind, sh.replica.outcome, msg, legal=sh.replica.legal,
                            seed=job["seed_long"], exhaust_any_order=ethereal.active,
                            character=sh.character) + costs(eng, sh.replica.kind)
            if "error" in msg:
                # A refused command: the game did not act, so stop here (never wait past it).
                return diffs, waits
            unsettled = False
            if not diffs and soul.open:
                found = soul.differences(eng, msg, ethereal.active)
                if found and not repaired:
                    soul_failed = soul_race_repair(sh, found, hazards, eng["run"]["floor"], link)
                    if soul_failed is None:
                        repaired = True
                        continue
                diffs = [soul_race_text(d) for d in found]
                unsettled = not diffs and soul.unsettled(eng, msg, ethereal.active)
            unsettled = unsettled or not diffs and souls_pending(eng)  # (a soul in flight: its cost after it lands)
            if replay is not None and replay_wanted(diffs):
                # First, before any resync of the stream: an exact state, not just equal fields (`replay_wanted`).
                active, before = replay["trackers"][1]["active"], replay["before"]
                # A copy's own end can turn the tolerance on (a pick can end the turn: `replay_trackers`).
                replay_failed = discovery_replay(
                    sh, replay["pre"], replay["x"], replay["at"], msg["game_state"]["rng"],
                    lambda ep: differs(ep, active or EtherealOrder.shuffled(before, json.loads(ep.state_json()))), link)
                if replay_failed is None:
                    # The replica and the env are the replayed ones: the trackers see that input's end.
                    replay_trackers(replay, sh.replica_state(), input_index(sh), soul, ethereal, hazards, link)
                    replay = None  # once
                    continue
            streams = rng_only(diffs, allowed)
            if streams and not resynced & set(streams):
                n = len(sh.resyncs)
                if resync_streams(sh, eng, msg["game_state"]["rng"], streams, hazard, link):
                    resynced |= set(streams)
                    if replay is not None and replay_failed is not None:  # the replay's fallback: on the record
                        for r in sh.resyncs[n:]:
                            r["replay_failed"] = replay_failed
                        link.log(f"discovery replay at input {input_index(sh)}: {replay_failed}: the stream alone resynced")
                    continue
            if tail is not None and diffs:
                tail_failed = tail_cut_resync(sh, tail["pre"], tail["x"], tail["at"], diffs, differs, link)
                if tail_failed is None:
                    tail = None  # once
                    continue
            if courier is not None and diffs and all(d.startswith("shop cards") for d in diffs):
                pre, x, courier = *courier, None  # one try
                courier_failed = courier_resync(sh, pre, x, differs, link)
                if courier_failed is None:
                    continue
                return diffs, waits
            unsettled = unsettled and not hand
            over = still >= hand or waits >= 20 * hand if hand else waits >= MAX_WAITS
            if not diffs and not unsettled or over or \
                    sh.replica.kind == "TERMINAL" and "wait" not in msg.get("available_commands", []):
                return diffs, waits
            # WAIT_FRAMES at 60 fps; as many seconds at another frame cap.
            frames = POLL_FRAMES if hand else max(2, round(WAIT_FRAMES * job.get('fps', 60) / 60))
            now = msg.get("game_state") or {}
            if wide and (now.get("screen_type") == "GAME_OVER"
                         or now.get("room_phase") == "COMBAT" and now.get("screen_type") not in (None, "NONE")):
                # Behind a fight's screen, or at the death screen, the end turn may be queued (Nilry's Codex's choice;
                # a death by Burn, Decay or Regret at the turn's end): CommunicationMod never answers a `wait` there
                # (`sts_bridge.recover`'s module docs), and under autoplay nobody's click would end the wait. The game
                # stands still behind such a screen, so a `state` answer after the same frames says the same (`poll`).
                nxt = poll(frames)
            else:
                link.send(f"wait {frames}")
                nxt = link.recv()
            if nxt is None:
                return diffs, waits
            if hand:
                nxt = getattr(link, "drain", lambda m: m)(nxt)
                if "error" in nxt or "game_state" not in nxt:
                    return diffs, waits  # (the run left: the caller's next poll says so)
                still += idle(nxt)
            msg = nxt
            waits += 1

    def differs_at(ep, m: dict) -> list[str]:
        """`differs` against the message ``m`` in place of the game's last."""
        nonlocal msg
        keep, msg = msg, m
        try:
            return differs(ep)
        finally:
            msg = keep

    def differs_safely(ep, m: dict) -> list[str]:
        """`differs_at` on a message the agent's own play never compared (a screen the player is looking at, a state
        still resolving): a comparator exception there is a difference, never the run's end."""
        try:
            return differs_at(ep, m)
        except Exception as e:  # noqa: BLE001
            return [f"comparator exception ({type(e).__name__}: {e})"]

    def drained() -> dict | None:
        """The newest message already received and not yet read, or None (`Link.drain`)."""
        take = getattr(link, "drain", None)
        return take(None) if take is not None else None

    def poll(frames: int) -> dict | None:
        """One poll of the game on the recovery's paths (`await_reply`, `lost_run`, the pause loop while the agent is lost),
        ``frames`` after the last: the newest message read (`Link.drain`), or None once the game closed stdin.

        With a mod that answers at every settled decision (``wide``) the poll is a ``state`` command after ``frames`` of the
        agent's own clock (`Link.pace`): CommunicationMod answers a ``state`` in the frame it arrives
        (CommandExecutor.java:69-71, 192-194), where a ``wait`` is not always answered (`sts_bridge.recover`'s module docs:
        with the end turn queued never, yet the mod can write the state there, and only an answer can carry its reply).
        Such an answer is built whatever the game is doing, so it is not by itself the game's settled state: an adoption
        takes only the mod's own reply, which the mod attaches at a moment it calls settled, and compares the message
        that carried it (built in that frame); a message is otherwise taken as the game standing somewhere only when the
        replica, or one move from it, explains all of it and the mod calls it idle (the pause loop's rules, unchanged);
        `await_reply` polls on while the newest answer says the game is not ready (`recover.ready`). An answer that holds
        no state is asked for once more before it is believed (below). With an older mod: the
        ``wait`` of before (its replies come only where a ``wait`` is answered; `recover.may_report` keeps the autoplay
        paths from polling anywhere else)."""
        if not wide:
            link.send(f"wait {frames}")
            nxt = link.recv()
            return nxt if nxt is None else getattr(link, "drain", lambda m: m)(nxt)
        pace = getattr(link, "pace", time.sleep)
        take = getattr(link, "drain", lambda m: m)
        fps = max(1, job.get("fps", 60))
        pace(frames / fps)
        for again in (False, True):
            # What the game reported by itself meanwhile is read first (a reply it carried is kept: `Link.canons`), so
            # that the message read after the command is its answer, not an older one that would leave every later
            # answer one poll behind.
            drained()
            link.send("state")
            nxt = link.recv()
            nxt = nxt if nxt is None else take(nxt)
            if nxt is None or "game_state" in nxt or "error" in nxt or again:
                return nxt
            # An answer without a state: the run was left, or this is the one frame in which a beaten act's fade has
            # ended and the next act is not built yet (J:core/CardCrawlGame.java:716-718 sets the dungeon to null, the
            # next update builds the new one, :692-708). Asked once more a few frames on, and believed then (a run
            # reported as left closes the game's window on the human).
            pace(POLL_FRAMES / fps)
        return nxt

    def lost_frames() -> int:
        """The frames between two polls while the agent is lost: the pause loop's own pace while a request waits for its
        reply and the polls cost nothing to answer (``wide``: the reply rides the first answer built where the game
        stands still, so the human sees the network's pick again within a poll or two), else half a second."""
        return POLL_FRAMES if wide and recovery != "off" and rq.pending is not None else 30

    def lost_run(why: str, **extra) -> dict:
        """The agent can no longer follow a run the human holds: said on the panel and in the log, the evidence
        written as a divergence's (``divergence.json``, class ``advisor``), and the report returned only once the game
        shows the run's end or leaves the run. Until then the agent only polls: the game window is the human's, and
        launch closes it at the result."""
        rep = report(f"the agent lost track while you played: {why}", **{**extra, "class": "advisor"})
        asking = recovery != "off" and not rq.stopped
        link.log(f"advisor: lost track at decision {decision_index(sh)}: {why}. "
                 + ("The agent asks the game for its state (the recovery); play on" if asking else
                    "The network follows no further; play on, the run is reported when it ends"))
        adv.lost(why, ASKING if asking else None)
        if wide:
            recover_poll(msg, why)  # (asked at once: the reply rides the first poll's answer where the game stands still)
        while True:
            nxt = poll(lost_frames())
            if nxt is None:
                return rep
            if "error" in nxt or not nxt.get("in_game", True) or "game_state" not in nxt \
                    or nxt["game_state"].get("screen_type") == "GAME_OVER":
                return rep
            recover_poll(nxt, why)  # (the recovery: raises `_Adopted` once the shadow took the game's state)

    def fail(why: str, **extra) -> dict:
        """`report`, or under the human's hand `lost_run`: nothing closes the game on the human. Under autoplay with
        ``recover`` ``always``: `recover_autoplay` (the report, then the game's state adopted if it can be)."""
        if in_hand:
            return lost_run(why, **extra)
        return recover_autoplay(why, **extra) if recovery == "always" else report(why, **extra)

    # ---- the recovery (`sts_bridge.recover`; `_play`'s docs) ------------------------------------------------------
    def explained(m: dict) -> list[str]:
        """What the replica leaves different from the game's message ``m``: the pause loop's comparison (`differs_safely`
        and `advisor.extra_diffs`)."""
        return differs_safely(sh.replica, m) or extra_diffs(json.loads(sh.replica.state_json()), m)

    def adopt_reply(canon: dict, carrier: dict, newest: dict | None = None, held: bool = False,
                    hints: bool = True) -> tuple[str, list[str]]:
        """`recover.take` of the pending request's reply ``canon`` (``carrier``: the game's message that brought it), its
        outcome recorded (``recover.ndjson``) and returned: ``adopted`` (the replica then explains ``carrier``),
        ``repeat`` (adopted, but the very state the last adoption took: the game has not moved since, a failure in a
        row, `recover.Requests.repeats`), ``mismatch`` (adopted, but the game's message, or the replica's dump, differs
        from the adopted state: the shadow has changed and the agent is still lost), ``unsupported`` or ``failed``
        (nothing changed; also a repeat that would be the `recover.MAX_FAILURES`-th failure: no adoption, the asking
        stops). With a mod of version 21, at a kind it alone answers at, a ``failed``, a ``mismatch`` and a repeat are
        recorded but not counted, and the next request waits for another state of the game (``new_kind`` below). An adoption starts the trackers that knew the old shadow's game afresh (its hazards, its exhaust pile's
        order, its souls and piles, Match and Keep's board: the adopted state is the game's own) and notes where the
        adopted replica's own side values differ from the reply's (``extras_diffs``: a note, not a failure). Returned
        with the outcome: where the adopted replica leaves ``newest`` (the newest message read) different (the game moved
        on after it wrote its state; `resume`); under autoplay (not ``held``) that is a failure in a row, not an
        adoption that moved on (nobody moves the game there)."""
        nonlocal tracker, ethereal, soul, resets, tr, unsent_own
        p = rq.pending
        stay = explained(carrier)[:8]  # what the shadow as it stood left different: why it needed the game's state
        # (The env's episode over by a rule of its own, a cap or the stall rule, while a human plays on: an adoption makes
        # it live again, and the record says so.)
        ended = {"env_ended": True} if sh.done and sh.replica.kind != "TERMINAL" else {}
        # A reply at one of the kinds a mod of version 21 alone answers at (a shop, a reward screen, ...): a failure
        # there is not counted toward the stop, and is asked again only once the game shows another state
        # (`recover.Requests.outcome`'s ``uncounted``). At version 20's two moments the rule of before.
        new_kind = wide and not recover.narrow(carrier)
        repeat = rq.repeats(canon)
        if repeat and not new_kind and rq.failures + 1 >= recover.MAX_FAILURES:
            why = "the game stands at the state the last adoption took: adopting it again would not help"
            rq.outcome("failed", carrier, why=why, stay=stay, repeat=True, **recover.timings(canon))
            link.log(f"recover: request {p['seq']} at decision {p['decision']}: {why}")
            return "failed", []
        unsent = 1 if unsent_own else 0
        got = recover.take(sh, canon, fields_digest, p["seq"], unsent=unsent, hints=hints)
        times = recover.timings(canon)
        if got.outcome in ("unsupported", "failed"):
            rq.outcome(got.outcome, carrier, uncounted=new_kind, why=got.why, stay=stay,
                       **({"width": got.width} if got.width else {}), **ended, **times)
            link.log(f"recover: request {p['seq']} at decision {p['decision']}: {got.outcome}: {got.why}"
                     + (" (not counted: asked again once the game shows another state)"
                        if new_kind and got.outcome == "failed" else ""))
            return got.outcome, []
        rq.last_hash = canon.get("hash")
        opened.update(recover.STATIC_SCREENS.values())  # (the static screens' fields are the game's own from here)
        unsent_own = False
        sh.adoptions[-1]["why"] = p["why"]  # (lost, autoplay or adopt_every: the summary tells them apart)
        if unsent and taker is not None and taker.last(sh) is not None:
            taker.taken.pop()  # (the take at the decision whose action never reached the game: the agent chooses again)
        tracker, ethereal, soul, tr = HazardTracker(), EtherealOrder(), SoulRace(), Translator()
        resets = (PileResets("discard"), PileResets("exhaust"))
        diffs = [got.why] if got.outcome == "mismatch" else explained(carrier)
        event = "mismatch" if diffs else "adopted"
        try:  # (a note: the replica's own side values against the reply's, under the checks' tolerances)
            note, tolerated = recover.extras_diffs(got.extras, json.loads(sh.replica.extras_json()))
        except Exception as e:  # noqa: BLE001 - a note never fails the adoption
            note, tolerated = [{"path": "", "a": f"{type(e).__name__}: {e}"}], []
        floor = sh.replica_state()["run"]["floor"]
        moved = explained(newest) if event == "adopted" and newest is not None and newest is not carrier else []
        rq.outcome(event, carrier, repeat=repeat, failure=bool(moved) and not held, uncounted=new_kind,
                   approximate=got.approximate, width=got.width, stay=stay,
                   at=decision_index(sh), inputs=input_index(sh), kind=sh.replica.kind, floor=floor,
                   **({"diffs": diffs[:8]} if diffs else {}), **ended,
                   **({"extras_diffs": [{"path": d["path"], "mod": d.get("a"), "shadow": d.get("b")} for d in note[:20]]}
                      if note else {}), **({"tolerated": tolerated} if tolerated else {}), **times)
        link.log(f"recover: request {p['seq']}: the shadow adopted the game's state at decision {decision_index(sh)} "
                 f"({sh.replica.kind}, floor {floor})"
                 + (" again (the game has not moved since the last adoption)" if repeat else "")
                 + (" (the env's episode had ended by a rule of its own: live again)" if ended else "")
                 + (f"; not carried over: {', '.join(got.approximate)}" if got.approximate else "")
                 + (f"; but it does not explain the game's message: {diffs[:3]}" if diffs else ""))
        if sh.done and sh.replica.kind != "TERMINAL":
            # The adopted state ended the env's episode at once: the turn cap, which reads the fight's own turn (an
            # adoption restarts the env's decision and stall counts), so it holds to the fight's end: asked again once
            # the game has left the fight.
            rq.hold_fight(floor)
            rq.record(seq=p["seq"], event="ended_again", at=decision_index(sh), floor=floor)
            link.log(f"recover: the adopted state ends the env's episode at once (its turn cap): the agent asks again "
                     f"once the fight on floor {floor} is over")
        return ("repeat" if repeat and event == "adopted" else event), moved

    def resume(m: dict, moved: list[str], held: bool = False):
        """After an adoption: `_play`'s loop starts again (`_Adopted`) with ``m``, the newest message read, in hand; still
        lost (``lost``) when the adopted replica does not explain ``m`` (``moved``: `adopt_reply`'s; the game moved on
        after it wrote its state: a click, which the pause loop then explains by a move from the adopted decision, or
        not)."""
        if moved:
            rq.record(event="moved_on", at=decision_index(sh), sig=recover.sig(m), diffs=moved[:8])
            link.log(f"recover: the game moved on after it wrote its state ({moved[:2]}): the newest message is "
                     "explained from the adopted decision, or the agent stays lost")
            raise _Adopted(m, "the game moved on after it wrote its state", held)
        raise _Adopted(m, None, held)

    def recover_poll(m: dict, why: str, said: bool = True) -> None:
        """The recovery's step at each poll while the agent is lost in a run the human holds (``why``; ``m``: the poll's
        message, the newest read; ``said`` false: the loss was not said on the panel, a state unexplained at a screen the
        player may only be looking at, so nothing is said when the asking stops either): the reply to the pending
        request, once it came, taken (`adopt_reply`); while it has
        not, the same request sent again every `recover.RESEND_POLLS` polls (waiting is never a failure: the mod stays
        silent while no moment is dumpable); else a request when one is wanted (none pending; after an ``unsupported``
        reply only once the game shows another state; none after `recover.MAX_FAILURES` failures in a row). Raises
        `_Adopted` (``held``: the human's run) once the shadow adopted the game's state, with ``m``: still lost when the
        adopted state does not explain ``m`` (a mismatch, or a click after the game wrote its state, which the pause
        loop then explains by a move), so the env's auto chain is sent only against a message the shadow explains."""
        if rq is None or recovery == "off" or rq.stopped:
            return
        got = rq.reply()
        if got is None:
            if rq.pending is not None:
                rq.tick()
            elif rq.wants(m):
                rq.ask("lost", decision_index(sh), m, lost=why)
            return
        canon, carrier = got
        if not said and not (sh.done and sh.replica.kind != "TERMINAL") and not explained(carrier):
            # No loss was said, and the game wrote its state where the shadow stands (the look was over when the reply
            # was built; a newer message read with it is the pause loop's to explain by a move): nothing to adopt.
            rq.back_in_step()
            return
        outcome, moved = adopt_reply(canon, carrier, m, held=True)
        if outcome == "mismatch":
            raise _Adopted(m, "the state adopted does not explain the game's message", held=True)
        if outcome in ("adopted", "repeat"):
            resume(m, moved, held=True)
        if rq.stopped and adv is not None and said:
            adv.lost(why)  # (the asking stopped: the panel's last line says the network plays no more)

    waited = [0]  # the polls the last `await_reply` sent

    def await_reply(polls: int):
        """The pending request's reply and its message, polling the game (`poll` at POLL_FRAMES, the newest message
        taken as the game's last, the request sent again every `recover.RESEND_POLLS`) at most ``polls`` times; None when
        it did not come or the game left the run, and at once, without a poll, where the game's message shows a screen
        the mod writes no state at (`recover.may_report`, by the mod's version). Where the polls are ``state`` commands
        (`poll`) and the newest answer says the game is not ready (`recover.ready`: CommunicationMod will report the
        state it settles into by itself), up to `SETTLE_POLLS` more polls wait for a ready one, so that an answer built
        mid-change is not left as the game's last message (a key pressed during the polls: the human's first click);
        when none comes that is said (the log, a ``not_ready`` record) and the last ready message stays the game's."""
        nonlocal msg
        settled = msg  # the last message that said the game was ready (the one in hand is the agent's own decision's)
        waited[0] = 0  # the polls this wait sent (`probe`'s records)

        def polled() -> bool:
            """One more poll; whether its answer was a state of the run (then ``msg``)."""
            nonlocal msg, settled
            waited[0] += 1
            nxt = poll(POLL_FRAMES)
            if nxt is None or "error" in nxt or "game_state" not in nxt:
                return False
            msg = nxt
            if recover.ready(nxt):
                settled = nxt
            return True

        for _ in range(polls):
            got = rq.reply()
            if got is not None:
                return got
            if not recover.may_report(msg):
                # (Nobody moves the game here: at a screen the mod writes no state at, no reply can come; and an older
                # mod's poll is a `wait`, which is not always answered there: `recover.may_report`.)
                break
            rq.tick()
            if not polled():
                return rq.reply()
        got = rq.reply()
        if got is None and wide:
            for _ in range(SETTLE_POLLS):
                if recover.ready(msg) or not polled():
                    break
            got = rq.reply()
            if got is None and not recover.ready(msg):
                # Still not ready: said, and the agent plays on from the last message that was (while the newest says the
                # agent plays; one that says the human took the run is the pause loop's, which waits for an idle state).
                rq.record(event="not_ready", decision=decision_index(sh), polls=SETTLE_POLLS, sig=recover.sig(msg))
                link.log(f"recover: the game still says it is not ready after {SETTLE_POLLS} more polls at decision "
                         f"{decision_index(sh)}: no reply; the agent goes on from the last message that said it was ready")
                if autoplay(msg):
                    msg = settled
        return got

    def recover_autoplay(why: str, **extra) -> dict:
        """A divergence under autoplay with ``recover`` ``always``: the report (``divergence.json``, later ones numbered,
        as without it), then the game's state asked for and adopted (`_Adopted`: the run plays on from it); the report
        is the result when the env's episode is over (a cap or the stall rule ended it: under autoplay that stays a
        loss, the user's rule), the reply does not come, the state is outside the reader's scope (nobody plays: the game
        will not move on to another), the adoption does not explain the game, or `recover.MAX_FAILURES` failures came
        in a row (a repeat among them: the game standing where the last adoption took it, the agent's own step failing
        there again)."""
        rep = report(why, **extra)
        if sh.done:
            # (The env's episode over, by the run's end or a rule of its own: under autoplay that run stays what it was,
            # a cap's loss included, whatever the recovery's option: the user's rule.)
            return give_up(why, rep)
        link.log(f"recover: {why} at decision {decision_index(sh)} under autoplay: asking the game for its state")
        # (With a mod of version 21 a failure at one of its own kinds is not counted, so the stop would never come here:
        # no request while the game shows the state such a failure, or an ``unsupported`` reply, was about. Nobody plays
        # under autoplay: it will not show another.)
        while not rq.stopped and (not wide or rq.wants(msg)):
            rq.ask("autoplay", decision_index(sh), msg, lost=why)
            got = await_reply(RECOVER_POLLS)
            if got is None:
                rq.drop("no_reply")
                break
            outcome, moved = adopt_reply(*got, msg)
            if outcome in ("adopted", "repeat"):
                resume(msg, moved)
            if outcome != "failed":
                break
        return give_up(why, rep)

    def give_up(why: str, rep: dict) -> dict:
        """The report ``rep`` as the run's result, unless the human pressed the key during the agent's waits (the newest
        message says the human plays): then `lost_run`, which polls until the game's end (nothing closes the game on the
        human)."""
        return lost_run(why) if adv is not None and not autoplay(msg) else rep

    refused_at = [None]  # the decision whose refused command the game's state was last asked for (`refusal`)

    def refusal(x: str, cmd: str, kind: str, error: str | None = None) -> dict:
        """Under autoplay the game will not take the bridge's command ``cmd`` (engine input ``x`` at the replica's decision
        ``kind``, the replica not yet past it): its verb is not among the ``available_commands`` of the message the
        decision was made on (`translate.offered`; nothing is sent), or the game answered it with ``error`` (``msg`` is
        then the game's state asked for after it). Mostly the game hid or showed a button otherwise than the shadow,
        which CommunicationMod's message does not show but its commands do: a frame-timing race in the real game (issue
        #13: a boss relic whose ``onEquip`` opens a screen, Tiny House's reward screen, where on a fast frame the boss
        relic screen hid the overlay cancel button after Tiny House showed it, AbstractRelic.java:347-358,
        BossRelicSelectScreen.java:92-99; the engine models the order of a normal frame rate and stays as it is).

        **The resync** (its own switch, the job's ``refusal_resync``: launch's ``--refusal-resync``, on by default (the
        user's decision, 2026-12-11), `recover.REFUSAL_RESYNC`; the one exception under autoplay to the user's rule that a resync is
        automatic when a human plays and off by default under autoplay, whatever ``recover`` says): the game's state is
        asked for and adopted (`adopt_reply`) with its side values (the overlay's ``ui.cancel_hidden`` and
        ``ui.proceed_hidden``, which the engine's reader loads), and the decision is made again on it (`_Adopted`; the
        agent's own action that never reached the game is not counted, `Shadow.adopt`'s ``unsent``). Taken when the
        adopted replica no longer allows ``x`` (the game's state explains the refusal), or when it does but the game's
        newest message now offers the command (the message the decision was made on was older: one more round), at most
        once a decision (``refused_at``: a second refusal at the same decision stops, never a loop); recorded in
        ``resyncs`` (class ``refused``: the command, what the game offered, the side values that differed, ``retry``)
        and in ``recover.ndjson`` (a request ``refused``). Otherwise (the switch off, no wire, the asking stopped, no
        reply, an adoption that does not explain the game, a state that still allows ``x`` while the game still does not
        take it) the run stops with a report (class ``refused``, `refused_why`). Returns that report, or raises
        `_Adopted`."""
        d = decision_index(sh)
        floor = sh.replica_state()["run"]["floor"]
        offers = list(msg.get("available_commands") or [])
        said = refused_said(cmd, x, kind, floor, offers, error)

        def stop(reason: str) -> dict:
            why = refused_why(said, reason, cmd, floor, error, advisor=adv is not None)
            link.log(f"refused: {why}")
            rep = report(why, input=x, command=cmd, offers=offers, **({"error": error} if error is not None else {}),
                         **{"class": "refused"})
            return give_up(why, rep)

        if not refusal_on:
            return stop("the refusal's resync is off (--no-refusal-resync)")
        if rq is None:
            return stop("the shadow cannot take the game's state (no state from the bridge mod: agent.log says why)")
        if rq.stopped:
            return stop(f"the asking for the game's state has stopped this run ({recover.MAX_FAILURES} failures in a "
                        "row: recover.ndjson)")
        if refused_at[0] == d:
            return stop("the game's state, taken at this decision already, left a move the game refuses")
        refused_at[0] = d
        link.log(f"refused: {said}: asking the game for its state")
        before = json.loads(sh.replica.extras_json())
        if rq.pending is not None:
            rq.drop("superseded")
        while not rq.stopped and (not wide or rq.wants(msg)):
            rq.ask("refused", d, msg, lost=said, command=cmd)
            got = await_reply(RECOVER_POLLS)
            if got is None:
                rq.drop("no_reply")
                break
            outcome, moved = adopt_reply(*got, msg)
            if outcome == "mismatch":
                return stop("the game's state, adopted, does not explain the game's message")
            if outcome in ("adopted", "repeat"):
                if moved:
                    resume(msg, moved)  # (the game moved on after it wrote its state: a loss, as after any adoption)
                retry = x in sh.replica.legal
                if retry and not offered(cmd, msg.get("available_commands")):
                    return stop("the game's state, adopted, still allows that move and the game still does not take it: "
                                "no difference explains the refusal")
                changed = recover.diff_paths(before, json.loads(sh.replica.extras_json()), limit=12)
                sh.resyncs.append({
                    "class": "refused", "stream": None, "floor": floor, "input": input_index(sh), "decision": d,
                    "kind": kind, "engine_input": x, "command": cmd, "offers": offers, "retry": retry,
                    **({"error": error} if error is not None else {}),
                    "side_values": [{"path": c["path"], "shadow": c.get("a"), "game": c.get("b")} for c in changed],
                })
                link.log(f"resync refused: the shadow took the game's state at decision {decision_index(sh)} "
                         f"({sh.replica.kind}, floor {floor}; side values apart: "
                         f"{', '.join(c['path'] for c in changed) or 'none'}): the decision is made again, "
                         + (f"{x!r} still legal and {cmd!r} offered now (once more)" if retry else f"{x!r} no longer legal"))
                resume(msg, moved)
            if outcome != "failed":
                break
        return stop("the game's state did not come or could not be taken (recover.ndjson)"
                    + ("" if recover.may_report(msg) else ": the bridge mod writes none at this screen (version "
                       f"{recover.mod_version(msg)}; {recover.WIDE_MOD_VERSION} does: java/bridge-mod/build.sh)"))

    def probe(d: int, check: bool, adopt: bool) -> dict | None:
        """``--recover-check`` (``check``) and ``--recover-adopt-every`` (``adopt``) at decision ``d`` under autoplay, the
        shadow and the game in step: one request, its reply given ``probe_polls`` polls (`PROBE_POLLS`, or the job's
        ``recover_check_polls``; "no reply" after them, not an error). Each line of ``recover_check.ndjson`` says where
        the check stood (the shadow's decision ``kind``, the message's ``screen``, ``room`` and ``floor``), a line
        without a reply too (which kinds the mod did not answer at in time), and how many ``polls`` it took. The check
        compares the mod's state and side values with the replica's own (`recover.check_diffs`:
        ``draw_x`` rescaled and one float32 step tolerated, orphans apart, an absent key as null, the colorless pool's
        null) and writes a line of ``recover_check.ndjson``; the adoption takes the state (`adopt_reply`; `_Adopted`
        once taken). A report (a divergence) when an adopted state does not explain the game; else None."""
        seq = rq.ask("adopt_every" if adopt else "check", d, msg)
        got = await_reply(probe_polls)
        if got is None:
            rq.drop("no_reply" if not check else "check_no_reply")
            if check:
                at = msg.get("game_state") or {}  # (the newest message: where the game stood without an answer)
                rq.check_record(decision=d, seq=seq, replied=False, kind=sh.replica.kind, screen=at.get("screen_type"),
                                room=at.get("room_type"), floor=at.get("floor"), polls=waited[0])
            return None
        canon, carrier = got
        if check:
            found = recover.check_diffs(canon, sh.replica.state_json(), sh.replica.extras_json(), fields_digest,
                                        unopened=set(recover.STATIC_SCREENS.values()) - opened)
            if isinstance(found, str):
                rq.counts["check_failed"] += 1
                rq.check_record(decision=d, seq=seq, replied=True, kind=sh.replica.kind, polls=waited[0], failed=found)
                link.log(f"recover check at decision {d}: {found}")
            else:
                rq.counts["check_compared"] += 1
                rq.counts["check_differs"] += bool(found["n_diffs"])
                rq.counts["check_extras_differ"] += bool(found["n_extras_diffs"])
                rq.counts["check_draw_x_ulps"] += found["draw_x_ulps"]
                rq.counts["check_previous_action"] += found["previous_action"]
                rq.counts["check_dead_damage"] += found["dead_damage"]
                rq.counts["check_exhaust_order"] += found["exhaust_order"]
                rq.counts["check_stale_values"] += found["stale_values"]
                rq.counts["check_ritual_timer"] += found["ritual_timer"]
                rq.counts["check_campfire_timer"] += found["campfire_timer"]
                rq.counts["check_static_leftover"] += found["static_leftover"]
                for name in recover.REAL_TIME:  # (what is real time at the mod's kinds: `recover.check_diffs`)
                    rq.counts[f"check_{name}"] += found[name]
                at = carrier.get("game_state") or {}  # (where the game stood: the kinds a run's checks covered)
                rq.check_record(decision=d, seq=seq, replied=True, kind=sh.replica.kind, screen=at.get("screen_type"),
                                room=at.get("room_type"), floor=at.get("floor"), polls=waited[0], **found,
                                **recover.timings(canon))
                for what, n, first in (("state", found["n_diffs"], found["diffs"]),
                                       ("side values", found["n_extras_diffs"], found["extras_diffs"])):
                    if n:
                        link.log(f"recover check at decision {d} ({sh.replica.kind}): {n} paths of the {what} differ, "
                                 f"first {first[:3]}")
        if not adopt:
            rq.outcome("checked", carrier, **recover.timings(canon))
            return None
        outcome, moved = adopt_reply(canon, carrier, msg)
        if outcome in ("adopted", "repeat"):
            resume(msg, moved)
        if outcome == "mismatch":
            why = "the state adopted (--recover-adopt-every) does not explain the game's message"
            if adv is not None and not autoplay(msg):
                return lost_run(why, diffs=explained(carrier))  # (the key pressed during the probe's polls)
            return fail(why, diffs=explained(carrier))
        return None

    def before_auto(x: str, fresh: dict | None = None):
        """In a run the human holds, before the bridge sends the env's own next step ``x`` (the gold's claim, a forced
        END TURN): what the newest message already here says. None: the game stands where the step is for (or nothing
        newer came), so the bridge sends it; a message: the human made that very step first (it is theirs, nothing is
        sent); a string: something else was clicked first (why the agent cannot go on: the env has taken ``x``).
        ``fresh``: a message asked for just now, in place of what happens to be here (the first of the env's steps
        after an adoption under the human's hand: `_play`'s loop)."""
        m, polls = (fresh if fresh is not None else drained()), 0
        shown = (msg.get("game_state") or {}).get("screen_name")
        while m is not None and "game_state" in m and "error" not in m:
            if not differs_safely(sh.replica, m):
                return None
            post = sh.replica.copy()
            post.act(x)
            if not differs_safely(post, m):
                return m
            # A screen the player opened to look at something is waited on, as the pause loop waits on it.
            peek = m["game_state"].get("screen_name") in PEEK_SCREENS and m["game_state"].get("screen_name") != shown
            if idle(m) and not peek or polls >= LOST_POLLS:
                return f"a click landed before the bridge's own step {x!r}"
            polls += not peek  # a click still resolves: its state comes with a later message
            link.send(f"wait {POLL_FRAMES}")
            m = link.recv()
            m = m if m is None else getattr(link, "drain", lambda n: n)(m)
        return None

    def state_message() -> dict | None:
        """The game's state after a reply that held none (a refused command): asked for, the newest taken."""
        for _ in range(20):
            link.send("state")
            m = link.recv()
            if m is None:
                return None
            m = getattr(link, "drain", lambda n: n)(m)
            if "game_state" in m and "error" not in m:
                return m
        return None

    def advise(relost: str | None = None):
        """The human's decision (`_play`'s docs). Returns None when the agent plays this decision (autoplay is on, or
        came back on: ``msg`` is then the game's latest), the human's moves as a list of ``(action, masked, x,
        message, override, note)`` (env action ``action``, taken unmasked when ``masked``, the engine input ``x`` it
        applies, in place of its own under ``override``, the game's message after it, and a line for the log panel
        where the choice was not the network's; two when two clicks came as one report, the first's message then
        None), or a report (the game left the run). ``relost`` (why): the agent starts lost here (an adoption that did
        not explain the game's message); while lost, each poll is the recovery's (`recover_poll`: `_Adopted` once the
        shadow took the game's state)."""
        nonlocal msg
        if autoplay(msg) and relost is None:
            adv.mode(True)
            return None
        kind, eng = sh.replica.kind, sh.replica_state()
        open_moves = moves(sh, eng)
        cands = [(a, x) for a, x, masked, override in open_moves if not masked and not override]

        def command(x: str) -> str | None:
            try:  # (a copy: Match and Keep's translator remembers its flips)
                return ethereal.grid_pick(x, eng, gs) or copy.deepcopy(tr).command(x, kind, eng, gs, sh.replica.legal)
            except Exception:  # noqa: BLE001 - no command, no mark
                return None

        def unexplained(ep, m: dict) -> list[str]:
            """What engine episode ``ep`` leaves different from the game's message ``m`` (none: it explains it)."""
            return differs_safely(ep, m) or extra_diffs(json.loads(ep.state_json()), m)

        # The game's state at this decision: the message in hand when it is the replica's (after a human's last input
        # the settle may have left a later one: a click already made, which the loop below explains), else the first
        # one that is. The recommendation and what a message says of a click (`hinted`) are read against it.
        gs = msg["game_state"] if relost is None and not unexplained(sh.replica, msg) else None
        if gs is not None:
            adv.recommend(sh, msg, kind, cands, command, eng)
        elif relost is not None:
            adv.lost(relost, ASKING if recovery != "off" and not rq.stopped else None)
        else:
            adv.mode(False)
        strange, lost, first, searched = (LOST_POLLS, relost, msg, None) if relost is not None else (0, None, None, None)
        while True:
            if lost is None:
                # (In step: a ``wait``, whose answer CommunicationMod builds once the game stands still by its own tests:
                # the rules below take an idle message no move explains for a loss.)
                link.send(f"wait {POLL_FRAMES}")
                nxt = link.recv()
                nxt = nxt if nxt is None else getattr(link, "drain", lambda m: m)(nxt)
            else:
                nxt = poll(lost_frames())  # (lost: the recovery's poll, which a mod of version 21 always answers)
            if nxt is None:
                return report("the game closed stdin")
            if "error" in nxt or not nxt.get("in_game", True) or "game_state" not in nxt:
                # `wait` refused or the run left (the main menu): nothing more to follow.
                return report("the game left the run while you played" + (f" (the agent had lost track: {lost})" if lost else ""),
                              **{"class": "manual"})
            if not unexplained(sh.replica, nxt):  # the game stands at this decision
                strange = 0
                msg = nxt
                if wide and rq.pending is not None and lost is None:
                    rq.back_in_step()  # (a request sent at a screen the player was only looking at: dropped)
                if lost is not None or gs is None:
                    if lost is not None:
                        link.log(f"advisor: back in step with the game at decision {decision_index(sh)}")
                        if rq is not None:
                            rq.back_in_step()
                    lost, gs = None, nxt["game_state"]
                    adv.recommend(sh, msg, kind, cands, command, eng)
                gs = nxt["game_state"]
                if autoplay(nxt):
                    # A reply still on its way (a poll's, after a state the game reported by itself) would be read as
                    # the answer to autoplay's first command: wait it out, and look again at what the game shows.
                    if getattr(link, "drain", None) is not None:
                        time.sleep(2.5 * POLL_FRAMES / max(1, job.get("fps", 60)))
                        late = drained()
                        if late is not None and ("game_state" not in late or "error" in late
                                                 or unexplained(sh.replica, late) or not autoplay(late)):
                            continue  # (a click, or the key again: the next poll sorts it out)
                        msg = late or msg
                    adv.mode(True)
                    link.log(f"advisor: autoplay on at decision {decision_index(sh)} (floor {eng['run']['floor']})")
                    return None
                continue
            if not idle(nxt):
                continue  # a click still resolves: its state comes with a later message
            found, drifted = [], []
            # What the message says of the click itself narrows the moves (which of several identical cards); when it
            # leaves none, every move is tried on the state alone.
            before = gs  # (None until a message was this decision's: no hand to read a play against)
            for a, x, masked, override in [m for m in open_moves if hinted(m[1], nxt, before)] or open_moves:
                ep = sh.replica.copy()
                try:
                    ep.act(x)
                    d = unexplained(ep, nxt)
                except Exception:  # noqa: BLE001 - an input the copy or the comparator refuses explains nothing
                    continue
                if not d:
                    found.append((a, masked, x, nxt, override))
                elif rng_only(d, HAZARD_STREAMS.get(copy.deepcopy(tracker).check(kind, eng, x), frozenset())):
                    drifted.append((a, masked, x, nxt, override))  # (a frame-time hazard's stream alone: resynced below)
            found = found or (drifted if len(drifted) == 1 else [])
            if found:
                top = adv.rec["top"] if adv.rec else None
                # The network's own moves first, its choice before all.
                found.sort(key=lambda f: (f[4], f[1], f[0] != top))
                if len(found) > 1:
                    # Several moves explain the message: one move unless their states differ, which the comparator
                    # then cannot see (recorded in advisor_ambiguous.ndjson: the shadow follows the first; so far two
                    # copies of a card selected in a grid, and two plays that both end a fight under an older mod).
                    ends = []
                    for f in found[:2]:
                        ep = sh.replica.copy()
                        ep.act(f[2])
                        ends.append(json.loads(ep.state_json()))
                    if not same_state(*ends):
                        with open(out / "advisor_ambiguous.ndjson", "a") as f:
                            f.write(json.dumps({"decision": decision_index(sh), "kind": kind, "floor": eng["run"]["floor"],
                                                "moves": [m[2] for m in found], "followed": found[0][2]}) + "\n")
            else:
                # Two clicks in one report: tried once per state the game shows (its playtime apart).
                sig = json.dumps({k: v for k, v in nxt["game_state"].items() if k != "playtime"}, sort_keys=True)
                if sig != searched:
                    searched = sig
                    pair = two_steps(sh, lambda ep, x1, x2: hinted_pair(x1, x2, nxt, before) and not unexplained(ep, nxt),
                                     open_moves) or two_steps(sh, lambda ep, x1, x2: not unexplained(ep, nxt), open_moves)
                    if pair:
                        (a1, x1, m1, o1), (a2, x2, m2, o2) = pair
                        found = [(a1, m1, x1, None, o1), (a2, m2, x2, nxt, o2)]
            if found:
                if rq is not None:
                    rq.back_in_step()  # (followed again by a move: a reply on its way dropped, the failures start again)
                steps_ = found if found[0][3] is None else found[:1]
                from .hud import describe

                # Out of a fight, a choice of the human's that is not the network's is said in the log panel's row; on
                # the map, which has no row of its own, with the node the human took.
                rec, note = adv.rec, None
                label = describe(steps_[0][2], kind, gs, eng) if gs is not None else None
                if rec and rec["options"] and rec["top"] != steps_[0][0] and eng["room"]["phase"] != "COMBAT":
                    note = [["Network: ", "dim"], [rec["options"][0]["label"], "adv"], [f" {pct(rec['options'][0]['p'])}", "dim"]]
                    if kind == "MAP" and label:
                        note = [[label, "gold"], [". ", "text"]] + note
                for n, (a, masked, x, _, override) in enumerate(steps_):
                    adv.played(a, x, label if n == 0 else None)
                    if masked:
                        link.log(f"advisor: you played {x!r} at decision {decision_index(sh)} (floor {eng['run']['floor']}), "
                                 "a move the network's rules leave out: followed")
                return [(*f, note if n == 0 else None) for n, f in enumerate(steps_)]
            if nxt["game_state"].get("screen_type") == "GAME_OVER" and lost is not None:
                return report(f"the run ended in the game after the agent lost track: {lost}", **{"class": "advisor"})
            if lost is not None:
                # (Only for a message no move explains: the recovery; raises `_Adopted` once the shadow took the game's
                # state.)
                recover_poll(nxt, lost)
            elif wide and recovery != "off" and strange >= LOST_POLLS \
                    and nxt["game_state"].get("screen_name") in PEEK_ASK and (rq.pending is not None or recover.may_report(nxt)):
                # A state no move explains, for as long as a loss takes, at a screen the player may only be looking at
                # (`PEEK_SCREENS`: no loss is said there). At the two of them that can be the game's own decision
                # (`PEEK_ASK`: a card reward whose cards are not the shadow's, the map between rooms) the mod is asked
                # all the same, and says which it is: over a waiting screen it stays silent (the request is dropped
                # when the game is explained again, and a reply built where the shadow stands is dropped too:
                # `recover_poll`); at a decision of its own it answers, and the shadow resumes there with the
                # network's pick. At a deck, pile or settings view nothing is asked.
                recover_poll(nxt, PEEKED, said=False)
            strange += 1
            if strange == 1:
                first = nxt  # the first state no input explained: the repro's evidence
            if lost is None and strange >= LOST_POLLS and nxt["game_state"].get("screen_name") not in PEEK_SCREENS:
                lost = "the game shows a state the agent cannot explain"
                asking = recovery != "off" and not rq.stopped
                link.log(f"advisor: lost track at decision {decision_index(sh)} (floor {eng['run']['floor']}): {lost}. "
                         + ("The agent asks the game for its state (the recovery); play on" if asking else
                            "The network follows no further; play on, the run is reported when it ends"))
                adv.lost(lost, ASKING if asking else None)
                tried = {}
                for _, x, _, _ in open_moves:  # what each move would have left different: the repro's evidence
                    ep = sh.replica.copy()
                    try:
                        ep.act(x)
                        tried[x] = unexplained(ep, first)[:8]
                    except Exception as e:  # noqa: BLE001
                        tried[x] = [f"{type(e).__name__}: {e}"]
                (out / "advisor_lost.json").write_text(json.dumps({
                    "why": lost, "decision": decision_index(sh), "kind": kind, "moves": open_moves,
                    "stay": unexplained(sh.replica, first)[:8], "tried": tried, "actions": sh.actions,
                    "unmasked": {str(k): v for k, v in sh.unmasked.items()}, "game_message": first, "latest_message": nxt,
                    "engine_state": eng}, indent=1) + "\n")
                if wide:
                    recover_poll(nxt, lost)  # (asked at once: the reply rides the next poll's answer)

    def attach_adopt():
        """A resumed run's start (the job's ``attach``): the game stands in the run its save loaded, and the shadow (built
        at the seed's Neow) adopts its state through the recovery's wire (`adopt_reply`): one request, sent again as
        the recovery sends one (`recover.Requests`), polled by ``state`` (`poll`), the first reply the reader takes
        adopted. Returns ``(why, moved)`` once adopted (``why``: the agent is still lost there, the game having moved on
        after it wrote its state, as after a recovery), or the run's result when it cannot join: a state the reader
        refuses (an event's dialog the reader does not rebuild yet, `UNREADABLE`) while nobody holds the run (autoplay since the load: no one
        will play it), no reply under autoplay within `ATTACH_POLLS` polls, `recover.MAX_FAILURES` failures in a row,
        an adoption that does not explain the game, or the game leaving the run. While a human holds the run (the
        advisor's key, ``--advise``) a refused state is waited out: they play it, the request goes again once the game
        shows another state, and the bot joins at the first decision the reader takes; and a give-up (the failures, the
        mismatch) is returned only once their run ends (`given_up`)."""
        nonlocal msg
        polls, said = 0, None
        human = adv is not None and not autoplay(msg)  # a human has held the run since the load

        def given_up(rep: dict) -> dict:
            """The attach given up (``rep``, the run's result): returned at once while nobody holds the run; under a
            human's hand, as `lost_run` does, said in the log and on the panel and returned only once the game shows the
            run's end, leaves the run or closes stdin (launch closes the game at the result: never on the human). Only
            polls meanwhile: no request for the game's state."""
            if not human:
                return rep
            link.log(f"attach: the bot cannot join this run ({rep.get('why')}): play on, the run is reported when it ends")
            adv.lost(str(rep.get("why")), "The bot cannot join this run: play on")
            while True:
                nxt = poll(30)
                if nxt is None or "error" in nxt or not nxt.get("in_game", True) or "game_state" not in nxt \
                        or nxt["game_state"].get("screen_type") == "GAME_OVER":
                    return rep
        while True:
            got = rq.reply()
            if got is not None:
                canon, carrier = got
                held = adv is not None and not autoplay(msg)
                # (No hints: the shadow's replica stands at the seed's Neow, no witness of the save's history.)
                outcome, moved = adopt_reply(canon, carrier, msg, held=held, hints=False)
                if outcome in ("adopted", "repeat"):
                    return ("the game moved on after it wrote its state" if moved else None), moved
                if outcome == "mismatch":
                    return given_up(report("the state adopted at the resumed run's start does not explain the game's "
                                           "message", diffs=explained(carrier), **{"class": "attach"}))
                if outcome == "unsupported":
                    at = carrier.get("game_state") or {}
                    where = f"{at.get('screen_type')} in the {at.get('room_type')}"
                    if not human:
                        rq.record(event="attach_unreadable", where=where)
                        link.log(f"attach: {UNREADABLE.format(where=where)}")
                        return {"ok": False, "class": "attach", "why": UNREADABLE.format(where=where), **rq.result(sh)}
                    if said != where:
                        said = where
                        link.log(f"attach: the game shows {where}, which the bot cannot read yet: waiting while you "
                                 "play; the bot takes over at the next decision it can read")
                        adv.mode(False, [[["Joining the resumed run", "bad"]], [[f"The bot cannot read this screen yet ({where})", "dim"]],
                                         [["Play it (P gives it to you): the bot takes over at the next decision it can read", "dim"]]])
            if rq.stopped:
                return given_up({"ok": False, "class": "attach", "why": f"the game's state could not be adopted "
                                 f"({recover.MAX_FAILURES} failures in a row: recover.ndjson)", **rq.result(sh)})
            if got is None and rq.pending is not None:
                rq.tick()
            elif rq.pending is None and rq.wants(msg):
                rq.ask("attach", decision_index(sh), msg)
            if not human and polls >= ATTACH_POLLS:
                at = msg.get("game_state") or {}
                return {"ok": False, "class": "attach",
                        "why": f"no state of the game the shadow could adopt within {ATTACH_POLLS} polls at {at.get('screen_type')} "
                               f"in the {at.get('room_type')} (floor {at.get('floor')}): recover.ndjson says why", **rq.result(sh)}
            nxt = poll(POLL_FRAMES)
            polls += 1
            if nxt is None:
                return {"ok": False, "class": "attach", "why": "the game closed stdin before the bot joined the resumed run"}
            if "error" in nxt or "game_state" not in nxt:
                if not nxt.get("in_game", True):
                    return {"ok": False, "class": "manual", "why": "the game left the run before the bot joined it"}
                continue
            msg = nxt
            if msg["game_state"].get("screen_type") == "GAME_OVER":
                return {"ok": False, "class": "manual", "why": "the run ended in the game before the bot joined it"}
            human = human or (adv is not None and not autoplay(msg))

    joined = None
    if attach:
        joined = attach_adopt()
        if isinstance(joined, dict):
            return joined
    else:
        try:
            diffs, waits = settled_diffs()
        except Exception:
            return report("comparator exception at the run's start", trace=traceback.format_exc())
        if diffs:
            return report("divergence at the run's start", diffs=diffs, waits=waits)
    tr = Translator()
    saw_screens(sh.replica_state()["ui"])
    pending = sh.take_inputs()
    took = None  # the free kill the bridge took at the last decision (its first input's step says so)
    searched = None  # the search at the last decision (its first input's step says so)
    humans: list = []  # the human's moves not yet taken (`advise`)
    # The human's move whose input is the next: (its input, the game's message after it or None, how the env took it).
    human = None
    # The inputs in hand are a human's action's (their own input and the env's auto-steps behind it): whatever goes
    # wrong then is the pause loop's to explain or `lost_run`'s to say, never a report that closes the game (`fail`).
    in_hand = False
    tracked = -1  # the decision the W display was last told of
    w_last = (-1, None)  # that decision and its point (`wtrack.decision`), for the performer's gate
    relost = None  # why the agent is still lost after an adoption that did not explain the game (`_Adopted`)
    confirm_auto = False  # the next step of the env's own is the first after an adoption under the human's hand
    probed = -1  # the decision of the last request under autoplay (`probe`: once a decision)
    if joined is not None:
        # The resumed run joined (`attach_adopt`): the loop starts at the adopted decision as after any adoption (its
        # `_Adopted` branch below): the env's auto chain there sent and checked, by the human's rules while a human
        # holds the run.
        relost = joined[0]
        in_hand = adv is not None and not autoplay(msg)
        confirm_auto = wide and in_hand and bool(pending)
        action_start = None
        if adv is not None:
            adv.found()
        st = sh.replica_state()
        link.log(f"attach: the shadow joined the resumed run at floor {st['run']['floor']} ({sh.replica.kind}), act "
                 f"{st['run']['act']}" + (f", the env's auto chain to send: {pending}" if pending else "")
                 + (f"; still lost: {relost}" if relost else ""))
    while True:
        try:
            if relost is not None and (pending or not in_hand):
                # Still lost after an adoption, with the env's auto chain to send or nobody's hand to wait on: as any
                # other loss (the auto chain is not sent to a game the shadow does not explain): `fail` is `lost_run` in
                # the human's hand (``held`` makes every adoption out of their loss so), else the report (nobody plays).
                why, relost = relost, None
                return fail(why)
            i = 0
            while i < len(pending):
                x = pending[i]
                i += 1
                by_human, (human_x, after_human, human_how, note), human = human is not None, human or (None,) * 4, None
                if by_human and x != human_x:
                    return fail(f"the env's input {x!r} is not the human's {human_x!r}", input=x)
                kind = sh.replica.kind
                if x not in sh.replica.legal:
                    return fail(f"the env's input {x!r} is not legal on the replica", input=x)
                if in_hand and not by_human:
                    fresh = None
                    if confirm_auto:
                        # The env's first step of its own after an adoption under the human's hand. In step such a step
                        # goes out as its screen opens; here the human has stood at that screen for seconds, clicking,
                        # and the adopted state is as old as the load took: one `state` round trip (answered in its
                        # frame) says what the game shows now, and the step is sent only against a message the adopted
                        # shadow explains (`before_auto`: their own click of that very step is theirs, any other is a
                        # loss as at any time, and nothing is sent).
                        confirm_auto = False
                        fresh = poll(0)
                        if fresh is None:
                            return report("the game closed stdin", input=x)
                    first = before_auto(x, fresh)
                    if isinstance(first, str):
                        return lost_run(first, input=x)
                    if first is not None:  # the human made the env's own next step themselves
                        by_human, after_human, human_how, note = True, first, "auto", None
                eng = sh.replica_state()
                h = tracker.check(kind, eng, x)
                hazard_at = {"floor": eng["run"]["floor"], "input": input_index(sh)}
                n_hazards = len(hazards)  # (a command the game refuses before it is sent leaves no hazard: `refusal`)
                if h and h not in AFTER_HAZARDS:
                    hazards.append({"hazard": h, **hazard_at})
                if full and not by_human and enters_beyond_event(kind, eng, x, msg) and not portal_open(msg):
                    floor = msg["game_state"].get("floor")
                    msg, waited = hold_for_portal(link, msg, t_run, job.get("fps", 60))
                    portal_wait += waited
                    if msg is None:
                        return report("the game closed stdin", input=x)
                    if "error" in msg:
                        return fail(f"the game refused `wait` during Secret Portal's hold: {msg['error']}", input=x)
                    if left_floor(msg, floor):
                        # Not a divergence: someone played on in the game window (classify would call
                        # an Act-3 event room under the gate `secret_portal`).
                        return fail("the game left the map during Secret Portal's hold (a click in the game window?)",
                                    input=x, portal_wait=round(portal_wait, 1), **{"class": "manual"})
                held = 0.0
                for r in resets:
                    r.observe(msg, getattr(link, "t_recv", None))
                    if not by_human and r.pulls(eng, kind, x):
                        msg, more = r.hold(link, msg, job.get("fps", 60), getattr(link, "t_recv", None))
                        held = round(held + more, 2)
                        if msg is None:
                            return report("the game closed stdin", input=x)
                        if "error" in msg:
                            return fail(f"the game refused `wait` while {r.label} waited for the {r.name} pile's {r.things}: "
                                        f"{msg['error']}", input=x)
                try:
                    cmd = ethereal.grid_pick(x, eng, msg["game_state"]) or tr.command(x, kind, eng, msg["game_state"], sh.replica.legal)
                except Unsupported as e:
                    if not by_human:
                        return fail(f"untranslatable input {x!r}: {e}", input=x)
                    cmd = "(click)"  # nothing is sent for the human's input
                except Exception:
                    if not by_human:
                        return fail(f"translator exception at {x!r}", input=x, trace=traceback.format_exc())
                    cmd = "(click)"
                if not by_human and not in_hand and not offered(cmd, msg.get("available_commands")):
                    # The game does not offer the command's verb where it stands (`refusal`: a button it shows otherwise
                    # than the shadow): nothing is sent; the game's state is taken and the decision made again, or the run
                    # stops saying so. (Under the human's hand a refusal is the pause loop's, as ever.)
                    del hazards[n_hazards:]
                    return refusal(x, cmd, kind)
                if job.get("pause") and perf is None and not by_human and \
                        (kind in ("CARD_CHOICE", "CARD_REWARD") or x.startswith("potion")):
                    # For a watcher: hold card choice screens (and potions) on screen a moment.
                    link.log(f"pausing {job['pause']} s before {cmd!r} at {kind}")
                    time.sleep(float(job["pause"]))
                # The replica before a Courier restock: its resync replays the purchase from here.
                courier = (sh.replica.copy(), x) if courier_purchase(kind, eng, x) else None
                # The replica before the pick or skip of a Discovery screen: `discovery_replay` replays the
                # input from here. Only for the env's own action (the env stood at this decision, where
                # the replay sets its stream: after the actions before this one).
                replay = {"pre": sh.replica.copy(), "x": x, "at": len(sh.actions) - 1, "before": eng} \
                    if h == "discovery" and discovery_closes(x) and sh.replica.step == action_start else None
                # The replica before an input of a fight: `tail_cut_resync` replays the input from here
                # when it ends the fight and the states then differ.
                tail = {"pre": sh.replica.copy(), "x": x, "at": len(sh.actions) - 1} \
                    if sh.actions and eng["room"]["phase"] == "COMBAT" and not basically_dead(eng) else None
                soul.before(eng, msg, getattr(link, "t_recv", None))
                shown = msg.get("game_state")  # the game's state the command (or the click) was made at
                # (The network's action's own input, not an env auto-step behind it: `discovery_replay`'s same test.)
                own_input = not by_human and action_start is not None and sh.replica.step == action_start
                if by_human:
                    # The human's click: nothing to send. The game's message after it is here already; the first of two
                    # clicks reported as one state has none (``unseen``: nothing to compare until the second's).
                    unseen = after_human is None
                    msg = msg if unseen else after_human
                else:
                    unseen = False
                    link.send(cmd)
                    pace.sent()
                    msg = link.recv()
                    if msg is None:
                        return report("the game closed stdin", input=x, command=cmd)
                refused = None
                if in_hand and "error" in msg:
                    # The bridge's own step refused under the human's hand (they clicked it first and the game was busy
                    # with it): the game's state says whether it is where the step leads.
                    refused = msg["error"]
                    msg = state_message()
                    if msg is None:
                        return report("the game closed stdin", input=x, command=cmd)
                elif not by_human and "error" in msg:
                    # Under autoplay the game refused a command it offered (CommunicationMod checks its verb, and a choice's
                    # index or a card's target, as the command arrives): the replica stays before it, and `refusal` takes
                    # the game's state and decides again, or stops saying so.
                    error = msg["error"]
                    del hazards[n_hazards:]
                    msg = state_message()
                    if msg is None:
                        return report("the game closed stdin", input=x, command=cmd, error=error)
                    return refusal(x, cmd, kind, error)
                sh.replica.act(x)
                if "error" not in msg and refused is None:
                    unsent_own = False  # (the game took the input: the agent's own action, if it was, reached the game)
                if h in AFTER_HAZARDS:
                    # Known only once the input has run: the Darkling group died in that turn.
                    h = h if tracker.confirm(h, sh.replica_state()) else None
                    if h:
                        hazards.append({"hazard": h, **hazard_at})
                        link.log(f"hazard {h} at input {hazard_at['input']}: the fight ended in the "
                                 "monsters' turn with a half-dead Darkling's turn queued")
                ended = sh.replica_state()
                saw_screens(ended["ui"])
                if tail is not None and not basically_dead(ended):
                    tail = None  # the fight goes on: nothing was cut
                if replay is not None:
                    replay["trackers"] = (dict(vars(soul)), dict(vars(ethereal)))  # before the input's end
                soul.after(eng, ended)
                stale = ethereal_end(ethereal, eng, ended, input_index(sh), hazards, link)
                if replay is not None:
                    replay["stale"] = stale  # that end's hazard: a replay's end replaces it
                tip = full and at_tip(msg) and sh.replica.kind != "TERMINAL"
                if tip:
                    # The engine went through Calling Bell's tip inside the input (TIP_GOT_IT).
                    link.log(f"Calling Bell's tip after {cmd!r}: clicking its button")
                    msg = dismiss_tip(link, msg, proceed_again=x == "confirm")
                    if msg is None:
                        return report("the game closed stdin", input=x, command=cmd)
                rebuilds, courier_failed, soul_failed, replay_failed, tail_failed = sh.rebuilds, None, None, None, None
                # Under the human's hand the last input of an action that goes on settles for a few polls only: what then
                # differs is a click already made, which the pause loop explains.
                last = i >= len(pending) and sh.replica.kind != "TERMINAL"
                try:
                    tr.after(kind, sh.replica_state(), sh.replica.kind)
                    diffs, waits = ([], 0) if unseen else \
                        settled_diffs(h, courier, replay, tail, hand=(HAND_WAITS if last else LOST_POLLS) if in_hand else 0)
                except Exception:
                    return fail(f"comparator exception after {x!r}", input=x, command=cmd, trace=traceback.format_exc())
                if replay_failed is not None and diffs:
                    link.log(f"discovery replay at input {input_index(sh)}: {replay_failed}: no resync")
                if tail_failed is not None and diffs:
                    link.log(f"tail cut at input {input_index(sh)}: {tail_failed}: no resync")
                step = {"i": input_index(sh), "kind": kind, "input": x, "command": cmd,
                        "next": sh.replica.kind, "hash": sh.replica.hash, "waits": waits}
                if tip:
                    step["tip"] = True
                if by_human:
                    # "own" (the network's own action), "masked" or "copy" (`advisor.moves`), "auto" (the env's auto-step,
                    # clicked before the bridge sent it).
                    step["human"] = human_how
                    if unseen:
                        step["unseen"] = True  # the first of two clicks reported as one state: nothing was compared
                if refused is not None:
                    step["refused"] = True
                if in_hand and diffs:
                    step["unsettled"] = True  # (the pause loop's to explain, or the agent lost track)
                if held:
                    step["soul_hold"] = held
                if took is not None:
                    step["free_kill_taken"] = {"chosen": took["chosen"], "took": took["took"]}
                    took = None
                if searched is not None:
                    step["search"] = searched
                    searched = None
                steps.write(json.dumps(step) + "\n")
                if perf is not None:
                    # (Settled and compared: the director's "the game has caught up" for this input.)
                    perf.stepped(step, msg, own=own_input)
                if recent is not None:
                    try:  # (the log panel is for reading: never the run's problem)
                        recent.command(cmd, shown, note)
                        if not unseen:
                            recent.state(msg)
                        if recent.changed:
                            adv.rooms(recent.rows(_floor_wins(wtrack)))
                    except Exception:  # noqa: BLE001
                        link.log("log panel off: " + traceback.format_exc())
                        recent = None
                if "error" in msg:
                    # (The input's own command refused is `refusal`'s, before the replica took it; an error here answered
                    # a later command of the bridge's: Calling Bell's tip click, a settle's ``wait``.)
                    return fail(f"the game refused {cmd!r}: {msg['error']}", input=x, command=cmd, diffs=diffs)
                if diffs and in_hand and last:
                    diffs = []  # (`advise` reads the message against the replica itself)
                if diffs:
                    soul_only = soul_failed and all(d.startswith("card cost") for d in diffs)
                    why = f"divergence: The Courier's restock not resynced: {courier_failed}" if courier_failed else \
                        f"divergence: a soul race not repaired: {soul_failed}" if soul_only else \
                        f"the game refused the bridge's own step {cmd!r} ({refused}) and shows another state" if refused else \
                        "divergence"
                    return fail(why, input=x, command=cmd, diffs=diffs, waits=waits,
                                **({"replay": replay_failed} if replay_failed is not None else {}),
                                **({"tail_cut": tail_failed} if tail_failed is not None else {}))
                if sh.rebuilds != rebuilds:
                    # A Courier resync, a Discovery replay or a tail cut rebuilt the env: the inputs past the replica's
                    # are the new env's.
                    pending, i = sh.take_inputs(), 0
            # The env (the policy's view) and the replica must be the same game: after a resync with
            # the env ahead, an env input that drew the stream would make them differ.
            apart = [n for n, v in sh.env_rng().items() if list(v) != sh.replica_state()["rng"][n]]
            eu, ru = sh.env.unseeded(), sh.replica.unseeded()
            if (eu["count"], eu["overrides"]) != (ru["count"], ru["overrides"]):
                apart.append("logicUnseeded")  # the Courier's draws and overrides (a resync's rebuild of the env)
            if apart:
                return fail("the env's RNG streams differ from the replica's (an env input past a resync drew them)",
                            streams=apart)
            if in_hand and sh.done and sh.replica.kind != "TERMINAL":
                # The env's own end (a cap, the stall rule) while the game goes on: no result that would close the game.
                return lost_run("the env ended its episode by a rule of its own (a cap or the stall rule) while the game goes on")
            if sh.replica.kind == "TERMINAL" or sh.done:
                st = sh.replica_state()
                result = {"ok": True,
                          "outcome": sh.replica.outcome if sh.replica.kind == "TERMINAL" else "TRUNCATED",
                          "decisions": decision_index(sh), "inputs": input_index(sh),
                          "floor": st["run"]["floor"], "hp": st["player"]["hp"], "predicted": predicted,
                          "hazards": hazards, "resyncs": sh.resyncs}
                if sh.character != "ironclad":
                    result["character"] = sh.character
                if rq is not None:
                    result.update(rq.result(sh, bool(check_every)))
                if taker is not None:
                    result["free_kills_taken"] = taker.finish(sh)
                if full:
                    result.update(act=st["run"]["act"], portal_wait=round(portal_wait, 1), mod=mod.get("version", 1),
                                  portal_open=bool(mod.get("portal_open")))
                if final_act:
                    from .shadow import heart_killed

                    result.update(final_act=True, keys=_keys_held(st),
                                  heart_killed=result["outcome"] == "VICTORY" and heart_killed(st))
                return result
            if wtrack is not None and tracked != decision_index(sh):
                point = wtrack.decision(sh)  # (a map selection screen's W, a turn start's V; reads the shadow only, never raises)
                tracked = decision_index(sh)  # (once a decision: the key pressed while the agent thought comes back here)
                w_last = (tracked, point)  # (the performer's: this decision's win estimate, if it has one)
                if point is not None and point.get("kind") == "map" and recent is not None and adv is not None:
                    try:  # (the floor just left has its win probability now: the log panel tells it)
                        adv.rooms(recent.rows(_floor_wins(wtrack)))
                    except Exception:  # noqa: BLE001 - the log panel is for reading: never the run's problem
                        link.log("log panel off: " + traceback.format_exc())
                        recent = None
            if adv is not None:
                if not humans:
                    got, relost = advise(relost), None
                    if isinstance(got, dict):
                        return got
                    humans = list(got or [])
                if humans:  # the human's move: the action's own input is theirs, already played in the game
                    a, masked, x, after, override, note = humans.pop(0)
                    human = (x, after, "copy" if override else "masked" if masked else "own", note)
                    if not in_hand:
                        (out / "human").touch()  # (launch: a run a human plays takes a human's time)
                    in_hand = True
                    action_start = sh.replica.step
                    sh.step(a, masked, x if override else None)
                    pending = sh.take_inputs()
                    continue
            in_hand = False
            d = decision_index(sh)
            if (check_every and d % check_every == 0 or adopt_every and d % adopt_every == 0) and d != probed:
                # (Under autoplay, the shadow and the game in step: the mod's state checked or adopted. Once a decision.)
                probed = d
                got = probe(d, bool(check_every and d % check_every == 0), bool(adopt_every and d % adopt_every == 0))
                if got is not None:
                    return got
                if adv is not None and not autoplay(msg):
                    pending = []  # (the key pressed during the probe's polls: the decision is the human's)
                    continue
            n_rec = len(player.records) if player is not None else 0
            if perf is not None:
                perf.thinking(d, sh.replica.kind)  # (the director's filler clock starts here: a search can take minutes)
            thought = time.monotonic()
            try:
                a = choose(sh)
            except SearchFailed as e:  # (the full search: the run stops, `search_torch` module docs)
                return search_stopped(e, out, link, sh=sh, taker=taker)
            # For a watcher: the network's action the autoplay's delay after its previous one (`advisor.Pace`; the
            # game's own delay, its [ and ] keys, from the decision's message), once per action. Before the look below:
            # a key pressed during the wait gives the decision to the human, as one pressed while the agent thought does.
            # Under the performer its director is the one clock: no delay of the launch's or the mod's keys on top.
            if perf is None and pace.wait(msg) > 0 and not paced[0]:
                (out / "paced").touch()  # (launch: a run slowed down for watching takes a watcher's time)
                paced[0] = True
            if perf is not None:
                # Ghostlight's gate: the decision is held until the director's "go" (its narration's cue word). The game
                # stands at its decision meanwhile, as through a full search's minutes; the key check below then reads a
                # P pressed during the hold. Nothing is translated, held or sent yet, so the clocks of the soul race, the
                # pile resets and Secret Portal's gate all start after the release.
                if not paced[0]:
                    (out / "paced").touch()  # (launch: a performed run takes a watcher's time)
                    paced[0] = True
                verdict = perf.gate(sh, msg, a, decision=d,
                                    took=taker.last(sh) if taker is not None else None,
                                    search=player.records[-1] if player is not None and len(player.records) > n_rec else None,
                                    win=w_last[1] if w_last[0] == d else None, think_s=time.monotonic() - thought)
                if verdict == "closed":
                    return report("the game closed stdin")  # (while the decision was held: as at any other read)
                if verdict != "go":
                    # The director's stop: the held decision is not played and the run ends here, on purpose (no
                    # divergence report: nothing diverged).
                    return {"ok": False, "class": "performer", "why": perf.stop_why or "the director stopped the run",
                            "decisions": d, "stopped": True}
            if adv is not None and time.monotonic() - thought > THOUGHT:
                # The key pressed while the agent thought (a search's seconds): the decision is the human's, not this action's.
                now = state_message()
                if now is None:
                    return report("the game closed stdin or left the run")
                if not autoplay(now):
                    if taker is not None and taker.last(sh) is not None:
                        taker.taken.pop()
                    if perf is not None:
                        perf.event("cancelled", decision=d, why="the human took the decision (P)")
                    msg, pending = now, []
                    continue
            took = taker.last(sh) if taker is not None else None
            if player is not None and len(player.records) > n_rec and player.records[-1].get("searched"):
                r = player.records[-1]
                searched = {"s": round(r["seconds"], 4), "changed": bool(r["changed"])}
            if took is not None:
                from .estimate import recoverable
                from .hud import Labeler

                try:  # the game's names (env copies); a label must never stop the bridge
                    label = Labeler(sh.env, sh.replica.kind, msg.get("game_state") or {})
                    names = (label(took["chosen"]), label(a))
                except BaseException as e:  # noqa: BLE001 - a panic too
                    if not recoverable(e):
                        raise
                    names = (f"action {took['chosen']}", f"action {a}")
                who = "search" if player is not None and player.records and player.records[-1].get("searched") else "network"
                link.log(f"free kill: the {who} chose {names[0]}; the bridge plays {names[1]} "
                         f"(floor {took['floor']}, turn {took['turn']}, decision {took['decision']})")
            if hud is not None:
                hud.decision(sh, msg, a, took["chosen"] if took is not None else None,
                             search=player.hud() if player is not None else None)
            action_start = sh.replica.step  # the replica has applied every input so far
            sh.step(a)
            pending = sh.take_inputs()
            unsent_own = bool(pending)  # (an action with no engine input has nothing to reach the game)
        except _Adopted as e:
            # The shadow adopted the game's state (`adopt_reply`): the loop starts again at the adopted decision, as
            # after a step: the env's auto chain there (`take_inputs`) is sent and checked as any, by the human's rules
            # while the human holds the run (`before_auto`), then the decision is the human's or the network's.
            msg, relost = e.msg, e.lost
            pending = sh.take_inputs()
            humans, human, took, searched = [], None, None, None
            # Out of a loss under the human's hand (``held``) the inputs in hand are the human's: the auto chain at the
            # adopted decision goes by the human's rules, an env's own end there (a cap) and a still-lost adoption are
            # `lost_run`, never a result that closes the game. A key pressed while the agent was lost hands the run to
            # the network, which plays on at the next decision after a clean adoption (`advise` reads the key).
            in_hand = e.held or (adv is not None and not autoplay(msg))
            confirm_auto = wide and in_hand and bool(pending)
            action_start = None  # (no env action stood at the adopted decision: nothing for `discovery_replay`)
            tracked = -1
            if adv is not None:
                adv.found()
            link.log(f"recover: following the game again at decision {decision_index(sh)} ({sh.replica.kind})"
                     + (f", the env's auto chain to send: {pending}" if pending else "")
                     + (f"; still lost: {relost}" if relost else ""))
            if perf is not None:
                # (A refusal's resync, a recovery: the last decision the director narrated may never have reached the
                # game; the next gate is the decision made again.)
                perf.event("resync", decision=decision_index(sh), kind=sh.replica.kind, lost=relost)
            continue


def refused_said(cmd: str, x: str, kind: str, floor, offers: list[str], error: str | None = None) -> str:
    """What the game did with the bridge's command ``cmd`` (`_play`'s ``refusal``): refused it as it arrived (``error``,
    CommunicationMod's answer) or does not offer it (nothing sent), with the shadow's input ``x``, its decision ``kind``,
    the floor and what the game offers."""
    what = f"the game refused {cmd!r} ({error})" if error is not None else f"the game does not offer {cmd!r}"
    return f"{what} (the shadow's {x!r} at {kind}, floor {floor}; the game offers {', '.join(offers) if offers else 'nothing'})"


def refused_why(said: str, reason: str, cmd: str, floor, error: str | None = None, advisor: bool = False) -> str:
    """The run's reason when it stops at a command the game will not take (`_play`'s ``refusal``): `refused_said`'s
    ``said``, why there is no resync (``reason``), what it means and the workaround. The button race is named only where
    the game refused the verb itself (not offered: ``error`` None; or CommunicationMod's ``Invalid command: VERB.``,
    CommandExecutor.java:39-41); any other answer (a choice's index, a card's target, the command's form) is quoted as
    the game gave it. The workaround is the human's move in the game window: with the ``advisor`` its key, P, before the
    screen, else ``--advise``; either from the run's save (``--resume ... --floor``)."""
    verb = (cmd.split() or [cmd])[0]
    race = error is None or error.startswith(f"Invalid command: {verb}.")
    meaning = ("The game shows its buttons otherwise than the shadow (a frame-timing race in the game)" if race else
               f"The game's own check of the command answered: {error}")
    move = "make this move in the game window (the button the game shows, e.g. Proceed)" if race else \
        "make this decision in the game window"
    how = (f"press P before this screen (--resume this run's folder with --floor {floor} plays it again from its save), "
           f"{move}, then give the run back with P") if advisor else \
        (f"play with --advise (--resume this run's folder with --floor {floor} --advise plays it again from its save), "
         f"{move}, then give the run back with P")
    return f"{said}: {reason}. {meaning}. Workaround: {how}"


def _keys_held(st: dict) -> list[str]:
    """The keys the run holds (a canonical state's ``run.final_act``)."""
    fa = st["run"].get("final_act") or {}
    return [k for k in ("ruby", "emerald", "sapphire") if fa.get(f"has_{k}_key")]


# The cards whose end-of-turn trigger queues ExhaustAllEtherealAction (J:cards/red/GhostlyArmor.java:
# 37-39, J:cards/red/Entrench.java:35-37); every ethereal card queues its own ExhaustSpecificCardAction
# (J:cards/AbstractCard.java:2682-2686, Clumsy's override alike).
EXHAUST_ALL_ETHEREAL = frozenset({"Ghostly Armor", "Entrench"})


class EtherealOrder:
    """R-ETHEREAL's narrow tolerance (the user's decision, 2026-10-07): at the end of the turn the
    real game runs the hand's ``triggerOnEndOfPlayerTurn`` in an unseeded shuffle's order
    (J:actions/common/DiscardAtEndOfTurnAction.java), the engine left to right, so when the hand
    holds two or more distinct cards (id and upgrades) whose trigger exhausts (an ethereal card, or
    Ghostly Armor and Entrench, which queue ExhaustAllEtherealAction; with the cards drawn during
    the end of the turn, `triggers`), the exhaust pile can come out in another order. From such an
    end of turn (an input after which the action manager's turn moved, whatever its kind: ``end``, a
    card that ends it early, Time Warp, or the choice of Nilry's Codex, which the end of the turn
    opens before its discard) to the end of the combat (`active`), the exhaust pile and a grid of
    its cards (Exhume's) compare as multisets (`compare.compare`'s ``exhaust_any_order``), and a
    grid pick there goes to the card that the engine's card maps to (`exhaust_map`: by id, upgrades
    and cost, in order of occurrence, then by id and upgrades; the game's index by its uuid).
    Strict everywhere else; a difference while active is classed ``ethereal_tolerance``."""

    def __init__(self) -> None:
        self.active = False

    @staticmethod
    def triggers(eng: dict, after: dict | None = None) -> int:
        """The distinct cards (id, upgrades) whose end-of-turn trigger exhausts: those in ``eng``'s
        hand and, given ``after`` (the state after the input that ended the turn), those the input
        added to the exhaust pile, so a card drawn during the end of the turn counts. The end-of-turn
        triggers run before DiscardAtEndOfTurnAction (J:rooms/AbstractRoom.java:415-417): in
        bridge_1791504415 Combust's HP loss under Centennial Puzzle drew two Dazed to Ascender's
        Bane, the one ethereal card in hand at the decision. The piles compare by card, not by
        ordinal: every state numbers its cards afresh (docs/contracts/canonical_state.md §5.1)."""
        def keys(state: dict, ordinals) -> list[tuple]:
            cards = state["cards"]
            return [(cards[o]["id"], cards[o]["times_upgraded"]) for o in ordinals
                    if cards[o]["is_ethereal"] or cards[o]["id"] in EXHAUST_ALL_ETHEREAL]

        found = set(keys(eng, eng["player"]["hand"]))
        if after is not None:
            found |= set(Counter(keys(after, after["player"].get("exhaust") or []))
                         - Counter(keys(eng, eng["player"].get("exhaust") or [])))
        return len(found)

    @classmethod
    def shuffled(cls, before: dict, after: dict) -> bool:
        """Whether the input that took the engine from state ``before`` to ``after`` ended a turn in
        combat with two or more distinct exhausting cards (`triggers`), so the game's discard could
        exhaust them in another order. Any input can end the turn, so its kind is not checked:
        Nilry's Codex queues its choice from the end-of-turn relics, ahead of the discard
        (J:relics/NilrysCodex.java:20-23; J:actions/GameActionManager.java:187-189, 411-413 run
        before J:rooms/AbstractRoom.java:415-417 queues the discard), so ``end`` stops at the
        choice and the pick or skip runs the discard (bridge_1791506808)."""
        return before["room"]["phase"] == "COMBAT" and after["room"]["phase"] == "COMBAT" \
            and after["am"]["turn"] != before["am"]["turn"] and cls.triggers(before, after) >= 2

    def update(self, before: dict, after: dict) -> bool:
        """After an input took the engine from state ``before`` to ``after``: whether the tolerance
        turned on there (`active`; it ends with the combat)."""
        if after["room"]["phase"] != "COMBAT":
            self.active = False
            return False
        if self.active or not self.shuffled(before, after):
            return False
        self.active = True
        return True

    def grid_pick(self, inp: str, eng: dict, gs: dict) -> str | None:
        """The command for grid pick ``inp`` on a grid of exhaust pile cards while `active`: the
        game's index of the card the engine's maps to; None when the tolerance does not apply."""
        from .compare import grid_cards
        from .translate import Unsupported

        if not self.active or not inp.startswith("pick grid "):
            return None
        exhaust = list(eng["player"]["exhaust"])
        target = grid_cards(eng)
        if not target or not set(target) <= set(exhaust):
            return None
        game_pile = (gs.get("combat_state") or {}).get("exhaust_pile") or []
        to_game = exhaust_map(eng["cards"], exhaust, game_pile)
        o = target[int(inp.split()[2])]
        card = game_pile[to_game[exhaust.index(o)]]
        uuids = [c.get("uuid") for c in (gs.get("screen_state") or {}).get("cards") or []]
        if card.get("uuid") not in uuids:
            raise Unsupported(f"{inp!r}: the game's exhaust pile card {card.get('id')} is not on its grid")
        return f"choose {uuids.index(card['uuid'])}"


def ethereal_end(ethereal: EtherealOrder, before: dict, after: dict, step: int, hazards: list[dict], link) -> dict | None:
    """``ethereal``'s `EtherealOrder.update` after the input that took the engine from state
    ``before`` to ``after`` (the replica then at input ``step``): when the tolerance turned on there,
    its hazard (``ethereal_order``) appended to ``hazards``, logged on ``link`` and returned; else None."""
    if not ethereal.update(before, after):
        return None
    hazard = {"hazard": "ethereal_order", "floor": before["run"]["floor"], "input": step}
    hazards.append(hazard)
    link.log(f"the end of the turn at input {step} held {EtherealOrder.triggers(before, after)} distinct "
             "exhausting cards: the exhaust pile compares in any order until the combat ends")
    return hazard


def exhaust_map(cards: list[dict], exhaust: list[int], game_pile: list[dict]) -> list[int]:
    """The game's exhaust pile index of each engine exhaust pile card (``exhaust``: ordinals into
    ``cards``): matched by id, upgrades and cost (the game's ``cost`` is ``costForTurn``), equal
    cards in their order of occurrence; an engine card left without such a match then takes the
    first game card left with its id and upgrades. A cost can differ where nothing else does
    (`compare` checks no cost): in bridge_1791764319 Nilry's Codex's Havoc, chosen at the end of a
    turn under Corruption and drawn in that end of turn by Dark Embrace, had its soul's
    ``clearPowers`` land after the draw in the engine (R-FX's turn-start release) and before it in
    the game (the effect's 1.5 s, then the flight, J:vfx/cardManip/ShowCardAndAddToDrawPileEffect.
    java:114-123, J:cards/Soul.java:214-219; the draw waits while a soul flies, the discard's too,
    J:actions/common/DrawCardAction.java:73), so the turn-start draw's ``onCardDrawOrDiscard``
    made Corruption's discount permanent in the engine only (J:characters/AbstractPlayer.java:
    1539-1545; cost 0 against 1 once exhausted)."""
    from .translate import Unsupported

    out: list[int | None] = [None] * len(exhaust)
    taken = [False] * len(game_pile)
    for with_cost in (True, False):
        free: dict[tuple, list[int]] = {}
        for j, c in enumerate(game_pile):
            if not taken[j]:
                free.setdefault((c["id"], c["upgrades"]) + ((c.get("cost"),) if with_cost else ()), []).append(j)
        for i, o in enumerate(exhaust):
            if out[i] is None:
                c = cards[o]
                js = free.get((c["id"], c["times_upgraded"]) + ((c["cost_for_turn"],) if with_cost else ()))
                if js:
                    out[i] = j = js.pop(0)
                    taken[j] = True
    for i, o in enumerate(exhaust):
        if out[i] is None:
            c = cards[o]
            key = (c["id"], c["times_upgraded"], c["cost_for_turn"])
            raise Unsupported(f"the engine's exhaust pile card {key} has no match in the game's")
    return out


# The end-of-turn sequence's actions (R-FX's `player_turn_over`, crates/sts-engine/src/actions/
# game_action_manager.rs): `AbstractRoom.endTurn()`'s anonymous action and the EndTurnAction it
# queues (J:rooms/AbstractRoom.java:435-447), as the canonical state names them.
END_TURN_ACTIONS = frozenset({"rooms.AbstractRoom$1", "actions.common.EndTurnAction"})

# The cost fields of a card record (canonical_state.md §5.3), in `Shadow.set_card_cost`'s order.
COST_FIELDS = ("cost", "cost_for_turn", "is_cost_modified", "is_cost_modified_for_turn")

# The combat piles: the canonical state's ``player`` list and CommunicationMod's ``combat_state`` key.
PILES = (("hand", "hand"), ("draw", "draw_pile"), ("discard", "discard_pile"), ("exhaust", "exhaust_pile"))

# A visual-only soul's timer: `ShowCardAndAddToDrawPileEffect` and `ShowCardAndAddToDiscardEffect`
# send their soul after 1.5 s (J:vfx/cardManip/ShowCardAndAddToDrawPileEffect.java:23, 114-123;
# ShowCardAndAddToDiscardEffect.java:20, 84-89), and a soul whose card has left its pile resets it
# in its first update (J:cards/Soul.java:183-226, 239-260). `SoulRace` lets the game run this long
# after the input that created the effect was sent (the game's playtime) before it trusts an equal
# cost on a card the race can still change: the timer, the frames from the command to the effect
# and to the soul's first update, and a margin.
SOUL_SETTLE = 2.0


def turn_ending(eng: dict) -> bool:
    """Whether the engine's state ``eng`` is past the player's turn: End Turn pressed
    (``end_turn_queued``, ``is_ending_turn``; Nilry's Codex's choice opens there, before
    `AbstractRoom.endTurn()` queues the discard: J:actions/GameActionManager.java:187-189, 411-413),
    the end-of-turn sequence queued (`END_TURN_ACTIONS`) or ``turn_has_ended`` (through the monster
    turn to the start-of-turn block). R-FX's `player_turn_over`, widened to the start of the end of
    the turn."""
    p, am = eng["player"], eng.get("am") or {}
    if p.get("end_turn_queued") or p.get("is_ending_turn") or am.get("turn_has_ended"):
        return True
    return any((a or {}).get("class") in END_TURN_ACTIONS for a in am.get("actions") or [])


def card_uuids(msg: dict | None) -> set[str]:
    """The uuids of the game's combat cards in CommunicationMod's message ``msg`` (its piles and
    limbo; empty out of combat)."""
    cs = ((msg or {}).get("game_state") or {}).get("combat_state") or {}
    return {c["uuid"] for _, key in PILES + (("limbo", "limbo"),) for c in cs.get(key) or []
            if c.get("uuid") is not None}


def _clock(msg: dict | None, received: float | None = None) -> tuple[float | None, float]:
    """The game's playtime now (the bridge mod's in ``msg``, plus the wall clock since the message
    was ``received``: the game runs on meanwhile; None without the mod's) and the wall clock."""
    now = time.monotonic()
    pt = ((msg or {}).get("game_state") or {}).get("playtime")
    if not isinstance(pt, (int, float)):
        return None, now
    return float(pt) + (now - received if received is not None else 0.0), now


class SoulRace:
    """The soul race (hazard ``soul_race``; DESIGN §4.7, R-FX's end-of-turn draw release): a card
    that `ShowCardAndAddToDrawPileEffect` or `ShowCardAndAddToDiscardEffect` adds after the
    player's turn is over (Nilry's Codex's pick; a monster's status) is in its pile at once, and the
    effect's visual-only soul resets it (``clearPowers``: ``costForTurn = cost``,
    ``isCostModifiedForTurn`` false) once its 1.5 s are up, wherever the card is by then
    (`SOUL_SETTLE`). Whether that lands before or after a draw of the card in the same end of turn
    (Dark Embrace's, Evolve's) or at the next turn start is a real-time race in the game; the engine
    takes the soul first (R-FX releases the effect before such a draw and before the turn-start
    draw). Under Corruption the game's other side shows on a drawn skill when the soul lands after
    the turn-start draw's last card (each card drawn runs ``onCardDrawOrDiscard``, which makes the
    discount permanent on a skill whose turn cost is not 0: J:characters/AbstractPlayer.java:
    1539-1545, 1897-1904): Corruption's discount (``costForTurn`` 0), then the soul's reset, so the
    game's card costs its ``cost`` for the turn where the engine's costs 0. That needs the whole end
    of the turn, the monster turn and the turn-start draw inside the soul's 1.5 s;
    bridge_1791764319's Codex Havoc (7.8 s from the pick to the report) took the soul first, and a
    late soul there would most likely have fallen in the gap below.

    **The window** (`before`, `after`): the game's cards at the last decision of the player's turn
    (`known`, by CommunicationMod's uuids), from the input that ends the turn (``end``, or any input
    after which the turn moved or is ending: `turn_ending`) to the comparison after the input that
    reaches the next turn start. Its cards are those with a uuid the game had not shown (`window`):
    the effects' cards and any other card the end of the turn created (Dead Branch's, into the hand),
    which the rule below never matches: the race changes only a card whose turn cost moved since it
    was added, and a card added to the hand gets its turn cost on both sides alike (under Corruption
    `ShowCardAndAddToHandEffect` sets it, J:vfx/cardManip/ShowCardAndAddToHandEffect.java:42-43;
    such a skill only makes `unsettled` wait).

    **The rule** (`differences`, `soul_race_repair`): only the comparator found nothing
    (`compare.compare`, which checks no cost), a window card's ``costForTurn`` (CommunicationMod's
    ``cost``) differs from the engine card's at the same place (the hand, the draw and discard piles,
    the exhaust pile unless `EtherealOrder` compares it in any order), and the soul's reset explains
    it: the game's value is the engine card's ``cost``. Then the replica and the env take the game's
    card (`Shadow.set_card_cost`: ``cost`` kept, ``costForTurn`` the game's, ``isCostModified`` kept,
    ``isCostModifiedForTurn`` false; nothing else, no RNG stream), the hazard is recorded with the
    floor, the input, the card, the engine's cost fields, the game's ``costForTurn`` (the one cost
    CommunicationMod reports) and the fields adopted, and logged, and the comparison goes on exact. A
    window card's cost the reset does not explain, an env past the replica's decision (an
    auto-applied input) or any other difference: no repair, the stop as before (class ``soul_race``
    when only cards' costs differ). While a window card the race can still change (an engine
    ``costForTurn`` other than its ``cost``) is younger than `SOUL_SETTLE`, the comparison waits for
    the game's frames (`unsettled`): the soul may land after CommunicationMod's report.

    **Not covered:** the game's soul landing after the card's draw (at the end of the turn or the
    turn start) but before the turn-start draw's last card, which then makes Corruption's discount
    permanent (``cost`` 0 for the combat in the game, 1 in the engine) with ``costForTurn`` 0 on
    both sides: nothing shows until a reset of the card's turn cost (its exhaust or discard), past
    the window; Exhume's grid matches such a card by id and upgrades (`exhaust_map`). Since 2026-11-18
    the comparison's card costs (`compare.card_costs`: the hand and the draw pile) show such a card once
    its turn cost is reset and it is back in the draw pile or the hand: a ``card_cost`` stop there, where
    it was silent before. The fake game
    never races (it reports the engine's own card), so only its ``soul_last`` option shows the
    hazard there."""

    def __init__(self) -> None:
        self.known: set[str] | None = None  # the game's card uuids at the last decision of the player's turn
        self.open = False  # the last input ran in the end of the turn (the window)
        self.sent: tuple[float | None, float] | None = None  # the clocks when the window's last input was sent
        self._next: tuple[float | None, float] | None = None

    def before(self, eng: dict, msg: dict, received: float | None = None) -> None:
        """Before the engine input at state ``eng`` goes to the game (``msg``: the game's message
        there, ``received`` on the wall clock): a decision of the player's turn sets the window's
        baseline (`known`); the clocks are the send's."""
        if eng["room"]["phase"] != "COMBAT":
            self.known, self.open, self.sent = None, False, None
        elif not turn_ending(eng):
            self.known, self.open, self.sent = card_uuids(msg), False, None
        self._next = _clock(msg, received)

    def after(self, before: dict, after: dict) -> None:
        """After the input took the engine from ``before`` to ``after``: the window is open when the
        input ran in the end of the turn (the turn moved, or the state is still past the player's
        turn: a choice inside the end of the turn), until the next input's `before`."""
        self.open = self.known is not None and after["room"]["phase"] == "COMBAT" and \
            (after["am"]["turn"] != before["am"]["turn"] or turn_ending(after))
        if self.open:
            self.sent = self._next
        else:
            self.known, self.sent = (self.known if after["room"]["phase"] == "COMBAT" else None), None

    def window(self, eng: dict, msg: dict, exhaust_any_order: bool = False) -> list[tuple[str, int, dict, dict]]:
        """The window's cards in the game's message ``msg``: ``(pile, index, game card, engine
        card)`` for each card whose uuid is not `known`, at the same place in the engine's state
        ``eng`` (the comparator found the piles equal by id and upgrades; the exhaust pile is left
        out while it compares in any order)."""
        if not self.open:
            return []
        cs = (msg.get("game_state") or {}).get("combat_state") or {}
        out = []
        for pile, key in PILES:
            if pile == "exhaust" and exhaust_any_order:
                continue
            ours = eng["player"].get(pile) or []
            for j, c in enumerate(cs.get(key) or []):
                if c.get("uuid") is None or c["uuid"] in self.known or j >= len(ours):
                    continue
                card = eng["cards"][ours[j]]
                if (card["id"], card["times_upgraded"]) == (c["id"], c["upgrades"]):
                    out.append((pile, j, c, card))
        return out

    def differences(self, eng: dict, msg: dict, exhaust_any_order: bool = False) -> list[dict]:
        """The window's cards whose ``costForTurn`` differs between the engine's state ``eng`` and
        the game's message ``msg``: the place, the card, the engine's cost fields (`COST_FIELDS`),
        the game's ``costForTurn`` and the repair, the cost fields the soul's reset gives (None when
        it does not give the game's value)."""
        out = []
        for pile, j, c, card in self.window(eng, msg, exhaust_any_order):
            if c["cost"] == card["cost_for_turn"]:
                continue
            ours = [card[f] for f in COST_FIELDS]
            fix = [card["cost"], c["cost"], card["is_cost_modified"], False] if c["cost"] == card["cost"] else None
            out.append({"pile": pile, "index": j, "id": card["id"], "upgrades": card["times_upgraded"],
                        "engine": ours, "game_cost_for_turn": c["cost"], "repair": fix})
        return out

    def unsettled(self, eng: dict, msg: dict, exhaust_any_order: bool = False) -> bool:
        """Whether a window card the race can still change (the engine's ``costForTurn`` other than
        its ``cost``) is younger than `SOUL_SETTLE`, by the game's playtime since the window's last
        input was sent (the wall clock without the bridge mod's playtime)."""
        if self.sent is None or not any(card["cost_for_turn"] != card["cost"]
                                        for *_, card in self.window(eng, msg, exhaust_any_order)):
            return False
        pt, wall = _clock(msg)
        since = pt - self.sent[0] if pt is not None and self.sent[0] is not None else wall - self.sent[1]
        return since < SOUL_SETTLE


def soul_race_text(d: dict) -> str:
    """A `SoulRace.differences` entry as the comparator's differences read."""
    return (f"card cost ({d['pile']} {d['index']}, {d['id']}+{d['upgrades']}): engine costForTurn "
            f"{d['engine'][1]} (cost {d['engine'][0]}) != game {d['game_cost_for_turn']}")


# The bounded number of ``wait`` commands one `PileResets.hold` sends (each asks for the frames left).
DISCARD_HOLD_WAITS = 8

# How long after a card is first seen in the game's discard pile its soul may still land (`PileResets`): a soul
# flies at most its 1.5 s back-up timer after a stutter of at most 0.12 s (J:cards/Soul.java:30-32, 183-200, 347-350),
# and a card `ShowCardAndAddToDiscardEffect` adds (Slimed; a full hand's overflow from Infernal Blade or Dead Branch;
# a Discovery potion's pick) sits in the pile 1.5 s before its visual-only soul starts
# (J:vfx/cardManip/ShowCardAndAddToDiscardEffect.java:20, 33, 47, 83-89): about 3.12 s, and a margin. (Not
# `SOUL_SETTLE`, which counts from an input's send.) The clock's bound, for a bridge mod older than `SOULS_MOD_VERSION`.
DISCARD_SETTLE = 3.5

# With the bridge mod's report of the souls (`SOULS_MOD_VERSION`): the frames of each ``wait`` while a discard-pile
# card's soul is pending (at 60 fps; as many seconds at another frame cap), and the most playtime one hold waits (the
# slowest landing is ~3.12 s: a `ShowCardAndAddToDiscardEffect` card with FAST_MODE off).
SOULS_POLL_FRAMES = 6
SOULS_HOLD_MAX = 5.0

# How long after a card is first seen in the game's exhaust pile its ExhaustCardEffect may still reset it (`PileResets`):
# the effect's 1.0 s, not shortened by FAST_MODE (J:vfx/cardManip/ExhaustCardEffect.java:14-17, 35-42), and a margin.
# The clock's bound, for a bridge mod older than `EXHAUST_MOD_VERSION`.
EXHAUST_SETTLE = 1.5


class PileResets:
    """A card taken out of a pile while the game's reset of it is still pending (hazard class ``card_cost``; the user,
    2026-11-18): the game ends some card movements on its frames and resets the card then, wherever it lies; the engine
    ends them at once. Two of them meet an effect that sets the card's turn cost as it takes it from the pile, so the
    late reset gives the card its full cost back in the game where the engine keeps the effect's cost. One instance per
    pile (``pile``):

    - **``discard``: Liquid Memories** (bridge_1794977851). A card played moves to the discard pile at once and its soul
      carries it there in flight (`CardGroup.moveToDiscardPile`, J:cards/CardGroup.java:884-890; `Soul.discard`,
      J:cards/Soul.java:66-83); a soul whose card has left the pile ends in its next update and runs ``clearPowers()``
      on the card wherever it now lies (J:cards/Soul.java:183-260; ``costForTurn = cost``, J:cards/AbstractCard.java:
      2522-2530, 3076-3079). Liquid Memories takes a card from the discard pile at cost 0 for the turn
      (J:actions/common/BetterDiscardPileToHandAction.java:47-66, 88-102); the engine (R-SOUL) lands souls at once. A
      soul flies at most ~1.62 s; a card `ShowCardAndAddToDiscardEffect` adds sits in the pile 1.5 s before its soul
      starts (`DISCARD_SETTLE`, 3.5 s). Of the 34 Liquid Memories uses in the recorded real runs, one picked a card
      played under ~1.3 s before.
    - **``exhaust``: Exhume under Corruption** (the review of b486; DEVIATIONS §1 class 7's residual). A card exhausted
      moves to the exhaust pile at once and an `ExhaustCardEffect` runs for 1.0 s (not shortened by FAST_MODE), whose
      end runs ``resetAttributes()`` on the card wherever it lies (J:vfx/cardManip/ExhaustCardEffect.java:13-17, 35-42);
      Exhume under Corruption sets a skill's turn cost to 0 as it takes it (J:actions/unique/ExhumeAction.java:37-48,
      and its grid's pick); the engine (R-FX) ends the effect at the decision boundary. **The reset matters only for a
      skill whose cost for the combat is above 0:** Corruption's application sets every skill's cost for the combat to 0
      in the hand and the three piles (J:actions/common/ApplyPowerAction.java:49-73), and its `onCardDraw` sets a drawn
      skill's turn cost alone (a skill added to the hand later is zeroed by `onCardDrawOrDiscard`,
      J:characters/AbstractPlayer.java:1539-1545, J:vfx/cardManip/ShowCardAndAddToHandEffect.java:37-44), so the reset
      to its cost usually leaves it at 0. **Under Snecko Eye or the Snecko's Confusion it does not:** Confusion (priority
      0, before Corruption) sets a drawn card's cost and turn cost to `cardRandomRng.random(3)`
      (J:powers/ConfusionPower.java:31-36), Corruption then its turn cost alone, so about 3 in 4 skills drawn keep a
      cost of 1-3 for the combat, which the late reset gives back after Exhume (and a few others: a full hand's overflow
      to the discard pile, Havoc's Corruption from limbo). Of the 154 Exhume picks in the recorded real runs, 25 took a
      skill under Corruption and two within 1.0 s of its exhaust (True Grit+ at 0.12 s, Intimidate at 0.18 s), both
      harmless (cost 0 after the pick: no Snecko); of 64 fake-game seeds of pi3c7w, 10 exhumed under Corruption, every
      skill at cost 0 for the combat. The hold takes every Exhume under Corruption (narrowing it to a skill of cost
      above 0 was judged not worth it: holds of about a second). **Not covered:** Exhume autoplayed (Distilled Chaos,
      Mayhem) on a one-card pile whose effect is pending. The clock's bound `EXHAUST_SETTLE` (1.5 s).

    **The hold** (`pulls`, `hold`): the bridge follows the game; it takes the engine's side of the race by waiting.
    Before an input that takes a card from the pile (`pulls`: Liquid Memories in a fight with cards in the discard
    pile; under Corruption, Exhume's play or the pick on its grid of the exhaust pile), the game runs (``wait``) until
    no card of the pile has its reset pending. **With the bridge mod's report** (``selfsts.souls``: the combat cards
    whose soul has not landed or whose card effect has not ended, `pending`: from version `SOULS_MOD_VERSION` for the
    discard pile, `EXHAUST_MOD_VERSION` for the exhaust pile, which needs ExhaustCardEffect's cards) it waits in steps
    of `SOULS_POLL_FRAMES` until no card of the pile is listed (usually a fraction of a second; at most
    `SOULS_HOLD_MAX`). **Without it** it waits by the clock: until each card of the pile was first seen there at least
    the pile's bound ago by the game's playtime (the wall clock without the bridge mod's). A card is seen (`observe`)
    in the game's message at the decisions before the bridge's inputs, stamped with that message's playtime, so its
    time is at or after its arrival in the pile; a card that left and came back within one input is seen anew, as is
    every card above a change in the pile's order. The hold errs long. After `DISCARD_HOLD_WAITS` waits the input goes
    anyway. The step records the seconds held (``soul_hold``).

    **When the hold falls short:** the taken card's cost in the hand is the comparison's own (`compare.card_costs`,
    every comparison: class ``card_cost`` at the input). No repair: with the hold the race should not happen.

    Headbutt's pick, the shuffle of the discard pile into the draw pile and Exhume without Corruption also take cards
    out of a pile while a reset may be pending, but nothing changes those cards' turn cost before the reset, so it
    changes nothing there."""

    # Per pile: the label, the message's key, what takes the card, the reset's thing (one, many) and its verb, and why.
    WHAT = {"discard": ("Liquid Memories", "discard_pile", "the potion", "soul", "souls", "land",
                        "a soul resets its card's cost for the turn if the potion takes the card first"),
            "exhaust": ("Exhume", "exhaust_pile", "Exhume", "exhaust effect", "exhaust effects", "end",
                        "an exhaust effect resets its card's cost for the turn if Exhume takes the card first")}

    def __init__(self, pile: str = "discard") -> None:
        if pile not in self.WHAT:
            raise ValueError(f"no such pile: {pile!r}")
        self.name = pile
        self.label, self.key, self.goes, self.thing, self.things, self.verb, self.why = self.WHAT[pile]
        self.settle = DISCARD_SETTLE if pile == "discard" else EXHAUST_SETTLE
        self.mod_version = SOULS_MOD_VERSION if pile == "discard" else EXHAUST_MOD_VERSION
        self.pile: list[str] = []  # the game's pile at the last `observe`, bottom first (uuids)
        self.seen: dict[str, tuple[float | None, float]] = {}  # uuid -> the clocks it was first seen in the pile

    def observe(self, msg: dict, received: float | None = None) -> None:
        """Stamps the cards of the game's pile with the message's clocks (its playtime, the wall clock ``received``)
        unless they hold the place they held at the last `observe` below every change: the pile grows at its top, so a
        card under the first change was there all along and keeps its stamp."""
        cs = (msg.get("game_state") or {}).get("combat_state") or {}
        pt = (msg.get("game_state") or {}).get("playtime")
        now = (float(pt) if isinstance(pt, (int, float)) else None, received if received is not None else time.monotonic())
        pile = [c["uuid"] for c in cs.get(self.key) or [] if c.get("uuid") is not None]
        same = 0
        while same < min(len(pile), len(self.pile)) and pile[same] == self.pile[same]:
            same += 1
        self.seen = {u: self.seen[u] if j < same else now for j, u in enumerate(pile)}
        self.pile = pile

    def pending(self, msg: dict) -> set[str] | None:
        """The uuids of the game's pile cards whose reset the bridge mod reports pending (``selfsts.souls``, from the
        pile's mod version on) and can matter (`soul_bound`: not an unplayable card's), or None without the report."""
        gs = msg.get("game_state") or {}
        mod = gs.get("selfsts") or {}
        souls = mod.get("souls")
        if not isinstance(souls, list) or mod.get("version", 1) < self.mod_version:
            return None
        cs = gs.get("combat_state") or {}
        return soul_bound(gs) & {c.get("uuid") for c in cs.get(self.key) or []}

    def pulls(self, eng: dict, kind: str, x: str) -> bool:
        """Whether the engine input ``x`` at decision ``kind`` and state ``eng`` takes a card from the pile with an effect
        a pending reset would undo: Liquid Memories in a fight with cards in the discard pile (``potion SLOT tn``); under
        Corruption, Exhume's play (``play I ...``: one card in the pile is taken at once) or a pick on the grid of the
        exhaust pile (Exhume's)."""
        if eng["room"]["phase"] != "COMBAT":
            return False
        p, tok = eng["player"], x.split()
        if self.name == "discard":
            if tok[0] != "potion" or not p.get("discard"):
                return False
            pots, slot = p.get("potions") or [], int(tok[1])
            return slot < len(pots) and (pots[slot] or {}).get("id") == "LiquidMemories"
        if not p.get("exhaust") or not any(q.get("id") == "Corruption" for q in p.get("powers") or []):
            return False
        if tok[0] == "play":
            hand, i = p.get("hand") or [], int(tok[1])
            return i < len(hand) and eng["cards"][hand[i]]["id"] == "Exhume"
        if kind == "GRID_SELECT" and x.startswith("pick grid "):
            from .compare import grid_cards

            grid = grid_cards(eng) or []
            return bool(grid) and set(grid) <= set(p["exhaust"])
        return False

    def left(self, msg: dict, received: float | None = None) -> float:
        """The seconds until the youngest card of the pile was seen the pile's bound ago (0 when none is younger), by the
        game's playtime now (`_clock`) when both clocks have it, else by the wall clock."""
        pt, wall = _clock(msg, received)
        ages = [pt - s[0] if pt is not None and s[0] is not None else wall - s[1] for s in self.seen.values()]
        return max([self.settle - a for a in ages] + [0.0])

    def hold(self, link, msg: dict, fps: int, received: float | None = None) -> tuple[dict | None, float]:
        """Waits (``wait``) until no pile card's reset is `pending` (at most `SOULS_HOLD_MAX` of the game's playtime) or,
        without the bridge mod's report, until `left` is 0 (at most `DISCARD_HOLD_WAITS` commands); returns the game's
        last message (None: the game closed stdin; one with ``error``: the game refused ``wait``) and the seconds of the
        hold (0.0 when there was nothing to wait for)."""
        if self.pending(msg) is not None:
            return self._hold_souls(link, msg, fps, received)
        return self._hold_clock(link, msg, fps, received)

    def _hold_clock(self, link, msg: dict, fps: int, received: float | None) -> tuple[dict | None, float]:
        """`hold` by the clock (`left`), without the bridge mod's report."""
        need = self.left(msg, received)
        if need <= 0:
            return msg, 0.0
        version = ((msg.get("game_state") or {}).get("selfsts") or {}).get("version", 1)
        why = f"its report of the {self.things} is off (the game's log says why)" if version >= self.mod_version else \
            f"its version {self.mod_version} reports the {self.things} themselves: java/bridge-mod/build.sh"
        link.log(f"{self.label}: holding {need:.2f} s for the {self.name} pile's {self.things} to {self.verb}, by the clock "
                 f"({self.why}; the bridge mod is version {version}: {why})")
        t0 = _clock(msg, received)
        for _ in range(DISCARD_HOLD_WAITS):
            link.send(f"wait {max(2, math.ceil(need * fps) + 1)}")
            msg = link.recv()
            if msg is None or "error" in msg:
                return msg, 0.0
            received = getattr(link, "t_recv", None)
            self.observe(msg, received)
            need = self.left(msg, received)
            if need <= 0:
                break
        t1 = _clock(msg, received)
        return msg, round(t1[0] - t0[0] if t0[0] is not None and t1[0] is not None else t1[1] - t0[1], 2)

    def _hold_souls(self, link, msg: dict, fps: int, received: float | None) -> tuple[dict | None, float]:
        """`hold` on the bridge mod's report (`pending`); the clock's (`_hold_clock`) from there if the report goes
        away mid-hold (the mod's report off after an error)."""
        waiting = self.pending(msg)
        if not waiting:
            return msg, 0.0
        link.log(f"{self.label}: waiting for the {self.things} of {len(waiting)} {self.name}-pile card(s) to {self.verb} "
                 f"(the bridge mod's report: {self.why})")
        t0 = _clock(msg, received)
        frames = max(2, round(SOULS_POLL_FRAMES * fps / 60))
        held = 0.0
        for _ in range(2 * math.ceil(SOULS_HOLD_MAX * fps / frames)):  # (a game whose playtime stands still)
            link.send(f"wait {frames}")
            msg = link.recv()
            if msg is None or "error" in msg:
                return msg, 0.0
            received = getattr(link, "t_recv", None)
            self.observe(msg, received)
            t1 = _clock(msg, received)
            held = t1[0] - t0[0] if t0[0] is not None and t1[0] is not None else t1[1] - t0[1]
            waiting = self.pending(msg)
            if waiting is None:
                msg, more = self._hold_clock(link, msg, fps, received)
                return msg, round(held + more, 2)
            if not waiting:
                break
            if held >= SOULS_HOLD_MAX:
                link.log(f"{self.label}: {len(waiting)} {self.name}-pile {self.thing}(s) still pending after {held:.1f} s: "
                         f"{self.goes} goes now")
                break
        else:
            link.log(f"{self.label}: {len(waiting)} {self.name}-pile {self.thing}(s) still pending after "
                     f"{2 * math.ceil(SOULS_HOLD_MAX * fps / frames)} waits ({held:.1f} s of playtime): {self.goes} goes now")
        return msg, round(held, 2)


def _input_index(sh, ep=None) -> int:
    """The global input index of a record (`shadow.input_index`): the replica's, or engine episode ``ep``'s step (a
    replayed copy of the replica), past the inputs before the shadow's last adoption."""
    return getattr(sh, "inputs_offset", 0) + (sh.replica if ep is None else ep).step


def soul_race_repair(sh, found: list[dict], hazards: list[dict], floor: int, link) -> str | None:
    """`SoulRace`'s repair of the differences ``found`` (`SoulRace.differences`): each card takes
    the soul's reset (`Shadow.set_card_cost`, the replica and the env), recorded in ``hazards``
    (``soul_race``: the floor, the input, the card and its place, the engine's cost fields
    (`COST_FIELDS`), the game's ``costForTurn`` and the fields ``adopted``) and on ``link``. None when it repaired; else why not (a difference the reset does not
    explain, or the env past the replica's decision), changing nothing."""
    if any(d["repair"] is None for d in found):
        return "a window card's cost is not the soul's reset"
    if len(sh.inputs) != sh.replica.step:
        return f"the env applied {len(sh.inputs) - sh.replica.step} inputs past the replica's"
    for d in found:
        sh.set_card_cost(d["pile"], d["index"], *d["repair"])
        hazards.append({"hazard": "soul_race", "floor": floor, "input": _input_index(sh),
                        "card": {"id": d["id"], "upgrades": d["upgrades"], "pile": d["pile"], "index": d["index"]},
                        "engine": d["engine"], "game_cost_for_turn": d["game_cost_for_turn"],
                        "adopted": d["repair"]})
        link.log(f"hazard soul_race at input {_input_index(sh)}: {d['id']} ({d['pile']} {d['index']}) costs "
                 f"{d['game_cost_for_turn']} for the turn in the game, {d['engine'][1]} in the engine (the game's "
                 f"soul landed after the card's draw): the engine takes cost {d['repair'][0]}, costForTurn "
                 f"{d['repair'][1]}, isCostModifiedForTurn false")
    return None


# The RNG stream each frame-time hazard moves in the real game (DEVIATIONS §5; DESIGN V20;
# `darkling_queue`: DEVIATIONS §1 class 8).
HAZARD_STREAMS = {"discovery": frozenset({"cardRandomRng"}), "curse_preview": frozenset({"cardRng"}),
                  "darkling_queue": frozenset({"aiRng"})}

# The hazards `HazardTracker.confirm` decides after the input has run.
AFTER_HAZARDS = frozenset({"darkling_queue"})

# The hazards after which the game's stream may be behind the engine's: the engine (R-DEATH) runs
# every queued half-dead Darkling turn of a dead group, the real game drops the one in progress
# when the death timer expires (DEVIATIONS §1 class 8), so it can have drawn fewer.
BEHIND_HAZARDS = frozenset({"darkling_queue"})

# How many draws apart a hazard's resync may find the two streams (`xs128_ahead`'s ``limit``):
# a Discovery screen draws without bound, a Darkling group's cut turns 0-2 measured (one or a few
# RollMoves, each at least one draw), so a wider gap there is no such cut.
HAZARD_LIMITS = {"darkling_queue": 8}


def resync_streams(sh, eng: dict, game_rng: dict, streams: list[str], hazard: str | None, link) -> bool:
    """The resync after a frame-time ``hazard`` (`HAZARD_STREAMS`): the replica and the env take
    the game's ``streams`` (`Shadow.set_rng`) when each game stream is reachable from the
    engine's by `xs128_ahead` (ahead; or, after a `BEHIND_HAZARDS` hazard, behind: the engine's
    reachable from the game's), within the hazard's `HAZARD_LIMITS`, and each resync is logged in
    ``sh.resyncs`` (``class``: the hazard;
    ``draws``: how far the game is ahead, negative when behind). False, changing nothing, when a
    stream is not reachable."""
    dist = {}
    limit = HAZARD_LIMITS.get(hazard, 10_000)
    for n in streams:
        ahead = xs128_ahead(eng["rng"][n], game_rng[n], limit)
        if ahead is None and hazard in BEHIND_HAZARDS:
            behind = xs128_ahead(game_rng[n], eng["rng"][n], limit)
            ahead = None if behind is None else -behind
        dist[n] = ahead
    if any(v is None for v in dist.values()):
        return False
    for name in streams:
        s0, s1, counter = game_rng[name]
        sh.resyncs.append({
            "class": hazard, "stream": name, "floor": eng["run"]["floor"], "input": _input_index(sh),
            "engine": eng["rng"][name], "game": [s0, s1, counter], "draws": dist[name],
            # Env inputs past the replica's ran on the old stream: the check after the step (env
            # against replica) catches one that drew it.
            "env_ahead": len(sh.inputs) - sh.replica.step,
        })
        d = dist[name]
        where = f"{d} draws ahead in the game" if d >= 0 else f"{-d} draws behind in the game"
        link.log(f"resync {name} ({hazard}) at input {_input_index(sh)}: {where}")
        sh.set_rng(name, s0, s1, counter)
    return True


# How far from the counters' gap `discovery_replay` looks for the game's offset: the two differ only
# by the redraws of repeated cards (a set draws until it holds three distinct cards), a few draws
# at most.
REPLAY_SPAN = 16


def discovery_closes(x: str) -> bool:
    """Whether engine input ``x`` at a Discovery screen closes it (a pick or the skip), after which
    the game's DiscoveryAction runs on and generates; a potion's discard there leaves the screen up."""
    return x == "skip" or x.startswith("pick choice ")


def replay_wanted(diffs: list[str]) -> bool:
    """Whether ``diffs`` after a Discovery screen's pick or skip are `discovery_replay`'s case: ``cardRandomRng`` is the
    one stream that differs, whatever differs with it. **Tried first, every time** (the user, 2026-11-18): before, a
    drifted stream alone was resynced after the input (`resync_streams`) and only a drift with other differences was
    replayed, so a use of the drifted stream inside the input that the comparator does not see stayed wrong (the card
    Ink Bottle drew inside the pick under Snecko Eye's Confusion, its cost from the drifted stream: bridge_1795015045,
    floor 39 silently, floor 45 its desync). The replay at the game's offset gives the engine the game's exact state;
    when no offset does, a stream alone is still resynced as before."""
    streams = [d.split()[1].rstrip(":") for d in diffs if d.startswith("rng ")]
    return streams == ["cardRandomRng"]


def discovery_replay(sh, pre, x: str, at: int, game_rng: dict, differs, link) -> str | None:
    """The replay of a Discovery screen's pick or skip ``x`` with the game's stream offset, for a
    drifted ``cardRandomRng`` that was drawn again inside the input (the Discovery card under Dead
    Branch: the card exhausts after its action and Dead Branch draws from the drifted stream; seed
    1XR78NT3GVKA5, floor 35), which no resync after the input can repair.

    The game's DiscoveryAction generates a set at every frame after the pick, the engine two more
    (DESIGN V20), and only the screen's first set is ever used: the others are draws thrown away.
    So an engine that throws away the same number of draws before its own two sets draws, for
    those two and for everything after them, exactly what the game drew for its last two sets and
    after: on copies of ``pre`` (the replica before ``x``) the stream is moved on by ``d`` draws
    and ``x`` applied, for ``d`` around the gap of the two counters after the original step (the
    gap itself, then one less, one more, ... within `REPLAY_SPAN`: ``d`` differs from the gap only
    by redraws of repeated cards), until a copy equals the game's message in full (``differs(ep)``
    empty: the decision, the choice count where `compare.compare` checks one, every compared field
    and every stream). Then the replica becomes that copy and the env is rebuilt with the same set
    of the stream before the input's action (``at``: the agent actions taken before it;
    `Shadow.rebuild_env`), so the policy's view and the inputs past the replica's are the replayed
    game's. Logged in ``sh.resyncs`` (``class`` ``discovery``, ``draws`` the counters' gap,
    ``replayed``, ``ahead`` the offset found, ``set`` the stream set before the input, ``[s0, s1,
    counter]``) and on ``link``. ``ahead`` is an offset that gives the game's exact state, not
    always the game's own burn: the two sets thrown away leave no trace, so several offsets can give
    that state (on bridge_1794855630's pick a burn of 24 is found at 25, the replica's hash the game's).

    What keeps it from hiding another divergence: the caller tries it only after the pick or skip
    of a DiscoveryAction's screen (`HazardTracker`'s ``discovery``, `discovery_closes`) that was
    the env's own action, and only when ``cardRandomRng`` is the one stream that differs
    (`replay_wanted`); here the game's stream must be the engine's own further on (reachable from
    the stream before the input, its counter past the engine's); the one thing changed is where
    that stream stands before the input; and nothing is adopted short of a full match. Returns
    None when it resynced, else why not, changing nothing: the caller's divergence then stands
    with its original differences.

    An engine panic on a copy (PyO3's ``PanicException``, a ``BaseException``) skips that offset;
    one in the rebuild fails the replay. A copy that ends the run other than in VICTORY (a death)
    skips it too: `compare.compare` checks the screen alone there, so any offset would match."""
    name = "cardRandomRng"
    before = json.loads(pre.state_json())["rng"][name]
    eng = sh.replica_state()
    engine, game = eng["rng"][name], game_rng[name]
    gap = game[2] - engine[2]
    if gap <= 0:
        return f"the game's {name} is not past the engine's (counters {game[2]} and {engine[2]})"
    total = xs128_ahead(before, game)
    if total is None:
        return f"the game's {name} is not the engine's stream further on"
    found, tried = None, 0
    for d in [gap] + [gap + s * j for j in range(1, REPLAY_SPAN + 1) for s in (-1, 1)]:
        if not 1 <= d <= total:
            continue
        ep = pre.copy()
        stream = xs128_step(before, d)
        ep.set_rng(name, *stream)
        try:
            ep.act(x)
        except BaseException as e:  # PanicException too (docs)
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            continue
        if ep.kind == "TERMINAL" and ep.outcome != "VICTORY":
            continue  # nothing but the screen compared (docs)
        tried += 1
        if not differs(ep):
            found = (d, stream, ep)
            break
    if found is None:
        return (f"no offset of {name} within {REPLAY_SPAN} draws of the counters' gap ({gap}) gives the game's "
                f"state ({tried} tried)")
    d, stream, ep = found
    # The env's set goes before the input's action, in the sets' order (`Shadow.sets`, the mirrors).
    k = sum(1 for r in sh.rng_sets if r[0] <= at)
    sh.rng_sets.insert(k, (at, name, *stream))
    replica, sh.replica = sh.replica, ep  # rebuild_env checks the inputs the replica applied
    why = None
    try:
        env = sh.rebuild_env(sh.unseeded_overrides)
        rng = json.loads(ep.state_json())["rng"]
        if len(env.inputs()) == ep.step and any(list(v) != rng[n] for n, v in env.rng().items()):
            why = "the rebuilt env's streams are not the replayed replica's"
    except BaseException as e:  # PanicException too
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        why = f"the env's rebuild failed: {type(e).__name__}: {e}"
    if why is not None:
        sh.replica = replica
        del sh.rng_sets[k]
        return f"{why} (offset {d})"
    sh.use_env(env, sh.unseeded_overrides)
    sh.resyncs.append({
        "class": "discovery", "stream": name, "floor": eng["run"]["floor"], "input": _input_index(sh, ep),
        "engine": engine, "game": game, "draws": gap, "replayed": True, "ahead": d, "tried": tried,
        "set": list(stream), "env_ahead": len(sh.inputs) - ep.step,
    })
    link.log(f"resync {name} (discovery) at input {_input_index(sh, ep)}: {gap} draws ahead in the game and drawn again inside "
             f"the input; the input replayed with the stream {d} draws on gives the game's state (the env replayed "
             f"{len(sh.actions)} actions)")
    return None


def replay_trackers(replay: dict, now: dict, step: int, soul: SoulRace, ethereal: EtherealOrder,
                    hazards: list[dict], link) -> None:
    """After an accepted `discovery_replay` of the input ``replay`` describes (`_play`'s:
    ``before`` the state before the input, ``trackers`` `SoulRace`'s and `EtherealOrder`'s
    attributes before the input's end, ``stale`` the ``ethereal_order`` hazard that end appended
    or None), the trackers are put back as they stood and told of the replayed end instead (``now``:
    the replayed replica, at input ``step``): the stale hazard dropped from ``hazards``, the
    replayed end's appended and logged (`ethereal_end`). A pick can end the turn (the Discovery
    card as the turn's 12th card under Time Eater's Time Warp: J:actions/utility/UseCardAction.java:
    85-92, J:powers/TimeWarpPower.java:44-51), so either end can turn the exhaust pile's tolerance
    on where the other does not."""
    vars(soul).update(replay["trackers"][0])
    vars(ethereal).update(replay["trackers"][1])
    if replay["stale"] is not None:
        hazards.remove(replay["stale"])
    soul.after(replay["before"], now)
    ethereal_end(ethereal, replay["before"], now, step, hazards, link)


# How many cuts of a fight end's tail `tail_cut_resync` tries: the action manager's updates behind
# the kill (24 in bridge_1794871073's Reaper kill of two Spikers under Charon's Ashes).
TAIL_CUT_SPAN = 512


def basically_dead(state: dict) -> bool:
    """``MonsterGroup.areMonstersBasicallyDead`` of a canonical state with monsters: every monster
    is dying or escaping (J:monsters/MonsterGroup.java). From the input that makes it true the
    real game's death and escape timers run against the action queue (`tail_cut_resync`)."""
    mons = state.get("monsters") or []
    return bool(mons) and all(m.get("is_dying") or m.get("is_escaping") or m.get("escaped") for m in mons)


def tail_cut_resync(sh, pre, x: str, at: int, diffs: list[str], differs, link) -> str | None:
    """The resync after an input ``x`` that ended a fight (`basically_dead` after it and not
    before) and left the engine's state other than the game's (``diffs``), for the real game's cut
    of the queue behind the kill (docs/DEVIATIONS.md §1 class 2).

    Once every monster is dying the game's death timers (1.0 s each under FAST_MODE,
    J:monsters/AbstractMonster.java:1122-1126) run against the actions still queued: the Thorns
    hits on the attacker, the card's ``UseCardAction`` and what its exhaust queues, Reaper's
    ``HealAction`` (`clearPostCombatActions` keeps those). When a timer expires first,
    ``endBattle``'s ``actionManager.clear()`` drops the rest (:1031-1035,
    J:rooms/AbstractRoom.java:489), at a point that depends on the frame rate. The engine keeps no
    timer and drains the queue before the deaths finalise (R-DEATH), which is the game at 60 fps
    for a short tail and not for a long one: in bridge_1794871073 (seed 1TYTA8L2B09DP, floor 39)
    Reaper killed two Spikers under Charon's Ashes, the tail ran about 1.15 s, and the game ended
    the fight without the heal (HP 123 for the engine's 137).

    On copies of ``pre`` (the replica before ``x``) the cut is armed for ``k`` = 0, 1, ... calls of
    the action manager's ``update()`` behind the kill (`EngineEpisode.set_tail_cut`) and ``x``
    applied, until a copy's tail drains before its cut (the tail's length; at most
    `TAIL_CUT_SPAN`). The copies that equal the game's message in full (``differs(ep)`` empty: the
    decision, every compared field and every stream) are the game's cut as far as it can be told
    apart; the replica becomes the last of them (the longest tail that gives the game's state)
    and the env is rebuilt with the cut armed before the action ``at`` that ended the fight
    (``sh.cut_sets``; `Shadow.rebuild_env`), so the policy's view and the inputs past the
    replica's are the cut game's. Logged in ``sh.resyncs`` (``class`` ``tail_cut``, ``stream``
    None, ``updates`` the cut adopted, ``cuts`` the first and the last that match and ``matches``
    how many do (one range when it is their span), ``tail`` the tail's length (the calls to the
    manager's idleness: the last few change no state), ``hp`` the engine's and the game's,
    ``diffs`` the differences that led here) and on ``link``. The cut is recorded by its agent
    action, which holds one fight end (an action whose automatic steps ended a second fight would
    spend the cut on the first: `Shadow.rebuild_env` cannot tell).

    What keeps it from hiding another divergence: it is tried only after the input that ended a
    fight; every candidate is the engine's own play of that input, less a suffix of the queue
    behind the kill, which is what the game's expired timer leaves; and nothing is adopted short
    of a full match. What it can hide: an action in that queue the game never had (each resync is
    in the result's ``resyncs`` to be read). Returns None when it resynced, else why not, changing
    nothing: the caller's divergence then stands with its original differences.

    An engine panic on a copy (PyO3's ``PanicException``, a ``BaseException``) skips that cut; one
    in the rebuild fails the resync. A copy that ends the run other than in VICTORY (a death in
    the tail) is skipped too: `compare.compare` checks the screen alone there."""
    engine = sh.replica_state()
    found, tail = [], None
    for k in range(TAIL_CUT_SPAN + 1):
        ep = pre.copy()
        ep.set_tail_cut(k)
        try:
            ep.act(x)
        except BaseException as e:  # PanicException too (docs)
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            continue
        cut = ep.tail_cut()
        if cut["left"] is not None or not cut["cut"]:
            # No fight end under the cut (a death in the tail: still armed), or the tail drained
            # first: the copy is the replica's own step, and so is every longer cut's.
            tail = k
            break
        if ep.kind == "TERMINAL" and ep.outcome != "VICTORY":
            continue  # nothing but the screen compared (docs)
        if not differs(ep):
            found.append((k, ep))
    length = f"{tail} updates" if tail is not None else f"over {TAIL_CUT_SPAN} updates"
    if not found:
        return f"no cut of the queue behind the kill ({length}) gives the game's state"
    k, ep = found[-1]
    cut = (at, k)
    sh.cut_sets.append(cut)
    replica, sh.replica = sh.replica, ep  # rebuild_env checks the inputs the replica applied
    try:
        env = sh.rebuild_env(sh.unseeded_overrides)
    except BaseException as e:  # PanicException too
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        sh.replica = replica
        sh.cut_sets.remove(cut)
        return f"the env's rebuild with the cut after {k} updates failed: {type(e).__name__}: {e}"
    sh.use_env(env, sh.unseeded_overrides)
    st = json.loads(ep.state_json())
    hp = [engine["player"]["hp"], st["player"]["hp"]]
    sh.resyncs.append({
        "class": "tail_cut", "stream": None, "floor": st["run"]["floor"], "input": _input_index(sh, ep),
        "updates": k, "cuts": [found[0][0], k], "matches": len(found), "tail": tail, "hp": hp, "diffs": list(diffs),
        "env_ahead": len(sh.inputs) - ep.step,
    })
    link.log(f"resync tail cut at input {_input_index(sh, ep)}: the game ended the fight with the queue behind the kill cut "
             f"(its death timer ran out first): cuts {found[0][0]}-{k} of its {length} give the game's state "
             f"(hp {hp[1]}, the engine's {hp[0]}); the env replayed {len(sh.actions)} actions with the cut")
    return None


def courier_purchase(kind: str, eng: dict, x: str) -> bool:
    """Whether engine input ``x`` at decision ``kind`` (state ``eng``) buys a colored card under
    The Courier: the shop screen's ``opt i`` on a slot of ``coloredCards``, which the real game
    restocks through ``getCardFromPool(rollRarity(), type, false)``, an unseeded
    ``MathUtils.random`` pick (DESIGN §4.12 R-COURIER; a colorless slot's restock is seeded)."""
    if kind != "SHOP" or eng["ui"].get("screen") != "SHOP" or not x.startswith("opt "):
        return False
    if not any(r["id"] == "The Courier" for r in eng["player"]["relics"]):
        return False
    return int(x.split()[1]) < len((eng["ui"].get("shop") or {}).get("colored_cards") or [])


def courier_resync(sh, pre, x: str, differs, link) -> str | None:
    """The resync after a Courier restock (`courier_purchase` ``x``) that differs from the
    game's: the engine draws the restocked card's index on its seeded ``logic_unseeded``, the
    real game on the unseeded ``MathUtils.random``, which no seed reproduces; the rarity, price
    and upgrade come from seeded streams and match. On copies of ``pre`` (the replica before
    ``x``), each value ``k`` of the purchase's one draw (``0..=range``, the replica's
    ``unseeded()``) is set as an override and ``x`` applied, until a copy's state equals the game's
    (``differs(ep)`` empty). Then the replica becomes that copy and the env, which ran past the
    purchase, is rebuilt with the override (`Shadow.rebuild_env`); the resync is logged in
    ``sh.resyncs`` (``class`` ``courier``, ``stream`` ``logicUnseeded``, ``draw``, ``range``, the
    engine's and the game's ``k`` and cards) and on ``link``. Returns None when it resynced, else
    why not (the purchase did not draw exactly once, no single ``k`` matches, or the env's rebuild
    failed), changing nothing; the caller's report says it (``why``).

    An engine panic on a copy (PyO3's ``PanicException``, a ``BaseException``: ``EngineEpisode.act``
    has no ``catch_unwind``; an override is always in range here, so none is expected) skips that
    ``k``; one in the rebuild fails the resync."""
    n0 = pre.unseeded()["count"]
    u = sh.replica.unseeded()
    if u["count"] != n0 + 1 or u["last_range"] is None:
        why = f"{x!r} made {u['count'] - n0} unseeded draws, not one"
        link.log(f"courier: {why}: no resync")
        return why
    slot = int(x.split()[1])

    def restocked(ep) -> list:
        st = json.loads(ep.state_json())
        c = st["cards"][st["ui"]["shop"]["colored_cards"][slot]]
        return [c["id"], c["times_upgraded"]]

    found, engine_k = [], None
    for k in range(u["last_range"] + 1):
        ep = pre.copy()
        ep.set_unseeded_overrides(sh.unseeded_overrides + [(n0, k)])
        try:
            ep.act(x)
        except BaseException as e:  # PanicException too (docs)
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            link.log(f"courier: {x!r} with draw {n0} = {k} failed on the engine: {type(e).__name__}: {e}")
            continue
        if ep.hash == sh.replica.hash:
            engine_k = k
        elif not differs(ep):
            found.append((k, ep))
    if len(found) != 1:
        why = f"no single value of draw {n0} (0..={u['last_range']}) restocks the game's card ({len(found)} match)"
        link.log(f"courier: {why}: no resync")
        return why
    k, ep = found[0]
    overrides = sh.unseeded_overrides + [(n0, k)]
    replica, sh.replica = sh.replica, ep  # rebuild_env checks the inputs the replica applied
    try:
        env = sh.rebuild_env(overrides)
    except BaseException as e:  # PanicException too
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        sh.replica = replica
        why = f"the env's rebuild with draw {n0} = {k} failed: {type(e).__name__}: {e}"
        link.log(f"courier: {why}: no resync")
        return why
    sh.use_env(env, overrides)
    st = json.loads(ep.state_json())
    entry = {
        "class": "courier", "stream": "logicUnseeded", "floor": st["run"]["floor"], "input": _input_index(sh, ep),
        "draw": n0, "range": u["last_range"], "engine": engine_k, "game": k,
        "card": {"engine": restocked(replica), "game": restocked(ep)},
        "env_ahead": len(sh.inputs) - ep.step,
    }
    sh.resyncs.append(entry)
    link.log(f"resync courier at input {_input_index(sh, ep)}: The Courier restocked {entry['card']['game'][0]} in the game, "
             f"{entry['card']['engine'][0]} in the engine (draw {n0}: {k} of 0..{u['last_range']}, the engine's "
             f"{engine_k}); the env replayed {len(sh.actions)} actions with the game's draw")
    return None


_M64 = (1 << 64) - 1


def xs128_ahead(engine: list[int], game: list[int], limit: int = 10_000) -> int | None:
    """How many generator steps the game's stream ``[s0, s1, counter]`` is ahead of the engine's
    (RandomXS128.nextLong: every draw of the game's Random is one step), or None when its counter
    is behind or its state is not reachable within ``limit`` steps."""
    if game[2] < engine[2]:
        return None
    a, b = engine[0] & _M64, engine[1] & _M64
    want = (game[0] & _M64, game[1] & _M64)
    for n in range(limit + 1):
        if (a, b) == want:
            return n
        s1, s0 = a, b
        s1 ^= (s1 << 23) & _M64
        a, b = s0, (s1 ^ s0 ^ (s1 >> 17) ^ (s0 >> 26)) & _M64
    return None


def xs128_step(state: list[int], n: int) -> list[int]:
    """Stream ``[s0, s1, counter]`` after ``n`` more draws (RandomXS128.nextLong, as `xs128_ahead`
    steps it; signed 64-bit words, the counter ``n`` higher)."""
    a, b = state[0] & _M64, state[1] & _M64
    for _ in range(n):
        s1, s0 = a, b
        s1 ^= (s1 << 23) & _M64
        a, b = s0, (s1 ^ s0 ^ (s1 >> 17) ^ (s0 >> 26)) & _M64
    return [v - (1 << 64) if v >> 63 else v for v in (a, b)] + [state[2] + n]


def rng_only(diffs: list[str], allowed: frozenset[str]) -> list[str]:
    """The streams of ``diffs`` when every difference is an RNG stream in ``allowed``, else []."""
    names = []
    for d in diffs:
        if not d.startswith("rng "):
            return []
        name = d.split()[1].rstrip(":")
        if name not in allowed:
            return []
        names.append(name)
    return names


# The CARD_CHOICE actions that generate their offer once, in their first call, and draw nothing
# per frame after the pick (J:actions/unique/CodexAction.java:24-26; J:actions/utility/
# ChooseOneColorless.java:23-24; the Watcher's Foreign Influence, J:actions/watcher/ForeignInfluenceAction.java:25-27,
# a skippable ``customCombatOpen`` like the Codex's), unlike DiscoveryAction (J:actions/unique/DiscoveryAction.java:
# 38-43): no frame-time hazard (`HazardTracker`). Engine class names (the state's ``am.current``).
ONCE_CHOICES = frozenset({"actions.unique.CodexAction", "actions.utility.ChooseOneColorless",
                          "actions.watcher.ForeignInfluenceAction"})


# Curse ids in the Ironclad's scope (a transform grid previewing one draws cardRng per 0.1 s).
CURSES = {"AscendersBane", "Clumsy", "CurseOfTheBell", "Decay", "Doubt", "Injury", "Necronomicurse",
          "Normality", "Pain", "Parasite", "Pride", "Regret", "Shame", "Writhe"}


class HazardTracker:
    """The inputs after which the real game's RNG use depends on frame time (DEVIATIONS §5, §1
    class 8):
    - ``discovery``: any input at a Discovery screen (DiscoveryAction regenerates its choices on
      every update, 16 times at 60 fps against 3 at the engine's tick; ``cardRandomRng``,
      reseeded at the next floor). Not the screens of `ONCE_CHOICES` (Nilry's Codex, Toolbox, Foreign Influence),
      which generate once, on the first call: bridge_1791764319's 66 Codex choices all matched
      ``cardRandomRng`` with no resync. The stream alone is resynced after the input
      (`resync_streams`); when the pick or skip drew it again before the next decision (Dead
      Branch after the Discovery card) the input is replayed with the stream moved on
      (`discovery_replay`);
    - ``curse_preview``: the pick of a curse in a transform grid, which brings up its confirm
      step, and that step's ``confirm`` (the preview redraws from ``cardRng`` every 0.1 s while
      shown). At the confirm step the grid's selection is already cleared (the game moves the
      card to its preview), so the pick is remembered;
    - ``darkling_queue``: the end of the turn (``end``) in a fight of Darklings alone, when the
      fight then ends in the monsters' turn (`confirm`): the group may have died to retaliation
      (Thorns, Flame Barrier) with a half-dead Darkling's turn still queued, which the engine
      (R-DEATH) runs whole and the real game cuts where its death timer expires, at a point that
      depends on the frame rate and FAST_MODE (DEVIATIONS §1 class 8; ``aiRng``). No half-dead
      Darkling is required at the turn's start: Runic Cube, Centennial Puzzle or Fire Breathing
      can half-kill a later Darkling during an earlier one's turn. The flag only allows an
      ``aiRng``-only resync within `HAZARD_LIMITS`; a fight without the cut shows no difference.

    One more hazard is tracked apart, by `SoulRace` (no RNG stream moves): ``soul_race``, a card a
    draw-pile or discard-pile effect added after the player's turn was over, whose soul's reset
    landed after the card's draw in the game (the engine lands it first). In the window from the
    end of the turn to the next turn start, when the comparator finds nothing and only such cards'
    ``costForTurn`` differs, each by exactly the reset (the game's value is the card's ``cost``),
    the engine takes the game's card (``costForTurn`` the game's, ``isCostModifiedForTurn`` false;
    `soul_race_repair`) and the run goes on; any other difference stops it as before."""

    def __init__(self) -> None:
        self.preview_curse = False

    @staticmethod
    def darklings(eng: dict) -> bool:
        """The room's monsters are all Darklings."""
        mons = eng.get("monsters") or []
        return bool(mons) and all(m.get("id") == "Darkling" for m in mons)

    def confirm(self, hazard: str, after: dict) -> bool:
        """An `AFTER_HAZARDS` hazard holds once its input has run (``after``: the replica's state):
        ``darkling_queue`` when the fight is over (the room left COMBAT)."""
        return hazard == "darkling_queue" and (after.get("room") or {}).get("phase") != "COMBAT"

    def check(self, kind: str, eng: dict, inp: str) -> str | None:
        if kind == "COMBAT_TURN" and inp == "end" and self.darklings(eng):
            return "darkling_queue"
        ui = eng["ui"]
        if kind == "CARD_CHOICE" and (ui.get("card_reward") or {}).get("discovery") and \
                ((eng.get("am") or {}).get("current") or {}).get("class") not in ONCE_CHOICES:
            return "discovery"
        g = ui.get("grid") or {}
        if kind != "GRID_SELECT" or not g.get("for_transform"):
            self.preview_curse = False
            return None
        if g.get("confirm_screen_up"):
            if inp == "confirm" and self.preview_curse:
                self.preview_curse = False
                return "curse_preview"
            return None
        if inp.startswith("pick grid "):
            target = g["target"]
            if isinstance(target, str):
                target = eng["player"][target]
            if eng["cards"][target[int(inp.split()[2])]]["id"] in CURSES:
                self.preview_curse = True
                return "curse_preview"
        return None


# The divergence classes of the fields the multi-character port's bridge compares (`classify`): each `compare` difference
# that starts with the prefix, in `compare`'s wording.
STATE_CLASSES = (("orbs: ", "orbs"), ("max orbs: ", "orbs"), ("stance: ", "stance"), ("mantra gained: ", "mantra_gained"),
                 ("orbs channeled: ", "channeled"), ("last card type: ", "last_card_type"), ("misc (", "misc"))


def classify(msg: dict, eng: dict, hazards: list[dict], diffs: list[str] | None = None, ethereal: bool = False) -> str:
    """The likely cause of a divergence: ``profile`` (the game's final act is on and the shadow's
    off, or the other way: the profile's ``_WIN`` overlay, `gamedir`), ``ethereal_tolerance`` (the
    exhaust pile or a grid, while `EtherealOrder` is active: ``ethereal``), ``calling_bell_tip`` (the game still shows Calling Bell's
    tip after the bridge's clicks, `dismiss_tip`), ``secret_portal`` (an Act-3 event room while the
    game's playtime is below Secret Portal's gate: the shrine roll may have left the portal out,
    `hold_for_portal`), ``courier`` (a shop's cards under The Courier: the game restocks a
    bought colored card by the unseeded ``MathUtils.random``, the engine by its own seeded stream,
    DEVIATIONS R-COURIER, and `courier_resync` found no value of the draw that gives the game's
    card), ``ethereal_order`` (the exhaust pile alone, in another order: the game
    exhausts the ethereal cards in hand in an unseeded shuffle's order at the end of the turn, the
    engine left to right, DEVIATIONS R-ETHEREAL), a time-dependent hazard met before it
    (``discovery`` on this floor, ``curse_preview`` earlier in the run, ``darkling_queue`` on this
    floor when only ``aiRng`` differs: its resync could not reach the game's stream), ``soul_race``
    (only cards' costs: a soul race's window, `SoulRace`, not repaired), ``card_cost`` (only the hand's or the draw
    pile's turn costs, `compare.card_costs`: a cost-only divergence, e.g. Liquid Memories' card whose soul landed after
    the pull, `PileResets`), else
    ``unexplained``.

    **The class and the other characters' state** (`STATE_CLASSES`): ``class`` first, whatever else differs (the game
    plays another class than the shadow: everything else follows from it); then, after the rules above that read a
    hazard's own fields (up to ``ethereal_order``) and before the hazards met earlier, the first difference in a field
    the bridge compares since the multi-character port names its class: ``orbs`` (the orbs or the orb slots),
    ``stance``, ``mantra_gained``, ``channeled``, ``last_card_type``, ``misc`` (a card's): such a field shows a
    divergence where it starts, often beside its first effect (Calm's exit: the energy)."""
    from .compare import _card_keys, _cm_card_keys

    gs = (msg or {}).get("game_state") or {}
    if any(d.startswith("class: ") for d in diffs or []):
        return "class"
    if any(d.startswith("final act available") for d in diffs or []):
        return "profile"
    if ethereal and any(d.startswith(("exhaust pile", "grid")) for d in diffs or []):
        return "ethereal_tolerance"
    if at_tip(msg):
        return "calling_bell_tip"
    pt = gs.get("playtime")
    if eng["run"]["act"] == 3 and isinstance(pt, (int, float)) and pt < PORTAL_PLAYTIME and not portal_open(msg) and \
            "EventRoom" in (gs.get("room_type"), eng["room"]["class"].rsplit(".", 1)[-1]):
        return "secret_portal"
    diffs = diffs or []
    if any(d.startswith("shop cards") for d in diffs) and any(r["id"] == "The Courier" for r in eng["player"]["relics"]):
        return "courier"
    if diffs and all(d.startswith("card cost") for d in diffs):
        return "soul_race"
    if diffs and all(d.startswith("cost (") for d in diffs):
        return "card_cost"
    cs = gs.get("combat_state")
    if diffs and cs and all(d.startswith("exhaust pile") for d in diffs):
        ours, theirs = _card_keys(eng["cards"], eng["player"]["exhaust"]), _cm_card_keys(cs.get("exhaust_pile") or [])
        if ours != theirs and sorted(ours) == sorted(theirs):
            return "ethereal_order"
    for d in diffs:
        for prefix, cls in STATE_CLASSES:
            if d.startswith(prefix):
                return cls
    floor = eng["run"]["floor"]
    if any(h["hazard"] == "discovery" and h["floor"] == floor for h in hazards):
        return "discovery"
    if diffs and all(d.startswith("rng aiRng") for d in diffs) and \
            any(h["hazard"] == "darkling_queue" and h["floor"] == floor for h in hazards):
        return "darkling_queue"
    if any(h["hazard"] == "curse_preview" for h in hazards):
        return "curse_preview"
    return "unexplained"


# The flat action layout (crates/sts-env/src/layout.rs).
END_TURN, PLAYS, POTIONS = 0, range(1, 71), range(71, 111)


def choose_random(policy: str, mask, rng) -> int:
    """``random``: uniform over the legal actions. ``biased``: the same, but ending the turn
    weighs 0.05 and a potion verb 0.2 while a card can be played, so random play lives long
    enough to reach shops, elites, campfires and the boss."""
    import numpy as np

    legal = np.flatnonzero(mask)
    if policy == "random":
        return int(rng.choice(legal))
    if policy != "biased":
        raise ValueError(f"unknown policy {policy!r}")
    w = np.ones(len(legal))
    if any(a in PLAYS for a in legal):
        w[legal == END_TURN] = 0.05
        w[(legal >= POTIONS.start) & (legal < POTIONS.stop)] = 0.2
    return int(rng.choice(legal, p=w / w.sum()))


def main() -> int:
    job_path = Path(sys.argv[1])
    job = json.loads(job_path.read_text())
    out = Path(job["out"])
    # The RNG Fix mod (sts_bridge.rngfix: play only). The job is this run's whole word: with ``rng_fix`` the game runs
    # the mod and the shadow seeds its streams as the mod does, this process's engine and its workers' (they inherit
    # the variable); without it the variable is removed. (An engine built without the mode stops the run here rather
    # than at the first comparison. Before `Link` starts its thread on stdin: the engine's library is loaded here, and
    # a Windows build of it with the GNU toolchain does not load while another thread waits in a read of a pipe.)
    import os

    from . import rngfix

    rngfix.ask(os.environ, bool(job.get("rng_fix")))
    try:
        rng_fix = rngfix.apply()
    except SystemExit as e:  # (this environment's engine has no such mode: the run's result says so)
        (out / "result.json").write_text(json.dumps({"ok": False, "why": f"--rng-fix: {e}"}, indent=2) + "\n")
        raise
    link = Link(out)
    link.log(f"agent up: {job}")
    if job.get("rng_fix"):
        link.log(f"the RNG Fix mod's seeding: {rng_fix}")
    sys.stdout.write("ready\n")
    sys.stdout.flush()
    try:
        result = {"log": run_log, "shadow": run_shadow}[job["mode"]](job, link)
    except Exception:
        link.log(traceback.format_exc())
        result = {"ok": False, "why": "agent exception", "trace": traceback.format_exc()}
    link.log(f"result: {result}")
    link.messages.flush()
    tmp = out / "result.json.tmp"
    tmp.write_text(json.dumps(result, indent=2) + "\n")
    tmp.rename(out / "result.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
