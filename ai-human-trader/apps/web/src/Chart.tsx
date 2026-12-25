import { useEffect, useRef } from 'react';
import {
  CandlestickSeries, ColorType, createChart, CrosshairMode, HistogramSeries, LineSeries, LineStyle,
} from 'lightweight-charts';
import type { IChartApi, IPriceLine, ISeriesApi, UTCTimestamp } from 'lightweight-charts';
import type { Candle, Levels, Lot } from './model';
import { useTranslation } from './i18n';

type Series = {
  chart: IChartApi; candle: ISeriesApi<'Candlestick'>; volume: ISeriesApi<'Histogram'>;
  vwap: ISeriesApi<'Line'>; lines: IPriceLine[]; data: Candle[];
};

export function ChartAttribution() {
  return <div className="chart-attribution" dir="ltr">
    <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer">TradingView Lightweight Charts™</a>
    <span> · Copyright © 2025 TradingView, Inc.</span>
  </div>;
}

export function Chart({ candles, levels, position, showVwap, showLevels, compact = false }:
  { candles?: Candle[]; levels: Levels; position: Lot[]; showVwap: boolean; showLevels: boolean; compact?: boolean }) {
  const container = useRef<HTMLDivElement>(null);
  const instance = useRef<Series | null>(null);
  const t = useTranslation();
  useEffect(() => {
    if (!container.current) return;
    const chart = createChart(container.current, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: '#11151e' }, textColor: '#77869d',
        fontFamily: 'IBM Plex Mono, Consolas, monospace', fontSize: 11, attributionLogo: false },
      grid: { vertLines: { color: '#1e2735' }, horzLines: { color: '#1e2735' } },
      crosshair: { mode: CrosshairMode.Normal, vertLine: { color: '#68768e', labelBackgroundColor: '#33415b' },
        horzLine: { color: '#68768e', labelBackgroundColor: '#33415b' } },
      rightPriceScale: { borderColor: '#273143', scaleMargins: { top: .1, bottom: .21 } },
      timeScale: { borderColor: '#273143', timeVisible: true, secondsVisible: true, rightOffset: 5 },
    });
    const candle = chart.addSeries(CandlestickSeries, {
      upColor: '#45cba1', borderUpColor: '#45cba1', wickUpColor: '#45cba1',
      downColor: '#f47989', borderDownColor: '#f47989', wickDownColor: '#f47989',
    });
    const volume = chart.addSeries(HistogramSeries, { priceFormat: { type: 'volume' }, priceScaleId: '',
      priceLineVisible: false, lastValueVisible: false });
    volume.priceScale().applyOptions({ scaleMargins: { top: .83, bottom: .02 } });
    const vwap = chart.addSeries(LineSeries, {
      color: '#8c98fc', lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false,
    });
    instance.current = { chart, candle, volume, vwap, lines: [], data: [] };
    return () => { chart.remove(); instance.current = null; };
  }, []);
  useEffect(() => {
    const current = instance.current;
    if (!current) return;
    const next = candles ?? [];
    if (current.data.length === next.length && current.data.every((bar, index) =>
      bar.time === next[index].time && bar.volume === next[index].volume && bar.close === next[index].close)) return;
    const barData = (bar: Candle) => ({ ...bar, time: bar.time as UTCTimestamp });
    const volumeData = (bar: Candle) => ({ time: bar.time as UTCTimestamp, value: bar.volume,
      color: bar.close >= bar.open ? '#45cba14d' : '#f479894d' });
    const vwapData = (bar: Candle) => ({ time: bar.time as UTCTimestamp, value: bar.vwap });
    const last = next.at(-1);
    if (last && current.data.length === next.length && current.data.at(-1)?.time === last.time
      && current.data[0]?.time === next[0]?.time) {
      current.candle.update(barData(last));
      current.volume.update(volumeData(last));
      current.vwap.update(vwapData(last));
    } else {
      current.candle.setData(next.map(barData));
      current.volume.setData(next.map(volumeData));
      current.vwap.setData(next.map(vwapData));
      if (!current.data.length) current.chart.timeScale().fitContent();
    }
    current.data = next;
  }, [candles]);
  useEffect(() => {
    instance.current?.vwap.applyOptions({ visible: showVwap });
  }, [showVwap]);
  const lineDefinitions = JSON.stringify([
    ...(showLevels ? [
      ['POC', levels.poc, '#d4a868'], ['VAH', levels.vah, '#8b7957'], ['VAL', levels.val, '#8b7957'],
      ['H', levels.session_high, '#6b9369'], ['L', levels.session_low, '#ac6a79'],
      ['PDH', levels.previous_day_high, '#687692'], ['PDL', levels.previous_day_low, '#687692'],
      ['OR+ ', levels.opening_range?.[0], '#677ec7'], ['OR−', levels.opening_range?.[1], '#677ec7'],
    ] : []),
    ...position.flatMap((lot) => [['TP', lot.tp, '#45cba1'], ['SL', lot.sl, '#f47989']]),
  ]);
  useEffect(() => {
    const current = instance.current;
    if (!current) return;
    current.lines.forEach((line) => current.candle.removePriceLine(line));
    const definitions = JSON.parse(lineDefinitions) as [string, number | null, string][];
    current.lines = definitions.flatMap(([title, price, color]) => price == null ? [] : [
      current.candle.createPriceLine({ price, color, title,
        lineStyle: LineStyle.Dashed, lineWidth: 1, axisLabelVisible: true }),
    ]);
  }, [lineDefinitions]);

  return <div className={compact ? 'chart compact' : 'chart'} dir="ltr">
    <div className="chart-surface" ref={container} />
    {!candles?.length && <div className="chart-empty">
      <span className="empty-crosshair">⌖</span>
      <strong>{t('Waiting for market data', 'ממתין לנתוני שוק')}</strong>
      <span>{t('Connect NinjaTrader or start a replay', 'חברו את NinjaTrader או התחילו Replay')}</span>
    </div>}
  </div>;
}
