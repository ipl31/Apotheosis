"""Ghostlight's end of the bridge: an outside director (the stream's performance director) decides WHEN each of the
network's decisions is played. The network still decides WHAT is played, and the agent keeps its own shadow, its
synchronization, its command translation and its recovery: nothing here touches them.

``launch --performer HOST:PORT`` (the job's ``performer``) connects the agent to a director listening on TCP on this
machine. Without it nothing of this module is imported and the agent plays as upstream's does.

**The wire** is JSON lines both ways, UTF-8, one object a line, protocol `PROTOCOL`. Every message of the agent's carries
``session``, an identifier drawn when this process starts: an answer made for another run or another process can never
release a decision of this one.

The agent sends:

- ``hello``: once per connection. ``protocol``, ``session``, the run (``seed``, ``ascension``, ``character``,
  ``search``), ``on_lost``, and ``held``: the ``id`` of the decision it holds while it reconnects, else null.
- ``thinking``: **the settled boundary.** Every input of the previous decision has been sent to the game, has settled and
  has been compared, and the network is about to choose at decision ``decision`` (``kind``). ``settled`` is the ``id`` of
  the decision whose inputs those were (null before the first). It is sent BEFORE the network runs, so the director
  never waits for the next inference to learn that the last action is over. At the run's end there is no ``thinking``:
  ``finish`` is the boundary.
- ``decision``: the choice, held until released. ``id`` (counts the gates of this session; a decision made again after a
  resync gets a new one), ``decision``, ``kind``, ``floor``, ``action``, ``label``, ``legal`` (how many actions the game
  allowed), ``forced`` (true when that is one), ``p`` (the policy's probability of the action played, when the network's
  own pass is at hand), ``alternatives`` (its top actions with their probabilities), ``think_s``, and where they apply
  ``net_choice`` (the free-kill taker played another action than the network's), ``search``, ``estimate``; and
  ``observable``: what a player could see on the screen (`observable`), nothing else.
  **The agent then blocks** until the director answers ``{"type": "go", "session": S, "id": N}`` for exactly this
  session and this id. The game stands at its decision meanwhile.
- ``hb``: every `HEARTBEAT` seconds while a decision is held (``held``, ``waited_s``).
- ``step``: one engine input sent, settled and compared. ``id`` (the released decision it belongs to), ``own`` (true:
  the released action's own input; false: a step the game's rules force behind it), ``input``, ``command``, ``kind``,
  ``next``, and the game after it: ``floor``, ``hp``, ``max_hp``, ``gold``, ``screen``, ``room_phase``.
- ``event``: ``cancelled`` (the held or just released decision will not be played: the human took it), ``resync`` (a
  refusal's resync or a recovery: the game's state was adopted, and the last released action may never have reached the
  game; the next ``decision`` may be the same one made again).
- ``rejected``: an answer of the director's that released nothing, and why (a stale, duplicate, foreign or malformed one).
- ``finish``: the run's result; the connection closes.

The director sends:

- ``go``: ``{"type": "go", "session": S, "id": N}``. Releases the held decision when both match; anything else is
  answered ``rejected`` and changes nothing. One ``go`` releases one decision: a second copy of it finds nothing held.
- ``stop``: ``{"type": "stop", "why": "..."}`` (``session``, when given, must match). The run ends at the gate: a held
  decision is not played, and one sent between gates ends the run at the next gate.
- ``hb``: its heartbeat. Once a connection has carried one, a director silent for ``performer_silence`` seconds is
  treated as lost (a director that never sends any is never judged by its silence).

**The estimates are not action values.** ``p`` and ``alternatives`` are the policy's preferences among the legal
actions: how strongly the network leans, not a chance of winning. ``estimate`` is the win-probability display's point
for the STATE (``kind`` ``map``: at a map selection screen; ``turn``: at the first decision of a fight's turn;
`sts_bridge.wtrack`), present only at those decisions and only when that display is on. Nothing here says what an
action is worth.

**A lost director** (``performer_on_lost``): ``hold`` (the default) keeps the decision held and reconnects every
`RECONNECT` seconds, sending ``hello`` and the held decision again; ``go`` releases it and plays on unpaced until the
director is back (an explicit choice: never the default). The wait is never a blocking read: every `POLL` seconds the
gate looks at the director's answers, at its own heartbeat, and at the game's end of the bridge, so a held run still
ends when the game closes (``closed``) or the director says ``stop``.

**Never write to stdout here**: stdout is CommunicationMod's protocol (`agent` module docs). Logs go to ``agent.log``.
Notifications other than the gate are best effort: one that cannot go is logged, never the run's problem.
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid

PROTOCOL = 2
RECONNECT = 2.0  # seconds between reconnection attempts while a decision is held (and, on_lost go, between gates)
# A reconnection's connect timeout. The director is on this machine: a listening one answers at once. Windows answers
# a connect to a closed loopback port only after about 2 s (it retries the SYN), where Linux refuses at once; without
# this bound every unpaced decision of ``on_lost go`` cost those 2 s.
RECONNECT_TIMEOUT = 0.5
HEARTBEAT = 2.0  # seconds between the agent's heartbeats while a decision is held
POLL = 0.25  # the gate's wake-up: the director's answers, the heartbeat, the game's closure
SILENCE = 10.0  # a director that sends heartbeats and then none for this long is lost (``performer_silence``)
ALTERNATIVES = 3  # how many of the policy's top actions the decision carries
MAX_LINE = 1 << 20  # a director's line longer than this is not one of ours: the connection is dropped

GO, STOP, CLOSED = "go", "stop", "closed"  # `Performer.gate`'s verdicts

# ---- what a player could see ------------------------------------------------------------------------------------
# An ALLOWLIST: a key of the game's message that is not named here never leaves the agent. The message itself holds
# more than the screen shows (the draw pile in its true order, the bridge mod's RNG streams and its other fields, the
# seed), and the narrator must not be able to say what the player could not know.
_TOP = ("floor", "act", "act_boss", "ascension_level", "current_hp", "max_hp", "gold", "class", "room_type",
        "room_phase", "screen_type", "is_screen_up")
_CARD = ("name", "id", "cost", "type", "rarity", "upgrades", "exhausts", "ethereal", "is_playable", "has_target")
_POWER = ("id", "name", "amount")
_RELIC = ("id", "name", "counter")
_POTION = ("id", "name", "can_use", "can_discard", "requires_target")
_PLAYER = ("current_hp", "max_hp", "block", "energy")
_MONSTER = ("id", "name", "current_hp", "max_hp", "block", "is_gone", "half_dead")
# A monster's intent and its numbers are on the screen, unless Runic Dome hides them.
_INTENT = ("intent", "move_base_damage", "move_adjusted_damage", "move_hits")
_COMBAT = ("turn", "cards_discarded_this_turn", "times_damaged")
_NODE = ("x", "y", "symbol")
_SHOP_ITEM = ("id", "name", "price")
# A screen's own fields, by CommunicationMod's screen type: scalars copied as they are.
_SCREEN = {
    "EVENT": ("event_name", "event_id", "body_text"),
    "CARD_REWARD": ("bowl_available", "skip_available"),
    "MAP": ("boss_available", "first_node_chosen"),
    "SHOP_SCREEN": ("purge_available", "purge_cost"),
    "REST": ("has_rested", "rest_options"),
    "CHEST": ("chest_type", "chest_open"),
    "GRID": ("num_cards", "any_number", "for_upgrade", "for_transform", "for_purge", "confirm_up"),
    "HAND_SELECT": ("max_cards", "can_pick_zero"),
    "GAME_OVER": ("score", "victory"),
}


def _pick(d, keys) -> dict:
    return {k: d[k] for k in keys if isinstance(d, dict) and k in d}


def _cards(cards, ordered: bool = True) -> list[dict]:
    """Cards by the allowlist. ``ordered`` false: a pile whose order the player cannot see (or that says nothing):
    sorted, so the order in the game's message never shows."""
    out = [_pick(c, _CARD) for c in cards or [] if isinstance(c, dict)]
    if not ordered:
        out.sort(key=lambda c: (str(c.get("name", c.get("id", ""))), int(c.get("upgrades") or 0)))
    return out


