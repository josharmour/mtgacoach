using System.Diagnostics;
using System.Text.Json;
using Velopack;

VelopackApp.Build().SetAutoApplyOnStartup(false).Run();
var root = AppContext.BaseDirectory;
var config = JsonDocument.Parse(File.ReadAllText(Path.Combine(root, "coach-release.json"))).RootElement;
var channel = config.GetProperty("channel").GetString()!;
var python = OperatingSystem.IsWindows() ? "runtime/pythonw.exe" : "runtime/bin/python3";
var start = new ProcessStartInfo(Path.Combine(root, python)) { UseShellExecute = false, WorkingDirectory = root };
foreach (var arg in new[] { "-I", "-X", "utf8", "-m", "arenamcp.desktop" }.Concat(args))
    start.ArgumentList.Add(arg);
start.Environment["MTGACOACH_APP_ROOT"] = root;

var manager = new UpdateManager("https://github.com/josharmour/mtgacoach/releases/download/coach-open-feed/");
if (!manager.IsInstalled || args.Length > 0 || Environment.GetEnvironmentVariable("MTGACOACH_NO_UPDATE_CHECK") is not null)
    return RunDesktop(start);

var pending = manager.UpdatePendingRestart;
if (pending != null) {
    manager.WaitExitThenApplyUpdates(pending, silent: !OperatingSystem.IsMacOS(), restart: true);
    return 0;
}

using var cancel = new CancellationTokenSource();
var worker = Task.Run(async () => {
    try {
        var update = await manager.CheckForUpdatesAsync();
        if (update != null && !cancel.IsCancellationRequested)
            await manager.DownloadUpdatesAsync(update, cancelToken: cancel.Token);
    } catch {
        // Offline launches continue normally without interrupting the user.
    }
});

var code = RunDesktop(start);
cancel.Cancel();
await worker;
return code;

static int RunDesktop(ProcessStartInfo start) {
    using var child = Process.Start(start) ?? throw new IOException("Could not start MTGA Coach Open");
    child.WaitForExit();
    return child.ExitCode;
}
