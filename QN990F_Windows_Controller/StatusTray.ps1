$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName WindowsFormsIntegration
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @'
using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Runtime.InteropServices;

public static class TVStatusIcon {
    [DllImport("user32.dll")]
    private static extern bool DestroyIcon(IntPtr icon);

    public static Icon Create(string badge, Color badgeColor) {
        using (var bitmap = new Bitmap(32, 32))
        using (var graphics = Graphics.FromImage(bitmap))
        using (var border = new Pen(Color.White, 2))
        using (var font = new Font("Segoe UI", 17, FontStyle.Bold, GraphicsUnit.Pixel))
        using (var badgeFont = new Font("Segoe UI", 12, FontStyle.Bold, GraphicsUnit.Pixel))
        using (var badgeBrush = new SolidBrush(badgeColor))
        using (var format = new StringFormat()) {
            graphics.SmoothingMode = SmoothingMode.AntiAlias;
            graphics.FillRectangle(Brushes.Black, 1, 3, 29, 24);
            graphics.DrawRectangle(border, 1, 3, 29, 24);
            format.Alignment = StringAlignment.Center;
            format.LineAlignment = StringAlignment.Center;
            graphics.DrawString("TV", font, Brushes.White, new RectangleF(1, 3, 29, 24), format);
            if (badge.Length > 0) {
                graphics.FillEllipse(badgeBrush, 18, 18, 14, 14);
                graphics.DrawString(badge, badgeFont, Brushes.Black, new RectangleF(18, 17, 14, 14), format);
            }
            var handle = bitmap.GetHicon();
            try {
                using (var icon = Icon.FromHandle(handle)) { return (Icon)icon.Clone(); }
            } finally { DestroyIcon(handle); }
        }
    }
}

