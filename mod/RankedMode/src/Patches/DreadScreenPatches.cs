using System;
using System.Collections.Generic;
using System.Linq;
using Godot;
using HarmonyLib;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Logging;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes.GodotExtensions;
using MegaCrit.Sts2.Core.Nodes.Screens.CharacterSelect;
using MegaCrit.Sts2.Core.Nodes.Screens.Dread;

namespace RankedMode.Patches;

/// <summary>
/// Reuses the Dread screen for ranked runs. These patches only do anything while
/// <see cref="RankedSession.ScreenActive" /> is set, so normal Dread is untouched.
///
/// In ranked:
/// - the character-choice UI (character row, rotation option, streak chain, Dread records) and the base
///   game's "under construction" note are hidden, and
///   selection is locked to the window's character;
/// - while no window is open, the screen shows a large countdown to the next one (Embark hidden, Back works)
///   and switches to the open state by itself when it opens;
/// - while open, a small countdown shows when the window closes;
/// - after the player has finished their run in the open window, it shows their result and a Share button;
/// - the rotating-character option never begins a rotation;
/// - the player's Dread preferences and rotation progress aren't touched;
/// - Embark first fetches the secret seed from the server;
/// </summary>
[HarmonyPatch(typeof(NDreadScreen))]
internal static class DreadScreenPatches
{
    private static int _lastShownSecond = -1;

    private static T? F<T>(NDreadScreen screen, string field) where T : class =>
        Traverse.Create(screen).Field(field).GetValue<T>();

    private static List<NCharacterSelectButton> Buttons(NDreadScreen screen) =>
        F<List<NCharacterSelectButton>>(screen, "_charSelectButtons") ?? new List<NCharacterSelectButton>();

    private static NCharacterSelectButton? AssignedButton(NDreadScreen screen)
    {
        var rotating = F<NCharacterSelectButton>(screen, "_rotatingCharacterButton");
        return Buttons(screen).FirstOrDefault(b => b != rotating && b.Character?.Id.ToString() == RankedSession.Character);
    }

    private const string CountdownName = "RankedCountdown";   // small, top centre, while open
    private const string ClosedPanelName = "RankedClosedPanel"; // large, centred, while closed
    private const string ShareButtonName = "RankedShareButton"; // under the result, after the player's run
    private static readonly Color Gold = new(0.95f, 0.82f, 0.45f);

    // Nodes hidden for ranked, with their visibility before we touched them, so normal Dread gets them back.
    private static readonly Dictionary<Control, bool> _hidden = new();

    // UI that ranked doesn't use: the character row, the rotating-character option, the Dread win-streak
    // chain, the per-character Dread records, and the base game's "under construction" note.
    private static readonly string[] CharacterUiFields =
    {
        "_charButtonContainer", "_startRotationTickbox", "_startRotationLabel", "_rotatingImage",
        "_chainVisualization", "_scoreLabels", "_scoreValues", "_underConstruction",
    };

    [HarmonyPostfix]
    [HarmonyPatch(nameof(NDreadScreen.OnSubmenuOpened))]
    private static void AfterOpened(NDreadScreen __instance) => ApplyRankedUi(__instance);

    /// <summary>Sets up the screen for the current state: normal Dread, ranked open, or ranked closed.</summary>
    public static void ApplyRankedUi(NDreadScreen screen)
    {
        var countdown = Label(screen, CountdownName, 20);
        var closedPanel = Label(screen, ClosedPanelName, 40);
        var share = ShareButton(screen);
        share.Visible = RankedSession.ScreenActive && RankedSession.Result != null;
        share.Text = "Share";
        Layout(screen);
        _lastShownSecond = -1;
        if (!RankedSession.ScreenActive)
        {
            countdown.Visible = closedPanel.Visible = false;
            RestoreHidden();
            return;
        }

        HideCharacterUi(screen);
        var embark = F<NButton>(screen, "_embarkButton");
        if (RankedSession.Closed)
        {
            Hide(embark);
            embark?.Disable();
        }
        else if (embark != null && _hidden.Remove(embark, out bool wasVisible))
        {
            embark.Visible = wasVisible;
        }
        countdown.Visible = !RankedSession.Closed;
        closedPanel.Visible = RankedSession.Closed;

        // Select the window's character (the background art and name show it, even while closed).
        var assigned = AssignedButton(screen);
        if (assigned == null)
        {
            Log.Error($"[RankedMode] Ranked character {RankedSession.Character} not found on the Dread screen.");
            RankedUi.Popup("Ranked", $"This ranked window uses {RankedSession.Character}, which this game version doesn't have.");
            embark?.Disable();
            return;
        }
        Traverse.Create(screen).Field("_overriddenFocusedControl").SetValue(assigned);
        Callable.From(() =>
        {
            if (GodotObject.IsInstanceValid(assigned) && RankedSession.ScreenActive)
            {
                if (assigned.IsSelected)
                {
                    screen.SelectCharacter(assigned);   // re-run the selection logic (e.g. closed -> open)
                }
                else
                {
                    assigned.Select();
                }
            }
        }).CallDeferred();
        UpdateLabels(screen);
    }

