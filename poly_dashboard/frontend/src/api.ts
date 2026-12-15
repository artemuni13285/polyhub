import type {
  AuthSessionItem,
  AuthUser,
  BotSettingsPayload,
  DashboardSnapshot,
  RegistryOnboardingInfo,
  WalletStatusData,
} from './types';

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    credentials: 'include',
    ...init,
    headers: {
      'Content-Type': 'application/json',
      'X-Requested-With': 'PolyHubUI',
      ...(init?.headers || {}),
    },
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      // ignore json parse error
    }
    throw new Error(detail);
  }
  return (await res.json()) as T;
}

export function fetchSnapshot(env: 'paper' | 'live' = 'paper'): Promise<DashboardSnapshot> {
  return requestJson<DashboardSnapshot>(`/api/snapshot?env=${encodeURIComponent(env)}`);
}

export function triggerRefresh(env: 'paper' | 'live' = 'paper'): Promise<DashboardSnapshot> {
  return requestJson<DashboardSnapshot>(`/api/refresh?env=${encodeURIComponent(env)}`, {
    method: 'POST',
  });
}

export function toggleBotState(
  botId: string,
  action: 'pause' | 'resume'
): Promise<{ toggle: Record<string, any>; snapshot: DashboardSnapshot }> {
  return requestJson(`/api/bots/${encodeURIComponent(botId)}/${action}`, {
    method: 'POST',
  });
}

export function fetchRegistry(): Promise<RegistryOnboardingInfo> {
  return requestJson<RegistryOnboardingInfo>('/api/registry');
}

/* Auth & Account APIs */

export function fetchAuthConfig(): Promise<{
  ok: boolean;
  demo_enabled: boolean;
  registration_enabled: boolean;
  prod_mode: boolean;
}> {
  return requestJson('/api/auth/config');
}

export function fetchMe(): Promise<{ ok: boolean; user: AuthUser }> {
  return requestJson('/api/auth/me');
}