public static class TVFlyoutNative {
    [StructLayout(LayoutKind.Sequential)]
    public struct Rect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    private struct Point { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)]
    private struct MonitorInfo {
        public int Size;
        public Rect Monitor, Work;
        public uint Flags;
    }
    [DllImport("user32.dll")] private static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr hwnd, out Rect rect);
    [DllImport("user32.dll")] private static extern IntPtr MonitorFromPoint(Point point, uint flags);
    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    private static extern bool GetMonitorInfo(IntPtr monitor, ref MonitorInfo info);
    [DllImport("user32.dll")]
    private static extern bool SetWindowPos(IntPtr hwnd, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attribute, ref int value, int size);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongW")]
    private static extern int GetWindowLong32(IntPtr hwnd, int index);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")]
    private static extern IntPtr GetWindowLong64(IntPtr hwnd, int index);
    [DllImport("user32.dll", EntryPoint = "SetWindowLongW")]
    private static extern int SetWindowLong32(IntPtr hwnd, int index, int value);
    [DllImport("user32.dll", EntryPoint = "SetWindowLongPtrW")]
    private static extern IntPtr SetWindowLong64(IntPtr hwnd, int index, IntPtr value);
    [DllImport("user32.dll")]
    private static extern bool SetLayeredWindowAttributes(IntPtr hwnd, uint key, byte alpha, uint flags);

    private const long LayeredStyle = 0x80000;
    private static IntPtr opacityWindow;
    private static long ExtendedStyle(IntPtr hwnd) {
        return IntPtr.Size == 8 ? GetWindowLong64(hwnd, -20).ToInt64() : GetWindowLong32(hwnd, -20);
    }
    private static void SetExtendedStyle(IntPtr hwnd, long style) {
        if (IntPtr.Size == 8) { SetWindowLong64(hwnd, -20, new IntPtr(style)); }
        else { SetWindowLong32(hwnd, -20, (int)style); }
    }
    public static bool SetOpacity(IntPtr hwnd, byte alpha) {
        if (hwnd == IntPtr.Zero) { return false; }
        if (opacityWindow != hwnd) {
            long style = ExtendedStyle(hwnd);
            // Do not interfere with another owner's per-pixel/layered rendering.
            if ((style & LayeredStyle) != 0) { return false; }
            SetExtendedStyle(hwnd, style | LayeredStyle);
            if ((ExtendedStyle(hwnd) & LayeredStyle) == 0) { return false; }
            opacityWindow = hwnd;
        }
        return SetLayeredWindowAttributes(hwnd, 0, alpha, 2);
    }
    public static void ResetOpacity(IntPtr hwnd) {
        if (opacityWindow == IntPtr.Zero || opacityWindow != hwnd) { return; }
        SetLayeredWindowAttributes(hwnd, 0, 255, 2);
        SetExtendedStyle(hwnd, ExtendedStyle(hwnd) & ~LayeredStyle);
        opacityWindow = IntPtr.Zero;
        // Restore the ordinary WPF/DWM window after each transition.
        SetWindowPos(hwnd, IntPtr.Zero, 0, 0, 0, 0, 0x37);
    }
    public static byte OpacityAt(double from, double to, double elapsedMs, double durationMs) {
        double t = durationMs <= 0 ? 1 : Math.Max(0, Math.Min(1, elapsedMs / durationMs));
        double eased = 1 - Math.Pow(1 - t, 3);
        return (byte)Math.Max(0, Math.Min(255, Math.Round(from + (to - from) * eased)));
    }

    public static void Style(IntPtr hwnd, bool dark) {
        int rounded = 2, darkMode = dark ? 1 : 0;
        // Unsupported DWM attributes are ignored on older Windows versions.
        DwmSetWindowAttribute(hwnd, 33, ref rounded, sizeof(int));
        DwmSetWindowAttribute(hwnd, 20, ref darkMode, sizeof(int));
    }

    public static Rect Placement(Rect area, int x, int y, int width, int height) {
        Rect inner = InsetArea(area);
        width = Math.Max(1, Math.Min(width, inner.Right - inner.Left));
        height = Math.Max(1, Math.Min(height, inner.Bottom - inner.Top));
        int left = Math.Max(inner.Left, Math.Min(x - width, inner.Right - width));
        int top = Math.Max(inner.Top, Math.Min(y - height - 8, inner.Bottom - height));
        return new Rect { Left = left, Top = top, Right = left + width, Bottom = top + height };
    }
    public static Rect InsetArea(Rect area) {
        int x = Math.Min(8, Math.Max(0, (area.Right - area.Left - 1) / 2));
        int y = Math.Min(8, Math.Max(0, (area.Bottom - area.Top - 1) / 2));
        return new Rect { Left = area.Left + x, Top = area.Top + y, Right = area.Right - x, Bottom = area.Bottom - y };
    }

    private static Point anchor;
    private static Rect workArea;
    private static bool hasAnchor;
    public static Rect WorkArea { get { return workArea; } }

    public static void CaptureAnchor() {
        hasAnchor = false;
        workArea = new Rect();
        if (!GetCursorPos(out anchor)) { return; }
        var info = new MonitorInfo { Size = Marshal.SizeOf(typeof(MonitorInfo)) };
        if (!GetMonitorInfo(MonitorFromPoint(anchor, 2), ref info)) { return; }
        workArea = info.Work;
        hasAnchor = true;
    }

    public static void RefreshWorkArea() {
        if (!hasAnchor) { return; }
        var info = new MonitorInfo { Size = Marshal.SizeOf(typeof(MonitorInfo)) };
        if (GetMonitorInfo(MonitorFromPoint(anchor, 2), ref info)) { workArea = info.Work; }
    }

    public static void Position(IntPtr hwnd) {
        Rect window;
        if (!hasAnchor || !GetWindowRect(hwnd, out window)) { return; }
        var target = Placement(workArea, anchor.X, anchor.Y, window.Right - window.Left, window.Bottom - window.Top);
        // WPF's MaxWidth/MaxHeight normally fit the window first. The native size
        // clamp is a final guard while a monitor/DPI change is being processed.
        bool sameSize = target.Right - target.Left == window.Right - window.Left &&
                        target.Bottom - target.Top == window.Bottom - window.Top;
        SetWindowPos(hwnd, IntPtr.Zero, target.Left, target.Top,
            target.Right - target.Left, target.Bottom - target.Top, sameSize ? 0x15u : 0x14u);
    }
}
'@

$AppDir = Join-Path $env:LOCALAPPDATA "QN990FController"
$StatusPath = Join-Path $AppDir "status.json"
$ConfigPath = Join-Path $AppDir "config.json"
$ControllerPath = Join-Path $AppDir "QN990FController.py"
$ControllerPidPath = Join-Path $AppDir "controller.pid"
$PythonWPath = Join-Path $AppDir "venv\Scripts\pythonw.exe"
$TrayPidPath = Join-Path $AppDir "status-tray.pid"
$ConfigurePath = Join-Path $AppDir "Configure-QN990FController.ps1"
$RebindHdmiPath = Join-Path $AppDir "Rebind-HDMI.ps1"
$IPRemotePath = Join-Path $AppDir "IP-Remote.cmd"
$ReauthorizePath = Join-Path $AppDir "Reauthorize-SmartThings.ps1"
$LogPath = Join-Path $AppDir "controller.log"
$VolumeStatusPath = Join-Path $AppDir "volume-status.json"
$VolumeRequestPath = Join-Path $AppDir "volume-request.json"