    private static Label Label(NDreadScreen screen, string name, int size)
    {
        if (screen.GetNodeOrNull<Label>(name) is { } existing)
        {
            return existing;
        }
        var label = new Label { Name = name, HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center };
        label.AddThemeFontSizeOverride("font_size", size);
        label.AddThemeColorOverride("font_color", Gold);
        label.AddThemeColorOverride("font_outline_color", Colors.Black);
        label.AddThemeConstantOverride("outline_size", size / 4);
        label.AddThemeConstantOverride("line_spacing", size / 5);
        label.MouseFilter = Control.MouseFilterEnum.Ignore;
        label.Visible = false;
        screen.AddChild(label);
        return label;
    }

    private static Button ShareButton(NDreadScreen screen)
    {
        if (screen.GetNodeOrNull<Button>(ShareButtonName) is { } existing)
        {
            return existing;
        }
        var button = new Button { Name = ShareButtonName, Text = "Share", Visible = false, FocusMode = Control.FocusModeEnum.All };
        button.AddThemeFontSizeOverride("font_size", 28);
        foreach (string c in new[] { "font_color", "font_focus_color" })
        {
            button.AddThemeColorOverride(c, Gold);
        }
        button.AddThemeColorOverride("font_hover_color", Colors.White);
        button.AddThemeColorOverride("font_pressed_color", Colors.White);
        button.AddThemeColorOverride("font_outline_color", Colors.Black);
        button.AddThemeConstantOverride("outline_size", 6);
        StyleBoxFlat Box(Color bg, Color border) => new()
        {
            BgColor = bg, BorderColor = border,
            BorderWidthLeft = 3, BorderWidthTop = 3, BorderWidthRight = 3, BorderWidthBottom = 3,
            CornerRadiusTopLeft = 10, CornerRadiusTopRight = 10, CornerRadiusBottomLeft = 10, CornerRadiusBottomRight = 10,
        };
        var navy = new Color(26 / 255f, 26 / 255f, 46 / 255f, 0.92f);
        button.AddThemeStyleboxOverride("normal", Box(navy, Gold));
        button.AddThemeStyleboxOverride("focus", Box(navy, Colors.White));
        button.AddThemeStyleboxOverride("hover", Box(navy.Lightened(0.15f), Colors.White));
        button.AddThemeStyleboxOverride("pressed", Box(navy.Darkened(0.2f), Gold));
        button.Pressed += () => CopyShareText(button);
        screen.AddChild(button);
        return button;
    }

    private static void CopyShareText(Button button)
    {
        if (RankedSession.Result is not { } result)
        {
            return;
        }
        string text = result.ShareText();
        DisplayServer.ClipboardSet(text);
        Log.Info("[RankedMode] Copied share text to the clipboard.");
        button.Text = "Copied!";
        button.GetTree().CreateTimer(2.0).Timeout += () =>
        {
            if (GodotObject.IsInstanceValid(button))
            {
                button.Text = "Share";
            }
        };
    }

    /// <summary>
    /// Position the labels from the screen's current size (anchor presets on code-created labels left them in
    /// the top-left corner). Called on every update, so window resizes are followed too.
    /// </summary>
    private static void Layout(NDreadScreen screen)
    {
        var area = screen.Size;
        if (area.X <= 0 || area.Y <= 0)
        {
            area = screen.GetViewportRect().Size;
        }
        if (screen.GetNodeOrNull<Label>(CountdownName) is { } countdown)
        {
            countdown.Position = new Vector2(0, 18);
            countdown.Size = new Vector2(area.X, 40);
        }
        if (screen.GetNodeOrNull<Label>(ClosedPanelName) is { } panel)
        {
            panel.Position = Vector2.Zero;
            panel.Size = area;
        }
        if (screen.GetNodeOrNull<Button>(ShareButtonName) is { } share)
        {
            var size = new Vector2(240, 64);
            share.Size = size;
            share.Position = new Vector2((area.X - size.X) / 2, area.Y / 2 + 150);
        }
    }

