const PRICE_COLOR = "#a1aeda";
const CHART_FONT = '11px "SFMono-Regular", Consolas, "Liberation Mono", monospace';
const UP = "#55dcb5";
const DOWN = "#f6809b";
const GRID = "#29334d";
const LABEL = "#9aa9c9";
const tickTime = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });
const tickDate = new Intl.DateTimeFormat("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
const priceFormats = Array.from({ length: 7 }, (_, index) =>
  new Intl.NumberFormat("ru-RU", { maximumFractionDigits: index + 2 }));

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function candleArray(candles) {
  return candles.filter((candle) => ["time", "open", "high", "low", "close", "volume"]
    .every((key) => typeof candle[key] === "number" && Number.isFinite(candle[key])))
    .sort((a, b) => a.time - b.time);
}

export class CandleChart {
  constructor(canvas, onReadout) {
    this.canvas = canvas;
    this.context = canvas.getContext("2d");
    this.onReadout = onReadout;
    this.candles = [];
    this.levels = null;
    this.latestPrice = null;
    this.visibleCount = 52;
    this.distanceFromEnd = 0;
    this.hover = null;
    this.drag = null;
    this.window = null;

    new ResizeObserver(() => this.draw()).observe(canvas);
    canvas.addEventListener("pointermove", (event) => this.pointerMove(event));
    canvas.addEventListener("pointerdown", (event) => this.pointerDown(event));
    canvas.addEventListener("pointerup", (event) => this.pointerUp(event));
    canvas.addEventListener("pointercancel", (event) => this.pointerUp(event));
    canvas.addEventListener("pointerleave", () => {
      if (this.drag) return;
      this.hover = null;
      this.draw();
    });
    canvas.addEventListener("dblclick", () => this.reset());
    canvas.addEventListener("wheel", (event) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      this.zoom(event.deltaY < 0 ? .85 : 1.18);
    }, { passive: false });
    canvas.addEventListener("keydown", (event) => this.keyDown(event));
  }

  setCandles(candles) {
    const next = candleArray(candles);
    const previousEnd = this.candles.at(-1 - this.distanceFromEnd)?.time;
    if (this.distanceFromEnd && previousEnd) {
      const anchor = next.findIndex((candle) => candle.time >= previousEnd);
      if (anchor !== -1) this.distanceFromEnd = next.length - 1 - anchor;
    }
    this.candles = next;
    this.distanceFromEnd = Math.min(this.distanceFromEnd, this.maximumOffset());
    this.draw();
  }

  setLevels(levels, latestPrice) {
    this.levels = levels;
    this.latestPrice = latestPrice;
    this.draw();
  }

  clear() {
    this.candles = [];
    this.levels = null;
    this.latestPrice = null;
    this.reset();
  }

  reset() {
    this.visibleCount = 52;
    this.latest();
  }

  latest() {
    this.distanceFromEnd = 0;
    this.hover = null;
    this.draw();
  }

  zoom(multiplier) {
    const maximum = Math.max(this.candles.length, 20);
    this.visibleCount = clamp(Math.round(this.visibleCount * multiplier), 12, maximum);
    this.distanceFromEnd = Math.min(this.distanceFromEnd, this.maximumOffset());
    this.draw();
  }

  maximumOffset() {
    return Math.max(0, this.candles.length - this.visibleCount);
  }

  pan(amount) {
    this.distanceFromEnd = clamp(this.distanceFromEnd + amount, 0, this.maximumOffset());
    this.hover = null;
    this.draw();
  }

  keyDown(event) {
    const keys = {
      ArrowLeft: () => this.pan(4),
      ArrowRight: () => this.pan(-4),
      "+": () => this.zoom(.8),
      "=": () => this.zoom(.8),
      "-": () => this.zoom(1.25),
      Home: () => this.pan(this.maximumOffset()),
      End: () => this.latest(),
    };
    if (keys[event.key]) {
      event.preventDefault();
      keys[event.key]();
    }
  }

  point(event) {
    const bounds = this.canvas.getBoundingClientRect();
    return { x: event.clientX - bounds.left, y: event.clientY - bounds.top };
  }

  pointerDown(event) {
    if (event.button !== 0 || !this.window || this.drag) return;
    const point = this.point(event);
    this.drag = { id: event.pointerId, x: point.x, remainder: 0 };
    this.canvas.setPointerCapture(event.pointerId);
  }

  pointerMove(event) {
    if (this.drag && this.drag.id !== event.pointerId) return;
    this.hover = this.point(event);
    if (this.drag && this.window) {
      const { step } = this.window;
      this.drag.remainder += this.hover.x - this.drag.x;
      this.drag.x = this.hover.x;
      const steps = Math.trunc(this.drag.remainder / step);
      if (steps) {
        this.canvas.classList.add("dragging");
        const offset = this.distanceFromEnd + steps;
        this.distanceFromEnd = clamp(offset, 0, this.maximumOffset());
        this.drag.remainder = offset === this.distanceFromEnd ? this.drag.remainder - steps * step : 0;
      }
    }
    this.draw();
  }

  pointerUp(event) {
    if (!this.drag || event.pointerId !== this.drag.id) return;
    this.hover = this.point(event);
    this.drag = null;
    this.canvas.classList.remove("dragging");
    if (this.canvas.hasPointerCapture(event.pointerId)) this.canvas.releasePointerCapture(event.pointerId);
    this.draw();
  }

  draw() {
    const ctx = this.context;
    if (!ctx) return;
    const { clientWidth: width, clientHeight: height } = this.canvas;
    if (width < 1 || height < 1) return;
    const ratio = window.devicePixelRatio || 1;
    const pixelWidth = Math.round(width * ratio);
    const pixelHeight = Math.round(height * ratio);
    if (this.canvas.width !== pixelWidth || this.canvas.height !== pixelHeight) {
      this.canvas.width = pixelWidth;
      this.canvas.height = pixelHeight;
    }
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.font = CHART_FONT;
    ctx.textBaseline = "middle";

    const count = Math.min(this.visibleCount, this.candles.length);
    const end = this.candles.length - Math.min(this.distanceFromEnd, this.candles.length - count);
    const visible = this.candles.slice(end - count, end);
    if (!visible.length || width < 105 || height < 100) {
      this.window = null;
      this.onReadout(null, { earlier: false, later: false });
      return;
    }
    const left = 9;
    const right = width - (width < 440 ? 65 : 76);
    const top = 12;
    const bottom = height - 27;
    const priceBottom = bottom - clamp(height * .15, 34, 66);
    const step = (right - left) / (count + .7);
    const x = (index) => left + (index + .55) * step;
    const showLiveLevels = this.distanceFromEnd === 0 && this.levels;
    const levelValues = showLiveLevels ? Object.values(this.levels).filter(Number.isFinite) : [];
    let low = Math.min(...visible.map((item) => item.low), ...levelValues);
    let high = Math.max(...visible.map((item) => item.high), ...levelValues);
    if (!this.distanceFromEnd && Number.isFinite(this.latestPrice)) {
      high = Math.max(high, this.latestPrice);
      low = Math.min(low, this.latestPrice);
    }
    const padding = Math.max((high - low) * .1, Math.abs(high) * .0001, 1e-9);
    high += padding;
    low -= padding;
    const precision = clamp(Math.ceil(-Math.log10((high - low) / 6)) + 1, 2, 8);
    this.priceFormat = priceFormats[precision - 2];
    const y = (price) => priceBottom - (price - low) / (high - low) * (priceBottom - top);
    const atPrice = (position) => low + (priceBottom - position) / (priceBottom - top) * (high - low);
    const hover = this.hover && this.hover.x >= left && this.hover.x < right && this.hover.y >= top && this.hover.y <= bottom;
    const hoverIndex = hover ? clamp(Math.floor((this.hover.x - left) / step), 0, count - 1) : -1;
    this.window = { step };

    this.grid(ctx, { width, left, right, top, priceBottom, bottom, x, y, high, low, visible });
    this.renderBars(ctx, { visible, bottom, priceBottom, step, x, y });
    if (showLiveLevels) this.renderLevels(ctx, { left, right, y });
    if (!this.distanceFromEnd && Number.isFinite(this.latestPrice)) {
      this.priceLine(ctx, right, left, y(this.latestPrice), this.latestPrice);
    }
    if (hover) this.crosshair(ctx, { left, right, top, bottom, priceBottom, atPrice, x: x(hoverIndex), time: visible[hoverIndex].time });
    this.onReadout(hover ? visible[hoverIndex] : visible.at(-1), {
      earlier: this.distanceFromEnd < this.maximumOffset(),
      later: this.distanceFromEnd > 0,
      from: visible[0].time,
      to: visible.at(-1).time,
    });
  }

  grid(ctx, area) {
    const { left, right, top, priceBottom, bottom, x, y, high, low, visible } = area;
    ctx.strokeStyle = GRID;
    ctx.lineWidth = 1;
    ctx.beginPath();
    const valueTicks = Math.max(3, Math.floor((priceBottom - top) / 48));
    ctx.fillStyle = LABEL;
    for (let index = 0; index <= valueTicks; index += 1) {
      const value = low + (high - low) * index / valueTicks;
      const py = Math.round(y(value)) + .5;
      ctx.moveTo(left, py);
      ctx.lineTo(right, py);
      ctx.fillText(this.priceFormat.format(value), right + 7, py);
    }
    const timeTicks = Math.max(3, Math.floor((right - left) / 92));
    const stride = Math.max(1, Math.ceil(visible.length / timeTicks));
    const timeFormat = visible.at(-1).time - visible[0].time > 86_400_000 ? tickDate : tickTime;
    for (let index = 0; index < visible.length; index += stride) {
      const px = Math.round(x(index)) + .5;
      ctx.moveTo(px, top);
      ctx.lineTo(px, bottom);
      const label = timeFormat.format(visible[index].time);
      const labelWidth = ctx.measureText(label).width;
      ctx.fillText(label, clamp(px - labelWidth / 2, left, right - labelWidth), bottom + 14);
    }
    ctx.moveTo(left, bottom + .5);
    ctx.lineTo(right, bottom + .5);
    ctx.moveTo(right + .5, top);
    ctx.lineTo(right + .5, bottom);
    ctx.stroke();
  }

  renderBars(ctx, area) {
    const { visible, bottom, priceBottom, step, x, y } = area;
    const maxVolume = Math.max(1, ...visible.map((item) => item.volume));
    const bodyWidth = clamp(step * .61, 1, 15);
    visible.forEach((candle, index) => {
      const px = x(index);
      const up = candle.close >= candle.open;
      const color = up ? UP : DOWN;
      const bodyTop = Math.min(y(candle.open), y(candle.close));
      const bodyHeight = Math.max(1, Math.abs(y(candle.close) - y(candle.open)));
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = 1;
      ctx.globalAlpha = candle.confirmed ? 1 : .64;
      ctx.beginPath();
      ctx.moveTo(Math.round(px) + .5, y(candle.high));
      ctx.lineTo(Math.round(px) + .5, y(candle.low));
      ctx.stroke();
      ctx.fillRect(px - bodyWidth / 2, bodyTop, bodyWidth, bodyHeight);
      ctx.globalAlpha = .29;
      const volumeHeight = (bottom - priceBottom - 4) * Math.max(candle.volume, 0) / maxVolume;
      ctx.fillRect(px - bodyWidth / 2, bottom - volumeHeight, bodyWidth, volumeHeight);
      ctx.globalAlpha = 1;
    });
  }

  renderLevels(ctx, { left, right, y }) {
    const { entryLow, entryHigh, stop, target } = this.levels;
    if ([entryLow, entryHigh].every(Number.isFinite)) {
      ctx.fillStyle = "#a38cff20";
      const bandTop = y(entryHigh);
      ctx.fillRect(left, bandTop, right - left, Math.max(1, y(entryLow) - bandTop));
    }
    for (const level of [[stop, DOWN, "Стоп"], [target, UP, "Цель"]]) {
      if (!Number.isFinite(level[0])) continue;
      this.line(ctx, left, right, y(level[0]), level[1], [4, 4], .72);
      const label = level[2];
      ctx.fillStyle = "#171d31";
      ctx.fillRect(left + 4, y(level[0]) - 8, ctx.measureText(label).width + 9, 16);
      ctx.fillStyle = level[1];
      ctx.fillText(label, left + 8, y(level[0]));
    }
  }

  line(ctx, left, right, y, color, dash, opacity = 1) {
    ctx.globalAlpha = opacity;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1;
    ctx.setLineDash(dash);
    ctx.beginPath();
    ctx.moveTo(left, Math.round(y) + .5);
    ctx.lineTo(right, Math.round(y) + .5);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
  }

  priceLine(ctx, right, left, y, price) {
    this.line(ctx, left, right, y, PRICE_COLOR, [3, 4], .65);
    const label = this.priceFormat.format(price);
    ctx.fillStyle = "#383265";
    ctx.fillRect(right + 1, y - 9, ctx.measureText(label).width + 12, 18);
    ctx.fillStyle = "#f1ecff";
    ctx.fillText(label, right + 7, y);
  }

  crosshair(ctx, { left, right, top, bottom, priceBottom, atPrice, x, time }) {
    ctx.strokeStyle = "#9babc4";
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(Math.round(x) + .5, top);
    ctx.lineTo(Math.round(x) + .5, bottom);
    ctx.stroke();
    ctx.setLineDash([]);
    const label = tickDate.format(time);
    const width = ctx.measureText(label).width + 10;
    const px = clamp(x - width / 2, left, right - width);
    ctx.fillStyle = "#354261";
    ctx.fillRect(px, bottom + 4, width, 19);
    ctx.fillStyle = "#eef2ff";
    ctx.fillText(label, px + 5, bottom + 14);
    if (this.hover.y > priceBottom) return;
    const py = this.hover.y;
    this.line(ctx, left, right, py, "#9babc4", [3, 4], .8);
    const priceLabel = this.priceFormat.format(atPrice(py));
    ctx.fillStyle = "#354261";
    ctx.fillRect(right + 1, py - 9, ctx.measureText(priceLabel).width + 12, 18);
    ctx.fillStyle = "#eef2ff";
    ctx.fillText(priceLabel, right + 7, py);
  }
}
