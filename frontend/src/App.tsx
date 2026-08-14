import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { takeUnseenFills } from "./fillNotifications";
import type { AdmissionStatus, BotSettings, DashboardState, TimelinePoint } from "./types";

type Fill = DashboardState["fills"][number];
type ManagedOrder = DashboardState["orders"][number];
type FillToast = {
  fill: Fill;
  counter: ManagedOrder | null;
};

const money = (value: string | null | undefined, digits = 2) => {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: digits,
  }).format(Number(value));
};

const number = (value: string | null | undefined, digits = 5) => {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: digits }).format(Number(value));
};

const percent = (value: string | null | undefined, digits = 4) => {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return `${(Number(value) * 100).toFixed(digits)}%`;
};

function pathFor(
  points: TimelinePoint[],
  field: "bid" | "ask" | "mark",
  min: number,
  max: number,
) {
  const width = 1000;
  const height = 260;
  const span = Math.max(max - min, 0.000001);
  return points
    .map((point, index) => {
      const raw = point[field];
      if (raw == null) return "";
      const x = points.length === 1 ? width : (index / (points.length - 1)) * width;
      const y = height - ((Number(raw) - min) / span) * height;
      return `${index === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

function MarketTimeline({ points }: { points: TimelinePoint[] }) {
  const values = points.flatMap((point) => [point.bid, point.ask, point.mark]
    .filter((value): value is string => value != null)
    .map(Number));
  const rawMin = values.length ? Math.min(...values) : 0;
  const rawMax = values.length ? Math.max(...values) : 1;
  const padding = Math.max((rawMax - rawMin) * 0.12, rawMax * 0.00002, 1);
  const min = rawMin - padding;
  const max = rawMax + padding;
  const source = points.at(-1)?.source ?? "waiting";

  return (
    <div className="chart-wrap">
      <div className="chart-head">
        <div>
          <span className="eyebrow">LIVE MICROSTRUCTURE</span>
          <h2>Best bid / ask over time</h2>
        </div>
        <div className="legend">
          <span><i className="dot bid" /> bid</span>
          <span><i className="dot ask" /> ask</span>
          <span><i className="dot mark" /> mark</span>
          <em>{source.replace("_", " ")}</em>
        </div>
      </div>
      <div className="chart-stage">
        {points.length < 2 && <div className="chart-empty">Waiting for Extended market data…</div>}
        <svg viewBox="0 0 1000 260" preserveAspectRatio="none" aria-label="BTC-USD market timeline">
          <defs>
            <linearGradient id="bidGlow" x1="0" y1="0" x2="1" y2="0">
              <stop offset="0" stopColor="#31e6a3" stopOpacity="0.25" />
              <stop offset="1" stopColor="#31e6a3" />
            </linearGradient>
            <linearGradient id="askGlow" x1="0" y1="0" x2="1" y2="0">
              <stop offset="0" stopColor="#ff6c88" stopOpacity="0.25" />
              <stop offset="1" stopColor="#ff6c88" />
            </linearGradient>
          </defs>
          <g className="grid-lines">
            {[0, 65, 130, 195, 260].map((y) => <line key={y} x1="0" x2="1000" y1={y} y2={y} />)}
          </g>
          <path className="line mark-line" d={pathFor(points, "mark", min, max)} />
          <path className="line bid-line" d={pathFor(points, "bid", min, max)} />
          <path className="line ask-line" d={pathFor(points, "ask", min, max)} />
        </svg>
        <div className="axis-label top">{money(String(max), 1)}</div>
        <div className="axis-label bottom">{money(String(min), 1)}</div>
      </div>
    </div>
  );
}

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return <label className="field"><span>{label}</span>{children}{hint && <small>{hint}</small>}</label>;
}

function AccessGate({
  status,
  error,
  hasInvite,
}: {
  status: AdmissionStatus;
  error: string | null;
  hasInvite: boolean;
}) {
  const full = status.active_sessions >= status.max_sessions;
  return <div className="access-shell">
    <section className="access-card">
      <div className="brand access-brand">
        <div className="brand-mark">X</div>
        <div><strong>GRID / BTC</strong><span>Extended paper environment</span></div>
      </div>
      <span className="eyebrow">PRIVATE ACCESS SESSION</span>
      <h1>{full ? "All viewing slots are occupied" : hasInvite ? "Validating invitation…" : "Invitation required"}</h1>
      <p>{error ?? (full
        ? "This page will admit you automatically when one browser disconnects."
        : hasInvite
          ? "Creating a secure browser lease. No account or email is required."
          : "Open the complete private link supplied by the project owner.")}</p>
      <div className="slot-row">
        {Array.from({ length: status.max_sessions }, (_, index) =>
          <div className={`slot ${index < status.active_sessions ? "used" : "free"}`} key={index}>
            <i /><span>SLOT {index + 1}</span><b>{index < status.active_sessions ? "IN USE" : "AVAILABLE"}</b>
          </div>)}
      </div>
      {full && <div className="access-wait"><i /> Waiting for an available slot…</div>}
      <small>Maximum {status.max_sessions} admitted browser sessions · access remains valid for seven days</small>
    </section>
  </div>;
}

function App() {
  const [inviteToken] = useState(() => new URLSearchParams(location.hash.slice(1)).get("invite"));
  const [admission, setAdmission] = useState<AdmissionStatus | null>(null);
  const [admissionError, setAdmissionError] = useState<string | null>(null);
  const [admissionAttempt, setAdmissionAttempt] = useState(0);
  const [state, setState] = useState<DashboardState | null>(null);
  const [form, setForm] = useState<BotSettings | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fillToasts, setFillToasts] = useState<FillToast[]>([]);
  const formDirty = useRef(false);
  const fillBaselineReady = useRef(false);
  const seenFillIds = useRef(new Set<string>());
  const fillToastTimers = useRef(new Map<string, number>());

  const dismissFillToast = (executionId: string) => {
    const timer = fillToastTimers.current.get(executionId);
    if (timer != null) window.clearTimeout(timer);
    fillToastTimers.current.delete(executionId);
    setFillToasts((current) => current.filter(
      ({ fill }) => fill.execution_id !== executionId,
    ));
  };

  const observeFills = (next: DashboardState) => {
    const newFills = takeUnseenFills(
      next.fills,
      seenFillIds.current,
      fillBaselineReady.current,
    );
    fillBaselineReady.current = true;
    if (!newFills.length) return;

    const additions = newFills.map((fill) => ({
      fill,
      counter: fill.counter_intent_id == null
        ? null
        : next.orders.find(
          (order) => order.client_order_id === fill.counter_intent_id,
        ) ?? null,
    }));
    setFillToasts((current) => [...current, ...additions].slice(-6));
    for (const { fill } of additions) {
      const existing = fillToastTimers.current.get(fill.execution_id);
      if (existing != null) window.clearTimeout(existing);
      fillToastTimers.current.set(fill.execution_id, window.setTimeout(() => {
        fillToastTimers.current.delete(fill.execution_id);
        setFillToasts((current) => current.filter(
          (toast) => toast.fill.execution_id !== fill.execution_id,
        ));
      }, 6500));
    }
  };

  useEffect(() => () => {
    for (const timer of fillToastTimers.current.values()) window.clearTimeout(timer);
    fillToastTimers.current.clear();
  }, []);

  useEffect(() => {
    let cancelled = false;
    let retry: number | undefined;

    const checkAdmission = async () => {
      try {
        const statusResponse = await fetch("/api/admission/status");
        const status = await statusResponse.json() as AdmissionStatus;
        if (cancelled) return;
        if (!status.enabled || status.admitted) {
          setAdmission(status);
          setAdmissionError(null);
          return;
        }
        if (!inviteToken) {
          setAdmission(status);
          setAdmissionError(null);
          return;
        }

        const claimResponse = await fetch("/api/admission/claim", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ invite_token: inviteToken }),
        });
        const claimed = await claimResponse.json() as AdmissionStatus & { detail?: string };
        if (cancelled) return;
        if (claimResponse.ok) {
          history.replaceState(null, "", `${location.pathname}${location.search}`);
          setAdmission(claimed);
          setAdmissionError(null);
          return;
        }

        setAdmission({
          enabled: true,
          admitted: false,
          active_sessions: claimed.active_sessions ?? status.active_sessions,
          max_sessions: claimed.max_sessions ?? status.max_sessions,
          retry_after_seconds: claimed.retry_after_seconds ?? status.retry_after_seconds,
        });
        if (claimResponse.status === 429) {
          setAdmissionError(null);
          retry = window.setTimeout(
            checkAdmission,
            Math.min(claimed.retry_after_seconds ?? 5, 5) * 1000,
          );
        } else {
          setAdmissionError(claimed.detail ?? `Access rejected (HTTP ${claimResponse.status})`);
        }
      } catch (reason) {
        if (!cancelled) setAdmissionError(reason instanceof Error ? reason.message : String(reason));
      }
    };

    void checkAdmission();
    return () => {
      cancelled = true;
      if (retry) window.clearTimeout(retry);
    };
  }, [inviteToken, admissionAttempt]);

  useEffect(() => {
    if (!admission?.admitted) return;

    let cancelled = false;
    const loadState = async () => {
      try {
        const response = await fetch("/api/state");
        if (response.status === 401) {
          setAdmissionAttempt((current) => current + 1);
          return;
        }
        const next = await response.json() as DashboardState;
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        if (!cancelled) {
          observeFills(next);
          setState(next);
          setForm(next.settings);
          formDirty.current = false;
        }
      } catch (reason) {
        if (!cancelled) setError(String(reason));
      }
    };
    void loadState();

    let retry: number | undefined;
    let socket: WebSocket;
    const connect = () => {
      const protocol = location.protocol === "https:" ? "wss" : "ws";
      socket = new WebSocket(`${protocol}://${location.host}/ws/dashboard`);
      socket.onmessage = (event) => {
        const next = JSON.parse(event.data) as DashboardState;
        observeFills(next);
        setState(next);
        setForm((current) => current == null || !formDirty.current ? next.settings : current);
      };
      socket.onclose = (event) => {
        if (event.code === 4401) {
          setAdmissionAttempt((current) => current + 1);
          return;
        }
        retry = window.setTimeout(connect, 1500);
      };
      socket.onerror = () => socket.close();
    };
    connect();
    return () => {
      if (retry) window.clearTimeout(retry);
      socket?.close();
    };
  }, [admission?.admitted]);

  const spread = useMemo(() => {
    if (!state?.market.bid || !state.market.ask) return null;
    return Number(state.market.ask) - Number(state.market.bid);
  }, [state?.market.ask, state?.market.bid]);

  const update = <K extends keyof BotSettings>(key: K, value: BotSettings[K]) => {
    formDirty.current = true;
    setForm((current) => current ? { ...current, [key]: value } : current);
  };

  async function request(path: string, options?: RequestInit) {
    const response = await fetch(path, options);
    const payload = await response.json();
    if (response.status === 401) {
      setAdmissionAttempt((current) => current + 1);
    }
    if (!response.ok) throw new Error(payload.detail ?? `HTTP ${response.status}`);
    return payload;
  }

  async function save(event?: FormEvent): Promise<boolean> {
    event?.preventDefault();
    if (!form) return false;
    setBusy(true);
    setError(null);
    try {
      const saved = await request("/api/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(form),
      }) as BotSettings;
      formDirty.current = false;
      setForm(saved);
      return true;
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function start() {
    try {
      if (!(await save())) return;
      setBusy(true);
      setError(null);
      await request("/api/bot/start", { method: "POST" });
      setSettingsOpen(false);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }

  async function stop() {
    setBusy(true);
    setError(null);
    try {
      await request("/api/bot/stop", { method: "POST" });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }

  if (!admission) return <div className="loading">Checking private access…</div>;
  if (!admission.admitted) return <AccessGate status={admission} error={admissionError} hasInvite={inviteToken != null} />;
  if (!state || !form) return <div className="loading">Booting shared strategy control plane…</div>;
  const running = state.system.bot_status === "running"
    || state.system.bot_status === "starting"
    || state.system.bot_status === "paused_reconciling";
  const halted = state.system.bot_status === "halted";
  const pnl = Number(state.performance.paper_pnl);
  const counterOrderCount = state.orders.filter((order) => order.origin === "counter").length;

  return (
    <div className="shell">
      <div className="fill-toast-stack" aria-live="polite" aria-label="New fills">
        {fillToasts.map(({ fill, counter }) => <article
          className={`fill-toast ${fill.side}`}
          key={fill.execution_id}
          role="status"
        >
          <div className="fill-toast-head">
            <span>ORDER FILLED · {fill.liquidity_role.toUpperCase()}</span>
            <button
              type="button"
              aria-label="Dismiss fill notification"
              onClick={() => dismissFillToast(fill.execution_id)}
            >×</button>
          </div>
          <strong>
            <b className={fill.side === "buy" ? "green" : "red"}>{fill.side.toUpperCase()}</b>
            {" "}{fill.quantity} BTC @ {money(fill.price, 1)}
          </strong>
          {counter
            ? <small>
              Counter: {counter.side.toUpperCase()} {counter.quantity} BTC @ {money(counter.price, 1)} · {counter.delivery_status.replaceAll("_", " ")}
            </small>
            : <small>{fill.counter_intent_id == null
              ? "Counter quantity is accumulating until it reaches the exchange minimum."
              : "Counter intent created and awaiting order projection."}</small>}
          <i className="fill-toast-life" />
        </article>)}
      </div>
      <header className="topbar">
        <div className="brand">
          <div className="brand-mark">X</div>
          <div><strong>GRID / BTC</strong><span>Extended control plane</span></div>
        </div>
        <div className="top-status">
          <span className={`transport ${state.system.feed_transport}`}>
            {state.system.feed_transport.replace("_", " ")}
          </span>
          <span className="network">{state.settings.network}</span>
        </div>
        <div className="actions">
          <button className="ghost" onClick={() => setSettingsOpen(!settingsOpen)}>Parameters</button>
          {running || halted
            ? <button className="danger" disabled={busy} onClick={stop}>{halted ? "Acknowledge halt" : "Stop bot"}</button>
            : <button className="primary" disabled={busy} onClick={start}>Start paper bot</button>}
        </div>
      </header>

      <main>
        <section className="hero-row">
          <div className="market-title">
            <div className="coin">₿</div>
            <div><span>{state.market.symbol} PERPETUAL</span><strong>{money(state.market.mark, 1)}</strong></div>
            <span className={`status-pill ${state.system.bot_status}`}>{state.system.bot_status}</span>
          </div>
          <div className="quote-pair">
            <div><span>BEST BID</span><strong className="green">{money(state.market.bid, 1)}</strong><small>{number(state.market.bid_quantity)} BTC</small></div>
            <div><span>BEST ASK</span><strong className="red">{money(state.market.ask, 1)}</strong><small>{number(state.market.ask_quantity)} BTC</small></div>
            <div><span>SPREAD</span><strong>{spread == null ? "—" : money(String(spread), 2)}</strong><small>top of book</small></div>
          </div>
        </section>

        <div className="mode-banner">
          <div><b>PAPER EXECUTION</b> · real public Extended {state.settings.network} market data</div>
          <span>No wallet funds or signed orders are used</span>
        </div>

        {error && <div className="error-banner"><b>Command rejected</b><span>{error}</span><button onClick={() => setError(null)}>×</button></div>}
        {state.performance.halt_reason && <div className="halt-banner"><b>Risk halt</b><span>{state.performance.halt_reason}</span></div>}

        <section className={`preflight-card ${state.preflight.passed ? "pass" : "blocked"}`}>
          <div className="preflight-head">
            <div>
              <span className="eyebrow">STARTUP CAPITAL CHECK</span>
            </div>
            <div className={`preflight-result ${state.preflight.passed ? "pass" : "blocked"}`}>
              <i /> {state.preflight.passed ? "PASS" : state.preflight.status.replaceAll("_", " ")}
            </div>
          </div>
          {state.preflight.passed ? <>
            <div className="capital-equation">
              <div><span>CONFIGURED EQUITY</span><strong>{money(state.preflight.configured_equity)}</strong><small>paper account balance</small></div>
              <b>×</b>
              <div><span>AFTER SAFETY BUFFER</span><strong>{money(state.preflight.usable_equity_after_buffer)}</strong><small>{percent(state.preflight.margin_buffer_ratio, 0)} held back</small></div>
              <b>× {state.preflight.leverage} leverage =</b>
              <div className="highlight"><span>AVAILABLE BUYING POWER</span><strong>{money(state.preflight.available_buying_power)}</strong><small>maximum exposure allowed locally</small></div>
              <b>vs</b>
              <div><span>GRID WORST SIDE</span><strong>{money(state.preflight.required_worst_side_exposure)}</strong><small>{state.preflight.limiting_side?.toUpperCase()} side limits the check</small></div>
            </div>
            <div className="preflight-summary">
              <p>
                The initial grid has <b>{state.preflight.order_count} orders</b> totaling <b>{money(state.preflight.gross_order_notional)}</b> in gross order notional.
                Extended reserves only the worst directional side: <b>{money(state.preflight.required_worst_side_exposure)}</b> of exposure,
                requiring <b>{money(state.preflight.required_initial_margin)}</b> in initial margin at {state.preflight.leverage}×.
              </p>
              <div><span>MINIMUM EQUITY<br />INCLUDING BUFFER</span><strong>{money(state.preflight.minimum_equity_with_buffer)}</strong></div>
              <div><span>BUYING POWER<br />LEFT AFTER GRID</span><strong>{money(state.preflight.remaining_buying_power)}</strong></div>
            </div>
          </> : <div className="preflight-error">{state.preflight.error}</div>}
          <div className="preflight-footnote">Based on saved parameters and the latest Extended BBO. Save parameter changes to recalculate. This is an initial-margin check, not yet the full liquidation-path stress test.</div>
        </section>

        <section className="metrics">
          <article><span>ESTIMATED EQUITY</span><strong>{money(state.performance.estimated_equity)}</strong><small>started {money(state.performance.starting_equity)}</small></article>
          <article><span>PAPER PNL</span><strong className={pnl >= 0 ? "green" : "red"}>{money(state.performance.paper_pnl)}</strong><small>mark-to-market</small></article>
          <article><span>NET POSITION</span><strong>{number(state.performance.net_position)} BTC</strong><small>limit {form.max_abs_position} BTC</small></article>
          <article><span>HOURLY FUNDING</span><strong>{percent(state.market.hourly_funding_rate)}</strong><small>next hour est. {money(state.market.projected_next_hour_funding, 4)}</small></article>
          <article><span>MARGIN AFTER GRID</span><strong>{money(state.risk.available_margin_after_grid)}</strong><small>buffer {percent(form.margin_buffer_ratio, 0)}</small></article>
        </section>

        <section className="main-grid">
          <MarketTimeline points={state.timeline} />
          <aside className="strategy-card">
            <div className="card-head"><span>GRID STATE</span><em>{state.strategy.order_count} levels</em></div>
            <dl>
              <div><dt>Reference pivot</dt><dd>{money(state.strategy.pivot_price, 1)}</dd></div>
              <div><dt>Range</dt><dd>{money(form.lower_price, 0)} — {money(form.upper_price, 0)}</dd></div>
              <div><dt>Spacing</dt><dd>{money(form.spacing, 1)}</dd></div>
              <div><dt>Leverage</dt><dd>{form.leverage}×</dd></div>
              <div><dt>Gross notional</dt><dd>{money(state.strategy.gross_notional)}</dd></div>
              <div><dt>Initial margin</dt><dd>{money(state.risk.required_initial_margin)}</dd></div>
              <div><dt>Maker fills</dt><dd>{number(state.performance.maker_filled_quantity)} BTC</dd></div>
              <div><dt>Taker fills</dt><dd>{number(state.performance.taker_filled_quantity)} BTC</dd></div>
              <div><dt>Data recoveries (1h)</dt><dd>{state.system.market_data_recoveries_last_hour}</dd></div>
            </dl>
            <div className={`health ${state.system.market_stale ? "bad" : "good"}`}>
              <i /> {state.system.market_stale ? "Market data stale" : "Market data fresh"}
            </div>
          </aside>
        </section>

        {settingsOpen && <>
          <button className="drawer-backdrop" type="button" aria-label="Close parameters" onClick={() => setSettingsOpen(false)} />
          <aside className="settings-drawer" role="dialog" aria-modal="true" aria-label="Strategy parameters">
          <div className="section-title">
            <div><span className="eyebrow">STRATEGY INPUT</span><h2>Parameters & circuit breakers</h2><p>Changes are accepted only while the bot is stopped.</p></div>
            <button className="drawer-close" type="button" aria-label="Close parameters" onClick={() => setSettingsOpen(false)}>×</button>
          </div>
          <form onSubmit={save}>
            <div className="form-grid">
              <Field label="Network"><select value={form.network} onChange={(e) => update("network", e.target.value as BotSettings["network"])}><option value="mainnet">Extended mainnet market data</option><option value="testnet">Extended testnet market data</option></select></Field>
              <Field label="Execution"><select value={form.execution_mode} onChange={(e) => update("execution_mode", e.target.value as BotSettings["execution_mode"])}><option value="paper">Paper only</option><option value="live_testnet">Signed testnet (locked)</option></select></Field>
              <Field label="Lower price"><input value={form.lower_price} onChange={(e) => update("lower_price", e.target.value)} /></Field>
              <Field label="Upper price"><input value={form.upper_price} onChange={(e) => update("upper_price", e.target.value)} /></Field>
              <Field label="Order spacing"><input value={form.spacing} onChange={(e) => update("spacing", e.target.value)} /></Field>
              <Field label="Sizing mode"><select value={form.sizing_mode} onChange={(e) => update("sizing_mode", e.target.value as BotSettings["sizing_mode"])}><option value="fixed_base">Fixed BTC quantity</option><option value="fixed_notional">Fixed USD notional</option></select></Field>
              {form.sizing_mode === "fixed_base"
                ? <Field label="BTC per level" hint={`Exchange minimum: ${state.market.minimum_order_size ?? "loading"}`}><input value={form.quantity_per_level} onChange={(e) => update("quantity_per_level", e.target.value)} /></Field>
                : <Field label="USD per level"><input value={form.notional_per_level} onChange={(e) => update("notional_per_level", e.target.value)} /></Field>}
              <Field label="Leverage"><input type="number" value={form.leverage} onChange={(e) => update("leverage", Number(e.target.value))} /></Field>
              <Field label="Paper equity"><input value={form.paper_equity} onChange={(e) => update("paper_equity", e.target.value)} /></Field>
              <Field label="Margin buffer" hint="0.20 = reserve 20%"><input value={form.margin_buffer_ratio} onChange={(e) => update("margin_buffer_ratio", e.target.value)} /></Field>
              <Field label="Max gross notional"><input value={form.max_gross_notional} onChange={(e) => update("max_gross_notional", e.target.value)} /></Field>
              <Field label="Max absolute position"><input value={form.max_abs_position} onChange={(e) => update("max_abs_position", e.target.value)} /></Field>
              <Field label="Session loss guard" hint="PnL loss since this grid started"><input value={form.max_session_loss} onChange={(e) => update("max_session_loss", e.target.value)} /></Field>
              <Field label="Funding-rate guard" hint="Absolute hourly decimal"><input value={form.max_abs_hourly_funding_rate} onChange={(e) => update("max_abs_hourly_funding_rate", e.target.value)} /></Field>
              <Field label="Stale-data timeout (s)"><input type="number" value={form.stale_market_seconds} onChange={(e) => update("stale_market_seconds", Number(e.target.value))} /></Field>
              <Field label="Max data recoveries / hour" hint="Further gaps trigger a hard halt"><input type="number" value={form.max_market_data_recoveries_per_hour} onChange={(e) => update("max_market_data_recoveries_per_hour", Number(e.target.value))} /></Field>
              <Field label="Emergency slippage (bps)" hint="Future reduce-only close only; grid is post-only"><input type="number" value={form.emergency_slippage_bps} onChange={(e) => update("emergency_slippage_bps", Number(e.target.value))} /></Field>
            </div>
            <div className="form-actions"><button className="ghost" type="button" onClick={() => setSettingsOpen(false)}>Close</button><button className="primary" type="submit" disabled={busy || running}>Save parameters</button></div>
          </form>
          </aside>
        </>}

        <section className="tables-grid">
          <div className="table-card orders-table">
            <div className="card-head"><span>MANAGED ORDERS</span><em>{counterOrderCount} counter · {state.orders.length} total</em></div>
            <div className="table-scroll"><table><thead><tr><th>Origin</th><th>Side</th><th>Price</th><th>Qty / filled</th><th>Lifecycle</th><th>Delivery</th></tr></thead><tbody>
              {state.orders.slice(0, 80).map((order) => <tr className={order.origin === "counter" ? "counter-order-row" : undefined} key={order.client_order_id}>
                <td>
                  <span className={`order-origin ${order.origin}`}>{order.origin}</span>
                  {order.origin === "counter" && <small className="counter-source">
                    from {order.source_side?.toUpperCase() ?? "fill"}{order.source_price ? ` @ ${money(order.source_price, 1)}` : ""}
                    {order.source_execution_ids.length > 1 ? ` · ${order.source_execution_ids.length} partials` : ""}
                  </small>}
                </td>
                <td><b className={order.side === "buy" ? "green" : "red"}>{order.side.toUpperCase()}</b></td>
                <td>{money(order.price, 1)}</td><td>{order.quantity} / {order.filled_quantity}</td><td>{order.lifecycle}</td><td>{order.delivery_status}</td>
              </tr>)}
              {!state.orders.length && <tr><td colSpan={6} className="empty">Start the paper bot to materialize the grid.</td></tr>}
            </tbody></table></div>
          </div>
          <div className="table-card">
            <div className="card-head"><span>EXECUTION LOG</span><em>deduped fills</em></div>
            <div className="table-scroll"><table><thead><tr><th>Time</th><th>Side</th><th>Price</th><th>Qty</th><th>Role</th></tr></thead><tbody>
              {state.fills.map((fill) => <tr key={fill.execution_id}><td>{new Date(fill.timestamp_ms).toLocaleTimeString()}</td><td><b className={fill.side === "buy" ? "green" : "red"}>{fill.side.toUpperCase()}</b></td><td>{money(fill.price, 1)}</td><td>{fill.quantity}</td><td>{fill.liquidity_role}</td></tr>)}
              {!state.fills.length && <tr><td colSpan={5} className="empty">No simulated executions yet.</td></tr>}
            </tbody></table></div>
          </div>
        </section>

        <section className="event-log">
          <div className="card-head"><span>RELIABILITY EVENTS</span><em>newest first</em></div>
          {state.events.slice(0, 12).map((event) => <div className="event" key={`${event.timestamp_ms}-${event.code}`}><time>{new Date(event.timestamp_ms).toLocaleTimeString()}</time><b className={event.severity}>{event.code}</b><span>{event.message}</span></div>)}
        </section>
      </main>
    </div>
  );
}

export default App;
