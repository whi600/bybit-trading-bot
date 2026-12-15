import { CandleChart } from "/chart.js";
import { createMiniTrading, limitOutcome, mergeLimits, recentOutcomes } from "/mini-trading.js";

const byId = (id) => document.getElementById(id);
const set = (id, value) => {
  const element = byId(id);
  if (element.textContent !== value) element.textContent = value;
};
const asList = (payload) => Array.isArray(payload?.items) ? payload.items : [];
const finite = (value) => typeof value === "number" && Number.isFinite(value);
const pair = (symbol) => typeof symbol === "string" ? symbol.replace("USDT", "/USDT") : "—";
const ruNumber = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const ruSmallPrice = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 10 });
const ruCompact = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const ruCost = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
const ruPercent = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 4 });
const ruDate = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" });
const ruTime = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const price = (value) => finite(value) ? ruNumber.format(value) : "—";
const quotePrice = (value) => finite(value) && value > 0 && value < 1 ? ruSmallPrice.format(value) : price(value);
const entryRange = (signal) => signal.entry_low === signal.entry_high
  ? quotePrice(signal.entry_low) : `${quotePrice(signal.entry_low)} – ${quotePrice(signal.entry_high)}`;
const number = (value) => finite(value) ? ruCompact.format(value) : "—";
const date = (value) => finite(value) && value > 0 ? ruDate.format(value) : "—";
const time = (value) => finite(value) && value > 0 ? ruTime.format(value) : "—";
const unit = (value, suffix) => finite(value) ? `${number(value)} ${suffix}` : "—";
const signed = (value, suffix = "") => finite(value) ? `${value > 0 ? "+" : ""}${price(value)}${suffix}` : "—";
const amount = (value, signed = false) => finite(value)
  ? `${signed && value > 0 ? "+" : ""}${ruCost.format(value)} USDT` : "—";
const percent = (value) => finite(value) ? `${ruPercent.format(value)}%` : "—";
const setupSide = { LONG: "Лонг · покупка", SHORT: "Шорт · продажа" };
const ticketButtons = Array.from(document.querySelectorAll("[data-ticket-copy]"));
const leverageButtons = Array.from(document.querySelectorAll("[data-leverage-preset]"));
const journalScopeButtons = Array.from(document.querySelectorAll("[data-journal-scope]"));
const journalFilters = ["journal-session", "journal-symbol", "journal-action"].map(byId);
const texts = {
  actions: { LONG: "Вверх", SHORT: "Вниз", WAIT: "Не входить" },
  sessions: { IDLE: "Сессия не начата", RUNNING: "Сессия идёт", PAUSED: "Сессия на паузе", DEGRADED: "Сессия ограничена", STOPPED: "Сессия завершена", COMPLETED: "Сессия завершена", INTERRUPTED: "Сессия прервана" },
  signals: { ACTIVE: "Действует", WAIT: "Воздержаться", EXPIRED: "Истёк", CONFIRMED: "Вход подтверждён", CANCELLED: "Отменён" },
  trade: { OPEN: "Открыта", CLOSED: "Закрыта", SL: "Стоп", TP: "Цель", NET_PROFIT: "Чистый плюс", NET_PROFIT_30M: "Чистый плюс после 30 мин", TIME: "По таймеру", MANUAL: "Закрыта вручную", NO_QUOTE: "Нет котировки выхода", LIQUIDATION: "Расчётная ликвидация" },
  market: { starting: "Подключение к потоку", stopped: "Поток остановлен", reconnecting: "Переподключение", live: "Поток Bybit", replay: "Синтетические данные", stale: "Данные устарели", error: "Поток недоступен" },
  provider: { "synthetic-demo": "Тестовые правила", offline: "Анализ недоступен", "local-http": "Внешний модуль решений" },
  log: { INFO: "Информация", WARNING: "Предупреждение", WARN: "Предупреждение", ERROR: "Ошибка", DEBUG: "Диагностика" },
};
const miniMode = document.documentElement.hasAttribute("data-mini");
const apiOrigin = miniMode ? document.querySelector('meta[name="terminal-api-origin"]')?.content ?? "" : "";
const liveDashboard = document.documentElement.hasAttribute("data-live-dashboard");
const telegramApp = miniMode ? window.Telegram?.WebApp : null;
const viewNames = ["terminal", "journal", "statistics", "diagnostics", "settings",
  ...(miniMode ? ["trading", "positions"] : [])];
const coreSymbols = ["BTCUSDT", "ETHUSDT"];
if (miniMode) {
  const trading = byId("trading");
  const terminal = byId("terminal");
  const controls = terminal.querySelector(".session-controls");
  byId("mini-session").querySelector(".mini-fold-body").append(
    terminal.querySelector(".session-strip"), controls, byId("strategy-panel"));
  terminal.insertBefore(byId("decision-panel"), byId("mini-show-signal"));
  byId("mini-wallet").querySelector(".mini-fold-body").append(terminal.querySelector(".wallet-panel"));
  byId("mini-chart-panel").querySelector(".mini-fold-body").append(byId("market-panel"));
  trading.insertBefore(byId("mini-accounting"), byId("mini-chart-panel"));
  document.body.append(byId("mini-action"));
  byId("positions").append(trading.querySelector(".mini-orders"));
  const outcomes = node("section", "", "panel mini-confirmed-signal");
  outcomes.id = "mini-limit-history";
  outcomes.hidden = true;
  byId("positions").append(outcomes);
  for (const id of ["mini-test-results", "mini-accounting", "mini-hour", "mini-session", "mini-hide-signal",
    "mini-close-terminal", "mini-more-links"]) byId(id).hidden = false;
  for (const name of ["trading", "positions", "statistics", "diagnostics"]) {
    document.querySelector(`.nav-link[data-view="${name}"]`).hidden = !["trading", "positions"].includes(name);
  }
  set("terminal-nav-label", "Сигналы");
  set("terminal-heading", "Сигналы");
  set("settings-nav-label", "Ещё");
  for (const button of document.querySelectorAll("[data-interval]")) {
    button.setAttribute("aria-pressed", String(button.dataset.interval === "5"));
  }
  byId("mini-startup").hidden = true;
  document.querySelector(".workspace").hidden = false;
}

