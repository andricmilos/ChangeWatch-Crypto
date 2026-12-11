"use strict";

// 24h mini charts in the overview cards: closes of the last 24 hourly candles as an inline SVG.
// The last point follows the live ticker price; the whole line is refetched once an hour.

const overviewSparklines = (() => {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const CANDLE_INTERVAL = "1h";
  const CANDLE_LIMIT = 24;
  const RELOAD_INTERVAL_MS = 60 * 60 * 1000;
  // Five cards would otherwise hit the candle endpoint all at once.
  const MAX_PARALLEL_REQUESTS = 2;
  const VIEW_WIDTH = 100;
  const VIEW_HEIGHT = 32;
  // Keeps the stroke from being clipped at the top and bottom edge.
  const PADDING_Y = 2;

  // symbol -> { card, closes: number[], svg: SVGSVGElement | null }
  const charts = new Map();
  let reloading = false;

  function cardLabel(card) {
    return card.querySelector(".card-symbol").textContent.trim();
  }

  function points(closes) {
    const min = Math.min(...closes);
    const max = Math.max(...closes);
    const range = max - min;
    const step = VIEW_WIDTH / (closes.length - 1);
    return closes
      .map((close, index) => {
        // A flat day is drawn through the middle instead of along an edge.
        const ratio = range === 0 ? 0.5 : (close - min) / range;
        const y = PADDING_Y + (1 - ratio) * (VIEW_HEIGHT - 2 * PADDING_Y);
        return `${(index * step).toFixed(2)},${y.toFixed(2)}`;
      })
      .join(" ");
  }

  function ariaLabel(card, closes) {
    const first = closes[0];
    const change = ((closes.at(-1) - first) / first) * 100;
    const rounded = Math.abs(change) < 0.05 ? 0 : change;
    const trend =
      rounded === 0
        ? "bez promene"
        : `${rounded > 0 ? "rast" : "pad"} ${formatNumber(Math.abs(rounded), 1, false, 1)}%`;
    return `${cardLabel(card)}, poslednja 24 sata, ${trend}`;
  }

  function createSvg() {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "card-spark");
    svg.setAttribute("viewBox", `0 0 ${VIEW_WIDTH} ${VIEW_HEIGHT}`);
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("role", "img");
    const line = document.createElementNS(SVG_NS, "polyline");
    // Stretching the viewBox to the card width must not thicken the line.
    line.setAttribute("vector-effect", "non-scaling-stroke");
    svg.append(line);
    return svg;
  }

  function render(chart) {
    if (chart.closes.length < 2) {
      // No data means no chart at all, not an empty box or a line at zero.
      chart.svg?.remove();
      chart.svg = null;
      return;
    }
    if (chart.svg === null) {
      chart.svg = createSvg();
      chart.card.append(chart.svg);
    }
    const rising = chart.closes.at(-1) >= chart.closes[0];
    chart.svg.classList.toggle("is-up", rising);
    chart.svg.classList.toggle("is-down", !rising);
    chart.svg.setAttribute("aria-label", ariaLabel(chart.card, chart.closes));
    chart.svg.firstChild.setAttribute("points", points(chart.closes));
  }

  async function fetchCloses(symbol) {
    const url =
      `/api/markets/${encodeURIComponent(symbol)}/candles` +
      `?interval=${CANDLE_INTERVAL}&limit=${CANDLE_LIMIT}`;
    const response = await fetch(url);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const candles = await response.json();
    return candles.map((candle) => Number(candle.close)).filter((close) => close > 0);
  }

  async function load(symbol) {
    const chart = charts.get(symbol);
    try {
      chart.closes = await fetchCloses(symbol);
    } catch (error) {
      console.warn(`Could not load the 24h mini chart for ${symbol}`, error);
      chart.closes = [];
    }
    render(chart);
  }

  async function reloadAll() {
    // A slow round must not overlap with the next hourly one.
    if (reloading) return;
    reloading = true;
    const queue = [...charts.keys()];
    const worker = async () => {
      while (queue.length > 0) await load(queue.shift());
    };
    try {
      await Promise.all(Array.from({ length: MAX_PARALLEL_REQUESTS }, worker));
    } finally {
      reloading = false;
    }
  }

  function init(cards) {
    for (const [symbol, card] of cards) charts.set(symbol, { card, closes: [], svg: null });
    reloadAll();
    setInterval(reloadAll, RELOAD_INTERVAL_MS);
  }

  // The last candle is the hour still in progress, so the live price is its current close.
  function setLivePrice(symbol, price) {
    const chart = charts.get(symbol);
    const value = isMissing(price) ? NaN : Number(price);
    if (!chart || chart.closes.length < 2 || !(value > 0)) return;
    chart.closes[chart.closes.length - 1] = value;
    render(chart);
  }

  return { init, setLivePrice };
})();