    private static void Hide(Control? node)
    {
        if (node == null)
        {
            return;
        }
        _hidden.TryAdd(node, node.Visible);
        node.Visible = false;
    }

    private static void HideCharacterUi(NDreadScreen screen)
    {
        foreach (string field in CharacterUiFields)
        {
            Hide(F<Control>(screen, field));
        }
    }

    private static void RestoreHidden()
    {
        foreach (var (node, visible) in _hidden)
        {
            if (GodotObject.IsInstanceValid(node))
            {
                node.Visible = visible;
            }
        }
        _hidden.Clear();
    }

    private static string Countdown(long seconds)
    {
        var t = TimeSpan.FromSeconds(Math.Max(0, seconds));
        return t.TotalDays >= 1 ? $"{(int)t.TotalDays}d {t:hh\\:mm\\:ss}" : t.ToString("hh\\:mm\\:ss");
    }

    private static string CharacterName() =>
        (RankedSession.Character?.Split('.').Last() ?? "?").Replace('_', ' ') is var n && n.Length > 0
            ? char.ToUpperInvariant(n[0]) + n[1..].ToLowerInvariant() : "?";

    private static void UpdateLabels(NDreadScreen screen)
    {
        Layout(screen);
        long now = RankedSession.ServerNow;
        if (RankedSession.Closed)
        {
            if (screen.GetNodeOrNull<Label>(ClosedPanelName) is not { } panel)
            {
                return;
            }
            if (RankedSession.Result is { } result)
            {
                long closes = RankedSession.WindowEndsAt - now;
                panel.Text = (result.Victory ? "VICTORY" : "DEFEAT")
                    + $"\nFloor {result.Floors} · Act {result.Act}\n\n"
                    + (closes > 0 ? $"Ranked closes in {Countdown(closes)}" : "Ranked window closed");
                return;
            }
            if (RankedSession.Notice != null)
            {
                panel.Text = $"RANKED\n{RankedSession.Notice}";
                return;
            }
            long left = RankedSession.OpensAt - now;
            var local = DateTimeOffset.FromUnixTimeSeconds(RankedSession.OpensAt).ToLocalTime();
            panel.Text = left > 0
                ? $"RANKED\nopens in {Countdown(left)}\n\nNext run: {CharacterName()} · {local:ddd HH:mm}"
                : "RANKED\nopening…";
        }
        else if (screen.GetNodeOrNull<Label>(CountdownName) is { } countdown)
        {
            long left = RankedSession.WindowEndsAt - now;
            countdown.Text = left > 0 ? $"Ranked · {CharacterName()} · closes in {Countdown(left)}" : "Ranked · window closed";
        }
    }

    [HarmonyPostfix]
    [HarmonyPatch(nameof(NDreadScreen._Process))]
    private static void AfterProcess(NDreadScreen __instance)
    {
        if (!RankedSession.ScreenActive)
        {
            return;
        }
        long now = RankedSession.ServerNow;
        if (RankedSession.Closed && RankedSession.Result == null && now >= RankedSession.OpensAt && RankedSession.Notice == null
            && !RankedSession.Refreshing && now >= RankedSession.RetryAt)
        {
            RankedSession.Refreshing = true;
            TaskHelper.RunSafely(RankedFlow.RefreshClosedScreenAsync(__instance));
        }
        int second = (int)(now % 60);
        if (second == _lastShownSecond)
        {
            return;
        }
        _lastShownSecond = second;
        UpdateLabels(__instance);
    }

    [HarmonyPostfix]
    [HarmonyPatch(nameof(NDreadScreen.OnSubmenuClosed))]
    private static void AfterClosed(NDreadScreen __instance)
    {
        foreach (string name in new[] { CountdownName, ClosedPanelName })
        {
            if (__instance.GetNodeOrNull<Label>(name) is { } label)
            {
                label.Visible = false;
            }
        }
        if (__instance.GetNodeOrNull<Button>(ShareButtonName) is { } share)
        {
            share.Visible = false;
        }
        RestoreHidden();
        // Buttons we disabled are re-enabled by the base game's OnSubmenuOpened next time.
        RankedSession.EndScreen();
    }

