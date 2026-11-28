// Browser requests go through Next.js rewrite proxy: /api/proxy/* -> backend
const API_BASE = typeof window !== 'undefined'
  ? '/api/proxy'  // Browser: use Next.js rewrite proxy
  : (process.env.BACKEND_URL || 'http://localhost:8000');  // Server-side

const TOKEN_STORAGE_KEY = 'admin_token';
let _redirectingToLogin = false;

function getAdminToken(): string {
  if (typeof window === 'undefined') return '';
  return sessionStorage.getItem(TOKEN_STORAGE_KEY) || '';
}

export function clearAdminToken(): void {
  if (typeof window !== 'undefined') sessionStorage.removeItem(TOKEN_STORAGE_KEY);
}

async function handleUnauthorized() {
  if (typeof window === 'undefined' || _redirectingToLogin) return;
  if (window.location.pathname === '/login') return;
  _redirectingToLogin = true;
  try {
    await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
  } catch {
    // still clear client state and send user to login
  }
  clearAdminToken();
  window.location.replace('/login');
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export async function adminFetch<T>(path: string, options?: RequestInit): Promise<T> {
  const token = getAdminToken();
  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
      ...options?.headers,
    },
  });
  if (!res.ok) {
    if (res.status === 401 && typeof window !== 'undefined') {
      await handleUnauthorized();
    }
    const text = await res.text();
    throw new ApiError(text || res.statusText, res.status);
  }
  if (res.status === 204) {
    return undefined as T;
  }
  return res.json();
}

export async function adminFetchText(path: string, options?: RequestInit): Promise<string> {
  const token = getAdminToken();
  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
      ...options?.headers,
    },
  });
  if (!res.ok) {
    if (res.status === 401 && typeof window !== 'undefined') {
      await handleUnauthorized();
    }
    throw new ApiError(await res.text(), res.status);
  }
  return res.text();
}

export async function streamFetch(
  path: string,
  body: unknown,
  onProgress: (data: Record<string, unknown>) => void
) {
  const token = getAdminToken();
  const res = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: {
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    if (res.status === 401 && typeof window !== 'undefined') {
      await handleUnauthorized();
    }
    throw new ApiError(await res.text(), res.status);
  }

  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() || '';
    for (const line of lines) {
      if (line.trim()) {
        try { onProgress(JSON.parse(line)); } catch { }
      }
    }
  }
}

// ==================== Dashboard ====================
export const dashboardApi = {
  getStats: () => adminFetch<DashboardStats>('/admin/dashboard/stats'),
  getRequestsChart: async (period = '7d') => {
    const res = await adminFetch<{ labels: string[], data: number[] }>(`/admin/dashboard/charts/requests?period=${period}`);
    return res.labels.map((label, i) => ({ date: label, count: res.data[i] }));
  },
  getTokensChart: async (period = '7d') => {
    const res = await adminFetch<{ labels: string[], data: number[] }>(`/admin/dashboard/charts/tokens?period=${period}`);
    return res.labels.map((label, i) => ({ date: label, count: res.data[i] }));
  },
  getModelsChart: async (period = '7d') => {
    const res = await adminFetch<{ labels: string[], data: number[] }>(`/admin/dashboard/charts/models?period=${period}`);
    return res.labels.map((label, i) => ({ model: label, count: res.data[i] }));
  },
  getRequestLog: (params?: {
    limit?: number; offset?: number; username?: string;
    model_name?: string; status_code?: number; status_category?: string;
    request_type?: string; source?: string; url_path?: string;
    start_date?: string; end_date?: string;
  }) => {
    const query = new URLSearchParams();
    if (params?.limit) query.set('limit', String(params.limit));
    if (params?.offset) query.set('offset', String(params.offset));
    if (params?.username) query.set('username', params.username);
    if (params?.model_name) query.set('model_name', params.model_name);
    if (params?.status_code !== undefined) query.set('status_code', String(params.status_code));
    if (params?.status_category) query.set('status_category', params.status_category);
    if (params?.request_type) query.set('request_type', params.request_type);
    if (params?.source) query.set('source', params.source);
    if (params?.url_path) query.set('url_path', params.url_path);
    if (params?.start_date) query.set('start_date', params.start_date);
    if (params?.end_date) query.set('end_date', params.end_date);
    return adminFetch<RequestLogResponse>(`/admin/dashboard/requests-log?${query.toString()}`);
  },
  getUserStats: (params?: { start_date?: string; end_date?: string }) => {
    const query = new URLSearchParams();
    if (params?.start_date) query.set('start_date', params.start_date);
    if (params?.end_date) query.set('end_date', params.end_date);
    return adminFetch<UserStatsResponse>(`/admin/dashboard/user-stats?${query.toString()}`);
  },
};