function loadPreference(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function savePreference(key, value) {
  try { localStorage.setItem(key, value); } catch { /* optional browser storage */ }
}

const state = {
  view: "terminal",
  journalScope: "all",
  symbol: "BTCUSDT",
  symbols: coreSymbols,
  interval: miniMode ? "5" : "1",
  snapshots: {},
  signals: [],
  limits: [],
  trades: [],
  tradeDetails: new Map(),
  history: [],
  sessionStatus: null,
  health: null,
  settings: null,
  strategyCatalog: null,
  connected: false,
  resuming: false,
  connectionMessage: null,
  chartFresh: false,
  dismissedSignal: undefined,
  clockOffset: 0,
  pending: false,
  capitalBusy: false,
  detailRequest: 0,
  selectedEntry: null,
  sound: loadPreference("terminal.sound") === "true",
  audio: null,
  previousTrades: new Map(),
  notifiedSignals: new Set(),
};
const renderCache = new Map();

function now() {
  return Date.now() + state.clockOffset;
}

function timeLeft(ms) {
  if (!finite(ms)) return "—";
  const seconds = Math.max(0, Math.ceil(ms / 1000));
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

function node(tag, contents = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = contents;
  if (className) element.className = className;
  return element;
}

function swapIfChanged(id, signature, render) {
  if (renderCache.get(id) === signature) return;
  const content = render();
  byId(id).replaceChildren(...content);
  renderCache.set(id, signature);
}

function publishDataGrid(id, entries) {
  swapIfChanged(id, JSON.stringify(entries), () => entries.map(([label, value]) => {
    const item = node("div");
    item.append(node("dt", label), node("dd", value ?? "—"));
    return item;
  }));
}

function signClass(element, value) {
  element.classList.toggle("positive", finite(value) && value > 0);
  element.classList.toggle("negative", finite(value) && value < 0);
}

function formatReason(value) {
  return typeof value === "string" && value ? value : "—";
}

function providerText(provider) {
  const name = typeof provider === "string" ? provider : provider?.name;
  return texts.provider[name] ?? name ?? "Анализ недоступен";
}

function renderOhlc(candle, navigation) {
  const candlePrice = coreSymbols.includes(state.symbol) ? price : (value) => ruSmallPrice.format(value);
  const line = candle
    ? `О ${candlePrice(candle.open)}  В ${candlePrice(candle.high)}  Н ${candlePrice(candle.low)}  З ${candlePrice(candle.close)}`
    : "Свечи · объём";
  set("ohlc-readout", line);
  byId("ohlc-readout").title = candle
    ? `${date(candle.time)} · Открытие, максимум, минимум, закрытие · Объём ${number(candle.volume)}`
    : "";
  byId("chart-earlier").disabled = !navigation.earlier;
  byId("chart-later").disabled = !navigation.later;
  byId("reset-chart").disabled = !navigation.later;
  set("chart-time-zone", navigation.from ? `${date(navigation.from)} — ${date(navigation.to)}` : "");
}

const chart = new CandleChart(byId("market-chart"), renderOhlc);

function requestOptions(body, signal) {
  const options = {
    cache: "no-store",
    signal,
    headers: { Accept: "application/json" },
  };
  if (apiOrigin) options.redirect = "error";
  if (miniMode) {
    if (!window.isSecureContext) throw new Error("Открой терминал по защищённому адресу HTTPS.");
    const initData = telegramApp?.initData;
    if (!initData) throw new Error("Открой «Терминал» кнопкой в личном чате с ботом.");
    options.headers.Authorization = `tma ${initData}`;
  }
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  return options;
}

async function request(path, body, controller = new AbortController()) {
  const options = requestOptions(body, controller.signal);
  const timeoutMs = miniMode && path.startsWith("/api/mini/dashboard") ? 15_000 : 8_000;
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(apiOrigin + path, options).catch(() => {
      if (controller.signal.aborted) throw new Error("Сервер не ответил вовремя.");
      throw new Error("Связь с сервером прервана.");
    });
    const data = await response.json().catch(() => {
      if (controller.signal.aborted) throw new Error("Сервер не ответил вовремя.");
      throw new Error(`Сервер вернул неожиданный ответ (${response.status}).`);
    });
    if (!response.ok) throw new Error(data.error || `Ошибка сервера (${response.status}).`);
    return data;
  } finally {
    window.clearTimeout(timeout);
  }
}

const miniTrading = miniMode
  ? createMiniTrading(request, refreshDashboard, loadPreference, savePreference, now, () => state.settings, {
      find: (id) => state.limits.find((signal) => signal.id === id) ?? state.signals.find((signal) => signal.id === id),
      canConfirm: (signal) => signalUsable(signal) && !signal.limit_state && !state.pending,
      open: openEntry,
    }) : null;

function query(path, filters) {
  const search = new URLSearchParams(Object.entries(filters).filter(([, value]) => value !== "" && value != null));
  return `${path}?${search.toString()}`;
}

function session() {
  return state.sessionStatus?.session;
}

function activeSession() {
  return ["RUNNING", "PAUSED", "DEGRADED"].includes(state.sessionStatus?.status) && session();
}

function activeTrade(symbol = null) {
  return state.trades.find((trade) => trade.status === "OPEN" && (!symbol || trade.symbol === symbol));
}

function latestSignal(symbol) {
  const currentSession = session()?.id;
  return state.signals.find((signal) => signal.symbol === symbol && signal.session_id === currentSession);
}

function altcoinProfile() {
  const selected = state.sessionStatus?.strategy_profile;
  if (selected === "level-hold") return selected;
  return ["sercrypto", "sercrypto-relative"].includes(selected) ? "sercrypto" : null;
}

function decisionSignal() {
  const profile = altcoinProfile();
  if (!profile && !miniMode) return latestSignal(state.symbol);
  const list = state.signals.filter((signal) => signal.session_id === session()?.id
    && (!profile || signal.execution_profile === profile));
  return list.find((signal) => signalActive(signal) && freshSnapshot(signalQuote(signal)))
    ?? list.find(signalActive) ?? list[0];
}

function displayedTrade() {
  return activeTrade(state.symbol) ?? (altcoinProfile() ? activeTrade() : null);
}

function signalActive(signal) {
  return signal?.status === "ACTIVE" && ["LONG", "SHORT"].includes(signal.action)
    && finite(signal.expires_at) && signal.expires_at > now();
}

function freshSnapshot(snapshot) {
  const maxAge = state.settings?.quote_max_age_ms ?? 10_000;
  if (!snapshot?.fresh || !finite(snapshot.ts) || !finite(snapshot.exchange_ts)) return false;
  return now() - Math.min(snapshot.ts, snapshot.exchange_ts) <= maxAge;
}

function signalQuote(signal) {
  return state.sessionStatus?.strategy_quotes?.[signal?.symbol] ?? state.snapshots[signal?.symbol];
}

function signalUsable(signal) {
  return signalActive(signal) && state.connected && state.sessionStatus?.status === "RUNNING"
    && freshSnapshot(signalQuote(signal)) && !activeTrade();
}

function currentSource() {
  return state.health?.market?.source ?? state.settings?.mode;
}

function sourceText(source) {
  if (source === "bybit") return "Bybit";
  if (source === "replay") return "Синтетические данные";
  if (source === "archive") return "Архив";
  return "—";
}

function renderConnectivity() {
  const market = state.health?.market;
  const source = currentSource();
  const label = byId("source-badge");
  label.dataset.tone = !state.connected ? (state.connectionMessage ? "bad" : "muted")
    : source === "replay" ? "replay" : market?.fresh || market?.status === "live" ? "good" : "muted";
  set("source-label", state.resuming ? "Обновление" :
    source ? sourceText(source) : state.connectionMessage ? "Нет связи" : "Подключение");
  set("top-connection", state.connected
    ? (source === "replay" ? "Проверка на тестовом потоке" : texts.market[market?.status] ?? "Локальный сервер доступен")
    : state.resuming ? "Обновляем котировки" : state.connectionMessage
      ? (miniMode ? "Нет связи с сервером" : "Локальный сервер недоступен") : "Проверяем сервер");
  byId("connection-error").hidden = !state.connectionMessage;
  if (state.connectionMessage) set("connection-message", state.connectionMessage);
  const marketDescription = miniMode ? "График, сигналы и учёт сделок" : source === "replay"
    ? "Тестовый поток BTC и ETH · виртуальная торговля"
    : "Рынок BTC и ETH · виртуальная торговля";
  set("market-description", marketDescription);
}

function renderSession() {
  const status = state.sessionStatus?.status ?? "IDLE";
  const current = session();
  const active = Boolean(activeSession());
  set("session-label", texts.sessions[status] ?? status);
  const duration = state.sessionStatus?.session_seconds ?? 5400;
  const step = state.sessionStatus?.cycle_seconds ?? 120;
  const continuous = state.sessionStatus?.analysis_mode === "continuous";
  const scanningAltcoins = state.sessionStatus?.analysis_mode === "screen";
  const scanningTape = state.sessionStatus?.analysis_mode === "tape";
  const analysis = scanningTape ? "лента каждые 10 секунд" : scanningAltcoins ? "скринер каждые 5 минут" : continuous ? "постоянный анализ"
    : `анализ каждые ${number(step / 60)} минуты`;
  const timing = `${number(duration / 60)} минут · ${analysis}`;
  set("session-subtitle", active && !continuous ? `${timing} · циклов ${number(current?.cycle_count)}` : timing);
  byId("start-session").hidden = active;
  byId("pause-session").hidden = !active || !["RUNNING", "DEGRADED"].includes(status);
  byId("resume-session").hidden = !active || status !== "PAUSED";
  byId("stop-session").hidden = !active;
  for (const id of ["start-session", "pause-session", "resume-session", "stop-session"]) {
    byId(id).disabled = !state.connected || state.pending;
  }
  byId("start-session").disabled ||= active;
  const remaining = active && finite(current.ends_at) ? current.ends_at - now() : status === "IDLE" ? duration * 1000 : 0;
  set("session-timer", timeLeft(remaining));
  if (miniMode) set("mini-session-status", active
    ? `${texts.sessions[status] ?? status} · ${timeLeft(remaining)}` : (texts.sessions[status] ?? status));
  const scanning = active && status !== "PAUSED";
  set("cycle-timer", scanning && scanningTape ? "10 с" : scanning && scanningAltcoins ? "М5" : scanning && continuous ? "Поток" :
    scanning && finite(current.next_cycle_at) ? timeLeft(current.next_cycle_at - now()) : "—");
  const progress = status === "IDLE" ? 0 : Math.max(0, Math.min(100, 100 - remaining / (duration * 10)));
  byId("session-progress").value = progress;
  renderStrategyChoice();
}

function renderStrategyChoice() {
  const catalog = state.strategyCatalog;
  if (!catalog?.strategies.length) return;
  const selected = state.sessionStatus?.strategy_profile ?? catalog.selected;
  const name = catalog.strategies.find((strategy) => strategy.id === selected)?.name;
  set("strategy-current", name ? `В работе · ${name}` : "");
  byId("strategy-apply").disabled = !state.connected || state.pending || Boolean(activeSession())
    || Boolean(activeTrade()) || byId("strategy-choice").value === selected;
}

async function refreshStrategies() {
  try {
    useStrategies(await request("/api/strategies"));
  } catch (error) {
    byId("strategy-panel").hidden = true;
  }
}

function useStrategies(catalog) {
  state.strategyCatalog = catalog;
  const control = byId("strategy-choice");
  control.replaceChildren(...catalog.strategies.map((strategy) => new Option(strategy.name, strategy.id)));
  control.value = catalog.selected;
  byId("strategy-panel").hidden = !catalog.strategies.length;
  renderStrategyChoice();
}

let watchlistPending = false;
let watchlistPoll;
async function refreshWatchlist() {
  if (watchlistPending || !byId("watchlist-dialog").open) return;
  watchlistPending = true;
  try {
    const watchlist = await request("/api/market/relative-watchlist");
    const rows = watchlist.items;
    const messages = {
      replay: "Открой режим Bybit для просмотра рынка.",
      loading: "Запрашиваем закрытые свечи Bybit…",
      unavailable: "Bybit пока недоступен. Попробуем получить данные снова.",
      stale: "Предыдущий расчёт. Запрашиваем свежие свечи.",
      btc_active: "BTC вышел за пределы ±2% за сутки. Отбор пропущен.",
      partial: "Bybit вернул свечи по части контрактов.",
      ready: rows.length ? `Отобрано ${rows.length} контрактов.` : "Совпадений по условиям нет.",
    };
    const notes = [messages[watchlist.status]];
    if (watchlist.as_of) {
      notes.push(`Свечи на ${date(watchlist.as_of)} · BTC ${signed(watchlist.btc_change_pct, "%")}.`);
      if (watchlist.status !== "btc_active") {
        notes.push(`Проверено ${watchlist.screened} из ${watchlist.universe}.`);
      }
    }
    set("watchlist-status", notes.join(" "));
    byId("watchlist-rows").replaceChildren(...rows.map((item) => {
      const row = node("tr");
      for (const value of [item.symbol, signed(item.change_pct, "%"), signed(item.excess_pp, " п. п."),
                           Math.round(item.turnover_usdt).toLocaleString("ru-RU")]) {
        row.append(node("td", value));
      }
      return row;
    }));
  } catch (error) {
    set("watchlist-status", error.message);
  } finally {
    watchlistPending = false;
  }
}

function renderMarket() {
  const snapshot = state.snapshots[state.symbol];
  const btc = state.symbol === "BTCUSDT";
  const eth = state.symbol === "ETHUSDT";
  const format = btc || eth ? price : (value) => finite(value) ? ruSmallPrice.format(value) : "—";
  byId("coin-icon").className = `coin ${btc ? "btc" : eth ? "eth" : "alt"}`;
  set("coin-icon", btc ? "₿" : eth ? "Ξ" : state.symbol.replace("USDT", "").slice(0, 4));
  set("market-heading", pair(state.symbol));
  set("quote-price", format(snapshot?.price));
  set("quote-bid", format(snapshot?.bid));
  set("quote-ask", format(snapshot?.ask));
  const change = snapshot?.indicators?.return_5m_pct;
  byId("quote-change").hidden = !finite(change);
  signClass(byId("quote-change"), change);
  set("quote-change", finite(change) ? `${signed(change, "%")} · 5м` : "");
  set("market-spread", `Спред ${finite(snapshot?.spread) ? ruSmallPrice.format(snapshot.spread) + " USDT" : "—"}`);
  renderMarketFreshness();
}

function renderMarketFreshness() {
  const snapshot = state.snapshots[state.symbol];
  const marker = byId("market-fresh");
  if (state.resuming) {
    marker.dataset.tone = "muted";
    set("market-fresh-text", "Обновляем котировки…");
  } else if (!state.connected && state.connectionMessage) {
    marker.dataset.tone = "bad";
    set("market-fresh-text", "Восстанавливаем связь с терминалом");
  } else if (!snapshot) {
    marker.dataset.tone = "muted";
    set("market-fresh-text", "Ожидание данных");
  } else if (!freshSnapshot(snapshot)) {
    marker.dataset.tone = "bad";
    set("market-fresh-text", snapshot.source === "bybit" ? "Ждём свежие котировки Bybit" : "Данные устарели");
  } else {
    marker.dataset.tone = snapshot.source === "replay" ? "replay" : "good";
    set("market-fresh-text", snapshot.source === "replay" ? "Тестовый поток" : "Данные обновляются");
  }
  if (miniMode) {
    const miniStatus = byId("mini-market-status");
    miniStatus.dataset.tone = marker.dataset.tone;
    set("mini-market-status", byId("market-fresh-text").textContent);
    set("mini-market-price", byId("quote-price").textContent);
  }
}

function chartLevels(signal) {
  return {
    entryLow: signal.entry_low ?? signal.entry_price,
    entryHigh: signal.entry_high ?? signal.entry_price,
    stop: signal.stop_loss,
    target: signal.take_profit,
  };
}

function refreshChartLevels() {
  const trade = activeTrade(state.symbol);
  const signal = latestSignal(state.symbol);
  const visibleScenario = trade || (signalUsable(signal) ? signal : null);
  const currentPrice = state.snapshots[state.symbol]?.price ?? null;
  chart.setLevels(visibleScenario ? chartLevels(visibleScenario) : null, currentPrice);
}

function chartContextText(signal) {
  const context = signal?.chart_context;
  if (!context) return "";
  const parts = [];
  if (context.trend_15m != null) {
    const trend = { "-1": "вниз", 0: "без явного направления", 1: "вверх" };
    parts.push(`15 мин · ${trend[context.trend_15m]}${context.against_trend ? ", против входа" : ""}.`);
  } else {
    parts.push("Мало данных по свечам 15 мин.");
  }
  if (context.level_before_target) {
    const level = signal.action === "LONG" ? "Сопротивление" : "Поддержка";
    parts.push(`${level} ${quotePrice(context.level)} (${context.level_interval} мин) · ${percent(context.level_distance_pct)} от входа, до цели.`);
  }
  return parts.join(" ");
}

function chartContextWarning(signal) {
  const context = signal?.chart_context;
  return Boolean(context?.against_trend || context?.level_within_stop_distance && context?.level_before_target);
}

function trackLimits(incoming) {
  const previous = state.limits;
  state.limits = mergeLimits(previous, incoming);
  for (const row of state.limits) {
    if (row.status !== "ACTIVE" && previous.some((item) => item.id === row.id && item.status === "ACTIVE")) {
      toast(`${pair(row.symbol)} · ${limitOutcome(row)}`);
    }
  }
}

function pendingLimitText(row) {
  if (!state.connected) return "Восстанавливаем связь. Уточним статус заявки на сервере.";
  if (row.limit_state === "QUEUED") {
    const delay = row.entry_ready_at - now();
    return delay > 0 ? `До выставления заявки ${timeLeft(delay)}. Позиция ещё не открыта.`
      : "Проверяем условия выставления заявки.";
  }
  const left = row.expires_at - now();
  return left > 0 ? `Лимит ${quotePrice(row.entry_low)} USDT выставлен. Ждём исполнения · ${timeLeft(left)}`
    : "Уточняем результат заявки на сервере.";
}

function renderLimits() {
  const pending = state.limits.find((row) => row.status === "ACTIVE");
  byId("mini-confirmed-signal").hidden = !pending;
  if (pending) set("mini-confirmed-signal", `${pair(pending.symbol)} · ${pendingLimitText(pending)}`);
  const recent = recentOutcomes(state.limits, state.trades);
  byId("mini-limit-history").hidden = !recent.length;
  swapIfChanged("mini-limit-history", JSON.stringify(recent.map((row) => [row.id, row.status, row.cancellation_reason,
    row.close_reason, row.pnl_net, row.closed_at])), () => [
    node("h2", "Последние сделки и заявки"),
    ...recent.map((row) => {
      const item = node("div", "", "mini-limit-row");
      item.dataset.status = row.status;
      const label = `${pair(row.symbol)} · ${row.action === "LONG" ? "Лонг" : "Шорт"}`;
      const when = date(row.closed_at ?? row.confirmed_at ?? row.created_at);
      item.append(node("strong", label), node("span", when, "muted"));
      if (row.status === "CLOSED") {
        const result = node("strong", signed(row.pnl_net, " USDT"));
        signClass(result, row.pnl_net);
        item.append(node("p", `Закрыта · ${texts.trade[row.close_reason] ?? "Выход из позиции"}`),
          node("span", `${time(row.opened_at)} – ${time(row.closed_at)}`, "muted"), result);
      } else {
        item.append(node("p", limitOutcome(row)), actionButton("Подробнее", () => openDetails(row.id, row)));
      }
      return item;
    }),
    Object.assign(node("a", "Весь журнал", "button secondary"), { href: "#journal" }),
  ]);
}

function renderDecision() {
  const signal = decisionSignal();
  const trade = displayedTrade();
  const actionable = signalUsable(signal);
  const planVisible = signalActive(signal) && !activeTrade();
  if (miniMode) {
    const folded = state.dismissedSignal === (signal?.id ?? null);
    byId("decision-panel").hidden = folded;
    byId("mini-show-signal").hidden = !folded;
    document.querySelector(".nav-link[data-view=terminal]").dataset.liveSignal = String(signalActive(signal));
    if (state.view === "positions") renderLimits();
  }
  const stale = signal?.status === "ACTIVE" && !actionable;
  const shownAction = actionable ? signal.action : "WAIT";
  const banner = byId("decision-banner");
  banner.dataset.action = shownAction;
  const sign = banner.querySelector("use");
  sign.setAttribute("href", shownAction === "WAIT" ? "#i-minus" : "#i-wave");
  const profile = altcoinProfile();
  set("decision-asset", signal?.symbol ?? trade?.symbol
    ?? (profile === "level-hold" ? "Удержание уровня" : profile === "sercrypto" ? "SerCrypto" : state.symbol));
  set("decision-kind", planVisible ? setupSide[signal.action] : trade ? "Позиция открыта" : "Ожидание входа");
  const pending = signal?.status === "ACTIVE" && signal.limit_state;
  set("decision-code", pending ? (signal.limit_state === "QUEUED" ? "ЗАЯВКА В ОЧЕРЕДИ" : "ЖДЁМ ИСПОЛНЕНИЯ")
    : actionable ? (signal.entry_kind === "MARKET" ? "ВХОД ПО РЫНКУ"
      : signal.entry_kind === "POST_ONLY" ? "ПЛАН ЛИМИТНОГО ВХОДА" : "ПЛАН ВХОДА")
    : signal?.limit_state && signal.status !== "CONFIRMED" ? "БЕЗ ВХОДА"
    : trade ? trade.action : stale ? "ВХОД НЕДОСТУПЕН" : signal?.status === "EXPIRED" ? "СРОК ИСТЁК" : "");
  let reason = signal?.cancellation_reason || signal?.reason || (activeSession()
    ? state.sessionStatus?.strategy_detail || "Ожидаем результат цикла анализа." : "Начни сессию, чтобы получить решение.");
  if (miniMode && ["EXPIRED", "CANCELLED"].includes(signal?.status) && !signal.user_confirmed) {
    reason = `Последний сигнал по ${pair(signal.symbol)} ${signal.status === "EXPIRED" ? "истёк" : "отменён"}. `
      + (activeSession() ? "Следующий сигнал появится здесь." : "Запусти сессию для поиска новых сигналов.");
  }
  if (stale) {
    reason = !signalActive(signal) ? "Окно входа закрылось."
      : trade || activeTrade() ? "Виртуальная позиция уже открыта."
      : !state.connected ? "Связь с терминалом прервана. Вход приостановлен."
      : !freshSnapshot(signalQuote(signal)) ? "Данные рынка устарели. Вход приостановлен."
      : "Сессия приостановлена или завершена.";
  }
  if (pending) reason = pendingLimitText(signal);
  else if (signal?.limit_state) reason = limitOutcome(signal) || reason;
  set("decision-reason", reason);
  const chartNote = byId("decision-chart-context");
  const chartText = planVisible ? chartContextText(signal) : "";
  chartNote.hidden = !chartText;
  chartNote.textContent = chartText;
  chartNote.classList.toggle("warning", chartContextWarning(signal));
  byId("decision-levels").hidden = !planVisible;
  const ticket = planVisible ? signal.copy_values || {} : {};
  set("decision-entry-label", signal?.entry_kind === "MARKET" ? "Оценка входа"
    : signal?.entry_kind === "POST_ONLY" ? "Лимитная цена" : ticket.entry ? "Цена входа" : "Диапазон входа");
  set("decision-entry", planVisible ? ticket.entry_range || entryRange(signal) : "—");
  set("decision-quantity", ticket.quantity || number(signal?.quantity));
  set("decision-stop", ticket.stop || quotePrice(signal?.stop_loss));
  set("decision-target", ticket.target || quotePrice(signal?.take_profit));
  for (const button of ticketButtons) {
    const clipboardValue = ticket[button.dataset.ticketCopy] || "";
    button.dataset.value = clipboardValue;
    button.disabled = !actionable || !clipboardValue;
    if (button.dataset.ticketCopy === "plan") button.hidden = !clipboardValue;
  }
  const cost = planVisible ? signal.cost_preview : null;
  byId("decision-economics").hidden = !cost;
  if (cost) {
    set("decision-net-target", amount(cost.net_at_target_usdt, true));
    set("decision-net-stop", amount(-cost.loss_at_stop_usdt, true));
    publishDataGrid("decision-cost-breakdown", [
      ["Маржа", amount(signal.margin_usdt)],
      [`Комиссия входа · ${percent(cost.entry_fee_pct)}`, amount(cost.entry_fee_usdt)],
      [`Комиссия выхода по цели · ${percent(cost.target_fee_pct)}`, amount(cost.target_fee_usdt)],
      [`Комиссия выхода по стопу · ${percent(cost.stop_fee_pct)}`, amount(cost.stop_fee_usdt)],
      ["Расчётное проскальзывание стопа", amount(cost.stop_slippage_usdt)],
      ["Спред по котировке", percent(cost.spread_pct)],
    ]);
  }
  byId("signal-lifetime").hidden = !planVisible || Boolean(pending);
  set("signal-timer", planVisible ? timeLeft(signal.expires_at - now()) : "");
  set("horizon-label", planVisible && finite(signal.horizon_seconds)
    ? `До ${number(signal.horizon_seconds / 60)} мин` : "До стопа или цели");
  set("leverage-label", `${signal?.leverage ?? state.sessionStatus?.leverage ?? 5}×`);
  byId("confirm-entry").hidden = !planVisible || Boolean(signal?.limit_state);
  byId("confirm-entry").disabled = !actionable || state.pending;
  set("confirm-entry", signal?.entry_kind === "MARKET" ? "Войти по рынку"
    : miniMode ? "Войти по сигналу" : "Подтвердить вход");
  const openMarket = byId("open-signal-market");
  openMarket.hidden = !planVisible || !state.symbols.includes(signal?.symbol);
  openMarket.disabled = !actionable;
  set("open-signal-market", miniMode ? "В торговлю" : "Открыть пару");
  byId("decision-details").disabled = !signal;
}

function inspectOther() {
  const other = state.symbol === "BTCUSDT" ? "ETHUSDT" : "BTCUSDT";
  const signal = latestSignal(other);
  const visible = !altcoinProfile() && signalUsable(signal);
  byId("other-notice").hidden = !visible;
  if (visible) {
    set("other-notice-text", `Сигнал по ${pair(other)} · ${texts.actions[signal.action]} · ${timeLeft(signal.expires_at - now())}`);
    byId("open-other-asset").dataset.symbol = other;
  }
}

function renderPosition() {
  const trade = displayedTrade();
  const otherTrade = !trade && activeTrade();
  const pending = state.limits.find((row) => row.status === "ACTIVE");
  set("position-tag", trade ? "Открыта" : otherTrade ? "Другой контракт" : pending ? "Заявка" : "Нет");
  byId("no-position").hidden = Boolean(trade);
  byId("position-data").hidden = !trade;
  set("no-position", otherTrade
    ? `Открыта позиция по ${pair(otherTrade.symbol)}. Переключи контракт, чтобы посмотреть её.`
    : pending ? `${pair(pending.symbol)} · ${pendingLimitText(pending)}`
    : "Нет открытой позиции.");
  if (!trade) return;
  set("position-asset", `${pair(trade.symbol)} · ${texts.actions[trade.action] ?? trade.action}`);
  set("position-timer", `Открыта ${timeLeft(now() - trade.opened_at)}`);
  set("position-details", `Вход ${quotePrice(trade.entry_price)} · Стоп ${quotePrice(trade.stop_loss)} · Цель ${quotePrice(trade.take_profit)} USDT`);
  set("position-expenses", `Маржа ${amount(trade.margin)} · списано комиссий ${amount(trade.fees)}`);
  const warning = !state.connected || !freshSnapshot(state.snapshots[trade.symbol]) ? "Данные устарели. Ждём актуальное исполнение." : "";
  set("position-warning", warning);
  byId("position-warning").hidden = !warning;
  byId("close-position").disabled = !state.connected || !freshSnapshot(state.snapshots[trade.symbol]) || state.pending;
}

function updateTimers() {
  set("live-clock", time(now()));
  renderMarketFreshness();
  miniTrading?.expireQuote(state.settings?.quote_max_age_ms ?? 10_000);
  renderSession();
  renderDecision();
  renderPosition();
  inspectOther();
}

function emptyRow(columns, text) {
  const cell = node("td", text, "table-empty");
  cell.colSpan = columns;
  const row = node("tr");
  row.append(cell);
  return row;
}

function signalBadge(action) {
  const badge = node("span", texts.actions[action] ?? "—", "action-tag");
  badge.dataset.action = action ?? "WAIT";
  badge.title = action ?? "";
  return badge;
}

function actionButton(label, handler) {
  const button = node("button", label, "table-action");
  button.type = "button";
  button.addEventListener("click", handler);
  return button;
}

function signalStatus(signal) {
  if (signal.status === "CONFIRMED") return "Вход исполнен";
  if (signal.status === "EXPIRED" && signal.limit_state === "RESTING") return "Лимит истёк без входа";
  if (signal.status === "ACTIVE" && signal.limit_state === "QUEUED") return "Ждёт выставления";
  if (signal.status === "ACTIVE" && signal.limit_state === "RESTING") return "Лимит выставлен";
  return texts.signals[signal.status] ?? signal.status;
}

function confirmationBadge() {
  const badge = node("span", "", "signal-confirmation");
  const check = node("span", "✓");
  check.setAttribute("aria-hidden", "true");
  badge.append(check, "Подтверждён");
  return badge;
}

function renderSignals(id, items, emptyText = "Решений пока нет.") {
  const journal = id === "journal-rows";
  const signature = items.length ? JSON.stringify(items.map((signal) => [
    signal.id, signal.action, signal.reason, signal.status, signal.limit_state, signal.user_confirmed, signal.confirmed_at,
  ])) : emptyText;
  swapIfChanged(id, signature, () => {
    if (!items.length) {
      const empty = emptyRow(5, emptyText);
      if (journal) {
        empty.setAttribute("role", "row");
        empty.firstElementChild.setAttribute("role", "cell");
      }
      return [empty];
    }
    return items.map((signal) => {
      const row = node("tr", "", journal ? "journal-signal" : "");
      const timestamp = node("td", journal ? date(signal.created_at) : time(signal.created_at), "signal-time");
      timestamp.title = date(signal.created_at);
      const badgeCell = node("td", "", "signal-decision");
      const badges = node("div", "", "signal-badges");
      const badge = signalBadge(signal.action);
      badge.title = signalStatus(signal);
      badges.append(badge);
      badgeCell.append(badges);
      if (signal.user_confirmed) {
        badges.append(confirmationBadge());
        if (journal) {
          row.classList.add("is-confirmed");
          badgeCell.append(node("small", signalStatus(signal), "signal-execution"));
        }
      }
      const details = node("td", "", "signal-details");
      details.append(actionButton(journal ? "Подробнее" : "Открыть", () => openDetails(signal.id, signal)));
      row.append(timestamp, node("td", signal.symbol, "signal-contract"), badgeCell,
        node("td", formatReason(signal.cancellation_reason || (signal.limit_state && limitOutcome(signal)) || signal.reason), "signal-reason"), details);
      if (journal) {
        row.setAttribute("role", "row");
        for (const cell of row.cells) cell.setAttribute("role", "cell");
      }
      return row;
    });
  });
}

function renderTrades(items) {
  swapIfChanged("trade-rows", JSON.stringify(items), () => {
    if (!items.length) return [emptyRow(7, "Виртуальных сделок пока нет.")];
    return items.map((trade) => {
      const row = node("tr");
      const badge = node("td");
      badge.append(signalBadge(trade.action));
      const pnl = node("td", signed(trade.pnl_net, " USDT"), "number-cell");
      signClass(pnl, trade.pnl_net);
      if (finite(trade.fees)) pnl.append(node("small", `Комиссия ${amount(trade.fees)}`, "trade-fees"));
      const contract = node("td", trade.symbol);
      if (miniMode) {
        const origin = trade.session_id?.startsWith("manual:") ? "Ручной вход" : "По сигналу";
        contract.append(node("small", origin, "trade-fees"));
      }
      row.append(
        node("td", date(trade.opened_at)), contract, badge, node("td", quotePrice(trade.entry_price), "number-cell"),
        node("td", quotePrice(trade.exit_price), "number-cell"), pnl,
        node("td", (texts.trade[trade.close_reason] ?? texts.trade[trade.status] ?? trade.status)
          + (trade.coverage_gap && trade.close_reason !== "NO_QUOTE" ? " · Перерыв данных" : "")),
      );
      return row;
    });
  });
}

function renderSessions(items) {
  const signature = JSON.stringify(items);
  for (const id of ["journal-session", "stats-session"]) {
    const select = byId(id);
    if (renderCache.get(id) === signature) continue;
    const value = select.value;
    const defaultOption = node("option", "Все сессии");
    defaultOption.value = "";
    select.replaceChildren(defaultOption, ...items.map((entry) => {
      const option = node("option", `${date(entry.started_at)} · ${sourceText(entry.source)}`);
      option.value = entry.id;
      return option;
    }));
    select.value = items.some((entry) => entry.id === value) ? value : "";
    renderCache.set(id, signature);
  }
  swapIfChanged("session-rows", signature, () => {
    if (!items.length) return [emptyRow(5, "Сессий пока нет.")];
    return items.map((entry) => {
      const row = node("tr");
      const exportCell = node("td");
      exportCell.append(actionButton("Скачать отчёт", () => downloadReport(entry.id)));
      row.append(node("td", date(entry.started_at)), node("td", date(entry.ended_at)), node("td", sourceText(entry.source)),
        node("td", texts.sessions[entry.status] ?? entry.status), exportCell);
      return row;
    });
  });
}

function renderStats(stats) {
  set("stat-pnl", signed(stats.net_pnl, " USDT"));
  signClass(byId("stat-pnl"), stats.net_pnl);
  set("stat-trades", number(stats.closed_trades));
  set("stat-win", finite(stats.closed_trades) && stats.closed_trades > 0 && finite(stats.win_rate)
    ? `${number(stats.win_rate * 100)}%` : "—");
  set("stat-drawdown", unit(stats.max_drawdown, "USDT"));
  publishDataGrid("stats-details", [
    ["Решения в журнале", number(stats.signals)],
    ["Ожидания", number(stats.waits)],
    ["Сделки в работе", number(stats.open_trades)],
    ["Сделки с перерывом данных", number(stats.gapped_trades)],
    ["Комиссии", unit(stats.fees, "USDT")],
    ["Валовый результат", unit(stats.gross_pnl, "USDT")],
    ["Среднее на сделку", unit(stats.expectancy, "USDT")],
    ["Фактор прибыли", number(stats.profit_factor)],
    ["Оценено прогнозов", number(stats.forecasts_scored)],
    ["Ошибка Брайера · 0,250 при 50/50", finite(stats.forecast_brier) ? stats.forecast_brier.toFixed(3) : "—"],
    ["Доля решений со входом", finite(stats.signal_coverage) ? `${number(stats.signal_coverage * 100)}%` : "—"],
    ["Медиана задержки решения", unit(stats.latency_p50_ms, "мс")],
    ["95-й перцентиль задержки", unit(stats.latency_p95_ms, "мс")],
  ]);
}

function renderDiagnostics() {
  const market = state.health?.market;
  const provider = state.health?.provider ?? state.sessionStatus?.provider;
  const snap = (symbol) => state.snapshots[symbol];
  const freshness = (symbol) => freshSnapshot(snap(symbol)) ? "Свежие данные" : snap(symbol) ? "Данные устарели" : "Нет данных";
  publishDataGrid("diagnostics-status", [
    ["Локальный сервер", state.connected ? "Доступен" : "Нет связи"],
    ["Публичные данные", market ? texts.market[market.status] ?? market.status : "Подключение"],
    ["BTC/USDT", freshness("BTCUSDT")],
    ["ETH/USDT", freshness("ETHUSDT")],
    ["Источник решений", providerText(provider)],
    ["Состояние источника решений", provider?.ready ? "Готов" : provider?.error ?? "Ожидает подключения"],
    ["База знаний", state.settings?.knowledge_ready ? "Подключена" : "Ожидает подключения"],
    ["Детали состояния потока", market?.detail ?? "—"],
    ...(market?.history_error ? [["История свечей", market.history_error]] : []),
    ["Архив котировок", market?.archive_error ?? (market?.archive_enabled ? "Ведётся" : "Выключен")],
    ["Последнее время сервера", date(state.health?.server_ts)],
  ]);
}

function renderLogs(logs) {
  swapIfChanged("log-rows", JSON.stringify(logs), () => {
    if (!logs.length) return [emptyRow(3, "Событий пока нет.")];
    return logs.map((entry) => {
      const row = node("tr");
      row.append(node("td", date(entry.created_at)), node("td", texts.log[String(entry.level).toUpperCase()] ?? entry.level),
        node("td", formatReason(entry.message)));
      return row;
    });
  });
}

function renderSettings() {
  const settings = state.settings;
  renderCapital();
  const costs = settings?.execution_costs;
  publishDataGrid("runtime-settings", [
    ["Источник котировок", sourceText(settings?.mode)],
    ["Доступ к бирже", settings ? "Публичные данные" : "—"],
    ["Режим сделок", "Виртуальный"],
    ["Источник решений", providerText(settings?.provider)],
    ["База знаний", settings?.knowledge_ready ? "Подключена" : "Ожидает подключения"],
    ["Длительность сессии", unit(settings?.session_seconds / 60, "мин")],
    ["Интервал анализа", settings?.analysis_mode === "screen" ? "Скринер каждые 5 минут"
      : settings?.analysis_mode === "continuous" ? "По изменению котировки" : unit(settings?.cycle_seconds, "с")],
    ["Выход из сделки", "Стоп, цель, таймер или вручную"],
    ["Предел удержания позиции", settings?.horizon_seconds ? unit(settings.horizon_seconds / 60, "мин") : "—"],
    ["Расчётный риск на сделку, до", unit(settings?.signal_max_loss_usdt, "USDT")],
    ["Окно входа", unit(settings?.entry_ttl_seconds, "с")],
    ["Расчётное плечо", settings ? `${settings.leverage}×` : "—"],
    ...(costs ? [
      ["Тариф Bybit VIP 0", `Maker ${percent(costs.maker_fee_pct)} · Taker ${percent(costs.taker_fee_pct)}`],
      ["Фандинг", costs.exit_before_funding ? "Выход до начисления" : "По условиям позиции"],
    ] : [["Расчётная комиссия за сторону", percent(settings?.fee_bps / 100)]]),
    ["Модель проскальзывания", percent(costs?.market_slippage_pct ?? settings?.slippage_bps / 100)],
    ["Объём до округления", unit(settings?.position_notional, "USDT")],
  ]);
}

function currentCapital() {
  return state.sessionStatus?.capital ?? state.settings?.capital;
}

function renderCapital() {
  const capital = currentCapital();
  set("wallet-balance", amount(capital?.current_balance_usdt ?? capital?.balance_usdt));
  set("wallet-available", amount(capital?.available_usdt));
  set("wallet-occupied", capital ? amount((capital.margin_usdt || 0) + (capital.reserved_usdt || 0)) : "—");
  set("wallet-leverage", capital ? `${capital.leverage}×` : "—");
  if (miniMode) set("mini-wallet-total", capital ? `${amount(capital.available_usdt)} · ${capital.leverage}×` : "—");
  set("capital-summary", capital ? `Доступно ${amount(capital.available_usdt)} · плечо ${capital.leverage}×` : "");
  for (const button of leverageButtons) {
    const selected = capital?.leverage === Number(button.dataset.leveragePreset);
    button.setAttribute("aria-pressed", String(selected));
    button.disabled = !state.connected || !capital || state.capitalBusy || selected;
  }
  for (const button of document.querySelectorAll("[data-open-capital]")) {
    button.disabled = !capital || button.hasAttribute("data-capital-locked");
  }
}

async function copyTicket(value) {
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    toast("Скопировано.");
    return;
  } catch { /* clipboard permissions vary across Telegram clients */ }
  const field = byId("copy-manual");
  field.value = value;
  showDialog("copy-dialog");
  field.focus();
  field.select();
  try {
    if (document.execCommand?.("copy")) {
      byId("copy-dialog").close();
      toast("Скопировано.");
    }
  } catch { /* the selected value remains available in the dialog */ }
}

