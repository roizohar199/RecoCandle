using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.ComponentModel.DataAnnotations;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Media;
using NinjaTrader.Cbi;
using NinjaTrader.Data;
using NinjaTrader.Gui;
using NinjaTrader.Gui.Chart;
using NinjaTrader.NinjaScript.DrawingTools;
using Dx = SharpDX.Direct2D1;

namespace NinjaTrader.NinjaScript.Indicators
{
    public class AhtRoiNQTrianglesV11 : Indicator
    {
        private const int PivotStrength = 2;
        private const int MinuteLevelLifetime = 90;
        private const int FiveMinuteLevelLifetime = 300;
        private const long FiveMinuteTicks = 5 * TimeSpan.TicksPerMinute;
        private const float SignalGapPixels = 5f;
        private const float SignalMaxGapPixels = 14f;
        private const float SignalHeightPixels = 13f;
        private const float SignalMaxHalfWidth = 8.5f;
        private const float SignalCompactHeightPixels = 10f;
        private const float SignalCompactHalfWidth = 7f;
        private const float SignalClearancePixels = 1.5f;

        private struct PriceRange
        {
            public long High;
            public long Low;
        }

        private sealed class SwingWindow
        {
            private readonly List<PriceRange> ranges = new List<PriceRange>(2 * PivotStrength + 1);

            public void Clear() { ranges.Clear(); }

            public void Observe(PriceRange range, out long swingHigh, out long swingLow)
            {
                if (ranges.Count == 2 * PivotStrength + 1)
                    ranges.RemoveAt(0);
                ranges.Add(range);
                swingHigh = swingLow = 0;
                if (ranges.Count < 2 * PivotStrength + 1)
                    return;

                PriceRange pivot = ranges[PivotStrength];
                bool isHigh = true, isLow = true;
                for (int i = 0; i < ranges.Count; i++)
                {
                    // Equal extremes can occur on NQ. Use the rightmost one.
                    if (ranges[i].High > pivot.High || (i > PivotStrength && ranges[i].High == pivot.High))
                        isHigh = false;
                    if (ranges[i].Low < pivot.Low || (i > PivotStrength && ranges[i].Low == pivot.Low))
                        isLow = false;
                }
                if (isHigh)
                    swingHigh = pivot.High;
                if (isLow)
                    swingLow = pivot.Low;
            }
        }

        private sealed class RowFlow
        {
            public double Bid;
            public double Ask;
            public bool HasUnclassifiedTrade;
        }

        private sealed class MinuteFlow
        {
            public double Volume;
            public readonly Dictionary<long, RowFlow> Rows = new Dictionary<long, RowFlow>();
        }

        private enum Phase { Idle, Retest, Confirmation }

        private sealed class Setup
        {
            public Phase Phase;
            public int LastAllowedBar;
            public long RejectionExtreme;
            public long Level;
            public DateTime RetestClose;
            public long AbsorptionDelta;
        }

        private enum AbsorptionCheck
        {
            Accepted, NoFlow, NoPriceRow, UnclassifiedRow, WrongDirection, BelowRatio, BelowDelta
        }

        private sealed class ReplayStages
        {
            public int Breaks;
            public int Retests;
            public int Absorptions;
            public int Signals;
        }

        private struct SignalWicks
        {
            public double? LongLow;
            public double? ShortHigh;
        }

        private readonly object flowLock = new object();
        private readonly Dictionary<long, MinuteFlow> liveMinutes = new Dictionary<long, MinuteFlow>();
        private readonly Setup shortSetup = new Setup();
        private readonly Setup longSetup = new Setup();
        private readonly SwingWindow minuteSwings = new SwingWindow();
        private readonly SwingWindow fiveMinuteSwings = new SwingWindow();
        private readonly Dictionary<long, int> supports = new Dictionary<long, int>();
        private readonly Dictionary<long, int> resistances = new Dictionary<long, int>();
        private readonly ReplayStages replayShort = new ReplayStages();
        private readonly ReplayStages replayLong = new ReplayStages();
        private readonly ConcurrentDictionary<int, SignalWicks> signalWicks = new ConcurrentDictionary<int, SignalWicks>();
        private readonly int[] replayRejects = new int[(int)AbsorptionCheck.BelowDelta + 1];
        private int historicalBars;
        private int historicalFlowMatched;
        private int historicalFlowMissing;
        private int historicalVolumeMismatch;
        private long historicalTradeEvents;
        private long historicalFallbackShape;
        private int liveLongSignals;
        private int liveShortSignals;
        private DateTime lastHistoricalLong;
        private DateTime lastHistoricalShort;
        private DateTime lastLiveLong;
        private DateTime lastLiveShort;
        private bool supportedChart;
        private bool automaticShort;
        private bool automaticLong;
        private long shortLevelTick;
        private long longLevelTick;
        private long evaluatedThrough;
        private int lastProcessedBar = -1;
        private long fiveMinuteEnd;
        private int fiveMinuteCount;
        private PriceRange fiveMinuteRange;
        private long drawnShortLevel;
        private long drawnLongLevel;
        private const string SignalPath = "/api/bridge/roi-nq";
        private DateTime liveSince;
        private DateTime nextHeartbeat;
        private TimeZoneInfo chartTimeZone;
        private string activeExpiry;
        private string bridgeKey;
        private HttpClient publisher;
        private CancellationTokenSource stop;

