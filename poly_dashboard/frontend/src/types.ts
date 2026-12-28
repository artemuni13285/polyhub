export type ContourEnv = 'paper' | 'live';

export interface WinPotential {
  payout_usd: number;
  net_profit_usd: number;
  roi_pct: number;
}

export interface AllocationSegment {
  id: string;
  label: string;
  color: string;
  amount_usd: number;
  cash_usd: number;
  equity_usd: number;
  pct_of_portfolio: number;
}

export interface VertexAIToday {
  day_key: string;
  calls: number;
  quota_pct: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  articles_scanned: number;
}

export interface VertexAIAllTime {
  signals_total: number;
  skeptic_checks: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  articles_seen_total: number;
  active_cooldowns: number;
  first_signal_at: string | null;
  last_signal_at: string | null;
}

export interface VertexAISummary {
  stage1_model: string;
  stage2_model: string;
  daily_limit: number;
  today: VertexAIToday;
  all_time: VertexAIAllTime;
}

export interface SummaryMetrics {
  initial_balance_usd: number;
  realized_equity_usd: number;
  mtm_equity_usd: number;
  cash_usd: number;
  open_cost_usd: number;
  open_mtm_value_usd: number;
  utilization_pct: number;
  open_positions_count: number;
  closed_positions_count?: number;
  realized_pnl_usd: number;
  realized_pnl_pct: number;
  unrealized_pnl_usd: number;
  unrealized_pnl_pct: number;
  win_potential: WinPotential;
  active_bots: number;
  total_bots: number;
  allocation: AllocationSegment[];
  vertex_ai: VertexAISummary | null;
  scope?: 'micro_live_only' | 'all';
  micro_live_bots_count?: number;
  excluded_dry_run_count?: number;
}

export interface ContainerInfo {
  name: string;
  image: string;
  status: string;
  running: boolean;
  running_for: string;
  cpu_pct: number;
  mem_usage: string;
  mem_used_mb: number;
  mem_pct: number;
  net_io: string;
}

export interface BotState {
  initial_balance_usd: number;
  cash_usd: number;
  peak_equity_usd: number;
  daily_start_equity_usd: number;
  daily_realized_pnl_usd?: number;
  is_active: boolean;
  pause_reason: string | null;
  updated_at: string | null;
  daily_reset_date?: string | null;
}

export interface BotMetrics {
  initial_balance_usd: number;
  cash_usd: number;
  open_positions_count: number;
  open_cost_usd: number;
  open_mtm_value_usd: number;
  realized_equity_usd: number;
  mtm_equity_usd: number;
  realized_pnl_usd: number;
  realized_pnl_pct: number;
  unrealized_pnl_usd: number;
  unrealized_pnl_pct: number;
  win_potential: WinPotential;
}

export interface SparklinePoint {
  label: string;
  value: number;
}

export type SettlementPhase = 'in_progress' | 'awaiting_oracle' | 'unknown';
export type OutcomeHint = 'likely_win' | 'likely_loss' | 'in_play';

export interface SettlementInfo {
  phase: SettlementPhase;
  source: 'weather_station_tz' | 'db_end_date' | 'gamma_api' | 'unknown' | string;
  market_end_utc: string | null;
  resolve_start_utc: string | null;
  resolve_end_utc: string | null;
  market_end_tomsk: string | null;
  resolve_start_tomsk: string | null;
  resolve_end_tomsk: string | null;
  local_timezone: string | null;
  local_end_str: string | null;
  seconds_to_market_end: number | null;
  seconds_to_resolve_start: number | null;
  is_within_24h: boolean;
}

export interface NextSettlementSummary {
  position_id: number;
  label: string;
  market_label: string;
  outcome: string;
  phase: SettlementPhase;
  market_end_utc: string | null;
  resolve_start_utc: string | null;
  resolve_end_utc: string | null;
  market_end_tomsk: string | null;
  resolve_start_tomsk: string | null;
  resolve_end_tomsk: string | null;
  local_timezone: string | null;
  seconds_to_market_end: number | null;
}