function toast(message, bad = false) {
  const region = byId("toast-region");
  const box = node("div", message, bad ? "toast danger" : "toast");
  while (region.children.length >= 3) region.firstChild.remove();
  region.append(box);
  window.setTimeout(() => box.remove(), 5500);
}

function audioReady() {
  if (!state.sound) return;
  try {
    if (!state.audio) state.audio = new AudioContext();
    if (state.audio.state === "suspended") void state.audio.resume().catch(() => {});
  } catch { /* user setting remains available */ }
}

function beep(frequency) {
  const audio = state.audio;
  if (!state.sound || !audio || audio.state !== "running") return;
  try {
    const oscillator = audio.createOscillator();
    const gain = audio.createGain();
    oscillator.type = "sine";
    oscillator.frequency.value = frequency;
    oscillator.connect(gain);
    gain.connect(audio.destination);
    const start = audio.currentTime;
    gain.gain.setValueAtTime(0.001, start);
    gain.gain.exponentialRampToValueAtTime(.11, start + .025);
    gain.gain.exponentialRampToValueAtTime(.001, start + .23);
    oscillator.start(start);
    oscillator.stop(start + .25);
  } catch { /* visual feedback is still available */ }
}

function browserNotification(title, body, tag, symbol) {
  if (!document.hidden || !("Notification" in window) || Notification.permission !== "granted") return;
  try {
    const notification = new Notification(title, { body, tag });
    notification.onclick = () => {
      window.focus();
      if (state.symbols.includes(symbol)) goToSymbol(symbol);
      else location.hash = "terminal";
      notification.close();
    };
  } catch { /* visual feedback is still available */ }
}

