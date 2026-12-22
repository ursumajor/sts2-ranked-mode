using System;
using System.Threading.Tasks;
using HarmonyLib;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.Multiplayer;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Logging;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Multiplayer.Replay;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;

namespace RankedMode.Patches;

/// <summary>Hooks for <see cref="RankedResume" />: recording inputs, and feeding them back after Continue.</summary>
[HarmonyPatch(typeof(CombatReplayWriter))]
internal static class ReplayWriterPatches
{
    [HarmonyPostfix]
    [HarmonyPatch("RecordGameAction")]
    private static void AfterAction(CombatReplayWriter __instance) => RankedResume.OnRecorded(__instance);

    [HarmonyPostfix]
    [HarmonyPatch("RecordPlayerChoice")]
    private static void AfterChoice(CombatReplayWriter __instance) => RankedResume.OnRecorded(__instance);

    [HarmonyPrefix]
    [HarmonyPatch(nameof(CombatReplayWriter.RecordInitialState))]
    private static void BeforeInitialState(SerializableRun serializableRun)
    {
        try
        {
            RankedResume.BeforeRecordInitialState(serializableRun);
        }
        catch (Exception e)
        {
            Log.Error($"[RankedMode] Combat resume setup failed: {e}");
        }
    }

    [HarmonyPostfix]
    [HarmonyPatch(nameof(CombatReplayWriter.RecordInitialState))]
    private static void AfterInitialState() => RankedResume.AfterRecordInitialState();
}

[HarmonyPatch(typeof(RunManager), nameof(RunManager.EnterMapPointInternal))]
internal static class EnterMapPointPatch
{
    private static void Prefix(AbstractRoom? preFinishedRoom) => RankedResume.OnEnterMapPoint(preFinishedRoom);
}

/// <summary>
/// While resuming, selection screens for choices that were already made are skipped: the game is told the choice
/// comes from elsewhere (the path it uses for other players' choices), and the recorded answer is returned.
/// </summary>
[HarmonyPatch]
internal static class ResumeChoicePatches
{
    [HarmonyPrefix]
    [HarmonyPatch(typeof(CardSelectCmd), "ShouldSelectLocalCard")]
    private static bool CardLocal(Player player, ref bool __result) => NotRecorded(player, ref __result);

    [HarmonyPrefix]
    [HarmonyPatch(typeof(RelicSelectCmd), "ShouldSelectLocalRelic")]
    private static bool RelicLocal(Player player, ref bool __result) => NotRecorded(player, ref __result);

    private static bool NotRecorded(Player player, ref bool __result)
    {
        if (!RankedResume.Resuming || !RankedResume.HasChoiceFor(player))
        {
            return true;
        }
        __result = false;
        return false;
    }

    [HarmonyPrefix]
    [HarmonyPatch(typeof(PlayerChoiceSynchronizer), nameof(PlayerChoiceSynchronizer.WaitForRemoteChoice))]
    private static bool RecordedChoice(PlayerChoiceSynchronizer __instance, Player player, uint choiceId,
        ref Task<PlayerChoiceResult> __result)
    {
        if (!RankedResume.Resuming || !RankedResume.TryTakeChoice(choiceId, out var net))
        {
            return true;
        }
        var players = Traverse.Create(__instance).Field("_players").GetValue<IPlayerCollection>();
        // Let the replay writer record it again, so the rebuilt log has it for the next Continue.
        Traverse.Create(__instance).Field("PlayerChoiceReceived").GetValue<Action<Player, uint, NetPlayerChoiceResult>>()
            ?.Invoke(player, choiceId, net);
        __result = Task.FromResult(PlayerChoiceResult.FromNetData(player, players, net));
        return false;
    }
}