// ==================== Users ====================
export const usersApi = {
  list: () => adminFetch<User[]>('/admin/users'),
  get: (username: string) => adminFetch<User>(`/admin/users/${username}`),
  create: (username: string) =>
    adminFetch<User>('/admin/users', { method: 'POST', body: JSON.stringify({ username }) }),
  update: (username: string, data: { is_active: boolean }) =>
    adminFetch<User>(`/admin/users/${username}?is_active=${data.is_active}`, { method: 'PATCH' }),
  delete: (username: string) =>
    adminFetch<void>(`/admin/users/${username}`, { method: 'DELETE' }),
  regenerateToken: (username: string) =>
    adminFetch<User>(`/admin/users/${username}/token`, { method: 'PUT' }),
  // Models
  getModels: (username: string) =>
    adminFetch<UserModels>(`/admin/users/${username}/models`),
  setModels: (username: string, models: string[]) =>
    adminFetch<UserModels>(`/admin/users/${username}/models`, {
      method: 'POST', body: JSON.stringify({ models }),
    }),
  setAllModels: (username: string) =>
    adminFetch<UserModels>(`/admin/users/${username}/models/all`, { method: 'POST' }),
  removeModel: (username: string, model: string) =>
    adminFetch<void>(`/admin/users/${username}/models/${encodeURIComponent(model)}`, { method: 'DELETE' }),
  // Limits
  getLimits: (username: string) =>
    adminFetch<UserLimits>(`/admin/users/${username}/limits`),
  setLimits: (username: string, limits: { request_limit?: number; token_limit?: number }) =>
    adminFetch<UserLimits>(`/admin/users/${username}/limits`, {
      method: 'POST', body: JSON.stringify(limits),
    }),
  removeLimits: (username: string) =>
    adminFetch<void>(`/admin/users/${username}/limits`, { method: 'DELETE' }),
  // Activity
  getActivity: (username: string, limit = 50, offset = 0) =>
    adminFetch<ActivityLog[]>(`/admin/users/${username}/activity?limit=${limit}&offset=${offset}`),
  getTokenUsage: (username: string, period = '7d') =>
    adminFetch<TokenUsage[]>(`/admin/users/${username}/token-usage?period=${period}`),
  getModelUsage: (username: string, period = '7d') =>
    adminFetch<ModelUsage[]>(`/admin/users/${username}/model-usage?period=${period}`),
  getUserModelUsage: (username: string, params?: { start_date?: string; end_date?: string }) => {
    const query = new URLSearchParams();
    if (params?.start_date) query.set('start_date', params.start_date);
    if (params?.end_date) query.set('end_date', params.end_date);
    return adminFetch<ModelUsageResponse>(
      `/admin/users/${encodeURIComponent(username)}/model-usage?${query.toString()}`
    );
  },
  // Node Access
  getNodes: (username: string) =>
    adminFetch<UserNodes>(`/admin/users/${username}/nodes`),
  grantNode: (username: string, node_id: number) =>
    adminFetch<UserNodes>(`/admin/users/${username}/nodes`, {
      method: 'POST', body: JSON.stringify({ node_id }),
    }),
  revokeNode: (username: string, node_id: number) =>
    adminFetch<void>(`/admin/users/${username}/nodes/${node_id}`, { method: 'DELETE' }),
  grantAllNodes: (username: string) =>
    adminFetch<UserNodes>(`/admin/users/${username}/nodes/all`, { method: 'POST' }),
  // Node-Model Access
  getNodeModels: (username: string) =>
    adminFetch<UserNodeModels>(`/admin/users/${username}/node-models`),
  grantNodeModel: (username: string, node_id: number, model_name: string) =>
    adminFetch<UserNodeModels>(`/admin/users/${username}/node-models`, {
      method: 'POST', body: JSON.stringify({ node_id, model_name }),
    }),
  revokeNodeModel: (username: string, node_id: number, model_name: string) =>
    adminFetch<void>(`/admin/users/${username}/node-models`, {
      method: 'DELETE', body: JSON.stringify({ node_id, model_name }),
    }),
  grantAllNodeModels: (username: string) =>
    adminFetch<UserNodeModels>(`/admin/users/${username}/node-models/all`, { method: 'POST' }),
  revokeAllNodeModels: (username: string) =>
    adminFetch<void>(`/admin/users/${username}/node-models/all`, { method: 'DELETE' }),
};

