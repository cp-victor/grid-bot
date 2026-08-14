# Extended BTC-USD Grid Bot

A Python grid-trading bot for the Extended `BTC-USD` perpetual market. It uses
real public market data and paper execution, so the strategy can be observed
without an exchange account or real funds.

The project focuses on the backend behavior that is easy to get wrong in a
trading system: partial fills, exact counter sizing, duplicate events,
ambiguous retries, market-data outages and risk checks before an order is
created.

## Current scope

Implemented and running:

- public Extended mainnet best bid/offer and hourly funding data;
- paper grid execution with a shared React dashboard;
- exact counter-orders for full and partial fills;
- live fill notifications and visible initial/counter order provenance;
- post-only behavior, dust accumulation and self-cross prevention;
- startup buying-power preview and runtime risk guards;
- WebSocket reconnect with public REST fallback;
- optional three-session invite link for a hosted instance.

Deliberately not enabled:

- real or testnet order submission;
- private account WebSocket authentication;
- settled paper funding payments;
- transactional persistence of fills and counter intents.

No private key or Extended credential is required by the current runtime.

## Strategy parameters

The dashboard persists its last saved configuration. The values below are the
defaults used when no saved state exists.

| Parameter | What it controls | Default |
| --- | --- | --- |
| `lower_price` / `upper_price` | Inclusive price range in which initial grid levels may be created. The live midpoint must be inside it when the bot starts. | `62000` / `65000` |
| `spacing` | USD distance between adjacent levels. A filled buy creates its sell counter one spacing higher; a filled sell creates its buy counter one spacing lower. | `25` |
| `sizing_mode` | `fixed_base` uses the same BTC quantity at every level; `fixed_notional` converts the configured USD value to BTC and rounds down to the exchange size step. | `fixed_base` (`0.00010` BTC); notional alternative: `$10` |
| `leverage` | Multiplies usable equity when calculating local buying power. It does not change order quantity. | `2x` |
| `margin_buffer_ratio` | Fraction of equity reserved before buying power is calculated. | `0.20` (20%) |
| `paper_equity` | Starting account equity used by paper PnL, margin and preflight calculations. | `$1,000` |
| `max_gross_notional` | Blocks startup if the sum of all initial order notionals exceeds this local limit. | `$1,000` |
| `max_abs_position` | Halts after recording an authoritative fill if the absolute BTC position exceeds this limit. | `0.005 BTC` |
| `max_session_loss` | Halts when paper PnL since the current grid started reaches this loss. | `$50` |
| `max_abs_hourly_funding_rate` | Stops new paper fills when the absolute Extended hourly funding rate exceeds this decimal value. | `0.005` (0.5%) |
| `emergency_slippage_bps` | Reserved price tolerance for a future reduce-only emergency close. Current grid orders are post-only, so this does not affect them. | `150 bps` (1.5%) |

## Grid behavior

When the bot starts, it takes the current midpoint as the pivot, aligns it to
the instrument price step, and creates buy levels below it and sell levels
above it.

```text
62,500  SELL
62,250  SELL
62,000  pivot
61,750  BUY
61,500  BUY
```

A fill creates an opposite order one spacing away. The counter quantity is the
quantity that actually filled, not the original order quantity:

```text
BUY order:       0.00020 BTC @ 61,750
partial fill:    0.00005 BTC
required counter: SELL 0.00005 BTC @ 62,000
```

If `0.00005 BTC` is below the exchange minimum order size, it is held in a dust
bucket. A second `0.00005 BTC` fill makes the total tradeable and creates one
`0.00010 BTC` counter. Nothing is rounded upward or silently lost.

When that sell fills, it creates the next buy at the previous level. Each
managed order therefore follows the same fill-to-counter transition; there is
no single pair object that assumes both legs fill completely.

## Keeping the counter quantity exact

`TRADE` events are the authoritative quantity source. Every trade has a unique
trade ID, and the engine processes each ID once. Replaying the same event over
WebSocket or REST produces no additional counter.

The important sequence is:

```text
validate fill
    -> record unique trade ID and filled quantity
    -> create deterministic counter intent
    -> attempt exchange delivery
```

The intent exists before delivery is attempted. If an HTTP request times out,
the result is ambiguous: the exchange may have accepted the order even though
the response was lost. The delivery policy first looks up the deterministic
client order ID and retries only after proving that the order does not exist.

This provides idempotent behavior inside the engine. A production deployment
would additionally commit the trade ID and counter intent in one database
transaction before network submission; that durable runtime outbox is outside
the current paper-only scope.

## REST, WebSocket and recovery

The two APIs have different jobs:

```text
WebSocket  -> low-latency pushed market/account events
REST       -> snapshots, queries and recovery after a gap
```

The running paper bot consumes Extended's public order-book WebSocket. During
a disconnect it polls the public REST book, reconnects with backoff, compares a
fresh snapshot and then resumes. Client pings also detect half-open sockets that
never delivered a close frame. A recovery limit prevents endless flapping.

The domain reconciler is also tested with private-shaped trade history: a trade
missed on WebSocket enters the same deduplicated `process_execution()` path
when REST returns it. The authenticated private adapter is not connected to the
web runtime yet.

## Maker, taker and self-cross

