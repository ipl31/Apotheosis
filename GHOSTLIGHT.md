# Ghostlight's changes to this fork

This is `ipl31/Apotheosis`, a fork of `StS-Apotheosis/Apotheosis`. Branch `ghostlight/performer-gate` adds one
optional feature to the agent and nothing else. `main` is upstream's, unchanged.

| | |
|---|---|
| Upstream baseline | commit `088aebba95ff58807094a7e744fc258062ca8f93` (one commit after tag `v1.5.2`) |
| What is added | A **performance gate**: an outside director on the same machine decides *when* each of the network's decisions is played |
| What is not changed | The network, the shadow simulator, synchronization, command translation, recovery. Without `--performer` the agent sends the game the same commands as upstream's (a test checks it) |
| Licence | Upstream's MIT licence and `NOTICE.md` apply unchanged to this fork |

## Files

| File | Change |
|---|---|
| `python/sts_bridge/performer.py` | New. The gate, its wire protocol (described at the top of the file) and the allowlist of what a player could see |
| `python/sts_bridge/agent.py` | The gate's calls in the play loop; `Link.closed()`; under the performer the chooser keeps its pass's logits |
| `python/sts_bridge/launch.py` | `--performer HOST:PORT`, `--performer-on-lost hold\|go`, `--performer-silence SECONDS` |
| `python/sts_bridge/tests/test_performer.py` | New. The gate's tests against the fake game |
| `python/sts_bridge/tests/performer_fake_run.py` | New. One gated run against the fake game as a process, for an outside director's headless tests |

## Use

```sh
./play --performer 127.0.0.1:7788            # the agent connects to a director listening there
```

Every decision of the network's is then held until the director answers `go` for that decision of that session. A
lost or silent director holds the run (the default); `--performer-on-lost go` is the explicit way to let it play on.

## Tests

```sh
OMP_NUM_THREADS=1 uv run python -m unittest sts_bridge.tests.test_performer -v
```

They need no game. They do not show what a hold does to the real game's timing: that is for the validation with the
real game.

## Taking a new upstream release

Do not merge upstream into this branch as a matter of course. Rebase the branch's commits onto the new release, run
the tests above and Ghostlight's own model-mode tests, and only then move Ghostlight's pinned commit.