    /// <summary>Any attempt to select another character (click, controller, preferred-character focus) is redirected.</summary>
    [HarmonyPrefix]
    [HarmonyPatch(nameof(NDreadScreen.SelectCharacter))]
    private static bool BeforeSelect(NDreadScreen __instance, NCharacterSelectButton charSelectButton)
    {
        if (!RankedSession.ScreenActive)
        {
            return true;
        }
        if (charSelectButton.Character?.Id.ToString() == RankedSession.Character
            && charSelectButton != F<NCharacterSelectButton>(__instance, "_rotatingCharacterButton"))
        {
            return true;
        }
        charSelectButton.Deselect();
        var assigned = AssignedButton(__instance);
        if (assigned != null && !assigned.IsSelected)
        {
            assigned.Select();
        }
        return false;
    }

    /// <summary>
    /// Ranked plays the window's character even if this player hasn't unlocked it yet, so re-enable Embark
    /// (the base game disables it for locked characters). Also keep the rotation tickbox hidden.
    /// </summary>
    [HarmonyPostfix]
    [HarmonyPatch(nameof(NDreadScreen.SelectCharacter))]
    private static void AfterSelect(NDreadScreen __instance)
    {
        if (!RankedSession.ScreenActive)
        {
            return;
        }
        HideCharacterUi(__instance);
        bool animating = Traverse.Create(__instance).Field("_doingChainAnimation").GetValue<bool>();
        if (RankedSession.Closed)
        {
            F<NButton>(__instance, "_embarkButton")?.Disable();
        }
        else if (!animating && !RankedSession.EmbarkInFlight)
        {
            F<NButton>(__instance, "_embarkButton")?.Enable();
        }
    }

    [HarmonyPostfix]
    [HarmonyPatch("SetSelectedCharacterVisuals")]
    private static void AfterVisuals(NDreadScreen __instance)
    {
        if (RankedSession.ScreenActive)
        {
            // The base game re-shows the rotation tickbox, streak chain and rotating image on every selection.
            foreach (string field in CharacterUiFields)
            {
                if (F<Control>(__instance, field) is { } node)
                {
                    Hide(node);
                }
            }
        }
    }

    [HarmonyPrefix]
    [HarmonyPatch("IsBeginningRotation")]
    private static bool NeverRotate(ref bool __result)
    {
        if (!RankedSession.ScreenActive)
        {
            return true;
        }
        __result = false;
        return false;
    }

    /// <summary>Don't overwrite the player's preferred Dread character / rotation settings with ranked's.</summary>
    [HarmonyPrefix]
    [HarmonyPatch("UpdateProgressForRotation")]
    private static bool SkipProgressForRotation() => !RankedSession.ScreenActive;

    [HarmonyPrefix]
    [HarmonyPatch("OnEmbarkPressed")]
    private static bool OnEmbarkPressed(NDreadScreen __instance)
    {
        if (!RankedSession.ScreenActive || RankedSession.BypassEmbarkPatch)
        {
            return true;
        }
        if (RankedSession.Closed)
        {
            return false;   // nothing to embark on yet (also blocks the Embark hotkey)
        }
        if (!RankedSession.EmbarkInFlight)
        {
            TaskHelper.RunSafely(RankedFlow.EmbarkAsync(__instance));
        }
        return false;
    }

    /// <summary>Last check before the run starts: only the server seed and the window's character.</summary>
    [HarmonyPrefix]
    [HarmonyPatch(nameof(NDreadScreen.BeginRun))]
    private static bool BeforeBeginRun(NDreadScreen __instance, string seed)
    {
        if (!RankedSession.ScreenActive)
        {
            return true;
        }
        string? character = __instance.Lobby.LocalPlayer.character?.Id.ToString();
        if (RankedSession.SecretSeed == null || seed != RankedSession.SecretSeed || character != RankedSession.Character)
        {
            Log.Error($"[RankedMode] Refusing to begin ranked run (seed ok: {seed == RankedSession.SecretSeed}, character: {character}).");
            RankedUi.Popup("Ranked", "Something went wrong starting the ranked run. Please go back and try again.");
            return false;
        }
        return true;
    }
}
