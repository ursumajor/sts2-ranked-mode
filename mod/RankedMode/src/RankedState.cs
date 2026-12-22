using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Logging;

namespace RankedMode;

internal sealed class ActiveRun
{
    public string RunId = "";
    public string Seed = "";
    public string WindowId = "";
    public long StartedAt;

    /// <summary>Times this run was continued from a save (the game's num_reloads should not exceed it).</summary>
    public int Continues;

    /// <summary>One entry per mid-combat resume attempt (see RankedResume), sent with the result.</summary>
    public JsonArray ResumeLog = new();
}

internal sealed class PendingSubmission
{
    public string RunId = "";
    public string Payload = "";
    public int Attempts;
}

/// <summary>
/// Persistent local state: player credentials, the ranked run in progress, results waiting to upload,
/// and every ranked seed this install has played (so they stay hidden in run history).
/// Stored at &lt;user data&gt;/ranked_mode/state.json.
/// </summary>
internal static class RankedState
{
    private static readonly object Lock = new();

    public static string? Token { get; private set; }
    public static string? TokenServer { get; private set; }
    public static ActiveRun? Active { get; private set; }
    public static readonly HashSet<string> KnownSeeds = new();
    public static readonly List<PendingSubmission> Pending = new();

    /// <summary>For the active ranked run: act index -> (saved_map JSON, visited coordinates JSON).</summary>
    public static readonly SortedDictionary<int, (string Map, string Visited)> MapLog = new();

    private static string FilePath => Path.Combine(RankedConfig.Dir, "state.json");

    public static bool IsRankedSeed(string? seed) => seed != null && KnownSeeds.Contains(seed);

    public static bool IsActiveSeed(string? seed) => seed != null && Active != null && Active.Seed == seed;

    public static bool HasCredentialsFor(string server) => Token != null && TokenServer == server;

    public static void SetCredentials(string server, string token)
    {
        lock (Lock)
        {
            Token = token;
            TokenServer = server;
            Save();
        }
    }

    public static void BeginRun(string runId, string seed, string windowId)
    {
        lock (Lock)
        {
            Active = new ActiveRun
            {
                RunId = runId,
                Seed = seed,
                WindowId = windowId,
                StartedAt = DateTimeOffset.UtcNow.ToUnixTimeSeconds(),
            };
            KnownSeeds.Add(seed);
            MapLog.Clear();
            Save();
        }
    }

    /// <summary>Records the current act's map and path; saves only when something changed.</summary>
    public static void RecordAct(int actIndex, string map, string visited)
    {
        lock (Lock)
        {
            if (MapLog.TryGetValue(actIndex, out var old) && old.Map == map && old.Visited == visited)
            {
                return;
            }
            MapLog[actIndex] = (map, visited);
            Save();
        }
    }

    public static void CountContinue()
    {
        lock (Lock)
        {
            if (Active != null)
            {
                Active.Continues++;
                Save();
            }
        }
    }

    public static void NoteResume(JsonObject entry)
    {
        lock (Lock)
        {
            if (Active != null)
            {
                Active.ResumeLog.Add(entry);
                Save();
            }
        }
    }

    /// <summary>map_log payload for the server: {"acts": {"0": {"map": ..., "visited": [...]}}}, or null.</summary>
    public static JsonObject? MapLogJson()
    {
        lock (Lock)
        {
            var acts = new JsonObject();
            foreach (var (act, entry) in MapLog)
            {
                acts[act.ToString()] = new JsonObject { ["map"] = JsonNode.Parse(entry.Map), ["visited"] = JsonNode.Parse(entry.Visited) };
            }
            return acts.Count > 0 ? new JsonObject { ["acts"] = acts } : null;
        }
    }

    /// <summary>Queues a result for upload and clears the active run in one save.</summary>
    public static void EnqueueSubmission(string runId, string payload)
    {
        lock (Lock)
        {
            if (Pending.All(p => p.RunId != runId))
            {
                Pending.Add(new PendingSubmission { RunId = runId, Payload = payload });
            }
            if (Active?.RunId == runId)
            {
                Active = null;
                MapLog.Clear();
            }
            Save();
        }
    }

