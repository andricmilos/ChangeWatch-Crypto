# ChangeWatch Crypto

Real-time cryptocurrency market monitor built with FastAPI, using public Binance market data.

See [CHANGELOG.md](CHANGELOG.md) for what changed in each version.

## Price alerts

An alert ("BTC/EUR above 100,000") is checked on every fresh ticker price and fires exactly
once: it is then switched off and stays off, also after a restart. `PATCH /api/alerts/{id}`
with `{"is_active": true}` re-enables it.

An alert created while its condition is already met fires on the next ticker. This is
expected: alerts are checked when new market data arrives, not when they are created.
Stale or missing prices never fire an alert.

## Chart notes and fired alerts

![BTC/EUR chart with note and alert markers](docs/images/chart-markers.png)

The chart shows two kinds of markers on the candle they belong to:

- **Notes** (yellow dot): short comments pinned to a moment, added with "Dodaj belešku".
  Several notes in one candle show their count.
- **Fired alerts** (purple arrow): ▲ for "above", ▼ for "below", labelled with the price
  that fired the alert, e.g. "▲ 72.818,76 €". An alert that fires while the chart is open
  appears at once, without a reload.

Hovering a candle lists its notes and alerts below the chart. The "Beleške" and "Alerti"
toggles above the chart hide or show each kind; the choice is remembered in the browser.
Fired alerts of a pair in a period come from
`GET /api/alerts?symbol=BTCEUR&triggered_from_ms=...&triggered_to_ms=...` (UTC milliseconds,
both inclusive and optional, oldest first).

## Order book

![BTC/EUR order book panel](docs/images/orderbook.png)

Next to the chart (below it on phones), the "Knjiga naloga" panel shows the live order book of
the selected pair from the Binance depth stream:

- the 10 best sell orders (red) above and the 10 best buy orders (green) below, the best
  prices closest to the middle row with the mid price and the spread ("Spread 0,012%");
- price, quantity and cumulative total per level, with a depth bar behind each row sized to
  the cumulative quantity (the largest total on either side is 100%);
- the buyer/seller ratio of the shown volume below the book ("Kupci 58% · Prodavci 42%").

Decimals follow the pair's own data, so ADA/EUR shows more of them than BTC/EUR. Changed cells
are highlighted briefly. "Zastarelo" covers the book when no new book arrived for 5 seconds or
the connection to the server is down. Clicking a price puts it into the new-alert form as the
target price for that pair; nothing is saved until the form is submitted. The "Knjiga naloga"
toggle switches the panel and its subscription off; the choice is remembered in the browser.

## Pair tags and notes

![Markets table with tag chips and a pair note](docs/images/pair-tags.png)

Pairs in the markets table can carry colored tags ("Dugoročno", "Rizično") and a short note:

- Up to 3 tag chips are shown next to the pair name, the rest as "+2"; hovering it lists all
  of them. A 🗒 icon marks a pair with a note; hovering it (tapping on a phone) shows the text.
- Clicking a chip shows only pairs with that tag ("Oznaka: Dugoročno ✕" above the table). The
  tag filter combines with the search and "Samo watchlist", and is remembered in the browser;
  it is dropped when the tag is deleted.
- "⋯" at the end of a row edits that pair: check up to 5 tags, create a new tag with one of
  8 colors, and write a note of up to 500 characters. "Upravljaj oznakama" renames, recolors
  and deletes tags; deleting asks first and says how many pairs use the tag.
- Changes made in one browser appear in every open dashboard right away. On a read-only
  server (`NOTES_WRITE_ENABLED=false`) the edit controls are hidden.

## Pair page

![BTC/EUR pair page with chart, order book, alerts and tags](docs/images/pair-page.png)

Every pair has its own page at `/pair/BTCEUR` (`btceur` and `BTC-EUR` redirect there). The pair
name in the markets table is a real link to it, so Cmd+click (Ctrl+click) opens it in a new
tab; clicking anywhere else in the row still shows the pair in the dashboard's chart.

The page shows, all live over the same WebSocket as the dashboard:

- the price, 24h change, bid/ask/spread, and 24-hour and 7-day statistics;
- the chart (with `?interval=` in the address) and the order book of this pair;
- "Alerti za BTC/EUR": the pair's active and switched-off alerts and its last 10 fired ones,
  with "Isključi"/"Uključi" and "Obriši" (on the dashboard too). The form for a new alert has
  the pair already chosen and shows the current price as a hint, not as a value. A fired alert
  moves to "Poslednji okinuti" at once;
- the pair's tags and note in full, edited with "Izmeni" in the same panel as "⋯" in the table;
- the chart notes of the pair, newest first; clicking one moves the chart to that moment.

← and → open the previous or next pair with the same chart interval, and "← Svi parovi" goes
back to the dashboard. On a read-only server (`NOTES_WRITE_ENABLED=false`) the edit buttons
for tags and notes are hidden, as on the dashboard.

