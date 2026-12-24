using System;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading.Tasks;
using HarmonyLib;
using MegaCrit.Sts2.Core.Logging;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Runs;

namespace RankedMode.Patches;

/// <summary>
/// The game only saves the current act's map and clears the visited coordinates on every act change, so by the
/// end of a run earlier acts are gone. Every time the game builds a save (each room, and once more at run end),
/// record the current act's real map and path for the ranked run. The server's run viewer draws them.
///
/// ToSave runs on the main thread right as a map node is clicked (twice per room: the save and the replay
/// writer's snapshot), so the JSON work is done on a background thread to keep the map from stuttering.
/// </summary>
[HarmonyPatch(typeof(RunManager), nameof(RunManager.ToSave))]
internal static class MapCapturePatch
{
    private static void Postfix(SerializableRun __result)
    {
        try
        {
            if (__result == null || !RankedState.IsActiveSeed(__result.SerializableRng?.Seed))
            {
                return;
            }
            var run = __result;
            int act = run.CurrentActIndex;
            // ToSave builds these fresh, so they are safe to read from another thread.
            var saved = act >= 0 && act < run.Acts.Count ? run.Acts[act].SavedMap : null;
            var coords = run.VisitedMapCoords.ToList();
            bool resuming = RankedResume.Resuming;
            RankedCapture.Enqueue(() =>
            {
                if (saved != null)
                {
                    string map = JsonSerializer.Serialize(saved, JsonSerializationUtility.GetTypeInfo<SerializableActMap>());
                    string visited = new JsonArray(coords
                        .Select(c => (JsonNode?)new JsonObject { ["col"] = c.col, ["row"] = c.row }).ToArray()).ToJsonString();
                    RankedState.RecordAct(act, map, visited);
                }
                if (!resuming)
                {
                    RankedLive.OnSave(run);
                }
            });
        }
        catch (Exception e)
        {
            Log.Warn($"[RankedMode] Could not record the map for the run viewer: {e.Message}");
        }
    }
}

/// <summary>A single background lane for save-time work, run in order.</summary>
internal static class RankedCapture
{
    private static readonly object Lock = new();
    private static Task _tail = Task.CompletedTask;

    public static void Enqueue(Action work)
    {
        lock (Lock)
        {
            _tail = _tail.ContinueWith(_ =>
            {
                try
                {
                    work();
                }
                catch (Exception e)
                {
                    Log.Warn($"[RankedMode] Background save capture failed: {e.Message}");
                }
            }, TaskScheduler.Default);
        }
    }

    /// <summary>Waits (briefly) for queued work, e.g. so the final map is recorded before the result is built.</summary>
    public static void Drain(TimeSpan timeout)
    {
        Task tail;
        lock (Lock)
        {
            tail = _tail;
        }
        try
        {
            if (!tail.Wait(timeout))
            {
                Log.Warn("[RankedMode] Background save capture still running; continuing without waiting.");
            }
        }
        catch
        {
            // Work items catch their own errors.
        }
    }
}