function renderNotificationPermission() {
  const permission = "Notification" in window ? Notification.permission : "unsupported";
  const messages = {
    unsupported: "Этот браузер не поддерживает системные уведомления",
    denied: "Заблокированы настройками браузера",
    granted: "Разрешены",
    default: "Показываются при свёрнутой вкладке после разрешения",
  };
  set("notification-status", messages[permission]);
  byId("notification-button").disabled = permission !== "default";
  set("notification-button", permission === "granted" ? "Разрешено" : permission === "denied" ? "Заблокировано" : "Разрешить");
}

function emitEvents() {
  for (const symbol of Object.keys(state.snapshots)) {
    const signal = latestSignal(symbol);
    if (!signalUsable(signal) || state.notifiedSignals.has(signal.id)) continue;
    state.notifiedSignals.add(signal.id);
    const title = `${pair(signal.symbol)} · ${texts.actions[signal.action]}`;
    const body = `Виртуальный сигнал · ${timeLeft(signal.expires_at - now())}`;
    if (!miniMode) {
      toast(`${title} · ${body}`);
      browserNotification(title, body, signal.id, symbol);
      beep(signal.action === "LONG" ? 710 : 484);
    }
  }
  for (const trade of state.trades) {
    if (state.previousTrades.get(trade.id) !== "OPEN" || trade.status !== "CLOSED") continue;
    const label = `${pair(trade.symbol)} · Позиция закрыта`;
    const message = `${texts.trade[trade.close_reason] ?? "Итог"} · ${signed(trade.pnl_net, " USDT")}`;
    toast(`${label} · ${message}`);
    browserNotification(label, message, trade.id, trade.symbol);
    beep(580);
  }
  state.previousTrades = new Map(state.trades.map((trade) => [trade.id, trade.status]));
  if (state.notifiedSignals.size > 500) {
    state.notifiedSignals = new Set([...state.notifiedSignals].slice(-250));
  }
}

