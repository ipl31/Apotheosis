"""Tests of Ghostlight's gate (`sts_bridge.performer`): the agent's real loop (`agent.run_shadow`) plays the fake game
(`tests.fake_game.FakeGame`) while a director of this file's listens on TCP and decides what to answer.

    OMP_NUM_THREADS=1 uv run python -m unittest sts_bridge.tests.test_performer -v

No real game: these check the gate's own promises (nothing is played without the director's word for exactly that
decision of exactly this session; a lost or silent director holds the run; a stop and the game's closure end it), that
the agent without ``performer`` sends the game the same commands as upstream's, and that what the decision carries
for the narrator holds nothing a player could not see. What a hold does to the real game's timing is not tested here.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("OMP_NUM_THREADS", "1")

from sts_bridge import performer, seeds  # noqa: E402
from sts_bridge.agent import run_shadow  # noqa: E402
from sts_bridge.tests.fake_game import FakeGame  # noqa: E402

MODEL = Path(__file__).resolve().parents[3] / "models" / "pi3c10"
SEED = 5723693672902434527
HIDDEN_KEYS = {"seed", "rng", "selfsts", "uuid", "map", "choice_list", "move_id", "last_move_id", "second_last_move_id"}


class Director:
    """A director for the tests: accepts the agent, records every message, answers what ``on_message`` says."""

    def __init__(self, on_message=None):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.on_message = on_message
        self.messages: list[dict] = []
        self.connections = 0
        self.client: socket.socket | None = None
        self.cond = threading.Condition()
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self.closed:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with self.cond:
                self.client = c
                self.connections += 1
                self.cond.notify_all()
            threading.Thread(target=self._read, args=(c,), daemon=True).start()

    def _read(self, c: socket.socket) -> None:
        buf = b""
        while True:
            try:
                data = c.recv(65536)
            except OSError:
                return
            if not data:
                return
            buf += data
            *lines, buf = buf.split(b"\n")
            for line in lines:
                if not line.strip():
                    continue
                m = json.loads(line)
                with self.cond:
                    self.messages.append(m)
                    self.cond.notify_all()
                if self.on_message is not None:
                    self.on_message(self, m)

    def send(self, obj) -> None:
        data = obj if isinstance(obj, bytes) else (json.dumps(obj) + "\n").encode()
        try:
            self.client.sendall(data)
        except OSError:
            pass

    def go(self, m: dict) -> None:
        self.send({"type": "go", "session": m["session"], "id": m["id"]})

    def drop(self) -> None:
        """Closes the agent's connection (the listener stays)."""
        try:
            self.client.shutdown(socket.SHUT_RDWR)
            self.client.close()
        except OSError:
            pass

    def close(self) -> None:
        self.closed = True
        if self.client is not None:
            self.drop()
        try:
            self.srv.shutdown(socket.SHUT_RDWR)  # (wakes the thread in accept(): the port then refuses connections)
        except OSError:
            pass
        self.srv.close()

    def wait(self, pred, timeout: float = 20.0):
        """The first recorded message ``pred`` accepts, waiting up to ``timeout`` seconds for it."""
        end = time.monotonic() + timeout
        with self.cond:
            while True:
                for m in self.messages:
                    if pred(m):
                        return m
                left = end - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"no such message within {timeout} s; got {[m.get('type') for m in self.messages][-12:]}")
                self.cond.wait(left)

    def of(self, kind: str) -> list[dict]:
        with self.cond:
            return [m for m in self.messages if m.get("type") == kind]


def auto_go(d: Director, m: dict) -> None:
    if m.get("type") == "decision":
        d.go(m)


def keys_of(x, out=None) -> set:
    out = set() if out is None else out
    if isinstance(x, dict):
        for k, v in x.items():
            out.add(k)
            keys_of(v, out)
    elif isinstance(x, list):
        for v in x:
            keys_of(v, out)
    return out


