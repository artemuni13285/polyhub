import type { TranslationDict } from '../i18n/types';

export function humanActionLabel(action: string | null | undefined, t: TranslationDict): string {
  const a = (action || '').trim().toUpperCase();
  const m = t.actions;
  switch (a) {
    case 'BUY':
      return m.buy;
    case 'RESOLVE':
      return m.resolve;
    case 'TAKE_PROFIT':
      return m.takeProfit;
    case 'ARB_EARLY_EXIT':
      return m.arbEarlyExit;
    case 'BOND_EARLY_EXIT':
      return m.bondEarlyExit;
    case 'BOND_DISPUTE_STOP':
      return m.bondDisputeStop;
    case 'TRACKER_TP':
      return m.trackerTp;
    case 'REWARD_PAYOUT':
      return m.makerRewardPayout;
    case 'REWARD_BURNED_BELOW_MIN':
      return m.makerRewardBurned;
    case 'MERGE':
      return m.makerMerge;
    case 'ADVERSE_UNLOAD':
      return m.makerAdverseUnload;
    case 'CIRCUIT_BREAKER':
      return m.makerCircuitBreaker;
    case 'SELL':
      return m.sell;
    case 'SKIP_SPREAD':
      return m.skipSpread;
    case 'SKIP_SUSPECT_EDGE':
      return m.skipSuspectEdge;
    case 'SKIP_LIQUIDITY':
      return m.skipLiquidity;
    case 'SKIP_FILTER':
      return m.skipFilter;
    case 'SKIP_HORIZON':
      return m.skipHorizon;
    case 'SKIP_SKEPTIC':
      return m.skipSkeptic;
    case 'SKIP_EDGE':
      return m.skipEdge;
    case 'SKIP_LLM':
    case 'SKIP_LLM_FILTER':
      return m.skipLlm;
    case 'SKIP_SLIPPAGE':
      return m.skipSlippage;
    case 'SKIP_OPPOSITE_SIDE':
      return m.skipOppositeSide;
    case 'SKIP_WHALE_CAP':
      return m.skipWhaleCap;
    case 'SKIP_MARKET_CAP':
      return m.skipMarketCap;
    case 'SKIP_DEDUP_COOLDOWN':
      return m.skipDedupCooldown;
    case 'SKIP_SHORT_TERM':
      return m.skipShortTerm;
    case 'SKIP_ASSET_CAP':
      return m.skipAssetCap;
    case 'SKIP_IV_UNAVAILABLE':
      return m.skipIvUnavailable;
    case 'SKIP_PARSE':
      return m.skipParse;
    case 'SKIP_ALREADY_TOUCHED':
      return m.skipAlreadyTouched;
    case 'SKIP_FEED_DIVERGENCE':
      return m.skipFeedDivergence;
    case 'SKIP_EXPOSURE':
    case 'SKIP_EXPOSURE_CAP':
      return m.skipExposure;
    case 'SKIP_LIVE_MATCH':
      return m.skipLiveMatch;
    case 'SKIP_MATCH_AMBIGUOUS':
      return m.skipMatchAmbiguous;
    case 'SKIP_HIGH_VIG':
      return m.skipHighVig;
    case 'SKIP_CROSS_BOT_OPPOSITE':
      return m.skipCrossBotOpposite;
    case 'SKIP_WINDOW_CLOSED':
      return m.skipWindowClosed;
    case 'SKIP_VERTEX_REJECTED':
      return m.skipVertexRejected;
    case 'SKIP_DISPUTE_RISK':
      return m.skipDisputeRisk;
    case 'SKIP_NOT_CONFIRMED':
      return m.skipNotConfirmed;
    case 'SKIP_NET_ROI':
      return m.skipNetRoi;
    case 'SKIP_STALE_TRACKER':
      return m.skipStaleTracker;
    case 'SKIP_WINDOW_EDGE':
      return m.skipWindowEdge;
    case 'SKIP_EVENT_CAP':
      return m.skipEventCap;
    default:
      if (a.startsWith('SKIP_')) return m.skipGeneric;
      return action || '—';
  }
}

export function humanSkipDescription(action: string | null | undefined, t: TranslationDict): string {
  const a = (action || '').trim().toUpperCase();
  const d = t.skipReasons;
  switch (a) {
    case 'SKIP_SPREAD':
      return d.spread;
    case 'SKIP_SUSPECT_EDGE':
      return d.suspectEdge;
    case 'SKIP_LIQUIDITY':
      return d.liquidity;
    case 'SKIP_FILTER':
      return d.filter;
    case 'SKIP_HORIZON':
      return d.horizon;
    case 'SKIP_SKEPTIC':
      return d.skeptic;
    case 'SKIP_EDGE':
      return d.edge;
    case 'SKIP_LLM':
    case 'SKIP_LLM_FILTER':
      return d.llm;
    case 'SKIP_SLIPPAGE':
      return d.slippage;
    case 'SKIP_OPPOSITE_SIDE':
      return d.oppositeSide;
    case 'SKIP_WHALE_CAP':
      return d.whaleCap;
    case 'SKIP_MARKET_CAP':
      return d.marketCap;
    case 'SKIP_DEDUP_COOLDOWN':
      return d.dedupCooldown;
    case 'SKIP_SHORT_TERM':
      return d.shortTerm;
    case 'SKIP_ASSET_CAP':
      return d.assetCap;
    case 'SKIP_IV_UNAVAILABLE':
      return d.ivUnavailable;
    case 'SKIP_PARSE':
      return d.parse;
    case 'SKIP_ALREADY_TOUCHED':
      return d.alreadyTouched;
    case 'SKIP_FEED_DIVERGENCE':
      return d.feedDivergence;
    case 'SKIP_EXPOSURE':
    case 'SKIP_EXPOSURE_CAP':
      return d.exposure;
    case 'SKIP_LIVE_MATCH':
      return d.liveMatch;
    case 'SKIP_MATCH_AMBIGUOUS':
      return d.matchAmbiguous;
    case 'SKIP_HIGH_VIG':
      return d.highVig;
    case 'SKIP_CROSS_BOT_OPPOSITE':
      return d.crossBotOpposite;
    case 'SKIP_WINDOW_CLOSED':
      return d.windowClosed;
    case 'SKIP_VERTEX_REJECTED':
      return d.vertexRejected;
    case 'SKIP_DISPUTE_RISK':
      return d.disputeRisk;
    case 'SKIP_NOT_CONFIRMED':
      return d.notConfirmed;
    case 'SKIP_NET_ROI':
      return d.netRoi;
    case 'SKIP_STALE_TRACKER':
      return d.staleTracker;
    case 'SKIP_WINDOW_EDGE':
      return d.windowEdge;
    case 'SKIP_EVENT_CAP':
      return d.eventCap;
    default:
      return d.generic;
  }
}