export interface PositionItem {
  id: number;
  bot_id: string;
  bot_name: string;
  bot_color: string;
  module_type?: string;
  condition_id?: string;
  event_slug?: string;
  market_label: string;
  market_question?: string;
  question?: string;
  city?: string;
  station_icao?: string;
  target_date?: string;
  horizon_days?: number;
  horizon_tag?: string;
  bucket_label?: string;
  asset?: string;
  market_type?: string;
  strike_low?: number;
  strike_high?: number | null;
  strike_label?: string;
  end_date?: string;
  spot_at_entry?: number;
  current_spot?: number;
  forward_at_entry?: number;
  iv_at_entry?: number;
  sport?: string;
  league?: string;
  match_title?: string;
  home_team?: string;
  away_team?: string;
  start_time_utc?: string;
  sharp_book?: string;
  sharp_decimal_odds?: number;
  overround?: number;
  fair_prob?: number;
  arb_group_id?: string;
  arb_group_key?: string;
  strategy_kind?: string;
  leg_index?: number;
  legs_total?: number;
  event_title?: string;
  entry_cost_usd?: number;
  payout_usd?: number | null;
  realized_pnl_usd?: number | null;
  roi_pct?: number | null;
  close_status?: 'win' | 'loss' | 'sold_profit' | 'sold_loss' | 'manual' | 'closed' | string;
  outcome: string;
  side?: string;
  token_id: string;
  shares: number;
  entry_vwap: number;
  entry_price?: number | null;
  current_price?: number | null;
  effective_price?: number;
  model_prob?: number;
  adjusted_prob?: number;
  edge_at_entry?: number;
  cost_usd: number;
  potential_payout_usd?: number | null;
  fee_usd?: number;
  mtm_price?: number;
  mtm_source?: 'clob_mid' | 'empty_bids_zero' | 'entry_fallback';
  mtm_value_usd?: number;
  unrealized_pnl_usd?: number;
  unrealized_pnl_pct?: number;
  source_wallet?: string;
  source_wallet_label?: string;
  news_title?: string;
  news_url?: string;
  news_source?: string;
  event_type?: string;
  status: string;
  exit_price?: number | null;
  pnl_usd?: number | null;
  opened_at: string | null;
  closed_at: string | null;
  win_potential: WinPotential;
  settlement?: SettlementInfo;
  outcome_hint?: OutcomeHint;
  expected_pnl_usd?: number;
  expected_payout_usd?: number;
}

export interface WhaleScoreBreakdown {
  base: number;
  win_rate: number;
  roi: number;
  pnl_turnover: number;
  slippage: number;
  sample_weight: number;
  adjusted_win_rate_pct: number;
  closed_markets: number;
}

export type WhaleTier = 'top' | 'low_sample' | 'unstable' | 'weak';

export interface WalletStat {
  address: string;
  label: string;
  category?: string;
  is_active: boolean;
  last_processed_ts: number;
  buys: number;
  sells: number;
  resolves: number;
  skip_slippage: number;
  skip_filter: number;
  skip_market_cap?: number;
  skip_dedup_cooldown?: number;
  unique_markets?: number;
  closed_markets?: number;
  closed_positions_count?: number;
  closed_turnover_usd?: number;
  total_turnover_usd?: number;
  roi_pct?: number | null;
  skip_slippage_share_pct?: number;
  wins: number;
  losses: number;
  win_rate_pct: number;
  adjusted_win_rate_pct?: number;
  sample_weight?: number;
  whale_score?: number;
  whale_tier?: WhaleTier;
  whale_tier_label_ru?: string;
  score_breakdown?: WhaleScoreBreakdown;
  rank?: number;
  realized_pnl_usd: number;
  unrealized_pnl_usd: number;
  total_pnl_usd: number;
  open_positions_count: number;
  open_cost_usd: number;
  avg_buy_slippage_pct: number | null;
  avg_skip_slippage_pct: number | null;
}

export interface StationBiasEntry {
  icao: string;
  city: string;
  unit: string;
  bias: number;
  rmse: number;
  raw_rmse: number;
  improvement: number;
  samples: number;
  calibrated: boolean;
  source: string;
  updated_at: string | null;
}

export interface StationBiasPayload {
  updated_at: string | null;
  lookback_days: number;
  calibrated_count: number;
  total_count: number;
  stations: StationBiasEntry[];
}