let dashboardRequest = 0;
let dashboardInFlight = null;
let dashboardAbort = null;
let streamRetryAt = -Infinity;
let telegramActive = telegramApp?.isActive !== false;
let dashboardSuspended = miniMode && (!telegramActive || document.hidden);
let miniCandles = [];
let lastFullChart = -Infinity;

async function loadLocalDashboard() {
  const symbol = state.symbol;
  const [health, status, signals, trades] = await Promise.all([
    request("/api/health"), request("/api/status"), request("/api/signals?limit=30"), request("/api/trades?limit=30"),
  ]);
  const positions = asList(trades);
  const names = new Set([...coreSymbols, symbol,
    ...positions.filter((trade) => trade.status === "OPEN" && state.symbols.includes(trade.symbol)).map((trade) => trade.symbol)]);
  const quotes = await Promise.all([...names].map(async (name) =>
    [name, await request(`/api/market/${encodeURIComponent(name)}/snapshot`)]));
  return { health, status, snapshots: Object.fromEntries(quotes), signals: asList(signals), trades: positions };
}

function refreshDashboard({ reuse = false } = {}) {
  if (dashboardSuspended) return Promise.resolve();
  if (reuse && dashboardInFlight) return dashboardInFlight;
  const id = ++dashboardRequest;
  dashboardAbort?.abort();
  dashboardAbort = miniMode ? new AbortController() : null;
  const view = dashboardView();
  let task;
  let finished;
  if (liveDashboard && typeof ReadableStream === "function" && performance.now() >= streamRetryAt) {
    let ready;
    task = new Promise((resolve) => { ready = resolve; });
    finished = streamDashboard(id, dashboardAbort, view, ready);
  } else {
    task = finished = loadDashboard(id, dashboardAbort, view);
  }
  dashboardInFlight = task;
  const clear = () => {
    if (dashboardInFlight === task) {
      dashboardInFlight = null;
      dashboardAbort = null;
    }
  };
  void finished.then(clear, clear);
  return task;
}

function dashboardView() {
  const trading = miniMode && ["trading", "positions"].includes(state.view);
  const { symbol, interval } = state;
  const after = miniCandles.length >= 120 && performance.now() - lastFullChart < 60_000
    ? miniCandles.at(-2)?.time : null;
  const bootstrap = miniMode && (!state.settings || !state.strategyCatalog);
  const filters = {
    ...(trading ? { symbol, interval, after, accounting: "1" } : {}),
    bootstrap: bootstrap ? "1" : null,
  };
  return { trading, symbol, interval, after, bootstrap, filters };
}

async function loadDashboard(id, controller, view) {
  const started = performance.now();
  try {
    const data = miniMode ? await request(query("/api/mini/dashboard", { ...view.filters, compact: "1" }),
      undefined, controller) : await loadLocalDashboard();
    if (id === dashboardRequest) useDashboard(data, view, (performance.now() - started) / 2);
  } catch (error) {
    if (id !== dashboardRequest) return;
    state.connected = false;
    state.resuming = false;
    state.connectionMessage = error.message + " Подтверждение входа временно отключено.";
    miniTrading?.markStale();
    renderCapital();
    renderConnectivity();
    renderMarket();
    updateTimers();
    refreshChartLevels();
    renderDiagnostics();
  }
}

