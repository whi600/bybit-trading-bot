const find = (id) => document.getElementById(id);
const money = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 8 });
const show = (value) => Number.isFinite(value) ? money.format(value) : "—";
const netAmount = new Intl.NumberFormat("ru-RU", {
  signDisplay: "exceptZero", minimumFractionDigits: 2, maximumFractionDigits: 4,
});
const netRatio = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const sideNames = { LONG: "Long", SHORT: "Short" };
const kinds = { MARKET: "Рыночная", LIMIT: "Лимитная", CONDITIONAL: "Условная" };
const states = { OPEN: "Позиция", NEW: "Ожидает", TRIGGERED: "Сработала", FILLED: "Позиция открыта",
  REJECTED: "Заявка отклонена", CLOSED: "Позиция закрыта", CANCELLED: "Заявка отменена" };

// Live frames include only the latest four signals and active orders. The
// journal can arrive out of order, so an older response must not reopen an order.
export function mergeLimits(previous, incoming) {
  const rows = new Map(previous.map((row) => [row.id, row]));
  for (const row of incoming) {
    if (!["QUEUED", "RESTING"].includes(row.limit_state)) continue;
    const old = rows.get(row.id);
    if (old && old.status !== "ACTIVE" && row.status !== "CONFIRMED") continue;
    if (old?.limit_state === "RESTING" && row.status === "ACTIVE" && row.limit_state === "QUEUED") continue;
    rows.set(row.id, row);
  }
  return [...rows.values()].sort((a, b) => (b.confirmed_at ?? b.created_at) - (a.confirmed_at ?? a.created_at))
    .slice(0, 4);
}

export function limitOutcome(row) {
  if (row.status === "CONFIRMED") return "Лимит исполнен. Вход по сигналу состоялся.";
  if (row.status === "CANCELLED") return row.cancellation_reason || "Заявка отменена до исполнения. Позиция не открылась.";
  if (row.status === "EXPIRED") return row.limit_state === "QUEUED"
    ? "Срок истёк до выставления заявки. Позиция не открылась."
    : "Лимит истёк без входа. Котировка и встречная сделка не прошли за лимит в одну и ту же секунду.";
  return "";
}

// Executed signals are represented by their trade, never by a second order.
export function recentOutcomes(limits, trades) {
  const completed = limits.filter((row) => ["CANCELLED", "EXPIRED"].includes(row.status));
  const closed = trades.filter((row) => row.status === "CLOSED");
  const timestamp = (row) => row.closed_at ?? row.confirmed_at ?? row.created_at;
  return [...completed, ...closed].sort((a, b) => timestamp(b) - timestamp(a)).slice(0, 3);
}

function node(tag, text, css = "") {
  const el = document.createElement(tag);
  if (css) el.className = css;
  el.textContent = text;
  return el;
}

