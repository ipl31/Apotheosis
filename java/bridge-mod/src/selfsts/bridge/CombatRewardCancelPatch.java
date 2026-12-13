package selfsts.bridge;

import com.evacipated.cardcrawl.modthespire.lib.SpirePatch;
import com.evacipated.cardcrawl.modthespire.lib.SpireReturn;
import com.megacrit.cardcrawl.dungeons.AbstractDungeon;
import communicationmod.ChoiceScreenUtils;

/**
 * The reward screen's overlay cancel button as a command (version 24, 2026-12-13).
 *
 * <p>A labelled reward screen (CombatRewardScreen.open(String): Cauldron's, Orrery's, Tiny House's) hides the Proceed
 * button and shows the overlay cancel button; in a shop that button closes the screen back to the shop room, whose
 * merchant stays clickable (CancelButton.update: {@code AbstractDungeon.closeCurrentScreen()}). The engine models it
 * (screens/combat_reward_screen.rs {@code legal}: {@code skip} while the cancel button shows), and the bridge sends
 * that {@code skip} as {@code return}. CommunicationMod 1.2.1 has no command for it: its
 * {@code isCancelButtonAvailable} is false on COMBAT_REWARD whatever the button shows, so the game refused
 * {@code return} and the run stopped (class {@code refused}; seed 2625225690707905264, Cauldron bought at floor 54's
 * shop). Its {@code proceed} there is no substitute: {@code clickProceedButton} shows the hidden Proceed button and
 * clicks it, which closes the screen and opens the map (ProceedButton.update), leaving the shop.
 *
 * <p>CommunicationMod's own later fix (its repository, "Allow shop 'combat' rewards like cauldron to be skipped",
 * merged after 1.2.1 and not released) makes the cancel command available on COMBAT_REWARD exactly while the cancel
 * button shows and names it {@code skip}; this patch does the same for 1.2.1. It presses the button itself
 * ({@code hb.clicked}, as 1.2.1 presses the cancel button of the map, the shop screen and a grid) where that fix calls
 * {@code closeCurrentScreen()}: the button's own {@code update} also hides it and clears {@code screenSwap}, which is
 * the transition the engine models. Every other screen is left to CommunicationMod.
 */
public class CombatRewardCancelPatch {
  static boolean rewardScreen(ChoiceScreenUtils.ChoiceType t) {
    return t == ChoiceScreenUtils.ChoiceType.COMBAT_REWARD;
  }

  /** Whether the overlay cancel button shows (CommunicationMod's later {@code isCombatRewardCloseAvailable}). */
  public static boolean cancelShown() {
    return AbstractDungeon.overlayMenu != null && !AbstractDungeon.overlayMenu.cancelButton.isHidden;
  }

  @SpirePatch(clz = ChoiceScreenUtils.class, method = "isCancelButtonAvailable",
      paramtypez = {ChoiceScreenUtils.ChoiceType.class})
  public static class Available {
    public static SpireReturn<Boolean> Prefix(ChoiceScreenUtils.ChoiceType t) {
      return rewardScreen(t) ? SpireReturn.Return(cancelShown()) : SpireReturn.Continue();
    }
  }

  @SpirePatch(clz = ChoiceScreenUtils.class, method = "getCancelButtonText",
      paramtypez = {ChoiceScreenUtils.ChoiceType.class})
  public static class Text {
    public static SpireReturn<String> Prefix(ChoiceScreenUtils.ChoiceType t) {
      return rewardScreen(t) ? SpireReturn.Return("skip") : SpireReturn.Continue();
    }
  }

  @SpirePatch(clz = ChoiceScreenUtils.class, method = "pressCancelButton",
      paramtypez = {ChoiceScreenUtils.ChoiceType.class})
  public static class Press {
    public static SpireReturn<Void> Prefix(ChoiceScreenUtils.ChoiceType t) {
      if (!rewardScreen(t)) {
        return SpireReturn.Continue();
      }
      AbstractDungeon.overlayMenu.cancelButton.hb.clicked = true;
      return SpireReturn.Return();
    }
  }
}