class Run:
    """One act-1 run of the agent against the fake game in a thread of its own."""

    def __init__(self, director: Director | None, policy: str = "random", seed: int = SEED, **job):
        self.tmp = tempfile.TemporaryDirectory()
        self.job = {"mode": "shadow", "seed": seeds.get_string(seed), "seed_long": seed, "ascension": 20, "policy": policy,
                    "policy_seed": seed, "fps": 60, "pause": 0, "out": self.tmp.name, "predict": False, **job}
        if policy == "net":
            self.job["model"] = str(MODEL)
        if director is not None:
            self.job["performer"] = f"127.0.0.1:{director.port}"
        self.game = FakeGame(stop="act_end", mod=23, portal_open=True)
        self.result: dict | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            self.result = run_shadow(self.job, self.game)
        except BaseException as e:  # noqa: BLE001 - the test reports it
            self.error = e

    def join(self, timeout: float = 120.0) -> dict:
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise AssertionError(f"the run did not end within {timeout} s; sent so far: {self.game.sent[-5:]}")
        if self.error is not None:
            raise self.error
        self.tmp.cleanup()
        return self.result

    def played(self) -> list[str]:
        """The gameplay commands the game has been sent (not the agent's polls)."""
        return [c for c in list(self.game.sent) if c.split()[0] not in ("state", "wait", "start")]