export function createMiniTrading(request, refreshDashboard, loadPreference, savePreference, now, getSettings, signals) {
  const ticket = find("mini-ticket");
  const dialog = find("mini-action");
  const notice = find("mini-order-result");
  const kind = find("mini-kind");
  const ratio = find("mini-ratio");
  const risk = find("mini-risk");
  const sizeMode = find("mini-size-mode");
  const submit = find("mini-order-submit");
  const context = find("mini-signal-context");
  const fields = find("mini-ticket-fields");
  const leverageButton = find("mini-ticket-leverage");
  const manualOrder = find("mini-manual-order");
  const costPreview = find("mini-cost-preview");
  const sides = ticket.querySelectorAll("[data-mini-side]");
  let symbol = "BTCUSDT", action = "LONG", book = null, waiting = false, lastItems = "", imported = null, leverage = null;
  let pendingOrderRequest = null;
  const preferredRatio = loadPreference("terminal.paperRatio");
  if (["3", "4", "manual"].includes(preferredRatio)) ratio.value = preferredRatio;
  const preferredRisk = loadPreference("terminal.paperRiskPercent");
  if (Number(preferredRisk) > 0 && Number.isFinite(Number(preferredRisk))) risk.value = preferredRisk.replace(".", ",");

  function positive(id) {
    const value = find(id).value.trim().replace(",", ".");
    return /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(value) && Number.isFinite(Number(value)) && Number(value) > 0
      ? value : null;
  }

  function levels(action) {
    const long = action === "LONG";
    const entry = kind.value === "MARKET" ? book?.[long ? "asks" : "bids"]?.[0]?.[0]
      : Number(positive(kind.value === "LIMIT" ? "mini-limit" : "mini-trigger"));
    const reference = entry > 0 ? entry : null;
    if (ratio.value === "manual") {
      return { entry: reference, stop: Number(positive("mini-stop-loss")) || null,
        target: Number(positive("mini-take-profit")) || null };
    }
    return ratioLevels(action, reference);
  }

  function ratioLevels(action, reference) {
    const distance = reference * Number(positive("mini-risk")) / 100;
    if (!(distance > 0)) return { entry: reference, stop: null, target: null };
    const direction = action === "LONG" ? 1 : -1;
    const stop = reference - direction * distance;
    const target = reference + direction * distance * Number(ratio.value);
    return { entry: reference, stop: stop > 0 ? stop : null, target: target > 0 ? target : null };
  }

  function estimateResult(prices) {
    const settings = getSettings();
    const size = Number(positive("mini-notional"));
    if (!(size > 0 && prices.entry > 0) || !Number.isFinite(settings?.fee_bps)
        || !Number.isFinite(settings?.slippage_bps)) return "";
    const fee = settings.fee_bps / 10_000;
    const slip = settings.slippage_bps / 10_000;
    const side = action === "LONG" ? 1 : -1;
    const quantity = sizeMode.value === "COIN" ? size : size / prices.entry;
    const entry = kind.value === "LIMIT" ? prices.entry : prices.entry * (1 + side * slip);
    const exits = ratio.value === "manual" ? prices : ratioLevels(action, entry);
    const net = (level) => {
      const fill = level * (1 - side * slip);
      return quantity * (side * (fill - entry) - fee * (entry + fill));
    };
    const stop = exits.stop > 0 ? net(exits.stop) : null;
    const target = exits.target > 0 ? net(exits.target) : null;
    const parts = [];
    if (stop !== null) parts.push(`Стоп ${netAmount.format(stop)} USDT`);
    if (target !== null) parts.push(`цель ${netAmount.format(target)} USDT`);
    if (stop < 0 && target > 0) parts.push(`чистое отношение ${netRatio.format(target / -stop)}:1`);
    return parts.length ? `Оценка после расходов · ${parts.join(" · ")}` : "";
  }

  function renderLevels() {
    const manual = ratio.value === "manual";
    find("mini-risk-row").hidden = manual;
    find("mini-ratio-preview").hidden = manual;
    find("mini-manual-levels").hidden = !manual;
    const prices = levels(action);
    if (!manual) {
      for (const [field, value] of Object.entries(prices)) {
        const output = find(`mini-${field}-price`);
        const text = show(value);
        if (output.textContent !== text) output.textContent = text;
      }
    }
    const cost = imported?.cost_preview;
    const estimate = imported ? (cost
      ? `Оценка по сигналу · стоп ${netAmount.format(-cost.loss_at_stop_usdt)} USDT · цель ${netAmount.format(cost.net_at_target_usdt)} USDT`
      : "") : estimateResult(prices);
    costPreview.hidden = !estimate;
    if (costPreview.textContent !== estimate) costPreview.textContent = estimate;
  }

  function refreshActions() {
    if (!imported) {
      submit.disabled = waiting || !book?.fresh || (kind.value === "MARKET" && book.depth_pending === true);
      return;
    }
    const signal = signals.find(imported.id);
    if (signal && signal !== imported) showSignalPlan(signal);
    submit.disabled = waiting || !signals.canConfirm(signal);
    let status = signal?.limit_state ? limitOutcome(signal) : signal?.cancellation_reason || "Сигнал недоступен";
    if (signal?.status === "CONFIRMED") status = "Вход исполнен";
    if (signal?.status === "ACTIVE") {
      if (signal.limit_state) status = signal.expires_at <= now() ? "Уточняем результат заявки"
        : signal.limit_state === "QUEUED" ? "Ждём выставления заявки" : "Лимит выставлен. Ждём исполнения";
      else if (signal.expires_at > now()) status = "Виртуальный вход по сигналу";
    }
    if (context.textContent !== status) context.textContent = status;
  }

  function chooseSide(next) {
    action = next;
    for (const button of sides) button.setAttribute("aria-pressed", String(button.dataset.miniSide === action));
    submit.classList.toggle("mini-long", action === "LONG");
    submit.classList.toggle("mini-short", action === "SHORT");
    submit.textContent = imported ? "Проверить вход по сигналу" : `Проверить заявку ${sideNames[action]}`;
    renderLevels();
  }

  function clearSignalPlan() {
    if (!imported) return;
    imported = null;
    context.hidden = true;
    fields.disabled = false;
    leverageButton.removeAttribute("data-capital-locked");
    leverageButton.disabled = false;
    leverageButton.textContent = leverage ? `Плечо ×${leverage}` : "Плечо · —";
    manualOrder.hidden = true;
    ratio.value = loadPreference("terminal.paperRatio") || "3";
    sizeMode.value = "USDT";
    kind.value = "MARKET";
    for (const id of ["mini-notional", "mini-limit", "mini-trigger", "mini-stop-loss", "mini-take-profit"]) find(id).value = "";
    chooseSide(action);
    showOrderFields();
    refreshActions();
  }
  manualOrder.addEventListener("click", clearSignalPlan);

  function preview(text, action, feedback = notice) {
    if (waiting || dialog.open) return;
    find("mini-action-details").textContent = text;
    dialog.returnValue = "cancel";
    dialog.addEventListener("close", async () => {
      if (dialog.returnValue !== "execute") return;
      waiting = true;
      refreshActions();
      try {
        const result = await action();
        const text = result?.reason || (result?.status ? states[result.status] || result.status : "Готово");
        feedback.textContent = result?.status === "FILLED" && result.reward_multiple
          ? `${text}. Вход ${show(result.fill_price)} · стоп ${show(result.stop_loss)} · цель ${show(result.take_profit)}`
          : text;
      } catch (error) {
        feedback.textContent = error.message;
      } finally {
        waiting = false;
        refreshActions();
        void refreshDashboard();
      }
    }, { once: true });
    dialog.showModal();
  }

  function depth(id, quotes, side) {
    const peak = Math.max(...quotes.map((row) => row[1]), 1);
    const rows = quotes.map(([level, size]) => {
      const line = node("div", "", `mini-depth-row mini-${side}`);
      const fill = node("progress", "", "mini-depth-fill");
      fill.max = peak;
      fill.value = size;
      line.append(fill, node("span", show(level)), node("span", show(size)));
      return line;
    });
    find(id).replaceChildren(...rows);
  }

  function renderItems(trades, orders) {
    const list = find("mini-open-items");
    const queue = orders.filter((row) => ["NEW", "TRIGGERED"].includes(row.status));
    const positions = trades.filter((row) => row.status === "OPEN");
    const items = [...positions, ...queue];
    const signature = JSON.stringify(items.map(({ id, status, entry_price, stop_loss, take_profit, deadline_at, pending_market_exit }) =>
      [id, status, entry_price, stop_loss, take_profit, deadline_at, pending_market_exit]));
    if (signature === lastItems) return;
    lastItems = signature;
    if (queue.length + positions.length === 0) {
      list.replaceChildren(node("p", "Нет открытых позиций и ручных заявок.", "muted"));
      return;
    }
    list.replaceChildren(...items.map((row) => {
      const active = row.status === "OPEN";
      const line = node("div", "", "mini-open-row");
      const text = node("div", "");
      const origin = active && !row.session_id?.startsWith("manual:") ? "По сигналу" : "Ручной вход";
      text.append(node("strong", `${row.symbol.replace("USDT", "/USDT")} · ${sideNames[row.action]}`),
        node("p", active ? `${origin} · Вход ${show(row.entry_price)} · Стоп ${show(row.stop_loss)} · Цель ${show(row.take_profit)}`
          : `${states[row.status]} · ${kinds[row.kind]} · ${show(row.quantity)} монет`, "muted"));
      if (active && row.deadline_at && (row.order_id || ["level-hold", "sercrypto"].includes(row.execution_profile))) {
        const clock = (ms) => new Date(ms).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
        const after = row.opened_at + 30 * 60_000;
        const timing = after < row.deadline_at ? `Выход при чистой прибыли с ${clock(after)} · ` : "";
        text.append(node("p", `${timing}Крайний срок ${clock(row.deadline_at)}`, "muted"));
      }
      if (row.pending_market_exit) {
        text.append(node("p", row.pending_market_exit.reason === "SL"
          ? "Стоп сработал. Ждём достаточный объём в стакане."
          : "Цель достигнута. Ждём достаточный объём в стакане.", "muted"));
      }
      const button = node("button", active ? "Закрыть" : "Отменить", "button secondary");
      button.type = "button";
      button.addEventListener("click", () => {
        const route = active ? `/api/trades/${row.id}/close` : `/api/paper/orders/${row.id}/cancel`;
        preview(active ? `Закрыть виртуальную позицию ${row.symbol}?` : `Отменить заявку ${row.symbol}?`,
          () => request(route, {}), find("mini-position-result"));
      });
      line.append(text, button);
      return line;
    }));
  }

  function selectSymbol(nextSymbol) {
    if (symbol === nextSymbol) return;
    symbol = nextSymbol;
    clearSignalPlan();
    find("mini-ticket-symbol").textContent = symbol.replace("USDT", "/USDT");
    for (const id of ["mini-limit", "mini-trigger", "mini-stop-loss", "mini-take-profit"]) find(id).value = "";
    update(null);
  }

  function showSignalPlan(signal) {
    imported = signal;
    const values = signal.copy_values || {};
    context.hidden = false;
    fields.disabled = true;
    leverageButton.setAttribute("data-capital-locked", "");
    leverageButton.disabled = true;
    leverageButton.textContent = `Плечо ×${signal.leverage}`;
    manualOrder.hidden = false;
    kind.value = signal.entry_kind === "POST_ONLY" ? "LIMIT" : "MARKET";
    ratio.value = "manual";
    sizeMode.value = "COIN";
    find("mini-notional").value = values.quantity || "";
    find("mini-limit").value = values.entry || values.entry_range || "";
    find("mini-stop-loss").value = values.stop || "";
    find("mini-take-profit").value = values.target || "";
    chooseSide(signal.action);
    showOrderFields();
  }

  function prepareSignal(signal) {
    selectSymbol(signal.symbol);
    if (!signal.copy_values?.plan) return;
    showSignalPlan(signal);
    refreshActions();
  }

  function update(data, trades) {
    if (data) {
      leverage = data.leverage;
      if (!imported) leverageButton.textContent = `Плечо ×${leverage}`;
      renderItems(trades, data.orders);
    }
    if (data?.book?.fresh) {
      book = data.book;
      const spread = book.asks[0] && book.bids[0] ? book.asks[0][0] - book.bids[0][0] : null;
      find("mini-book-spread").textContent = book.depth_pending ? "Загружаем полный стакан" : `Спред · ${show(spread)}`;
      depth("mini-asks", [...book.asks].reverse(), "sell");
      depth("mini-bids", book.bids, "buy");
    } else if (data) {
      markStale();
      return;
    } else {
      book = null;
      find("mini-asks").replaceChildren();
      find("mini-bids").replaceChildren();
      find("mini-book-spread").textContent = "Ожидаем актуальную котировку";
    }
    renderLevels();
    refreshActions();
  }

  function markStale() {
    book = null;
    find("mini-book-spread").textContent = "Ждём свежие котировки";
    renderLevels();
    refreshActions();
  }

  function expireQuote(maxAge) {
    if (book && now() - book.ts > maxAge) markStale();
    if (imported) refreshActions();
  }

  find("mini-ticket-symbol").textContent = "BTC/USDT";
  for (const button of sides) button.addEventListener("click", () => {
    if (action !== button.dataset.miniSide) clearSignalPlan();
    chooseSide(button.dataset.miniSide);
  });
  function showOrderFields() {
    find("mini-limit-row").hidden = kind.value !== "LIMIT";
    find("mini-trigger-row").hidden = kind.value !== "CONDITIONAL";
    renderLevels();
    refreshActions();
  }
  kind.addEventListener("change", showOrderFields);
  ratio.addEventListener("change", () => {
    savePreference("terminal.paperRatio", ratio.value);
    renderLevels();
  });
  risk.addEventListener("change", () => {
    const valid = positive("mini-risk");
    if (valid) savePreference("terminal.paperRiskPercent", valid);
  });
  for (const id of ["mini-risk", "mini-limit", "mini-trigger", "mini-notional", "mini-stop-loss", "mini-take-profit"]) {
    find(id).addEventListener("input", renderLevels);
  }
  sizeMode.addEventListener("change", renderLevels);
  ticket.addEventListener("submit", (event) => {
    event.preventDefault();
    if (imported) {
      const signal = signals.find(imported.id);
      if (signals.canConfirm(signal)) signals.open(signal);
      return;
    }
    if (!book?.fresh || waiting) return;
    const order = { symbol, action, kind: kind.value, size_mode: sizeMode.value };
    const fields = [["notional", "mini-notional"]];
    if (ratio.value === "manual") fields.push(["stop_loss", "mini-stop-loss"], ["take_profit", "mini-take-profit"]);
    if (kind.value === "LIMIT") fields.push(["limit_price", "mini-limit"]);
    if (kind.value === "CONDITIONAL") fields.push(["trigger_price", "mini-trigger"]);
    for (const [key, id] of fields) {
      const value = positive(id);
      if (!find(id).value.trim() && ["stop_loss", "take_profit"].includes(key)) continue;
      if (!value) {
        notice.textContent = "Проверь объём и цены в форме.";
        find(id).focus();
        return;
      }
      order[key] = value;
    }
    const sizeUnits = sizeMode.value === "COIN" ? "монет" : "USDT";
    let text = `${symbol.replace("USDT", "/USDT")} · ${sideNames[action]}\nРучная заявка · ${kinds[order.kind]} · ${order.notional} ${sizeUnits}`;
    if (order.limit_price) text += ` · Лимит ${order.limit_price}`;
    if (order.trigger_price) text += ` · Срабатывание ${order.trigger_price}`;
    if (ratio.value !== "manual") {
      const prices = levels(order.action);
      if (!prices.stop || !prices.target) {
        notice.textContent = "Укажи расстояние до стопа, при котором обе цены будут положительными.";
        risk.focus();
        return;
      }
      order.reward_multiple = Number(ratio.value);
      order.risk_percent = positive("mini-risk");
      text += `\n${ratio.value}:1 · стоп ${show(prices.stop)} · цель ${show(prices.target)} USDT`;
    } else {
      if (order.stop_loss) text += `\nСтоп ${order.stop_loss}`;
      if (order.take_profit) text += ` · Цель ${order.take_profit}`;
    }
    text += "\nПосле 30 минут — выход при первом чистом плюсе. Максимум 90 минут с исполнения.";
    const estimate = estimateResult(levels(action));
    if (estimate) text += `\n${estimate}`;
    preview(text, async () => {
      const signature = JSON.stringify(order);
      if (pendingOrderRequest?.signature !== signature) {
        const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
        pendingOrderRequest = { signature, id };
      }
      const result = await request("/api/paper/orders", { ...order, request_id: pendingOrderRequest.id });
      pendingOrderRequest = null;
      return result;
    });
  });
  renderLevels();
  return { selectSymbol, update, markStale, expireQuote, prepareSignal, renderItems };
}