export interface SkipSummaryItem {
  action: string;
  count: number;
  pct: number;
}

export interface RssFeedItem {
  id: string;
  name: string;
  category: string;
  tier: number;
  enabled: boolean;
  url: string;
  articles_count: number;
  last_seen: string | null;
}

export interface NewsSignalItem {
  id: number;
  bot_id: string;
  timestamp: string;
  action: string;
  condition_id: string;
  question: string;
  side: string | null;
  event_type: string | null;
  news_source: string | null;
  news_title: string | null;
  news_url: string | null;
  stage1_prob: number | null;
  stage1_confidence: number | null;
  adjusted_prob: number | null;
  market_vwap: number | null;
  effective_price: number | null;
  net_edge: number | null;
  size_usd: number | null;
  shares: number | null;
  fee_usd: number | null;
  pnl_usd: number | null;
  summary_ru: string | null;
  rule_check: string | null;
  skeptic_note_ru: string | null;
  risk_flags: string[];
  grounding_urls: string[];
  model_name: string | null;
  tokens_in: number;
  tokens_out: number;
  est_cost_usd: number;
  latency_ms: number;
  note: string | null;
}

export interface CryptoAssetExposure {
  asset: string;
  open_count: number;
  cost_usd: number;
  cap_usd: number;
  utilization_pct: number;
  deribit_spot: number | null;
  binance_spot: number | null;
  divergence_pct: number | null;
  atm_iv_7d: number | null;
  options_count: number;
  feed_ok: boolean | null;
}

export interface ArbPairItem {
  id: number;
  pair_key: string;
  question_a: string;
  question_b: string;
  relation_type: 'IMPLICATION_A_TO_B' | 'IMPLICATION_B_TO_A' | 'MUTEX' | 'NONE' | string;
  strict_entailment: boolean;
  same_oracle: boolean;
  confidence: number;
  reason: string;
  model_name: string;
  verified_at: string | null;
  active: boolean;
  end_date_a: string | null;
  end_date_b: string | null;
}

export interface ArbPairsStats {
  total: number;
  confirmed_active: number;
  confirmed_total: number;
  rejected_total: number;
}

export interface BondVerificationItem {
  id: number;
  condition_id: string;
  outcome: string;
  question: string;
  event_slug: string;
  end_date: string;
  uma_status: string;
  target_price: number;
  fact_confirmed: boolean;
  confirmed_outcome: 'YES' | 'NO' | 'NONE' | string;
  dispute_risk: 'LOW' | 'MEDIUM' | 'HIGH' | string;
  confidence: number;
  source_url: string;
  expected_settlement_hours?: number | null;
  reason: string;
  model_name: string;
  used_grounding: boolean;
  checked_at: string;
  ttl_until?: string | null;
}

export interface BondVerificationsStats {
  total: number;
  approved: number;
  high_risk: number;
  not_confirmed: number;
}

export interface TrackerBucketEval {
  label: string;
  side: string;
  p_model: number;
  best_ask: number;
  vwap: number;
  net_edge: number;
  dead: boolean;
  ok: boolean;
  reject?: string | null;
}

export interface TrackerSnapshotItem {
  id: number;
  event_slug: string;
  event_title: string;
  tracker_key: string;
  platform: string;
  window_start: string;
  window_end: string;
  current_count: number;
  hours_elapsed: number;
  hours_remaining: number;
  proj_mean: number;
  proj_std: number;
  dispersion_k: number;
  pace_multiplier: number;
  best_edge: number | null;
  best_bucket_label?: string | null;
  best_side?: string | null;
  last_synced_at?: string | null;
  synced_at: string;
  bucket_evals?: TrackerBucketEval[];
}

export interface MakerSummaryMetrics {
  accrued_today_usd: number;
  daily_min_payout_usd: number;
  total_paid_rewards_usd: number;
  total_burned_rewards_usd: number;
  total_adverse_pnl_usd: number;
  total_merge_pnl_usd: number;
  circuit_breaker_hits: number;
  est_daily_usd: number;
  est_monthly_pct: number;
  active_slots: number;
  quoting_slots: number;
  ws_connected: boolean;
  ws_messages_total: number;
  last_tick_at?: string | null;
}