def _has_relic(gs: dict, relic_id: str) -> bool:
    return any(isinstance(r, dict) and r.get("id") == relic_id for r in gs.get("relics") or [])


def observable(gs: dict | None) -> dict:
    """What a player could see at the game's state ``gs`` (CommunicationMod's ``game_state``), by the allowlist above:
    the run's public numbers, the relics, potions and deck, and in a fight the hand, the monsters with their shown
    intents, and the three piles **without their order** (a count and the cards sorted by name: the draw pile's order
    is the next draws). Left out by construction: the seed, the RNG streams and every other field of the bridge
    mod's (``rng``, ``selfsts``), the act's map beyond the screen's own choices, card identities (``uuid``), a
    monster's move ids, and under Runic Dome its intent. Never raises: a field of another shape is left out."""
    gs = gs if isinstance(gs, dict) else {}
    out = _pick(gs, _TOP)
    out["relics"] = [_pick(r, _RELIC) for r in gs.get("relics") or [] if isinstance(r, dict)]
    out["potions"] = [_pick(p, _POTION) for p in gs.get("potions") or [] if isinstance(p, dict)]
    out["deck"] = _cards(gs.get("deck"), ordered=False)
    if isinstance(gs.get("keys"), dict):
        out["keys"] = _pick(gs["keys"], ("ruby", "emerald", "sapphire"))
    cs = gs.get("combat_state")
    if isinstance(cs, dict):
        dome = _has_relic(gs, "Runic Dome")
        fight = _pick(cs, _COMBAT)
        player = cs.get("player") if isinstance(cs.get("player"), dict) else {}
        fight["player"] = {**_pick(player, _PLAYER),
                           "powers": [_pick(p, _POWER) for p in player.get("powers") or [] if isinstance(p, dict)]}
        fight["monsters"] = [{**_pick(m, _MONSTER), **({} if dome else _pick(m, _INTENT)),
                              "powers": [_pick(p, _POWER) for p in m.get("powers") or [] if isinstance(p, dict)]}
                             for m in cs.get("monsters") or [] if isinstance(m, dict)]
        fight["hand"] = _cards(cs.get("hand"))
        for pile in ("draw_pile", "discard_pile", "exhaust_pile"):
            fight[pile] = {"count": len(cs.get(pile) or []), "cards": _cards(cs.get(pile), ordered=False)}
        out["combat"] = fight
    ss, st = gs.get("screen_state"), gs.get("screen_type")
    if isinstance(ss, dict) and st in _SCREEN:
        screen = _pick(ss, _SCREEN[st])
        if st == "EVENT":
            screen["options"] = [_pick(o, ("label", "text", "disabled")) for o in ss.get("options") or [] if isinstance(o, dict)]
        elif st == "CARD_REWARD":
            screen["cards"] = _cards(ss.get("cards"))
        elif st == "MAP":
            screen["current_node"] = _pick(ss.get("current_node"), _NODE)
            screen["next_nodes"] = [_pick(n, _NODE) for n in ss.get("next_nodes") or [] if isinstance(n, dict)]
        elif st == "SHOP_SCREEN":
            screen["cards"] = [{**_pick(c, _CARD), **_pick(c, ("price",))} for c in ss.get("cards") or [] if isinstance(c, dict)]
            screen["relics"] = [_pick(r, _SHOP_ITEM) for r in ss.get("relics") or [] if isinstance(r, dict)]
            screen["potions"] = [_pick(p, _SHOP_ITEM) for p in ss.get("potions") or [] if isinstance(p, dict)]
        elif st == "GRID":
            # A grid may show the draw pile: its cards without their order.
            screen["cards"] = _cards(ss.get("cards"), ordered=False)
            screen["selected_cards"] = _cards(ss.get("selected_cards"), ordered=False)
        elif st == "HAND_SELECT":
            screen["hand"] = _cards(ss.get("hand"))
            screen["selected"] = _cards(ss.get("selected"))
        out["screen"] = screen
    elif isinstance(ss, dict) and st == "COMBAT_REWARD":
        out["screen"] = {"rewards": [{**_pick(r, ("reward_type", "gold")),
                                      **({"relic": _pick(r["relic"], _RELIC)} if isinstance(r.get("relic"), dict) else {}),
                                      **({"potion": _pick(r["potion"], _POTION)} if isinstance(r.get("potion"), dict) else {})}
                                     for r in ss.get("rewards") or [] if isinstance(r, dict)]}
    elif isinstance(ss, dict) and st == "BOSS_REWARD":
        out["screen"] = {"relics": [_pick(r, _RELIC) for r in ss.get("relics") or [] if isinstance(r, dict)]}
    return out


