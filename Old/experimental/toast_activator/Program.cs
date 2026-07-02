using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Toolkit.Uwp.Notifications;

namespace ZendeskToastActivator;

internal static class Program
{
    internal const string AppId = "com.mycompany.zendesknotifier";
    internal const string ActivatorClsid = "aeae5e3a-93c1-48e1-8ab7-845fcbef104c";
    private const int ActivationTimeoutMs = 15000;

    [STAThread]
    private static int Main(string[] args)
    {
        ActivatorLog.Info("start args={0}", string.Join(" ", args));
        Application.SetCompatibleTextRenderingDefault(false);
        Application.EnableVisualStyles();

        try
        {
            DesktopNotificationManagerCompat.RegisterAumidAndComServer<ZendeskNotificationActivator>(AppId);
            DesktopNotificationManagerCompat.RegisterActivator<ZendeskNotificationActivator>();
        }
        catch (Exception ex)
        {
            ActivatorLog.Error("registration failed: {0}", ex);
            return 1;
        }

        if (args.Any(arg => string.Equals(
                arg,
                DesktopNotificationManagerCompat.ToastActivatedLaunchArg,
                StringComparison.OrdinalIgnoreCase)))
        {
            Application.Run(new ActivationContext(ActivationTimeoutMs));
            ActivatorLog.Info("activation loop exited");
            return 0;
        }

        ActivatorLog.Info("registration-only launch complete");
        return 0;
    }
}

[ClassInterface(ClassInterfaceType.None)]
[ComSourceInterfaces(typeof(INotificationActivationCallback))]
[Guid(Program.ActivatorClsid), ComVisible(true)]
public sealed class ZendeskNotificationActivator : NotificationActivator
{
    public override void OnActivated(string invokedArgs, NotificationUserInput userInput, string appUserModelId)
    {
        ActivatorLog.Info("OnActivated args={0} appUserModelId={1}", invokedArgs, appUserModelId);
        ActivationBroker.Handle(invokedArgs, userInput);
    }
}

internal sealed class ActivationContext : ApplicationContext
{
    private readonly System.Windows.Forms.Timer _timeoutTimer;

    internal ActivationContext(int timeoutMs)
    {
        _timeoutTimer = new System.Windows.Forms.Timer { Interval = timeoutMs };
        _timeoutTimer.Tick += (_, _) =>
        {
            _timeoutTimer.Stop();
            ActivatorLog.Info("activation timeout elapsed");
            ExitThread();
        };
        _timeoutTimer.Start();
        ActivationBroker.SetExitCallback(ExitThread);
    }

    protected override void Dispose(bool disposing)
    {
        ActivationBroker.SetExitCallback(null);
        if (disposing)
        {
            _timeoutTimer.Dispose();
        }
        base.Dispose(disposing);
    }
}

internal static class ActivationBroker
{
    private static readonly object Sync = new();
    private static Action? _exitCallback;

    internal static void SetExitCallback(Action? callback)
    {
        lock (Sync)
        {
            _exitCallback = callback;
        }
    }

    internal static void Handle(string invokedArgs, NotificationUserInput? userInput)
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            try
            {
                string? protocolUrl = BuildProtocolUrl(invokedArgs, userInput);
                if (string.IsNullOrWhiteSpace(protocolUrl))
                {
                    ActivatorLog.Error("no protocol URL built for args={0}", invokedArgs);
                    return;
                }

                ActivatorLog.Info("forwarding protocol URL {0}", protocolUrl);
                Process.Start(new ProcessStartInfo(protocolUrl)
                {
                    UseShellExecute = true,
                });
            }
            catch (Exception ex)
            {
                ActivatorLog.Error("activation forward failed: {0}", ex);
            }
            finally
            {
                Action? exit;
                lock (Sync)
                {
                    exit = _exitCallback;
                }

                exit?.Invoke();
            }
        });
    }

    private static string? BuildProtocolUrl(string invokedArgs, NotificationUserInput? userInput)
    {
        string args = (invokedArgs ?? string.Empty).Trim().Trim('/');
        if (string.IsNullOrWhiteSpace(args))
        {
            return null;
        }

        string? comment = ExtractComment(userInput);
        if (args.StartsWith("comment/", StringComparison.OrdinalIgnoreCase))
        {
            return BuildCommentUrl(args["comment/".Length..], comment);
        }

        if (args.StartsWith("pending/", StringComparison.OrdinalIgnoreCase))
        {
            return BuildStatusUrl("pending", args["pending/".Length..], comment);
        }

        if (args.StartsWith("onhold/", StringComparison.OrdinalIgnoreCase))
        {
            return BuildStatusUrl("onhold", args["onhold/".Length..], comment);
        }

        if (args.StartsWith("view/", StringComparison.OrdinalIgnoreCase))
        {
            string ticketId = args["view/".Length..].Trim().Trim('/');
            return string.IsNullOrWhiteSpace(ticketId) ? null : $"zendeskticket://{ticketId}";
        }

        return null;
    }

    private static string? BuildCommentUrl(string rawTicketId, string? comment)
    {
        string ticketId = rawTicketId.Trim().Trim('/');
        if (string.IsNullOrWhiteSpace(ticketId) || string.IsNullOrWhiteSpace(comment))
        {
            return null;
        }

        return $"zendeskticket://comment/{ticketId}?comment={Uri.EscapeDataString(comment)}";
    }

    private static string? BuildStatusUrl(string action, string rawTicketId, string? comment)
    {
        string ticketId = rawTicketId.Trim().Trim('/');
        if (string.IsNullOrWhiteSpace(ticketId))
        {
            return null;
        }

        string url = $"zendeskticket://{action}/{ticketId}";
        if (!string.IsNullOrWhiteSpace(comment))
        {
            url += $"?comment={Uri.EscapeDataString(comment)}";
        }

        return url;
    }

    private static string? ExtractComment(NotificationUserInput? userInput)
    {
        if (userInput is null || !userInput.ContainsKey("comment"))
        {
            return null;
        }

        string? raw = userInput["comment"]?.ToString();
        if (string.IsNullOrWhiteSpace(raw))
        {
            return null;
        }

        string comment = raw.Trim();
        ActivatorLog.Info(
            "comment present len={0} preview={1}",
            comment.Length,
            comment.Length > 80 ? comment[..80] + "…" : comment);
        return comment;
    }
}

internal static class ActivatorLog
{
    private static readonly object Sync = new();
    private static readonly string LogDir = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
        "Zendesk Notifier WebSocket");
    private static readonly string LogPath = Path.Combine(LogDir, "toast_activator.log");

    internal static void Info(string message, params object?[] args)
    {
        Write("INFO", message, args);
    }

    internal static void Error(string message, params object?[] args)
    {
        Write("ERROR", message, args);
    }

    private static void Write(string level, string message, params object?[] args)
    {
        try
        {
            Directory.CreateDirectory(LogDir);
            string rendered = args.Length == 0 ? message : string.Format(message, args);
            string line = $"{DateTime.Now:yyyy-MM-dd HH:mm:ss} [{level}] {rendered}";
            lock (Sync)
            {
                File.AppendAllText(LogPath, line + Environment.NewLine, Encoding.UTF8);
            }
        }
        catch
        {
            // Logging must never block activation forwarding.
        }
    }
}
