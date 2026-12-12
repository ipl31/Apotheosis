"""Ghostlight's end of the bridge: an outside director (the stream's narrator) paces the network's decisions.

``launch --performer HOST:PORT`` (the job's ``performer``) connects the agent to a director listening on TCP. The wire
is JSON lines both ways. The agent sends:

- ``hello``: the run (seed, ascension, class), once.
- ``thinking``: the agent starts choosing at a decision (``decision``, ``kind``); a search may take minutes.
- ``decision``: the network's choice (``id``, ``decision``, ``kind``, ``action``, ``label``, the top ``alternatives``
  with their probabilities, ``net_choice`` when the free-kill taker played another action, ``search``, ``win``, the
  game's ``state`` without its RNG streams). **The agent then blocks** until the director answers ``{"type": "go",
  "id": <the same id>}``. The game stands at its decision meanwhile; CommunicationMod waits as long as it takes.
- ``step``: one engine input sent, settled and compared (``steps.ndjson``'s record, ``own`` true for the network's
  action's own input, false for an env auto-step behind it), with the game's floor, HP and screen after it.
- ``event``: ``cancelled`` (the human took the decision: the narrated action will not be played), ``resync`` (a
  refusal's resync or a recovery: the next decision may be the same one made again).
- ``finish``: the run's result; the connection closes.

**Never write to stdout here**: stdout is CommunicationMod's protocol (`agent` module docs). Logs go to ``agent.log``.

**A lost director** (``performer_on_lost``): ``hold`` (the default) keeps the decision held and reconnects every
`RECONNECT` seconds, sending the held decision again; ``go`` releases it and plays on unpaced until the director is
back. Notifications other than the gate are best effort: a failure to send one is logged, never the run's problem.
"""

from __future__ import annotations

import json
import math
import socket
import time

