using System;
using System.Collections.Generic;
using System.ComponentModel.DataAnnotations;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using NinjaTrader.Cbi;
using NinjaTrader.Data;

namespace NinjaTrader.NinjaScript.Indicators
{
    public class AhtMarketDataBridge : Indicator
    {
        private sealed class PendingEvent
        {
            public DateTime Stamp;
            public string Json;
            public bool QuoteOnly;
        }

        // A single FIFO preserves arrival order. Quote bursts cannot use the trade reserve.
        private readonly Queue<PendingEvent> ticks = new Queue<PendingEvent>();
        private readonly SemaphoreSlim wake = new SemaphoreSlim(0, 1);
        private const string FuturesPath = "/api/bridge/ticks";
        private const string EsPath = "/api/bridge/es";
        private const string HistoryPath = "/api/bridge/history";
        private DateTime nextHistoryRequest;
        private const string EquitiesPath = "/api/feed/equities";
        private static readonly HashSet<string> EquitySymbols = new HashSet<string>(StringComparer.Ordinal)
        { "NVDA", "AAPL", "TSLA", "MSFT", "AMZN", "GOOG", "GOOGL", "META", "MU", "AMD", "AVGO" };
        private CancellationTokenSource stop;
        private TimeZoneInfo marketTimeZone;
        private string contract;
        private string equitySymbol;
        private bool esContext;
        private int queuedBooks;
        private bool gap;
        private bool booksEnabled;
        private DateTime bidAt, askAt, latestAt, sentBookAt;
        private double bid, ask, sentBid, sentAsk;

        [NinjaScriptProperty]
        [Display(Name = "Bridge secret file", Order = 0, GroupName = "AI Human Trader")]
        public string SecretFile { get; set; }

