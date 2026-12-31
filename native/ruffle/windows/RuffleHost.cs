using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

// A child HWND that renders the game-owned Ruffle page and sends FSCommand over stdout.
internal sealed class RuffleHost : Form
{
    private const string Player = "https://rpkrkr-ruffle.invalid/native.html";
    private readonly IntPtr owner;
    private readonly WebView2 browser;
    private readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
    private bool attached;

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [DllImport("user32.dll")]
    private static extern bool GetClientRect(IntPtr window, out Rect rect);

    [DllImport("user32.dll")]
    private static extern bool SetProcessDpiAwarenessContext(IntPtr value);

    [DllImport("user32.dll")]
    private static extern IntPtr SetParent(IntPtr child, IntPtr parent);

    [DllImport("user32.dll")]
    private static extern int SetWindowLongW(IntPtr hwnd, int index, int value);

    private RuffleHost(IntPtr owner)
    {
        this.owner = owner;
        FormBorderStyle = FormBorderStyle.None;
        ShowInTaskbar = false;
        ClientSize = new Size(1, 1);
        browser = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Color.Transparent };
        Controls.Add(browser);
    }

    private async void Initialize(string assets, string profile)
    {
        try
        {
            var environment = await CoreWebView2Environment.CreateAsync(null, profile,
                new CoreWebView2EnvironmentOptions("--autoplay-policy=no-user-gesture-required"));
            await browser.EnsureCoreWebView2Async(environment);
            var core = browser.CoreWebView2;
            core.SetVirtualHostNameToFolderMapping("rpkrkr-ruffle.invalid", assets, CoreWebView2HostResourceAccessKind.DenyCors);
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.AreDevToolsEnabled = false;
            core.NewWindowRequested += (sender, e) => e.Handled = true;
            core.NavigationStarting += (sender, e) => e.Cancel = e.Uri != Player;
            core.NavigationCompleted += (sender, e) =>
            {
                Console.WriteLine(e.IsSuccess ? "[\"ready\"]" : "[\"error\",\"Cannot load the Ruffle page\"]");
                if (!e.IsSuccess) Application.ExitThread();
            };
            core.WebMessageReceived += (sender, e) =>
            {
                if (e.Source == Player) Console.WriteLine(e.WebMessageAsJson);
            };
            core.Navigate(Player);
        }
        catch (Exception error)
        {
            Console.WriteLine(json.Serialize(new[] { "error", error.Message }));
            Application.ExitThread();
        }
    }

    private void ReadCommands()
    {
        string message;
        while ((message = Console.ReadLine()) != null)
        {
            string line = message;
            if (IsDisposed) return;
            BeginInvoke(new Action(() => Receive(line)));
        }
        if (!IsDisposed) BeginInvoke(new Action(Application.ExitThread));
    }

    private void Receive(string line)
    {
        var message = json.Deserialize<object[]>(line);
        switch ((string)message[0])
        {
            case "open":
                browser.ExecuteScriptAsync("window.rpkrkrNative.open(..." + (string)message[1] + ")");
                break;
            case "play":
                browser.ExecuteScriptAsync((bool)message[1] ? "window.rpkrkrNative.play(true)" : "window.rpkrkrNative.play(false)");
                break;
            case "bounds":
                SetOverlayBounds(message);
                break;
            case "close":
                Application.ExitThread();
                break;
        }
    }

    private void SetOverlayBounds(object[] geometry)
    {
        if (!attached)
        {
            // The Ren'Py thread has returned from open() before it sends geometry.
            // A cross-process SetParent can synchronously notify the owner.
            SetWindowLongW(Handle, -16, 0x46000000);
            SetParent(Handle, owner);
            attached = true;
        }
        Rect client;
        if (!GetClientRect(owner, out client))
        {
            Application.ExitThread();
            return;
        }
        var w = Convert.ToInt32(geometry[3]);
        var h = Convert.ToInt32(geometry[4]);
        var viewportW = Math.Max(1, Convert.ToInt32(geometry[5]));
        var viewportH = Math.Max(1, Convert.ToInt32(geometry[6]));
        var scale = Math.Min((double)client.Right / viewportW, (double)client.Bottom / viewportH);
        SetBounds((int)Math.Round((client.Right - viewportW * scale) / 2 + Convert.ToInt32(geometry[1]) * scale),
                  (int)Math.Round((client.Bottom - viewportH * scale) / 2 + Convert.ToInt32(geometry[2]) * scale),
                  Math.Max(1, (int)Math.Round(w * scale)), Math.Max(1, (int)Math.Round(h * scale)));
        Visible = (bool)geometry[7] && w > 0 && h > 0 && scale > 0;
    }

    [STAThread]
    private static void Main(string[] args)
    {
        try { SetProcessDpiAwarenessContext(new IntPtr(-4)); }
        catch (EntryPointNotFoundException) { }
        Console.InputEncoding = System.Text.Encoding.UTF8;
        Console.OutputEncoding = new System.Text.UTF8Encoding(false);
        Application.EnableVisualStyles();
        using (var host = new RuffleHost(new IntPtr(long.Parse(args[0]))))
        {
            IntPtr handle = host.Handle;
            var thread = new Thread(host.ReadCommands) { IsBackground = true };
            thread.Start();
            // Wait until the Windows UI message loop can marshal the async WebView2 callbacks.
            host.BeginInvoke(new Action(() => host.Initialize(args[1], args[2])));
            Application.Run();
        }
    }
}