## Virtual trading

![Virtual trading panel with an order preview, positions and trade history](docs/images/paper-trading.png)

The "Virtuelno trgovanje" panel lets visitors practise trading with made-up euros at live
Binance prices. It is marked "VIRTUELNO – bez pravog novca" at the top, and that label stays in
view while the panel scrolls. Nothing is ever sent to the exchange: there are no API keys, no
wallet and no real money. The account is shared by every visitor.

- **Overview:** cash, value of the positions, total (equity) and the result since the start
  in EUR and %, green or red.
- **Statistics:** a row of cards with the number of trades, the share of sells with a profit,
  the realized result and the fees paid since the last reset; hovering shows buys/sells, the
  most traded pair and the best and worst sell (`GET /api/paper/stats`, optional `from_ms`
  and `to_ms`). A rate or sell that does not exist yet shows "—", never 0.
- **Order form:** pair, "Kupi"/"Prodaj", an amount in EUR (fee included) or a quantity for a
  buy, a quantity or "Prodaj sve" for a sell. "Pregled" asks `POST /api/paper/preview` and shows
  the price and its source (ask for a buy, bid for a sell), quantity, fee and total; only
  "Potvrdi – virtuelno" places the order. The server executes it at its own live price at that
  moment, so it can differ slightly from the preview. A preview is dropped when the form or the
  shared account changes. Errors from the server ("Nedovoljno sredstava", stale price, too many
  requests) appear under the form.
- **Limit orders:** "Tržišni"/"Limit" in the form. A limit order adds a "Limit cena" and is
  placed at once with "Postavi limit – virtuelno": a buy fills when the ask falls to the limit
  ("kupi BTC kad cena padne na 65.000"), a sell when the bid rises to it ("prodaj kad dostigne
  75.000"), always at the limit price and as a whole. Until then a buy reserves its value plus
  fee and a sell its quantity; the form shows what will be reserved, and reserved cash or
  quantity cannot be used by another order. A limit the market has already reached is refused
  (use a market order). At most 20 orders can be open; "Otvoreni limit nalozi" lists them
  with an "Otkaži" button that frees the reservation. Orders are checked on every live price
  (a stale price never fills one), are filled exactly once, and survive a restart.
- **Positions:** quantity, average price (buy fees included), current price, value and the
  unrealized result in EUR and %; a position whose price is not live is greyed out.
- **Stop-loss and take-profit:** the "SL" and "TP" columns of a position (on the pair page
  "Izmeni SL/TP") open a small form that shows how far each level is from the current bid in
  %. When the bid falls to the stop-loss or rises to the take-profit, the server cancels the
  pair's open sell limit orders and sells the whole position at the bid, exactly once; the
  trade is marked "Prodaja (Stop-loss)" / "Prodaja (Take-profit)" and a toast says
  "Stop-loss izvršen: BTC/EUR". It is a market sell, so after a jump past the level it fills
  at the bid of that moment, which can be worse than the level. A stale price never triggers
  it, and the levels go away with the position: a new buy of the pair starts without them
  (`PUT /api/paper/positions/{symbol}/exits` with `{"stop_loss", "take_profit"}`, null
  removes a level). On the pair's chart they are dashed horizontal lines, hidden with the
  "Trgovanje" toggle.
- **Trade history:** the last 50 trades with time, side, quantity, price, fee and the total
  change of cash. "Preuzmi CSV" downloads every trade since the last reset as
  `changewatch_virtuelno_YYYY-MM-DD.csv` (`GET /api/export/paper-trades.csv`, optional
  `symbol`, `from_ms` and `to_ms`). **These are virtual trades with made-up euros, not real
  ones**: the file is a practice log, not a statement of any real account or a tax record.
- **Account value chart:** equity snapshots (every 5 minutes and after each order) for 24h, 7d
  or everything.
- **"Vrati na početak"** resets the account to `PAPER_STARTING_BALANCE` after a confirmation
  that explains positions and history are deleted for everyone; open limit orders are
  cancelled.
- **Chart markers:** executed virtual trades appear on the pair's chart as "K" (buy, below the
  candle) and "P" (sell, above it); the "Trgovanje" toggle next to "Beleške" and "Alerti"
  hides them.

Everything updates live over the WebSocket (`paper_account_updated`, `paper_trade`,
`paper_limit_order_updated`, `paper_reset`) and is loaded again after a reconnect. The pair
page shows the position in that pair with "Kupi – virtuelno" and "Prodaj – virtuelno" buttons
that open the same form for it, and that pair's open limit orders.
With `PAPER_TRADING_ENABLED=false` the form, the buttons and the reset are hidden and the
panel says "Virtuelno trgovanje je isključeno"; positions and history stay readable.