        [Display(Name = "Bridge secret file", GroupName = "AI Human Trader", Order = 1)]
        public string SecretFile { get; set; }

        [Display(Name = "NinjaTrader time zone (blank = automatic)", GroupName = "AI Human Trader", Order = 2)]
        public string MarketTimeZoneId { get; set; }

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name = "AhtRoiNQTrianglesV11";
                Description = "ROI NQ v11. Publishes confirmed live triangles on the one-minute NQ chart to AI Human Trader.";
                SecretFile = @"C:\RecoCandle\ai-human-trader\var\bridge-secret.txt";
                MarketTimeZoneId = "";
                Calculate = Calculate.OnEachTick;
                IsOverlay = true;
                DrawOnPricePanel = true;
                IsSuspendedWhileInactive = false;
                ShortLevel = 0;
                LongLevel = 0;
                AutoShortLevel = true;
                AutoLongLevel = true;
                UseFiveMinuteLevels = true;
                ShowAutomaticLevels = true;
                ShowDiagnostics = true;
                ImbalanceRatioPercent = 100;
                MinimumDeltaContracts = 3;
                LevelToleranceTicks = 1;
                RetestWindowBars = 5;
                ConfirmationWindowBars = 3;
            }
            else if (State == State.DataLoaded)
            {
                supportedChart = BarsPeriod.BarsPeriodType == BarsPeriodType.Minute
                    && BarsPeriod.Value == 1 && BarsPeriod.MarketDataType == MarketDataType.Last
                    && Instrument.MasterInstrument.Name.Equals("NQ", StringComparison.OrdinalIgnoreCase);
                if (supportedChart)
                {
                    shortLevelTick = PriceTick(ShortLevel);
                    longLevelTick = PriceTick(LongLevel);
                    automaticShort = shortLevelTick == 0 && AutoShortLevel;
                    automaticLong = longLevelTick == 0 && AutoLongLevel;
                }
            }
            else if (State == State.Historical && supportedChart && ChartControl != null)
            {
                SetZOrder(-1);
            }
            else if (State == State.Realtime && supportedChart && ChartControl != null)
            {
                liveSince = DateTime.UtcNow;
                try
                {
                    bridgeKey = File.ReadAllText(SecretFile).Trim();
                    if (bridgeKey.Length < 32)
                        throw new InvalidOperationException();
                    chartTimeZone = string.IsNullOrWhiteSpace(MarketTimeZoneId)
                        ? NinjaTrader.Core.Globals.GeneralOptions.TimeZoneInfo
                        : TimeZoneInfo.FindSystemTimeZoneById(MarketTimeZoneId.Trim());
                    activeExpiry = Instrument.Expiry.ToString("yyyy-MM", CultureInfo.InvariantCulture);
                    nextHeartbeat = DateTime.MinValue;
                    stop = new CancellationTokenSource();
                    publisher = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false })
                    {
                        Timeout = TimeSpan.FromSeconds(3)
                    };
                }
                catch (Exception error)
                {
                    Print("ROI NQ publisher unavailable. Check Bridge secret file and chart time zone. " + error.GetType().Name);
                }
            }
            else if (State == State.Terminated)
            {
                if (stop != null) stop.Cancel();
                if (publisher != null) publisher.Dispose();
                publisher = null;
                bridgeKey = null;
            }
        }

        protected override void OnMarketData(MarketDataEventArgs trade)
        {
            if (State == State.Realtime && publisher != null && DateTime.UtcNow >= nextHeartbeat)
            {
                nextHeartbeat = DateTime.UtcNow.AddSeconds(15);
                Publish(null);
            }
            bool historical = State == State.Historical;
            if (!supportedChart || (!automaticShort && !automaticLong && shortLevelTick == 0 && longLevelTick == 0)
                || (State != State.Realtime && IsTickReplays[0] != true)
                || (historical && CurrentBar < 0)
                || trade.MarketDataType != MarketDataType.Last || trade.Volume <= 0)
                return;

            long tradeTime = trade.Time.Ticks;
            // In Tick Replay NinjaTrader builds the bar before replaying its Last callback.
            // Use the actual bar timestamp, including when a boundary trade belongs to that bar.
            long minuteEnd = historical ? Time[0].Ticks
                : tradeTime - tradeTime % TimeSpan.TicksPerMinute + TimeSpan.TicksPerMinute;
            lock (flowLock)
            {
                long tick = PriceTick(trade.Price);
                long bidTick = PriceTick(trade.Bid);
                long askTick = PriceTick(trade.Ask);
                if (historical && ShowDiagnostics)
                {
                    historicalTradeEvents++;
                    if (tick == bidTick && askTick == bidTick + 1)
                        historicalFallbackShape++;
                }
                if (minuteEnd <= evaluatedThrough)
                    return;

                MinuteFlow minute;
                if (!liveMinutes.TryGetValue(minuteEnd, out minute))
                {
                    minute = new MinuteFlow();
                    liveMinutes.Add(minuteEnd, minute);
                }
                minute.Volume += trade.Volume;

                if (!automaticShort && !automaticLong && !NearLevel(tick, shortLevelTick) && !NearLevel(tick, longLevelTick))
                    return;

                RowFlow row;
                if (!minute.Rows.TryGetValue(tick, out row))
                {
                    row = new RowFlow();
                    minute.Rows.Add(tick, row);
                }

                // Use the bid and ask carried on the trade, without estimating its side.
                if (trade.Bid <= 0 || trade.Ask <= trade.Bid)
                    row.HasUnclassifiedTrade = true;
                else if (tick >= askTick)
                    row.Ask += trade.Volume;
                else if (tick <= bidTick)
                    row.Bid += trade.Volume;
                else
                    row.HasUnclassifiedTrade = true;
            }
        }

        protected override void OnBarUpdate()
        {
            if (!supportedChart || BarsInProgress != 0 || CurrentBar < 2)
                return;

            bool tickByTick = State == State.Realtime || IsTickReplays[0] == true;
            int barIndex = CurrentBar - 1;
            if ((tickByTick && !IsFirstTickOfBar) || barIndex <= lastProcessedBar)
                return;
            lastProcessedBar = barIndex;

            long end = Time[1].Ticks;
            MinuteFlow minute = TakeClosedMinute(end);
            bool historical = State == State.Historical;
            bool volumeMismatch = minute != null && Math.Abs(minute.Volume - Volume[1]) > 0.5;
            if (historical && ShowDiagnostics)
            {
                historicalBars++;
                if (minute == null)
                    historicalFlowMissing++;
                else if (volumeMismatch)
                    historicalVolumeMismatch++;
                else
                    historicalFlowMatched++;
            }
            if ((Time[0] - Time[1]).Ticks != TimeSpan.TicksPerMinute)
            {
                ResetStructure();
                UpdateLevelDrawings(0, barIndex);
                UpdateDiagnostics();
                return;
            }

            // A size check catches partial minutes, missing ticks and timestamp mismatches.
            if (volumeMismatch)
                minute = null;

            long close = PriceTick(Close[1]);
            long previousClose = PriceTick(Close[2]);
            long high = PriceTick(High[1]);
            long low = PriceTick(Low[1]);

            if ((Time[1] - Time[2]).Ticks == TimeSpan.TicksPerMinute)
            {
                long shortCandidate = automaticShort ? NearestLevel(supports, -1, previousClose, barIndex) : shortLevelTick;
                long longCandidate = automaticLong ? NearestLevel(resistances, 1, previousClose, barIndex) : longLevelTick;
                if (Evaluate(shortSetup, -1, shortCandidate, barIndex, previousClose, close, high, low, minute,
                    historical && ShowDiagnostics ? replayShort : null))
                    RecordSignal(false, historical, barIndex);
                if (Evaluate(longSetup, 1, longCandidate, barIndex, previousClose, close, high, low, minute,
                    historical && ShowDiagnostics ? replayLong : null))
                    RecordSignal(true, historical, barIndex);
            }
            else
                ResetStructure();

            // A level confirmed by this close is available only to later bars.
            if (automaticShort || automaticLong)
                UpdateStructure(end, barIndex, close, new PriceRange { High = high, Low = low });
            UpdateLevelDrawings(close, barIndex);
            UpdateDiagnostics();
        }

        private void RecordSignal(bool isLong, bool historical, int barIndex)
        {
            SignalWicks wicks;
            signalWicks.TryGetValue(barIndex, out wicks);
            DateTime confirmationTime = Time[1];
            if (isLong)
            {
                wicks.LongLow = Low[1];
                if (historical)
                    lastHistoricalLong = confirmationTime;
                else
                {
                    lastLiveLong = confirmationTime;
                    liveLongSignals++;
                }
            }
            else
            {
                wicks.ShortHigh = High[1];
                if (historical)
                    lastHistoricalShort = confirmationTime;
                else
                {
                    lastLiveShort = confirmationTime;
                    liveShortSignals++;
                }
            }
            signalWicks[barIndex] = wicks;
            // The same callback paints the triangle and publishes its actual evidence.
            // Historical and playback triangles remain visual only.
            if (!historical && State == State.Realtime && publisher != null)
            {
                Setup setup = isLong ? longSetup : shortSetup;
                DateTime retest, confirmed;
                if (!TryUtc(setup.RetestClose, out retest) || !TryUtc(confirmationTime, out confirmed)
                    || confirmed <= liveSince || retest >= confirmed || setup.AbsorptionDelta < 1)
                    return;
                string signal = string.Format(CultureInfo.InvariantCulture,
                    "{{\"side\":\"{0}\",\"level\":{1:R},\"retest_at\":{2},\"absorption_delta\":{3},"
                    + "\"rejection_extreme\":{4:R},\"confirmed_at\":{5},\"confirmation_close\":{6:R}}}",
                    isLong ? "BUY" : "SELL", setup.Level * TickSize, new DateTimeOffset(retest).ToUnixTimeSeconds(),
                    setup.AbsorptionDelta, setup.RejectionExtreme * TickSize, new DateTimeOffset(confirmed).ToUnixTimeSeconds(),
                    Close[1]);
                Publish(signal);
            }
        }

        private bool TryUtc(DateTime barTime, out DateTime utc)
        {
            utc = barTime;
            if (barTime.Kind == DateTimeKind.Utc) return true;
            DateTime local = DateTime.SpecifyKind(barTime, DateTimeKind.Unspecified);
            if (chartTimeZone.IsAmbiguousTime(local) || chartTimeZone.IsInvalidTime(local)) return false;
            utc = TimeZoneInfo.ConvertTimeToUtc(local, chartTimeZone);
            return true;
        }

        private void Publish(string signal)
        {
            if (State != State.Realtime || ChartControl == null || stop == null || stop.IsCancellationRequested)
                return;
            lock (Connection.Connections)
            {
                foreach (Connection connection in Connection.Connections)
                {
                    Provider provider = connection.Options.Provider;
                    if ((provider == Provider.Playback || provider == Provider.Simulator)
                        && connection.PriceStatus != ConnectionStatus.Disconnected)
                        return;
                }
            }
            HttpClient client = publisher;
            string key = bridgeKey;
            if (client == null || key == null) return;
            CancellationToken token = stop.Token;
            string stamp = DateTimeOffset.UtcNow.ToUnixTimeSeconds().ToString(CultureInfo.InvariantCulture);
            string body = "{\"kind\":\"" + (signal == null ? "heartbeat" : "signal")
                + "\",\"instrument\":\"NQ\",\"expiry\":\"" + activeExpiry
                + "\",\"sent_at\":" + stamp + ",\"signal\":" + (signal ?? "null") + "}";
            // Never block the market-data thread or retry an ambiguous dispatch.
            Task.Run(() => SendAsync(client, key, stamp, body, token), token);
        }

        private async Task SendAsync(HttpClient client, string key, string stamp, string body, CancellationToken token)
        {
            try
            {
                token.ThrowIfCancellationRequested();
                string nonce = Guid.NewGuid().ToString("N");
                byte[] message = Encoding.UTF8.GetBytes("POST\n" + SignalPath + "\n" + stamp + "\n" + nonce + "\n" + body);
                using (var signer = new HMACSHA256(Encoding.UTF8.GetBytes(key)))
                using (var request = new HttpRequestMessage(HttpMethod.Post, "http://127.0.0.1:8765" + SignalPath))
                {
                    request.Content = new StringContent(body, Encoding.UTF8, "application/json");
                    request.Headers.Add("X-AHT-Timestamp", stamp);
                    request.Headers.Add("X-AHT-Nonce", nonce);
                    request.Headers.Add("X-AHT-Signature", BitConverter.ToString(signer.ComputeHash(message)).Replace("-", "").ToLowerInvariant());
                    using (HttpResponseMessage response = await client.SendAsync(request, token).ConfigureAwait(false))
                        if (!response.IsSuccessStatusCode)
                            Print("ROI NQ publisher HTTP status " + (int)response.StatusCode);
                }
            }
            catch (Exception error)
            {
                if (!token.IsCancellationRequested)
                    Print("ROI NQ publisher failed. " + error.GetType().Name);
            }
        }

        protected override void OnRender(ChartControl chartControl, ChartScale chartScale)
        {
            base.OnRender(chartControl, chartScale);
            if (ChartBars == null || ChartBars.Bars == null || ChartPanel == null || RenderTarget == null || IsInHitTest || signalWicks.IsEmpty)
                return;

            int lastBar = ChartBars.Bars.Count - 1;
            int firstVisible = Math.Max(0, ChartBars.FromIndex);
            int lastVisible = Math.Min(lastBar, ChartBars.ToIndex);
            float candleHalfWidth = (float)Math.Max(1, chartControl.GetBarPaintWidth(ChartBars)) / 2f;

            using (Dx.Brush longBrush = Brushes.LimeGreen.ToDxBrush(RenderTarget))
            using (Dx.Brush shortBrush = Brushes.Red.ToDxBrush(RenderTarget))
            using (Dx.Brush outline = Brushes.White.ToDxBrush(RenderTarget))
            using (var stroke = new Dx.StrokeStyle(NinjaTrader.Core.Globals.D2DFactory,
                new Dx.StrokeStyleProperties { LineJoin = Dx.LineJoin.Round, MiterLimit = 1f }))
            {
                for (int index = firstVisible; index <= lastVisible; index++)
                {
                    SignalWicks wicks;
                    if (!signalWicks.TryGetValue(index, out wicks))
                        continue;

                    if (wicks.LongLow.HasValue)
                        RenderTriangle(chartControl, chartScale, index, candleHalfWidth, wicks.LongLow.Value, true, longBrush, outline, stroke);
                    if (wicks.ShortHigh.HasValue)
                        RenderTriangle(chartControl, chartScale, index, candleHalfWidth, wicks.ShortHigh.Value, false, shortBrush, outline, stroke);
                }
            }
        }

        private void RenderTriangle(ChartControl chartControl, ChartScale chartScale, int index, float candleHalfWidth,
            double wick, bool isLong, Dx.Brush brush, Dx.Brush outline, Dx.StrokeStyle stroke)
        {
            float x = chartControl.GetXByBarIndex(ChartBars, index);
            float widthAtPanelEdge = Math.Min(x - ChartPanel.X, ChartPanel.X + ChartPanel.W - x) - SignalClearancePixels;
            float maxHalfWidth = Math.Min(SignalMaxHalfWidth, widthAtPanelEdge);
            if (maxHalfWidth < 1f)
                return;

            float wickY = chartScale.GetYByValue(wick);
            float direction = isLong ? 1f : -1f;
            float halfWidth = 0f;
            float tipY = wickY;
            float baseY = wickY;
            float bestArea = 0f;
            for (float gap = SignalGapPixels; gap <= SignalMaxGapPixels; gap += 3f)
            {
                float candidateTip = wickY + direction * gap;
                // Try the compact size too, so added height never costs a marker that still fits.
                for (int size = 0; size < 2; size++)
                {
                    float height = size == 0 ? SignalHeightPixels : SignalCompactHeightPixels;
                    float widthLimit = size == 0 ? maxHalfWidth : Math.Min(maxHalfWidth, SignalCompactHalfWidth);
                    if (widthLimit * height <= bestArea)
                        continue;

                    float candidateBase = candidateTip + direction * height;
                    float top = Math.Min(candidateTip, candidateBase) - SignalClearancePixels;
                    float bottom = Math.Max(candidateTip, candidateBase) + SignalClearancePixels;
                    if (top < ChartPanel.Y || bottom > ChartPanel.Y + ChartPanel.H)
                        continue;

                    float candidateWidth = AvailableHalfWidth(chartControl, chartScale, index, x, top, bottom, widthLimit, candleHalfWidth);
                    float area = candidateWidth * height;
                    if (candidateWidth < 1f || area <= bestArea)
                        continue;

                    bestArea = area;
                    halfWidth = candidateWidth;
                    tipY = candidateTip;
                    baseY = candidateBase;
                }
                if (bestArea >= maxHalfWidth * SignalHeightPixels)
                    break;
            }
            if (halfWidth < 1f)
                return;

            using (var geometry = new Dx.PathGeometry(NinjaTrader.Core.Globals.D2DFactory))
            using (Dx.GeometrySink sink = geometry.Open())
            {
                sink.BeginFigure(new SharpDX.Vector2(x, tipY), Dx.FigureBegin.Filled);
                sink.AddLine(new SharpDX.Vector2(x - halfWidth, baseY));
                sink.AddLine(new SharpDX.Vector2(x + halfWidth, baseY));
                sink.EndFigure(Dx.FigureEnd.Closed);
                sink.Close();
                RenderTarget.FillGeometry(geometry, brush);
                RenderTarget.DrawGeometry(geometry, outline, Math.Min(1.2f, halfWidth / 2f), stroke);
            }
        }

        private float AvailableHalfWidth(ChartControl chartControl, ChartScale chartScale, int index,
            float x, float top, float bottom, float halfWidth, float candleHalfWidth)
        {
            Bars bars = ChartBars.Bars;
            int count = bars.Count;
            float candleClearance = candleHalfWidth + SignalClearancePixels;
            for (int step = -1; step <= 1; step += 2)
            {
                for (int neighbor = index + step; neighbor >= 0 && neighbor < count; neighbor += step)
                {
                    float distance = Math.Abs(chartControl.GetXByBarIndex(ChartBars, neighbor) - x);
                    if (distance >= halfWidth + candleClearance)
                        break;

                    float highY = chartScale.GetYByValue(bars.GetHigh(neighbor));
                    float lowY = chartScale.GetYByValue(bars.GetLow(neighbor));
                    if (highY <= bottom && lowY >= top)
                        halfWidth = Math.Min(halfWidth, distance - candleClearance);
                }
            }
            return halfWidth;
        }

        private void ResetStructure()
        {
            shortSetup.Phase = Phase.Idle;
            longSetup.Phase = Phase.Idle;
            minuteSwings.Clear();
            fiveMinuteSwings.Clear();
            supports.Clear();
            resistances.Clear();
            fiveMinuteEnd = 0;
            fiveMinuteCount = 0;
        }

        private void UpdateStructure(long end, int barIndex, long close, PriceRange range)
        {
            RemoveBrokenOrExpired(supports, -1, close, barIndex);
            RemoveBrokenOrExpired(resistances, 1, close, barIndex);
            ObserveSwings(minuteSwings, range, close, barIndex + MinuteLevelLifetime);

            if (!UseFiveMinuteLevels)
                return;

            // Five-minute bars use five complete, contiguous one-minute bars on the same chart.
            long bucketEnd = end + (FiveMinuteTicks - end % FiveMinuteTicks) % FiveMinuteTicks;
            if (bucketEnd != fiveMinuteEnd)
            {
                fiveMinuteEnd = bucketEnd;
                fiveMinuteCount = 0;
                fiveMinuteRange = range;
            }
            fiveMinuteRange.High = Math.Max(fiveMinuteRange.High, range.High);
            fiveMinuteRange.Low = Math.Min(fiveMinuteRange.Low, range.Low);
            fiveMinuteCount++;
            if (end == bucketEnd && fiveMinuteCount == 5)
                ObserveSwings(fiveMinuteSwings, fiveMinuteRange, close, barIndex + FiveMinuteLevelLifetime);
        }

        private void ObserveSwings(SwingWindow window, PriceRange range, long close, int expiry)
        {
            long swingHigh, swingLow;
            window.Observe(range, out swingHigh, out swingLow);
            if (automaticShort && swingLow > 0 && swingLow <= close)
                RegisterLevel(supports, swingLow, expiry);
            if (automaticLong && swingHigh > 0 && swingHigh >= close)
                RegisterLevel(resistances, swingHigh, expiry);
        }

        private static void RegisterLevel(Dictionary<long, int> levels, long price, int expiry)
        {
            int currentExpiry;
            if (!levels.TryGetValue(price, out currentExpiry) || expiry > currentExpiry)
                levels[price] = expiry;
        }

        private static void RemoveBrokenOrExpired(Dictionary<long, int> levels, int direction, long close, int barIndex)
        {
            List<long> remove = null;
            foreach (KeyValuePair<long, int> level in levels)
            {
                if (direction * (close - level.Key) <= 0 && barIndex <= level.Value)
                    continue;
                if (remove == null)
                    remove = new List<long>();
                remove.Add(level.Key);
            }
            if (remove != null)
                foreach (long price in remove)
                    levels.Remove(price);
        }

        private static long NearestLevel(Dictionary<long, int> levels, int direction, long close, int barIndex)
        {
            long best = 0;
            foreach (KeyValuePair<long, int> level in levels)
            {
                if (level.Value < barIndex || direction * (level.Key - close) < 0)
                    continue;
                if (best == 0 || direction * (level.Key - best) < 0)
                    best = level.Key;
            }
            return best;
        }

        private void UpdateLevelDrawings(long close, int barIndex)
        {
            if (!ShowAutomaticLevels || ChartControl == null || (State == State.Historical && CurrentBar < Bars.Count - 1))
                return;

            if (automaticShort)
                DrawLevel("RoiNQAutoShortLevel", shortSetup.Phase != Phase.Idle ? shortSetup.Level
                    : NearestLevel(supports, -1, close, barIndex + 1), Brushes.DarkOrange, ref drawnShortLevel);
            if (automaticLong)
                DrawLevel("RoiNQAutoLongLevel", longSetup.Phase != Phase.Idle ? longSetup.Level
                    : NearestLevel(resistances, 1, close, barIndex + 1), Brushes.DodgerBlue, ref drawnLongLevel);
        }

        private void DrawLevel(string tag, long level, Brush color, ref long lastDrawn)
        {
            if (level == lastDrawn)
                return;
            if (level == 0)
                RemoveDrawObject(tag);
            else
                Draw.HorizontalLine(this, tag, false, level * TickSize, color, true);
            lastDrawn = level;
        }

        private void UpdateDiagnostics()
        {
            if (!ShowDiagnostics || ChartControl == null || (State == State.Historical && CurrentBar < Bars.Count - 1))
                return;

            long lastTrades, fallbackShape;
            lock (flowLock)
            {
                lastTrades = historicalTradeEvents;
                fallbackShape = historicalFallbackShape;
            }
            string replay = IsTickReplays[0] == true ? "ON" : "OFF";
            string text = "Roi v11 | Tick Replay " + replay + " | Historical Last: " + lastTrades
                + " | Ratio " + ImbalanceRatioPercent + "% | Min delta " + MinimumDeltaContracts
                + "\nHistory bars " + historicalBars + " | tick volume OK " + historicalFlowMatched
                + " | no ticks " + historicalFlowMissing + " | different volume " + historicalVolumeMismatch
                + "\nHistory: Breaks / Retests / Flow passes / Triangles"
                + "\nLong " + FormatStages(replayLong) + "   Short " + FormatStages(replayShort)
                + "\nLast historical LONG: " + FormatSignalTime(lastHistoricalLong)
                + " | SHORT: " + FormatSignalTime(lastHistoricalShort)
                + "\nLast live LONG: " + FormatSignalTime(lastLiveLong)
                + " | SHORT: " + FormatSignalTime(lastLiveShort)
                + "\nRetest rejects: data " + replayRejects[(int)AbsorptionCheck.NoFlow]
                + " | no price row " + replayRejects[(int)AbsorptionCheck.NoPriceRow]
                + " | quote " + replayRejects[(int)AbsorptionCheck.UnclassifiedRow]
                + "\nFlow rejects: wrong direction " + replayRejects[(int)AbsorptionCheck.WrongDirection]
                + " | ratio " + replayRejects[(int)AbsorptionCheck.BelowRatio]
                + " | delta " + replayRejects[(int)AbsorptionCheck.BelowDelta]
                + "\nLive triangles: long " + liveLongSignals + " / short " + liveShortSignals;
            if (lastTrades >= 100 && fallbackShape == lastTrades)
                text += "\nHistorical quotes match NinjaTrader's fallback pattern. Verify the feed.";

            Draw.TextFixed(this, "RoiNQReplayDiagnostics", text, TextPosition.TopLeft);
        }

        private static string FormatStages(ReplayStages stages)
        {
            return stages.Breaks + " / " + stages.Retests + " / " + stages.Absorptions + " / " + stages.Signals;
        }

        private static string FormatSignalTime(DateTime time)
        {
            return time == DateTime.MinValue ? "none" : time.ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture);
        }

        private MinuteFlow TakeClosedMinute(long end)
        {
            lock (flowLock)
            {
                evaluatedThrough = end;
                MinuteFlow minute;
                liveMinutes.TryGetValue(end, out minute);
                var finished = new List<long>();
                foreach (long key in liveMinutes.Keys)
                    if (key <= end)
                        finished.Add(key);
                foreach (long key in finished)
                    liveMinutes.Remove(key);
                return minute;
            }
        }

        private bool Evaluate(Setup setup, int direction, long candidate, int bar, long previousClose,
            long close, long high, long low, MinuteFlow minute, ReplayStages stats)
        {
            if (setup.Phase != Phase.Idle && (direction * (close - setup.Level) < 0 || bar > setup.LastAllowedBar))
                setup.Phase = Phase.Idle;

            if (setup.Phase == Phase.Idle)
            {
                if (candidate != 0 && direction * (close - candidate) > 0 && direction * (previousClose - candidate) <= 0)
                {
                    setup.Phase = Phase.Retest;
                    setup.LastAllowedBar = bar + RetestWindowBars;
                    setup.Level = candidate;
                    if (stats != null)
                        stats.Breaks++;
                }
                return false;
            }

            long level = setup.Level;
            long distance = direction * (close - level);
            if (setup.Phase == Phase.Retest)
            {
                if (distance > 0 && high >= level - LevelToleranceTicks && low <= level + LevelToleranceTicks)
                {
                    long acceptedDelta;
                    AbsorptionCheck check = CheckAbsorption(minute, level, direction, out acceptedDelta);
                    if (stats != null)
                        stats.Retests++;
                    if (check == AbsorptionCheck.Accepted)
                    {
                        setup.Phase = Phase.Confirmation;
                        setup.LastAllowedBar = bar + ConfirmationWindowBars;
                        setup.RejectionExtreme = direction > 0 ? high : low;
                        setup.RetestClose = Time[1];
                        setup.AbsorptionDelta = acceptedDelta;
                        if (stats != null)
                            stats.Absorptions++;
                    }
                    else if (stats != null)
                        replayRejects[(int)check]++;
                }
                return false;
            }

            if (distance > 0 && direction * (close - setup.RejectionExtreme) > 0)
            {
                setup.Phase = Phase.Idle;
                if (stats != null)
                    stats.Signals++;
                return true;
            }
            return false;
        }

        private AbsorptionCheck CheckAbsorption(MinuteFlow minute, long level, int direction, out long acceptedDelta)
        {
            acceptedDelta = 0;
            if (minute == null)
                return AbsorptionCheck.NoFlow;

            double ratio = ImbalanceRatioPercent / 100.0;
            bool hasNearRow = false, hasClassifiedRow = false;
            bool hasDirectionalDelta = false, hasRatioMatch = false;
            foreach (KeyValuePair<long, RowFlow> entry in minute.Rows)
            {
                RowFlow row = entry.Value;
                if (!NearLevel(entry.Key, level))
                    continue;
                hasNearRow = true;
                if (row.HasUnclassifiedTrade)
                    continue;
                hasClassifiedRow = true;

                double aggressor = direction < 0 ? row.Ask : row.Bid;
                double opposite = direction < 0 ? row.Bid : row.Ask;
                double delta = aggressor - opposite;
                if (delta <= 0)
                    continue;
                hasDirectionalDelta = true;
                if (aggressor < ratio * opposite)
                    continue;
                hasRatioMatch = true;
                if (delta >= MinimumDeltaContracts)
                {
                    acceptedDelta = (long)delta;
                    return AbsorptionCheck.Accepted;
                }
            }
            if (!hasNearRow)
                return AbsorptionCheck.NoPriceRow;
            if (!hasClassifiedRow)
                return AbsorptionCheck.UnclassifiedRow;
            if (!hasDirectionalDelta)
                return AbsorptionCheck.WrongDirection;
            return hasRatioMatch ? AbsorptionCheck.BelowDelta : AbsorptionCheck.BelowRatio;
        }

        private long PriceTick(double price)
        {
            return (long)Math.Round(price / TickSize, MidpointRounding.AwayFromZero);
        }

        private bool NearLevel(long tick, long level)
        {
            return level != 0 && Math.Abs(tick - level) <= LevelToleranceTicks;
        }

        [NinjaScriptProperty, Range(0.0, 1000000.0)]
        [Display(Name = "Manual short level", Description = "Use 0 to let Auto short level control this side.", GroupName = "Levels", Order = 1)]
        public double ShortLevel { get; set; }

        [NinjaScriptProperty, Range(0.0, 1000000.0)]
        [Display(Name = "Manual long level", Description = "Use 0 to let Auto long level control this side.", GroupName = "Levels", Order = 2)]
        public double LongLevel { get; set; }

        [Display(Name = "Auto short level", GroupName = "Levels", Order = 3)]
        public bool AutoShortLevel { get; set; }

        [Display(Name = "Auto long level", GroupName = "Levels", Order = 4)]
        public bool AutoLongLevel { get; set; }

        [Display(Name = "Use 5-minute levels", GroupName = "Levels", Order = 5)]
        public bool UseFiveMinuteLevels { get; set; }

        [Display(Name = "Show automatic levels", GroupName = "Levels", Order = 6)]
        public bool ShowAutomaticLevels { get; set; }

        [Display(Name = "Show diagnostics", GroupName = "Diagnostics", Order = 1)]
        public bool ShowDiagnostics { get; set; }

        [NinjaScriptProperty, Range(100, 1000)]
        [Display(Name = "Imbalance ratio (%)", GroupName = "Order flow", Order = 1)]
        public int ImbalanceRatioPercent { get; set; }

        [NinjaScriptProperty, Range(1, 10000)]
        [Display(Name = "Minimum delta (contracts)", GroupName = "Order flow", Order = 2)]
        public int MinimumDeltaContracts { get; set; }

        [NinjaScriptProperty, Range(0, 12)]
        [Display(Name = "Level tolerance (ticks)", GroupName = "Order flow", Order = 3)]
        public int LevelToleranceTicks { get; set; }

        [NinjaScriptProperty, Range(1, 60)]
        [Display(Name = "Retest window (bars)", GroupName = "Timing", Order = 1)]
        public int RetestWindowBars { get; set; }

        [NinjaScriptProperty, Range(1, 60)]
        [Display(Name = "Confirmation window (bars)", GroupName = "Timing", Order = 2)]
        public int ConfirmationWindowBars { get; set; }
    }
}