$TrayMutex = New-Object System.Threading.Mutex(
    $false,
    "Local\SamsungTVPictureControllerStatusTray"
)
$HasTrayMutex = $false
try {
    try {
        $HasTrayMutex = $TrayMutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $HasTrayMutex = $true
    }
    if (-not $HasTrayMutex) { exit 0 }

    $PID | Set-Content -LiteralPath $TrayPidPath -Encoding ASCII

    $Notify = New-Object System.Windows.Forms.NotifyIcon
    $Notify.Text = "Samsung TV Picture Controller"
    $ReadyIcon = [TVStatusIcon]::Create("", [System.Drawing.Color]::Transparent)
    $AttentionIcon = [TVStatusIcon]::Create("!", [System.Drawing.Color]::Gold)
    $StoppedIcon = [TVStatusIcon]::Create("x", [System.Drawing.Color]::Tomato)
    $Notify.Icon = $ReadyIcon
    $Notify.Visible = $true

    $XamlPath = Join-Path $PSScriptRoot "StatusFlyout.xaml"
    $XamlReader = [System.Xml.XmlReader]::Create($XamlPath)
    try { $Flyout = [System.Windows.Markup.XamlReader]::Load($XamlReader) }
    finally { $XamlReader.Dispose() }
    [System.Windows.Forms.Integration.ElementHost]::EnableModelessKeyboardInterop($Flyout)
    $ControllerItem = $Flyout.FindName("ControllerItem")
    $VolumeItem = $Flyout.FindName("VolumeItem")
    $TVVolumeLabel = $Flyout.FindName("TVVolumeLabel")
    $VolumeSlider = $Flyout.FindName("VolumeSlider")
    $VolumeNotice = $Flyout.FindName("VolumeNotice")
    $ConfigureItem = $Flyout.FindName("ConfigureItem")
    $RebindHdmiItem = $Flyout.FindName("RebindHdmiItem")
    $IPRemoteItem = $Flyout.FindName("IPRemoteItem")
    if (-not (Test-Path -LiteralPath $IPRemotePath -PathType Leaf)) {
        $IPRemoteItem.Visibility = "Collapsed"
    }
    $ReauthorizeItem = $Flyout.FindName("ReauthorizeItem")
    $RestartItem = $Flyout.FindName("RestartItem")
    $LogItem = $Flyout.FindName("LogItem")
    $ExitItem = $Flyout.FindName("ExitItem")
    $StatusPanel = $Flyout.FindName("StatusPanel")
    $ActionsPanel = $Flyout.FindName("ActionsPanel")
    $FlyoutScroll = $Flyout.FindName("FlyoutScroll")
    $WindowHelper = New-Object System.Windows.Interop.WindowInteropHelper($Flyout)
    $WindowHandle = $WindowHelper.EnsureHandle()
    $script:Exiting = $false
    $script:FlyoutTargetVisible = $false
    $script:FlyoutAlpha = 255
    $FadeTimer = [System.Windows.Forms.Timer]::new()
    $FadeTimer.Interval = 15
    $FadeClock = [System.Diagnostics.Stopwatch]::new()

    function Set-FlyoutOpacity([byte]$Alpha) {
        return [TVFlyoutNative]::SetOpacity($WindowHandle, $Alpha)
    }

    function Restore-FlyoutOpacity {
        [TVFlyoutNative]::ResetOpacity($WindowHandle)
    }

    function Complete-FlyoutFade {
        $FadeTimer.Stop()
        if (-not $script:FlyoutTargetVisible) { $Flyout.Hide() }
        Restore-FlyoutOpacity
        $script:FlyoutAlpha = 255
    }

    function Start-FlyoutFade([bool]$Visible, [bool]$Animate) {
        $FadeTimer.Stop()
        $script:FlyoutTargetVisible = $Visible
        $TargetAlpha = if ($Visible) { 255 } else { 0 }
        if (-not $Animate -or $script:FlyoutAlpha -eq $TargetAlpha -or
            -not (Set-FlyoutOpacity $script:FlyoutAlpha)) {
            Complete-FlyoutFade
            return
        }
        $script:FadeFrom = $script:FlyoutAlpha
        $script:FadeTo = $TargetAlpha
        $script:FadeDuration = if ($Visible) { 180 } else { 120 }
        $FadeClock.Restart()
        $FadeTimer.Start()
    }

    function Test-FlyoutAnimation {
        return [System.Windows.SystemParameters]::ClientAreaAnimation -and
            -not [System.Windows.SystemParameters]::HighContrast
    }

    # One timer owns the current transition. Reopening cancels/reverses a close;
    # no delayed completion callback can hide a newly opened flyout.
    $FadeTimer.Add_Tick({
        if ($script:Exiting) { $FadeTimer.Stop(); return }
        $Elapsed = $FadeClock.Elapsed.TotalMilliseconds
        $script:FlyoutAlpha = [TVFlyoutNative]::OpacityAt(
            $script:FadeFrom, $script:FadeTo, $Elapsed, $script:FadeDuration
        )
        if (-not (Set-FlyoutOpacity $script:FlyoutAlpha) -or
            $Elapsed -ge $script:FadeDuration) {
            Complete-FlyoutFade
        }
    })

    function Set-FlyoutBounds {
        [TVFlyoutNative]::RefreshWorkArea()
        $Area = [TVFlyoutNative]::WorkArea
        if ($Area.Right -le $Area.Left -or $Area.Bottom -le $Area.Top) { return }
        $Inner = [TVFlyoutNative]::InsetArea($Area)
        $Source = [System.Windows.Interop.HwndSource]::FromHwnd($WindowHandle)
        $Transform = $Source.CompositionTarget.TransformFromDevice
        $Flyout.MaxWidth = [Math]::Max(1, ($Inner.Right - $Inner.Left) * $Transform.M11)
        $Flyout.MaxHeight = [Math]::Max(1, ($Inner.Bottom - $Inner.Top) * $Transform.M22)
        $Flyout.Width = [Math]::Min(360, $Flyout.MaxWidth)
        $Flyout.SizeToContent = "Height"
    }

    function Set-FlyoutTheme {
        $ThemePath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        $Personalize = Get-ItemProperty -LiteralPath $ThemePath -ErrorAction SilentlyContinue
        $Dark = $null -ne $Personalize -and $Personalize.AppsUseLightTheme -eq 0
        if ([System.Windows.SystemParameters]::HighContrast) {
            $Colors = @{
                SurfaceBrush = [System.Windows.SystemColors]::WindowColor
                TextBrush = [System.Windows.SystemColors]::WindowTextColor
                SecondaryBrush = [System.Windows.SystemColors]::WindowTextColor
                BorderBrush = [System.Windows.SystemColors]::WindowTextColor
                TrackBrush = [System.Windows.SystemColors]::GrayTextColor
                AccentBrush = [System.Windows.SystemColors]::HighlightColor
                HoverBrush = [System.Windows.SystemColors]::ControlColor
                PressedBrush = [System.Windows.SystemColors]::ControlDarkColor
                ThumbBrush = [System.Windows.SystemColors]::WindowColor
            }
        } elseif ($Dark) {
            $Colors = @{
                SurfaceBrush = "#292929"; TextBrush = "#FAFAFA"; SecondaryBrush = "#C7C7C7"
                BorderBrush = "#4A4A4A"; TrackBrush = "#999999"; AccentBrush = "#4CC2FF"
                HoverBrush = "#10FFFFFF"; PressedBrush = "#20FFFFFF"; ThumbBrush = "#454545"
            }
        } else {
            $Colors = @{
                SurfaceBrush = "#F3F3F3"; TextBrush = "#1B1B1B"; SecondaryBrush = "#606060"
                BorderBrush = "#D5D5D5"; TrackBrush = "#8A8A8A"; AccentBrush = "#0067C0"
                HoverBrush = "#10000000"; PressedBrush = "#18000000"; ThumbBrush = "#FFFFFF"
            }
        }
        foreach ($Name in $Colors.Keys) {
            $Color = [System.Windows.Media.ColorConverter]::ConvertFromString([string]$Colors[$Name])
            $Flyout.Resources[$Name] = [System.Windows.Media.SolidColorBrush]::new($Color)
        }
        [TVFlyoutNative]::Style($WindowHandle, $Dark)
    }

    function Request-VolumeRead {
        if (-not $script:VolumeSession) { return }
        try {
            $ReadPath = Join-Path $AppDir "volume-read.request"
            [IO.File]::WriteAllText("$ReadPath.tmp", $script:VolumeSession)
            if ([IO.File]::Exists($ReadPath)) {
                [IO.File]::Replace("$ReadPath.tmp", $ReadPath, [NullString]::Value)
            } else {
                [IO.File]::Move("$ReadPath.tmp", $ReadPath)
            }
        } catch { } # The regularly scheduled read still works.
    }

    function Show-Flyout([bool]$FullMenu) {
        $FadeTimer.Stop()
        $script:FlyoutTargetVisible = $true
        $Animate = Test-FlyoutAnimation
        if (-not $Flyout.IsVisible) { $script:FlyoutAlpha = if ($Animate) { 0 } else { 255 } }
        if ($Animate -and -not (Set-FlyoutOpacity $script:FlyoutAlpha)) {
            $Animate = $false
        }
        [TVFlyoutNative]::CaptureAnchor()
        Update-TrayStatus
        Request-VolumeRead
        Set-FlyoutTheme
        $PanelVisibility = if ($FullMenu) { "Visible" } else { "Collapsed" }
        $StatusPanel.Visibility = $PanelVisibility
        $ActionsPanel.Visibility = $PanelVisibility
        $Flyout.IsHitTestVisible = $true
        $Flyout.IsEnabled = $true
        $FlyoutScroll.ScrollToTop()
        Set-FlyoutBounds
        $Flyout.Show()
        $Flyout.UpdateLayout()
        [TVFlyoutNative]::Position($WindowHandle)
        # Moving to another monitor may change the WPF pixel-to-DIP transform.
        Set-FlyoutBounds
        $Flyout.UpdateLayout()
        [TVFlyoutNative]::Position($WindowHandle)
        [void][TVFlyoutNative]::SetForegroundWindow($WindowHandle)
        [void]$Flyout.Activate()
        if ($VolumeSlider.IsEnabled) { [void]$VolumeSlider.Focus() }
        elseif ($FullMenu) { [void]$ConfigureItem.Focus() }
        Start-FlyoutFade $true $Animate
    }

    function Hide-Flyout([bool]$Immediate = $false) {
        $script:VolumeEditing = $false
        Complete-VolumeDrag
        if (-not $Flyout.IsVisible) { return }
        if (-not $script:FlyoutTargetVisible -and -not $Immediate) { return }
        $Flyout.IsHitTestVisible = $false
        $Flyout.IsEnabled = $false
        Start-FlyoutFade $false (-not $Immediate -and (Test-FlyoutAnimation))
    }

    $Flyout.Add_Deactivated({
        if ($script:FlyoutTargetVisible -and -not $script:Exiting) { Hide-Flyout }
    })
    $Flyout.Add_PreviewKeyDown({
        param($Source, $EventArgs)
        if ($EventArgs.Key -eq [System.Windows.Input.Key]::Escape) {
            $EventArgs.Handled = $true
            Hide-Flyout
        }
    })
    $Flyout.Add_Closing({
        param($Source, $EventArgs)
        if (-not $script:Exiting) {
            $EventArgs.Cancel = $true
            Hide-Flyout $true
        }
    })
    $Flyout.Add_SizeChanged({
        if ($Flyout.IsVisible) { [TVFlyoutNative]::Position($WindowHandle) }
    })
    $Flyout.Add_DpiChanged({
        # Let WPF finish updating its DPI transform before measuring again.
        [void]$Flyout.Dispatcher.BeginInvoke([Action]{
            if ($script:Exiting -or -not $Flyout.IsVisible) { return }
            Set-FlyoutBounds
            $Flyout.UpdateLayout()
            [TVFlyoutNative]::Position($WindowHandle)
        }, [System.Windows.Threading.DispatcherPriority]::Loaded)
    })

    function Show-TrayError([string]$Message) {
        $Notify.ShowBalloonTip(
            6000,
            "Samsung TV Picture Controller",
            $Message,
            [System.Windows.Forms.ToolTipIcon]::Error
        )
    }

    $script:VolumeSession = ""
    $script:PendingVolumeId = ""
    $script:PendingVolumeTime = [DateTime]::MinValue
    $script:VolumeDragging = $false
    $script:TrackDragging = $false
    $script:VolumeEditing = $false
    $script:VolumeSyncing = $false
    $script:VolumeDirty = $false
    function Submit-Volume {
        if (-not $VolumeSlider.IsEnabled -or -not $script:VolumeSession -or
            -not $script:VolumeDirty) { return }
        $RequestId = [Guid]::NewGuid().ToString("N")
        $Payload = @{
            session = $script:VolumeSession
            id = $RequestId
            value = [int]$VolumeSlider.Value
            created_at = ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0)
        } | ConvertTo-Json -Compress
        $TemporaryPath = "$VolumeRequestPath.tmp"
        try {
            [IO.File]::WriteAllText($TemporaryPath, $Payload)
            if ([IO.File]::Exists($VolumeRequestPath)) {
                [IO.File]::Replace($TemporaryPath, $VolumeRequestPath, [NullString]::Value)
            } else {
                [IO.File]::Move($TemporaryPath, $VolumeRequestPath)
            }
            $script:PendingVolumeId = $RequestId
            $script:PendingVolumeTime = [DateTime]::UtcNow
            $script:VolumeDirty = $false
            $VolumeNotice.Text = "Setting TV volume to $([int]$VolumeSlider.Value)..."
        } catch { Show-TrayError $_.Exception.Message }
    }
    function Complete-VolumeDrag {
        $script:VolumeDragging = $false
        $script:TrackDragging = $false
        if ($VolumeSlider.IsMouseCaptured) { $VolumeSlider.ReleaseMouseCapture() }
        Submit-Volume
    }

    function Set-VolumeFromPointer($EventArgs) {
        if ($null -eq $VolumeSlider.Template) { return }
        $Track = $VolumeSlider.Template.FindName("PART_Track", $VolumeSlider)
        if ($null -eq $Track) { return }
        $Value = $Track.ValueFromPoint($EventArgs.GetPosition($Track))
        if (-not [double]::IsNaN($Value) -and -not [double]::IsInfinity($Value)) {
            $VolumeSlider.Value = [Math]::Max(0, [Math]::Min(100, [Math]::Round($Value)))
        }
    }

    # Observe the tunneling event before Slider's move-to-point class handler.
    # Thumb drags keep WPF's own capture; track drags need their own capture so
    # releasing outside the flyout still submits exactly one final target.
    $Flyout.Add_PreviewMouseDown({
        param($Source, $EventArgs)
        if ($EventArgs.ChangedButton -eq [System.Windows.Input.MouseButton]::Left -and
            $VolumeSlider.IsEnabled -and $VolumeSlider.IsMouseOver) {
            if ($null -eq $VolumeSlider.Template) { return }
            $Track = $VolumeSlider.Template.FindName("PART_Track", $VolumeSlider)
            if ($null -eq $Track) { return }
            $script:VolumeDragging = $true
            if (-not $Track.Thumb.IsMouseOver) {
                $script:TrackDragging = $VolumeSlider.CaptureMouse()
                # If capture was refused, let ValueChanged apply the track click
                # immediately instead of leaving the UI in a stuck drag state.
                $script:VolumeDragging = $script:TrackDragging
            }
        }
    })
    $VolumeSlider.Add_PreviewMouseMove({
        param($Source, $EventArgs)
        if (-not $script:TrackDragging) { return }
        if ($EventArgs.LeftButton -eq [System.Windows.Input.MouseButtonState]::Released) {
            Complete-VolumeDrag
        } else {
            Set-VolumeFromPointer $EventArgs
        }
    })
    $Flyout.Add_PreviewMouseUp({
        param($Source, $EventArgs)
        if ($EventArgs.ChangedButton -eq [System.Windows.Input.MouseButton]::Left) {
            if ($script:TrackDragging) { Set-VolumeFromPointer $EventArgs }
            Complete-VolumeDrag
        }
    })
    $VolumeSlider.AddHandler(
        [System.Windows.Controls.Primitives.Thumb]::DragCompletedEvent,
        [System.Windows.Controls.Primitives.DragCompletedEventHandler]{
            Complete-VolumeDrag
        }, $true
    )
    $VolumeSlider.Add_LostMouseCapture({
        if ($script:VolumeDragging -and -not $VolumeSlider.IsMouseCaptureWithin) {
            Complete-VolumeDrag
        }
    })
    $VolumeSlider.Add_PreviewKeyDown({
        param($Source, $EventArgs)
        if ($EventArgs.Key.ToString() -in @("Left", "Right", "Up", "Down", "Home", "End", "PageUp", "PageDown")) {
            $script:VolumeEditing = $true
        }
    })
    $VolumeSlider.Add_PreviewKeyUp({
        $script:VolumeEditing = $false
        Submit-Volume
    })
    $VolumeSlider.Add_LostKeyboardFocus({
        $script:VolumeEditing = $false
        Submit-Volume
    })
    $VolumeSlider.Add_ValueChanged({
        if ($script:VolumeSyncing) { return }
        $script:VolumeDirty = $true
        $TVVolumeLabel.Text = [string][int]$VolumeSlider.Value
        if (-not $script:VolumeDragging -and -not $script:VolumeEditing) {
            Submit-Volume
        }
    })

    function Update-VolumeStatus([bool]$ControllerRunning, [int]$ControllerPid) {
        if ($script:VolumeDragging -or $script:VolumeEditing) { return }
        try {
            $Info = Get-Content -LiteralPath $VolumeStatusPath -Raw | ConvertFrom-Json
        } catch {
            $VolumeSlider.IsEnabled = $false
            $TVVolumeLabel.Text = [string][char]0x2014
            $VolumeNotice.Text = "Start or update the controller to use the slider."
            return
        }
        $Available = $ControllerRunning -and [bool]$Info.available -and
            ([int]$Info.pid -eq $ControllerPid)
        $VolumeSlider.IsEnabled = $Available
        if ([string]$Info.session -ne $script:VolumeSession) {
            $script:VolumeSession = [string]$Info.session
            $script:PendingVolumeId = ""
        }
        if ($script:PendingVolumeId) {
            if ([string]$Info.request_id -eq $script:PendingVolumeId) {
                $script:PendingVolumeId = ""
            } elseif ($Available -and
                ([DateTime]::UtcNow - $script:PendingVolumeTime).TotalSeconds -lt 60) {
                return
            } else {
                $script:PendingVolumeId = ""
                $VolumeNotice.Text = "No response; restart the controller and try again."
                return
            }
        }
        $Level = $Info.value
        $Prefix = ""
        if ($Available -and $null -eq $Level -and $Info.PSObject.Properties["display_estimate"]) {
            $Level = $Info.display_estimate
            $Prefix = [string][char]0x2248
        }
        if ($null -ne $Level) {
            $script:VolumeSyncing = $true
            try { $VolumeSlider.Value = [Math]::Min(100, [Math]::Max(0, [int]$Level)) }
            finally { $script:VolumeSyncing = $false }
            $TVVolumeLabel.Text = $Prefix + [string][int]$VolumeSlider.Value
        } else {
            $TVVolumeLabel.Text = [string][char]0x2014
        }
        $VolumeNotice.Text = [string]$Info.message
        if (-not $Available -and -not $VolumeNotice.Text) {
            $VolumeNotice.Text = "Controller is stopped."
        }
    }

    function Start-ControllerHelper([string]$ScriptPath, [switch]$Graphical, [string[]]$ScriptArguments = @()) {
        if (-not (Test-Path -LiteralPath $ScriptPath)) {
            throw "The installed helper is missing: $ScriptPath"
        }
        $Arguments = @("-NoProfile", "-ExecutionPolicy", "Bypass")
        if ($Graphical) { $Arguments += @("-STA", "-WindowStyle", "Hidden") }
        $Arguments += @("-File", "`"$ScriptPath`"")
        $Arguments += $ScriptArguments
        Start-Process powershell.exe -ArgumentList $Arguments -WorkingDirectory $AppDir
    }

    function Stop-Controller {
        if (-not (Test-Path -LiteralPath $ControllerPidPath)) { return }
        $ControllerPid = [int](Get-Content -LiteralPath $ControllerPidPath -ErrorAction Stop)
        $ControllerProcess = Get-CimInstance Win32_Process `
            -Filter "ProcessId = $ControllerPid" -ErrorAction SilentlyContinue
        if (-not $ControllerProcess) { return }
        if (-not $ControllerProcess.CommandLine -or
            ([string]$ControllerProcess.CommandLine).IndexOf(
                $ControllerPath,
                [StringComparison]::OrdinalIgnoreCase
            ) -lt 0) {
            throw "The saved controller PID belongs to another process; it was not stopped."
        }
        Stop-Process -Id $ControllerPid -Force -ErrorAction Stop
        for ($Attempt = 0; $Attempt -lt 50; $Attempt++) {
            if (-not (Get-Process -Id $ControllerPid -ErrorAction SilentlyContinue)) {
                return
            }
            Start-Sleep -Milliseconds 100
        }
        throw "The controller did not stop within five seconds."
    }

    $ConfigureItem.Add_Click({
        Hide-Flyout $true
        try { Start-ControllerHelper $ConfigurePath -Graphical }
        catch { Show-TrayError $_.Exception.Message }
    })
    $RebindHdmiItem.Add_Click({
        Hide-Flyout $true
        try { Start-ControllerHelper $RebindHdmiPath -Graphical -ScriptArguments @("-Graphical") }
        catch { Show-TrayError $_.Exception.Message }
    })
    $IPRemoteItem.Add_Click({
        Hide-Flyout $true
        try { Start-Process -FilePath $IPRemotePath -WorkingDirectory $AppDir }
        catch { Show-TrayError $_.Exception.Message }
    })
    $ReauthorizeItem.Add_Click({
        Hide-Flyout $true
        try { Start-ControllerHelper $ReauthorizePath }
        catch { Show-TrayError $_.Exception.Message }
    })
    $LogItem.Add_Click({
        Hide-Flyout $true
        try {
            if (-not (Test-Path -LiteralPath $LogPath)) {
                throw "The controller log does not exist yet."
            }
            Start-Process notepad.exe -ArgumentList @("`"$LogPath`"")
        } catch { Show-TrayError $_.Exception.Message }
    })
    $RestartItem.Add_Click({
        Hide-Flyout $true
        try {
            Stop-Controller
            if (-not (Test-Path -LiteralPath $PythonWPath)) {
                throw "The installed Python runtime is missing. Rerun INSTALL-ME.cmd."
            }
            Start-Process -FilePath $PythonWPath `
                -ArgumentList "`"$ControllerPath`"" `
                -WorkingDirectory $AppDir -WindowStyle Hidden
        } catch { Show-TrayError $_.Exception.Message }
    })
    $ExitItem.Add_Click({
        try {
            Stop-Controller
            $script:Exiting = $true
            [System.Windows.Forms.Application]::ExitThread()
        } catch { Show-TrayError $_.Exception.Message }
    })
    $Notify.Add_MouseClick({
        param($Source, $EventArgs)
        try {
            if ($EventArgs.Button -eq [System.Windows.Forms.MouseButtons]::Left) {
                Show-Flyout $false
            } elseif ($EventArgs.Button -eq [System.Windows.Forms.MouseButtons]::Right) {
                Show-Flyout $true
            }
        } catch {
            $Message = $_.Exception.Message
            $script:FlyoutTargetVisible = $false
            Complete-FlyoutFade
            Show-TrayError $Message
        }
    })

    $script:LastState = $null
    function Update-TrayStatus {
        $State = "stopped"
        $Running = $false
        $StatusPid = 0
        $Status = $null
        if (Test-Path -LiteralPath $StatusPath) {
            try {
                $Status = Get-Content -LiteralPath $StatusPath -Raw | ConvertFrom-Json
                $Running = [bool]$Status.running
                $State = if ($Status.state) { [string]$Status.state } else { "unknown" }
                if ($Running) {
                    $StatusPid = [int]$Status.pid
                    $Running = $null -ne (
                        Get-Process -Id $StatusPid -ErrorAction SilentlyContinue
                    )
                }
                if (-not $Running -and $State -ne "error") { $State = "stopped" }
            } catch {
                if ($null -ne $script:LastState) { return }
                $State = "unknown"
            }
        }

        $VolumeEnabled = $false
        $ControlMethod = "unknown"
        if (Test-Path -LiteralPath $ConfigPath) {
            try {
                $Config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
                $VolumeEnabled = [bool]$Config.enable_volume_control
                $ControlMethod = if ($Config.control_method) {
                    [string]$Config.control_method
                } else { "lan" }
            } catch {}
        }

        $DisplayState = $State
        $TooltipState = $State
        if ($State -eq "hdmi_disconnected") {
            $DisplayState = "TV HDMI disconnected"
            $TooltipState = "TV HDMI disconnected"
        } elseif ($State -eq "picture_off") {
            $DisplayState = "Picture Off request sent; screen unverified"
            $TooltipState = "Picture Off unverified"
        } elseif ($State -eq "error" -and $Status.last_action -eq "blank_failed") {
            if ([bool]$Status.off_retry_pending) {
                $DisplayState = "Picture Off failed; retry pending"
                $TooltipState = "Picture Off failed (retry pending)"
            } elseif ($Status.picture_confirmation -eq "rejected") {
                $DisplayState = "Picture Off failed"
                $TooltipState = "Picture Off failed"
            } else {
                $DisplayState = "Picture Off outcome unknown"
                $TooltipState = "Picture Off outcome unknown"
            }
        }

        $ControllerItem.Text = "Controller: $DisplayState ($ControlMethod)"
        $VolumeItem.Text = if ($VolumeEnabled) {
            "Keyboard volume: enabled"
        } else {
            "Keyboard volume: disabled"
        }
        $ReauthorizeItem.Visibility = if ($ControlMethod -eq "smartthings") { "Visible" } else { "Collapsed" }
        Update-VolumeStatus $Running $StatusPid

        $NeedsAttention = $State -in @("authorization_required", "error", "stopped", "hdmi_disconnected")
        $Notify.Icon = if ($State -eq "stopped" -or -not $Running) {
            $StoppedIcon
        } elseif ($NeedsAttention) {
            $AttentionIcon
        } else {
            $ReadyIcon
        }
        $Tooltip = "Samsung TV Controller: $TooltipState"
        if ($Tooltip.Length -gt 63) { $Tooltip = $Tooltip.Substring(0, 63) }
        $Notify.Text = $Tooltip

        if ($null -ne $script:LastState -and $script:LastState -ne $State -and
            $NeedsAttention) {
            $Detail = if ($State -eq "authorization_required") {
                "SmartThings authorization needs renewal."
            } elseif ($State -eq "hdmi_disconnected") {
                "TV HDMI disconnected. Connect or bind the TV HDMI display."
            } elseif ($State -eq "stopped") {
                "The background controller is stopped."
            } elseif ($State -eq "error" -and $Status.last_action -eq "blank_failed") {
                if ([bool]$Status.off_retry_pending) {
                    "Picture Off failed. A retry is pending."
                } elseif ($Status.picture_confirmation -eq "rejected") {
                    "Picture Off failed. The TV rejected the command."
                } else {
                    "Picture Off outcome is unknown. Open the controller log for details."
                }
            } else {
                "The background controller reported an error. Open the log for details."
            }
            Show-TrayError $Detail
        }
        $script:LastState = $State
    }

    $Timer = New-Object System.Windows.Forms.Timer
    $Timer.Interval = 1000
    $Timer.Add_Tick({ Update-TrayStatus })
    Update-TrayStatus
    $Timer.Start()
    [System.Windows.Forms.Application]::Run()
} finally {
    $script:Exiting = $true
    if ($FadeTimer) { $FadeTimer.Stop(); $FadeTimer.Dispose() }
    if ($WindowHandle) { [TVFlyoutNative]::ResetOpacity($WindowHandle) }
    if ($Timer) { $Timer.Stop(); $Timer.Dispose() }
    if ($Notify) { $Notify.Visible = $false; $Notify.Dispose() }
    if ($Flyout) { $Flyout.Close() }
    if ($ReadyIcon) { $ReadyIcon.Dispose() }
    if ($AttentionIcon) { $AttentionIcon.Dispose() }
    if ($StoppedIcon) { $StoppedIcon.Dispose() }
    try {
        if ((Test-Path -LiteralPath $TrayPidPath) -and
            ([int](Get-Content -LiteralPath $TrayPidPath)) -eq $PID) {
            Remove-Item -LiteralPath $TrayPidPath -Force -ErrorAction SilentlyContinue
        }
    } catch {}
    if ($HasTrayMutex) { $TrayMutex.ReleaseMutex() }
    $TrayMutex.Dispose()
}
