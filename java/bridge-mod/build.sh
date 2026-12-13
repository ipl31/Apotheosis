#!/usr/bin/env bash
# Builds the bridge's mod against ext-tools/ (the pinned jar, ModTheSpire and CommunicationMod 1.2.1,
# built as in notes/operations.md "The golden test") and installs it as
# ext-tools/_ModTheSpire/mods/SelfStsBridge.jar:
# - RngStatePatch (observation: the run's RNG streams, playtime and, from version 4, the final act's
#   fields in CommunicationMod's state; the O6 patch is gone since R-SHARD, 2026-10-07);
# - SurroundedFacingPatch (version 4): CommunicationMod's targeted `play` and `potion use` turn the
#   player while Surrounded, as the game's own clicks do (the final act's Shield and Spear). It is
#   anchored to CommunicationMod 1.2.1's CommandExecutor and fails loudly (the game does not start)
#   when that moves.
# - HudOverlay (version 5): the HUD's panel in the game window, render-only (BaseMod's render hook),
#   fed by the agent's UDP datagrams on 127.0.0.1 at -Dselfsts.hud.port (python/sts_bridge/hud.py);
#   without the property it does nothing. Version 6: its text 20% larger, its width steadier; 7: its own
#   fonts rasterized at that size (the tips' faces and styles; scaling the tips' fonts drew jagged).
# - PortalGatePatch (version 8): Secret Portal's 800 s playtime gate open for getShrine's one read (AnchorCheck counts it), under
#   -Dselfsts.portal=open (launch's default; the simulator's R-PORTAL); without the property nothing changes.
# - WPanel (version 10): the win-probability panel (python/sts_bridge/wtrack.py): W(y) at each map selection screen as a
#   sparkline with the latest value, drawn by HudOverlay from the agent's `w` datagrams on the same port. (The agent's
#   points inside a fight, 2026-11-17, are more points of the same payload: no new version, no rebuild.)
#   `java HudCheck render OUT.png` (after this script) draws a made-up series with the game's textures and fonts.
# - SoulsReport (version 11): `selfsts.souls`, the combat cards whose soul has not landed (read by reflection; AnchorCheck
#   checks its fields): the agent waits on it before Liquid Memories (python/sts_bridge/agent.py PileResets). Version 12:
#   ExhaustCardEffect's cards in it too (the agent waits on them before Exhume under Corruption).
# - DeckPanel (version 15): the deck panel: the player's cards by name in equal columns (a fight's cards in play, else
#   the run's deck; rare cards first), read from the game's piles at render time: a column at the window's right at a
#   campfire and over a reward screen, a band along the top, above the monsters and their intents, in a fight and an
#   event; the advisor's payload says how to draw it (`deck`), the key C hides it. With it the win-probability panel
#   and the advisor's stand on the left, under the log panel. `java HudCheck deck OUT.png [key=value ...]`
#   draws it without the game (check/DeckCheck.java).
# - RngStatePatch's version 18: the other characters' state CommunicationMod leaves out, in `selfsts` (the player's
#   stance, its orb slots, Mantra gained, the orbs channelled this combat by id, the last card played's type), each read
#   wrapped so a failure drops its key (python/sts_bridge/compare.py mod_fields compares them). Observation only.
# - Advisor's version 19: the win rate if an option is taken (python/sts_bridge/winif.py): a mark's `win` text drawn as
#   a second label above its probability's, in the style's `win` colour (blue); the panel's `win` segments in it too.
# - CanonReply (version 20): the game's canonical state on the agent's request (a datagram's `canon`, on the overlay's
#   port): at the first state message built at a moment selfsts.canon.Dumpable allows, `selfsts.canon` holds the state
#   (the shared writer below, on the game's state), selfsts.canon.Extras' side values, the field list's digest
#   (-Dselfsts.canon.fields names the file) and the window's size. Reads only. AnchorCheck checks every game field the
#   two shared classes read by reflection, and every effect class they match by name, against the game jar.
#   Version 21 (2026-12-06): Dumpable allows every settled decision of the player's (the shop, the reward screens, the
#   boss relics, the rest site, a chest, grids, hand selects, card choices, events, Neow), not only the map between
#   rooms and a fight's plain turn; the wire is unchanged. check/dumpable_probe.py checks the oracle's probe of it.
#   A dump that fails at one of the new kinds does not count toward CanonReply's three-errors latch.
#   The side values (selfsts.canon.Extras) hold what a room's decision needs beside the state (the overlay's buttons,
#   the shop's stock, the reward screen's items, the campfire's timer, shop_seen) and reach the agent with their null
#   members: they go as the state goes, as the canonical writer's text in a string (CanonReply.assemble;
#   check/HudCheck.java hands the reply to CommunicationMod's own Gson, the copy in its jar under com.autoplay.gson;
#   the real proof is a real-game run with --recover-check whose records show the side values' own keys).
#   check/extras_compare.py holds them
#   against the engine's own at every decision of a lockstep campaign.
# - Advisor's version 22 (2026-12-08): the autoplay's delay (python/sts_bridge/advisor.py's Pace): adopted from the
#   agent's first payload (`delay`: launch --delay), stepped by `[` (slower) and `]` (faster) along 0, 0.25, 0.5, 1, 2 s,
#   shown in the advisor panel's title and reported as `selfsts.delay`. The agent waits; the mod only says.
# - ContinuePress (version 23, 2026-12-09): under -Dselfsts.continue=on, the main menu's Continue pressed once on the
#   Ironclad's save (the button's own effect: a resumed run, python/sts_bridge/launch.py --resume, whose save launch puts
#   in the game folder's saves/). The version is also written into the jar (selfsts/bridge/VERSION, from
#   RngStatePatch.VERSION) so that the launcher refuses an older jar before the game starts (gamedir.mod_version).
# - CombatRewardCancelPatch (version 24, 2026-12-13): CommunicationMod 1.2.1's cancel command on the reward screen while
#   its overlay cancel button shows (a labelled screen: Cauldron, Orrery, Tiny House), listed as `skip` and pressed as the
#   button's click; 1.2.1 offered none there (CommunicationMod's later, unreleased fix offers the same). AnchorCheck checks
#   the three methods it patches.
# - The launcher (2026-12-02): `selfsts.launch.Launch` (src/selfsts/launch), in a jar of its own, SelfStsLaunch.jar
#   (installed as ext-tools/lib/SelfStsLaunch.jar): it points ModTheSpire at the game's jar and the mods' folder where
#   they are and calls its Loader, so the bridge links nothing (python/sts_bridge/launch.py jvm_command). Not a mod and
#   no part of the mod's version: check/LaunchCheck.java checks its arguments and what it sets.
# - The canonical state writer (2026-12-05): java/canon/src (selfsts.canon: Canon, Fields, Json, R, CanonError), the
#   oracle's own writer, which the oracle compiles with itself so that lockstep verifies the code the mod ships. Built
#   here as Java 8 against the game's jar alone into the mod's jar (selfsts/canon/); CanonReply (version 20) uses it.
# Needs a javac of JDK 9 or later on PATH (`--release 8`; the JDK 8 the other mods build with has no
# --release). Usage: java/bridge-mod/build.sh [--launcher-only] [EXT_TOOLS]
# Where the game's jar and the mods are: EXT_TOOLS when given; else the checkout's game.json when it has one (a
# release folder's, written by setup_game.py: the jars then install into the checkout's mod/); else this checkout's
# ext-tools/ when it has one, else the main checkout's.
# --launcher-only builds and installs SelfStsLaunch.jar alone and leaves the installed mod jar as it is.
# SELFSTS_MOD_OUT=DIR builds into DIR and leaves the jars there (DIR/SelfStsBridge.jar, DIR/SelfStsLaunch.jar) instead
# of installing them: a development build that a game already running never sees (run it with launch's
# SELFSTS_MOD_JAR and SELFSTS_LAUNCH_JAR).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
launcher_only=""
if [ "${1:-}" = "--launcher-only" ]; then launcher_only=1; shift; fi
if [ -z "${1:-}" ] && [ -f "$root/game.json" ]; then
  # A release folder: the four jars from game.json (sts_bridge.gamedir reads it; one path a line).
  {
    read -r sts_jar; read -r mts_jar; read -r basemod_jar; read -r commod_jar; read -r mod_install; read -r launch_install
  } < <(cd "$root" && PYTHONPATH="$root/python" python3 -c '
from sts_bridge import gamedir
f = gamedir.read_game_json(gamedir.repo_root() / gamedir.GAME_JSON)
print(*(str(p) for p in (f.game_jar, f.modthespire, f.basemod, f.communicationmod, f.bridge_mod, f.launcher)), sep="\n")')
  work="$root/target/bridge-mod-build"
else
  if [ -n "${1:-}" ]; then
    ext="$1"
  elif [ -d "$root/ext-tools" ]; then
    ext="$root/ext-tools"
  else
    ext="$(cd "$root" && git rev-parse --path-format=absolute --git-common-dir)/../ext-tools"
  fi
  ext="$(cd "$ext" && pwd)"
  sts_jar="$ext/desktop-1.0.jar"; mts_jar="$ext/lib/ModTheSpire.jar"; basemod_jar="$ext/lib/BaseMod.jar"
  commod_jar="$ext/_ModTheSpire/mods/CommunicationMod.jar"
  mod_install="$ext/_ModTheSpire/mods/SelfStsBridge.jar"; launch_install="$ext/lib/SelfStsLaunch.jar"
  work="$ext/bridge-mod-build"
fi
cp="$sts_jar:$mts_jar:$commod_jar:$basemod_jar"
for f in "$sts_jar" "$mts_jar" "$commod_jar" "$basemod_jar"; do
  [ -f "$f" ] || { echo "missing $f (find your game and the mods first: uv run python setup_game.py; README.md)" >&2; exit 2; }
done
out="${SELFSTS_MOD_OUT:-$work}"
jar="$mod_install"
launch_jar="$launch_install"
if [ -n "${SELFSTS_MOD_OUT:-}" ]; then jar="$out/SelfStsBridge.jar"; launch_jar="$out/SelfStsLaunch.jar"; fi
rm -rf "$out" && mkdir -p "$out/classes" "$out/launch" "$out/check"
# The launcher: its own jar (ModTheSpire's class loader asks the class path first; a mod's classes must not be on it).
javac --release 8 -nowarn -cp "$mts_jar" -d "$out/launch" "$here"/src/selfsts/launch/*.java
javac -nowarn -cp "$mts_jar:$out/launch" -d "$out/check" "$here/check/LaunchCheck.java"
(cd "$out" && java -cp "$mts_jar:$out/launch:$out/check" LaunchCheck)
mkdir -p "$(dirname "$launch_jar")"
(cd "$out/launch" && jar cf "$out/SelfStsLaunch.jar.tmp" . && mv "$out/SelfStsLaunch.jar.tmp" "$launch_jar")
echo "installed $launch_jar"
[ -z "$launcher_only" ] || exit 0
# (Every source of the tree, as the oracle's build collects them, read as UTF-8: the sources hold "§".)
find "$root/java/canon/src" -name '*.java' | sort > "$out/canon-sources.txt"
javac --release 8 -encoding UTF-8 -nowarn -cp "$sts_jar" -d "$out/classes" @"$out/canon-sources.txt"
javac --release 8 -nowarn -cp "$cp:$out/classes" -d "$out/classes" "$here"/src/selfsts/bridge/*.java
# The facing patch's anchors against this CommunicationMod.jar (as ModTheSpire would run them).
javac -nowarn -cp "$cp:$out/classes" -d "$out/check" "$here/check/AnchorCheck.java"
java -cp "$cp:$out/classes:$out/check" AnchorCheck "$sts_jar" "$out/classes" "$commod_jar"
# The HUD overlay's channel (its listener and parser; the drawing needs the game).
javac -nowarn -cp "$cp:$out/classes" -d "$out/check" "$here/check/HudCheck.java" "$here/check/DeckCheck.java"
java -cp "$cp:$out/classes:$out/check" HudCheck
cp "$here/ModTheSpire.json" "$out/classes/"
# The mod's version where the launcher reads it (python/sts_bridge/gamedir.py mod_version; a resumed run needs 23).
version="$(sed -n 's/^  public static final int VERSION = \([0-9][0-9]*\);$/\1/p' "$here/src/selfsts/bridge/RngStatePatch.java")"
[ -n "$version" ] || { echo "no VERSION in src/selfsts/bridge/RngStatePatch.java" >&2; exit 2; }
printf '%s\n' "$version" > "$out/classes/selfsts/bridge/VERSION"
mkdir -p "$(dirname "$jar")"
(cd "$out/classes" && jar cf "$out/SelfStsBridge.jar.tmp" . && mv "$out/SelfStsBridge.jar.tmp" "$jar")
echo "installed $jar"
