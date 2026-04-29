using System.Windows.Forms;

namespace StudentDetectorDisplay;

static class Program
{
    [STAThread]
    static void Main()
    {
        ApplicationConfiguration.Initialize();
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
        Application.ThreadException += (_, args) =>
        {
            try { Console.WriteLine($"[DISPLAY] unhandled UI: {args.Exception}"); }
            catch { /* */ }
        };
        Application.Run(new MainForm());
    }
}