async function streamDashboard(id, controller, view, ready) {
  const started = performance.now();
  let watchdog;
  let reader;
  let received = false;
  const awaitFrame = (ms) => {
    window.clearTimeout(watchdog);
    watchdog = window.setTimeout(() => controller.abort(), ms);
  };
  try {
    const options = requestOptions(undefined, controller.signal);
    options.headers.Accept = "text/event-stream";
    awaitFrame(12_000);
    const response = await fetch(apiOrigin + query("/api/mini/live", view.filters), options);
    if (!response.ok || !response.headers.get("Content-Type")?.startsWith("text/event-stream") || !response.body) {
      throw new Error("Поток недоступен.");
    }
    reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    while (id === dashboardRequest) {
      const { done, value } = await reader.read();
      if (done || id !== dashboardRequest) break;
      pending += decoder.decode(value, { stream: true });
      if (pending.length > 1_000_000) throw new Error("Слишком большой ответ потока.");
      let end;
      while ((end = pending.indexOf("\n\n")) !== -1) {
        const event = pending.slice(0, end);
        pending = pending.slice(end + 2);
        if (!event.startsWith("data: ")) continue;
        const data = JSON.parse(event.slice(6));
        useDashboard(data, view, received ? null : Math.min(750, (performance.now() - started) / 2));
        awaitFrame(7_500);
        received = true;
        ready();
      }
    }
    if (!received) throw new Error("Поток без обновлений.");
  } catch {
    if (id !== dashboardRequest) return;
    controller.abort();
    streamRetryAt = performance.now() + 15_000;
    dashboardAbort = new AbortController();
    await loadDashboard(id, dashboardAbort, view);
  } finally {
    window.clearTimeout(watchdog);
    if (reader) void reader.cancel().catch(() => {});
    ready();
  }
}

function useDashboard(data, view, latency) {
  const { health, status, snapshots, signals, trades, accounting, candles, ui_version, settings, strategies } = data;
  const { trading, symbol, interval, after, bootstrap } = view;
  state.connected = true;
  state.resuming = false;
  state.connectionMessage = null;
  state.health = health;
  state.sessionStatus = status;
  if (finite(status.server_ts)) {
    const offset = status.server_ts - Date.now();
    state.clockOffset = latency === null ? Math.max(offset, state.clockOffset) : offset + latency;
  }
  state.snapshots = { ...status.strategy_quotes, ...snapshots };
  if (signals) {
    state.signals = signals;
    trackLimits(signals);
  }
  if (trades) state.trades = trades;
  if (miniMode) {
    const currentVersion = document.documentElement.dataset.uiVersion;
    byId("mini-update").hidden = Boolean(apiOrigin) || !currentVersion || !ui_version || ui_version === currentVersion;
    if (settings) useSettings(settings);
    else if (bootstrap && !ui_version && !state.settings) void refreshSettings();
    if (strategies) useStrategies(strategies);
    else if (bootstrap && !ui_version && !state.strategyCatalog) void refreshStrategies();
  }
  if (trading && symbol === state.symbol && interval === state.interval) {
    if (candles) {
      if (data.partial_candles ?? after) {
        const bars = new Map(miniCandles.map((bar) => [bar.time, bar]));
        for (const bar of candles) bars.set(bar.time, bar);
        miniCandles = [...bars.values()].sort((left, right) => left.time - right.time).slice(-160);
      } else {
        miniCandles = candles;
        lastFullChart = performance.now();
      }
      renderCandles(miniCandles);
    }
    if (accounting) {
      miniTrading.update({ ...accounting, book: { ...accounting.book,
        fresh: accounting.book.fresh && freshSnapshot(snapshots[symbol]) } }, positionTrades());
    }
  }
  renderConnectivity();
  renderMarket();
  renderCapital();
  updateTimers();
  refreshChartLevels();
  renderSignals("recent-rows", state.signals.slice(0, 4));
  renderDiagnostics();
  emitEvents();
}

// Compact live frames omit the deadline and execution profile. Only use
// matching detail fields here, never replace a newer live trade status.
function positionTrades() {
  return state.trades.map((row) => {
    const detail = state.tradeDetails.get(row.id);
    if (!detail || row.status !== "OPEN") return row;
    return { deadline_at: detail.deadline_at, execution_profile: detail.execution_profile,
      order_id: detail.order_id, ...row };
  });
}

let chartRequest = 0;

function renderCandles(candles) {
  chart.setCandles(candles);
  refreshChartLevels();
  state.chartFresh = Boolean(candles.length);
  byId("chart-empty").hidden = state.chartFresh;
  if (!state.chartFresh) set("chart-empty", "Свечи ещё не поступили");
}

async function refreshCandles() {
  if (miniMode || state.view !== "terminal") return;
  const id = ++chartRequest;
  const { symbol, interval } = state;
  try {
    const result = await request(query(`/api/market/${symbol}/candles`, { interval, limit: 160 }));
    if (id !== chartRequest) return;
    renderCandles(asList(result));
  } catch (error) {
    if (id !== chartRequest || state.chartFresh) return;
    byId("chart-empty").hidden = false;
    set("chart-empty", error.message);
  }
}

let viewRequest = 0;

async function refreshView({ showError = false } = {}) {
  const id = ++viewRequest;
  const view = state.view;
  try {
    if (view === "positions") {
      const history = await request("/api/signals?confirmed=1&limit=4");
      if (id !== viewRequest) return;
      trackLimits(asList(history));
      renderLimits();
      if (state.trades.some((row) => row.status === "OPEN" && !row.deadline_at && !state.tradeDetails.has(row.id))) {
        const details = await request("/api/trades?limit=12");
        if (id !== viewRequest) return;
        state.tradeDetails = new Map(asList(details).map((row) => [row.id, row]));
      }
    } else if (view === "journal") {
      const [sessionId, symbol, action] = journalFilters.map((filter) => filter.value);
      const confirmed = state.journalScope === "confirmed";
      const filtered = Boolean(sessionId || symbol || action);
      byId("journal-reset").hidden = !filtered;
      const [history, result, trades] = await Promise.all([
        request("/api/sessions?limit=50"),
        request(query("/api/signals", { session_id: sessionId, symbol, action, confirmed: confirmed ? 1 : "", limit: 250 })),
        request(query("/api/trades", { session_id: sessionId, symbol, limit: 250 })),
      ]);
      if (id !== viewRequest) return;
      state.history = asList(history);
      renderSessions(state.history);
      const emptyText = filtered ? "По выбранным фильтрам сигналов нет."
        : confirmed ? "Подтверждённых сигналов пока нет." : "Решений пока нет.";
      renderSignals("journal-rows", asList(result), emptyText);
      renderTrades(asList(trades));
    } else if (view === "statistics") {
      const sessionId = byId("stats-session").value;
      const [history, result] = await Promise.all([
        request("/api/sessions?limit=50"),
        request(query("/api/stats", { session_id: sessionId })),
      ]);
      if (id !== viewRequest) return;
      state.history = asList(history);
      renderSessions(state.history);
      renderStats(result);
    } else if (view === "diagnostics") {
      const logs = await request("/api/logs?limit=80");
      if (id !== viewRequest) return;
      renderDiagnostics();
      renderLogs(asList(logs));
      if (miniMode) {
        const result = await request("/api/test-reports");
        if (id === viewRequest) set("mini-test-report", result.text);
      }
    } else if (view === "settings" && (!miniMode || state.settings)) {
      await refreshSettings();
    }
  } catch (error) {
    if (id === viewRequest && showError) toast(error.message, true);
  }
}

async function refreshSettings() {
  try {
    useSettings(await request("/api/settings"));
  } catch {
    renderSettings();
  }
}

function useSettings(settings) {
  state.settings = settings;
  renderSymbolChoices(settings.symbols);
  renderConnectivity();
  renderSettings();
  if (miniMode) renderDecision();
  renderDiagnostics();
}

function renderSymbolChoices(symbols) {
  if (!Array.isArray(symbols) || !symbols.length) return;
  state.symbols = symbols;
  if (!symbols.includes(state.symbol)) selectChart(symbols[0]);
  swapIfChanged("market-symbols", symbols.join(), () => symbols.map((symbol) => {
    const coin = node("button", symbol.replace("USDT", ""), "asset-button");
    coin.type = "button";
    coin.dataset.symbol = symbol;
    coin.setAttribute("aria-label", pair(symbol));
    coin.setAttribute("aria-pressed", String(symbol === state.symbol));
    return coin;
  }));
  if (miniMode) {
    swapIfChanged("mini-market-symbol", symbols.join(), () => symbols.map((symbol) => new Option(pair(symbol), symbol)));
    byId("mini-market-symbol").value = state.symbol;
  }
  const filter = byId("journal-symbol");
  const previous = filter.value;
  swapIfChanged("journal-symbol", symbols.join(), () => [
    new Option("Все контракты", ""), ...symbols.map((symbol) => new Option(symbol, symbol)),
  ]);
  if (symbols.includes(previous)) filter.value = previous;
}