    public static void ClearActive()
    {
        lock (Lock)
        {
            Active = null;
            MapLog.Clear();
            Save();
        }
    }

    public static void RemovePending(PendingSubmission p)
    {
        lock (Lock)
        {
            Pending.Remove(p);
            Save();
        }
    }

    public static void BumpAttempts(PendingSubmission p)
    {
        lock (Lock)
        {
            p.Attempts++;
            Save();
        }
    }

    public static void Load()
    {
        lock (Lock)
        {
            try
            {
                if (!File.Exists(FilePath))
                {
                    return;
                }
                var root = JsonNode.Parse(File.ReadAllText(FilePath))?.AsObject();
                if (root == null)
                {
                    return;
                }
                Token = root["token"]?.GetValue<string>();
                TokenServer = root["token_server"]?.GetValue<string>();
                if (root["active"] is JsonObject a)
                {
                    Active = new ActiveRun
                    {
                        RunId = a["run_id"]?.GetValue<string>() ?? "",
                        Seed = a["seed"]?.GetValue<string>() ?? "",
                        WindowId = a["window_id"]?.GetValue<string>() ?? "",
                        StartedAt = a["started_at"]?.GetValue<long>() ?? 0,
                        Continues = a["continues"]?.GetValue<int>() ?? 0,
                        ResumeLog = a["resume_log"] is JsonArray log0 ? (JsonArray)log0.DeepClone() : new JsonArray(),
                    };
                }
                if (root["map_log"] is JsonObject log)
                {
                    foreach (var (k, v) in log)
                    {
                        if (int.TryParse(k, out int act) && v is JsonObject o)
                        {
                            MapLog[act] = (o["map"]?.GetValue<string>() ?? "", o["visited"]?.GetValue<string>() ?? "[]");
                        }
                    }
                }
                if (root["known_seeds"] is JsonArray seeds)
                {
                    foreach (var s in seeds)
                    {
                        if (s?.GetValue<string>() is { } str)
                        {
                            KnownSeeds.Add(str);
                        }
                    }
                }
                if (root["pending"] is JsonArray pending)
                {
                    foreach (var p in pending.OfType<JsonObject>())
                    {
                        Pending.Add(new PendingSubmission
                        {
                            RunId = p["run_id"]?.GetValue<string>() ?? "",
                            Payload = p["payload"]?.GetValue<string>() ?? "",
                            Attempts = p["attempts"]?.GetValue<int>() ?? 0,
                        });
                    }
                }
            }
            catch (Exception e)
            {
                Log.Error($"[RankedMode] Could not read ranked state: {e.Message}");
            }
        }
    }

    private static void Save()
    {
        try
        {
            Directory.CreateDirectory(RankedConfig.Dir);
            var root = new JsonObject
            {
                ["token"] = Token,
                ["token_server"] = TokenServer,
                ["active"] = Active == null
                    ? null
                    : new JsonObject
                    {
                        ["run_id"] = Active.RunId,
                        ["seed"] = Active.Seed,
                        ["window_id"] = Active.WindowId,
                        ["started_at"] = Active.StartedAt,
                        ["continues"] = Active.Continues,
                        ["resume_log"] = Active.ResumeLog.DeepClone(),
                    },
                ["map_log"] = new JsonObject(MapLog.Select(kv => new KeyValuePair<string, JsonNode?>(
                    kv.Key.ToString(), new JsonObject { ["map"] = kv.Value.Map, ["visited"] = kv.Value.Visited }))),
                ["known_seeds"] = new JsonArray(KnownSeeds.Select(s => (JsonNode?)JsonValue.Create(s)).ToArray()),
                ["pending"] = new JsonArray(Pending.Select(p => (JsonNode?)new JsonObject
                {
                    ["run_id"] = p.RunId,
                    ["payload"] = p.Payload,
                    ["attempts"] = p.Attempts,
                }).ToArray()),
            };
            var tmp = FilePath + ".tmp";
            File.WriteAllText(tmp, root.ToJsonString());
            File.Move(tmp, FilePath, overwrite: true);
        }
        catch (Exception e)
        {
            Log.Error($"[RankedMode] Could not save ranked state: {e.Message}");
        }
    }
}
