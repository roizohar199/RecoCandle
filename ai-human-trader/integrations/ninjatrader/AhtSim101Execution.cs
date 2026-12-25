using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.ComponentModel.DataAnnotations;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Threading;
using NinjaTrader.Cbi;
using NinjaTrader.Data;

namespace NinjaTrader.NinjaScript.Indicators
{
    public class AhtSim101Execution : Indicator
    {
        private const string Path = "/api/bridge/ninjatrader/orders";
        private const int BracketTicks = 30;
        private const string BracketMode = "shared_average";
        private Account account;
        private Instrument executionInstrument;
        private Dispatcher dispatcher;
        private CancellationTokenSource cancellation;
        private string session, expiry, selectedAccount;
        private int selectedQuantity;
        private volatile bool retiring;
        private readonly HashSet<string> consumed = new HashSet<string>(StringComparer.Ordinal);
        private readonly JavaScriptSerializer serializer = new JavaScriptSerializer();
        private Trade trade;
        private object commandReceipt;
        private readonly object quoteLock = new object();
        private double bid, ask;
        private DateTime bidAt, askAt;

        public sealed class Command
        {
            public string id { get; set; }
            public string session { get; set; }
            public string account { get; set; }
            public string side { get; set; }
            public int quantity { get; set; }
            public long expires_ms { get; set; }
            public string bracket_mode { get; set; }
        }

        public sealed class Reply
        {
            public Command command { get; set; }
        }

        private sealed class Fill
        {
            public string order_id { get; set; }
            public double price { get; set; }
            public string time { get; set; }
            public string callback_at { get; set; }
            public double? commission_per_contract { get; set; }
        }

        private sealed class Bracket
        {
            public string ExitKind;
            public Fill EntryFill, ExitFill;
        }

        private sealed class Trade
        {
            public string Id;
            public Order Entry, Stop, Target;
            public bool StopChanging, TargetChanging, EntryCancelRequested;
            public int StopRequestedQuantity, TargetRequestedQuantity;
            public double StopRequestedPrice, TargetRequestedPrice;
            public int ConfirmedEntryQuantity;
            public bool Rejected, Failed;
            public DateTime ExitAt;
            public object Submission;
            public readonly List<Bracket> Brackets = new List<Bracket>();
            public readonly HashSet<string> Executions = new HashSet<string>(StringComparer.Ordinal);
        }

        [NinjaScriptProperty]
        [Display(Name = "Bridge secret file", Order = 0, GroupName = "AI Human Trader")]
        public string SecretFile { get; set; }

        [NinjaScriptProperty]
        [TypeConverter(typeof(AhtExecutionAccountConverter))]
        [Display(Name = "Execution account", Order = 1, GroupName = "AI Human Trader")]
        public string ExecutionAccount { get; set; }