function changeView() {
  const target = location.hash.slice(1);
  const previous = state.view;
  state.view = viewNames.includes(target) ? target : "terminal";
  for (const name of viewNames) byId(name).hidden = name !== state.view;
  for (const link of document.querySelectorAll(".nav-link")) {
    const additional = miniMode && ["statistics", "diagnostics"].includes(state.view) && link.dataset.view === "settings";
    if (link.dataset.view === state.view || additional) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (miniMode) {
    if (previous !== state.view) window.scrollTo(0, 0);
    if (state.view === "trading") chart.draw();
    void refreshDashboard();
  } else if (state.view === "terminal") {
    chart.draw();
    void refreshCandles();
  }
  void refreshView({ showError: true });
}

function selectChart(symbol = state.symbol, interval = state.interval) {
  if (!state.symbols.includes(symbol)) return;
  if (state.symbol === symbol && state.interval === interval) return;
  state.symbol = symbol;
  state.interval = interval;
  if (miniMode) byId("mini-market-symbol").value = symbol;
  miniCandles = [];
  lastFullChart = -Infinity;
  miniTrading?.selectSymbol(symbol);
  for (const button of document.querySelectorAll("[data-symbol].asset-button")) {
    button.setAttribute("aria-pressed", String(button.dataset.symbol === symbol));
  }
  for (const button of document.querySelectorAll("[data-interval]")) {
    button.setAttribute("aria-pressed", String(button.dataset.interval === interval));
  }
  state.chartFresh = false;
  chart.clear();
  byId("chart-empty").hidden = false;
  set("chart-empty", "Загрузка свечей…");
  renderMarket();
  updateTimers();
  if (miniMode) {
    if (state.view === "trading" || state.view === "positions") void refreshDashboard();
  } else {
    void refreshCandles();
    void refreshDashboard();
  }
}

function goToSymbol(symbol) {
  selectChart(symbol);
  const target = miniMode ? "#trading" : "#terminal";
  if (location.hash !== target) location.hash = target;
}

function showDialog(id) {
  const dialog = byId(id);
  if (!dialog.open) dialog.showModal();
}

function appendDefinition(grid, label, value) {
  const item = node("div");
  item.append(node("dt", label), node("dd", value ?? "—"));
  grid.append(item);
}

function detailGrid(values) {
  const grid = node("dl", "", "data-grid");
  for (const [label, value] of values) appendDefinition(grid, label, value);
  return grid;
}

function detailList(label, values) {
  if (!Array.isArray(values) || !values.length) return null;
  const section = node("section", "", "detail-section");
  const list = node("ul");
  for (const value of values) {
    const description = typeof value === "string" ? value : value?.text ?? value?.detail;
    if (description) list.append(node("li", description));
  }
  if (!list.children.length) return null;
  section.append(node("h3", label), list);
  return section;
}

function renderSignalDetails(signal) {
  const container = byId("detail-content");
  const cause = node("p", formatReason(signal.cancellation_reason ||
    (signal.limit_state && signal.status !== "EXPIRED" && limitOutcome(signal)) || signal.reason), "detail-reason");
  const rows = [
    ["Контракт", pair(signal.symbol)],
    ["Статус", signalStatus(signal)],
    ["Решение принято", date(signal.created_at)],
    ["Окно до", date(signal.expires_at)],
    ["Источник решения", providerText(signal.provider)],
    ["Задержка", unit(signal.latency_ms, "мс")],
  ];
  if (finite(signal.confirmed_at)) rows.splice(3, 0, ["Подтверждён", date(signal.confirmed_at)]);
  if (finite(signal.limit_posted_at)) rows.splice(4, 0, ["Лимит выставлен", time(signal.limit_posted_at)]);
  if (finite(signal.entry_low)) {
    rows.push(
      ["Вход, USDT", entryRange(signal)],
      ["Расчётный риск", unit(signal.risk_usdt, "USDT")],
      ["Объём позиции", unit(signal.notional_usdt, "USDT")],
      ["Резерв с комиссиями", unit(signal.reserved_usdt, "USDT")],
      ["Стоп, USDT", quotePrice(signal.stop_loss)],
      ["Цель, USDT", quotePrice(signal.take_profit)],
    );
  }
  if (signal.forecast) {
    const forecast = signal.forecast;
    const minutes = Math.round((forecast.target_at - forecast.observed_at) / 60000);
    const outcomes = { UP: "Рост", DOWN: "Снижение", TIE: "Цена та же", NO_QUOTE: "Нет котировки" };
    rows.push(
      ["Вероятность роста через " + minutes + " мин", unit(forecast.probability_up * 100, "%")],
      ["Вероятность снижения через " + minutes + " мин", unit(forecast.probability_down * 100, "%")],
      ["Ожидаемое движение", signed(forecast.expected_return_bps / 100, "%")],
      ["Исход прогноза", outcomes[forecast.outcome] ?? "Ожидается"],
      ["Ошибка Брайера", finite(forecast.brier) ? forecast.brier.toFixed(3) : "—"],
    );
    if (forecast.model_direction) rows.push(["Выбор модели", texts.actions[forecast.model_direction]]);
  }
  const badges = node("div", "", "signal-badges");
  badges.append(signalBadge(signal.action));
  if (signal.user_confirmed) badges.append(confirmationBadge());
  const children = [badges, cause];
  const chartText = chartContextText(signal);
  if (chartText) {
    const chartSection = node("section", "", "detail-section");
    const note = node("p", chartText, "decision-chart-context");
    note.classList.toggle("warning", chartContextWarning(signal));
    chartSection.append(node("h3", "Проверка по закрытым свечам"), note);
    children.push(chartSection);
  }
  children.push(detailGrid(rows));
  if (signal.forecast_reason && signal.forecast_reason !== signal.reason) {
    children.push(node("p", signal.forecast_reason, "muted"));
  }
  if (signal.invalidation && typeof signal.invalidation === "string") {
    const invalidation = node("section", "", "detail-section");
    invalidation.append(node("h3", "Условие отмены"), node("p", signal.invalidation, "muted"));
    children.push(invalidation);
  }
  const riskFlags = detailList("Проверки риска", signal.risk_flags);
  if (riskFlags) children.push(riskFlags);
  const evidence = detailList("Наблюдения", signal.evidence);
  if (evidence) children.push(evidence);
  const verifiedFacts = detailList("Числа, сверенные со снимком",
    signal.verified_facts?.map(({ field, value }) => `${field} = ${value}`));
  if (verifiedFacts) children.push(verifiedFacts);
  const snapshot = signal.snapshot;
  if (snapshot && typeof snapshot === "object") {
    const readings = node("section", "", "detail-section");
    readings.append(node("h3", "Данные, на которых принято решение"), detailGrid([
      ["Котировка", unit(snapshot.price, "USDT")],
      ["Источник", sourceText(snapshot.source)],
      ["Время котировки", date(snapshot.exchange_ts ?? snapshot.ts)],
      ["Свежесть", snapshot.fresh ? "Свежая" : "Устаревшая"],
      ["Изменение за 5 мин", finite(snapshot.indicators?.return_5m_pct) ? signed(snapshot.indicators.return_5m_pct, "%") : "—"],
      ["RSI (14)", number(snapshot.indicators?.rsi_14)],
    ]));
    children.push(readings);
  }
  container.replaceChildren(...children);
}

async function openDetails(signalId, cached) {
  const id = ++state.detailRequest;
  set("detail-title", "Подробности решения");
  if (cached) renderSignalDetails(cached);
  else byId("detail-content").replaceChildren(node("p", "Загрузка…", "muted"));
  showDialog("detail-dialog");
  try {
    const result = await request(`/api/signals/${encodeURIComponent(signalId)}`);
    if (id === state.detailRequest && byId("detail-dialog").open) renderSignalDetails(result);
  } catch (error) {
    if (id !== state.detailRequest || !byId("detail-dialog").open) return;
    if (cached) toast(error.message, true);
    else byId("detail-content").replaceChildren(node("p", error.message, "inline-warning"));
  }
}

function openEntry(signal = decisionSignal()) {
  if (!signalUsable(signal) || signal.limit_state || state.pending) return;
  state.selectedEntry = signal.id;
  const passive = signal.entry_kind === "POST_ONLY";
  const market = signal.entry_kind === "MARKET";
  const calculated = market || passive || signal.execution_profile === "sercrypto";
  const limitWindow = state.settings?.limit_ttl_seconds;
  byId("entry-price-field").hidden = calculated;
  byId("entry-automatic").hidden = !calculated;
  set("entry-automatic", market
    ? "Сразу после подтверждения симулятор проверит котировку и откроет виртуальную позицию по рынку. "
      + "Цена, объём, стоп и цель будут пересчитаны с учётом комиссии и проскальзывания."
    : passive
    ? "Ты подтверждаешь лимитную заявку. Позиция откроется только при исполнении. "
      + "Через 30 секунд после сигнала или сразу при позднем подтверждении симулятор перепроверит рынок и уточнит цену."
      + (finite(limitWindow) ? ` Если за ${number(limitWindow)} сек. лимит не исполнится, заявка истечёт.` : "")
    : "При подтверждении симулятор пересчитает вход по свежей котировке.");
  byId("entry-price").value = "";
  byId("entry-error").hidden = true;
  set("entry-description", `${pair(signal.symbol)} · ${texts.actions[signal.action]} · вход ${entryRange(signal)} USDT · стоп ${quotePrice(signal.stop_loss)} · цель ${quotePrice(signal.take_profit)} · ${unit(signal.notional_usdt, "USDT")} · ${signal.leverage}×`);
  showDialog("entry-dialog");
  if (calculated) byId("entry-form").querySelector('[type="submit"]').focus();
  else byId("entry-price").focus();
}

async function confirmEntry(event) {
  event.preventDefault();
  if (state.pending || !state.selectedEntry) return;
  const input = byId("entry-price").value.trim();
  const normalized = input.replace(/[\s\u00a0\u202f]/g, "").replace(",", ".");
  if (input && (!/^\d+(?:\.\d+)?$/.test(normalized) || !finite(Number(normalized)) || Number(normalized) <= 0)) {
    set("entry-error", "Укажи положительную цену числом, например 62500,50.");
    byId("entry-error").hidden = false;
    return;
  }
  state.pending = true;
  const submit = byId("entry-form").querySelector('[type="submit"]');
  submit.disabled = true;
  byId("entry-error").hidden = true;
  try {
    const result = await request(`/api/signals/${encodeURIComponent(state.selectedEntry)}/confirm`,
      input ? { price: Number(normalized) } : {});
    byId("entry-dialog").close();
    if (result?.limit_state) {
      trackLimits([result]);
      toast(limitOutcome(result) || pendingLimitText(result));
    } else {
      toast(result?.status === "CLOSED" ? "Эта позиция уже закрыта."
        : result?.status === "OPEN" ? `${pair(result.symbol)} · Позиция открыта · ${ruSmallPrice.format(result.entry_price)} USDT`
        : "Проверяем статус входа.");
      if (miniMode && result?.entry_kind === "MARKET" && result.status === "OPEN") {
        state.tradeDetails = new Map([[result.id, result]]);
        state.trades = [result, ...state.trades.filter((row) => row.id !== result.id)];
        miniTrading.renderItems(state.trades, []);
        location.hash = "positions";
        return; // changeView starts the positions stream with the order book.
      }
    }
    await refreshDashboard();
  } catch (error) {
    set("entry-error", error.message);
    byId("entry-error").hidden = false;
    await refreshDashboard();
  } finally {
    state.pending = false;
    submit.disabled = false;
    updateTimers();
  }
}

async function perform(path, notice) {
  if (state.pending) return;
  state.pending = true;
  audioReady();
  updateTimers();
  try {
    await request(path, {});
    if (notice) toast(notice);
    await refreshDashboard();
    await refreshView();
  } catch (error) {
    toast(error.message, true);
    await refreshDashboard();
  } finally {
    state.pending = false;
    updateTimers();
  }
}

function updateSession(action, message) {
  const current = session();
  if (!current || !activeSession()) return;
  if (action === "stop" && !window.confirm("Завершить сессию? Новые сигналы перестанут поступать.")) return;
  void perform(`/api/sessions/${encodeURIComponent(current.id)}/${action}`, message);
}

async function downloadReport(id) {
  try {
    const report = await request(`/api/sessions/${encodeURIComponent(id)}/report`);
    const blob = new Blob([`${JSON.stringify(report, null, 2)}\n`], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = node("a");
    link.href = url;
    link.download = `session-${String(id).replace(/[^a-z0-9_-]/gi, "")}.json`;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (error) {
    toast(error.message, true);
  }
}

byId("market-symbols").addEventListener("click", (event) => {
  const button = event.target.closest("[data-symbol]");
  if (button) selectChart(button.dataset.symbol);
});
for (const button of document.querySelectorAll(".interval")) {
  button.addEventListener("click", () => selectChart(state.symbol, button.dataset.interval));
}
for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => byId(button.dataset.close).close());
}
for (const filter of [...journalFilters, byId("stats-session")]) {
  filter.addEventListener("change", () => void refreshView({ showError: true }));
}
for (const button of journalScopeButtons) {
  button.addEventListener("click", () => {
    if (state.journalScope === button.dataset.journalScope) return;
    state.journalScope = button.dataset.journalScope;
    for (const scope of journalScopeButtons) scope.setAttribute("aria-pressed", String(scope === button));
    void refreshView({ showError: true });
  });
}
byId("journal-reset").addEventListener("click", () => {
  for (const filter of journalFilters) filter.value = "";
  journalFilters[0].focus();
  void refreshView({ showError: true });
});
byId("zoom-out").addEventListener("click", () => chart.zoom(1.25));
byId("zoom-in").addEventListener("click", () => chart.zoom(.8));
byId("chart-earlier").addEventListener("click", () => chart.pan(6));
byId("chart-later").addEventListener("click", () => chart.pan(-6));
byId("reset-chart").addEventListener("click", () => chart.latest());
byId("open-other-asset").addEventListener("click", (event) => goToSymbol(event.currentTarget.dataset.symbol));
byId("retry-button").addEventListener("click", () => {
  void refreshDashboard();
  void refreshCandles();
  void refreshView();
});
byId("refresh-diagnostics").addEventListener("click", () => {
  void refreshDashboard();
  void refreshView({ showError: true });
});
byId("start-session").addEventListener("click", () => void perform("/api/sessions/start", "Сессия началась."));
byId("pause-session").addEventListener("click", () => updateSession("pause", "Сессия на паузе."));
byId("resume-session").addEventListener("click", () => updateSession("resume", "Сессия продолжена."));
byId("stop-session").addEventListener("click", () => updateSession("stop", "Сессия завершена."));
byId("decision-details").addEventListener("click", () => {
  const signal = decisionSignal();
  if (signal) void openDetails(signal.id, signal);
});
byId("confirm-entry").addEventListener("click", () => openEntry());
byId("open-signal-market").addEventListener("click", () => {
  const signal = decisionSignal();
  if (!signalUsable(signal) || !state.symbols.includes(signal.symbol)) return;
  goToSymbol(signal.symbol);
  if (miniMode) miniTrading.prepareSignal(signal);
});
if (miniMode) {
  byId("mini-market-symbol").addEventListener("change", (event) => selectChart(event.target.value));
  byId("mini-reload").addEventListener("click", () => window.location.reload());
  byId("mini-close-terminal").addEventListener("click", () => window.Telegram?.WebApp?.close?.());
  byId("mini-hide-signal").addEventListener("click", () => {
    state.dismissedSignal = decisionSignal()?.id ?? null;
    renderDecision();
    byId("mini-show-signal").focus();
  });
  byId("mini-show-signal").addEventListener("click", () => {
    state.dismissedSignal = undefined;
    renderDecision();
    byId("mini-hide-signal").focus();
  });
}
byId("entry-form").addEventListener("submit", confirmEntry);
for (const button of ticketButtons) {
  button.addEventListener("click", () => void copyTicket(button.dataset.value));
}
for (const button of document.querySelectorAll("[data-open-capital]")) {
  button.addEventListener("click", () => {
    const capital = currentCapital();
    if (!capital) return;
    byId("capital-balance").value = capital.balance_usdt;
    byId("capital-leverage").value = capital.leverage;
    byId("capital-error").hidden = true;
    showDialog("capital-dialog");
  });
}

async function saveCapital(payload, message) {
  if (state.capitalBusy) return false;
  state.capitalBusy = true;
  renderCapital();
  try {
    state.settings = await request("/api/settings/capital", payload);
    if (state.sessionStatus) state.sessionStatus.capital = state.settings.capital;
    renderSettings();
    toast(message);
    await refreshDashboard();
    return true;
  } finally {
    state.capitalBusy = false;
    renderCapital();
  }
}

for (const button of leverageButtons) {
  button.addEventListener("click", async () => {
    const leverage = Number(button.dataset.leveragePreset);
    try { await saveCapital({ leverage }, `Плечо для новых позиций · ${leverage}×`); }
    catch (error) { toast(error.message, true); }
  });
}

byId("capital-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('[type="submit"]');
  button.disabled = true;
  byId("capital-error").hidden = true;
  try {
    const saved = await saveCapital({
      balance_usdt: byId("capital-balance").value.trim().replace(",", "."),
      leverage: Number(byId("capital-leverage").value),
    }, "Баланс и плечо сохранены.");
    if (saved) byId("capital-dialog").close();
  } catch (error) {
    set("capital-error", error.message);
    byId("capital-error").hidden = false;
  } finally {
    button.disabled = false;
  }
});
byId("entry-dialog").addEventListener("close", () => { state.selectedEntry = null; });
byId("close-position").addEventListener("click", () => {
  const trade = displayedTrade();
  if (trade && window.confirm("Закрыть виртуальную позицию по текущей цене?")) {
    void perform(`/api/trades/${encodeURIComponent(trade.id)}/close`);
  }
});
byId("strategy-choice").addEventListener("change", renderStrategyChoice);
byId("watchlist-open").addEventListener("click", () => {
  showDialog("watchlist-dialog");
  void refreshWatchlist();
  watchlistPoll = window.setInterval(refreshWatchlist, 2500);
});
byId("watchlist-dialog").addEventListener("close", () => window.clearInterval(watchlistPoll));
byId("strategy-details").addEventListener("click", () => {
  const card = state.strategyCatalog?.strategies.find((strategy) => strategy.id === byId("strategy-choice").value);
  if (!card) return;
  set("strategy-title", card.name);
  const content = [node("p", card.market, "muted"), node("p", card.summary)];
  for (const [title, key] of [["Условия входа", "entry"], ["Риск и выход", "risk"], ["Результаты тестов", "results"]]) {
    const list = node("ul");
    list.append(...card[key].map((value) => node("li", value)));
    content.push(node("h3", title), list);
  }
  byId("strategy-content").replaceChildren(...content);
  showDialog("strategy-dialog");
});
byId("strategy-apply").addEventListener("click", async () => {
  byId("strategy-apply").disabled = true;
  try {
    state.strategyCatalog = await request("/api/strategies/select", { strategy: byId("strategy-choice").value });
    await Promise.all([refreshSettings(), refreshDashboard()]);
  } catch (error) {
    toast(error.message, true);
  } finally {
    renderStrategyChoice();
  }
});
byId("sound-toggle").checked = state.sound;
byId("sound-toggle").addEventListener("change", (event) => {
  state.sound = event.target.checked;
  savePreference("terminal.sound", String(state.sound));
  if (state.sound) {
    audioReady();
    toast("Звуковые уведомления включены.");
  }
});
byId("notification-button").addEventListener("click", async () => {
  if (!("Notification" in window)) return;
  try {
    await Notification.requestPermission();
  } catch {
    toast("Браузер не выдал разрешение на уведомления.", true);
  }
  renderNotificationPermission();
});
document.addEventListener("pointerdown", audioReady, { passive: true });
document.addEventListener("keydown", audioReady);
window.addEventListener("hashchange", changeView);
let lastResumeRefresh = -Infinity;
function refreshAfterResume(fresh = false) {
  const resumed = performance.now();
  if (document.hidden || dashboardSuspended || (!fresh && resumed - lastResumeRefresh < 400)) return;
  lastResumeRefresh = resumed;
  const lastQuoteCheck = state.sessionStatus?.server_ts;
  const freshRequest = fresh || (miniMode && state.connected && finite(lastQuoteCheck)
    && now() - lastQuoteCheck > (state.settings?.quote_max_age_ms ?? 10_000));
  if (freshRequest) lastFullChart = -Infinity;
  void refreshDashboard({ reuse: !freshRequest });
  void refreshCandles();
  void refreshView();
  if (!miniMode && !state.settings && state.view !== "settings") void refreshSettings();
}