        [NinjaScriptProperty]
        [Display(Name = "NinjaTrader time zone (Windows ID)", Order = 1, GroupName = "AI Human Trader")]
        public string MarketTimeZoneId { get; set; }

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name = "AhtMarketDataBridge";
                Description = "Publishes NQ/MNQ trades and quotes, ES trade context, or Nasdaq equity quotes to the workstation.";
                Calculate = Calculate.OnEachTick;
                IsSuspendedWhileInactive = false;
                IsOverlay = true;
                SecretFile = "";
                MarketTimeZoneId = "UTC";
            }
            else if (State == State.Realtime)
            {
                try
                {
                    string instrument = Instrument.MasterInstrument.Name;
                    bool equity = Instrument.MasterInstrument.InstrumentType == InstrumentType.Stock
                        && EquitySymbols.Contains(instrument);
                    esContext = Instrument.MasterInstrument.InstrumentType == InstrumentType.Future && instrument == "ES";
                    if (!equity && !esContext && instrument != "NQ" && instrument != "MNQ")
                        throw new InvalidOperationException();
                    string secret = File.ReadAllText(SecretFile).Trim();
                    if (secret.Length < 32)
                        throw new InvalidOperationException();
                    marketTimeZone = TimeZoneInfo.FindSystemTimeZoneById(MarketTimeZoneId);
                    equitySymbol = equity ? instrument : null;
                    contract = equity ? null : "{\"instrument\":\"" + instrument + "\",\"contract_expiry\":\""
                        + Instrument.Expiry.ToString("yyyy-MM", CultureInfo.InvariantCulture)
                        + "\",\"tick_size\":" + Number(Instrument.MasterInstrument.TickSize)
                        + ",\"point_value\":" + Number(Instrument.MasterInstrument.PointValue) + "}";
                    lock (ticks)
                    {
                        ticks.Clear();
                        queuedBooks = 0;
                        booksEnabled = false;
                        latestAt = DateTime.MinValue;
                        MarkGap();
                    }
                    stop = new CancellationTokenSource();
                    CancellationToken token = stop.Token;
                    Task.Run(() => SendAsync(secret, token), token);
                }
                catch (Exception exception)
                {
                    Print("AHT bridge initialization failed: " + exception.GetType().Name);
                }
            }
            else if (State == State.Terminated && stop != null)
            {
                stop.Cancel();
            }
        }

        protected override void OnBarUpdate() { }

        // Called only under the FIFO lock. Never carry an opposite side across a reset.
        private void ResetBook()
        {
            bidAt = askAt = sentBookAt = DateTime.MinValue;
            bid = ask = sentBid = sentAsk = 0;
        }

        private void MarkGap()
        {
            gap = true;
            ResetBook();
            if (queuedBooks == 0) return;
            int remaining = ticks.Count;
            while (remaining-- > 0)
            {
                PendingEvent item = ticks.Dequeue();
                if (!item.QuoteOnly) ticks.Enqueue(item);
            }
            queuedBooks = 0;
        }

        private static bool ValidPrice(double price)
        {
            return price > 0 && price <= 10000000 && price * 4 == Math.Truncate(price * 4);
        }

        private static bool Recent(DateTime at, DateTime stamp)
        {
            return at <= stamp && (stamp - at).TotalSeconds < 4;
        }

        private bool UpdateBook(MarketDataEventArgs update, DateTime stamp)
        {
            bool isBid = update.MarketDataType == MarketDataType.Bid;
            double newBid = isBid ? update.Price : update.Bid;
            double newAsk = isBid ? update.Ask : update.Price;
            double opposite = isBid ? update.Ask : update.Bid;
            if (!ValidPrice(update.Price) || (opposite != 0 && !ValidPrice(opposite)))
            {
                ResetBook();
                return false;
            }
            // A provider can omit the other side. Do not advance its timestamp on reuse.
            if (ValidPrice(newBid)) { bid = newBid; bidAt = stamp; }
            if (ValidPrice(newAsk)) { ask = newAsk; askAt = stamp; }
            if (!Recent(bidAt, stamp) || !Recent(askAt, stamp)) return false;
            if (bid > ask)
            {
                ResetBook();
                return false;
            }
            // Suppress only repeated identical books. Always retain actual price changes.
            if (bid == sentBid && ask == sentAsk && (stamp - sentBookAt).TotalMilliseconds < 100)
                return false;
            sentBid = bid;
            sentAsk = ask;
            sentBookAt = stamp;
            return true;
        }

        protected override void OnMarketData(MarketDataEventArgs update)
        {
            if (State != State.Realtime || stop == null) return;
            if (update.IsReset)
            {
                lock (ticks) MarkGap();
                return;
            }
            bool book = update.MarketDataType == MarketDataType.Bid || update.MarketDataType == MarketDataType.Ask;
            if (book && (equitySymbol != null || esContext)) return;
            if (!book && (update.MarketDataType != MarketDataType.Last || update.Volume <= 0)) return;
            bool hasQuote = update.Bid <= update.Ask && update.Bid > 0;
            if (equitySymbol != null && !hasQuote)
                return;
            DateTime stamp = update.Time;
            if (stamp.Kind != DateTimeKind.Utc)
            {
                stamp = DateTime.SpecifyKind(stamp, DateTimeKind.Unspecified);
                if (marketTimeZone.IsInvalidTime(stamp) || marketTimeZone.IsAmbiguousTime(stamp))
                {
                    lock (ticks) MarkGap();
                    return;
                }
                stamp = TimeZoneInfo.ConvertTimeToUtc(stamp, marketTimeZone);
            }
            double age = (DateTime.UtcNow - stamp).TotalSeconds;
            if (book && (age < -1 || age >= 4)) return;
            if (Math.Abs(age) > 30)
            {
                lock (ticks) MarkGap();
                return;
            }
            lock (ticks)
            {
                string content;
                if (book)
                {
                    if (!booksEnabled || stamp < latestAt) return;
                    latestAt = stamp;
                    if (!UpdateBook(update, stamp)) return;
                    if (queuedBooks >= 256)
                    {
                        MarkGap();
                        return;
                    }
                    queuedBooks++;
                    content = ",\"quote_only\":true,\"bid\":" + Number(bid) + ",\"ask\":" + Number(ask);
                    // Preserve the original age of a cached side at the receiver too.
                    if (bidAt < stamp)
                        content += ",\"bid_at\":\"" + bidAt.ToString("o", CultureInfo.InvariantCulture) + "\"";
                    if (askAt < stamp)
                        content += ",\"ask_at\":\"" + askAt.ToString("o", CultureInfo.InvariantCulture) + "\"";
                }
                else
                {
                    if (ticks.Count - queuedBooks >= 1024)
                    {
                        MarkGap();
                        return;
                    }
                    if (equitySymbol == null && !esContext && stamp >= latestAt)
                    {
                        if (hasQuote && ValidPrice(update.Bid) && ValidPrice(update.Ask))
                        {
                            bid = update.Bid;
                            ask = update.Ask;
                            bidAt = askAt = stamp;
                            sentBid = bid;
                            sentAsk = ask;
                            sentBookAt = stamp;
                        }
                        else ResetBook();
                    }
                    string quote = hasQuote && !esContext
                        ? ",\"bid\":" + Number(update.Bid) + ",\"ask\":" + Number(update.Ask) : "";
                    string trade = equitySymbol == null ? ",\"last\":" + Number(update.Price) + ",\"volume\":"
                        + update.Volume.ToString(CultureInfo.InvariantCulture) : "";
                    content = quote + trade;
                }
                if (stamp > latestAt) latestAt = stamp;
                ticks.Enqueue(new PendingEvent { Stamp = stamp, QuoteOnly = book,
                    Json = "{\"timestamp\":\"" + stamp.ToString("o", CultureInfo.InvariantCulture) + "\"" + content + "}" });
            }
            try { wake.Release(); }
            catch (SemaphoreFullException) { }
        }

        private static HttpRequestMessage SignedPost(string path, string body, HMACSHA256 signer)
        {
            string stamp = DateTimeOffset.UtcNow.ToUnixTimeSeconds().ToString(CultureInfo.InvariantCulture);
            string nonce = Guid.NewGuid().ToString("N");
            byte[] message = Encoding.UTF8.GetBytes("POST\n" + path + "\n" + stamp + "\n" + nonce + "\n" + body);
            string digest = BitConverter.ToString(signer.ComputeHash(message)).Replace("-", "").ToLowerInvariant();
            var request = new HttpRequestMessage(HttpMethod.Post, "http://127.0.0.1:8765" + path);
            request.Content = new StringContent(body, Encoding.UTF8, "application/json");
            request.Headers.Add("X-AHT-Timestamp", stamp);
            request.Headers.Add("X-AHT-Nonce", nonce);
            request.Headers.Add("X-AHT-Signature", digest);
            return request;
        }

        // Read the chart only on a NinjaScript callback. NT minute timestamps are CLOSE times.
        // Never include CurrentBar, a transformed chart, an equity or a Bid/Ask chart.
        private string ChartMinutes(string requestId, long cutoff)
        {
            if (State != State.Realtime || contract == null || HasSyntheticConnection()
                || BarsPeriod.BarsPeriodType != BarsPeriodType.Minute || BarsPeriod.Value != 1
                || BarsPeriod.MarketDataType != MarketDataType.Last)
                return null;

            var minutes = new List<string>(720);
            long nextOpen = cutoff;
            for (int i = Math.Min(CurrentBar, Bars.Count - 1) - 1; i >= 0 && minutes.Count < 720; i--)
            {
                DateTime close = Bars.GetTime(i);
                if (close.Kind != DateTimeKind.Utc)
                {
                    close = DateTime.SpecifyKind(close, DateTimeKind.Unspecified);
                    if (marketTimeZone.IsInvalidTime(close) || marketTimeZone.IsAmbiguousTime(close)) continue;
                    close = TimeZoneInfo.ConvertTimeToUtc(close, marketTimeZone);
                }
                long end = new DateTimeOffset(close).ToUnixTimeSeconds();
                if (end - 60 < cutoff - 7 * 24 * 3600) break;
                if (end > nextOpen || close.Ticks % TimeSpan.TicksPerMinute != 0 || close > DateTime.UtcNow)
                    continue;
                double open = Bars.GetOpen(i), high = Bars.GetHigh(i), low = Bars.GetLow(i), last = Bars.GetClose(i);
                long volume = Bars.GetVolume(i);
                if (!ValidPrice(open) || !ValidPrice(high) || !ValidPrice(low) || !ValidPrice(last)
                    || low > Math.Min(open, last) || high < Math.Max(open, last) || volume <= 0)
                    continue;
                nextOpen = end - 60;
                minutes.Add("{\"time\":" + nextOpen.ToString(CultureInfo.InvariantCulture)
                    + ",\"open\":" + Number(open) + ",\"high\":" + Number(high)
                    + ",\"low\":" + Number(low) + ",\"close\":" + Number(last)
                    + ",\"volume\":" + volume.ToString(CultureInfo.InvariantCulture) + "}");
            }
            if (minutes.Count == 0) return null;
            minutes.Reverse();
            return "{\"contract\":" + contract + ",\"request_id\":\"" + requestId
                + "\",\"minutes\":[" + string.Join(",", minutes) + "]}";
        }

        // A server restart or continuity reset creates a new request id. History uses an
        // independent HTTP connection and signer, and cannot reset or delay the live batch.
        private void RequestHistory(HttpResponseMessage response, string secret, CancellationToken token)
        {
            try
            {
                IEnumerable<string> values;
                if (DateTime.UtcNow < nextHistoryRequest || !response.Headers.TryGetValues("X-AHT-History", out values))
                    return;
                string requestId = string.Join(",", values);
                Guid stream;
                long cutoff;
                if (requestId.Length != 43 || requestId[32] != '.' || !Guid.TryParseExact(requestId.Substring(0, 32), "N", out stream)
                    || !long.TryParse(requestId.Substring(33), NumberStyles.None, CultureInfo.InvariantCulture, out cutoff)
                    || cutoff % 60 != 0)
                    return;
                nextHistoryRequest = DateTime.UtcNow.AddSeconds(10);
                TriggerCustomEvent(unused =>
                {
                    if (token.IsCancellationRequested) return;
                    try
                    {
                        string body = ChartMinutes(requestId, cutoff);
                        if (body != null)
                            Task.Run(() => PostHistoryAsync(body, secret, token), token);
                    }
                    catch (Exception e)
                    {
                        Print("AHT history chart unavailable: " + e.GetType().Name);
                    }
                }, null);
            }
            catch (Exception e)
            {
                if (!token.IsCancellationRequested) Print("AHT history request failed: " + e.GetType().Name);
            }
        }

        private async Task PostHistoryAsync(string body, string secret, CancellationToken token)
        {
            try
            {
                using (var client = new HttpClient(new HttpClientHandler { UseProxy = false }))
                using (var signer = new HMACSHA256(Encoding.UTF8.GetBytes(secret)))
                using (var request = SignedPost(HistoryPath, body, signer))
                {
                    client.Timeout = TimeSpan.FromSeconds(3);
                    using (HttpResponseMessage response = await client.SendAsync(request, token).ConfigureAwait(false))
                        response.EnsureSuccessStatusCode();
                }
            }
            catch (Exception e)
            {
                if (!token.IsCancellationRequested) Print("AHT history upload failed: " + e.GetType().Name);
            }
        }

        private async Task PostBatchAsync(HttpClient client, HMACSHA256 signer, string secret, List<PendingEvent> batch,
            bool discontinuity, CancellationToken token)
        {
            string bridgePath = esContext ? EsPath : equitySymbol == null ? FuturesPath : EquitiesPath;
            while (batch.Count > 0)
            {
                string body = equitySymbol == null
                    ? "{\"contract\":" + contract + ",\"continuity_lost\":"
                        + (discontinuity ? "true" : "false") + ",\"ticks\":["
                        + string.Join(",", batch.ConvertAll(item => item.Json)) + "]}"
                    : "{\"quotes\":{\"" + equitySymbol + "\":" + batch[batch.Count - 1].Json + "}}";
                using (var request = SignedPost(bridgePath, body, signer))
                {
                    if (equitySymbol == null && !esContext) request.Headers.Add("X-AHT-Book", "1");
                    using (HttpResponseMessage response = await client.SendAsync(request, token).ConfigureAwait(false))
                    {
                        // 422 is a pre-ingestion schema rejection. Never retry on ambiguous delivery.
                        if ((int)response.StatusCode == 422 && batch.RemoveAll(item => item.QuoteOnly) > 0)
                        {
                            lock (ticks)
                            {
                                booksEnabled = false;
                                MarkGap();
                                gap = batch.Count == 0;
                            }
                            discontinuity = true;
                            continue;
                        }
                        response.EnsureSuccessStatusCode();
                        if (equitySymbol == null && !esContext)
                        {
                            IEnumerable<string> versions;
                            bool supported = response.Headers.TryGetValues("X-AHT-Book", out versions)
                                && string.Join(",", versions) == "1";
                            lock (ticks)
                            {
                                if (!supported && booksEnabled) MarkGap();
                                booksEnabled = supported;
                            }
                            RequestHistory(response, secret, token);
                        }
                        return;
                    }
                }
            }
        }

        private async Task SendAsync(string secret, CancellationToken token)
        {
            using (var client = new HttpClient(new HttpClientHandler { UseProxy = false }))
            using (var signer = new HMACSHA256(Encoding.UTF8.GetBytes(secret)))
            {
                client.Timeout = TimeSpan.FromSeconds(2);
                long lastWarning = 0;
                bool offlineFeedReported = false;
                try
                {
                    while (!token.IsCancellationRequested)
                    {
                        await wake.WaitAsync(token).ConfigureAwait(false);
                        await Task.Delay(esContext ? 100 : 35, token).ConfigureAwait(false);
                        var batch = new List<PendingEvent>(256);
                        bool discontinuity;
                        lock (ticks)
                        {
                            // A delayed trade can follow a newer quote. Keep its real time
                            // and start a new ordered batch, never relabel it as a later fill.
                            while (batch.Count < 256 && ticks.Count != 0)
                            {
                                if (batch.Count > 0 && ticks.Peek().Stamp < batch[batch.Count - 1].Stamp) break;
                                PendingEvent item = ticks.Dequeue();
                                if (item.QuoteOnly) queuedBooks--;
                                batch.Add(item);
                            }
                            if (ticks.Count != 0)
                            {
                                try { wake.Release(); }
                                catch (SemaphoreFullException) { }
                            }
                            if (batch.Count == 0) continue;
                            discontinuity = gap;
                            gap = false;
                        }
                        if (HasSyntheticConnection())
                        {
                            lock (ticks) MarkGap();
                            if (!offlineFeedReported)
                                Print("AHT bridge skips Playback and Simulated Data Feed. Use project replay for historical ticks.");
                            offlineFeedReported = true;
                            continue;
                        }
                        offlineFeedReported = false;
                        long now = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
                        bool failed = false;
                        try
                        {
                            await PostBatchAsync(client, signer, secret, batch, discontinuity, token).ConfigureAwait(false);
                        }
                        catch (Exception exception)
                        {
                            if (token.IsCancellationRequested) return;
                            failed = true;
                            lock (ticks)
                            {
                                booksEnabled = false;
                                MarkGap();
                            }
                            if (now - lastWarning >= 10)
                            {
                                lastWarning = now;
                                Print("AHT bridge batch was dropped: " + exception.GetType().Name);
                            }
                        }
                        if (failed) await Task.Delay(250, token).ConfigureAwait(false);
                    }
                }
                catch (OperationCanceledException)
                {
                    if (!token.IsCancellationRequested) throw;
                }
            }
        }

        private static bool HasSyntheticConnection()
        {
            lock (Connection.Connections)
            {
                foreach (Connection connection in Connection.Connections)
                {
                    Provider provider = connection.Options.Provider;
                    if ((provider == Provider.Playback || provider == Provider.Simulator)
                        && connection.PriceStatus != ConnectionStatus.Disconnected)
                        return true;
                }
            }
            return false;
        }

        private static string Number(double value)
        {
            return value.ToString("R", CultureInfo.InvariantCulture);
        }
    }
}
