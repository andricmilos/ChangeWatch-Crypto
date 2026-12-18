"use strict";

// Virtual trading panel (partials/paper_panel.html) on the dashboard and the pair page.
// - made-up EUR only: every label, button and confirmation says VIRTUELNO;
// - an order is never sent straight away: "Pregled" asks POST /api/paper/preview, and only
//   "Potvrdi" sends the same body to POST /api/paper/orders/market. The server executes at
//   its own live price, never at the one the preview showed;
// - the account arrives whole in every paper_account_updated message; paper_trade adds a row
//   to the history and paper_reset clears it. After a reconnect everything is loaded again,
//   because messages sent while the socket was down are lost;
// - amounts arrive as strings; Number() is used only to format them for display;
// - with PAPER_TRADING_ENABLED=false the form and the reset are not shown;
// - a limit order has a fixed price, so it is placed without a preview: the form shows what
//   it would reserve, and paper_limit_order_updated keeps the list of open orders current;
// - 25% / 50% / 75% / Max only fill the field (exactly, from the server's strings) and ask for
//   a preview; the server still sizes and checks the order, and only "Potvrdi" executes it.
// - the statistics row (dashboard only) loads GET /api/paper/stats again after
//   paper_account_updated, at most once a second, since prices move the account constantly.
// - stop-loss / take-profit (SPEC 17.9a) are edited in one small form per position; the
//   server checks them against the live bid and sells by itself, so the browser only shows
//   the distance from the current price and a toast when paper_trade says an exit sold.