        [NinjaScriptProperty]
        [Range(1, 5)]
        [Display(Name = "Execution quantity", Order = 2, GroupName = "AI Human Trader")]
        public int ExecutionQuantity { get; set; }

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name = "AhtSim101Execution";
                Description = "Executes 1–5 NQ contracts with one 30/30 bracket at the average entry price.";
                IsOverlay = true;
                IsSuspendedWhileInactive = false;
                SecretFile = "";
                ExecutionAccount = "Sim101";
                ExecutionQuantity = 1;
            }
            else if ((State == State.Historical || State == State.Realtime) && ChartControl != null && cancellation == null)
            {
                StartBridge();
            }
            else if (State == State.Terminated)
            {
                retiring = true;
                if (dispatcher != null)
                    dispatcher.BeginInvoke(new Action(() => { if (trade == null) StopIfIdle(); }));
            }
        }

        protected override void OnBarUpdate() { }

        protected override void OnMarketData(MarketDataEventArgs update)
        {
            if (State != State.Realtime || update.Price <= 0 || double.IsNaN(update.Price)
                || double.IsInfinity(update.Price))
                return;
            DateTime now = DateTime.UtcNow;
            lock (quoteLock)
            {
                if (update.MarketDataType == MarketDataType.Bid)
                {
                    bid = update.Price;
                    bidAt = now;
                }
                else if (update.MarketDataType == MarketDataType.Ask)
                {
                    ask = update.Price;
                    askAt = now;
                }
            }
        }

        private object SubmissionSnapshot()
        {
            lock (quoteLock)
            {
                DateTime now = DateTime.UtcNow;
                DateTime oldest = bidAt < askAt ? bidAt : askAt;
                bool fresh = bid > 0 && ask >= bid && oldest <= now
                    && now - oldest <= TimeSpan.FromSeconds(4);
                return new { at = now.ToString("o", CultureInfo.InvariantCulture),
                    bid = fresh ? (double?)bid : null, ask = fresh ? (double?)ask : null,
                    quote_at = fresh ? oldest.ToString("o", CultureInfo.InvariantCulture) : null };
            }
        }

        private void StartBridge()
        {
            try
            {
                if (Instrument.MasterInstrument.Name != "NQ" || TickSize != .25)
                    return;
                string secret = File.ReadAllText(SecretFile).Trim();
                if (secret.Length < 32)
                    throw new InvalidDataException();
                selectedAccount = (ExecutionAccount ?? "").Trim();
                selectedQuantity = ExecutionQuantity;
                if (selectedAccount.Length == 0 || selectedAccount.Length > 128 || selectedAccount.Any(char.IsControl)
                    || selectedQuantity < 1 || selectedQuantity > 5)
                    throw new InvalidOperationException();
                dispatcher = Application.Current.Dispatcher;
                executionInstrument = Instrument;
                expiry = executionInstrument.Expiry.ToString("yyyy-MM", CultureInfo.InvariantCulture);
                session = Guid.NewGuid().ToString("N");
                cancellation = new CancellationTokenSource();
                CancellationToken token = cancellation.Token;
                Task.Run(() => PollAsync(secret, token), token);
            }
            catch (Exception error)
            {
                Print("AHT execution bridge could not start: " + error.GetType().Name);
            }
        }

        private void StopIfIdle()
        {
            // Keep observing an already handed-off entry after the chart is changed or closed.
            // Release the old account only after its order lifecycle is over or no order was submitted.
            if (!retiring || cancellation == null || (trade != null && !Done(account != null && Flat())))
                return;
            cancellation.Cancel();
            if (account != null)
            {
                account.ExecutionUpdate -= ExecutionUpdated;
                account.OrderUpdate -= OrderUpdated;
            }
        }

        private static bool OrderConnectionReady(Account candidate)
        {
            return candidate != null && (candidate.Name == "Sim101" || (candidate.Connection != null
                && candidate.Connection.Status == ConnectionStatus.Connected));
        }

        private bool AccountReady()
        {
            if (retiring || State != State.Realtime || selectedAccount != (ExecutionAccount ?? "").Trim()
                || selectedQuantity != ExecutionQuantity)
                return false;
            Account match;
            lock (Account.All)
            {
                Account[] candidates = Account.All.Where(item => item.Name == selectedAccount).Take(2).ToArray();
                if (candidates.Length != 1)
                    return false;
                match = candidates[0];
            }
            if (!OrderConnectionReady(match))
                return false;
            if (account == null)
            {
                account = match;
                account.ExecutionUpdate += ExecutionUpdated;
                account.OrderUpdate += OrderUpdated;
            }
            return ReferenceEquals(account, match);
        }

        private static bool Terminal(Order order)
        {
            return order == null || order.OrderState == OrderState.Filled || order.OrderState == OrderState.Cancelled
                || order.OrderState == OrderState.Rejected;
        }

        private static bool Working(Order order)
        {
            return order != null && (order.OrderState == OrderState.Working || order.OrderState == OrderState.Accepted
                || order.OrderState == OrderState.PartFilled);
        }

        private bool Flat()
        {
            lock (account.Positions)
                if (account.Positions.Any(position => position.MarketPosition != MarketPosition.Flat))
                    return false;
            lock (account.Orders)
                return account.Orders.All(Terminal);
        }

        private bool Done(bool flat)
        {
            return trade == null || (flat && (trade.Rejected || (trade.Brackets.Count > 0 && Terminal(trade.Entry)
                && trade.Brackets.Count == trade.Entry.Filled
                && trade.Brackets.All(leg => leg.ExitFill != null) && Terminal(trade.Stop) && Terminal(trade.Target)
                && DateTime.UtcNow - trade.ExitAt >= TimeSpan.FromMilliseconds(250))));
        }

        private string Snapshot()
        {
            bool ready = AccountReady();
            bool flat = (ready || (retiring && OrderConnectionReady(account))) && Flat();
            object current = null;
            if (trade != null)
            {
                if (!trade.Rejected && trade.Brackets.Count == 0 && trade.Entry != null && trade.Entry.Filled == 0
                    && (trade.Entry.OrderState == OrderState.Rejected || trade.Entry.OrderState == OrderState.Cancelled))
                {
                    trade.Rejected = true;
                    RecordCommand(trade.Id, trade.Entry.OrderState == OrderState.Rejected
                        ? "entry_rejected" : "entry_cancelled");
                }
                bool closed = trade.Brackets.Count > 0 && Done(flat);
                int open = trade.Brackets.Count(leg => leg.ExitFill == null);
                bool protectedPosition = open > 0 && SharedBracketMatches(open);
                bool rejectedBracket = open > 0 && (Terminal(trade.Stop) || Terminal(trade.Target));
                bool protectionConfirmed = protectedPosition || closed
                    && (trade.ConfirmedEntryQuantity == trade.Brackets.Count || SharedPairCompleted());
                string state = closed ? "closed" : trade.Rejected ? "rejected"
                    : trade.Failed || rejectedBracket ? "error" : protectedPosition ? "protected" : "submitted";
                current = new { id = trade.Id, state, failed = trade.Failed, submission = trade.Submission,
                    bracket_mode = BracketMode,
                    legs = trade.Brackets.Select(leg => new {
                        fill = leg.EntryFill,
                        stop_id = trade.Stop == null ? null : trade.Stop.OrderId,
                        target_id = trade.Target == null ? null : trade.Target.OrderId,
                        stop = trade.Stop == null ? (double?)null : trade.Stop.StopPrice,
                        target = trade.Target == null ? (double?)null : trade.Target.LimitPrice,
                        exit = leg.ExitFill, exit_kind = leg.ExitKind,
                        protection_confirmed = protectionConfirmed
                    }).ToArray() };
            }
            return serializer.Serialize(new { session, account = selectedAccount, instrument = "NQ", expiry,
                quantity = selectedQuantity, bracket_mode = BracketMode, ready, flat = flat && Done(flat),
                trade = current, command_receipt = commandReceipt });
        }

        private bool SharedPairCompleted()
        {
            if (trade.Stop == null || trade.Target == null)
                return false;
            int filled = trade.Brackets.Count;
            return trade.Stop.Quantity == filled && trade.Target.Quantity == filled
                && ((trade.Stop.Filled == filled && trade.Target.OrderState == OrderState.Cancelled)
                    || (trade.Target.Filled == filled && trade.Stop.OrderState == OrderState.Cancelled));
        }

        private void SharedPrices(out double stop, out double target)
        {
            bool buy = trade.Entry.OrderAction == OrderAction.Buy;
            double tick = executionInstrument.MasterInstrument.TickSize;
            double averageTicks = trade.Brackets.Average(leg => leg.EntryFill.price / tick);
            // A half-tick tie selects the anchor with the tighter stop.
            double anchor = buy ? Math.Floor(averageTicks + 0.5) : Math.Ceiling(averageTicks - 0.5);
            int direction = buy ? 1 : -1;
            stop = (anchor - direction * BracketTicks) * tick;
            target = (anchor + direction * BracketTicks) * tick;
        }

        private bool SharedBracketMatches(int open)
        {
            if (!Working(trade.Stop) || !Working(trade.Target) || trade.StopChanging || trade.TargetChanging)
                return false;
            double stop, target;
            SharedPrices(out stop, out target);
            bool matches = trade.Stop.Quantity - trade.Stop.Filled == open
                && trade.Target.Quantity - trade.Target.Filled == open
                && trade.Stop.StopPrice == stop && trade.Target.LimitPrice == target;
            if (matches && trade.Stop.Filled == trade.Brackets.Count(leg => leg.ExitKind == "Stop Loss")
                && trade.Target.Filled == trade.Brackets.Count(leg => leg.ExitKind == "Take Profit"))
                trade.ConfirmedEntryQuantity = trade.Brackets.Count;
            return matches;
        }

        private static string Signature(string secret, string message)
        {
            using (var hash = new HMACSHA256(Encoding.UTF8.GetBytes(secret)))
                return BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(message)))
                    .Replace("-", "").ToLowerInvariant();
        }

        private static bool MatchesSignature(string given, string expected)
        {
            if (given == null || given.Length != expected.Length)
                return false;
            int mismatch = 0;
            for (int i = 0; i < expected.Length; i++)
                mismatch |= given[i] ^ expected[i];
            return mismatch == 0;
        }

        private async Task PollAsync(string secret, CancellationToken token)
        {
            using (var client = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false }))
            {
                client.Timeout = TimeSpan.FromSeconds(2);
                var replyReader = new JavaScriptSerializer();
                while (!token.IsCancellationRequested)
                {
                    try
                    {
                        string body = await dispatcher.InvokeAsync<string>(Snapshot, DispatcherPriority.Background, token).Task;
                        string stamp = DateTimeOffset.UtcNow.ToUnixTimeSeconds().ToString(CultureInfo.InvariantCulture);
                        string nonce = Guid.NewGuid().ToString("N");
                        using (var request = new HttpRequestMessage(HttpMethod.Post, "http://127.0.0.1:8765" + Path))
                        {
                            request.Content = new StringContent(body, Encoding.UTF8, "application/json");
                            request.Headers.Add("X-AHT-Timestamp", stamp);
                            request.Headers.Add("X-AHT-Nonce", nonce);
                            request.Headers.Add("X-AHT-Signature", Signature(secret,
                                "POST\n" + Path + "\n" + stamp + "\n" + nonce + "\n" + body));
                            using (HttpResponseMessage response = await client.SendAsync(request, token))
                            {
                                IEnumerable<string> values;
                                if (response.IsSuccessStatusCode && response.Headers.TryGetValues("X-AHT-Signature", out values))
                                {
                                    string payload = await response.Content.ReadAsStringAsync();
                                    if (MatchesSignature(values.SingleOrDefault(), Signature(secret, "NINJATRADER\n" + nonce + "\n" + payload)))
                                    {
                                        Command command = replyReader.Deserialize<Reply>(payload).command;
                                        if (command != null)
                                            await dispatcher.InvokeAsync(() => SubmitEntry(command), DispatcherPriority.Normal, token).Task;
                                        if (retiring)
                                            await dispatcher.InvokeAsync(StopIfIdle, DispatcherPriority.Normal, token).Task;
                                    }
                                }
                            }
                        }
                    }
                    catch (OperationCanceledException)
                    {
                        if (token.IsCancellationRequested)
                            break;
                    }
                    catch (Exception error)
                    {
                        if (error is InvalidOperationException || error is ArgumentException)
                            Print("AHT execution polling: " + error.GetType().Name);
                    }
                    try { await Task.Delay(250, token); }
                    catch (OperationCanceledException) { break; }
                }
            }
        }

        private void SubmitEntry(Command command)
        {
            string id = command.id, side = command.side;
            Guid parsed;
            if (!Guid.TryParseExact(id, "N", out parsed))
                return;
            string invalid = retiring || State != State.Realtime || cancellation.IsCancellationRequested ? "bridge_inactive"
                : command.account != selectedAccount || command.session != session || command.quantity != selectedQuantity
                    || command.bracket_mode != BracketMode ? "selection_changed"
                : side != "BUY" && side != "SELL" ? "invalid_command"
                : !consumed.Add(id) ? "duplicate_command" : null;
            if (invalid != null)
            {
                RecordCommand(id, invalid);
                return;
            }
            bool flat = AccountReady() && Flat();
            if (!Done(flat))
            {
                RecordCommand(id, "prior_trade_active");
                return;
            }
            trade = new Trade { Id = id };
            long remaining = command.expires_ms - DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
            if (!flat || remaining < 0 || remaining > 500)
            {
                trade.Rejected = true;
                RecordCommand(id, !flat ? "account_not_flat" : remaining < 0 ? "command_expired" : "invalid_deadline");
                return;
            }
            try
            {
                trade.Entry = Create(side == "BUY" ? OrderAction.Buy : OrderAction.SellShort,
                    OrderType.Market, selectedQuantity, 0, 0, "", "Entry");
                trade.Submission = SubmissionSnapshot();
                account.Submit(new[] { trade.Entry });
                RecordCommand(id, "submitted");
            }
            catch (Exception error)
            {
                trade.Failed = true;
                RecordCommand(id, "submit_exception");
                Print("AHT entry submission: " + error.GetType().Name);
            }
        }

        private void RecordCommand(string id, string reason)
        {
            commandReceipt = new { id, reason };
        }

        private Order Create(OrderAction side, OrderType type, int quantity, double limit, double stop, string oco, string leg)
        {
            return account.CreateOrder(executionInstrument, side, type, OrderEntry.Automated, TimeInForce.Day,
                quantity, limit, stop, oco, "AHT-" + trade.Id + "-" + leg, Core.Globals.MaxDate, null);
        }

        private void ExecutionUpdated(object sender, ExecutionEventArgs args)
        {
            Execution execution = args.Execution;
            Order order = execution.Order;
            if (order == null || execution.Instrument == null || execution.Instrument.FullName != executionInstrument.FullName
                || execution.Quantity < 1)
                return;
            string id = execution.ExecutionId;
            int quantity = execution.Quantity;
            double commission = execution.Commission;
            var fill = new Fill { order_id = execution.OrderId, price = execution.Price,
                time = execution.Time.ToString("o", CultureInfo.InvariantCulture),
                callback_at = DateTime.UtcNow.ToString("o", CultureInfo.InvariantCulture),
                commission_per_contract = commission > 0 && !double.IsInfinity(commission)
                    ? (double?)(commission / quantity) : null };
            dispatcher.BeginInvoke(new Action(() => ApplyFill(order, fill, id, quantity)), DispatcherPriority.Send);
        }

        private void OrderUpdated(object sender, OrderEventArgs args)
        {
            Order order = args.Order;
            bool error = args.Error != ErrorCode.NoError;
            dispatcher.BeginInvoke(new Action(() =>
            {
                if (trade == null || (order != trade.Stop && order != trade.Target))
                    return;
                if (error)
                    trade.Failed = true;
                if (Working(order))
                {
                    if (order == trade.Stop && order.Quantity == trade.StopRequestedQuantity
                        && order.StopPrice == trade.StopRequestedPrice)
                        trade.StopChanging = false;
                    if (order == trade.Target && order.Quantity == trade.TargetRequestedQuantity
                        && order.LimitPrice == trade.TargetRequestedPrice)
                        trade.TargetChanging = false;
                    ReconcileSharedBracket();
                }
            }), DispatcherPriority.Send);
        }

        private void ReconcileSharedBracket()
        {
            int open = trade.Brackets.Count(leg => leg.ExitFill == null);
            if (trade.Failed || open == 0)
                return;
            double stop, target;
            SharedPrices(out stop, out target);
            try
            {
                if (trade.Stop == null && trade.Target == null)
                {
                    OrderAction side = trade.Entry.OrderAction == OrderAction.Buy
                        ? OrderAction.Sell : OrderAction.BuyToCover;
                    string oco = "AHT-" + trade.Id;
                    trade.Stop = Create(side, OrderType.StopMarket, open, 0, stop, oco, "SL");
                    trade.Target = Create(side, OrderType.Limit, open, target, 0, oco, "TP");
                    account.Submit(new[] { trade.Stop, trade.Target });
                    return;
                }
                if (SharedBracketMatches(open))
                    return;
                // Order updates may arrive before the corresponding execution callback.
                // Reconcile once those filled quantities are in the execution journal.
                if (trade.Stop.Filled != trade.Brackets.Count(leg => leg.ExitKind == "Stop Loss")
                    || trade.Target.Filled != trade.Brackets.Count(leg => leg.ExitKind == "Take Profit"))
                    return;
                var changes = new List<Order>();
                if (Working(trade.Stop) && !trade.StopChanging
                    && (trade.Stop.StopPrice != stop || trade.Stop.Quantity - trade.Stop.Filled != open))
                {
                    trade.StopChanging = true;
                    trade.StopRequestedQuantity = trade.Stop.Filled + open;
                    trade.StopRequestedPrice = stop;
                    trade.Stop.QuantityChanged = trade.StopRequestedQuantity;
                    trade.Stop.StopPriceChanged = stop;
                    changes.Add(trade.Stop);
                }
                if (Working(trade.Target) && !trade.TargetChanging
                    && (trade.Target.LimitPrice != target || trade.Target.Quantity - trade.Target.Filled != open))
                {
                    trade.TargetChanging = true;
                    trade.TargetRequestedQuantity = trade.Target.Filled + open;
                    trade.TargetRequestedPrice = target;
                    trade.Target.QuantityChanged = trade.TargetRequestedQuantity;
                    trade.Target.LimitPriceChanged = target;
                    changes.Add(trade.Target);
                }
                if (changes.Count > 0)
                    account.Change(changes);
            }
            catch (Exception error)
            {
                trade.Failed = true;
                Print("AHT shared protection: " + error.GetType().Name);
            }
        }

        private void ApplyFill(Order order, Fill fill, string executionId, int quantity)
        {
            if (trade == null || trade.Entry == null || string.IsNullOrEmpty(fill.order_id) || fill.price <= 0)
                return;
            if (string.IsNullOrEmpty(executionId))
            {
                trade.Failed = true;
                return;
            }
            if (!trade.Executions.Add(executionId))
                return;
            bool buy = trade.Entry.OrderAction == OrderAction.Buy;
            if (order == trade.Entry)
            {
                if (quantity > selectedQuantity - trade.Brackets.Count)
                {
                    trade.Failed = true;
                    return;
                }
                for (int i = 0; i < quantity; i++)
                    trade.Brackets.Add(new Bracket { EntryFill = fill });
                ReconcileSharedBracket();
                return;
            }
            if (buy ? order.OrderAction != OrderAction.Sell
                    : order.OrderAction != OrderAction.BuyToCover && order.OrderAction != OrderAction.Buy)
                return;
            Bracket[] open = trade.Brackets.Where(leg => leg.ExitFill == null).ToArray();
            if (open.Length == 0)
                return;
            if (quantity > open.Length)
                trade.Failed = true;
            string kind = order == trade.Stop ? "Stop Loss" : order == trade.Target ? "Take Profit"
                : order.OrderEntry == OrderEntry.Manual ? "Manual" : "Unknown";
            foreach (Bracket leg in open.Take(quantity))
            {
                leg.ExitFill = fill;
                leg.ExitKind = kind;
            }
            var cancel = new List<Order>();
            if (!Terminal(trade.Entry) && !trade.EntryCancelRequested)
            {
                trade.EntryCancelRequested = true;
                cancel.Add(trade.Entry);
            }
            if (quantity >= open.Length)
                cancel.AddRange(new[] { trade.Stop, trade.Target }.Where(item => !Terminal(item)
                    && item != order && item.OrderState != OrderState.CancelPending
                    && item.OrderState != OrderState.CancelSubmitted));
            else
                ReconcileSharedBracket();
            trade.ExitAt = DateTime.UtcNow;
            try { if (cancel.Count > 0) account.Cancel(cancel); }
            catch (Exception error)
            {
                trade.Failed = true;
                Print("AHT order cancellation: " + error.GetType().Name);
            }
        }
    }

    public sealed class AhtExecutionAccountConverter : StringConverter
    {
        public override bool GetStandardValuesSupported(ITypeDescriptorContext context) { return true; }
        public override bool GetStandardValuesExclusive(ITypeDescriptorContext context) { return true; }

        public override StandardValuesCollection GetStandardValues(ITypeDescriptorContext context)
        {
            lock (Account.All)
                return new StandardValuesCollection(Account.All.Select(item => item.Name).Where(name => !string.IsNullOrWhiteSpace(name))
                    .Append("Sim101").Distinct(StringComparer.Ordinal).OrderBy(name => name, StringComparer.Ordinal).ToArray());
        }
    }
}