export function loginUser(payload: {
  email: string;
  password: string;
}): Promise<{ ok: boolean; user: AuthUser }> {
  return requestJson('/api/auth/login', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function registerUser(payload: {
  first_name: string;
  last_name: string;
  email: string;
  password: string;
  confirm_password: string;
  language: string;
  timezone: string;
}): Promise<{ ok: boolean; user: AuthUser }> {
  return requestJson('/api/auth/register', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function quickDemoLogin(): Promise<{ ok: boolean; user: AuthUser }> {
  return requestJson('/api/auth/demo', { method: 'POST' });
}

export function logoutUser(): Promise<{ ok: boolean }> {
  return requestJson('/api/auth/logout', { method: 'POST' });
}

export function updateUserProfile(payload: {
  first_name?: string;
  last_name?: string;
  email?: string;
  language?: string;
  timezone?: string;
  two_factor_enabled?: boolean;
}): Promise<{ ok: boolean; user: AuthUser }> {
  return requestJson('/api/auth/profile', {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export function changeUserPassword(payload: {
  current_password: string;
  new_password: string;
  confirm_password: string;
}): Promise<{ ok: boolean }> {
  return requestJson('/api/auth/password', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function fetchUserSessions(): Promise<{ ok: boolean; sessions: AuthSessionItem[] }> {
  return requestJson('/api/auth/sessions');
}

export function revokeOtherSessions(): Promise<{
  ok: boolean;
  revoked_count: number;
  sessions: AuthSessionItem[];
}> {
  return requestJson('/api/auth/sessions/revoke-others', { method: 'POST' });
}

/* Wallet & Live-Mode Readiness APIs */

export function fetchWalletStatus(
  refresh = false
): Promise<{ ok: boolean; wallet: WalletStatusData }> {
  return requestJson(`/api/wallet/status${refresh ? '?refresh=true' : ''}`);
}

export function connectWalletApi(payload: {
  wallet_address: string;
  connection_mode: 'metamask' | 'watch_only' | 'bot_subwallet';
}): Promise<{ ok: boolean; wallet: WalletStatusData }> {
  return requestJson('/api/wallet/connect', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function disconnectWalletApi(): Promise<{ ok: boolean; wallet: WalletStatusData }> {
  return requestJson('/api/wallet/disconnect', { method: 'POST' });
}

export function checkWalletProxyApi(payload: {
  proxy_url?: string;
  save_proxy?: boolean;
  clear_proxy?: boolean;
}): Promise<{
  ok: boolean;
  check: {
    ok: boolean;
    status: string;
    blocked: boolean;
    ip: string;
    country: string;
    region: string;
    proxy_masked: string;
    checked_at: string;
    error: string | null;
  };
  wallet: WalletStatusData;
}> {
  return requestJson('/api/wallet/check-proxy', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function updateWalletLimitsApi(payload: {
  max_trade_pct?: number;
  daily_stop_loss_pct?: number;
  max_utilization_pct?: number;
  allowed_strategies?: string[];
  trading_mode?: 'paper' | 'micro_live' | 'live';
  confirm_live?: boolean;
}): Promise<{ ok: boolean; wallet: WalletStatusData }> {
  return requestJson('/api/wallet/limits', {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export function saveWalletCredentialsApi(payload: {
  api_key: string;
  api_secret: string;
  api_passphrase: string;
}): Promise<{ ok: boolean; wallet: WalletStatusData }> {
  return requestJson('/api/wallet/credentials', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function deleteWalletCredentialsApi(): Promise<{ ok: boolean; wallet: WalletStatusData }> {
  return requestJson('/api/wallet/credentials', { method: 'DELETE' });
}

/* Bot Settings & Risk Limits APIs */

export function fetchBotSettings(
  botId: string,
  refresh = false
): Promise<BotSettingsPayload> {
  return requestJson(
    `/api/bots/${encodeURIComponent(botId)}/settings${refresh ? '?refresh=true' : ''}`
  );
}

export function updateBotSettings(
  botId: string,
  payload: {
    values: Record<string, number>;
    restart_container: boolean;
  }
): Promise<BotSettingsPayload> {
  return requestJson(`/api/bots/${encodeURIComponent(botId)}/settings`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function toggleCopyWhale(
  botId: string,
  address: string,
  isActive: boolean
): Promise<{
  ok: boolean;
  whale: {
    address: string;
    label: string;
    is_active: boolean;
    prev_is_active: boolean;
    db_updated: boolean;
  };
  snapshot: DashboardSnapshot;
}> {
  return requestJson(
    `/api/bots/${encodeURIComponent(botId)}/whales/${encodeURIComponent(address)}/toggle`,
    {
      method: 'POST',
      body: JSON.stringify({ is_active: isActive }),
    }
  );
}

/* AI Portfolio Assistant APIs (Read-Only Vertex AI) */

export interface AssistantMessage {
  id: number;
  role: 'user' | 'assistant';
  content: string;
  model?: string;
  latency_ms?: number;
  created_at: string;
}

export interface AssistantStatus {
  configured: boolean;
  status: string;
  model: string;
  location: string;
  detail: string;
  credentials_hint?: string;
}

export function fetchAssistantHistory(env: 'paper' | 'live' = 'paper'): Promise<{
  ok: boolean;
  env?: 'paper' | 'live';
  status: AssistantStatus;
  messages: AssistantMessage[];
}> {
  return requestJson(`/api/assistant/history?env=${encodeURIComponent(env)}`);
}

export function sendAssistantMessage(
  message: string,
  env: 'paper' | 'live' = 'paper'
): Promise<{
  ok: boolean;
  env?: 'paper' | 'live';
  status: AssistantStatus;
  reply: AssistantMessage;
  error?: string | null;
  messages: AssistantMessage[];
}> {
  return requestJson(`/api/assistant/chat?env=${encodeURIComponent(env)}`, {
    method: 'POST',
    body: JSON.stringify({ message, env }),
  });
}

export function clearAssistantHistory(env: 'paper' | 'live' = 'paper'): Promise<{
  ok: boolean;
  env?: 'paper' | 'live';
  deleted: number;
  status: AssistantStatus;
  messages: AssistantMessage[];
}> {
  return requestJson(`/api/assistant/history?env=${encodeURIComponent(env)}`, {
    method: 'DELETE',
  });
}