The fee is an approximation (`PAPER_FEE_PERCENT`, 0.1% by default), always charged in EUR. It
is not Binance's real fee, which depends on the account tier and BNB discounts. There is no
slippage: an order fills completely at the best bid or ask.

## Event processing architecture

```text
Binance WebSocket
      │  ticker, rolling, kline, status
      ▼
MarketDataService ── keeps the latest state, drops duplicates
      │  publish(): only enqueues, never waits for a subscriber (*)
      ▼
EventBus ── one bounded queue + one worker task per subscriber
      ├─► [latest   queue] ─► worker ─► browser_broadcast  (WebSocket to browsers)
      ├─► [keep_all queue] ─► worker ─► candle_storage     (database)
      ├─► [keep_all queue] ─► worker ─► alerts             (price alerts)
      ├─► [latest   queue] ─► worker ─► paper_valuation    (virtual account value)
      ├─► [keep_all queue] ─► worker ─► paper_limit_orders (virtual limit orders)
      └─► [keep_all queue] ─► worker ─► paper_exits        (virtual stop-loss/take-profit)
```

(*) Except when a `keep_all` queue is full, see below. Order books take their own path
(Binance → OrderBookService → browsers) and do not go through the EventBus.

Each subscriber works at its own pace, so a slow database write no longer delays the prices
in the browser. What happens when a subscriber falls behind depends on its queue policy:

- **`latest`** (browsers): only the newest event per pair and kind waits in the queue. A new
  BTC/EUR price replaces the waiting one in place (counted as `replaced`), so a slow browser
  connection gets the current price instead of a backlog of old ones. Closed candles have
  their own key and are never replaced by the next candle. If the queue is full of different
  pairs, the oldest waiting event is dropped.
- **`keep_all`** (database, alerts, limit orders, stop-loss/take-profit): every event is
  kept, in order, so even a short price spike reaches an alert, limit order or exit level. When the queue is full, `publish` waits
  up to 1 s for room (backpressure); if there is still none, the event is dropped, counted as
  `dropped` and logged as an error.

Queue sizes come from `EVENT_QUEUE_SIZE_LATEST` (default 100) and
`EVENT_QUEUE_SIZE_KEEP_ALL` (default 1000). `GET /api/status` lists every queue under
`event_queues`: current and largest size seen, processed, replaced and dropped events, and the
delay from publish until the subscriber has handled the event (average and p95 over the last
1000 events). A queue more than 80% full or with a p95 delay above 500 ms logs a WARNING, at
most once a minute per queue.

## Limitations

- Chart notes (`/api/notes`) are shared by every visitor: there are no accounts, so anyone
  who can open the app can add, edit or delete any note. At most 500 notes are stored.
- For a public demo, set `NOTES_WRITE_ENABLED=false`: notes stay visible, but creating,
  editing and deleting them returns 403. `GET /api/notes/config` tells the UI which mode
  the server is in.
- Notes are not removed by the candle cleanup (`CANDLE_RETENTION_DAYS`).
- Pair tags and pair notes (`/api/tags`, `/api/pairs`) are shared by every visitor too:
  anyone can create, rename or delete a tag, change which tags a pair has, or edit its note.
  At most 20 tags in total and 5 per pair; a pair note is at most 500 characters.
  `NOTES_WRITE_ENABLED=false` makes them read-only as well.
- The virtual trading account is shared by every visitor too, and anyone can reset it.
  `PAPER_TRADING_ENABLED=false` turns orders and resets off.

## Running locally

```bash
pip install -r requirements-dev.txt
cp .env.example .env
uvicorn app.main:app --reload
```

Alternatively, `python -m app` starts the same server with `HOST` and `PORT` from `.env`
(default `127.0.0.1:8000`); auto-reload is on only when `APP_ENV=development`.

`.env.example` is generated from `Settings` in `app/config.py`: after adding or changing a
setting, run `python -m app.tools.gen_env_example` (a test fails until you do).

Checks before committing:

```bash
pytest
ruff check .
mypy
```

## Deploy: health and readiness checks

Point the platform's two probes at different addresses:

| Probe | Address | Answers | Platform action |
|---|---|---|---|
| Liveness | `GET /health` | Always 200 while the process runs; `status: "degraded"` without a Binance connection | Restart the container only when this stops answering |
| Readiness | `GET /ready` | 200 when the database answers `SELECT 1` within 2 s and Binance data is usable (stream connected, or fresh REST fallback prices); otherwise 503 | Stop sending traffic to the instance until it is 200 again |

Do not use `/ready` as the liveness probe: a Binance outage would then restart the
container in a loop, and a restart does not fix it. `/ready` reads only state the app
already has, so frequent probes never open a Binance connection or call Binance REST.
Both answer with `Cache-Control: no-store` and are not rate limited.