const RAW_TECH_RE =
  /(?:bias=|sig_eff=|spr=|depth3c=|levels=|whale_usd=|resolved_binary|gamma_closed|stage1_rejected|horizon_rejected|skeptic_hard_block|skeptic_rejected|manual_horizon_cleanup|slippage_exceeded|insufficient_liquidity|post_delay_|spread=|days_to_resolution=|opposite_position_open|cross_bot_opposite|whale_open_cap|spot=|fwd=|iv=|depth=|hours_to_expiry=|days_to_expiry=|feed_divergence=|barrier_up=|barrier_down=|exposure=|short_term_or_up_down|non_spot_price_topic|unrecognized_question|iv_out_of_bounds|target_T=|best_ask=|edge=|empty_asks|missing_or_invalid_end_date|percentage_market|multi_asset_|overround=|pre_match_window|ambiguous_sharp_match|suspect_edge=|book=|odds=|fair=|recheck_3s|set_cost=|top_cost=|thin_book|group=arb_|ARB_EARLY_EXIT|BOND_BUY|BOND_EARLY_EXIT|BOND_DISPUTE_STOP|BOND_RESOLVE|TRACKER_BUY|TRACKER_TP|last_sync_age_min=|elapsed_h=|event_open=|proj=|n_now=|gamma_uma_status=|wide_spread=|opposite_best_bid=|risk=|conf=)/i;

export interface HumanizedNote {
  summary: string;
  techDetails: string | null;
}

/**
 * Converts raw bot debug notes (e.g. `bias=+1.46;sig_eff=1.08;spr=0.030...` or `resolved_binary (WIN)`)
 * into a clean human-readable summary while tucking raw diagnostics behind an optional Tech Details toggle.
 */
export function humanizeEventNote(
  action: string | null | undefined,
  note: string | null | undefined,
  pnlUsd: number | null | undefined,
  t: TranslationDict
): HumanizedNote {
  const a = (action || '').trim().toUpperCase();
  const raw = (note || '').trim();
  const isRawTech = Boolean(raw && RAW_TECH_RE.test(raw));

  if (a === 'RESOLVE') {
    const isWin =
      (pnlUsd !== null && pnlUsd !== undefined && pnlUsd > 0.004) ||
      /\bWIN\b/i.test(raw) ||
      /settlement=1\.00/i.test(raw);
    const isLoss =
      (pnlUsd !== null && pnlUsd !== undefined && pnlUsd < -0.004) ||
      /\bLOSS\b/i.test(raw) ||
      /settlement=0\.00/i.test(raw);
    const summary = isWin
      ? t.actions.noteResolveWin
      : isLoss
        ? t.actions.noteResolveLoss
        : t.actions.noteResolveNeutral;
    return { summary, techDetails: raw || null };
  }

  if (a === 'TAKE_PROFIT' || a === 'ARB_EARLY_EXIT' || a === 'BOND_EARLY_EXIT' || a === 'TRACKER_TP' || a === 'REWARD_PAYOUT' || a === 'MERGE') {
    return { summary: t.actions.noteTakeProfit, techDetails: raw || null };
  }
  if (a === 'BOND_DISPUTE_STOP') {
    return { summary: t.actions.noteDisputeStop, techDetails: raw || null };
  }

  if (a === 'SELL') {
    if (/manual_horizon_cleanup/i.test(raw)) {
      return { summary: t.actions.noteManualCleanup, techDetails: raw };
    }
    if (!raw || isRawTech) {
      return { summary: t.actions.noteMarketSell, techDetails: raw || null };
    }
    return { summary: raw, techDetails: null };
  }

  if (a === 'BUY') {
    if (!raw) return { summary: '', techDetails: null };
    if (isRawTech) {
      return { summary: '', techDetails: raw };
    }
    return { summary: raw, techDetails: null };
  }

  if (a.startsWith('SKIP_')) {
    if (!raw || isRawTech) {
      return {
        summary: humanSkipDescription(a, t),
        techDetails: raw || null,
      };
    }
    // Natural-language skeptic explanation (e.g. Vertex AI Russian summary)
    return { summary: raw, techDetails: null };
  }

  if (isRawTech) {
    return { summary: '', techDetails: raw };
  }
  return { summary: raw, techDetails: null };
}
