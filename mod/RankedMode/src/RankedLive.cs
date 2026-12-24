using System;
using System.Text.Json.Nodes;
using System.Threading.Tasks;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Logging;
using MegaCrit.Sts2.Core.Saves;

namespace RankedMode;

/// <summary>
/// Live view (0.5.0): every time the game saves the ranked run (each room), send a snapshot to the server so the
/// website can show the run in progress. The seed is removed first. Snapshots are best effort: a failed send is
/// simply replaced by the next one. Called on a background thread (see RankedCapture).
/// </summary>
internal static class RankedLive
{
    private const int MinSecondsBetweenSends = 3;

    private static readonly object Lock = new();
    private static string? _latest;      // payload waiting to be sent
    private static string? _lastSent;    // run JSON of the last snapshot sent
    private static string? _runId;
    private static bool _sending;

    public static void OnSave(SerializableRun run)
    {
        var active = RankedState.Active;
        if (active == null || run.SerializableRng?.Seed != active.Seed)
        {
            return;
        }
        try
        {
            var json = JsonNode.Parse(JsonSerializationUtility.ToJson(run))!.AsObject();
            if (json["rng"] is JsonObject rng)
            {
                rng.Remove("seed");
            }
            string runJson = json.ToJsonString();
            var payload = new JsonObject
            {
                ["run"] = json,
                ["map_log"] = RankedState.MapLogJson(),
                ["mod_version"] = RankedMod.Version,
            };
            lock (Lock)
            {
                if (runJson == _lastSent)
                {
                    return;
                }
                _lastSent = runJson;
                _latest = payload.ToJsonString();
                _runId = active.RunId;
                if (_sending)
                {
                    return;
                }
                _sending = true;
            }
            TaskHelper.RunSafely(SendLoop());
        }
        catch (Exception e)
        {
            Log.Warn($"[RankedMode] Could not build the live snapshot: {e.Message}");
        }
    }

    private static async Task SendLoop()
    {
        try
        {
            while (true)
            {
                string? payload, runId;
                lock (Lock)
                {
                    payload = _latest;
                    runId = _runId;
                    _latest = null;
                    if (payload == null || runId == null)
                    {
                        _sending = false;
                        return;
                    }
                }
                try
                {
                    await RankedApi.Progress(runId, payload);
                }
                catch (Exception e)
                {
                    Log.Info($"[RankedMode] Live snapshot not sent: {RankedApi.Describe(e)}");
                }
                await Task.Delay(TimeSpan.FromSeconds(MinSecondsBetweenSends));
            }
        }
        catch
        {
            lock (Lock)
            {
                _sending = false;
            }
        }
    }
}