def _json_default(o):
    """numpy scalars and anything else the records hold: a number when it is one, else its text."""
    try:
        return float(o)
    except (TypeError, ValueError):
        return str(o)


def _address(spec: str) -> tuple[str, int]:
    host, _, port = str(spec).rpartition(":")
    return (host or "127.0.0.1"), int(port)


class Performer:
    """The agent's side of the gate (module docs). ``net``: the policy's numpy network, or None (a random policy: no
    probabilities); ``link``: the agent's `agent.Link` (its ``log``, and ``closed()`` where it has one: the game's end
    of the bridge)."""

    def __init__(self, job: dict, net, link):
        self.addr = _address(job["performer"])
        self.on_lost = job.get("performer_on_lost", "hold")
        if self.on_lost not in ("hold", "go"):
            raise ValueError(f"performer_on_lost {self.on_lost!r}: hold or go")
        self.silence = float(job.get("performer_silence", SILENCE))
        self.net, self.link = net, link
        self.session = uuid.uuid4().hex
        self.run = {"seed": job.get("seed"), "ascension": job.get("ascension"),
                    "character": job.get("character", "ironclad"), "search": job.get("search", "off")}
        self.sock: socket.socket | None = None
        self.buf = b""
        self.heard_hb = False  # this connection has carried a heartbeat of the director's (module docs)
        self.heard_at = 0.0
        self.next_id = 0
        self.held: dict | None = None  # the decision at the gate
        self.released: int | None = None  # the id of the last decision released (its steps and its settled boundary)
        self.stop_why: str | None = None  # the director's ``stop``, once it came
        # `agent.run_shadow` sets it: () -> (decision, masked logits) of the network's own last pass, or None.
        self.logits_of = None
        self.retry_at = 0.0  # on_lost go: no reconnection attempt before this (`time.monotonic`), across gates
        self._connect(timeout=5.0)  # (the first connection must succeed: `agent.run_shadow` stops the run otherwise)

    # ---- the wire ------------------------------------------------------------------------------------------------
    def _connect(self, timeout: float = RECONNECT_TIMEOUT) -> None:
        self.close_socket()
        s = socket.create_connection(self.addr, timeout=timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock, self.buf, self.heard_hb, self.heard_at = s, b"", False, time.monotonic()
        self._send({"type": "hello", "protocol": PROTOCOL, **self.run, "on_lost": self.on_lost, "pid": os.getpid(),
                    "held": self.held["id"] if self.held is not None else None})
        self.link.log(f"performer: connected to the director at {self.addr[0]}:{self.addr[1]} (session {self.session})")

    def close_socket(self) -> None:
        try:
            if self.sock is not None:
                self.sock.close()
        except OSError:
            pass
        self.sock, self.buf = None, b""

    def _send(self, rec: dict) -> None:
        if self.sock is None:
            raise OSError("not connected")
        self.sock.settimeout(5.0)  # (a director that stopped reading: a lost one, never a hang)
        self.sock.sendall((json.dumps({**rec, "session": self.session}, default=_json_default) + "\n").encode("utf-8"))

    def _lines(self, timeout: float) -> list[str]:
        """The director's complete lines that arrive within ``timeout`` seconds (0: those already here), read from the
        socket itself into a buffer of this object's: a wait that times out loses nothing, which a buffered file
        over the socket does not promise. ``OSError`` when the director closed or the connection failed."""
        if self.sock is None:
            raise OSError("not connected")
        self.sock.settimeout(max(timeout, 0.0) or 0.0)
        try:
            data = self.sock.recv(65536)
        except (socket.timeout, BlockingIOError, InterruptedError):
            return []
        if not data:
            raise OSError("the director closed the connection")
        self.buf += data
        if len(self.buf) > MAX_LINE and b"\n" not in self.buf:
            raise OSError("the director sent a line too long to be one of its messages")
        *lines, self.buf = self.buf.split(b"\n")
        self.heard_at = time.monotonic()
        return [x.decode("utf-8", "replace") for x in lines if x.strip()]

    def _notify(self, rec: dict) -> None:
        """Best effort: a notification that cannot go is logged and dropped (the gate reconnects)."""
        try:
            self._send(rec)
        except (OSError, ValueError) as e:
            self.link.log(f"performer: {rec.get('type')} not sent ({e}); the next decision reconnects")
            self.close_socket()

    def _reject(self, got, why: str) -> None:
        self.link.log(f"performer: an answer released nothing ({why}): {str(got)[:200]}")
        echo = _pick(got, ("type", "id", "session")) if isinstance(got, dict) else {}
        self._notify({"type": "rejected", "why": why, "got": echo, "held": self.held["id"] if self.held else None})

    def _answer(self, line: str) -> str | None:
        """One line of the director's: `GO` when it releases the held decision, `STOP` on its stop, else None (a
        heartbeat, or an answer that released nothing and was told so)."""
        try:
            got = json.loads(line)
        except ValueError:
            self._reject(line, "not JSON")
            return None
        if not isinstance(got, dict):
            self._reject(got, "not a JSON object")
            return None
        kind = got.get("type")
        if kind == "hb":
            self.heard_hb = True
            return None
        if kind == "stop":
            if got.get("session") not in (None, self.session):
                self._reject(got, "a stop for another session")
                return None
            self.stop_why = str(got.get("why") or "the director stopped the run")
            return STOP
        if kind != "go":
            self._reject(got, "an unknown message")
            return None
        if got.get("session") != self.session:
            self._reject(got, "a go for another session")
        elif self.held is None:
            self._reject(got, "a go with no decision held")
        elif isinstance(got.get("id"), bool) or got.get("id") != self.held["id"]:
            self._reject(got, "a go for another decision than the one held")
        else:
            return GO
        return None

    def _game_closed(self) -> bool:
        closed = getattr(self.link, "closed", None)
        try:
            return bool(closed()) if callable(closed) else False
        except Exception:  # noqa: BLE001 - a test's link, or one of another shape: never the gate's problem
            return False

    def _pump(self) -> None:
        """Between gates: reads what the director sent meanwhile (its heartbeats; a ``stop``, kept for the next gate; a
        ``go`` with nothing held, rejected). Never blocks and never raises."""
        if self.sock is None:
            return
        try:
            for line in self._lines(0.0):
                self._answer(line)
        except OSError as e:
            self.link.log(f"performer: the director is gone ({e}); the next decision reconnects")
            self.close_socket()

    # ---- what the agent calls ------------------------------------------------------------------------------------
    def thinking(self, decision: int, kind: str) -> None:
        self._pump()
        self._notify({"type": "thinking", "decision": decision, "kind": kind, "settled": self.released, "t": time.time()})

    def gate(self, sh, msg: dict, a: int, *, decision: int, took=None, search=None, win=None, think_s=None) -> str:
        """Sends the decision and waits for its release (module docs). Returns `GO` (play it), `STOP` (the director
        ended the run: ``stop_why``) or `CLOSED` (the game closed its end of the bridge while the decision was held).
        The decision is not played unless this returns `GO`."""
        self.next_id += 1
        rec = self._decision(sh, msg, a, decision, took, search, win, think_s)
        self.held = rec
        t0 = time.monotonic()
        sent, last_hb, retry_at, told = False, 0.0, 0.0, False
        try:
            while True:
                if self.stop_why is not None:
                    self.link.log(f"performer: decision {decision} not played: {self.stop_why}")
                    return STOP
                if self._game_closed():
                    self.link.log(f"performer: the game closed while decision {decision} was held")
                    return CLOSED
                now = time.monotonic()
                try:
                    if self.sock is None:
                        if self.on_lost == "go" and now < self.retry_at:
                            # (lost a moment ago: play on unpaced without another attempt yet)
                            self.released = rec["id"]
                            return GO
                        if now < retry_at:
                            time.sleep(min(POLL, retry_at - now))
                            continue
                        self._connect()
                        sent, told = False, False
                    if not sent:
                        self._send(rec)
                        sent, last_hb = True, now
                    elif now - last_hb >= HEARTBEAT:
                        self._send({"type": "hb", "held": rec["id"], "waited_s": round(now - t0, 1)})
                        last_hb = now
                    for line in self._lines(POLL):
                        verdict = self._answer(line)
                        if verdict == GO:
                            self.released = rec["id"]
                            self.link.log(f"performer: decision {decision} (id {rec['id']}) released after "
                                          f"{time.monotonic() - t0:.2f} s")
                            return GO
                        if verdict == STOP:
                            break  # (the loop's top says so and returns)
                    if self.heard_hb and time.monotonic() - self.heard_at > self.silence:
                        raise OSError(f"the director has been silent for {self.silence:.0f} s")
                except (OSError, ValueError) as e:
                    self.close_socket()
                    if self.on_lost == "go":
                        self.link.log(f"performer: the director is gone ({e}): decision {decision} goes unpaced")
                        self.retry_at = time.monotonic() + RECONNECT
                        self.released = rec["id"]
                        return GO
                    if not told:
                        self.link.log(f"performer: the director is gone ({e}): decision {decision} held, reconnecting "
                                      f"every {RECONNECT:.0f} s")
                        told = True
                    retry_at = time.monotonic() + RECONNECT
        finally:
            self.held = None

    def stepped(self, step: dict, msg: dict, own: bool) -> None:
        gs = (msg or {}).get("game_state") or {}
        self._notify({"type": "step", "id": self.released, "own": bool(own),
                      **_pick(step, ("i", "kind", "input", "command", "next", "refused")),
                      "floor": gs.get("floor"), "hp": gs.get("current_hp"), "max_hp": gs.get("max_hp"),
                      "gold": gs.get("gold"), "screen": gs.get("screen_type"), "room_phase": gs.get("room_phase"),
                      "t": time.time()})

    def event(self, name: str, **kw) -> None:
        self._notify({"type": "event", "event": name, "id": self.released, **kw, "t": time.time()})

    def finish(self, result: dict) -> None:
        keep = ("ok", "outcome", "why", "class", "floor", "hp", "decisions", "heart_killed")
        self._notify({"type": "finish", "settled": self.released, **{k: result.get(k) for k in keep if k in result}})
        self.close_socket()

    # ---- the decision's content ----------------------------------------------------------------------------------
    def _decision(self, sh, msg: dict, a: int, decision: int, took, search, win, think_s) -> dict:
        gs = (msg or {}).get("game_state") or {}
        label = self._labeler(sh, gs)
        try:
            legal = int(sum(1 for m in sh.mask() if m))
        except Exception:  # noqa: BLE001
            legal = None
        probs = self._probabilities(sh, decision)
        rec = {"type": "decision", "id": self.next_id, "decision": decision, "kind": sh.replica.kind,
               "floor": gs.get("floor"), "action": int(a), "label": label(a), "legal": legal,
               "forced": legal == 1, "alternatives": self._alternatives(probs, label),
               "observable": observable(gs), "t": time.time()}
        if probs is not None and 0 <= int(a) < len(probs):
            rec["p"] = round(float(probs[int(a)]), 4)
        if think_s is not None:
            rec["think_s"] = round(float(think_s), 3)
        if took is not None:
            # The free-kill taker overrode the network (`take`): what the network wanted, and what is played.
            rec["net_choice"] = {"action": took.get("chosen"), "label": label(took.get("chosen"))}
        if search is not None:
            rec["search"] = {"seconds": search.get("seconds"), "changed": bool(search.get("changed")),
                             "searched": bool(search.get("searched"))}
        if isinstance(win, dict) and win.get("p") is not None:
            # The display's point for this STATE (module docs): never an action's value.
            rec["estimate"] = {"kind": win.get("kind"), "p": win.get("p"),
                               "of": "the run's win probability at this state, not of this action"}
        return rec

    def _labeler(self, sh, gs: dict):
        """`hud.Labeler` for this decision (the game's names for the env's actions): a label never stops a run."""
        try:
            from .hud import Labeler

            lab = Labeler(sh.env, sh.replica.kind, gs)
        except BaseException as e:  # noqa: BLE001 - a Rust panic too
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            self.link.log(f"performer: no labels at this decision ({type(e).__name__}: {e})")
            lab = None

        def label(x):
            try:
                return lab(x) if lab is not None and x is not None else (None if x is None else f"action {x}")
            except BaseException as e:  # noqa: BLE001
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                return f"action {x}"

        return label

    def _probabilities(self, sh, decision: int):
        """The policy's probabilities over the actions at this decision (`advisor.probabilities`: a softmax of the
        network's masked logits over the legal actions), or None without the network. From the pass the chooser made
        (``logits_of``) when it is this decision's: no second pass. Otherwise one pass of `Net.logits`
        ``(observation, mask)`` (the search chose): about 20 ms."""
        if self.net is None:
            return None
        try:
            from .advisor import probabilities

            seen = self.logits_of() if callable(self.logits_of) else None
            if seen is not None and seen[0] == decision:
                z = seen[1]
            else:
                z = self.net.logits(sh.observation(), sh.mask())
            return probabilities(z, sh.mask())
        except BaseException as e:  # noqa: BLE001 - commentary only (a Rust panic too)
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            self.link.log(f"performer: no probabilities ({type(e).__name__}: {e})")
            return None

    def _alternatives(self, probs, label) -> list[dict]:
        """The policy's top `ALTERNATIVES` legal actions with their probabilities, best first; [] without the network."""
        if probs is None:
            return []
        best = sorted((i for i in range(len(probs)) if probs[i] > 0), key=lambda i: -probs[i])[:ALTERNATIVES]
        return [{"action": int(i), "label": label(int(i)), "p": round(float(probs[i]), 4)} for i in best]


def from_job(job: dict, net, link) -> Performer:
    return Performer(job, net, link)
