using System.Drawing.Drawing2D;
using System.Globalization;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Collections.Concurrent;

namespace StudentDetectorDisplay;

/// <summary>
/// Kiosk display: POST /tap shows a friendly card; rows expire after <see cref="RowVisibleSeconds"/>.
/// Layout uses a <see cref="TableLayoutPanel"/> so header, hero, list, and footer do not overlap.
/// </summary>
public class MainForm : Form
{
    private readonly object _listenerLock = new();
    private HttpListener? _listener;
    private Thread? _listenerThread;
    private readonly int _port = 5051;
    private bool _running;
    private System.Windows.Forms.Timer? _clockTimer;
    private System.Windows.Forms.Timer? _rowCleanupTimer;
    private System.Windows.Forms.Timer? _spotlightQueueTimer;
    private int _tapCount;
    private readonly Queue<(TapPayload Payload, DateTime TapTime)> _spotlightQueue = new();
    private DateTime _nextSpotlightAt = DateTime.MinValue;
    private static readonly HttpClient _http = new() { Timeout = TimeSpan.FromSeconds(8) };
    private readonly Dictionary<Control, DateTime> _rowExpiresAt = new();
    private static readonly object _photoCacheLock = new();
    private static readonly Dictionary<string, (byte[] Bytes, DateTime ExpiresUtc)> _photoCache = new();
    private static readonly Dictionary<string, (byte[] Bytes, DateTime ExpiresUtc)> _personPhotoCache = new();
    private static readonly TimeSpan PhotoCacheTtl = TimeSpan.FromMinutes(8);

    private const int RowVisibleSeconds = 22;
    private const int SpotlightHoldMs = 1500;
    private const int MaxRows = 48;

    private const string SchoolName = "BATANGAS CHRISTIAN SCHOOL";

    private static readonly Color BgPage = Color.FromArgb(241, 245, 249);
    private static readonly Color BgHeader = Color.FromArgb(30, 58, 95);
    private static readonly Color BgHero = Color.FromArgb(255, 255, 255);
    private static readonly Color BgCard = Color.White;
    private static readonly Color BgStrip = Color.FromArgb(248, 250, 252);
    private static readonly Color BorderSoft = Color.FromArgb(226, 232, 240);
    private static readonly Color TextPrimary = Color.FromArgb(15, 23, 42);
    private static readonly Color TextMuted = Color.FromArgb(71, 85, 105);
    private static readonly Color TextSoft = Color.FromArgb(148, 163, 184);
    private static readonly Color SpotIn = Color.FromArgb(16, 185, 129);
    private static readonly Color SpotOut = Color.FromArgb(244, 63, 94);
    private static readonly Color SpotNeu = Color.FromArgb(59, 130, 246);

    private const float BaseDesignHeight = 720f;
    private const float ScaleMin = 0.85f;
    private const float ScaleMax = 2.6f;
    private const int DisplaySafeInsetPx = 14;

    private TableLayoutPanel? tblBody;
    private Panel? heroPanel;
    private Label? lblDate;
    private Label? lblClockBig;
    private Label? lblClockHint;
    private FlowLayoutPanel? flowQueue;
    private Label? lblEmptyHint;
    private Label? lblSectionTitle;
    private Label? lblSectionSubtitle;
    private Panel? pnlQueueScroll;
    private TableLayoutPanel? tblQueue;
    private TableLayoutPanel? tblSplit;
    private Panel? pnlSpotlight;
    private PictureBox? picSpotlight;
    private Panel? pnlSpotlightOutput;
    private PictureBox? picSpotlightOutput;
    private Label? lblSpotlightOutputName;
    private Label? lblSpotlightOutputEvent;
    private Label? lblSpotlightKicker;
    private Label? lblSpotlightName;
    private Label? lblSpotlightGrade;
    private Label? lblSpotlightEvent;
    private Label? lblSpotlightHint;
    private bool _spotlightHasTap;
    private const int QueueMinContentWidth = 400;
    private const int CardMinWidth = 220;

