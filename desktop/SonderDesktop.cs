using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32.SafeHandles;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: AssemblyTitle("Sonder")]
[assembly: AssemblyProduct("Sonder Audio Studio")]
[assembly: AssemblyDescription("Download and separate tracks in the Sonder desktop studio.")]
[assembly: AssemblyCompany("Rudra Balpande")]
[assembly: AssemblyCopyright("Copyright (c) 2026 Rudra Balpande")]

internal static class Desktop
{
    private const string ResourcePrefix = "Sonder.Desktop.";

    [STAThread]
    private static int Main()
    {
        AppDomain.CurrentDomain.AssemblyResolve += ResolveWebViewAssembly;
        try
        {
            string workspace = FindWorkspace();
            using (var instance = new Mutex(false, @"Local\Sonder-" + WorkspaceKey(workspace)))
            {
                bool acquired;
                try { acquired = instance.WaitOne(0); }
                catch (AbandonedMutexException) { acquired = true; }
                if (!acquired)
                {
                    MessageBox.Show("Sonder is already open.", "Sonder");
                    return 0;
                }
                try { RunWindow(workspace); }
                finally { instance.ReleaseMutex(); }
            }
            return 0;
        }
        catch (Exception exception)
        {
            MessageBox.Show(exception.Message, "Sonder could not start", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunWindow(string workspace)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        using (var window = new StudioWindow(workspace))
            Application.Run(window);
    }

    private static Assembly ResolveWebViewAssembly(object sender, ResolveEventArgs args)
    {
        string name = new AssemblyName(args.Name).Name;
        if (name != "Microsoft.Web.WebView2.Core" && name != "Microsoft.Web.WebView2.WinForms")
            return null;
        return Assembly.Load(ReadResource(name + ".dll"));
    }

    internal static byte[] ReadResource(string name)
    {
        using (Stream resource = Assembly.GetExecutingAssembly().GetManifestResourceStream(ResourcePrefix + name))
        using (var bytes = new MemoryStream())
        {
            if (resource == null) throw new InvalidOperationException("Missing desktop component " + name + ".");
            resource.CopyTo(bytes);
            return bytes.ToArray();
        }
    }

    private static bool HasWorkspace(string path)
    {
        return File.Exists(Path.Combine(path, "app.py")) &&
               File.Exists(Path.Combine(path, "desktop", "backend.py"));
    }

    private static string FindWorkspace()
    {
        for (var folder = new DirectoryInfo(AppDomain.CurrentDomain.BaseDirectory); folder != null; folder = folder.Parent)
            if (HasWorkspace(folder.FullName)) return folder.FullName;
        var embedded = Encoding.UTF8.GetString(ReadResource("workspace.txt")).Trim().TrimStart('\uFEFF');
        if (!String.IsNullOrWhiteSpace(embedded) && HasWorkspace(embedded)) return embedded;
        throw new DirectoryNotFoundException("Sonder's workspace was moved or is missing. Keep Sonder.exe with the Sonder workspace.");
    }

    private static string WorkspaceKey(string path)
    {
        using (var digest = SHA256.Create())
            return BitConverter.ToString(digest.ComputeHash(Encoding.UTF8.GetBytes(path.ToUpperInvariant())));
    }
}

internal sealed class StudioWindow : Form
{
    private const string ReadyPrefix = "SONDER_PORT=";
    private readonly string workspace;
    private readonly string dataDirectory;
    private readonly string logPath;
    private readonly object logLock = new object();
    private readonly Label status;
    private readonly TaskCompletionSource<int> readyPort = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
    private Process backend;
    private ChildProcessGroup processGroup;
    private WebView2 webView;
    private NotifyIcon updateNotice;
    private string notifiedVersion;
    private bool providerBusy;
    private bool updateBusy;
    private Uri serviceUrl;
    private bool closing;

    internal StudioWindow(string workspace)
    {
        this.workspace = workspace;
        dataDirectory = Path.Combine(workspace, "data");
        logPath = Path.Combine(dataDirectory, "desktop.log");
        Text = "Sonder";
        ClientSize = new Size(1160, 790);
        MinimumSize = new Size(440, 500);
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(21, 25, 22);
        ForeColor = Color.FromArgb(224, 231, 218);
        Icon = System.Drawing.Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        status = new Label
        {
            Dock = DockStyle.Fill,
            TextAlign = ContentAlignment.MiddleCenter,
            Font = new Font("Segoe UI", 12),
            Padding = new Padding(24),
            Text = "Starting Sonder…"
        };
        Controls.Add(status);
        Shown += OpenStudio;
    }

    protected override void OnHandleCreated(EventArgs args)
    {
        base.OnHandleCreated(args);
        int dark = 1;
        try
        {
            if (DwmSetWindowAttribute(Handle, 20, ref dark, sizeof(int)) != 0)
                DwmSetWindowAttribute(Handle, 19, ref dark, sizeof(int));
        }
        catch (DllNotFoundException) { }
        catch (EntryPointNotFoundException) { }
    }

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr window, int attribute, ref int value, int size);

    private async void OpenStudio(object sender, EventArgs args)
    {
        try
        {
            Directory.CreateDirectory(dataDirectory);
            File.WriteAllText(logPath, "Starting Sonder desktop.\r\n");
            string loaderFolder = Path.Combine(dataDirectory, "desktop-runtime");
            Directory.CreateDirectory(loaderFolder);
            File.WriteAllBytes(Path.Combine(loaderFolder, "WebView2Loader.dll"), Desktop.ReadResource("WebView2Loader.dll"));
            CoreWebView2Environment.SetLoaderDllFolderPath(loaderFolder);
            var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(dataDirectory, "desktop-webview"));
            if (closing) return;

            StartBackend();
            if (await Task.WhenAny(readyPort.Task, Task.Delay(TimeSpan.FromSeconds(30))) != readyPort.Task)
                throw new TimeoutException("The local Sonder service did not start within 30 seconds.");
            int port = await readyPort.Task;
            if (closing) return;
            WriteLog("Sonder service is ready on loopback port " + port + ".");

            var url = new Uri("http://127.0.0.1:" + port + "/");
            serviceUrl = url;
            webView = new WebView2
            {
                Dock = DockStyle.Fill,
                DefaultBackgroundColor = BackColor,
                Visible = false
            };
            Controls.Add(webView);
            await webView.EnsureCoreWebView2Async(environment);
            if (closing) return;

            var core = webView.CoreWebView2;
            core.Settings.AreDevToolsEnabled = false;
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.AreBrowserAcceleratorKeysEnabled = false;
            core.NavigationStarting += (s, e) =>
            {
                Uri target;
                e.Cancel = !Uri.TryCreate(e.Uri, UriKind.Absolute, out target) ||
                           target.Scheme != url.Scheme || target.Host != url.Host || target.Port != url.Port;
            };
            core.NewWindowRequested += (s, e) => e.Handled = true;
            core.WebMessageReceived += (s, e) =>
            {
                Uri source;
                if (!Uri.TryCreate(e.Source, UriKind.Absolute, out source) || source.GetLeftPart(UriPartial.Authority) != url.GetLeftPart(UriPartial.Authority))
                    return;
                string command;
                try { command = e.TryGetWebMessageAsString(); }
                catch (ArgumentException) { return; }
                const string prefix = "fetch-spotisaver|";
                const string updatePrefix = "update-available|";
                if (command.StartsWith(prefix, StringComparison.Ordinal))
                    FetchSpotiSaver(command.Substring(prefix.Length));
                else if (command.StartsWith("choose-output|", StringComparison.Ordinal))
                    ChooseOutputFolder(command.Substring("choose-output|".Length));
                else if (command.StartsWith(updatePrefix, StringComparison.Ordinal))
                    ShowUpdateNotice(command.Substring(updatePrefix.Length));
                else if (command == "install-update")
                    InstallStagedUpdate();
                else if (command == "open-release")
                    OpenReleasePage();
                else if (command == "open-tunefab")
                    OpenTuneFabPage();
            };
            core.NavigationCompleted += (s, e) =>
            {
                if (e.IsSuccess)
                {
                    status.Hide();
                    webView.Show();
                    webView.BringToFront();
                    WriteLog("Sonder desktop interface loaded.");
                }
                else if (e.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled)
                {
                    ShowError("The desktop window could not connect to Sonder (" + e.WebErrorStatus + ").");
                }
            };
            core.Navigate(url.AbsoluteUri);
        }
        catch (WebView2RuntimeNotFoundException)
        {
            ShowError("Install the Microsoft Edge WebView2 Runtime, then reopen Sonder.");
        }
        catch (Exception exception)
        {
            WriteLog(exception.ToString());
            ShowError(exception.Message);
        }
    }