export interface MakerMarketSlot {
  slot_index: number;
  condition_id: string;
  event_slug: string;
  event_title: string;
  question: string;
  tier: 'TIER_A' | 'TIER_B' | string;
  yes_token_id: string;
  no_token_id: string;
  end_date: string;
  tick_size: number;
  rewards_min_size: number;
  rewards_max_spread: number;
  daily_pool_usd: number;
  slot_capital_usd: number;
  midpoint: number;
  best_bid: number;
  best_ask: number;
  spread_usd: number;
  our_yes_bid: number;
  our_no_bid: number;
  our_yes_shares: number;
  our_no_shares: number;
  inv_yes_shares: number;
  inv_yes_cost_usd: number;
  inv_no_shares: number;
  inv_no_cost_usd: number;
  comp_usd_in_zone: number;
  q_our: number;
  q_comp: number;
  est_daily_reward_usd: number;
  max_1h_jump_72h: number;
  jumps_ge_2c_72h: number;
  status: 'QUOTING' | 'COOLDOWN' | 'UNLOADING' | 'PAUSED' | string;
  status_reason: string;
  cooldown_until?: string | null;
  updated_at: string;
}

export interface MakerDailyRewardItem {
  utc_date: string;
  accrued_usd: number;
  paid_usd: number;
  burned_usd: number;
  adverse_pnl_usd: number;
  merge_pnl_usd: number;
  ticks_total: number;
  ticks_quoting: number;
  ticks_zero: number;
  circuit_breaker_hits: number;
  status: 'ACCRUING' | 'PAID' | 'BURNED' | 'ZERO' | string;
  settled_at?: string | null;
}

export interface ArchivedBotSummary {
  id: string;
  name: string;
  subtitle: string;
  strategy_type: string;
  module_type: string;
  icon: string;
  accent_color: string;
  db_path: string;
  db_size_bytes: number;
  container_name: string;
  container: Partial<ContainerInfo>;
  archived: boolean;
  is_active: boolean;
  pause_reason: string | null;
}

export interface BotData {
  id: string;
  env?: ContourEnv;
  execution_mode?: string;
  name: string;
  subtitle: string;
  strategy_type: string;
  module_type: 'poly_copy' | 'poly_weather' | 'poly_crypto' | 'poly_sport' | 'poly_arb' | 'poly_bonds' | 'poly_trackers' | 'poly_maker' | 'poly_news' | string;
  icon: string;
  accent_color: string;
  db_path: string;
  db_size_bytes: number;
  container_name: string;
  container: Partial<ContainerInfo>;
  error?: string;
  state: BotState;
  metrics: BotMetrics;
  total_fees_usd?: number;
  sparkline: SparklinePoint[];
  next_settlement?: NextSettlementSummary | null;
  action_counts: Record<string, number>;
  daily_stats: DailyActivityPoint[];
  analytics?: {
    pnl_series: PnlSeriesPoint[];
    daily_activity: DailyActivityPoint[];
    mtm_history?: MtmHistoryPoint[];
  };
  open_positions: PositionItem[];
  closed_positions: PositionItem[];
  details: Record<string, any>;
}

export interface UnifiedEvent {
  id: string;
  bot_id: string;
  bot_name: string;
  bot_color: string;
  timestamp: string;
  action: string;
  title: string;
  subtitle: string;
  side: string;
  price: number | null;
  size_usd: number | null;
  pnl_usd: number | null;
  note: string;
  url?: string;
}

export interface MtmHistoryPoint {
  ts_utc: string;
  realized_pnl: number;
  unrealized_mtm: number;
  total_mtm_pnl: number;
}

export interface PnlSeriesPoint {
  date: string;
  realized_pnl_usd: number;
  mtm_pnl_usd: number;
  portfolio_mtm_usd: number;
  daily_realized_pnl_usd: number;
  buys: number;
  closes: number;
  wins?: number;
  losses?: number;
  skips: number;
  buy_volume_usd: number;
  payout_usd?: number;
}

