import com.evacipated.cardcrawl.modthespire.Loader;
import com.evacipated.cardcrawl.modthespire.ModInfo;
import com.evacipated.cardcrawl.modthespire.lib.SpireInsertLocator;
import java.io.File;
import java.lang.reflect.Constructor;
import java.util.Arrays;
import javassist.ClassPool;
import javassist.CtClass;
import javassist.CtMethod;

/**
 * build.sh's check of SurroundedFacingPatch against the CommunicationMod.jar it builds with: the
 * locators (javassist, as ModTheSpire runs them) refuse a missing or unpinned CommunicationMod, find
 * their anchors in the pinned one (CommandExecutor.java lines 236 and 303 in 1.2.1), and the inserts
 * compile there; and PortalGatePatch's editor against the game jar: getShrine's read of playtime
 * (the Secret Portal gate) is routed through PortalGatePatch.gate, exactly one edit; and SoulsReport's three
 * reflected fields exist in the game jar with their types; and version 20's shared classes' (selfsts.canon.Dumpable,
 * Extras) reflected fields and the effect classes Dumpable names ({@link #canon}); and version 24's CombatRewardCancelPatch:
 * the three ChoiceScreenUtils methods it patches ({@link #rewardCancel}). Usage: java
 * AnchorCheck GAME_JAR PATCH_CLASSES COMMUNICATION_MOD_JAR. Exit 1 on any failure.
 */
public class AnchorCheck {
  static int[] locate(String cls, CtMethod m) throws Exception {
    Constructor<?> c = Class.forName(cls).getDeclaredConstructor();
    c.setAccessible(true);
    return ((SpireInsertLocator) c.newInstance()).Locate(m);
  }

  static boolean refuses(String cls, CtMethod m) {
    try {
      locate(cls, m);
      return false;
    } catch (Exception e) {
      return true;
    }
  }

  public static void main(String[] a) throws Exception {
    ClassPool pool = new ClassPool(true);
    for (String jar : a) {
      pool.appendClassPath(jar);
    }
    CtClass ce = pool.get("communicationmod.CommandExecutor");
    CtMethod play = ce.getDeclaredMethod("executePlayCommand");
    CtMethod potion = ce.getDeclaredMethod("executePotionCommand");
    String p = "selfsts.bridge.SurroundedFacingPatch$Play$Locator";
    String q = "selfsts.bridge.SurroundedFacingPatch$Potion$Locator";
    Loader.MODINFOS = new ModInfo[0];
    boolean ok = refuses(p, play) && refuses(q, potion);
    ModInfo info = ModInfo.ReadModInfo(new File(a[2]));
    Loader.MODINFOS = new ModInfo[] {info};
    int[] pl = locate(p, play);
    int[] po = locate(q, potion);
    play.insertAt(pl[0], "{ selfsts.bridge.SurroundedFacingPatch.Play.Insert($1); }");
    potion.insertAt(po[0], "{ selfsts.bridge.SurroundedFacingPatch.Potion.Insert($1); }");
    System.out.println("facing patch: CommunicationMod " + info.ModVersion + ", play anchored at line "
        + Arrays.toString(pl) + ", potion use at " + Arrays.toString(po)
        + (ok ? "; refused without CommunicationMod" : "; NOT refused without CommunicationMod"));
    CtMethod shrine = pool.get("com.megacrit.cardcrawl.dungeons.AbstractDungeon").getDeclaredMethod("getShrine");
    selfsts.bridge.PortalGatePatch.Editor gate = new selfsts.bridge.PortalGatePatch.Editor();
    shrine.instrument(gate);
    boolean portal = gate.edits == 1;
    System.out.println("portal gate: getShrine's playtime reads routed through PortalGatePatch.gate: " + gate.edits
        + (portal ? "" : " (expected 1)"));
    // SoulsReport's reflection: the three private fields it reads, with their types, in this game jar.
    String[][] fields = {
      {"com.megacrit.cardcrawl.cards.SoulGroup", "souls", "java.util.ArrayList"},
      {"com.megacrit.cardcrawl.vfx.cardManip.ShowCardAndAddToDiscardEffect", "card", "com.megacrit.cardcrawl.cards.AbstractCard"},
      {"com.megacrit.cardcrawl.vfx.cardManip.ShowCardAndAddToDrawPileEffect", "card", "com.megacrit.cardcrawl.cards.AbstractCard"},
      {"com.megacrit.cardcrawl.vfx.cardManip.ExhaustCardEffect", "c", "com.megacrit.cardcrawl.cards.AbstractCard"}};
    boolean souls = true;
    for (String[] f : fields) {
      try {
        String type = pool.get(f[0]).getDeclaredField(f[1]).getType().getName();
        if (!type.equals(f[2])) {
          souls = false;
          System.out.println("souls report: " + f[0] + "." + f[1] + " is " + type + ", expected " + f[2]);
        }
      } catch (Exception e) {
        souls = false;
        System.out.println("souls report: no field " + f[0] + "." + f[1] + ": " + e);
      }
    }
    System.out.println("souls report: " + (souls ? "SoulGroup.souls and the three effects' card fields found" : "FAILED"));
    // The deck panel's reflection (HudOverlay.redrawIntents): AbstractMonster's four private methods that draw an
    // intent, each taking the batch alone.
    boolean intents = true;
    for (String name : selfsts.bridge.HudOverlay.intentMethods()) {
      try {
        CtMethod draw = pool.get("com.megacrit.cardcrawl.monsters.AbstractMonster").getDeclaredMethod(name);
        String sig = draw.getSignature();
        if (!sig.equals("(Lcom/badlogic/gdx/graphics/g2d/SpriteBatch;)V")) {
          intents = false;
          System.out.println("deck panel: AbstractMonster." + name + " is " + sig);
        }
      } catch (Exception e) {
        intents = false;
        System.out.println("deck panel: no AbstractMonster." + name + ": " + e);
      }
    }
    try {
      String type = pool.get("com.megacrit.cardcrawl.monsters.AbstractMonster")
          .getDeclaredField(selfsts.bridge.HudOverlay.intentAngleField()).getType().getName();
      if (!type.equals("float")) {
        intents = false;
        System.out.println("deck panel: AbstractMonster.intentAngle is " + type + ", expected float");
      }
    } catch (Exception e) {
      intents = false;
      System.out.println("deck panel: no AbstractMonster.intentAngle: " + e);
    }
    System.out.println("deck panel: " + (intents ? "AbstractMonster's four intent-drawing methods and intentAngle found" : "FAILED"));
    boolean canon = canon(pool, a[0]);
    boolean cancel = rewardCancel(pool);
    System.exit(ok && portal && souls && intents && canon && cancel ? 0 : 1);
  }