RECONNECT = 2.0  # seconds between reconnection attempts while a decision is held
ALTERNATIVES = 3  # how many of the policy's top actions the decision carries
DROP = ("rng", "selfsts")  # game_state keys left out of the decision's state (the director has no use for them)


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
    def __init__(self, job: dict, net, link):
        self.addr = _address(job["performer"])
        self.on_lost = job.get("performer_on_lost", "hold")
        if self.on_lost not in ("hold", "go"):
            raise ValueError(f"performer_on_lost {self.on_lost!r}: hold or go")
        self.net, self.link = net, link
        self.hello = {"type": "hello", "seed": job.get("seed"), "ascension": job.get("ascension"),
                      "character": job.get("character", "ironclad"), "search": job.get("search", "off")}
        self.sock: socket.socket | None = None
        self.rfile = None
        self.next_id = 0
        self._connect()  # (the first connection must succeed: `agent.run_shadow` stops the run otherwise)

    # ---- the wire ------------------------------------------------------------------------------------------------
    def _connect(self) -> None:
        self.close_socket()
        s = socket.create_connection(self.addr, timeout=5.0)
        s.settimeout(None)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock, self.rfile = s, s.makefile("r", encoding="utf-8", newline="\n")
        self._send(self.hello)
        self.link.log(f"performer: connected to the director at {self.addr[0]}:{self.addr[1]}")

    def close_socket(self) -> None:
        for f in (self.rfile, self.sock):
            try:
                if f is not None:
                    f.close()
            except OSError:
                pass
        self.sock = self.rfile = None

    def _send(self, rec: dict) -> None:
        if self.sock is None:
            raise OSError("not connected")
        self.sock.sendall((json.dumps(rec, default=_json_default) + "\n").encode("utf-8"))

    def _notify(self, rec: dict) -> None:
        """Best effort: a notification that cannot go is logged and dropped (the gate reconnects)."""
        try:
            self._send(rec)
        except OSError as e:
            self.link.log(f"performer: {rec.get('type')} not sent ({e}); the next decision reconnects")
            self.close_socket()

    # ---- what the agent calls ------------------------------------------------------------------------------------
    def thinking(self, decision: int, kind: str) -> None:
        self._notify({"type": "thinking", "decision": decision, "kind": kind, "t": time.time()})

    def gate(self, sh, msg: dict, a: int, *, decision: int, took=None, search=None, win=None) -> None:
        """Sends the decision and blocks until the director's ``go`` for it (module docs)."""
        self.next_id += 1
        rec = self._decision(sh, msg, a, decision, took, search, win)
        t0 = time.monotonic()
        while True:
            try:
                if self.sock is None:
                    self._connect()
                self._send(rec)
                while True:
                    line = self.rfile.readline()
                    if not line:
                        raise OSError("the director closed the connection")
                    try:
                        got = json.loads(line)
                    except ValueError:
                        self.link.log(f"performer: not JSON from the director: {line[:200]!r}")
                        continue
                    if got.get("type") == "go" and got.get("id") == rec["id"]:
                        self.link.log(f"performer: decision {decision} released after {time.monotonic() - t0:.2f} s")
                        return
                    # (A late "go" for an older id, or anything else: ignored.)
            except OSError as e:
                self.close_socket()
                if self.on_lost == "go":
                    self.link.log(f"performer: the director is gone ({e}): decision {decision} goes unpaced")
                    return
                self.link.log(f"performer: the director is gone ({e}): decision {decision} held, reconnecting")
                time.sleep(RECONNECT)

    def stepped(self, step: dict, msg: dict, own: bool) -> None:
        gs = (msg or {}).get("game_state") or {}
        self._notify({"type": "step", **step, "own": own, "floor": gs.get("floor"), "hp": gs.get("current_hp"),
                      "screen": gs.get("screen_type"), "room_phase": gs.get("room_phase"), "t": time.time()})

    def event(self, name: str, **kw) -> None:
        self._notify({"type": "event", "event": name, **kw, "t": time.time()})

    def finish(self, result: dict) -> None:
        keep = ("ok", "outcome", "why", "class", "floor", "hp", "decisions", "heart_killed")
        self._notify({"type": "finish", **{k: result.get(k) for k in keep if k in result}})
        self.close_socket()

    # ---- the decision's content ----------------------------------------------------------------------------------
    def _decision(self, sh, msg: dict, a: int, decision: int, took, search, win) -> dict:
        gs = (msg or {}).get("game_state") or {}
        label = self._labeler(sh, gs)
        rec = {"type": "decision", "id": self.next_id, "decision": decision, "kind": sh.replica.kind,
               "action": int(a), "label": label(a) if label else None,
               "alternatives": self._alternatives(sh, label),
               "state": {k: v for k, v in gs.items() if k not in DROP}, "t": time.time()}
        if took is not None:
            # The free-kill taker overrode the network (`take`): what the network wanted, and what is played.
            rec["net_choice"] = {"action": took.get("chosen"), "label": label(took.get("chosen")) if label else None}
        if search is not None:
            rec["search"] = {"seconds": search.get("seconds"), "changed": bool(search.get("changed")),
                             "searched": bool(search.get("searched"))}
        if win is not None:
            rec["win"] = win
        return rec

    def _labeler(self, sh, gs: dict):
        """`hud.Labeler` for this decision (the game's names for the env's actions), or None: a label never stops a run."""
        try:
            from .hud import Labeler

            lab = Labeler(sh.env, sh.replica.kind, gs)
        except BaseException as e:  # noqa: BLE001 - a Rust panic too
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            self.link.log(f"performer: no labels at this decision ({type(e).__name__}: {e})")
            return None

        def label(x):
            try:
                return lab(x)
            except BaseException as e:  # noqa: BLE001
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                return f"action {x}"

        return label

    def _alternatives(self, sh, label) -> list[dict]:
        """The policy's top `ALTERNATIVES` legal actions with their probabilities (a softmax of the network's logits
        over the mask), or [] without the network. NOTE: `Net.logits`' signature is assumed (observation, mask), then
        (observation); check it against `sts_bridge.net` and fix here if neither holds."""
        if self.net is None:
            return []
        try:
            obs, mask = sh.observation(), sh.mask()
            try:
                z = self.net.logits(obs, mask)
            except TypeError:
                z = self.net.logits(obs)
            z = [float(v) for v in list(z)]
            legal = [i for i, m in enumerate(list(mask)) if m and i < len(z)]
            if not legal:
                return []
            top = max(z[i] for i in legal)
            w = {i: math.exp(z[i] - top) for i in legal}
            s = sum(w.values())
            best = sorted(legal, key=lambda i: -w[i])[:ALTERNATIVES]
            return [{"action": i, "label": label(i) if label else None, "p": round(w[i] / s, 4)} for i in best]
        except Exception as e:  # noqa: BLE001 - commentary only
            self.link.log(f"performer: no alternatives ({type(e).__name__}: {e})")
            return []


def from_job(job: dict, net, link) -> Performer:
    return Performer(job, net, link)