const paperPanel = (() => {
  const TRADES_LIMIT = 50;
  const EQUITY_RELOAD_MS = 60000;
  // A trade arrives as paper_trade right after the order's own response; one reload covers both.
  const EQUITY_RELOAD_DELAY_MS = 500;
  const STATS_MIN_INTERVAL_MS = 1000;
  const DAY_MS = 86400000;
  const EQUITY_PERIOD_MS = { "24h": DAY_MS, "7d": 7 * DAY_MS, all: null };
  const PRICE_SOURCE_LABELS = {
    ask: "prodajna cena (ask)",
    bid: "kupovna cena (bid)",
    last: "poslednja cena",
    limit: "limit cena",
  };
  const SIDE_LABELS = { buy: "Kupovina", sell: "Prodaja" };
  const EXIT_LABELS = { stop_loss: "Stop-loss", take_profit: "Take-profit" };
  const TOAST_DURATION_MS = 10000;
  const REASON_MAX_LENGTH = 200;
  const REASON_TOO_LONG = `Razlog može imati najviše ${REASON_MAX_LENGTH} znakova.`;
  const LIMIT_HINTS = {
    buy: "Kupovina se izvršava po limit ceni kad prodajna cena (ask) padne na nju ili ispod.",
    sell: "Prodaja se izvršava po limit ceni kad kupovna cena (bid) poraste do nje ili iznad.",
  };
  const RESERVATION_END = "dok se nalog ne izvrši ili ne otkaže.";
  const ACCOUNT_CHANGED_MESSAGE =
    "Nalog je zajednički i upravo se promenio – napravi novi pregled pre potvrde.";
  const STALE_PRICE_MESSAGE =
    "Cena nije aktuelna – nalog nije izvršen. Pokušaj ponovo za nekoliko sekundi.";
  // Pydantic's messages for the order body, matched by a part of the English text.
  const VALIDATION_MESSAGES = [
    ["decimal places", "Previše decimala: iznos u EUR najviše 2, količina najviše 8."],
    ["greater than 0", "Iznos mora biti veći od 0."],
    ["less than or equal", "Iznos može biti najviše 1.000.000.000."],
    ["valid decimal", "Unesi broj, npr. 250 ili 0,5."],
    ["Unsupported symbol", "Par nije podržan."],
    ["Reason must be at most", REASON_TOO_LONG],
  ];
  const tradeTimeFormat = new Intl.DateTimeFormat(LOCALE, {
    dateStyle: "short",
    timeStyle: "medium",
  });

  const panel = document.getElementById("paper-panel");
  const byId = (id) => document.getElementById(id);
  const elements = panel && {
    loading: byId("paper-loading"),
    loadError: byId("paper-load-error"),
    disabled: byId("paper-disabled"),
    overview: byId("paper-overview"),
    overviewNote: byId("paper-overview-note"),
    tradeStats: byId("paper-trade-stats"),
    pairPosition: byId("paper-pair-position"),
    pairActions: byId("paper-pair-actions"),
    form: byId("paper-form"),
    symbol: panel.querySelector('#paper-form [name="symbol"]'),
    typeButtons: [...panel.querySelectorAll("[data-order-type]")],
    sideButtons: [...panel.querySelectorAll("[data-side]")],
    modeGroup: panel.querySelector(".paper-mode"),
    modeButtons: [...panel.querySelectorAll("[data-mode]")],
    amount: byId("paper-amount"),
    amountLabel: byId("paper-amount-label"),
    percentButtons: [...panel.querySelectorAll("[data-percent]")],
    limitField: byId("paper-limit-field"),
    limitPrice: byId("paper-limit-price"),
    limitHint: byId("paper-limit-hint"),
    reason: byId("paper-reason"),
    reasonCount: byId("paper-reason-count"),
    available: byId("paper-available"),
    reservation: byId("paper-reservation"),
    submit: byId("paper-submit"),
    sellAll: byId("paper-sell-all"),
    preview: byId("paper-preview"),
    confirm: byId("paper-confirm"),
    cancel: byId("paper-cancel"),
    formError: byId("paper-form-error"),
    formSuccess: byId("paper-form-success"),
    equityChart: byId("paper-equity-chart"),
    equityMessage: byId("paper-equity-message"),
    equityButtons: [...panel.querySelectorAll("[data-equity-period]")],
    positions: byId("paper-positions"),
    positionsBody: byId("paper-positions-body"),
    positionsEmpty: byId("paper-positions-empty"),
    trades: byId("paper-trades"),
    tradesBody: byId("paper-trades-body"),
    tradesEmpty: byId("paper-trades-empty"),
    tradesExport: byId("paper-trades-export"),
    tradesExportError: byId("paper-trades-export-error"),
    limitOrders: byId("paper-limit-orders"),
    limitEmpty: byId("paper-limit-empty"),
    limitTable: byId("paper-limit-table"),
    limitBody: byId("paper-limit-body"),
    limitError: byId("paper-limit-error"),
    reset: byId("paper-reset"),
    resetOpen: byId("paper-reset-open"),
    resetConfirm: byId("paper-reset-confirm"),
    resetQuestion: byId("paper-reset-question"),
    resetYes: byId("paper-reset-yes"),
    resetNo: byId("paper-reset-no"),
    resetError: byId("paper-reset-error"),
    exitsOpen: panel.querySelector(".paper-exits-open"),
    exitsForm: byId("paper-exits-form"),
    exitsTitle: byId("paper-exits-title"),
    exitsPrice: byId("paper-exits-price"),
    exitsStopLoss: byId("paper-exits-stop-loss"),
    exitsTakeProfit: byId("paper-exits-take-profit"),
    exitsStopLossDistance: byId("paper-exits-stop-loss-distance"),
    exitsTakeProfitDistance: byId("paper-exits-take-profit-distance"),
    exitsSave: byId("paper-exits-save"),
    exitsClear: byId("paper-exits-clear"),
    exitsCancel: byId("paper-exits-cancel"),
    exitsError: byId("paper-exits-error"),
  };
  // The pair page shows one pair; the dashboard the whole account.
  const fixedSymbol = panel?.dataset.symbol ?? null;

  const state = {
    config: null,
    account: null,
    // Newest first, at most TRADES_LIMIT, unique by id.
    trades: [],
    orderType: "market",
    side: "buy",
    mode: "eur",
    // The body the shown preview was made for; "Potvrdi" sends exactly this.
    pendingOrder: null,
    // Bumped on every change of the form, so a late preview answer is dropped.
    formVersion: 0,
    busy: false,
    // Bumped by every account message, so an older GET answer never overwrites it.
    accountVersion: 0,
    // Bumped by every trades load and by a reset, so an older answer is dropped.
    tradesLoadId: 0,
    // id -> open limit order (of the pair, on the pair page).
    limitOrders: new Map(),
    // paper_limit_order_updated messages that arrive while the list loads are applied after it.
    limitLoadId: 0,
    limitLoading: false,
    limitBuffer: [],
    equityPeriod: "24h",
    equityRequestId: 0,
    equityReloadTimer: null,
    statsRequestId: 0,
    // While set, another stats load waits; statsDue says one was asked for meanwhile.
    statsTimer: null,
    statsDue: false,
    chart: null,
    series: null,
    connectedBefore: false,
    // The position whose stop-loss / take-profit form is open; null while it is closed.
    exitsSymbol: null,
    exitsBusy: false,
    // The trade whose reason is being edited in the history, with the unsaved text; it
    // survives re-renders of the table (a new trade arriving meanwhile).
    reasonEdit: null,
  };
  // Called with every new account, e.g. so the chart can draw the exit levels.
  const accountListeners = [];

  // ---------- Formatting ----------

  function formatEur(value, signed = false) {
    const formatted = formatNumber(value, 2, signed, 2);
    return formatted === MISSING ? MISSING : `${formatted} €`;
  }

  // The step size decides the decimals; until it is known, up to 8 without trailing zeros.
  function formatPaperQuantity(value, symbol) {
    const decimals = quantityDecimals(symbol) ?? 8;
    return formatNumber(value, decimals, false, 0);
  }

  function displayName(symbol) {
    if (symbol === fixedSymbol) return panel.dataset.display;
    const option = [...(elements.symbol.options ?? [])].find((item) => item.value === symbol);
    if (option) return option.textContent;
    return symbol.endsWith("EUR") ? `${symbol.slice(0, -3)}/EUR` : symbol;
  }

  function baseAsset(symbol) {
    return displayName(symbol).split("/")[0];
  }

  function quantityText(value, symbol) {
    const formatted = formatPaperQuantity(value, symbol);
    return formatted === MISSING ? MISSING : `${formatted} ${baseAsset(symbol)}`;
  }

  // "-249.72" -> "249.72", exact on the string.
  function absolute(value) {
    return value.replace(/^-/, "");
  }

  // SQLite drops the time zone, so a time may come without an offset; it is always UTC.
  function parseUtc(iso) {
    return Date.parse(/(Z|[+-]\d\d:\d\d)$/i.test(iso) ? iso : `${iso}Z`);
  }

  function setSigned(container, field, text, value) {
    setCell(container, field, text, value ?? "");
  }

  // ---------- Exact amounts ----------

  // A decimal string from the server ("9750.28", "0E-8") as a whole number of 10^-decimals,
  // cut toward zero, so a share of a balance is never rounded up past it; null if not a number.
  function toUnits(text, decimals) {
    const match = /^(-?)(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i.exec(String(text ?? "").trim());
    if (!match || match[2] + (match[3] ?? "") === "") return null;
    const [, sign, integer, fraction = "", exponent = "0"] = match;
    const digits = integer + fraction;
    const kept = integer.length + Number(exponent) + decimals;
    let units = 0n;
    if (kept >= digits.length) {
      units = BigInt(digits + "0".repeat(kept - digits.length));
    } else if (kept > 0) {
      units = BigInt(digits.slice(0, kept));
    }
    return sign ? -units : units;
  }

  // 1234500n with 8 decimals -> "0.012345": a dot and no trailing zeros, as the API takes it.
  function fromUnits(units, decimals) {
    const text = units.toString().padStart(decimals + 1, "0");
    if (decimals === 0) return text;
    const fraction = text.slice(-decimals).replace(/0+$/, "");
    const integer = text.slice(0, -decimals);
    return fraction ? `${integer}.${fraction}` : integer;
  }

  // ---------- Requests ----------

  function jsonRequest(method, body) {
    return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  }

  async function errorMessage(response) {
    if (response.status === 429) {
      const seconds = response.headers.get("Retry-After");
      return seconds
        ? `Previše zahteva. Pokušaj ponovo za ${seconds} s.`
        : "Previše zahteva. Pokušaj ponovo malo kasnije.";
    }
    if (response.status === 503) return STALE_PRICE_MESSAGE;
    let detail = null;
    try {
      ({ detail } = await response.json());
    } catch (error) {
      console.warn(`Paper request failed with HTTP ${response.status} and no JSON body`, error);
    }
    if (response.status === 422 && Array.isArray(detail)) {
      const messages = detail.map((item) => {
        const match = VALIDATION_MESSAGES.find(([key]) => String(item.msg).includes(key));
        return match ? match[1] : "Podaci naloga nisu ispravni.";
      });
      return [...new Set(messages)].join(" ");
    }
    // 400, 403 and the service's own 422 carry a detail written for the user.
    if (typeof detail === "string") return detail;
    return `Zahtev nije uspeo (HTTP ${response.status}).`;
  }

  // Resolves to { body } on success or { error } with a message for the user.
  async function send(url, options) {
    let response;
    try {
      response = await fetch(url, options);
    } catch (error) {
      console.warn(`Request to ${url} failed`, error);
      return { error: "Server nije dostupan. Pokušaj ponovo." };
    }
    if (!response.ok) return { error: await errorMessage(response) };
    try {
      return { body: await response.json() };
    } catch (error) {
      console.warn(`Response of ${url} is not JSON`, error);
      return { error: "Server je vratio neočekivan odgovor." };
    }
  }

  function showMessage(element, message) {
    element.textContent = message ?? "";
    element.hidden = message === null;
  }

  // ---------- Account ----------

  function enabled() {
    return state.config?.enabled === true;
  }

  function positionOf(symbol) {
    return state.account?.positions.find((position) => position.symbol === symbol) ?? null;
  }

  function applyAccount(account) {
    state.accountVersion += 1;
    state.account = account;
    renderAccount();
    for (const listener of accountListeners) listener(account);
  }

  function renderAccount() {
    if (state.account === null) return;
    elements.loading.hidden = true;
    if (elements.overview) renderOverview();
    if (elements.positions) renderPositions();
    if (elements.pairPosition) renderPairPosition();
    renderAvailable();
    renderPercentButtons();
    renderExitsForm();
  }

  function renderOverview() {
    const off = state.config !== null && !enabled();
    elements.overview.hidden = off;
    if (off) {
      elements.overviewNote.hidden = true;
      return;
    }
    const account = state.account;
    const overview = elements.overview;
    setCell(overview, "cash_balance", formatEur(account.cash_balance));
    setCell(overview, "positions_value", formatEur(account.positions_value));
    setCell(overview, "equity", formatEur(account.equity));
    setSigned(overview, "total_pnl", formatEur(account.total_pnl, true), account.total_pnl);
    setSigned(
      overview,
      "total_pnl_percent",
      formatPercent(account.total_pnl_percent),
      account.total_pnl_percent,
    );
    let note = null;
    if (!account.complete) {
      note = "Bar jedan par još nema cenu, pa ukupni iznosi nisu poznati.";
    } else if (account.freshness === "stale") {
      note = "Neke cene su zastarele – pozicije su vrednovane po poslednjoj poznatoj ceni.";
    }
    showMessage(elements.overviewNote, note);
  }

  function cell(text, className = "num") {
    const td = document.createElement("td");
    td.className = className;
    td.textContent = text;
    return td;
  }

  function signedCell(text, value) {
    const td = cell(text);
    const sign = direction(value ?? "");
    if (sign) td.classList.add(sign);
    return td;
  }

  function positionRow(position) {
    const symbol = position.symbol;
    const row = document.createElement("tr");
    row.dataset.symbol = symbol;
    // Valued at the last known price (stale) or not at all (no data): greyed out.
    row.classList.toggle("is-stale", position.freshness !== "live");
    if (position.freshness !== "live") {
      row.title =
        position.freshness === "stale"
          ? "Cena nije aktuelna – vrednost po poslednjoj poznatoj ceni."
          : "Par još nema cenu.";
    }
    const name = document.createElement("a");
    name.className = "pair-name";
    name.href = `/pair/${encodeURIComponent(symbol)}`;
    name.textContent = displayName(symbol);
    const nameCell = cell("", "pair");
    nameCell.append(name);
    row.append(
      nameCell,
      cell(quantityText(position.quantity, symbol)),
      cell(formatPrice(position.avg_price, false, symbol)),
      cell(formatPrice(position.price, false, symbol)),
      cell(formatEur(position.market_value)),
      signedCell(formatEur(position.unrealized_pnl, true), position.unrealized_pnl),
      signedCell(formatPercent(position.unrealized_pnl_percent), position.unrealized_pnl_percent),
      exitCell(position, "stop_loss_price"),
      exitCell(position, "take_profit_price"),
    );
    return row;
  }

  function exitText(value, symbol) {
    return value === null ? MISSING : `${formatPrice(value, false, symbol)} €`;
  }

  // The level, as a button that opens the form while trading is enabled.
  function exitCell(position, field) {
    const symbol = position.symbol;
    const value = position[field];
    if (!enabled()) return cell(exitText(value, symbol));
    const td = cell("");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "note-button paper-exit-button";
    button.textContent = value === null ? "Postavi" : exitText(value, symbol);
    const label = field === "stop_loss_price" ? "stop-loss" : "take-profit";
    button.setAttribute("aria-label", `Izmeni ${label} ${displayName(symbol)}`);
    button.addEventListener("click", () => openExitsForm(symbol));
    td.append(button);
    return td;
  }

  function renderPositions() {
    const positions = state.account.positions;
    elements.positions.hidden = positions.length === 0;
    elements.positionsEmpty.hidden = positions.length > 0;
    elements.positionsBody.replaceChildren(...positions.map(positionRow));
  }

  function renderPairPosition() {
    const container = elements.pairPosition;
    const position = positionOf(fixedSymbol);
    container.hidden = false;
    container.querySelector(".paper-position-empty").hidden = position !== null;
    const list = container.querySelector(".paper-stats");
    list.hidden = position === null;
    elements.exitsOpen.hidden = position === null || !enabled();
    if (position === null) return;
    list.classList.toggle("is-stale", position.freshness !== "live");
    setCell(list, "quantity", quantityText(position.quantity, fixedSymbol));
    setCell(list, "avg_price", formatPrice(position.avg_price, false, fixedSymbol));
    setCell(list, "price", formatPrice(position.price, false, fixedSymbol));
    setCell(list, "market_value", formatEur(position.market_value));
    setSigned(
      list,
      "unrealized_pnl",
      formatEur(position.unrealized_pnl, true),
      position.unrealized_pnl,
    );
    setSigned(
      list,
      "unrealized_pnl_percent",
      formatPercent(position.unrealized_pnl_percent),
      position.unrealized_pnl_percent,
    );
    setCell(list, "stop_loss_price", exitText(position.stop_loss_price, fixedSymbol));
    setCell(list, "take_profit_price", exitText(position.take_profit_price, fixedSymbol));
  }

  async function loadAccount() {
    const version = state.accountVersion;
    const result = await send("/api/paper/account");
    if (result.error) {
      elements.loading.hidden = true;
      showMessage(elements.loadError, `Virtuelni nalog nije učitan: ${result.error}`);
      return;
    }
    showMessage(elements.loadError, null);
    // A paper_account_updated that arrived meanwhile is newer than this answer.
    if (version !== state.accountVersion) return;
    applyAccount(result.body);
  }

  async function loadConfig() {
    const result = await send("/api/paper/config");
    if (result.error) {
      // Without the config nothing can be traded safely; the account still shows.
      console.warn("Could not load the virtual trading config", result.error);
      return;
    }
    state.config = result.body;
    renderEnabled();
  }

  function renderEnabled() {
    const on = enabled();
    elements.disabled.hidden = on;
    if (elements.reset) elements.reset.hidden = !on;
    if (elements.pairActions) {
      elements.pairActions.hidden = !on;
    } else {
      // The dashboard's form is always open; the pair page opens it with "Kupi"/"Prodaj".
      elements.form.hidden = !on;
    }
    if (!on) elements.form.hidden = true;
    renderAccount();
    renderLimitOrders();
    // The history may have loaded first; its reason buttons depend on this.
    renderTrades();
  }

  // ---------- Order form ----------

  function currentSymbol() {
    return elements.symbol.value;
  }

  function invalidatePreview() {
    state.formVersion += 1;
    state.pendingOrder = null;
    elements.preview.hidden = true;
  }

  function clearMessages() {
    showMessage(elements.formError, null);
    showMessage(elements.formSuccess, null);
  }

  function setPressed(buttons, key, value) {
    for (const button of buttons) {
      button.setAttribute("aria-pressed", String(button.dataset[key] === value));
    }
  }

  function renderForm() {
    setPressed(elements.typeButtons, "orderType", state.orderType);
    setPressed(elements.sideButtons, "side", state.side);
    setPressed(elements.modeButtons, "mode", state.mode);
    const buying = state.side === "buy";
    const limit = state.orderType === "limit";
    // A sell is always a quantity (or everything): the API takes no EUR amount for it.
    elements.modeGroup.hidden = !buying;
    elements.sellAll.hidden = buying;
    const asset = baseAsset(currentSymbol());
    const inEur = buying && state.mode === "eur";
    elements.amountLabel.textContent = inEur ? "Iznos (EUR, sa naknadom)" : `Količina (${asset})`;
    elements.amount.placeholder = inEur ? "npr. 250" : "npr. 0,01";
    elements.limitField.hidden = !limit;
    elements.limitHint.hidden = !limit;
    elements.limitHint.textContent = LIMIT_HINTS[state.side];
    elements.submit.textContent = limit ? "Postavi limit – virtuelno" : "Pregled";
    elements.sellAll.textContent = limit ? "Prodaj sve po limitu" : "Prodaj sve";
    renderAvailable();
    renderPercentButtons();
    renderReservation();
  }

  function renderAvailable() {
    if (!elements.available || state.account === null) return;
    if (state.side === "buy") {
      const reserved = state.account.reserved_cash;
      const note =
        Number(reserved) > 0 ? ` (rezervisano za limit naloge: ${formatEur(reserved)})` : "";
      elements.available.textContent =
        `Raspoloživo: ${formatEur(state.account.available_cash)}${note}`;
      return;
    }
    const symbol = currentSymbol();
    const position = positionOf(symbol);
    if (position === null) {
      elements.available.textContent = `Nemaš ${baseAsset(symbol)} za prodaju.`;
      return;
    }
    // Display only: the server decides what can be sold.
    const available = String(Number(position.quantity) - Number(position.reserved_quantity));
    const note =
      Number(position.reserved_quantity) > 0
        ? ` (rezervisano za limit naloge: ${quantityText(position.reserved_quantity, symbol)})`
        : "";
    elements.available.textContent = `Raspoloživo: ${quantityText(available, symbol)}${note}`;
  }

  // The field's value for a share of what is available (reservations of limit orders excluded),
  // or null when it comes to nothing. The server still sizes and checks the order.
  function percentAmount(percent) {
    if (state.account === null) return null;
    const share = BigInt(percent);
    if (state.side === "buy") {
      // amount_eur already includes the fee, and when the fee's rounding would go a cent over,
      // the server buys one step less: Max = all available cash passes.
      const cents = toUnits(state.account.available_cash, 2);
      if (cents === null || cents <= 0n) return null;
      return fromUnits((cents * share) / 100n, 2);
    }
    const symbol = currentSymbol();
    const position = positionOf(symbol);
    const quantity = toUnits(position?.quantity, 8);
    const reserved = toUnits(position?.reserved_quantity, 8);
    if (quantity === null || reserved === null) return null;
    const available = quantity - reserved;
    if (available <= 0n) return null;
    // Max is exactly the available quantity, so the rest is sold even below the minimum.
    if (percent === 100) return fromUnits(available, 8);
    const step = 10n ** BigInt(8 - Math.min(quantityDecimals(symbol) ?? 8, 8));
    const units = ((available * share) / 100n / step) * step;
    return units > 0n ? fromUnits(units, 8) : null;
  }

  function renderPercentButtons() {
    for (const button of elements.percentButtons) {
      const amount = percentAmount(Number(button.dataset.percent));
      button.disabled = !enabled() || state.busy || amount === null;
    }
  }

  // Fills the field and asks for a preview; nothing is executed without "Potvrdi".
  function applyPercent(percent) {
    if (state.busy || !enabled()) return;
    const amount = percentAmount(percent);
    if (amount === null) return;
    // A buy by a share of the cash is an EUR amount; a sell is always a quantity.
    if (state.side === "buy") state.mode = "eur";
    elements.amount.value = amount.replace(".", ",");
    clearMessages();
    renderForm();
    if (state.orderType === "limit") {
      // A limit order has no preview: the reservation line shows what it would hold back.
      invalidatePreview();
      return;
    }
    requestPreview(false);
  }

  // Display only: what a limit order would hold back; the server works out the exact amount.
  function reservationText() {
    const symbol = currentSymbol();
    const amount = parseAmount(elements.amount.value, 8);
    if (state.side === "sell") {
      if (amount.error) return `Rezerviše se količina za prodaju ${RESERVATION_END}`;
      return `Rezervisaće se ${quantityText(amount.value, symbol)} ${RESERVATION_END}`;
    }
    if (state.mode === "eur") {
      if (amount.error) return `Rezerviše se iznos sa naknadom ${RESERVATION_END}`;
      return (
        `Rezervisaće se najviše ${formatEur(amount.value)} (vrednost + naknada) ` +
        RESERVATION_END
      );
    }
    const price = parseAmount(elements.limitPrice.value, 8);
    if (amount.error || price.error || state.config === null) {
      return `Rezerviše se vrednost po limit ceni sa naknadom ${RESERVATION_END}`;
    }
    const feeRate = Number(state.config.fee_percent) / 100;
    const total = Number(amount.value) * Number(price.value) * (1 + feeRate);
    return (
      `Rezervisaće se oko ${formatEur(String(total))} (vrednost + naknada) ` + RESERVATION_END
    );
  }

  function renderReservation() {
    showMessage(elements.reservation, state.orderType === "limit" ? reservationText() : null);
  }

  // Accepts "250", "0,5" and "0.5"; returns the value with a dot, as the API wants it.
  function parseAmount(raw, maxDecimals) {
    const text = raw.trim().replace(/\s/g, "");
    if (text === "") return { error: "Unesi iznos." };
    if (!/^\d+([.,]\d+)?$/.test(text)) return { error: "Unesi broj, npr. 250 ili 0,5." };
    const value = text.replace(",", ".");
    const [integer, fraction = ""] = value.split(".");
    if (fraction.length > maxDecimals) return { error: `Najviše ${maxDecimals} decimala.` };
    if (/^0*$/.test(integer) && /^0*$/.test(fraction)) {
      return { error: "Iznos mora biti veći od 0." };
    }
    return { value };
  }

  // Counted like the server counts: code points, after trimming.
  function reasonLength(text) {
    return [...text.trim()].length;
  }

  function renderReasonCount() {
    const length = reasonLength(elements.reason.value);
    elements.reasonCount.textContent = `${length}/${REASON_MAX_LENGTH}`;
    elements.reasonCount.classList.toggle("is-over", length > REASON_MAX_LENGTH);
  }

  // { reason } with the trimmed text ("" for none) or { error }.
  function parseReason(raw) {
    const reason = raw.trim();
    return reasonLength(reason) > REASON_MAX_LENGTH ? { error: REASON_TOO_LONG } : { reason };
  }

  // { body } or { error, field } with the input to focus.
  function orderBody(sellAll) {
    const symbol = currentSymbol();
    let body;
    if (sellAll) {
      body = { symbol, side: "sell", all: true };
    } else {
      const inEur = state.side === "buy" && state.mode === "eur";
      const parsed = parseAmount(elements.amount.value, inEur ? 2 : 8);
      if (parsed.error) return { error: parsed.error, field: elements.amount };
      const field = inEur ? "amount_eur" : "quantity";
      body = { symbol, side: state.side, [field]: parsed.value };
    }
    if (state.orderType !== "limit") return { body };
    const price = parseAmount(elements.limitPrice.value, priceDecimals(symbol) ?? 8);
    if (price.error) return { error: `Limit cena: ${price.error}`, field: elements.limitPrice };
    return { body: { ...body, limit_price: price.value } };
  }

  function setBusy(busy) {
    state.busy = busy;
    for (const button of [elements.submit, elements.sellAll, elements.confirm]) {
      button.disabled = busy;
    }
    renderPercentButtons();
  }

  async function requestPreview(sellAll) {
    if (state.busy) return;
    invalidatePreview();
    clearMessages();
    const { body, error, field } = orderBody(sellAll);
    if (error) {
      showMessage(elements.formError, error);
      field.focus();
      return;
    }
    // Checked before the preview, so "Potvrdi" is not the first to refuse it.
    const reason = parseReason(elements.reason.value);
    if (reason.error) {
      showMessage(elements.formError, reason.error);
      elements.reason.focus();
      return;
    }
    const version = state.formVersion;
    setBusy(true);
    const result = await send("/api/paper/preview", jsonRequest("POST", body));
    setBusy(false);
    // The form changed while the preview was on its way: it no longer describes the order.
    if (version !== state.formVersion) return;
    if (result.error) {
      showMessage(elements.formError, result.error);
      return;
    }
    state.pendingOrder = body;
    renderPreview(result.body);
    elements.confirm.focus();
  }

  function renderPreview(preview) {
    const box = elements.preview;
    const symbol = preview.symbol;
    const buying = preview.side === "buy";
    setCell(box, "price", formatPrice(preview.price, false, symbol) + " €");
    setCell(box, "price_source", `(${PRICE_SOURCE_LABELS[preview.price_source]})`);
    setCell(box, "quantity", quantityText(preview.quantity, symbol));
    setCell(box, "notional", formatEur(preview.notional));
    setCell(box, "fee", formatEur(preview.fee));
    // A buy pays value + fee; a sell receives value - fee. Both are the cash change.
    setCell(box, "total_label", buying ? "Ukupno za plaćanje" : "Priliv (posle naknade)");
    setCell(box, "total", formatEur(absolute(preview.cash_change)));
    setCell(box, "cash_after", formatEur(preview.cash_after));
    renderSpreadWarning(box, preview);
    box.hidden = false;
  }

  // Only a warning: "Potvrdi" stays available. The percent is the server's, at preview time.
  function renderSpreadWarning(box, preview) {
    const warning = box.querySelector('[data-field="spread_warning"]');
    const highSpread = preview.high_spread === true;
    warning.hidden = !highSpread;
    if (!highSpread) return;
    const spread = formatSpreadPercent(preview.spread_percent);
    warning.textContent =
      `Spread je visok (${spread}). Kupovina i prodaja odmah posle nje izgubile bi ` +
      `oko ${spread} vrednosti.`;
  }

  function tradeSummary(trade) {
    const verb = trade.side === "buy" ? "kupljeno" : "prodato";
    const price = formatPrice(trade.price, false, trade.symbol);
    return (
      `VIRTUELNO: ${verb} ${quantityText(trade.quantity, trade.symbol)} po ${price} € ` +
      `(naknada ${formatEur(trade.fee)}).`
    );
  }

  async function confirmOrder() {
    if (state.busy || state.pendingOrder === null) return;
    // The reason changes nothing in the preview, so it is read now, not when previewing.
    const { reason, error } = parseReason(elements.reason.value);
    if (error) {
      showMessage(elements.formError, error);
      elements.reason.focus();
      return;
    }
    const body = { ...state.pendingOrder, reason };
    clearMessages();
    setBusy(true);
    const result = await send("/api/paper/orders/market", jsonRequest("POST", body));
    setBusy(false);
    invalidatePreview();
    if (result.error) {
      showMessage(elements.formError, result.error);
      return;
    }
    elements.amount.value = "";
    elements.reason.value = "";
    renderReasonCount();
    showMessage(elements.formSuccess, tradeSummary(result.body.trade));
    applyAccount(result.body.account);
    addTrade(result.body.trade);
    scheduleEquityReload();
  }

  function limitOrderSummary(order) {
    const verb = order.side === "buy" ? "kupovina" : "prodaja";
    const quantity = quantityText(order.quantity, order.symbol);
    const price = formatPrice(order.limit_price, false, order.symbol);
    const reserved = order.side === "buy" ? formatEur(order.reserved_eur) : quantity;
    return (
      `VIRTUELNO: limit nalog postavljen – ${verb} ${quantity} po ${price} €, ` +
      `rezervisano ${reserved}.`
    );
  }

  async function placeLimitOrder(sellAll) {
    if (state.busy) return;
    invalidatePreview();
    clearMessages();
    const { body, error, field } = orderBody(sellAll);
    if (error) {
      showMessage(elements.formError, error);
      field.focus();
      return;
    }
    const { reason, error: reasonError } = parseReason(elements.reason.value);
    if (reasonError) {
      showMessage(elements.formError, reasonError);
      elements.reason.focus();
      return;
    }
    setBusy(true);
    const result = await send(
      "/api/paper/limit-orders",
      jsonRequest("POST", { ...body, reason }),
    );
    setBusy(false);
    if (result.error) {
      showMessage(elements.formError, result.error);
      return;
    }
    elements.amount.value = "";
    elements.reason.value = "";
    renderReasonCount();
    showMessage(elements.formSuccess, limitOrderSummary(result.body.order));
    applyAccount(result.body.account);
    applyLimitOrder(result.body.order);
    renderReservation();
  }

  function submitOrder(sellAll) {
    if (state.orderType === "limit") {
      placeLimitOrder(sellAll);
    } else {
      requestPreview(sellAll);
    }
  }

  function selectOrderType(orderType) {
    if (state.orderType === orderType) return;
    state.orderType = orderType;
    invalidatePreview();
    clearMessages();
    renderForm();
  }

  function selectSide(side) {
    if (state.side === side) return;
    state.side = side;
    // An EUR amount must never be read as a quantity to sell.
    elements.amount.value = "";
    invalidatePreview();
    clearMessages();
    renderForm();
  }

  function openForm(side) {
    elements.form.hidden = false;
    state.side = null;
    selectSide(side);
    elements.amount.focus();
  }

  function setUpForm() {
    for (const button of elements.typeButtons) {
      button.addEventListener("click", () => selectOrderType(button.dataset.orderType));
    }
    for (const button of elements.sideButtons) {
      button.addEventListener("click", () => selectSide(button.dataset.side));
    }
    for (const button of elements.modeButtons) {
      button.addEventListener("click", () => {
        if (state.mode === button.dataset.mode) return;
        state.mode = button.dataset.mode;
        elements.amount.value = "";
        invalidatePreview();
        clearMessages();
        renderForm();
      });
    }
    for (const button of elements.percentButtons) {
      button.addEventListener("click", () => applyPercent(Number(button.dataset.percent)));
    }
    for (const button of panel.querySelectorAll("[data-open-side]")) {
      button.addEventListener("click", () => openForm(button.dataset.openSide));
    }
    elements.symbol.addEventListener("change", () => {
      invalidatePreview();
      clearMessages();
      renderForm();
    });
    elements.amount.addEventListener("input", () => {
      invalidatePreview();
      renderReservation();
    });
    elements.limitPrice.addEventListener("input", renderReservation);
    elements.reason.addEventListener("input", renderReasonCount);
    elements.form.addEventListener("submit", (event) => {
      event.preventDefault();
      submitOrder(false);
    });
    elements.sellAll.addEventListener("click", () => submitOrder(true));
    elements.confirm.addEventListener("click", confirmOrder);
    elements.cancel.addEventListener("click", () => {
      invalidatePreview();
      elements.amount.focus();
    });
    renderReasonCount();
    renderForm();
  }

  // ---------- Stop-loss and take-profit ----------

  function openExitsForm(symbol) {
    const position = positionOf(symbol);
    if (position === null || !elements.exitsForm) return;
    state.exitsSymbol = symbol;
    elements.exitsTitle.textContent =
      `Stop-loss i take-profit – ${displayName(symbol)} – VIRTUELNO`;
    // The exact server strings, as a user would type them.
    elements.exitsStopLoss.value = position.stop_loss_price ?? "";
    elements.exitsTakeProfit.value = position.take_profit_price ?? "";
    showMessage(elements.exitsError, null);
    elements.exitsForm.hidden = false;
    renderExitsForm();
    elements.exitsStopLoss.focus();
  }

  function closeExitsForm() {
    if (!elements.exitsForm) return;
    state.exitsSymbol = null;
    elements.exitsForm.hidden = true;
  }

  // "-9.82% od trenutne cene", or why the level would be refused; display only.
  function distanceText(raw, price, below) {
    const text = raw.trim().replace(",", ".");
    if (text === "" || price === null) return "";
    const level = Number(text);
    const current = Number(price);
    if (!Number.isFinite(level) || level <= 0 || !(current > 0)) return "";
    const percent = formatPercent(String(((level - current) / current) * 100));
    if (below && level >= current) return `${percent} – mora biti ispod trenutne cene.`;
    if (!below && level <= current) return `${percent} – mora biti iznad trenutne cene.`;
    return `${percent} od trenutne cene`;
  }

  function renderExitsForm() {
    if (state.exitsSymbol === null) return;
    const symbol = state.exitsSymbol;
    const position = positionOf(symbol);
    // Sold meanwhile (an exit, another visitor, a reset): its levels went with it.
    if (position === null || !enabled()) {
      closeExitsForm();
      return;
    }
    const price = position.freshness === "live" ? position.price : null;
    elements.exitsPrice.textContent =
      price === null
        ? "Cena nije aktuelna – nivoi se ne mogu sačuvati dok ne stigne sveža cena."
        : `Trenutna kupovna cena (bid): ${formatPrice(price, false, symbol)} €`;
    elements.exitsStopLossDistance.textContent = distanceText(
      elements.exitsStopLoss.value,
      price,
      true,
    );
    elements.exitsTakeProfitDistance.textContent = distanceText(
      elements.exitsTakeProfit.value,
      price,
      false,
    );
    for (const button of [elements.exitsSave, elements.exitsClear]) {
      button.disabled = state.exitsBusy;
    }
  }

  // An empty field removes the level: null.
  function exitValue(input, label, symbol) {
    if (input.value.trim() === "") return { value: null };
    const parsed = parseAmount(input.value, priceDecimals(symbol) ?? 8);
    return parsed.error ? { error: `${label}: ${parsed.error}` } : parsed;
  }

  async function saveExits(clear) {
    const symbol = state.exitsSymbol;
    if (symbol === null || state.exitsBusy) return;
    showMessage(elements.exitsError, null);
    let body = { stop_loss: null, take_profit: null };
    if (!clear) {
      const stopLoss = exitValue(elements.exitsStopLoss, "Stop-loss", symbol);
      const takeProfit = exitValue(elements.exitsTakeProfit, "Take-profit", symbol);
      const error = stopLoss.error ?? takeProfit.error;
      if (error) {
        showMessage(elements.exitsError, error);
        return;
      }
      body = { stop_loss: stopLoss.value, take_profit: takeProfit.value };
    }
    state.exitsBusy = true;
    renderExitsForm();
    const url = `/api/paper/positions/${encodeURIComponent(symbol)}/exits`;
    const result = await send(url, jsonRequest("PUT", body));
    state.exitsBusy = false;
    if (result.error) {
      showMessage(elements.exitsError, result.error);
      renderExitsForm();
      return;
    }
    closeExitsForm();
    // paper_account_updated follows; the levels are shown at once in the meantime.
    const positions = state.account.positions.map((position) =>
      position.symbol === symbol ? result.body : position,
    );
    applyAccount({ ...state.account, positions });
  }

  function setUpExits() {
    if (!elements.exitsForm) return;
    elements.exitsForm.addEventListener("submit", (event) => {
      event.preventDefault();
      saveExits(false);
    });
    elements.exitsClear.addEventListener("click", () => saveExits(true));
    elements.exitsCancel.addEventListener("click", closeExitsForm);
    elements.exitsForm.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeExitsForm();
    });
    for (const input of [elements.exitsStopLoss, elements.exitsTakeProfit]) {
      input.addEventListener("input", renderExitsForm);
    }
    elements.exitsOpen?.addEventListener("click", () =>
      openExitsForm(elements.exitsOpen.dataset.exitsSymbol),
    );
  }

  // "Stop-loss izvršen: BTC/EUR", where the page has a toast area.
  function showExitToast(trade) {
    const container = document.getElementById("toasts");
    const label = EXIT_LABELS[trade.order_type];
    if (!container || !label) return;
    const toast = document.createElement("div");
    toast.className = "toast";
    toast.setAttribute("role", "status");
    toast.textContent = `${label} izvršen: ${displayName(trade.symbol)}`;
    container.append(toast);
    setTimeout(() => toast.remove(), TOAST_DURATION_MS);
  }

  // ---------- Open limit orders ----------

  function applyLimitOrder(order) {
    // The pair page lists only its own pair.
    if (fixedSymbol !== null && order.symbol !== fixedSymbol) return;
    if (order.status === "open") {
      state.limitOrders.set(order.id, order);
    } else {
      state.limitOrders.delete(order.id);
    }
    renderLimitOrders();
  }

  function limitOrderRow(order) {
    const symbol = order.symbol;
    const row = document.createElement("tr");
    const ms = parseUtc(order.created_at);
    const side = cell(SIDE_LABELS[order.side], order.side === "buy" ? "positive" : "negative");
    const reserved =
      order.side === "buy" ? formatEur(order.reserved_eur) : quantityText(order.quantity, symbol);
    const actions = cell("", "");
    if (enabled()) {
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "note-button";
      cancel.textContent = "Otkaži";
      cancel.setAttribute("aria-label", `Otkaži limit nalog ${displayName(symbol)}`);
      cancel.addEventListener("click", () => cancelLimitOrder(order.id, cancel));
      actions.append(cancel);
    }
    row.append(
      cell(Number.isNaN(ms) ? MISSING : tradeTimeFormat.format(ms), ""),
      cell(displayName(symbol), "pair"),
      side,
      cell(quantityText(order.quantity, symbol)),
      cell(`${formatPrice(order.limit_price, false, symbol)} €`),
      cell(reserved),
      actions,
    );
    return row;
  }

  function renderLimitOrders() {
    if (!elements.limitOrders || state.limitLoading) return;
    const orders = [...state.limitOrders.values()].sort((a, b) => b.id - a.id);
    elements.limitOrders.hidden = false;
    elements.limitTable.hidden = orders.length === 0;
    elements.limitEmpty.hidden = orders.length > 0;
    elements.limitBody.replaceChildren(...orders.map(limitOrderRow));
  }

  async function cancelLimitOrder(orderId, button) {
    button.disabled = true;
    showMessage(elements.limitError, null);
    const result = await send(`/api/paper/limit-orders/${orderId}`, { method: "DELETE" });
    button.disabled = false;
    if (result.error) {
      showMessage(elements.limitError, result.error);
      return;
    }
    applyAccount(result.body.account);
    applyLimitOrder(result.body.order);
  }

  async function loadLimitOrders() {
    if (!elements.limitOrders) return;
    const loadId = ++state.limitLoadId;
    state.limitLoading = true;
    state.limitBuffer = [];
    const params = new URLSearchParams({ status: "open" });
    if (fixedSymbol !== null) params.set("symbol", fixedSymbol);
    const result = await send(`/api/paper/limit-orders?${params}`);
    // A reset or a newer load happened meanwhile.
    if (loadId !== state.limitLoadId) return;
    state.limitLoading = false;
    const buffered = state.limitBuffer;
    state.limitBuffer = [];
    if (result.error) {
      showMessage(elements.limitError, `Limit nalozi nisu učitani: ${result.error}`);
      return;
    }
    showMessage(elements.limitError, null);
    state.limitOrders = new Map(result.body.items.map((order) => [order.id, order]));
    // Messages keep their order, so a placed-then-filled order ends up removed.
    for (const order of buffered) applyLimitOrder(order);
    renderLimitOrders();
  }

  function handleLimitOrderMessage(order) {
    if (state.limitLoading) {
      state.limitBuffer.push(order);
      return;
    }
    applyLimitOrder(order);
  }

  // ---------- Trade history ----------

  function mergeTrades(trades) {
    const byTradeId = new Map(state.trades.map((trade) => [trade.id, trade]));
    for (const trade of trades) byTradeId.set(trade.id, trade);
    state.trades = [...byTradeId.values()]
      .sort((a, b) => b.id - a.id)
      .slice(0, TRADES_LIMIT);
    renderTrades();
  }

  function addTrade(trade) {
    mergeTrades([trade]);
  }

  function tradeRow(trade) {
    const symbol = trade.symbol;
    const row = document.createElement("tr");
    row.dataset.tradeId = String(trade.id);
    const ms = parseUtc(trade.executed_at);
    const exit = EXIT_LABELS[trade.order_type];
    const sideText = exit ? `${SIDE_LABELS[trade.side]} (${exit})` : SIDE_LABELS[trade.side];
    const side = cell(sideText, trade.side === "buy" ? "positive" : "negative");
    row.append(
      cell(Number.isNaN(ms) ? MISSING : tradeTimeFormat.format(ms), ""),
      cell(displayName(symbol), "pair"),
      side,
      cell(quantityText(trade.quantity, symbol)),
      cell(formatPrice(trade.price, false, symbol)),
      cell(formatEur(trade.fee)),
      signedCell(formatEur(trade.cash_change, true), trade.cash_change),
      reasonCell(trade),
    );
    return row;
  }

  // ---------- Trade reasons ----------

  function reasonCell(trade) {
    const td = cell("", "paper-reason-col");
    if (state.reasonEdit?.id === trade.id) {
      td.append(...reasonEditor());
      return td;
    }
    const reason = trade.reason ?? "";
    if (!enabled()) {
      // Read-only server: the reason can still be read, not changed.
      if (reason) {
        const icon = document.createElement("span");
        icon.textContent = "🗒";
        icon.title = reason;
        icon.setAttribute("aria-label", `Razlog: ${reason}`);
        td.append(icon);
      }
      return td;
    }
    // Without a reason there is only a faint button (shown on hover) to add one later.
    const button = document.createElement("button");
    button.type = "button";
    button.className = reason ? "paper-reason-button" : "paper-reason-button is-empty";
    button.textContent = reason ? "🗒" : "+";
    // title and aria-label are plain text properties, never parsed as HTML.
    button.title = reason || "Dodaj razlog";
    button.setAttribute("aria-label", reason ? `Razlog: ${reason}` : "Dodaj razlog");
    button.addEventListener("click", () => openReasonEditor(trade));
    td.append(button);
    return td;
  }

  function reasonEditor() {
    const edit = state.reasonEdit;
    const input = document.createElement("input");
    input.type = "text";
    input.className = "paper-reason-input";
    input.autocomplete = "off";
    input.value = edit.draft;
    input.disabled = edit.busy;
    input.setAttribute("aria-label", "Razlog (Enter čuva, Escape odustaje)");
    input.placeholder = "Enter čuva, Escape odustaje";
    input.addEventListener("input", () => {
      edit.draft = input.value;
      edit.error = null;
      error.hidden = true;
    });
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        saveReason();
      } else if (event.key === "Escape") {
        event.preventDefault();
        closeReasonEditor();
      }
    });
    const error = document.createElement("p");
    error.className = "note-error";
    error.setAttribute("role", "alert");
    showMessage(error, edit.error);
    return [input, error];
  }

  function focusReasonEditor() {
    const input = elements.tradesBody?.querySelector(".paper-reason-input");
    if (!input || input.disabled) return;
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  function openReasonEditor(trade) {
    state.reasonEdit = { id: trade.id, draft: trade.reason ?? "", busy: false, error: null };
    renderTrades();
    focusReasonEditor();
  }

  // Back to the trade's button, so the keyboard does not lose its place.
  function focusReasonButton(id) {
    elements.tradesBody
      ?.querySelector(`tr[data-trade-id="${id}"] .paper-reason-button`)
      ?.focus();
  }

  function closeReasonEditor() {
    const id = state.reasonEdit?.id;
    state.reasonEdit = null;
    renderTrades();
    focusReasonButton(id);
  }

  async function saveReason() {
    const edit = state.reasonEdit;
    if (edit === null || edit.busy) return;
    const { reason, error } = parseReason(edit.draft);
    if (error) {
      edit.error = error;
      renderTrades();
      focusReasonEditor();
      return;
    }
    edit.busy = true;
    renderTrades();
    const result = await send(
      `/api/paper/trades/${edit.id}`,
      jsonRequest("PATCH", { reason }),
    );
    // Closed meanwhile (Escape is not possible while busy, but a reset is).
    if (state.reasonEdit !== edit) return;
    edit.busy = false;
    if (result.error) {
      edit.error = result.error;
      renderTrades();
      focusReasonEditor();
      return;
    }
    state.reasonEdit = null;
    mergeTrades([result.body]);
    focusReasonButton(edit.id);
  }

  function renderTrades() {
    if (!elements.trades) return;
    const editing = elements.tradesBody.contains(document.activeElement);
    // The edited trade may have dropped out of the newest 50.
    if (state.reasonEdit && !state.trades.some((t) => t.id === state.reasonEdit.id)) {
      state.reasonEdit = null;
    }
    elements.trades.hidden = state.trades.length === 0;
    elements.tradesEmpty.hidden = state.trades.length > 0;
    elements.tradesBody.replaceChildren(...state.trades.map(tradeRow));
    // A new trade arriving while the reason is typed must not take the cursor away.
    if (editing) focusReasonEditor();
  }

  async function loadTrades() {
    if (!elements.trades) return;
    const loadId = ++state.tradesLoadId;
    const result = await send(`/api/paper/trades?limit=${TRADES_LIMIT}`);
    // A reset or a newer load happened meanwhile.
    if (loadId !== state.tradesLoadId) return;
    if (result.error) {
      console.warn("Could not load the virtual trade history", result.error);
      return;
    }
    // Trades that arrived as paper_trade during the load are kept: merged by id.
    mergeTrades(result.body.items);
  }

  // ---------- Statistics ----------

  function formatWinRate(value) {
    const formatted = formatNumber(value, 1, false, 1);
    return formatted === MISSING ? MISSING : `${formatted}%`;
  }

  function sellText(label, sell) {
    if (sell === null) return `${label}: ${MISSING}`;
    const time = tradeTimeFormat.format(parseUtc(sell.executed_at));
    return `${label}: ${displayName(sell.symbol)} ${formatEur(sell.realized_pnl, true)} (${time})`;
  }

  function renderStats(stats) {
    const box = elements.tradeStats;
    setCell(box, "trades", formatNumber(stats.trades, 0, false, 0));
    setCell(box, "win_rate_percent", formatWinRate(stats.win_rate_percent));
    setSigned(
      box,
      "realized_pnl_eur",
      formatEur(stats.realized_pnl_eur, true),
      stats.realized_pnl_eur,
    );
    setCell(box, "fees_eur", formatEur(stats.fees_eur));
    const mostTraded = stats.most_traded
      ? `${displayName(stats.most_traded.symbol)} (${stats.most_traded.trades})`
      : MISSING;
    const tooltips = {
      trades: [
        `Kupovine: ${stats.buys}`,
        `Prodaje: ${stats.sells}`,
        `Najviše naloga: ${mostTraded}`,
      ].join("\n"),
      sells: [
        sellText("Najbolja prodaja", stats.best_sell),
        sellText("Najgora prodaja", stats.worst_sell),
      ].join("\n"),
    };
    for (const card of box.querySelectorAll("[data-tooltip]")) {
      card.title = tooltips[card.dataset.tooltip];
    }
    box.hidden = false;
  }

  async function loadStats() {
    const requestId = ++state.statsRequestId;
    const result = await send("/api/paper/stats");
    if (requestId !== state.statsRequestId) return;
    if (result.error) {
      console.warn("Could not load the virtual trading statistics", result.error);
      return;
    }
    renderStats(result.body);
  }

  // Loads at once, then at most once per STATS_MIN_INTERVAL_MS; a request that comes in
  // between is not lost but runs when the interval ends.
  function scheduleStats() {
    if (!elements.tradeStats) return;
    if (state.statsTimer !== null) {
      state.statsDue = true;
      return;
    }
    loadStats();
    state.statsTimer = setTimeout(() => {
      state.statsTimer = null;
      if (state.statsDue) {
        state.statsDue = false;
        scheduleStats();
      }
    }, STATS_MIN_INTERVAL_MS);
  }

  // ---------- Equity chart ----------

  function createEquityChart() {
    if (!elements.equityChart || typeof LightweightCharts === "undefined") return;
    const { createChart, LineSeries } = LightweightCharts;
    state.chart = createChart(elements.equityChart, {
      autoSize: true,
      layout: { background: { type: "solid", color: "#0f1420" }, textColor: "#c9d1e0" },
      grid: { vertLines: { color: "#1c2333" }, horzLines: { color: "#1c2333" } },
      timeScale: { timeVisible: true, secondsVisible: false },
      localization: { priceFormatter: (value) => formatNumber(value, 2, false, 2) },
    });
    state.series = state.chart.addSeries(LineSeries, {
      color: "#58a6ff",
      lineWidth: 2,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
  }

  // Chart times are whole seconds and must rise strictly; the newest point of a second wins.
  function toChartPoints(items) {
    const points = [];
    for (const item of items) {
      const time = Math.floor(item.time_ms / 1000);
      const point = { time, value: Number(item.equity_eur) };
      if (points.length > 0 && points[points.length - 1].time === time) {
        points[points.length - 1] = point;
      } else {
        points.push(point);
      }
    }
    return points;
  }

  async function loadEquity() {
    if (state.series === null) return;
    const requestId = ++state.equityRequestId;
    const params = new URLSearchParams();
    const span = EQUITY_PERIOD_MS[state.equityPeriod];
    if (span !== null) params.set("from_ms", String(Date.now() - span));
    const result = await send(`/api/paper/equity?${params}`);
    if (requestId !== state.equityRequestId) return;
    if (result.error) {
      showMessage(elements.equityMessage, `Grafikon vrednosti nije učitan: ${result.error}`);
      return;
    }
    const points = toChartPoints(result.body.items);
    state.series.setData(points);
    state.chart.timeScale().fitContent();
    showMessage(
      elements.equityMessage,
      points.length === 0
        ? "Još nema podataka za ovaj period. Vrednost se beleži na 5 minuta i posle svakog naloga."
        : null,
    );
  }

  function scheduleEquityReload() {
    if (state.series === null) return;
    clearTimeout(state.equityReloadTimer);
    state.equityReloadTimer = setTimeout(loadEquity, EQUITY_RELOAD_DELAY_MS);
  }

  function setUpEquity() {
    createEquityChart();
    if (state.series === null) return;
    for (const button of elements.equityButtons) {
      button.addEventListener("click", () => {
        state.equityPeriod = button.dataset.equityPeriod;
        setPressed(elements.equityButtons, "equityPeriod", state.equityPeriod);
        loadEquity();
      });
    }
    // Snapshots are written every 5 minutes on the server; no message announces them.
    setInterval(loadEquity, EQUITY_RELOAD_MS);
  }

  // ---------- Reset ----------

  function openResetConfirm() {
    const balance = formatEur(state.config?.starting_balance ?? null);
    elements.resetQuestion.textContent =
      `Vratiti VIRTUELNI nalog na ${balance}? Sve pozicije, istorija trgovanja i grafikon ` +
      "vrednosti se brišu i ne mogu se vratiti. Nalog je zajednički, pa se menja za sve posetioce.";
    showMessage(elements.resetError, null);
    elements.resetConfirm.hidden = false;
    elements.resetOpen.hidden = true;
    elements.resetNo.focus();
  }

  function closeResetConfirm() {
    elements.resetConfirm.hidden = true;
    elements.resetOpen.hidden = false;
    elements.resetOpen.focus();
  }

  async function resetAccount() {
    elements.resetYes.disabled = true;
    const result = await send("/api/paper/reset", jsonRequest("POST", { confirm: true }));
    elements.resetYes.disabled = false;
    if (result.error) {
      showMessage(elements.resetError, result.error);
      return;
    }
    applyReset(result.body);
    closeResetConfirm();
  }

  // A preview shown while someone else trades or resets no longer describes the order: "all"
  // would sell a different quantity, and the cash after it would be wrong.
  function dropPreviewOfChangedAccount() {
    if (state.pendingOrder === null || state.busy) return;
    invalidatePreview();
    showMessage(elements.formError, ACCOUNT_CHANGED_MESSAGE);
  }

  function applyReset(account) {
    // Drops any trades load that started before the reset.
    state.tradesLoadId += 1;
    state.trades = [];
    renderTrades();
    // A reset cancels every open limit order; a list load started before it is dropped.
    state.limitLoadId += 1;
    state.limitLoading = false;
    state.limitBuffer = [];
    state.limitOrders = new Map();
    renderLimitOrders();
    dropPreviewOfChangedAccount();
    applyAccount(account);
    scheduleEquityReload();
  }

  function setUpReset() {
    if (!elements.reset) return;
    elements.resetOpen.addEventListener("click", openResetConfirm);
    elements.resetNo.addEventListener("click", closeResetConfirm);
    elements.resetYes.addEventListener("click", resetAccount);
    elements.resetConfirm.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeResetConfirm();
    });
  }

  // The whole history since the last reset, not only the 50 trades in the table.
  function setUpTradesExport() {
    if (!elements.tradesExport) return;
    elements.tradesExport.addEventListener("click", () =>
      csvExport.download(
        "/api/export/paper-trades.csv",
        elements.tradesExport,
        elements.tradesExportError,
      ),
    );
  }

  // ---------- Public ----------

  function loadAll() {
    loadConfig();
    loadAccount();
    loadTrades();
    loadLimitOrders();
    loadEquity();
    scheduleStats();
  }

  function handleMessage(message) {
    if (!panel) return;
    switch (message.type) {
      case "paper_account_updated":
        applyAccount(message.data);
        scheduleStats();
        break;
      case "paper_trade":
        dropPreviewOfChangedAccount();
        addTrade(message.data);
        showExitToast(message.data);
        scheduleEquityReload();
        break;
      case "paper_reset":
        applyReset(message.data);
        break;
      case "paper_limit_order_updated":
        handleLimitOrderMessage(message.data);
        break;
      default:
        break;
    }
  }

  // Called on every socket open: after a reconnect, what was missed is loaded again.
  function connected() {
    if (!panel) return;
    if (state.connectedBefore) loadAll();
    state.connectedBefore = true;
  }

  // Redraws with the pairs' decimals once /api/markets/meta has loaded.
  function refresh() {
    if (!panel) return;
    renderAccount();
    renderTrades();
    renderLimitOrders();
  }

  function init() {
    if (!panel) return;
    setUpForm();
    setUpEquity();
    setUpReset();
    setUpTradesExport();
    setUpExits();
    loadAll();
  }

  function onAccount(listener) {
    accountListeners.push(listener);
  }

  return { init, handleMessage, connected, refresh, onAccount };
})();