    public MainForm()
    {
        SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer, true);
        InitializeComponent();
    }

    private void MainForm_Load(object? sender, EventArgs e)
    {
        Text = "StudentDetector — Display";
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.Manual;
        WindowState = FormWindowState.Maximized;
        Bounds = Screen.FromControl(this).Bounds;
        ApplyDisplaySafeAreaPadding();
        StartListener();
        _clockTimer = new System.Windows.Forms.Timer { Interval = 1000 };
        _clockTimer.Tick += (_, _) => { UpdateClock(); UpdateGreeting(); };
        _clockTimer.Start();
        _rowCleanupTimer = new System.Windows.Forms.Timer { Interval = 1000 };
        _rowCleanupTimer.Tick += (_, _) => CleanupExpiredRows();
        _rowCleanupTimer.Start();
        _spotlightQueueTimer = new System.Windows.Forms.Timer { Interval = 200 };
        _spotlightQueueTimer.Tick += (_, _) => ProcessSpotlightQueue();
        _spotlightQueueTimer.Start();
        UpdateClockDate();
        UpdateGreeting();
        UpdateEmptyHint();
        LayoutScalableUi();
    }

    private void ApplyDisplaySafeAreaPadding()
    {
        int inset = Math.Max(0, DisplaySafeInsetPx);
        if (tblBody != null) tblBody.Padding = new Padding(inset);
        if (pnlHeader != null) pnlHeader.Padding = new Padding(24 + inset, 0, 24 + inset, 0);
        if (pnlBottom != null) pnlBottom.Padding = new Padding(inset, 0, inset, 0);
    }

    protected override void OnResize(EventArgs e)
    {
        base.OnResize(e);
        LayoutScalableUi();
    }

    private float UiScale()
    {
        if (tblBody == null) return 1f;
        var h = tblBody.ClientSize.Height;
        if (h <= 0) return 1f;
        return Math.Max(ScaleMin, Math.Min(ScaleMax, h / BaseDesignHeight));
    }

    private void LayoutScalableUi()
    {
        if (tblBody == null) return;
        try { if (!tblBody.IsHandleCreated) return; }
        catch { return; }

        float s = UiScale();

        if (pnlHeader != null)
        {
            int hh = Math.Max(72, Math.Min(140, (int)(92 * s)));
            pnlHeader.Height = hh;
            if (lblSchool != null)
            {
                int maxW = Math.Max(120, pnlHeader.ClientSize.Width - 48);
                float pt = Math.Max(28f, Math.Min(64f, 42f * s));
                while (pt >= 11f)
                {
                    using var probe = new Font("Segoe UI", pt, FontStyle.Bold);
                    if (TextRenderer.MeasureText(SchoolName, probe).Width <= maxW) break;
                    pt -= 1f;
                }
                lblSchool.Font?.Dispose();
                lblSchool.Font = new Font("Segoe UI", pt, FontStyle.Bold);
            }
            if (lblHeaderSub != null)
            {
                lblHeaderSub.Font?.Dispose();
                lblHeaderSub.Font = new Font("Segoe UI", Math.Max(10.5f, 13f * s));
            }
            if (lblSchool != null)
                lblSchool.Height = Math.Max(44, Math.Min(90, (int)(60 * s)));
        }

        if (pnlBottom != null)
        {
            int fh = Math.Max(40, Math.Min(64, (int)(46 * s)));
            pnlBottom.Height = fh;
            float fpt = Math.Max(9f, Math.Min(12f, 10.5f * s));
            if (lblDb != null) { lblDb.Font?.Dispose(); lblDb.Font = new Font("Segoe UI", fpt, FontStyle.Bold); lblDb.Top = (pnlBottom.ClientSize.Height - lblDb.Height) / 2; }
            if (lblBridge != null)
            {
                lblBridge.Font?.Dispose();
                lblBridge.Font = new Font("Segoe UI", fpt, FontStyle.Bold);
                lblBridge.Left = pnlBottom.ClientSize.Width - lblBridge.PreferredWidth - 24;
                lblBridge.Top = (pnlBottom.ClientSize.Height - lblBridge.Height) / 2;
            }
        }

        int heroH = Math.Max(112, Math.Min(168, (int)(136 * s)));
        if (tblBody != null && tblBody.RowCount > 0)
            tblBody.RowStyles[0] = new RowStyle(SizeType.Absolute, heroH);

        if (lblDate != null)
        {
            lblDate.Font?.Dispose();
            lblDate.Font = new Font("Segoe UI", Math.Max(11f, 13f * s), FontStyle.Regular);
        }
        if (lblClockBig != null)
        {
            lblClockBig.Font?.Dispose();
            lblClockBig.Font = new Font("Segoe UI", Math.Max(32f, 52f * s), FontStyle.Bold);
        }
        if (lblClockHint != null)
        {
            lblClockHint.Font?.Dispose();
            lblClockHint.Font = new Font("Segoe UI", Math.Max(10f, 11.5f * s), FontStyle.Regular);
        }

        LayoutHeroStrip();

        if (lblSectionTitle != null)
            lblSectionTitle.Font = new Font("Segoe UI", Math.Max(13f, 15f * s), FontStyle.Bold);
        if (lblSectionSubtitle != null)
            lblSectionSubtitle.Font = new Font("Segoe UI", Math.Max(10.5f, 12f * s), FontStyle.Regular);

        if (lblEmptyHint != null)
            lblEmptyHint.Font = new Font("Segoe UI", Math.Max(13f, 15.5f * s), FontStyle.Italic);

        float namePt = Math.Max(18f, Math.Min(26f, 21f * s));
        float metaPt = Math.Max(11f, Math.Min(14f, 12f * s));

        if (flowQueue != null && tblQueue != null && pnlQueueScroll != null && lblSectionTitle != null && lblSectionSubtitle != null)
        {
            int scrollW = pnlQueueScroll.ClientSize.Width;
            if (scrollW < 50)
                scrollW = Math.Max(QueueMinContentWidth, ClientSize.Width - 48);

            tblQueue.MinimumSize = new Size(scrollW, 0);
            int textMaxW = Math.Max(200, scrollW - 40);
            lblSectionTitle.MaximumSize = new Size(textMaxW, 0);
            lblSectionSubtitle.MaximumSize = new Size(textMaxW, 0);

            tblQueue.PerformLayout();
            flowQueue.PerformLayout();

            int cardW = Math.Max(CardMinWidth, flowQueue.ClientSize.Width - flowQueue.Padding.Horizontal);
            foreach (Control c in flowQueue.Controls)
            {
                if (c is TapCardPanel row)
                {
                    row.Width = cardW;
                    row.ApplyFonts(namePt, metaPt);
                }
            }
        }

        if (pnlGreeting != null && greetFlowHost != null)
        {
            float greetingPt = Math.Max(16f, Math.Min(22f, 18f * s));
            if (lblGreeting != null) { lblGreeting.Font?.Dispose(); lblGreeting.Font = new Font("Segoe UI", greetingPt, FontStyle.Bold); }
            if (lblTapBadge != null) { lblTapBadge.Font?.Dispose(); lblTapBadge.Font = new Font("Segoe UI", Math.Max(11f, 12.5f * s), FontStyle.Regular); }
            greetFlowHost.PerformLayout();
            int gh = greetFlowHost.GetPreferredSize(new Size(pnlGreeting.ClientSize.Width - 32, 0)).Height;
            int stripH = Math.Max(64, gh + 28);
            if (tblBody != null && tblBody.RowCount >= 3)
                tblBody.RowStyles[2] = new RowStyle(SizeType.Absolute, stripH);
            pnlGreeting.Height = stripH;
        }

        LayoutSpotlight();
        PositionEmptyHint();
    }

    private void LayoutSpotlight()
    {
        if (pnlSpotlight == null || picSpotlight == null || lblSpotlightName == null || lblSpotlightGrade == null ||
            lblSpotlightEvent == null || lblSpotlightHint == null || lblSpotlightKicker == null ||
            pnlSpotlightOutput == null || picSpotlightOutput == null || lblSpotlightOutputName == null ||
            lblSpotlightOutputEvent == null) return;

        float s = UiScale();
        int pad = Math.Max(16, (int)(22 * s));
        int w = pnlSpotlight.ClientSize.Width;
        int h = pnlSpotlight.ClientSize.Height;
        if (w < 60 || h < 60) return;

        int availTextW = Math.Max(80, w - 2 * pad);

        lblSpotlightKicker.Font?.Dispose();
        lblSpotlightKicker.Font = new Font("Segoe UI", Math.Max(11f, 12.5f * s), FontStyle.Bold);
        lblSpotlightKicker.Location = new Point(pad, pad);
        lblSpotlightKicker.MaximumSize = new Size(Math.Max(100, availTextW), 0);

        bool idle = !_spotlightHasTap;
        if (idle)
        {
            pnlSpotlightOutput.Visible = false;
            picSpotlight.Visible = true;
            lblSpotlightName.Visible = true;
            lblSpotlightGrade.Visible = true;
            lblSpotlightEvent.Visible = true;

            lblSpotlightName.Font?.Dispose();
            lblSpotlightName.Font = new Font("Segoe UI", Math.Max(20f, 26f * s), FontStyle.Bold);
            lblSpotlightName.Text = "Ready to scan";
            int idleNameH = TextRenderer.MeasureText(
                lblSpotlightName.Text,
                lblSpotlightName.Font,
                new Size(availTextW, int.MaxValue),
                TextFormatFlags.WordBreak | TextFormatFlags.TextBoxControl).Height;
            lblSpotlightName.ForeColor = TextPrimary;

            lblSpotlightGrade.Font?.Dispose();
            lblSpotlightGrade.Font = new Font("Segoe UI", Math.Max(13f, 16f * s), FontStyle.Regular);
            lblSpotlightGrade.Text = "Tap an enrolled student, teacher, or staff ID";
            int idleGradeH = TextRenderer.MeasureText(
                lblSpotlightGrade.Text,
                lblSpotlightGrade.Font,
                new Size(availTextW, int.MaxValue),
                TextFormatFlags.WordBreak | TextFormatFlags.TextBoxControl).Height;
            lblSpotlightGrade.ForeColor = TextMuted;

            lblSpotlightEvent.Font?.Dispose();
            lblSpotlightEvent.Font = new Font("Segoe UI", Math.Max(12f, 14f * s), FontStyle.Bold);
            lblSpotlightEvent.Text = "Waiting";
            lblSpotlightEvent.BackColor = SpotNeu;
            lblSpotlightEvent.ForeColor = Color.White;
            int idleEventH = Math.Max(34, (int)(38 * s));
            lblSpotlightEvent.Size = new Size(Math.Min(210, availTextW), idleEventH);

            lblSpotlightHint.Font?.Dispose();
            lblSpotlightHint.Font = new Font("Segoe UI", Math.Max(10f, 11.5f * s), FontStyle.Regular);
            lblSpotlightHint.MaximumSize = new Size(availTextW, 0);
            lblSpotlightHint.ForeColor = TextSoft;
            lblSpotlightHint.BringToFront();

            int idleGap = Math.Max(6, (int)(8 * s));
            int topAfterKicker = lblSpotlightKicker.Bottom + idleGap;
            int minPicSize = Math.Max(140, (int)(170 * s));
            int maxPicSize = Math.Min(availTextW, (int)(340 * s));
            int availableHeight = Math.Max(120, h - topAfterKicker - pad);
            var hintText = "Recent taps appear on the left.\r\nRows clear automatically after a short time.";
            int hintH = TextRenderer.MeasureText(
                hintText,
                lblSpotlightHint.Font,
                new Size(availTextW, int.MaxValue),
                TextFormatFlags.WordBreak | TextFormatFlags.TextBoxControl).Height + 2;

            // Reserve hard space for title/grade/waiting so they never overlap or get cut.
            int fixedWithoutHint = idleNameH + idleGradeH + idleEventH + (idleGap * 3);
            int fixedWithHint = fixedWithoutHint + hintH + idleGap;
            bool compactHint = availableHeight - fixedWithHint < minPicSize;
            if (compactHint)
            {
                lblSpotlightHint.Text = "";
                hintH = 0;
            }
            else
            {
                lblSpotlightHint.Text = hintText;
            }

            int fixedBlockH = fixedWithoutHint + hintH + (hintH > 0 ? idleGap : 0);
            int picByHeight = Math.Max(minPicSize, availableHeight - fixedBlockH);
            int idlePicSize = Math.Max(minPicSize, Math.Min(maxPicSize, picByHeight));

            picSpotlight.Size = new Size(idlePicSize, idlePicSize);
            picSpotlight.Location = new Point((w - idlePicSize) / 2, topAfterKicker);
            picSpotlight.Image = null;
            picSpotlight.BackColor = Color.FromArgb(230, 236, 244);

            int idleY = picSpotlight.Bottom + idleGap;
            lblSpotlightName.SetBounds(pad, idleY, availTextW, idleNameH + 8);
            idleY = lblSpotlightName.Bottom + Math.Max(3, idleGap / 2);
            lblSpotlightGrade.SetBounds(pad, idleY, availTextW, idleGradeH + 6);
            idleY = lblSpotlightGrade.Bottom + idleGap;
            lblSpotlightEvent.Left = (w - lblSpotlightEvent.Width) / 2;
            lblSpotlightEvent.Top = idleY;

            int hintTop = lblSpotlightEvent.Bottom + Math.Max(4, idleGap / 2);
            int hintBottomLimit = h - pad - lblSpotlightHint.Height;
            int hintY = Math.Max(pad, Math.Min(hintTop, hintBottomLimit));
            lblSpotlightHint.Location = new Point((w - lblSpotlightHint.Width) / 2, hintY);
            return;
        }

        picSpotlight.Visible = false;
        lblSpotlightName.Visible = false;
        lblSpotlightGrade.Visible = false;
        lblSpotlightEvent.Visible = false;
        lblSpotlightHint.Visible = false;

        int gapOut = Math.Max(8, (int)(10 * s));
        int outputTop = lblSpotlightKicker.Bottom + gapOut;
        int outputH = Math.Max(100, h - outputTop - pad);
        pnlSpotlightOutput.SetBounds(pad, outputTop, availTextW, outputH);
        pnlSpotlightOutput.Visible = true;

        int ow = pnlSpotlightOutput.ClientSize.Width;
        int oh = pnlSpotlightOutput.ClientSize.Height;
        if (ow < 80 || oh < 80) return;

        lblSpotlightOutputEvent.Font?.Dispose();
        lblSpotlightOutputEvent.Font = new Font("Segoe UI", Math.Max(14f, 18f * s), FontStyle.Bold);

        int evtHRow = Math.Max(34, (int)(38 * s));
        int badgePad = Math.Max(16, (int)(20 * s));
        int badgeW = TextRenderer.MeasureText(
            lblSpotlightOutputEvent.Text,
            lblSpotlightOutputEvent.Font,
            new Size(int.MaxValue, evtHRow),
            TextFormatFlags.SingleLine | TextFormatFlags.NoPadding).Width + badgePad;
        badgeW = Math.Min(190, Math.Max(104, badgeW));
        lblSpotlightOutputEvent.Size = new Size(badgeW, evtHRow);

        int innerGap = Math.Max(10, (int)(12 * s));
        int rowPad = Math.Max(6, innerGap / 2);
        int nameGap = Math.Max(8, (int)(10 * s));
        int nameMaxW = Math.Max(80, ow - badgeW - rowPad * 2 - nameGap);

        float maxNamePt = Math.Max(24f, Math.Min(48f, 36f * s));
        float minNamePt = Math.Max(14f, 18f * s);
        lblSpotlightOutputName.Font?.Dispose();
        lblSpotlightOutputName.Font = FitFontSingleLine(
            lblSpotlightOutputName.Text,
            "Segoe UI",
            FontStyle.Bold,
            maxNamePt,
            minNamePt,
            nameMaxW);
        lblSpotlightOutputName.TextAlign = ContentAlignment.MiddleLeft;
        lblSpotlightOutputName.AutoEllipsis = true;

        int nameH2 = TextRenderer.MeasureText(
            lblSpotlightOutputName.Text,
            lblSpotlightOutputName.Font,
            new Size(nameMaxW, int.MaxValue),
            TextFormatFlags.SingleLine | TextFormatFlags.NoPadding | TextFormatFlags.EndEllipsis).Height;
        int picAvailable = Math.Max(130, oh - nameH2 - innerGap * 2);
        int picSize2 = Math.Max(220, Math.Min(ow, picAvailable));

        picSpotlightOutput.Size = new Size(picSize2, picSize2);
        picSpotlightOutput.Location = new Point((ow - picSize2) / 2, 0);

        int y2 = picSpotlightOutput.Bottom + innerGap;
        lblSpotlightOutputName.SetBounds(rowPad, y2, nameMaxW, nameH2 + 8);

        int badgeLeft = ow - lblSpotlightOutputEvent.Width - rowPad;
        int badgeTop = y2 + Math.Max(0, (lblSpotlightOutputName.Height - lblSpotlightOutputEvent.Height) / 2);
        lblSpotlightOutputEvent.Left = Math.Max(0, Math.Min(badgeLeft, ow - lblSpotlightOutputEvent.Width));
        lblSpotlightOutputEvent.Top = Math.Max(0, Math.Min(badgeTop, oh - lblSpotlightOutputEvent.Height));
    }

    /// <summary>Shrink font until name fits on one line beside the Tap in/out badge.</summary>
    private static Font FitFontSingleLine(
        string text,
        string fontFamily,
        FontStyle style,
        float maxPt,
        float minPt,
        int maxWidthPx)
    {
        var sample = string.IsNullOrWhiteSpace(text) ? "—" : text.Trim();
        maxPt = Math.Max(minPt, maxPt);
        for (float pt = maxPt; pt >= minPt; pt -= 0.5f)
        {
            using var probe = new Font(fontFamily, pt, style, GraphicsUnit.Point);
            var sz = TextRenderer.MeasureText(
                sample,
                probe,
                new Size(maxWidthPx, int.MaxValue),
                TextFormatFlags.SingleLine | TextFormatFlags.NoPadding);
            if (sz.Width <= maxWidthPx)
                return new Font(fontFamily, pt, style, GraphicsUnit.Point);
        }

        return new Font(fontFamily, minPt, style, GraphicsUnit.Point);
    }

    private void UpdateSpotlight(TapPayload p, DateTime tapTime)
    {
        if (picSpotlight == null || picSpotlightOutput == null || lblSpotlightName == null || lblSpotlightGrade == null ||
            lblSpotlightEvent == null || lblSpotlightHint == null || lblSpotlightOutputName == null ||
            lblSpotlightOutputEvent == null) return;
        if (InvokeRequired)
        {
            BeginInvoke(() => UpdateSpotlight(p, tapTime));
            return;
        }

        _spotlightHasTap = true;
        lblSpotlightHint.Visible = false;
        picSpotlight.Visible = false;
        lblSpotlightName.Visible = false;
        lblSpotlightGrade.Visible = false;
        lblSpotlightEvent.Visible = false;

        lblSpotlightOutputName.Text = FriendlyName(p.StudentName);

        if (string.Equals(p.Event, "arrived", StringComparison.OrdinalIgnoreCase))
        {
            lblSpotlightOutputEvent.Text = "Tap in";
            lblSpotlightOutputEvent.BackColor = SpotIn;
        }
        else if (string.Equals(p.Event, "left", StringComparison.OrdinalIgnoreCase))
        {
            lblSpotlightOutputEvent.Text = "Tap out";
            lblSpotlightOutputEvent.BackColor = SpotOut;
        }
        else
        {
            lblSpotlightOutputEvent.Text = "Recorded";
            lblSpotlightOutputEvent.BackColor = SpotNeu;
        }
        lblSpotlightOutputEvent.ForeColor = Color.White;

        try
        {
            picSpotlightOutput.Image?.Dispose();
            picSpotlightOutput.Image = null;
        }
        catch { /* keep */ }

        var url = (p.PhotoUrl ?? "").Trim();
        var personKey = PersonPhotoKey(p);
        if (Uri.TryCreate(url, UriKind.Absolute, out var uri) &&
            (uri.Scheme == Uri.UriSchemeHttp || uri.Scheme == Uri.UriSchemeHttps))
            _ = LoadPhotoAsync(picSpotlightOutput, uri, personKey);
        LayoutSpotlight();
    }

    private void LayoutHeroStrip()
    {
        if (heroPanel == null || lblDate == null || lblClockBig == null || lblClockHint == null) return;
        int x = heroPanel.Padding.Left;
        int y = heroPanel.Padding.Top;
        lblDate.Location = new Point(x, y);
        y = lblDate.Bottom + 4;
        lblClockBig.Location = new Point(x, y);
        y = lblClockBig.Bottom + 6;
        lblClockHint.Location = new Point(x, y);
    }

    private void PositionEmptyHint()
    {
        if (lblEmptyHint == null || pnlQueueScroll == null) return;
        lblEmptyHint.Location = new Point(
            Math.Max(0, (pnlQueueScroll.ClientSize.Width - lblEmptyHint.Width) / 2),
            Math.Max(48, (pnlQueueScroll.ClientSize.Height - lblEmptyHint.Height) / 2));
    }

    private void UpdateEmptyHint()
    {
        if (lblEmptyHint == null) return;
        bool any = flowQueue != null && flowQueue.Controls.Count > 0;
        lblEmptyHint.Visible = !any;
        if (!any) PositionEmptyHint();
    }

    private void UpdateClock()
    {
        if (lblClockBig?.InvokeRequired == true)
        {
            lblClockBig.Invoke(UpdateClock);
            return;
        }
        UpdateClockDate();
    }

    private void UpdateClockDate()
    {
        var n = DateTime.Now;
        if (lblClockBig != null) lblClockBig.Text = n.ToString("h:mm:ss tt", CultureInfo.CurrentCulture);
        if (lblDate != null) lblDate.Text = n.ToString("dddd, MMMM d, yyyy", CultureInfo.CurrentCulture);
        if (lblClockHint != null) lblClockHint.Text = "Tap time is recorded automatically when you scan.";
    }

    private void UpdateGreeting()
    {
        if (lblGreeting?.InvokeRequired == true)
        {
            lblGreeting.Invoke(UpdateGreeting);
            return;
        }
        if (lblGreeting == null) return;
        var hour = DateTime.Now.Hour;
        if (hour < 12) lblGreeting.Text = "Good morning, BCS community";
        else if (hour < 17) lblGreeting.Text = "Good afternoon, BCS community";
        else lblGreeting.Text = "Good evening, BCS community";
    }

    private void MainForm_FormClosing(object? sender, FormClosingEventArgs e)
    {
        _running = false;
        _clockTimer?.Stop();
        _rowCleanupTimer?.Stop();
        _spotlightQueueTimer?.Stop();
        _rowCleanupTimer?.Dispose();
        _spotlightQueueTimer?.Dispose();
        _rowCleanupTimer = null;
        _spotlightQueueTimer = null;

        HttpListener? listenerCopy;
        Thread? threadCopy;
        lock (_listenerLock)
            listenerCopy = _listener;
        threadCopy = _listenerThread;

        try { listenerCopy?.Stop(); }
        catch (Exception) { /* already stopped */ }

        if (threadCopy is { IsAlive: true })
            threadCopy.Join(TimeSpan.FromSeconds(3));

        lock (_listenerLock)
        {
            try { _listener?.Close(); }
            catch (Exception) { }
            _listener = null;
            _listenerThread = null;
        }
    }

    private void StartListener()
    {
        // First try all interfaces for cross-PC webhook calls.
        // If that fails (URLACL/rights), fallback to loopback so the app still runs.
        var listener = new HttpListener();
        listener.Prefixes.Add($"http://+:{_port}/");

        bool started = false;
        try
        {
            listener.Start();
            started = true;
            Console.WriteLine($"[DISPLAY] listening on http://+:{_port}/");
        }
        catch (HttpListenerException ex)
        {
            Console.WriteLine($"[DISPLAY] all-interface bind failed: {ex.Message}");
            try
            {
                listener.Close();
            }
            catch { /* ignore */ }

            listener = new HttpListener();
            listener.Prefixes.Add($"http://127.0.0.1:{_port}/");
            try
            {
                listener.Start();
                started = true;
                Console.WriteLine($"[DISPLAY] fallback listening on http://127.0.0.1:{_port}/");
            }
            catch (HttpListenerException ex2)
            {
                Console.WriteLine($"[DISPLAY] loopback bind failed: {ex2.Message}");
                throw;
            }
        }

        if (!started)
            throw new InvalidOperationException("HTTP listener failed to start.");

        lock (_listenerLock)
        {
            _listener = listener;
            _running = true;
        }
        _listenerThread = new Thread(Listen) { IsBackground = true, Name = "HttpListener-tap" };
        _listenerThread.Start();
    }

    private void Listen()
    {
        while (true)
        {
            HttpListener? listener;
            lock (_listenerLock)
                listener = _listener;

            if (!_running || listener == null)
                break;

            HttpListenerContext? context = null;
            try
            {
                if (!listener.IsListening)
                    break;
                context = listener.GetContext();
            }
            catch (HttpListenerException)
            {
                break;
            }
            catch (ObjectDisposedException)
            {
                break;
            }
            catch (InvalidOperationException)
            {
                break;
            }

            if (context == null)
                continue;

            if (!_running)
            {
                TryAbortContext(context);
                break;
            }

            try
            {
                ProcessRequest(context);
            }
            catch (Exception ex)
            {
                try { Console.WriteLine($"[DISPLAY] ProcessRequest error: {ex}"); } catch { /* */ }
            }
        }
    }

    private static void TryAbortContext(HttpListenerContext context)
    {
        try { context.Response.Abort(); }
        catch (Exception) { }
    }

    private void ProcessRequest(HttpListenerContext context)
    {
        var request = context.Request;
        var response = context.Response;

        var path = request.Url?.AbsolutePath?.TrimEnd('/') ?? "";
        if (request.HttpMethod != "POST" || !string.Equals(path, "/tap", StringComparison.OrdinalIgnoreCase))
        {
            response.StatusCode = 404;
            response.Close();
            return;
        }

        string body;
        using (var reader = new StreamReader(request.InputStream, Encoding.UTF8))
            body = reader.ReadToEnd();

        var jsonOpts = new JsonSerializerOptions { PropertyNameCaseInsensitive = true };
        TapPayload? payload = null;
        try { payload = JsonSerializer.Deserialize<TapPayload>(body, jsonOpts); }
        catch (Exception ex)
        {
            Console.WriteLine($"[DISPLAY] JSON parse failed: {ex.Message}. Body={body}");
        }

        response.StatusCode = 200;
        response.ContentType = "application/json; charset=utf-8";
        var ok = Encoding.UTF8.GetBytes("{\"ok\":true}");
        response.ContentLength64 = ok.Length;
        response.OutputStream.Write(ok, 0, ok.Length);
        response.Close();

        if (payload == null)
        {
            Console.WriteLine($"[DISPLAY] payload was null. Body={body}");
            return;
        }

        // Ignore unknown/unenrolled tags so kiosk UI only shows enrolled people.
        if (!payload.Enrolled)
        {
            var epc = payload.Epc ?? "";
            Console.WriteLine($"[DISPLAY] ignored unenrolled tap epc='{epc}'");
            return;
        }

        Console.WriteLine($"[DISPLAY] tap: name='{payload.StudentName}' id='{payload.StudentId}' event='{payload.Event}'");
        try
        {
            ShowTap(payload);
        }
        catch (Exception ex)
        {
            Console.WriteLine($"[DISPLAY] ShowTap failed: {ex}");
        }
    }

    private void ShowTap(TapPayload p)
    {
        if (flowQueue == null || pnlQueueScroll == null) return;
        if (InvokeRequired)
        {
            BeginInvoke((Action)(() => ShowTap(p)));
            return;
        }

        _tapCount++;
        if (lblTapBadge != null)
            lblTapBadge.Text = $"  ·  {(_tapCount):N0} scan{(_tapCount == 1 ? "" : "s")} today";

        var tapTime = DateTime.Now;
        int scrollW = pnlQueueScroll.ClientSize.Width;
        if (scrollW < 50)
            scrollW = Math.Max(QueueMinContentWidth, ClientSize.Width - 48);
        int innerW = Math.Max(CardMinWidth, scrollW - flowQueue.Padding.Horizontal);

        EnqueueSpotlight(p, tapTime);

        while (flowQueue.Controls.Count >= MaxRows)
        {
            var last = flowQueue.Controls[^1];
            RemoveRow(last);
        }

        var row = new TapCardPanel(p, tapTime)
        {
            Width = innerW,
            Margin = new Padding(0, 0, 0, 12)
        };
        float s = UiScale();
        row.ApplyFonts(
            Math.Max(18f, Math.Min(26f, 21f * s)),
            Math.Max(11f, Math.Min(14f, 12f * s))
        );
        flowQueue.Controls.Add(row);
        _rowExpiresAt[row] = tapTime.AddSeconds(RowVisibleSeconds);

        // Avoid full form relayout on each tap; this keeps scan-to-display responsive.
        flowQueue.PerformLayout();
        tblQueue?.PerformLayout();
        UpdateEmptyHint();
        pnlQueueScroll.ScrollControlIntoView(row);
    }

    private void EnqueueSpotlight(TapPayload p, DateTime tapTime)
    {
        if (InvokeRequired)
        {
            BeginInvoke((Action)(() => EnqueueSpotlight(p, tapTime)));
            return;
        }
        _spotlightQueue.Enqueue((p, tapTime));
        if (_nextSpotlightAt == DateTime.MinValue)
            _nextSpotlightAt = DateTime.Now;
        ProcessSpotlightQueue();
    }

    private void ProcessSpotlightQueue()
    {
        if (InvokeRequired)
        {
            BeginInvoke((Action)ProcessSpotlightQueue);
            return;
        }
        if (_spotlightQueue.Count == 0) return;
        if (DateTime.Now < _nextSpotlightAt) return;

        var next = _spotlightQueue.Dequeue();
        UpdateSpotlight(next.Payload, next.TapTime);
        _nextSpotlightAt = DateTime.Now.AddMilliseconds(SpotlightHoldMs);
    }

    private void CleanupExpiredRows()
    {
        if (InvokeRequired)
        {
            BeginInvoke((Action)CleanupExpiredRows);
            return;
        }
        if (IsDisposed || flowQueue == null) return;
        if (_rowExpiresAt.Count == 0) return;
        var now = DateTime.Now;
        var expired = new List<Control>();
        foreach (var kv in _rowExpiresAt)
        {
            if (kv.Value <= now)
                expired.Add(kv.Key);
        }
        if (expired.Count == 0) return;
        foreach (var c in expired)
            RemoveRow(c);
        UpdateEmptyHint();
    }

    private void RemoveRow(Control row)
    {
        if (flowQueue != null && flowQueue.Controls.Contains(row))
            flowQueue.Controls.Remove(row);
        _rowExpiresAt.Remove(row);
        try { row.Dispose(); } catch { /* ignore */ }
    }

    private static async Task LoadPhotoAsync(PictureBox pic, Uri uri, string? personKey = null)
    {
        try
        {
            byte[] bytes;
            var key = uri.ToString();
            lock (_photoCacheLock)
            {
                if (_photoCache.TryGetValue(key, out var hit) && hit.ExpiresUtc > DateTime.UtcNow)
                {
                    bytes = hit.Bytes;
                }
                else
                {
                    bytes = Array.Empty<byte>();
                }
            }
            if (bytes.Length == 0)
            {
                Exception? lastError = null;
                bytes = Array.Empty<byte>();
                for (int attempt = 0; attempt < 3; attempt++)
                {
                    try
                    {
                        bytes = await _http.GetByteArrayAsync(uri).ConfigureAwait(false);
                        if (bytes.Length > 0) break;
                    }
                    catch (Exception ex)
                    {
                        lastError = ex;
                    }
                    await Task.Delay(180 * (attempt + 1)).ConfigureAwait(false);
                }
                if (bytes.Length == 0)
                {
                    if (lastError != null)
                        Console.WriteLine($"[DISPLAY] photo fetch failed url='{uri}' error='{lastError.Message}'");

                    if (!string.IsNullOrWhiteSpace(personKey))
                    {
                        lock (_photoCacheLock)
                        {
                            if (_personPhotoCache.TryGetValue(personKey, out var hit) && hit.ExpiresUtc > DateTime.UtcNow)
                                bytes = hit.Bytes;
                        }
                    }
                    if (bytes.Length == 0)
                        return;
                }

                lock (_photoCacheLock)
                {
                    _photoCache[key] = (bytes, DateTime.UtcNow.Add(PhotoCacheTtl));
                    if (!string.IsNullOrWhiteSpace(personKey))
                        _personPhotoCache[personKey] = (bytes, DateTime.UtcNow.Add(PhotoCacheTtl));
                    if (_photoCache.Count > 512)
                    {
                        var cutoff = DateTime.UtcNow;
                        var stale = _photoCache.Where(x => x.Value.ExpiresUtc <= cutoff).Select(x => x.Key).ToList();
                        foreach (var k in stale) _photoCache.Remove(k);
                    }
                    if (_personPhotoCache.Count > 2048)
                    {
                        var cutoff = DateTime.UtcNow;
                        var stale = _personPhotoCache.Where(x => x.Value.ExpiresUtc <= cutoff).Select(x => x.Key).ToList();
                        foreach (var k in stale) _personPhotoCache.Remove(k);
                    }
                }
            }
            SetPictureFromBytes(pic, bytes);
        }
        catch { /* placeholder stays */ }
    }

    private static bool TryGetPersonPhotoBytes(string? personKey, out byte[] bytes)
    {
        bytes = Array.Empty<byte>();
        if (string.IsNullOrWhiteSpace(personKey)) return false;
        lock (_photoCacheLock)
        {
            if (_personPhotoCache.TryGetValue(personKey, out var hit) && hit.ExpiresUtc > DateTime.UtcNow)
            {
                bytes = hit.Bytes;
                return bytes.Length > 0;
            }
        }
        return false;
    }

    private static void SetPictureFromBytes(PictureBox pic, byte[] bytes)
    {
        try
        {
            using var ms = new MemoryStream(bytes);
            using var img = Image.FromStream(ms);
            var clone = new Bitmap(img);
            if (pic.IsDisposed) { clone.Dispose(); return; }
            try
            {
                if (!pic.IsDisposed)
                {
                    pic.BeginInvoke(() =>
                    {
                        if (pic.IsDisposed) { clone.Dispose(); return; }
                        try
                        {
                            pic.Image?.Dispose();
                            pic.Image = clone;
                        }
                        catch (Exception ex)
                        {
                            clone.Dispose();
                            try { Console.WriteLine($"[DISPLAY] photo UI: {ex.Message}"); } catch { /* */ }
                        }
                    });
                }
                else
                {
                    clone.Dispose();
                }
            }
            catch
            {
                clone.Dispose();
            }
        }
        catch (Exception ex)
        {
            try { Console.WriteLine($"[DISPLAY] photo decode failed: {ex.Message}"); } catch { /* */ }
        }
    }

    private static string PersonPhotoKey(TapPayload p)
    {
        var sid = (p.StudentId ?? "").Trim();
        if (!string.IsNullOrWhiteSpace(sid))
            return $"sid:{sid.ToUpperInvariant()}";
        var epc = (p.Epc ?? "").Trim();
        if (!string.IsNullOrWhiteSpace(epc))
            return $"epc:{epc.ToUpperInvariant()}";
        return "";
    }

    private void InitializeComponent()
    {
        SuspendLayout();
        BackColor = BgPage;
        Font = new Font("Segoe UI", 10F);
        Size = new Size(1024, 768);
        MinimumSize = new Size(840, 600);
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.None;
        WindowState = FormWindowState.Maximized;

        var pnlHeader = new Panel
        {
            Dock = DockStyle.Top,
            Height = 60,
            BackColor = BgHeader,
            Padding = new Padding(24, 0, 24, 0)
        };
        var lblSchool = new Label
        {
            Text = SchoolName,
            ForeColor = Color.White,
            BackColor = Color.Transparent,
            AutoSize = false,
            Dock = DockStyle.Top,
            Height = 38,
            TextAlign = ContentAlignment.BottomCenter
        };
        var lblHeaderSub = new Label
        {
            Text = "Attendance · live display",
            ForeColor = Color.FromArgb(180, 198, 220),
            BackColor = Color.Transparent,
            AutoSize = false,
            Dock = DockStyle.Fill,
            TextAlign = ContentAlignment.TopCenter
        };
        /* Fill first, then Top, so title sits above subtitle without swallowing space. */
        pnlHeader.Controls.Add(lblHeaderSub);
        pnlHeader.Controls.Add(lblSchool);

        var pnlBottom = new Panel
        {
            Dock = DockStyle.Bottom,
            Height = 48,
            BackColor = BgHeader
        };
        var lblDb = new Label
        {
            Text = "Database",
            ForeColor = Color.FromArgb(220, 230, 245),
            AutoSize = true,
            Location = new Point(24, 14)
        };
        var lblBridge = new Label
        {
            Text = "SerialBridge",
            ForeColor = Color.FromArgb(220, 230, 245),
            AutoSize = true
        };
        pnlBottom.Controls.Add(lblDb);
        pnlBottom.Controls.Add(lblBridge);

        this.pnlHeader = pnlHeader;
        this.lblSchool = lblSchool;
        this.lblHeaderSub = lblHeaderSub;
        this.pnlBottom = pnlBottom;
        this.lblDb = lblDb;
        this.lblBridge = lblBridge;

        tblBody = new TableLayoutPanel
        {
            Dock = DockStyle.Fill,
            BackColor = BgPage,
            ColumnCount = 1,
            RowCount = 3,
            Padding = new Padding(0)
        };
        tblBody.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100f));
        tblBody.RowStyles.Add(new RowStyle(SizeType.Absolute, 120f));
        tblBody.RowStyles.Add(new RowStyle(SizeType.Percent, 100f));
        tblBody.RowStyles.Add(new RowStyle(SizeType.Absolute, 72f));

        heroPanel = new Panel
        {
            Dock = DockStyle.Fill,
            BackColor = BgHero,
            Padding = new Padding(32, 12, 32, 12)
        };
        heroPanel.Paint += (_, e) =>
        {
            using var b = new SolidBrush(BorderSoft);
            e.Graphics.FillRectangle(b, 0, heroPanel!.Height - 1, heroPanel.Width, 1);
        };
        heroPanel.Resize += (_, _) => LayoutHeroStrip();

        lblDate = new Label
        {
            AutoSize = true,
            ForeColor = TextMuted,
            BackColor = Color.Transparent
        };
        lblClockBig = new Label
        {
            AutoSize = true,
            ForeColor = TextPrimary,
            BackColor = Color.Transparent
        };
        lblClockHint = new Label
        {
            AutoSize = true,
            ForeColor = TextSoft,
            BackColor = Color.Transparent
        };
        heroPanel.Controls.Add(lblClockHint);
        heroPanel.Controls.Add(lblClockBig);
        heroPanel.Controls.Add(lblDate);

        pnlQueueScroll = new Panel
        {
            Dock = DockStyle.Fill,
            AutoScroll = true,
            BackColor = BgPage,
            Padding = new Padding(0),
            AutoScrollMargin = new Size(0, 24)
        };

        tblQueue = new TableLayoutPanel
        {
            Dock = DockStyle.Top,
            AutoSize = true,
            AutoSizeMode = AutoSizeMode.GrowOnly,
            BackColor = BgPage,
            ColumnCount = 1,
            RowCount = 3,
            Padding = new Padding(0)
        };
        tblQueue.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100f));
        tblQueue.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        tblQueue.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        tblQueue.RowStyles.Add(new RowStyle(SizeType.AutoSize));

        lblSectionTitle = new Label
        {
            Text = "Recent taps",
            ForeColor = TextPrimary,
            AutoSize = true,
            Dock = DockStyle.Fill,
            TextAlign = ContentAlignment.MiddleLeft,
            BackColor = BgPage,
            Padding = new Padding(28, 12, 28, 4)
        };
        lblSectionSubtitle = new Label
        {
            Text = $"FIFO order · rows clear after ~{RowVisibleSeconds}s (display keeps running)",
            ForeColor = TextMuted,
            AutoSize = true,
            Dock = DockStyle.Fill,
            TextAlign = ContentAlignment.MiddleLeft,
            BackColor = BgPage,
            Padding = new Padding(28, 0, 28, 8)
        };

        flowQueue = new FlowLayoutPanel
        {
            Dock = DockStyle.Fill,
            FlowDirection = FlowDirection.TopDown,
            WrapContents = false,
            AutoSize = true,
            AutoSizeMode = AutoSizeMode.GrowOnly,
            BackColor = BgPage,
            Padding = new Padding(28, 4, 28, 24)
        };

        tblQueue.Controls.Add(lblSectionTitle, 0, 0);
        tblQueue.Controls.Add(lblSectionSubtitle, 0, 1);
        tblQueue.Controls.Add(flowQueue, 0, 2);

        lblEmptyHint = new Label
        {
            Text = "Hold your ID near the reader.\r\nWhen the tag is read, a card will appear here with the student’s name.",
            ForeColor = TextSoft,
            AutoSize = true,
            BackColor = Color.Transparent,
            TextAlign = ContentAlignment.MiddleCenter
        };

        pnlQueueScroll.Controls.Add(tblQueue);
        pnlQueueScroll.Controls.Add(lblEmptyHint);
        lblEmptyHint.BringToFront();

        tblSplit = new TableLayoutPanel
        {
            Dock = DockStyle.Fill,
            BackColor = BgPage,
            ColumnCount = 2,
            RowCount = 1,
            Padding = new Padding(0)
        };
        tblSplit.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50f));
        tblSplit.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50f));
        tblSplit.RowStyles.Add(new RowStyle(SizeType.Percent, 100f));

        pnlSpotlight = new Panel
        {
            Dock = DockStyle.Fill,
            BackColor = BgHero,
            Padding = new Padding(0)
        };
        pnlSpotlight.Paint += (_, e) =>
        {
            using var pen = new Pen(BorderSoft, 1);
            e.Graphics.DrawLine(pen, 0, 1, 0, Math.Max(1, pnlSpotlight!.Height - 1));
        };
        pnlSpotlight.Resize += (_, _) => LayoutSpotlight();

        lblSpotlightKicker = new Label
        {
            Text = "Latest tap",
            ForeColor = TextMuted,
            AutoSize = true,
            BackColor = Color.Transparent
        };
        picSpotlight = new PictureBox
        {
            SizeMode = PictureBoxSizeMode.Zoom,
            BackColor = Color.FromArgb(236, 240, 245),
            BorderStyle = BorderStyle.None
        };
        lblSpotlightName = new Label
        {
            Text = "—",
            ForeColor = TextPrimary,
            AutoSize = false,
            TextAlign = ContentAlignment.TopCenter,
            BackColor = Color.Transparent
        };
        lblSpotlightGrade = new Label
        {
            Text = "Grade —",
            ForeColor = TextMuted,
            AutoSize = false,
            TextAlign = ContentAlignment.TopCenter,
            BackColor = Color.Transparent
        };
        lblSpotlightEvent = new Label
        {
            Text = "—",
            ForeColor = Color.White,
            BackColor = SpotNeu,
            AutoSize = false,
            TextAlign = ContentAlignment.MiddleCenter
        };
        lblSpotlightHint = new Label
        {
            Text = "Recent taps appear on the left.\r\nRows clear automatically after a short time.",
            ForeColor = TextSoft,
            AutoSize = true,
            BackColor = Color.Transparent,
            TextAlign = ContentAlignment.MiddleCenter
        };
        pnlSpotlightOutput = new Panel
        {
            BackColor = Color.Transparent,
            Visible = false
        };
        picSpotlightOutput = new PictureBox
        {
            SizeMode = PictureBoxSizeMode.Zoom,
            BackColor = Color.FromArgb(236, 240, 245),
            BorderStyle = BorderStyle.None
        };
        lblSpotlightOutputName = new Label
        {
            Text = "—",
            ForeColor = TextPrimary,
            AutoSize = false,
            TextAlign = ContentAlignment.TopCenter,
            BackColor = Color.Transparent
        };
        lblSpotlightOutputEvent = new Label
        {
            Text = "—",
            ForeColor = Color.White,
            BackColor = SpotNeu,
            AutoSize = false,
            TextAlign = ContentAlignment.MiddleCenter
        };

        pnlSpotlightOutput.Controls.Add(lblSpotlightOutputEvent);
        pnlSpotlightOutput.Controls.Add(lblSpotlightOutputName);
        pnlSpotlightOutput.Controls.Add(picSpotlightOutput);

        pnlSpotlight.Controls.Add(lblSpotlightEvent);
        pnlSpotlight.Controls.Add(lblSpotlightGrade);
        pnlSpotlight.Controls.Add(lblSpotlightName);
        pnlSpotlight.Controls.Add(picSpotlight);
        pnlSpotlight.Controls.Add(lblSpotlightKicker);
        pnlSpotlight.Controls.Add(lblSpotlightHint);
        pnlSpotlight.Controls.Add(pnlSpotlightOutput);

        picSpotlight.Visible = false;
        lblSpotlightName.Visible = false;
        lblSpotlightGrade.Visible = false;
        lblSpotlightEvent.Visible = false;

        tblSplit.Controls.Add(pnlQueueScroll, 0, 0);
        tblSplit.Controls.Add(pnlSpotlight, 1, 0);

        pnlGreeting = new Panel
        {
            Dock = DockStyle.Fill,
            BackColor = BgStrip,
            Padding = new Padding(28, 10, 28, 10)
        };
        pnlGreeting.Paint += (_, e) =>
        {
            using var b = new SolidBrush(BorderSoft);
            e.Graphics.FillRectangle(b, 0, 0, pnlGreeting!.Width, 1);
        };
        greetFlowHost = new FlowLayoutPanel
        {
            Dock = DockStyle.Fill,
            FlowDirection = FlowDirection.LeftToRight,
            WrapContents = false,
            AutoSize = false,
            BackColor = Color.Transparent
        };
        lblGreeting = new Label
        {
            Text = "Good morning, BCS community",
            ForeColor = TextPrimary,
            AutoSize = true,
            Margin = new Padding(0, 6, 0, 0)
        };
        lblTapBadge = new Label
        {
            Text = "",
            ForeColor = TextMuted,
            AutoSize = true,
            Margin = new Padding(0, 6, 0, 0)
        };
        greetFlowHost.Controls.Add(lblGreeting);
        greetFlowHost.Controls.Add(lblTapBadge);
        pnlGreeting.Controls.Add(greetFlowHost);

        tblBody.Controls.Add(heroPanel, 0, 0);
        tblBody.Controls.Add(tblSplit, 0, 1);
        tblBody.Controls.Add(pnlGreeting, 0, 2);

        Controls.Add(tblBody);
        Controls.Add(pnlHeader);
        Controls.Add(pnlBottom);

        tblBody.Resize += (_, _) => LayoutScalableUi();
        pnlQueueScroll.Resize += (_, _) => { LayoutScalableUi(); PositionEmptyHint(); };
        Load += MainForm_Load;
        FormClosing += MainForm_FormClosing;
        Shown += (_, _) => BeginInvoke(() => { LayoutScalableUi(); UpdateEmptyHint(); });
        ResumeLayout(false);
    }

    private Panel? pnlHeader;
    private Label? lblSchool;
    private Label? lblHeaderSub;
    private Panel? pnlBottom;
    private Label? lblDb;
    private Label? lblBridge;
    private Panel? pnlGreeting;
    private FlowLayoutPanel? greetFlowHost;
    private Label? lblGreeting;
    private Label? lblTapBadge;

    private static string FriendlyName(string? raw)
    {
        if (string.IsNullOrWhiteSpace(raw)) return "—";
        var t = CultureInfo.CurrentCulture.TextInfo.ToTitleCase(raw.Trim().ToLowerInvariant());
        return t;
    }

    private sealed class TapCardPanel : Panel
    {
        private readonly Label _lblName;
        private readonly Label _lblMeta;
        private readonly Label _lblPill;
        private readonly Label _lblTime;

        private static readonly Color InGreen = Color.FromArgb(16, 185, 129);
        private static readonly Color OutRose = Color.FromArgb(244, 63, 94);
        private static readonly Color NeutBlue = Color.FromArgb(59, 130, 246);

        public TapCardPanel(TapPayload p, DateTime tapTime)
        {
            DoubleBuffered = true;
            BackColor = BgCard;
            Padding = new Padding(0);

            _lblName = new Label
            {
                Text = FriendlyName(p.StudentName),
                ForeColor = TextPrimary,
                AutoSize = false,
                BackColor = Color.Transparent,
                TextAlign = ContentAlignment.MiddleLeft
            };

            var id = string.IsNullOrWhiteSpace(p.StudentId) ? "—" : p.StudentId.Trim();
            var grade = string.IsNullOrWhiteSpace(p.StudentGrade) ? null : p.StudentGrade.Trim();
            var role = (p.PersonRole ?? "student").Trim().ToLowerInvariant();
            var roleLabel = role is "teacher" or "staff"
                ? CultureInfo.CurrentCulture.TextInfo.ToTitleCase(role)
                : "Student";
            _lblMeta = new Label
            {
                Text = grade == null ? $"{roleLabel} · ID {id}" : $"{roleLabel} · ID {id}   ·   {grade}",
                ForeColor = TextMuted,
                AutoSize = false,
                BackColor = Color.Transparent,
                TextAlign = ContentAlignment.MiddleLeft
            };

            Color pillBg;
            Color pillFg = Color.White;
            string pillText;
            if (string.Equals(p.Event, "arrived", StringComparison.OrdinalIgnoreCase))
            {
                pillBg = InGreen;
                pillText = "Tap in";
            }
            else if (string.Equals(p.Event, "left", StringComparison.OrdinalIgnoreCase))
            {
                pillBg = OutRose;
                pillText = "Tap out";
            }
            else
            {
                pillBg = NeutBlue;
                pillText = "Recorded";
            }

            _lblPill = new Label
            {
                Text = pillText,
                ForeColor = pillFg,
                BackColor = pillBg,
                AutoSize = false,
                Size = new Size(100, 30),
                TextAlign = ContentAlignment.MiddleCenter,
                Font = new Font("Segoe UI", 10f, FontStyle.Bold)
            };

            _lblTime = new Label
            {
                Text = tapTime.ToString("h:mm:ss tt", CultureInfo.CurrentCulture),
                ForeColor = TextSoft,
                AutoSize = true,
                BackColor = Color.Transparent
            };

            Controls.Add(_lblName);
            Controls.Add(_lblMeta);
            Controls.Add(_lblPill);
            Controls.Add(_lblTime);

            Resize += (_, _) => Reflow();
            Paint += OnCardPaint;

            ApplyFonts(21f, 12f);
        }

        public void ApplyFonts(float namePt, float metaPt)
        {
            _lblName.Font = new Font("Segoe UI", namePt, FontStyle.Bold);
            _lblMeta.Font = new Font("Segoe UI", metaPt, FontStyle.Regular);
            _lblTime.Font = new Font("Segoe UI", metaPt, FontStyle.Regular);
            Reflow();
        }

        private void Reflow()
        {
            int w = Math.Max(CardMinWidth, Math.Max(Width, ClientSize.Width));

            int textX = 20;
            int rightPad = 20;
            int pillW = _lblPill.Width;
            int textMax = Math.Max(120, w - textX - pillW - 24 - rightPad);

            _lblName.Font?.Dispose();
            _lblName.Font = FitFontSingleLine(
                _lblName.Text,
                "Segoe UI",
                FontStyle.Bold,
                21f,
                13f,
                textMax);
            _lblName.AutoEllipsis = true;
            _lblName.TextAlign = ContentAlignment.MiddleLeft;

            _lblName.SetBounds(textX, 20, textMax, Math.Max(28, _lblName.PreferredHeight));
            _lblMeta.SetBounds(textX, _lblName.Bottom + 4, textMax, Math.Max(22, _lblMeta.PreferredHeight));

            _lblPill.Location = new Point(w - rightPad - pillW, 22);
            _lblTime.Location = new Point(w - rightPad - _lblTime.PreferredWidth, _lblPill.Bottom + 6);

            int bodyBottom = _lblMeta.Bottom + 18;
            MinimumSize = new Size(CardMinWidth, Math.Max(92, bodyBottom));
            Height = MinimumSize.Height;
        }

        private void OnCardPaint(object? sender, PaintEventArgs e)
        {
            var g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            int accentW = 5;
            Color accent = _lblPill.BackColor;
            using (var b = new SolidBrush(accent))
                g.FillRectangle(b, 0, 0, accentW, Height);

            using var path = RoundedRect(new Rectangle(0, 0, Width - 1, Height - 1), 10);
            using var border = new Pen(BorderSoft, 1);
            g.DrawPath(border, path);
        }

        private static GraphicsPath RoundedRect(Rectangle b, int r)
        {
            int d = r * 2;
            var path = new GraphicsPath();
            path.AddArc(b.Left, b.Top, d, d, 180, 90);
            path.AddArc(b.Right - d, b.Top, d, d, 270, 90);
            path.AddArc(b.Right - d, b.Bottom - d, d, d, 0, 90);
            path.AddArc(b.Left, b.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }
}
