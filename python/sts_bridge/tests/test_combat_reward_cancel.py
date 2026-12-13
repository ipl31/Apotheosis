"""The reward screen's overlay cancel button (the bridge mod's version 24, CombatRewardCancelPatch).

A refused run (seed 2625225690707905264, A20): Cauldron bought in floor 54's shop opened its labelled reward screen
(Proceed hidden, the overlay cancel button shown, as the real game's side values said); the engine's only way on was
``skip``, the bridge sent it as ``return``, and CommunicationMod 1.2.1, which offers no cancel command on COMBAT_REWARD,
refused it: the run stopped. ``data/cauldron_shop_reward.json`` holds that decision as the run recorded it.

These tests hold, on that state: the engine's ``skip`` leaves the screen for the shop room; CommunicationMod 1.2.1's
``proceed`` (it shows the hidden Proceed button and clicks it) is another transition, to the map; the bridge keeps sending
the cancel command, which only the patched mod offers there; and the mod jar shipped carries the patch.

Run: ``uv run python -m unittest sts_bridge.tests.test_combat_reward_cancel`` (in python/).
"""

from __future__ import annotations

import json
import os
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("OMP_NUM_THREADS", "1")

from sts_env._native import EngineEpisode  # noqa: E402

from sts_bridge.translate import Translator, offered  # noqa: E402

DATA = Path(__file__).resolve().parent / "data" / "cauldron_shop_reward.json"
MOD_JAR = Path(__file__).resolve().parents[3] / "mod" / "SelfStsBridge.jar"


def fixture() -> dict:
    return json.loads(DATA.read_text(encoding="utf-8"))


def at_refusal(f: dict, extras: str | None = None) -> EngineEpisode:
    """An engine standing where the run stopped: the real game's state adopted, as the recovery adopted it."""
    ep = EngineEpisode(f["seed_long"], f["ascension"], "masked:implemented", "none", True, f["character"])
    ep.adopt(f["state"], f["extras"] if extras is None else extras, f["hints"])
    return ep


class CombatRewardCancel(unittest.TestCase):
    def test_the_game_shows_the_cancel_button_and_the_engine_offers_it_alone(self):
        f = fixture()
        self.assertEqual(json.loads(f["extras"])["ui"], {"cancel_hidden": False, "proceed_hidden": True,
                                                        "screen_swap": False})
        ep = at_refusal(f)
        self.assertEqual(ep.kind, "COMBAT_REWARD")
        self.assertEqual(ep.legal, f["engine_legal"])
        self.assertIn("skip", ep.legal)
        self.assertNotIn("confirm", ep.legal)

    def test_skip_closes_the_screen_back_to_the_shop_room(self):
        ep = at_refusal(fixture())
        ep.act("skip")
        st = json.loads(ep.state_json())
        self.assertEqual((ep.kind, st["ui"]["screen"], st["room"]["class"]), ("SHOP", "NONE", "rooms.ShopRoom"))
        self.assertIn("opt 0", ep.legal)  # the merchant, still clickable
        self.assertIn("confirm", ep.legal)  # the shop room's Proceed
        self.assertEqual(json.loads(ep.extras_json())["ui"]["cancel_hidden"], True)

    def test_commod_121s_proceed_is_another_transition_to_the_map(self):
        # CommunicationMod 1.2.1's `proceed` at COMBAT_REWARD (ChoiceScreenUtils.clickProceedButton): the Proceed button
        # shown, then clicked. In the engine: the same state with Proceed shown, and its `confirm`.
        f = fixture()
        extras = json.loads(f["extras"])
        extras["ui"]["proceed_hidden"] = False
        ep = at_refusal(f, json.dumps(extras))
        ep.act("confirm")
        st = json.loads(ep.state_json())
        self.assertEqual((ep.kind, st["ui"]["screen"]), ("MAP", "MAP"))
        self.assertEqual(st["ui"]["previous_screen"], "COMBAT_REWARD")
        self.assertNotIn("confirm", ep.legal)

    def test_the_bridge_sends_the_cancel_command_and_only_the_patched_mod_offers_it(self):
        f = fixture()
        ep = at_refusal(f)
        gs = f["game_message"]["game_state"]
        cmd = Translator().command("skip", ep.kind, json.loads(ep.state_json()), gs, ep.legal)
        self.assertEqual(cmd, f["command"])
        self.assertIn(cmd.split()[0], {"skip", "cancel", "return", "leave"})
        unpatched = f["game_message"]["available_commands"]  # CommunicationMod 1.2.1's, as the run recorded them
        self.assertEqual(unpatched, f["offers"])
        self.assertFalse(offered(cmd, unpatched))
        # The patched mod lists the cancel command under the reward screen's name while the button shows.
        patched = unpatched[:unpatched.index("proceed") + 1] + ["skip"] + unpatched[unpatched.index("proceed") + 1:]
        self.assertTrue(offered(cmd, patched))

    def test_the_mod_jar_shipped_has_the_patch(self):
        with zipfile.ZipFile(MOD_JAR) as z:
            self.assertGreaterEqual(int(z.read("selfsts/bridge/VERSION").decode("ascii").strip()), 24)
            names = set(z.namelist())
        for c in ("CombatRewardCancelPatch", "CombatRewardCancelPatch$Available", "CombatRewardCancelPatch$Text",
                  "CombatRewardCancelPatch$Press"):
            self.assertIn(f"selfsts/bridge/{c}.class", names)


if __name__ == "__main__":
    unittest.main()
