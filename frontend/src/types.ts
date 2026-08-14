export type BotSettings = {
  network: "testnet" | "mainnet";
  execution_mode: "paper" | "live_testnet";
  market: string;
  lower_price: string;
  upper_price: string;
  spacing: string;
  sizing_mode: "fixed_base" | "fixed_notional";
  quantity_per_level: string;
  notional_per_level: string;
  leverage: number;
  margin_buffer_ratio: string;
  paper_equity: string;
  max_gross_notional: string;
  max_abs_position: string;
  max_session_loss: string;
  max_abs_hourly_funding_rate: string;
  stale_market_seconds: number;
  max_market_data_recoveries_per_hour: number;
  emergency_slippage_bps: number;
  maker_fee_rate: string;
  taker_fee_rate: string;
  rest_poll_interval_seconds: number;
  metadata_poll_interval_seconds: number;
  reconnect_max_seconds: number;
  auto_start_paper: boolean;
};

export type TimelinePoint = {
  timestamp_ms: number;
  bid: string;
  ask: string;
  mark: string | null;
  source: string;
};

export type AdmissionStatus = {
  enabled: boolean;
  admitted: boolean;
  active_sessions: number;
  max_sessions: number;
  retry_after_seconds: number;
};

export type DashboardState = {
  server_time_ms: number;
  system: {
    bot_status: "stopped" | "starting" | "running" | "paused_reconciling" | "halted";
    feed_transport: "connecting" | "websocket" | "rest_fallback" | "offline";
    market_stale: boolean;
    last_tick_received_ms: number | null;
    last_ws_error: string | null;
    reconnect_attempts: number;
    market_data_recoveries_last_hour: number;
    live_credentials_configured: boolean;
    live_dispatch_enabled: boolean;
  };
  settings: BotSettings;
  market: {
    symbol: string;
    active: boolean | null;
    bid: string | null;
    bid_quantity: string | null;
    ask: string | null;
    ask_quantity: string | null;
    mark: string | null;
    index: string | null;
    last: string | null;
    hourly_funding_rate: string | null;
    projected_next_hour_funding: string | null;
    open_interest_notional: string | null;
    price_step: string | null;
    size_step: string | null;
    minimum_order_size: string | null;
  };
  strategy: {
    reference_price: string | null;
    pivot_price: string | null;
    order_count: number;
    gross_notional: string | null;
    buy_notional: string | null;
    sell_notional: string | null;
  };
  preflight: {
    status: "ready" | "blocked" | "waiting_for_market_data";
    passed: boolean;
    error: string | null;
    reference_price?: string;
    pivot_price?: string;
    order_count?: number;
    gross_order_notional?: string;
    buy_order_notional?: string;
    sell_order_notional?: string;
    limiting_side?: "buy" | "sell";
    required_worst_side_exposure?: string;
    configured_equity?: string;
    margin_buffer_ratio?: string;
    margin_buffer_amount?: string;
    usable_equity_after_buffer?: string;
    leverage?: number;
    available_buying_power?: string;
    remaining_buying_power?: string;
    required_initial_margin?: string;
    minimum_equity_with_buffer?: string;
    available_margin_after_grid?: string;
  };
  performance: {
    starting_equity: string;
    estimated_equity: string;
    paper_pnl: string;
    net_position: string;
    paid_fees: string;
    maker_filled_quantity: string;
    taker_filled_quantity: string;
    halt_reason: string | null;
  };
  risk: {
    usable_equity_after_buffer: string | null;
    required_initial_margin: string | null;
    available_margin_after_grid: string | null;
  };
  timeline: TimelinePoint[];
  orders: Array<{
    client_order_id: string;
    exchange_order_id: string | null;
    side: "buy" | "sell";
    price: string;
    quantity: string;
    filled_quantity: string;
    remaining_quantity: string;
    lifecycle: string;
    delivery_status: string;
    post_only: boolean;
    origin: "initial" | "counter";
    source_execution_ids: string[];
    source_side: "buy" | "sell" | null;
    source_price: string | null;
  }>;
  fills: Array<{
    execution_id: string;
    side: "buy" | "sell";
    price: string;
    quantity: string;
    liquidity_role: string;
    timestamp_ms: number;
    counter_intent_id: string | null;
  }>;
  events: Array<{
    timestamp_ms: number;
    severity: string;
    code: string;
    message: string;
  }>;
};