class GateCase(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = (performer.RECONNECT, performer.HEARTBEAT, performer.POLL)
        performer.RECONNECT, performer.HEARTBEAT, performer.POLL = 0.2, 0.2, 0.05
        self.directors: list[Director] = []

    def tearDown(self) -> None:
        performer.RECONNECT, performer.HEARTBEAT, performer.POLL = self.saved
        for d in self.directors:
            d.close()

    def director(self, on_message=None) -> Director:
        d = Director(on_message)
        self.directors.append(d)
        return d

    def held_run(self, n: int = 1, **job):
        """A run whose first ``n - 1`` decisions were released, standing held at its ``n``-th."""
        d = self.director(lambda d, m: d.go(m) if m.get("type") == "decision" and m["id"] < n else None)
        run = Run(d, **job)
        dec = d.wait(lambda m: m.get("type") == "decision" and m["id"] == n)
        return d, run, dec

    # ---- the normal run -------------------------------------------------------------------------------------------
    def test_a_released_run_plays_to_its_end_and_tells_the_director_everything(self):
        d = self.director(auto_go)
        result = Run(d).join()
        self.assertTrue(result["ok"], result)
        types = [m["type"] for m in d.messages]
        self.assertEqual(types[0], "hello")
        hello = d.messages[0]
        self.assertEqual(hello["protocol"], performer.PROTOCOL)
        self.assertIsNone(hello["held"])
        self.assertEqual(len(hello["session"]), 32)
        self.assertEqual({m["session"] for m in d.messages}, {hello["session"]})
        decisions = d.of("decision")
        self.assertEqual([m["id"] for m in decisions], list(range(1, len(decisions) + 1)))
        self.assertGreater(len(decisions), 20)
        # Every decision is preceded by a `thinking` that names the decision whose inputs have settled.
        for m in decisions:
            i = d.messages.index(m)
            before = [x for x in d.messages[:i] if x["type"] == "thinking"][-1]
            self.assertEqual(before["decision"], m["decision"])
            self.assertEqual(before["settled"], m["id"] - 1 if m["id"] > 1 else None)
        # Each released decision has exactly one input of its own, and every step names its decision.
        own = [m for m in d.of("step") if m["own"]]
        self.assertEqual([m["id"] for m in own], [m["id"] for m in decisions])
        self.assertTrue(all(m["id"] is not None for m in d.of("step")))
        self.assertTrue(any(not m["own"] for m in d.of("step")), "no forced step in a whole act")
        finish = d.of("finish")
        self.assertEqual(len(finish), 1)
        self.assertEqual(types[-1], "finish")
        self.assertEqual(finish[0]["outcome"], result["outcome"])
        self.assertEqual(finish[0]["settled"], decisions[-1]["id"])

    def test_nothing_is_played_before_the_go(self):
        d, run, dec = self.held_run(3)
        before = run.played()
        time.sleep(0.8)
        self.assertEqual(run.played(), before, "the game was sent a command while the decision was held")
        self.assertFalse([m for m in d.of("step") if m["id"] == dec["id"]])
        hb = [m for m in d.of("hb") if m["held"] == dec["id"]]
        self.assertGreaterEqual(len(hb), 2, "no heartbeats while held")
        d.on_message = auto_go
        d.go(dec)
        self.assertTrue(run.join()["ok"])
        self.assertGreater(len(run.played()), len(before))

    # ---- answers that must release nothing -----------------------------------------------------------------------
    def test_stale_duplicate_foreign_and_malformed_answers_release_nothing(self):
        d, run, dec = self.held_run(2)
        before = run.played()
        wrong = [
            ({"type": "go", "session": "0" * 32, "id": dec["id"]}, "another session"),
            ({"type": "go", "session": dec["session"], "id": dec["id"] - 1}, "another decision"),
            ({"type": "go", "session": dec["session"], "id": dec["id"] + 1}, "another decision"),
            ({"type": "go", "session": dec["session"], "id": str(dec["id"])}, "another decision"),
            ({"type": "go", "session": dec["session"], "id": True}, "another decision"),
            ({"type": "go", "session": dec["session"]}, "another decision"),
            ({"type": "go", "id": dec["id"]}, "another session"),
            ({"type": "proceed", "session": dec["session"], "id": dec["id"]}, "unknown message"),
            (b"this is not json\n", "not JSON"),
            (b"[1, 2, 3]\n", "not a JSON object"),
            ({"type": "stop", "session": "0" * 32}, "another session"),
        ]
        for i, (msg, why) in enumerate(wrong):
            d.send(msg)
            got = d.wait(lambda m, i=i: m.get("type") == "rejected" and len(d.of("rejected")) > i)
            self.assertIn(why, d.of("rejected")[i]["why"], msg)
            self.assertEqual(got["held"], dec["id"])
        time.sleep(0.3)
        self.assertEqual(run.played(), before)
        # The right answer releases it; the same answer again finds the NEXT decision held and releases nothing.
        d.go(dec)
        nxt = d.wait(lambda m: m.get("type") == "decision" and m["id"] == dec["id"] + 1)
        played = run.played()
        d.go(dec)
        d.wait(lambda m: m.get("type") == "rejected" and len(d.of("rejected")) > len(wrong))
        time.sleep(0.3)
        self.assertEqual(run.played(), played, "a duplicate go released the next decision")
        d.on_message = auto_go
        d.go(nxt)
        self.assertTrue(run.join()["ok"])

    # ---- a lost director -----------------------------------------------------------------------------------------
    def test_a_disconnected_director_holds_the_run_and_gets_the_decision_again(self):
        d, run, dec = self.held_run(3)
        before = run.played()
        d.drop()
        with d.cond:
            d.cond.wait_for(lambda: d.connections >= 2, 10)
        again = d.wait(lambda m: m.get("type") == "hello" and m.get("held") == dec["id"])
        self.assertEqual(again["session"], dec["session"])
        resent = [m for m in d.of("decision") if m["id"] == dec["id"]]
        d.wait(lambda m: len([x for x in d.of("decision") if x["id"] == dec["id"]]) >= 2)
        self.assertEqual(run.played(), before, "the run went on while the director was away")
        resent = [m for m in d.of("decision") if m["id"] == dec["id"]]
        self.assertEqual(resent[0]["action"], resent[-1]["action"])
        d.on_message = auto_go
        d.go(dec)
        self.assertTrue(run.join()["ok"])

    def test_a_director_that_is_gone_for_good_never_lets_the_run_go_on(self):
        d, run, dec = self.held_run(2)
        before = run.played()
        d.close()
        time.sleep(1.2)
        self.assertTrue(run.thread.is_alive(), "the run ended or went on without a director")
        self.assertEqual(run.played(), before)
        # (The only ways out are the game's closure and the process's end: here the game closes.)
        run.game.closed = lambda: True
        self.assertFalse(run.join()["ok"])

    def test_a_connected_but_silent_director_is_dropped_and_the_run_stays_held(self):
        d, run, dec = self.held_run(2, performer_silence=0.5)
        before = run.played()
        d.send({"type": "hb"})  # (it has a heartbeat, and then none)
        with d.cond:
            d.cond.wait_for(lambda: d.connections >= 2, 10)
        self.assertGreaterEqual(d.connections, 2, "the silent director was not dropped")
        d.wait(lambda m: m.get("type") == "hello" and m.get("held") == dec["id"])
        self.assertEqual(run.played(), before)
        d.on_message = auto_go
        d.go(dec)
        self.assertTrue(run.join()["ok"])

    def test_on_lost_go_plays_on_unpaced_only_when_asked_for(self):
        d, run, dec = self.held_run(2, performer_on_lost="go")
        d.close()
        result = run.join()
        self.assertTrue(result["ok"], result)

    def test_on_lost_go_does_not_pay_a_slow_refused_connect_at_every_decision(self):
        # Windows answers a connect to a closed loopback port only after about 2 s (Linux at once). Emulated here on
        # every system: a refused connect takes min(timeout, 2 s). Before the fix every unpaced decision paid it, and
        # an act took minutes (found on MSI2, 2026-12-12).
        real = performer.socket.create_connection
        attempts = []

        def windows_like(addr, timeout=None, *a, **kw):
            t0 = time.monotonic()
            try:
                return real(addr, timeout, *a, **kw)
            except ConnectionRefusedError:
                time.sleep(max(0.0, min(timeout or 2.0, 2.0) - (time.monotonic() - t0)))
                raise
            finally:
                attempts.append(time.monotonic())

        performer.socket.create_connection = windows_like
        try:
            d, run, dec = self.held_run(2, performer_on_lost="go")
            lost = time.monotonic()
            d.close()
            result = run.join(60.0)
            took = time.monotonic() - lost
        finally:
            performer.socket.create_connection = real
        self.assertTrue(result["ok"], result)
        retries = [t for t in attempts if t >= lost]
        # (at most one attempt per RECONNECT, plus the first)
        self.assertLessEqual(len(retries), took / performer.RECONNECT + 2, (len(retries), round(took, 1)))

    # ---- stopping -------------------------------------------------------------------------------------------------
    def test_a_stop_while_held_ends_the_run_without_playing_the_decision(self):
        d, run, dec = self.held_run(4)
        before = run.played()
        d.send({"type": "stop", "session": dec["session"], "why": "the operator stopped the show"})
        result = run.join()
        self.assertEqual((result["ok"], result["class"], result["stopped"]), (False, "performer", True))
        self.assertIn("operator", result["why"])
        self.assertEqual(run.played(), before)
        finish = d.wait(lambda m: m.get("type") == "finish")
        self.assertEqual((finish["ok"], finish["class"]), (False, "performer"))

    def test_a_stop_between_gates_ends_the_run_at_the_next_gate(self):
        seen = []

        def answer(d, m):
            if m.get("type") == "decision":
                seen.append(m["id"])
                if m["id"] == 3:
                    d.send({"type": "stop", "why": "stop after this one"})  # (no session: a stop is the safe way)
                    d.go(m)
                elif m["id"] < 3:
                    d.go(m)

        d = self.director(answer)
        run = Run(d)
        result = run.join()
        self.assertEqual((result["ok"], result["class"]), (False, "performer"))
        self.assertLessEqual(max(seen), 4)

    def test_the_games_closure_while_held_ends_the_run(self):
        d, run, dec = self.held_run(2)
        before = run.played()
        closed = threading.Event()
        run.game.closed = closed.is_set
        time.sleep(0.3)
        self.assertTrue(run.thread.is_alive())
        closed.set()
        result = run.join()
        self.assertFalse(result["ok"])
        self.assertIn("closed stdin", result["why"])
        self.assertEqual(run.played(), before)

    # ---- the agent of before --------------------------------------------------------------------------------------
    def test_without_the_performer_the_game_is_sent_the_same_commands(self):
        plain = Run(None, policy="net")
        plain_result = plain.join()
        d = self.director(auto_go)
        gated = Run(d, policy="net")
        gated_result = gated.join()
        self.assertTrue(plain_result["ok"] and gated_result["ok"])
        self.assertEqual(gated.game.sent, plain.game.sent)
        self.assertEqual((gated_result["outcome"], gated_result["decisions"], gated_result["hp"]),
                         (plain_result["outcome"], plain_result["decisions"], plain_result["hp"]))

    # ---- the resync and the telemetry ----------------------------------------------------------------------------
    def test_an_adoption_of_the_games_state_is_told_as_a_resync(self):
        d = self.director(auto_go)
        result = Run(d, recover="always", recover_adopt_every=9).join()
        self.assertTrue(result["ok"], result)
        resyncs = [m for m in d.of("event") if m["event"] == "resync"]
        self.assertTrue(resyncs, "no resync event though the shadow adopted the game's state")
        for m in resyncs:
            i = d.messages.index(m)
            after = [x["type"] for x in d.messages[i + 1:i + 4]]
            self.assertIn("thinking", after, "a resync is followed by a new decision, made again")

    def test_the_networks_preferences_are_probabilities_of_its_own_pass(self):
        from sts_bridge.net import Net

        calls = [0]
        real = Net.logits

        def counted(self, obs, mask=None):
            calls[0] += 1
            return real(self, obs, mask)

        Net.logits = counted
        try:
            d = self.director(auto_go)
            result = Run(d, policy="net").join()
        finally:
            Net.logits = real
        self.assertTrue(result["ok"])
        decisions = d.of("decision")
        self.assertEqual(calls[0], len(decisions), "the probabilities cost a second pass of the network")
        for m in decisions:
            alts = m["alternatives"]
            self.assertTrue(1 <= len(alts) <= performer.ALTERNATIVES)
            self.assertEqual(alts, sorted(alts, key=lambda a: -a["p"]))
            self.assertLessEqual(sum(a["p"] for a in alts), 1.0 + 1e-3)
            # (Greedy, no taker: the played action is the top one, or the lowest-numbered of a tie at the top.)
            self.assertAlmostEqual(m["p"], alts[0]["p"], places=3)
            self.assertEqual(m["forced"], m["legal"] == 1)
            self.assertTrue(isinstance(m["label"], str) and m["label"])
            self.assertNotIn("win", m)
            if "estimate" in m:
                self.assertIn("not of this action", m["estimate"]["of"])

    def test_the_decision_carries_nothing_a_player_could_not_see(self):
        d = self.director(auto_go)
        Run(d, policy="net").join()
        for m in d.messages:
            if m["type"] == "hello":
                continue  # (the run's seed is the director's bookkeeping, not the narrator's context)
            self.assertFalse(keys_of(m) & HIDDEN_KEYS, (m["type"], keys_of(m) & HIDDEN_KEYS))
        fights = [m for m in d.of("decision") if "combat" in m["observable"]]
        self.assertTrue(fights)


class ObservableCase(unittest.TestCase):
    """`performer.observable` on a message with everything CommunicationMod and the bridge mod write."""

    CARD = {"name": "Strike", "id": "Strike_R", "uuid": "u-1", "cost": 1, "type": "ATTACK", "rarity": "BASIC", "upgrades": 0,
            "exhausts": False, "ethereal": False, "is_playable": True, "has_target": True, "misc": 0}

    def state(self, draw: list[str], relics=("Burning Blood",)) -> dict:
        card = lambda n: {**self.CARD, "name": n, "id": n, "uuid": f"u-{n}"}  # noqa: E731
        return {
            "seed": 5723693672902434527, "rng": {"cardRng": [1, 2, 3]}, "selfsts": {"version": 23, "canon": {"state": "{}"}},
            "floor": 7, "act": 1, "act_boss": "Hexaghost", "ascension_level": 20, "current_hp": 51, "max_hp": 80, "gold": 99,
            "class": "IRONCLAD", "room_type": "MonsterRoom", "room_phase": "COMBAT", "screen_type": "NONE",
            "is_screen_up": False, "action_phase": "WAITING_ON_USER", "map": [{"x": 0, "y": 0, "symbol": "M", "children": []}],
            "choice_list": ["a", "b"], "relics": [{"id": r, "name": r, "counter": -1} for r in relics],
            "potions": [{"id": "Fire Potion", "name": "Fire Potion", "can_use": True, "can_discard": True, "requires_target": True}],
            "deck": [card("Strike"), card("Bash")], "keys": {"ruby": False, "emerald": True, "sapphire": False},
            "combat_state": {
                "turn": 2, "cards_discarded_this_turn": 0, "times_damaged": 1,
                "player": {"current_hp": 51, "max_hp": 80, "block": 5, "energy": 3, "powers": [{"id": "Strength", "name": "Strength", "amount": 2, "just_applied": False}], "orbs": []},
                "monsters": [{"id": "JawWorm", "name": "Jaw Worm", "current_hp": 30, "max_hp": 42, "block": 0, "intent": "ATTACK",
                              "move_base_damage": 11, "move_adjusted_damage": 11, "move_hits": 1, "move_id": 1, "last_move_id": 3,
                              "second_last_move_id": 2, "is_gone": False, "half_dead": False, "powers": []}],
                "hand": [card("Bash"), card("Defend")], "draw_pile": [card(n) for n in draw],
                "discard_pile": [card("Strike")], "exhaust_pile": [], "limbo": [],
            },
        }

    def test_the_allowlist(self):
        out = performer.observable(self.state(["Zap", "Anger", "Bash"]))
        self.assertFalse(keys_of(out) & HIDDEN_KEYS, keys_of(out) & HIDDEN_KEYS)
        self.assertNotIn("action_phase", out)
        self.assertNotIn("misc", keys_of(out))
        self.assertEqual((out["floor"], out["current_hp"], out["act_boss"]), (7, 51, "Hexaghost"))
        fight = out["combat"]
        self.assertEqual(fight["monsters"][0]["intent"], "ATTACK")
        self.assertEqual([c["name"] for c in fight["hand"]], ["Bash", "Defend"])  # (the hand's order is on the screen)
        self.assertEqual(fight["draw_pile"]["count"], 3)
        self.assertNotIn("limbo", fight)

    def test_the_draw_piles_order_never_shows(self):
        a = performer.observable(self.state(["Zap", "Anger", "Bash", "Anger"]))
        b = performer.observable(self.state(["Anger", "Bash", "Anger", "Zap"]))
        self.assertEqual(a, b)
        self.assertEqual([c["name"] for c in a["combat"]["draw_pile"]["cards"]], ["Anger", "Anger", "Bash", "Zap"])

    def test_runic_dome_hides_the_intents(self):
        out = performer.observable(self.state(["Zap"], relics=("Burning Blood", "Runic Dome")))
        m = out["combat"]["monsters"][0]
        self.assertFalse({"intent", "move_base_damage", "move_adjusted_damage", "move_hits"} & set(m))
        self.assertEqual(m["current_hp"], 30)

    def test_it_never_raises_on_another_shape(self):
        for gs in (None, {}, {"combat_state": []}, {"relics": "x", "deck": [1, 2], "screen_state": 3, "screen_type": "MAP"},
                   {"screen_type": "GRID", "screen_state": {"cards": [{"name": "B"}, {"name": "A"}], "num_cards": 1}}):
            performer.observable(gs)
        grid = performer.observable({"screen_type": "GRID", "screen_state": {"cards": [{"name": "B"}, {"name": "A"}]}})
        self.assertEqual([c["name"] for c in grid["screen"]["cards"]], ["A", "B"])


if __name__ == "__main__":
    unittest.main()