// ==================== Model Mappings ====================
export const modelMappingsApi = {
  list: () => adminFetch<ModelMapping[]>('/admin/model-mappings'),
  create: (data: CreateModelMapping) =>
    adminFetch<ModelMapping>('/admin/model-mappings', {
      method: 'POST', body: JSON.stringify(data),
    }),
  update: (displayName: string, data: CreateModelMapping) =>
    adminFetch<ModelMapping>(`/admin/model-mappings/${encodeURIComponent(displayName)}`, {
      method: 'PUT', body: JSON.stringify(data),
    }),
  /** A display name can have several mappings; `realName` says which one to delete. */
  delete: ({ displayName, realName }: { displayName: string; realName: string }) =>
    adminFetch<void>(
      `/admin/model-mappings/${encodeURIComponent(displayName)}?real_name=${encodeURIComponent(realName)}`,
      { method: 'DELETE' },
    ),
  invalidateCache: () =>
    adminFetch<void>('/admin/model-mappings/invalidate-cache', { method: 'POST' }),
};

// ==================== Ollama Models ====================
export interface ModelCatalogItem {
  name: string;
  kind: 'mapped' | 'unmapped' | 'group';
}
export interface ModelCatalogResponse {
  models: ModelCatalogItem[];
}

export const ollamaModelsApi = {
  list: () => adminFetch<OllamaModel[]>('/admin/models/ollama'),
  catalog: () => adminFetch<ModelCatalogResponse>('/admin/models/catalog'),
  show: (name: string) =>
    adminFetch<Record<string, unknown>>(`/admin/models/show?name=${encodeURIComponent(name)}`, { method: 'POST' }),
  pull: (name: string, onProgress: (data: Record<string, unknown>) => void) =>
    streamFetch('/admin/models/pull', { name, stream: true }, onProgress),
  delete: (name: string) =>
    adminFetch<void>(`/admin/models/ollama/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  syncCapabilities: () =>
    adminFetch<SyncResult>('/admin/models/sync-capabilities', { method: 'POST' }),
  updateCapabilities: (displayName: string, capabilities: string[]) =>
    adminFetch<ModelMapping>(`/admin/models/${encodeURIComponent(displayName)}/capabilities`, {
      method: 'PATCH', body: JSON.stringify({ capabilities }),
    }),
  setAvailable: (name: string, isAvailable: boolean) =>
    adminFetch<{ success: boolean; model_name: string; is_available: boolean; updated_nodes: number }>(
      `/admin/models/${encodeURIComponent(name)}/available`,
      { method: 'PATCH', body: JSON.stringify({ is_available: isAvailable }) }
    ),
};

// ==================== System Prompts ====================
export type SystemPromptScope = 'user' | 'model' | 'mapping' | 'node' | 'group';

export interface SystemPrompt {
  id: number;
  scope_type: SystemPromptScope;
  scope_value: string;
  prompt: string;
  priority: number;
  is_active: boolean;
  description?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface SystemPromptCreate {
  scope_type: SystemPromptScope;
  scope_value: string;
  prompt: string;
  priority?: number;
  is_active?: boolean;
  description?: string | null;
}

export const systemPromptsApi = {
  list: () => adminFetch<SystemPrompt[]>('/admin/system-prompts'),
  reorder: (ids: number[]) =>
    adminFetch<SystemPrompt[]>('/admin/system-prompts/reorder', {
      method: 'PUT', body: JSON.stringify({ ids }),
    }),
  create: (body: SystemPromptCreate) =>
    adminFetch<SystemPrompt>('/admin/system-prompts', { method: 'POST', body: JSON.stringify(body) }),
  update: (id: number, body: Partial<SystemPromptCreate>) =>
    adminFetch<SystemPrompt>(`/admin/system-prompts/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  delete: (id: number) =>
    adminFetch<void>(`/admin/system-prompts/${id}`, { method: 'DELETE' }),
};

// ==================== vLLM Models ====================
export const vllmModelsApi = {
  list: () => adminFetch<VllmModel[]>('/admin/models/vllm'),
  syncMeta: () => adminFetch<SyncVllmMetaResult>('/admin/models/sync-vllm-meta', { method: 'POST' }),
};

// ==================== Antigravity Models ====================
export const antigravityModelsApi = {
  list: () => adminFetch<VllmModel[]>('/admin/models/antigravity'),
};

// ==================== Bedrock Models ====================
export const bedrockModelsApi = {
  list: () => adminFetch<VllmModel[]>('/admin/models/bedrock'),
};

// ==================== Cursor Models ====================
export const cursorModelsApi = {
  list: () => adminFetch<VllmModel[]>('/admin/models/cursor'),
};

// ==================== Model Config ====================
export const modelConfigApi = {
  list: () => adminFetch<ModelConfig[]>('/admin/model-config'),
  create: (data: CreateModelConfig) =>
    adminFetch<ModelConfig>('/admin/model-config', { method: 'POST', body: JSON.stringify(data) }),
  update: (id: number, data: Partial<CreateModelConfig>) =>
    adminFetch<ModelConfig>(`/admin/model-config/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  delete: (id: number) =>
    adminFetch<void>(`/admin/model-config/${id}`, { method: 'DELETE' }),
};

// ==================== Tool Sets ====================
export const toolSetsApi = {
  list: () => adminFetch<ToolSet[]>('/admin/tool-sets'),
  create: (data: CreateToolSet) =>
    adminFetch<ToolSet>('/admin/tool-sets', { method: 'POST', body: JSON.stringify(data) }),
  update: (id: number, data: Partial<CreateToolSet>) =>
    adminFetch<ToolSet>(`/admin/tool-sets/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  delete: (id: number) =>
    adminFetch<void>(`/admin/tool-sets/${id}`, { method: 'DELETE' }),
};

// ==================== System Config ====================
export const systemConfigApi = {
  get: () => adminFetch<Record<string, Record<string, string>>>('/admin/config'),
  getRaw: () => adminFetch<SystemConfigRaw[]>('/admin/config/raw'),
  update: (data: Record<string, Record<string, string>>) =>
    adminFetch<void>('/admin/config', { method: 'PUT', body: JSON.stringify(data) }),
};

// ==================== Grafana Config ====================
export interface GrafanaConfigResponse {
  model: string;
  available_models: string[];
  model_details: Array<{
    name: string;
    display_name: string | null;
    is_mapped: boolean;
    nodes: Array<{ name: string; node_type: string }>;
  }>;
}

export interface GrafanaConfigUpdate {
  model: string;
  api_base_url?: string;
}

export const grafanaConfigApi = {
  get: () => adminFetch<GrafanaConfigResponse>('/admin/grafana/config'),
  update: (data: GrafanaConfigUpdate) =>
    adminFetch<void>('/admin/grafana/config', { method: 'PUT', body: JSON.stringify(data) }),
};

// ==================== Tunnel ====================
export interface TunnelConfig {
  provider: string;
  api_token: string;
  public_url: string;
  account_id: string;
  zone_id: string;
  hostname: string;
}

export interface TunnelStatus {
  running: boolean;
  provider: string;
  public_url: string;
  pid: number | null;
  error: string;
  tunnel_id: string;
  tunnel_token: string;
}

export const tunnelApi = {
  getStatus: () => adminFetch<TunnelStatus>('/admin/tunnel/status'),
  start: () => adminFetch<TunnelStatus>('/admin/tunnel/start', { method: 'POST' }),
  stop: () => adminFetch<TunnelStatus>('/admin/tunnel/stop', { method: 'POST' }),
  getConfig: () => adminFetch<TunnelConfig>('/admin/tunnel/config'),
  updateConfig: (data: TunnelConfig) =>
    adminFetch<TunnelConfig>('/admin/tunnel/config', { method: 'PUT', body: JSON.stringify(data) }),
};

// ==================== Nodes (Load Balancing) ====================
export const nodesApi = {
  list: (activeOnly?: boolean) =>
    adminFetch<Node[]>(`/admin/nodes${activeOnly ? '?active_only=true' : ''}`),
  get: (id: number) => adminFetch<NodeDetail>(`/admin/nodes/${id}`),
  create: (data: CreateNode) =>
    adminFetch<OllamaNodeResponse>('/admin/nodes', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  update: (id: number, data: Partial<CreateNode>) =>
    adminFetch<OllamaNodeResponse>(`/admin/nodes/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  delete: (id: number) =>
    adminFetch<{ success: boolean; message: string }>(`/admin/nodes/${id}`, {
      method: 'DELETE',
    }),
  healthCheck: (id: number) =>
    adminFetch<HealthCheckResult>(`/admin/nodes/${id}/health-check`, {
      method: 'POST',
    }),
  syncModels: (id: number) =>
    adminFetch<NodeSyncResponse>(`/admin/nodes/${id}/sync-models`, {
      method: 'POST',
    }),
  syncAll: () =>
    adminFetch<NodeSyncResponse[]>('/admin/nodes/sync-all', {
      method: 'POST',
    }),
  toggleModelAvailable: (nodeId: number, modelName: string, isAvailable: boolean) =>
    adminFetch<{ success: boolean; node_id: number; model_name: string; is_available: boolean }>(
      `/admin/models/nodes/${nodeId}/${encodeURIComponent(modelName)}/available`,
      { method: 'PATCH', body: JSON.stringify({ is_available: isAvailable }) }
    ),
  getDistribution: () =>
    adminFetch<ModelDistribution[]>(`/admin/nodes/models/distribution`),
  getLoadStatus: () =>
    adminFetch<LoadBalancerStatus[]>('/admin/nodes/load-balancer/status'),
  pullModel: (nodeId: number, name: string, onProgress: (data: Record<string, unknown>) => void) =>
    streamFetch(`/admin/nodes/${nodeId}/pull-model`, { name, stream: true }, onProgress),
  pullModelAll: (name: string, onProgress: (data: Record<string, unknown>) => void) =>
    streamFetch('/admin/nodes/pull-model-all', { name, stream: true }, onProgress),
  getMetrics: (nodeId: number) =>
    adminFetch<NodeMetrics>(`/admin/nodes/${nodeId}/metrics`),
  updatePriorities: (priorities: { node_id: number; priority: number }[]) =>
    adminFetch<{ updated: number; nodes: OllamaNodeResponse[] }>('/admin/nodes/batch/priority', {
      method: 'PATCH',
      body: JSON.stringify({ priorities }),
    }),
  // Google OAuth for Antigravity nodes
  googleAuthUrl: (nodeId: number) =>
    adminFetch<{ auth_url: string; state: string; node_id: number; node_name: string }>(`/admin/nodes/${nodeId}/google-auth-url`),
  googleAuthCallback: (nodeId: number, code: string, state: string) =>
    adminFetch<{ success: boolean; node_id: number; email: string; project_id: string }>(`/admin/nodes/${nodeId}/google-auth-callback`, {
      method: 'POST',
      body: JSON.stringify({ code, state }),
    }),
  getQuota: (nodeId: number) =>
    adminFetch<AntigravityQuotaResponse>(`/admin/nodes/${nodeId}/quota`),
  googleRefreshToken: (nodeId: number) =>
    adminFetch<{ success: boolean; expires_in: number }>(`/admin/nodes/${nodeId}/google-refresh-token`, {
      method: 'POST',
    }),
};

// ==================== Model Groups ====================
export const modelGroupsApi = {
  list: () => adminFetch<ModelGroupListResponse>('/admin/model-groups'),
  get: (name: string) => adminFetch<ModelGroupDetail>(`/admin/model-groups/${encodeURIComponent(name)}`),
  create: (data: ModelGroupCreate) =>
    adminFetch<ModelGroupDetail>('/admin/model-groups', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  update: (name: string, data: Partial<ModelGroupCreate>) =>
    adminFetch<ModelGroupDetail>(`/admin/model-groups/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  delete: (name: string) =>
    adminFetch<void>(`/admin/model-groups/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),
  addMember: (name: string, data: ModelGroupMemberCreate) =>
    adminFetch<ModelGroupMember>(`/admin/model-groups/${encodeURIComponent(name)}/members`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateMember: (name: string, memberId: number, data: ModelGroupMemberCreate) =>
    adminFetch<ModelGroupMember>(`/admin/model-groups/${encodeURIComponent(name)}/members/${memberId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  removeMember: (name: string, memberId: number) =>
    adminFetch<void>(`/admin/model-groups/${encodeURIComponent(name)}/members/${memberId}`, {
      method: 'DELETE',
    }),
  reorderMembers: (name: string, members: { id: number; priority: number }[]) =>
    adminFetch<ModelGroupDetail>(`/admin/model-groups/${encodeURIComponent(name)}/members/reorder`, {
      method: 'PUT',
      body: JSON.stringify({ members }),
    }),
  reorderGroups: (groups: { name: string; priority: number }[]) =>
    adminFetch<ModelGroupListResponse>('/admin/model-groups/reorder', {
      method: 'PUT',
      body: JSON.stringify({ groups }),
    }),
};

// ==================== Audit Logs ====================
export const auditLogsApi = {
  list: async (params?: { limit?: number; offset?: number; action?: string }) => {
    const query = new URLSearchParams();
    if (params?.limit) query.set('limit', String(params.limit));
    if (params?.offset) query.set('offset', String(params.offset));
    if (params?.action) query.set('action', params.action);
    const res = await adminFetch<{ logs: Record<string, unknown>[] }>(`/admin/audit-logs?${query.toString()}`);
    return res.logs.map(log => ({
      id: log.id,
      admin_action: log.action,
      target_type: log.entity_type,
      target_id: log.entity_id,
      details: log.details,
      created_at: log.created_at,
    })) as AuditLog[];
  },
};

// ==================== Types ====================
export interface DashboardStats {
  users: {
    total: number;
    active_today: number;
    new_this_week: number;
  };
  requests: {
    today: number;
    today_success: number;
    today_errors: number;
    today_avg_duration: number;
    this_week: number;
    this_month: number;
    total: number;
    total_avg_duration: number;
  };
  tokens: {
    today: {
      total: number;
      prompt: number;
      completion: number;
    };
    this_week: {
      total: number;
      prompt: number;
      completion: number;
    };
    this_month: {
      total: number;
      prompt: number;
      completion: number;
    };
    all_time: {
      total: number;
      prompt: number;
      completion: number;
    };
  };
  models: {
    most_used: Record<string, unknown>[];
    total_models: number;
  };
  system: {
    redis: string;
    postgres: string;
    ollama: string;
    queue_pending: number;
  };
}

export interface ChartData {
  date: string;
  count: number;
}

export interface ModelChartData {
  model: string;
  count: number;
}

export interface User {
  username: string;
  token: string;
  created_at: string;
  is_active: boolean;
  has_all_models?: boolean;
  models?: string[];
}

export interface UserModels {
  username: string;
  has_all_models: boolean;
  models: string[];
}

export interface UserLimits {
  username: string;
  request_limit: number | null;
  token_limit: number | null;
  created_at: string;
}

export interface UserNode {
  node_id: number;
  node_name: string;
  node_type: string;
  base_url?: string;
  created_at: string;
}

export interface UserNodes {
  username: string;
  has_restriction: boolean;
  nodes: UserNode[];
}

export interface UserNodeModel {
  node_id: number;
  node_name: string;
  node_type: string;
  model_name: string;
  created_at: string;
}

export interface UserNodeModels {
  username: string;
  has_restriction: boolean;
  node_models: UserNodeModel[];
}

export interface ActivityLog {
  id: number;
  model_name: string;
  request_type: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  status_code: number | null;
  duration_ms: number | null;
  error_message: string | null;
  created_at: string;
}

export interface TokenUsage {
  date: string;
  total_tokens: number;
  request_count: number;
}

export interface ModelUsage {
  model_name: string | null;
  total_tokens: number;
  request_count: number;
}

export interface ModelUsageResponse {
  username: string;
  model_usage: ModelUsage[];
  period: { start_date: string | null; end_date: string | null };
}

export interface RequestLogResponse {
  logs: RequestLogItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface RequestLogItem {
  id: number;
  username: string | null;
  model_name: string;
  request_type: string;
  source: string | null;
  url_path: string | null;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  status_code: number | null;
  duration_ms: number | null;
  error_message: string | null;
  created_at: string | null;
}

export interface UserStatsItem {
  username: string;
  total_requests: number;
  total_tokens: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
}

export interface UserStatsResponse {
  users: UserStatsItem[];
  total_users: number;
}

export interface ModelMapping {
  display_name: string;
  real_name: string;
  node_ids: number[];
  node_names?: string[] | null;
  /** @deprecated first node only; use node_ids for multiple */
  node_id: number | null;
  node_name: string | null;
  node_type: string | null;
  context_length: number;
  context_length_display: string;
  capabilities: string[];
  created_at: string;
}

export interface CreateModelMapping {
  display_name: string;
  real_name: string;
  /** Update only: the real name the mapping has now, to tell it apart from the display name's other mappings. */
  old_real_name?: string;
  /** Empty or omitted = applies on all nodes */
  node_ids?: number[] | null;
  /** @deprecated use node_ids */
  node_id?: number | null;
  context_length: string;
  capabilities?: string[];
}

export interface OllamaModel {
  name: string;
  size: number;
  digest: string;
  modified_at: string;
  details?: Record<string, unknown>;
  is_mapped: boolean;
  display_name: string | null;
  is_available: boolean;
  nodes?: string[] | null;
  context_length: number | null;
  capabilities: string[] | null;
}

export interface VllmModel {
  name: string;
  node_name: string;
  node_id: number;
  base_url: string;
  model_size: number | null;
  model_family: string | null;
  digest: string | null;
  modified_at: string | null;
  is_mapped: boolean;
  display_name: string | null;
  is_available: boolean;
  context_length: number | null;
  capabilities: string[] | null;
  max_model_len: number | null;
}

export interface SyncResult {
  synced: number;
  failed: number;
  /** Models not asked because their node stopped responding during the sync. */
  skipped?: number;
  results: Array<{
    display_name: string;
    real_name: string;
    capabilities: string[];
    status: string;
  }>;
}

export interface SyncVllmMetaResult {
  synced: number;
  failed: number;
  results: Array<{
    model?: string;
    node?: string;
    max_model_len?: number;
    status: string;
    error?: string;
  }>;
}

export interface ModelConfig {
  id: number;
  model_prefix: string;
  is_exact_match: boolean;
  allowed_tools: string[] | null;
  unsupported_params: string[] | null;
  default_context_length: number | null;
  max_context_length: number | null;
  requests_per_minute: number | null;
  tokens_per_minute: number | null;
  is_active: boolean;
  maintenance_mode: boolean;
  description: string | null;
  cost_multiplier: number;
  created_at: string;
  updated_at: string | null;
}

export interface CreateModelConfig {
  model_prefix: string;
  is_exact_match?: boolean;
  allowed_tools?: string[] | null;
  unsupported_params?: string[] | null;
  default_context_length?: number | null;
  max_context_length?: number | null;
  requests_per_minute?: number | null;
  tokens_per_minute?: number | null;
  is_active?: boolean;
  maintenance_mode?: boolean;
  description?: string | null;
  cost_multiplier?: number;
}

export interface ToolSet {
  id: number;
  name: string;
  description: string | null;
  tools: string[] | null;
  is_active: boolean;
  created_at: string;
  updated_at: string | null;
}

export interface CreateToolSet {
  name: string;
  description?: string | null;
  tools: string[] | null;
  is_active?: boolean;
}

export interface SystemConfigRaw {
  key: string;
  value: string;
  category: string;
  description: string | null;
}

export interface AuditLog {
  id: number;
  admin_action: string;
  target_type: string;
  target_id: string;
  details: Record<string, unknown> | null;
  created_at: string;
}

// Node / Load Balancing types
export interface OAuthTokens {
  access_token: string;
  refresh_token?: string | null;
  expires_in?: number;
  token_type?: string;
  scope?: string;
  obtained_at?: string;
}

export interface OllamaNodeResponse {
  id: number;
  name: string;
  base_url: string;
  // Secrets are write-only: responses carry a fixed mask ("••••••••") where a
  // value is stored, plus the *_set flags. Sending the mask back on update
  // leaves the stored secret unchanged. Sensitive header values are masked too.
  api_key?: string | null;
  api_key_set: boolean;
  aws_secret_key_set?: boolean;
  aws_session_token_set?: boolean;
  oauth_tokens_set?: boolean;
  priority: number;
  weight: number;
  is_active: boolean;
  node_type: string;
  code?: string | null;
  warmup_enabled: boolean;
  auto_sync_enabled: boolean;
  health_status: string;
  last_health_check: string | null;
  created_at: string | null;
  updated_at: string | null;
  headers?: Record<string, string> | null;
  oauth_tokens?: OAuthTokens | null;
  project_id?: string | null;
  aws_secret_key?: string | null;
  aws_region?: string | null;
  aws_session_token?: string | null;
  bedrock_auth_mode?: 'iam' | 'api_key' | null;
  scoped_models?: boolean;
  auto_cookie_refresh?: boolean;
}

export interface NodeModel {
  model_name: string;
  model_size: number;
  model_family?: string | null;
  is_available: boolean;
}

export interface Node extends OllamaNodeResponse {
  model_count: number;
  models: NodeModel[];
}

export interface NodeDetail extends Node { }

export interface AntigravityModelQuota {
  name: string;
  percentage: number;
  reset_time: string;
  display_name?: string | null;
  supports_images?: boolean | null;
  supports_thinking?: boolean | null;
  recommended?: boolean | null;
}

export interface AntigravityQuota {
  models: AntigravityModelQuota[];
  last_updated: number;
  is_forbidden?: boolean;
  forbidden_reason?: string | null;
  subscription_tier?: string | null;
  model_forwarding_rules?: Record<string, string>;
}

export interface AntigravityQuotaResponse {
  success: boolean;
  node_id: number;
  node_name: string;
  project_id?: string | null;
  quota: AntigravityQuota;
}

export interface CreateNode {
  name: string;
  base_url: string;
  api_key?: string | null;
  priority?: number;
  weight?: number;
  is_active?: boolean;
  node_type?: string;
  warmup_enabled?: boolean;
  auto_sync_enabled?: boolean;
  health_check_url?: string | null;
  code?: string | null;
  headers?: Record<string, string> | null;
  oauth_tokens?: OAuthTokens | null;
  project_id?: string | null;
  aws_secret_key?: string | null;
  aws_region?: string | null;
  aws_session_token?: string | null;
  bedrock_auth_mode?: 'iam' | 'api_key' | null;
  scoped_models?: boolean;
  auto_cookie_refresh?: boolean;
}

export interface HealthCheckResult {
  node_id: number;
  node_name: string;
  health_status: string;
  error: string | null;
  checked_at: string;
}

export interface NodeSyncResponse {
  success: boolean;
  node_id: number;
  node_name: string;
  synced_count: number;
  models: string[];
  total_models: number;
  error?: string;
}

export interface ModelDistribution {
  model_name: string;
  node_count: number;
  nodes: string[];
}

export interface LoadBalancerStatus {
  id: number;
  name: string;
  base_url: string;
  health_status: string;
  is_active: boolean;
  model_count: number;
  load?: Record<string, unknown>;
}

export interface NodeMetrics {
  node_id: number;
  active_requests: number;
  total_requests_today: number;
  avg_response_time_ms: number | null;
  // Lifetime counters; every upstream attempt on the node is counted.
  total_requests?: number;
  error_count?: number;
  error_rate?: number;
  last_request_at?: string | null;
}

// ==================== Model Group Types ====================
export interface ModelGroupMember {
  id: number;
  model_display_name: string;
  capability_tags: string[] | null;
  weight: number;
  priority: number;
  is_fallback: boolean;
  is_fallback_413: boolean;
  is_metadata_source: boolean;
  /** Chosen first for requests that carry images. */
  is_vision_source?: boolean;
  is_active: boolean;
  preferred_node_ids: number[];
}

export interface ModelGroupSummary {
  id: number;
  name: string;
  description: string | null;
  strategy: string;
  is_active: boolean;
  list_in_catalog: boolean;
  priority: number;
  /** Overrides the gateway's default failover-retry cap for this group. null = use global default. */
  max_failover_retries: number | null;
  /** Fail cache: a node that fails a member is skipped for that member for fail_cache_ttl seconds. */
  fail_cache_enabled?: boolean;
  fail_cache_ttl?: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface ModelGroupDetail extends ModelGroupSummary {
  members: ModelGroupMember[];
}

export interface ModelGroupListResponse {
  groups: ModelGroupSummary[];
  total: number;
}

export type ModelGroupCreate = {
  name: string;
  description?: string | null;
  strategy?: string;
  is_active?: boolean;
  list_in_catalog?: boolean;
  priority?: number;
  max_failover_retries?: number | null;
  fail_cache_enabled?: boolean;
  fail_cache_ttl?: number;
  members?: ModelGroupMemberCreate[];
};

export type ModelGroupMemberCreate = {
  model_display_name: string;
  capability_tags?: string[] | null;
  weight?: number;
  priority?: number;
  is_fallback?: boolean;
  is_fallback_413?: boolean;
  is_metadata_source?: boolean;
  /** Omit on update to leave the stored value unchanged. */
  is_vision_source?: boolean;
  is_active?: boolean;
  preferred_node_ids?: number[] | null;
  /** @deprecated use preferred_node_ids */
  preferred_node_id?: number | null;
};
