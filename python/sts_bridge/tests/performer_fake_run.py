"""One run of the agent's real loop (`agent.run_shadow`) against the fake game (`tests.fake_game.FakeGame`) under
Ghostlight's gate (`sts_bridge.performer`), as a process of its own: what an outside director's headless tests start
in place of the real game.

    OMP_NUM_THREADS=1 uv run python -m sts_bridge.tests.performer_fake_run --performer 127.0.0.1:7788 \\
        [--seed-long N] [--ascension 20] [--act1] [--policy net|random] [--on-lost hold|go] [--silence S]
        [--take-free-kills] [--adopt-every N]

Prints one JSON line, the run's result with the game's side of it (``commands``: how many the fake game was sent;
``played``: those that were gameplay), and exits 0 when the run ended as a run does (a death and a victory both), 1
otherwise (the director's stop included). No real game is involved: this proves the gate's protocol and an outside
director's handling of it, never what a hold does to the real game's timing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("OMP_NUM_THREADS", "1")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--performer", required=True, metavar="HOST:PORT")
    ap.add_argument("--seed-long", type=int, default=5723693672902434527)
    ap.add_argument("--ascension", type=int, default=20)
    ap.add_argument("--act1", action="store_true", help="Act 1 only (a few seconds) instead of a whole heart run")
    ap.add_argument("--policy", choices=("net", "random", "biased"), default="net")
    ap.add_argument("--model", default=str(Path(__file__).resolve().parents[3] / "models" / "pi3c10"))
    ap.add_argument("--on-lost", choices=("hold", "go"), default="hold")
    ap.add_argument("--silence", type=float, default=None)
    ap.add_argument("--take-free-kills", action="store_true")
    ap.add_argument("--adopt-every", type=int, default=0, help="adopt the game's state every N decisions (a resync each time)")
    args = ap.parse_args(argv)

    from sts_bridge import seeds
    from sts_bridge.agent import run_shadow
    from sts_bridge.tests.fake_game import FakeGame

    with tempfile.TemporaryDirectory() as out:
        job = {"mode": "shadow", "seed": seeds.get_string(args.seed_long), "seed_long": args.seed_long,
               "ascension": args.ascension, "policy": args.policy, "policy_seed": args.seed_long, "fps": 60, "pause": 0,
               "out": out, "predict": False, "performer": args.performer, "performer_on_lost": args.on_lost}
        if args.silence is not None:
            job["performer_silence"] = args.silence
        if args.policy == "net":
            job["model"] = args.model
            job["take_free_kills"] = bool(args.take_free_kills)
        if not args.act1:
            job.update(stop="none", final_act=True)
        if args.adopt_every:
            job.update(recover="always", recover_adopt_every=args.adopt_every)
        game = FakeGame(stop="act_end" if args.act1 else "none", final_act=not args.act1, mod=23, portal_open=True)
        result = run_shadow(job, game)
    keep = ("ok", "outcome", "why", "class", "floor", "act", "hp", "decisions", "inputs", "heart_killed", "stopped")
    played = [c for c in game.sent if c.split()[0] not in ("state", "wait", "start")]
    sys.stdout.write(json.dumps({**{k: result[k] for k in keep if k in result}, "commands": len(game.sent),
                                 "played": len(played)}) + "\n")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