export interface DailyActivityPoint {
  date: string;
  buys: number;
  closes: number;
  wins?: number;
  losses?: number;
  skips: number;
  realized_pnl_usd: number;
  buy_volume_usd: number;
  payout_usd?: number;
  by_bot_buys?: Record<string, number>;
}

export interface GeoblockInfo {
  blocked: boolean | null;
  ip: string;
  country: string;
  region: string;
  cached?: boolean;
  checked_at?: string;
  error?: string;
}

export interface SystemMetrics {
  hostname: string;
  collected_at: string;
  cpu: {
    cores: number;
    percent: number;
    load_avg: number[];
  };
  ram: {
    total_mb: number;
    used_mb: number;
    available_mb: number;
    percent: number;
  };
  swap: {
    total_mb: number;
    used_mb: number;
    percent: number;
  };
  disk: {
    total_gb: number;
    used_gb: number;
    free_gb: number;
    percent: number;
  };
  uptime_seconds: number;
  geoblock: GeoblockInfo;
  containers: ContainerInfo[];
}

export interface SshMeta {
  host: string;
  status: 'connected' | 'connecting' | 'error' | string;
  last_success_at: string | null;
  last_attempt_at: string | null;
  last_latency_ms: number | null;
  last_error: string | null;
  cache_age_seconds: number | null;
  refresh_interval_seconds: number;
  next_refresh_in_seconds: number;
}

export interface LiveBotModeItem {
  bot_id: string;
  execution_mode: 'MICRO_LIVE' | 'LIVE' | 'LIVE_DRY_RUN' | string;
  dry_run: boolean;
}

export interface LiveBotsModeSummary {
  source: 'live_env' | 'unavailable' | string;
  live_execution_mode: 'MICRO_LIVE' | 'LIVE' | 'LIVE_DRY_RUN' | string;
  any_micro_live: boolean;
  bots: Record<string, LiveBotModeItem>;
}

export interface DashboardSnapshot {
  schema_version: string;
  env?: ContourEnv;
  live_execution_mode?: string;
  live_bots?: LiveBotsModeSummary;
  collected_at: string;
  collect_duration_ms?: number;
  clob_midpoints_fetched?: number;
  clob_tokens_total?: number;
  errors: Array<{ bot_id: string; error: string }>;
  summary: SummaryMetrics;
  analytics: {
    pnl_series: PnlSeriesPoint[];
    daily_activity: DailyActivityPoint[];
    mtm_history?: MtmHistoryPoint[];
  };
  bots: BotData[];
  archived_bots?: ArchivedBotSummary[];
  open_positions: PositionItem[];
  recent_closed?: PositionItem[];
  events: UnifiedEvent[];
  system: SystemMetrics;
  ssh: SshMeta;
}

export interface RegistryOnboardingInfo {
  registry_path: string;
  ssh_host: string;
  collector_remote_path: string;
  refresh_interval_seconds: number;
  bots: Array<Record<string, any>>;
  supported_module_types: Array<{ type: string; description: string }>;
  template: Record<string, any>;
  steps: string[];
}

export interface AuthUser {
  id: number;
  first_name: string;
  last_name: string;
  email: string;
  plan_name: string;
  language: 'ru' | 'en' | 'fr' | 'vi' | string;
  timezone: string;
  two_factor_enabled: boolean;
  is_demo: boolean;
  role?: 'owner' | 'viewer' | string;
  created_at: string;
  updated_at: string;
}

export interface AuthSessionItem {
  id: number;
  device_label: string;
  ip_address: string;
  created_at: string;
  last_seen_at: string;
  is_current: boolean;
}

export interface WalletAllowanceV2Item {
  key: string;
  label: string;
  address: string;
  pusd_allowance_usd: number;
  pusd_ok: boolean;
  ctf_approved: boolean;
  ready: boolean;
}