    private static bool IsSpotiSaver(string address)
    {
        Uri uri;
        return Uri.TryCreate(address, UriKind.Absolute, out uri) && uri.Scheme == "https" &&
               uri.IsDefaultPort && uri.UserInfo.Length == 0 && uri.Host == "spotisaver.net";
    }

    private void ChooseOutputFolder(string current)
    {
        using (var dialog = new FolderBrowserDialog
        {
            Description = "Choose where Sonder saves your song folders.",
            ShowNewFolderButton = true
        })
        {
            if (Directory.Exists(current)) dialog.SelectedPath = current;
            if (dialog.ShowDialog(this) == DialogResult.OK)
                webView.CoreWebView2.PostWebMessageAsString("output-folder|" + dialog.SelectedPath);
        }
    }

    private const string ProviderPage = "https://spotisaver.net/en1";
    private const long AudioSizeLimit = 128L * 1024 * 1024;
    private const string ReadProviderPage = @"(() => {
        const check = document.querySelector('#playlistTurnstileBlock iframe, iframe[title*=""security challenge"" i]');
        const visible = check && check.getBoundingClientRect().width >= 100 && check.getBoundingClientRect().height >= 40;
        const notice = document.getElementById('notification');
        const error = document.querySelector('#loaderError.is-visible');
        const text = ((error && error.textContent) ||
                      (notice && getComputedStyle(notice).opacity !== '0' && notice.textContent) || '');
        if (visible || /security verification|request verification|captcha|verify you are human/i.test(text)) return 'verification';
        if (error || /not found|unavailable|download error|premium required|failed|too many/i.test(text)) return 'unavailable';
        const rows = document.querySelectorAll('#trackList .track-item');
        if (rows.length > 1) return 'multiple';
        return rows.length === 1 && rows[0].querySelector('.btn-download:not([disabled])') ? 'ready' : 'pending';
    })()";

    private void NotifyStudio(string message)
    {
        if (!closing && webView != null && !webView.IsDisposed && webView.CoreWebView2 != null)
            webView.CoreWebView2.PostWebMessageAsString(message);
    }

    private static async Task<T> WaitForProvider<T>(Task<T> task, int seconds, string message)
    {
        if (await Task.WhenAny(task, Task.Delay(TimeSpan.FromSeconds(seconds))) != task)
            throw new TimeoutException(message);
        return await task;
    }

    private async void FetchSpotiSaver(string spotify)
    {
        if (!System.Text.RegularExpressions.Regex.IsMatch(spotify, @"\Ahttps://open\.spotify\.com/track/[a-zA-Z0-9]{22}\z"))
        {
            NotifyStudio("spotisaver-error|Paste a Spotify track link.");
            return;
        }
        if (updateBusy || closing)
        {
            NotifyStudio("spotisaver-error|Wait for the update to finish before downloading a track.");
            return;
        }
        if (providerBusy) return;

        providerBusy = true;
        string path = null;
        bool keepFile = false;
        WebView2 browser = null;
        try
        {
            Directory.CreateDirectory(Path.Combine(dataDirectory, "spotisaver-temp"));
            NotifyStudio("spotisaver-status|Looking up the track…");
            var profile = await WaitForProvider(
                CoreWebView2Environment.CreateAsync(null, Path.Combine(dataDirectory, "spotisaver-webview")),
                25, "The download service could not start.");
            if (closing) return;

            // Keep the provider in a separate WebView with no bridge to the
            // desktop app. Only the local Studio remains on screen.
            browser = new WebView2 { Bounds = new Rectangle(-12000, 0, 900, 650), TabStop = false };
            Controls.Add(browser);
            browser.SendToBack();
            var initialize = browser.EnsureCoreWebView2Async(profile);
            if (await Task.WhenAny(initialize, Task.Delay(25000)) != initialize)
                throw new TimeoutException("The download service could not open in the background.");
            await initialize;
            if (closing) return;
            var core = browser.CoreWebView2;
            core.IsMuted = true;
            core.Settings.AreHostObjectsAllowed = false;
            core.Settings.IsWebMessageEnabled = false;
            core.Settings.AreDevToolsEnabled = false;
            core.PermissionRequested += (s, e) => e.State = CoreWebView2PermissionState.Deny;
            core.NavigationStarting += (s, e) => e.Cancel = !IsSpotiSaver(e.Uri);
            core.NewWindowRequested += (s, e) => e.Handled = true;

            var loaded = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            var file = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
            bool armed = false;
            core.NavigationCompleted += (s, e) => loaded.TrySetResult(e.IsSuccess);
            core.DownloadStarting += (s, e) =>
            {
                var operation = e.DownloadOperation;
                string name = Path.GetFileName(e.ResultFilePath ?? "");
                if (!armed || path != null || !IsSpotiSaver(core.Source) ||
                    !String.Equals(Path.GetExtension(name), ".mp3", StringComparison.OrdinalIgnoreCase) ||
                    operation.TotalBytesToReceive > AudioSizeLimit)
                {
                    e.Cancel = true;
                    if (armed && path == null) file.TrySetException(new IOException("The download service did not offer an MP3 within the 128 MiB limit."));
                    return;
                }
                var target = Path.Combine(dataDirectory, "spotisaver-temp", Guid.NewGuid().ToString("N") + ".mp3");
                path = target;
                e.ResultFilePath = target;
                e.Handled = true;
                operation.BytesReceivedChanged += (sender, args) =>
                {
                    if (operation.BytesReceived > AudioSizeLimit) operation.Cancel();
                };
                operation.StateChanged += (sender, args) =>
                {
                    if (operation.State == CoreWebView2DownloadState.Completed) file.TrySetResult(name);
                    else if (operation.State == CoreWebView2DownloadState.Interrupted)
                        file.TrySetException(new IOException("The MP3 download was interrupted."));
                };
            };

            core.Navigate(ProviderPage);
            if (!await WaitForProvider(loaded.Task, 30, "The download service did not open in time."))
                throw new IOException("The download service did not load. Try again later.");
            if (!IsSpotiSaver(core.Source)) throw new IOException("The download service did not open as expected.");

            // The URL was reduced to a fixed Spotify host and 22-character ID.
            // Submit the normal page form so its checks and limits still apply.
            string submitted = await core.ExecuteScriptAsync(@"(() => {
                const input = document.getElementById('playlistUrl');
                const form = document.getElementById('playlistForm');
                if (!input || !form || !form.requestSubmit) return false;
                input.value = '" + spotify + @"';
                input.dispatchEvent(new Event('input', {bubbles:true}));
                form.requestSubmit();
                return true;
            })()");
            if (submitted != "true") throw new IOException("The track lookup form was unavailable. Try again later.");

            var lookup = Stopwatch.StartNew();
            while (true)
            {
                string result = await core.ExecuteScriptAsync(ReadProviderPage);
                CheckProviderResult(result);
                if (result == "\"ready\"") break;
                if (lookup.Elapsed.TotalSeconds >= 50) throw new TimeoutException("The track lookup timed out.");
                await Task.Delay(450);
                if (closing) return;
            }

            NotifyStudio("spotisaver-status|Downloading the matched MP3…");
            armed = true;
            string clicked = await core.ExecuteScriptAsync(@"(() => {
                const buttons = document.querySelectorAll('#trackList .track-item .btn-download:not([disabled])');
                if (buttons.length !== 1) return false;
                buttons[0].click();
                return true;
            })()");
            if (clicked != "true") throw new IOException("The download button was unavailable.");

            var download = Stopwatch.StartNew();
            while (await Task.WhenAny(file.Task, Task.Delay(600)) != file.Task)
            {
                if (closing) return;
                if (path == null) CheckProviderResult(await core.ExecuteScriptAsync(ReadProviderPage));
                if (download.Elapsed.TotalSeconds >= 150) throw new TimeoutException("The MP3 download timed out.");
            }
            // The backend resolves the title from tags and the suggested name,
            // using the same naming rules as a local import.
            string filename = await file.Task;
            NotifyStudio("spotisaver-status|MP3 received. Starting separation…");
            keepFile = true;
            // Acknowledgement means the backend now owns a recoverable MP3,
            // not that the separation itself has already succeeded.
            string jobId = await Task.Run(() => ImportDownloadedAudio(path, filename));
            keepFile = false;
            NotifyStudio("spotisaver-imported|" + jobId);
        }
        catch (Exception exception)
        {
            WriteLog("SpotiSaver download: " + exception.Message);
            if (keepFile)
                NotifyStudio("spotisaver-error|The MP3 downloaded, but Sonder could not import it. Choose the file at " + path);
            else
                NotifyStudio("spotisaver-error|" + exception.Message);
        }
        finally
        {
            if (browser != null) browser.Dispose();
            if (path != null && !keepFile)
            {
                try { File.Delete(path); }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
            providerBusy = false;
        }
    }

    private static void CheckProviderResult(string result)
    {
        if (result == "\"verification\"") throw new IOException("The download service requested interactive verification and did not provide a file.");
        if (result == "\"unavailable\"") throw new IOException("A matching track was not available. Try a different link or retry later.");
        if (result == "\"multiple\"") throw new IOException("Multiple tracks were returned. Paste an individual Spotify track link.");
    }

    private string ImportDownloadedAudio(string path, string name)
    {
        var address = new Uri(serviceUrl, "api/audio/import?downloaded=true&name=" + Uri.EscapeDataString(name));
        var request = (HttpWebRequest)WebRequest.Create(address);
        request.Method = "POST";
        request.ContentType = "application/octet-stream";
        request.AllowAutoRedirect = false;
        request.AllowWriteStreamBuffering = false;
        request.Proxy = null;
        request.Timeout = 120000;
        using (var input = File.OpenRead(path))
        {
            request.ContentLength = input.Length;
            using (var output = request.GetRequestStream()) input.CopyTo(output);
        }
        using (var response = (HttpWebResponse)request.GetResponse())
        {
            string jobId = response.Headers["X-Sonder-Job"];
            if (response.StatusCode != HttpStatusCode.Accepted || String.IsNullOrEmpty(jobId))
                throw new IOException("Sonder did not confirm the saved download.");
            return jobId;
        }
    }

    private string ReadServiceText(string relativePath, bool post = false)
    {
        var address = new Uri(serviceUrl, relativePath);
        var request = (HttpWebRequest)WebRequest.Create(address);
        request.Method = post ? "POST" : "GET";
        if (post) request.ContentLength = 0;
        request.AllowAutoRedirect = false;
        request.Proxy = null;
        request.Timeout = post ? 60000 : 15000;
        try
        {
            using (var response = (HttpWebResponse)request.GetResponse())
            using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
                return reader.ReadToEnd().Trim();
        }
        catch (WebException error)
        {
            using (var response = error.Response as HttpWebResponse)
            {
                if (response != null && response.StatusCode == HttpStatusCode.Conflict)
                    throw new IOException("Wait for the current track or setup operation to finish, then retry.");
                if (response != null && response.StatusCode == HttpStatusCode.NotFound)
                    throw new IOException("No verified installer is ready. Download the update again.");
            }
            throw;
        }
    }

    private static string ComputeSha256(string path)
    {
        using (var sha = SHA256.Create())
        using (var stream = File.OpenRead(path))
        {
            byte[] hash = sha.ComputeHash(stream);
            var builder = new StringBuilder(hash.Length * 2);
            foreach (byte value in hash) builder.Append(value.ToString("x2"));
            return builder.ToString();
        }
    }

    private void ShowUpdateNotice(string version)
    {
        if (closing || updateBusy || version == notifiedVersion || version.Length > 32 ||
            !System.Text.RegularExpressions.Regex.IsMatch(version, @"\A[0-9]+(\.[0-9]+)*\z")) return;
        if (WindowState != FormWindowState.Minimized && ActiveForm == this) return;

        // Windows may suppress notifications. The banner in Studio stays visible.
        try
        {
            if (updateNotice == null)
            {
                updateNotice = new NotifyIcon { Icon = Icon ?? SystemIcons.Application, Text = "Sonder" };
                updateNotice.BalloonTipClicked += ReviewUpdate;
                updateNotice.Click += ReviewUpdate;
                updateNotice.BalloonTipClosed += (sender, args) => updateNotice.Visible = false;
            }
            updateNotice.Visible = true;
            updateNotice.ShowBalloonTip(10000, "Sonder v" + version + " is available",
                "Select to review the update in Sonder.", ToolTipIcon.Info);
            notifiedVersion = version;
        }
        catch (Exception exception)
        {
            WriteLog("Update notification: " + exception.Message);
        }
    }

    private void ReviewUpdate(object sender, EventArgs args)
    {
        if (closing) return;
        updateNotice.Visible = false;
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
        // Opening a notification never downloads an installer or restarts Sonder.
        NotifyStudio("show-update");
    }

    private void OpenTuneFabPage()
    {
        try
        {
            Process.Start(new ProcessStartInfo("https://player.tunefab.com/tools/spotify-to-mp3/")
            {
                UseShellExecute = true
            });
        }
        catch (Exception exception)
        {
            WriteLog("Open TuneFab: " + exception.Message);
            NotifyStudio("tunefab-error|Could not open the TuneFab page in your browser.");
        }
    }

    private async void OpenReleasePage()
    {
        if (closing || serviceUrl == null) return;
        try
        {
            string url = await Task.Run(() => ReadServiceText("api/update/release-url"));
            Uri target;
            if (!Uri.TryCreate(url, UriKind.Absolute, out target) ||
                target.Scheme != "https" ||
                !String.Equals(target.Host, "github.com", StringComparison.OrdinalIgnoreCase) ||
                !target.AbsolutePath.StartsWith("/rudra97305-star/Sonder/releases", StringComparison.OrdinalIgnoreCase))
            {
                throw new IOException("Unexpected release URL.");
            }
            Process.Start(new ProcessStartInfo(target.AbsoluteUri) { UseShellExecute = true });
        }
        catch (Exception exception)
        {
            WriteLog("Open release: " + exception.Message);
            NotifyStudio("update-error|" + exception.Message);
        }
    }

    private async void InstallStagedUpdate()
    {
        if (updateBusy || closing || serviceUrl == null) return;
        if (providerBusy)
        {
            NotifyStudio("update-error|Wait for the track download to finish before updating.");
            return;
        }
        updateBusy = true;
        string error = null;
        try
        {
            string handoff = await Task.Run(() => ReadServiceText("api/update/staged", true));
            int separator = handoff.IndexOf('|');
            if (separator <= 0 || separator >= handoff.Length - 1)
                throw new IOException("No verified update installer is ready.");

            string expectedSha = handoff.Substring(0, separator).Trim().ToLowerInvariant();
            string installerPath = handoff.Substring(separator + 1).Trim();
            if (!System.Text.RegularExpressions.Regex.IsMatch(expectedSha, @"\A[0-9a-f]{64}\z"))
                throw new IOException("Invalid update checksum.");

            string expectedDir = Path.GetFullPath(Path.Combine(Path.GetTempPath(), "SonderUpdate")) + Path.DirectorySeparatorChar;
            string fullPath = Path.GetFullPath(installerPath);
            string fileName = Path.GetFileName(fullPath);
            if (!fullPath.StartsWith(expectedDir, StringComparison.OrdinalIgnoreCase) ||
                !fileName.StartsWith("Sonder-Setup-", StringComparison.OrdinalIgnoreCase) ||
                !fileName.EndsWith(".exe", StringComparison.OrdinalIgnoreCase) ||
                !File.Exists(fullPath))
            {
                throw new IOException("Update installer path could not be verified.");
            }

            string actualSha = await Task.Run(() => ComputeSha256(fullPath));
            if (!String.Equals(actualSha, expectedSha, StringComparison.Ordinal))
                throw new IOException("Update installer failed SHA-256 verification.");
            if (closing) return;

            // Leave Studio and the backend intact if Windows refuses to start
            // the installer. On success OnFormClosed shuts the service down.
            WriteLog("Starting verified update: " + fullPath);
            using (var installer = Process.Start(new ProcessStartInfo(
                fullPath,
                "/SP- /SILENT /NORESTART /SUPPRESSMSGBOXES /CLOSEAPPLICATIONS /AUTOUPDATE=1")
            {
                UseShellExecute = true,
                WorkingDirectory = Path.GetDirectoryName(fullPath)
            }))
            {
                if (installer == null) throw new IOException("Windows could not launch the update installer.");
            }
        }
        catch (Exception exception)
        {
            error = exception.Message;
            WriteLog("Update install: " + error);
        }
        if (error == null)
        {
            closing = true;
            Close();
            return;
        }

        // .NET Framework's C# 5 compiler cannot await inside a catch block.
        try { await Task.Run(() => ReadServiceText("api/update/cancel", true)); }
        catch (Exception exception) { WriteLog("Cancel update: " + exception.Message); }
        updateBusy = false;
        if (closing) return;
        NotifyStudio("update-error|" + error);
        MessageBox.Show(this, error + "\r\n\r\nYou can retry the update or continue using Sonder.",
            "Update could not start", MessageBoxButtons.OK, MessageBoxIcon.Warning);
    }

    private void StartBackend()
    {
        string python = Path.Combine(workspace, ".python310", "python.exe");
        if (!File.Exists(python))
            python = Path.Combine(workspace, ".venv310", "Scripts", "python.exe");
        if (!File.Exists(python))
        {
            string setup = File.Exists(Path.Combine(workspace, "desktop", "installed-runtime.txt"))
                ? "Run Sonder-Setup.exe again to repair the installation."
                : "Run Setup Sonder.cmd if Sonder came in a ZIP, then reopen it.";
            throw new FileNotFoundException("Sonder's Python runtime is missing. " + setup);
        }

        var info = new ProcessStartInfo(python, "-B -X utf8 -m desktop.backend")
        {
            WorkingDirectory = workspace,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        info.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        info.EnvironmentVariables["PYTHONUNBUFFERED"] = "1";
        backend = new Process { StartInfo = info, EnableRaisingEvents = true };
        backend.OutputDataReceived += (sender, args) =>
        {
            int port;
            if (args.Data != null && args.Data.StartsWith(ReadyPrefix, StringComparison.Ordinal) &&
                int.TryParse(args.Data.Substring(ReadyPrefix.Length), out port) && port > 0 && port <= 65535)
                readyPort.TrySetResult(port);
            else
                WriteLog(args.Data);
        };
        backend.ErrorDataReceived += (sender, args) => WriteLog(args.Data);
        backend.Exited += (sender, args) =>
        {
            if (!readyPort.TrySetException(new InvalidOperationException("The local Sonder service exited during startup.")))
            {
                try { BeginInvoke(new Action(() => ShowError("The local Sonder service stopped."))); }
                catch (InvalidOperationException) { }
            }
        };
        if (!backend.Start()) throw new InvalidOperationException("Could not launch the local Sonder service.");
        processGroup = ChildProcessGroup.Attach(backend);
        backend.BeginOutputReadLine();
        backend.BeginErrorReadLine();
    }

    private void WriteLog(string message)
    {
        if (String.IsNullOrEmpty(message)) return;
        try
        {
            lock (logLock) File.AppendAllText(logPath, message + Environment.NewLine, Encoding.UTF8);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private void ShowError(string message)
    {
        if (closing) return;
        if (webView != null) webView.Hide();
        status.Text = message + Environment.NewLine + Environment.NewLine + "Details: " + logPath;
        status.Show();
        status.BringToFront();
    }

    private void StopBackend(int waitMilliseconds)
    {
        try
        {
            if (backend != null && !backend.HasExited)
            {
                backend.StandardInput.Close();
                if (!backend.WaitForExit(waitMilliseconds) && processGroup == null) backend.Kill();
            }
        }
        catch (InvalidOperationException) { }
        catch (IOException) { }
        finally
        {
            if (processGroup != null)
            {
                processGroup.Dispose();
                processGroup = null;
            }
            if (backend != null)
            {
                backend.Dispose();
                backend = null;
            }
        }
    }

    protected override void OnFormClosed(FormClosedEventArgs args)
    {
        closing = true;
        if (updateNotice != null) updateNotice.Dispose();
        StopBackend(2500);
        base.OnFormClosed(args);
    }
}

internal sealed class ChildProcessGroup : IDisposable
{
    private readonly SafeFileHandle handle;

    private ChildProcessGroup(SafeFileHandle handle)
    {
        this.handle = handle;
    }

    internal static ChildProcessGroup Attach(Process process)
    {
        const int extendedLimitInformation = 9;
        const uint killOnClose = 0x2000;
        SafeFileHandle handle = CreateJobObject(IntPtr.Zero, null);
        var limits = new ExtendedLimitInformation
        {
            BasicLimitInformation = new BasicLimitInformation { LimitFlags = killOnClose }
        };
        if (handle.IsInvalid ||
            !SetInformationJobObject(handle, extendedLimitInformation, ref limits, (uint)Marshal.SizeOf(limits)) ||
            !AssignProcessToJobObject(handle, process.Handle))
        {
            handle.Dispose();
            return null;
        }
        return new ChildProcessGroup(handle);
    }

    public void Dispose()
    {
        handle.Dispose();
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct BasicLimitInformation
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct IoCounters
    {
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ExtendedLimitInformation
    {
        public BasicLimitInformation BasicLimitInformation;
        public IoCounters IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern SafeFileHandle CreateJobObject(IntPtr attributes, string name);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetInformationJobObject(SafeFileHandle job, int informationClass, ref ExtendedLimitInformation information, uint informationLength);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool AssignProcessToJobObject(SafeFileHandle job, IntPtr process);
}