Maker/taker describes an execution, not whether it is a buy or sell:

- a maker order was already resting in the order book and supplied liquidity;
- a taker order crossed the book on arrival and consumed liquidity.

Normal grid orders are post-only: they either rest as maker or are rejected.
This avoids accidentally paying taker fees when a fast price move puts a new
counter on the wrong side of the spread.

The engine also defers a counter that would match one of its own opposite
orders. This is self-cross prevention. The exact intent and quantity remain
recorded and become eligible after the blocking order is no longer active.

## Startup capital check

Before starting, the dashboard shows whether the configured grid fits in the
paper account. It calculates:

- gross notional of every initial order;
- worst projected long and short exposure;
- required initial margin at the selected leverage;
- available margin after the configured safety buffer.

The capacity check follows the Extended-style worst-side calculation:

```text
long exposure  = abs(position value + open buys + planned buys)
short exposure = abs(position value - open sells - planned sells)
required margin = max(long exposure, short exposure) / leverage
```

Gross notional is still displayed because it is useful for understanding the
size of the whole grid, even though both sides cannot become directional
exposure at the same time.

## Funding behavior

The dashboard reads Extended's current hourly funding rate, projects the next
hour for the current paper position and stops new fills when the configured
absolute-rate guard is exceeded. Unsettled funding is also represented in the
risk model and can invalidate a buying-power assessment.

The paper runtime does **not** periodically debit or credit funding into its
cash/PnL. Accurate settlement would require the venue's funding timestamps and
authenticated payment history. The UI therefore labels the value as a
projection rather than pretending it has been paid.

## Run locally

Requirements: Python 3.12+ and Node.js 24+.

```bash
python -m venv .venv
.venv/bin/pip install -e '.[dev]'

cd frontend
npm ci
npm run build
cd ..

.venv/bin/grid-bot-web
```

Open `http://localhost:8000`.

The Docker image builds both the frontend and backend:

```bash
cp .env.example .env
# Set GRID_BOT_HOST and GRID_BOT_INVITE_TOKEN before using Compose.
docker compose up --build -d
```

Compose exposes only Caddy on ports 80/443. Caddy provisions HTTPS and proxies
requests to the application on the private Compose network; FastAPI's port is
not published directly.

Runtime events are appended to `/app/var/grid-bot.log` in the persistent Docker
volume. The active file rotates at 5 MB and keeps five backups by default, for
an approximate 30 MB maximum. Inspect it on the host with:

```bash
docker compose exec grid-bot tail -f /app/var/grid-bot.log
```

## Tests

Run all checks with:

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/pytest --cov=grid_bot --cov-report=term-missing -q
cd frontend && npm test && npm run build
```

Validated before publication:

```text
125 Python tests passing
3 frontend notification tests passing
Ruff passing
mypy strict passing
TypeScript/Vite production build passing
```

The highest-value scenarios include:

- one and multiple partial fills creating only their exact new quantity;
- duplicate and out-of-order trade delivery;
- partial fills below minimum size accumulating as dust;
- a counter fill creating the reverse leg at the previous level;
- timeout after acceptance versus timeout before acceptance;
- retry with the same deterministic client order ID;
- REST replay recovering a WebSocket trade without duplicating it;
- JSON engine snapshot retaining deduplication and pending intents;
- post-only gaps and self-cross deferral;
- stale market-data pause, reconciliation and bounded auto-resume;
- randomized invariant: all unique fill quantity equals counters plus dust.

Tests use committed Extended-shaped fixtures and never require the network.

## Project structure

```text
src/grid_bot/
  grid.py            grid levels, sizing and instrument rules
  risk.py            buying-power and margin calculations
  engine.py          fill/counter state machine and snapshots
  exchange.py        safe delivery and ambiguous retry policy
  extended.py        Extended payload parsing and projections
  reconciliation.py  REST trade/position convergence
  market_data.py     public REST/WebSocket market feed
  runtime.py         paper execution, guards and supervisors
  admission.py       optional three-session invite gate
  webapp.py          FastAPI routes and dashboard WebSocket

frontend/src/        React dashboard
tests/               deterministic unit and integration-style tests
```

## Hosted access

Set a high-entropy invite token on the server and share it in the URL fragment:

```text
https://grid.example.com/#invite=<token>
```

React exchanges the token in a POST body for an `HttpOnly`, `Secure`,
`SameSite=Strict` cookie and removes it from the visible URL. At most two
browser sessions are admitted by default. Both see and control the same bot
runtime; multiple tabs with the same cookie use one slot.

The gate is intentionally fail-closed in `compose.yaml`: the container refuses
to start without a token. Session leases are stored in the persistent volume
without the invite token and remain valid for seven days by default, including
across container or host restarts. The deployment uses one application worker
so admission limits and the singleton bot runtime stay consistent.

## Production follow-up

The next step for real Extended testnet execution would be a transactional
SQLite outbox plus the official signed client and private account stream. The
startup and periodic reconciler would then ingest orders, trades, positions,
balances and settled funding before allowing order delivery.

Useful references:

- [Extended API documentation](https://api.docs.extended.exchange/)
- [Extended funding payments](https://docs.extended.exchange/extended-resources/trading/funding-payments)