export interface WalletOnchainInfo {
  ok: boolean;
  rpc_url: string | null;
  chain_id: number;
  checked_at: string;
  cached: boolean;
  stale?: boolean;
  stale_age_seconds?: number;
  deposit_wallet_address?: string | null;
  deposit_wallet_deployed?: boolean;
  deposit_wallet_owner_match?: boolean;
  trading_address?: string;
  pol_balance: number;
  pusd_balance?: number;
  eoa_pusd_balance?: number;
  eoa_usdc_e_balance?: number;
  usdc_e_balance: number;
  total_collateral_usd?: number;
  usdc_native_balance: number;
  native_usdc_warning: boolean;
  gas_ok: boolean;
  pusd_recommended_ok?: boolean;
  usdc_e_recommended_ok: boolean;
  allowance_ctf_usd: number;
  allowance_negrisk_usd: number;
  allowance_ctf_ok: boolean;
  allowance_negrisk_ok: boolean;
  approved_count?: number;
  total_required?: number;
  allowances_ready?: boolean;
  allowances_ok: boolean;
  allowances_v2?: WalletAllowanceV2Item[];
  error: string | null;
}

export interface WalletProxyInfo {
  configured: boolean;
  proxy_masked: string;
  geoblock_status: 'ALLOWED' | 'BLOCKED' | 'ERROR' | null;
  ip: string;
  country: string;
  region: string;
  checked_at: string | null;
}

export interface WalletLimitsInfo {
  max_trade_pct: number;
  daily_stop_loss_pct: number;
  max_utilization_pct: number;
  allowed_strategies: string[];
}

export interface WalletReadinessInfo {
  completed_count: number;
  total_count: number;
  progress_pct: number;
  can_enable_live: boolean;
  missing_for_live: string[];
  steps: {
    wallet_connected: boolean;
    balances_ready: boolean;
    allowances_ready: boolean;
    proxy_ready: boolean;
    limits_ready: boolean;
  };
}

export interface WalletStatusData {
  wallet_address: string | null;
  connection_mode: 'metamask' | 'watch_only' | 'bot_subwallet';
  trading_mode: 'paper' | 'micro_live' | 'live';
  onchain: WalletOnchainInfo | null;
  live_bots?: LiveBotsModeSummary;
  proxy: WalletProxyInfo;
  limits: WalletLimitsInfo;
  credentials: {
    configured: boolean;
    api_key_preview: string;
  };
  readiness: WalletReadinessInfo;
  contracts: {
    chain_id: number;
    chain_id_hex: string;
    pusd?: string;
    usdc_e: string;
    usdc_native: string;
    ctf?: string;
    position_manager?: string;
    deposit_wallet_factory?: string;
    ctf_exchange: string;
    neg_risk_exchange: string;
    ctf_exchange_v2?: string;
    neg_risk_exchange_v2?: string;
    exchange_v3?: string;
    collateral_adapter?: string;
    neg_risk_adapter?: string;
    min_recommended_pusd?: number;
    min_recommended_usdc_e: number;
    min_recommended_pol: number;
  };
  updated_at: string;
}

export interface BotSettingField {
  key: string;
  value_type: 'float' | 'int';
  min: number;
  max: number;
  step: number;
  unit: 'USD' | '%' | 'days' | 'hours' | 'count' | 'sec';
  risk_direction: 'higher_is_riskier' | 'lower_is_riskier' | 'neutral';
  value: number | null;
}

export interface BotSettingsAuditEntry {
  id: number;
  user_label: string;
  bot_id: string;
  changes: Record<string, { old: number | null; new: number }>;
  backup_path: string;
  restarted: boolean;
  created_at: string;
}

export interface BotSettingsPayload {
  ok: boolean;
  bot_id: string;
  module_type: string;
  container_name: string;
  config_path: string;
  initial_balance_usd: number;
  cached?: boolean;
  fields: BotSettingField[];
  values: Record<string, number | null>;
  changed?: Record<string, { old: number | null; new: number }>;
  backup_path?: string;
  restarted?: boolean;
  restart_message?: string;
  audit_log: BotSettingsAuditEntry[];
  fetched_at?: string;
  updated_at?: string;
}

export type ActiveRoute =
  | { view: 'overview' }
  | { view: 'bot'; botId: string; tab?: 'overview' | 'whales' | 'settings' }
  | { view: 'events' }
  | { view: 'wallet' }
  | { view: 'pricing' }
  | { view: 'account'; tab?: 'profile' | 'security' }
  | { view: 'system' };