function syncMiniVisibility() {
  if (!miniMode) return false;
  const suspended = !telegramActive || document.hidden;
  if (suspended === dashboardSuspended) return false;
  dashboardSuspended = suspended;
  if (suspended) {
    dashboardRequest++;
    dashboardAbort?.abort();
    dashboardAbort = dashboardInFlight = null;
  }
  state.connected = false;
  state.resuming = true;
  state.connectionMessage = null;
  miniTrading.markStale();
  renderConnectivity();
  updateTimers();
  if (!suspended) refreshAfterResume(true);
  return true;
}

document.addEventListener("visibilitychange", () => {
  if (!syncMiniVisibility()) refreshAfterResume();
});
window.addEventListener("online", () => refreshAfterResume());
window.addEventListener("pageshow", (event) => {
  if (event.persisted && !syncMiniVisibility()) refreshAfterResume(miniMode);
});
telegramApp?.onEvent?.("deactivated", () => {
  telegramActive = false;
  syncMiniVisibility();
});
telegramApp?.onEvent?.("activated", () => {
  telegramActive = true;
  if (!syncMiniVisibility()) refreshAfterResume();
});
if (miniMode) window.addEventListener("focus", () => {
  if (!syncMiniVisibility()) refreshAfterResume();
});
if (telegramApp && !telegramApp.isVersionAtLeast?.("8.0")) {
  telegramApp.onEvent?.("viewportChanged", ({ isStateStable } = {}) => {
    if (isStateStable && !syncMiniVisibility()) refreshAfterResume();
  });
}

async function pollDashboard() {
  const started = performance.now();
  if (!document.hidden && !dashboardSuspended) {
    await Promise.allSettled([refreshDashboard({ reuse: true }), refreshCandles()]);
  }
  const delay = !miniMode || document.hidden || dashboardSuspended ? 2000 :
    state.connected ? Math.max(250, 2000 - (performance.now() - started)) : 1000;
  window.setTimeout(pollDashboard, delay);
}

async function pollView() {
  if (!dashboardSuspended) await refreshView();
  window.setTimeout(pollView, 6500);
}

renderNotificationPermission();
renderSettings();
renderDiagnostics();
changeView();
if (miniMode) window.setTimeout(pollDashboard, 2000);
else {
  void refreshSettings();
  void refreshStrategies();
  void pollDashboard();
}
window.setTimeout(pollView, 6500);
window.setInterval(updateTimers, 650);