  /**
   * Version 24's CombatRewardCancelPatch: the three ChoiceScreenUtils methods it patches, each static and taking the
   * screen type alone, with the return type its Prefix gives, and COMBAT_REWARD among the screen types.
   */
  static boolean rewardCancel(ClassPool pool) throws Exception {
    boolean ok = true;
    CtClass csu = pool.get("communicationmod.ChoiceScreenUtils");
    String type = "Lcommunicationmod/ChoiceScreenUtils$ChoiceType;";
    String[][] methods = {{"isCancelButtonAvailable", "Z"}, {"getCancelButtonText", "Ljava/lang/String;"},
                          {"pressCancelButton", "V"}};
    for (String[] m : methods) {
      try {
        CtMethod method = csu.getMethod(m[0], "(" + type + ")" + m[1]);
        if (!javassist.Modifier.isStatic(method.getModifiers())) {
          ok = false;
          System.out.println("reward cancel: ChoiceScreenUtils." + m[0] + " is not static");
        }
      } catch (Exception e) {
        ok = false;
        System.out.println("reward cancel: no ChoiceScreenUtils." + m[0] + "(ChoiceType) returning " + m[1] + ": " + e);
      }
    }
    try {
      pool.get("communicationmod.ChoiceScreenUtils$ChoiceType").getField("COMBAT_REWARD");
    } catch (Exception e) {
      ok = false;
      System.out.println("reward cancel: no ChoiceType.COMBAT_REWARD: " + e);
    }
    System.out.println("reward cancel: " + (ok ? "ChoiceScreenUtils' three cancel methods and COMBAT_REWARD found" : "FAILED"));
    return ok;
  }

  /**
   * Version 20's shared classes (java/canon/src/selfsts/canon): every game field Dumpable and Extras read by reflection
   * ({@code reflectedFields()}: the declared class, the field there or in a superclass, its type) and every effect
   * class Dumpable matches by simple name ({@code Dumpable.effectNames()}: exactly one class of that name in the game
   * jar, an AbstractGameEffect).
   */
  static boolean canon(ClassPool pool, String gameJar) throws Exception {
    boolean ok = true;
    int n = 0;
    for (String[][] table : new String[][][] {selfsts.canon.Dumpable.reflectedFields(), selfsts.canon.Extras.reflectedFields()}) {
      for (String[] f : table) {
        n++;
        try {
          String type = pool.get(f[0]).getField(f[1]).getType().getName();
          if (!type.equals(f[2])) {
            ok = false;
            System.out.println("canon: " + f[0] + "." + f[1] + " is " + type + ", expected " + f[2]);
          }
        } catch (Exception e) {
          ok = false;
          System.out.println("canon: no field " + f[0] + "." + f[1] + ": " + e);
        }
      }
    }
    java.util.Map<String, java.util.List<String>> bySimple = new java.util.HashMap<>();
    try (java.util.zip.ZipFile z = new java.util.zip.ZipFile(gameJar)) {
      for (java.util.Enumeration<? extends java.util.zip.ZipEntry> en = z.entries(); en.hasMoreElements(); ) {
        String e = en.nextElement().getName();
        if (e.startsWith("com/megacrit/cardcrawl/") && e.endsWith(".class") && !e.contains("$")) {
          String cls = e.substring(0, e.length() - ".class".length()).replace('/', '.');
          bySimple.computeIfAbsent(cls.substring(cls.lastIndexOf('.') + 1), k -> new java.util.ArrayList<>()).add(cls);
        }
      }
    }
    CtClass effect = pool.get("com.megacrit.cardcrawl.vfx.AbstractGameEffect");
    java.util.List<String> names = selfsts.canon.Dumpable.effectNames();
    for (String name : names) {
      java.util.List<String> found = bySimple.getOrDefault(name, java.util.Collections.emptyList());
      if (found.size() != 1 || !pool.get(found.get(0)).subclassOf(effect)) {
        ok = false;
        System.out.println("canon: the effect " + name + " is " + found + " in the game jar (expected one AbstractGameEffect)");
      }
    }
    System.out.println("canon: " + (ok ? n + " reflected fields and " + names.size() + " effect names found" : "FAILED"));
    return ok;
  }
}
