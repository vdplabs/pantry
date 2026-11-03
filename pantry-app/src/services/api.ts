import type {
  ModelInfo,
  Message,
  ChatCompletionResponse,
  ChatChunk,
  ImageGenerationResponse,
  AudioGenerationResponse,
  TranscriptionResponse,
  EmbeddingsResponse,
  ResolveResponse,
  StorageInfo,
  HealthResponse,
  MonitorStats,
  ModelLoadRequest,
  ResolveRequest,
  MetricRow,
} from '@/types';

function getBaseUrl(): string {
  return localStorage.getItem('pantry_api_url') || import.meta.env.VITE_API_URL || 'http://127.0.0.1:18787';
}

function getApiKey(): string {
  return localStorage.getItem('pantry_api_key') || '';
}

function authHeaders(extra?: Record<string, string>): HeadersInit {
  const headers: Record<string, string> = { ...(extra || {}) };
  const key = getApiKey();
  if (key) headers['Authorization'] = `Bearer ${key}`;
  return headers;
}

class ApiError extends Error {
  status: number;
  detail?: string;
  constructor(status: number, message: string, detail?: string) {
    super(message);
    this.status = status;
    this.detail = detail;
    this.name = 'ApiError';
  }
}

async function handleResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail: string | undefined;
    try {
      const body = await res.json();
      detail = body.detail || body.error?.message;
    } catch {
      // not JSON
    }
    throw new ApiError(res.status, res.statusText, detail);
  }
  return res.json();
}

async function apiFetch<T>(url: string, init: RequestInit = {}): Promise<T> {
  const headers = authHeaders(
    init.headers ? Object.fromEntries(new Headers(init.headers).entries()) : undefined,
  );
  const res = await fetch(`${getBaseUrl()}${url}`, { ...init, headers });
  return handleResponse<T>(res);
}

const api = {
  get: <T>(url: string) => apiFetch<T>(url),

  post: <T>(url: string, body?: any) =>
    apiFetch<T>(url, {
      method: 'POST',
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    }),

  put: <T>(url: string, body?: any) =>
    apiFetch<T>(url, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  delete: <T>(url: string) => apiFetch<T>(url, { method: 'DELETE' }),

  // Models
  listModels: () => apiFetch<{ data: ModelInfo[] }>('/v1/models'),

  listModelsAll: () => apiFetch<{ data: ModelInfo[] }>('/v1/models?all_ids=1'),

  pullModel: (packageId: string) =>
    apiFetch('/v1/pull', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ package_id: packageId }),
    }),

  loadModel: (req: ModelLoadRequest) =>
    apiFetch('/v1/load', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(req),
    }),

  unloadModel: (req: ModelLoadRequest) =>
    apiFetch('/v1/unload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(req),
    }),

  resolve: (req: ResolveRequest) =>
    apiFetch<ResolveResponse>('/v1/resolve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(req),
    }),

  // Packs & Intents
  listIntentPacks: () => apiFetch<{ intents: any[] }>('/v1/packs/intents'),

  rebindPack: (alias: string, packageId: string, draftPackageId?: string) =>
    apiFetch<any>('/v1/packs/rebind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ alias, package_id: packageId, draft_package_id: draftPackageId }),
    }),

  renameIntentAlias: (oldAlias: string, newAlias: string) =>
    apiFetch<any>('/v1/packs/rename-alias', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_alias: oldAlias, new_alias: newAlias }),
    }),

  setDraftModel: (targetPackageId: string, draftPackageId?: string) =>
    apiFetch<any>('/v1/packs/set-draft', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target_package_id: targetPackageId, draft_package_id: draftPackageId }),
    }),

  // LoRA Adapters
  listAdapters: () =>
    apiFetch<{ adapters: import('@/types').AdapterInfo[] }>('/v1/adapters'),

  applyAdapter: (model: string, adapter: string, scale = 1.0) =>
    apiFetch<any>('/v1/adapters/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, adapter, scale }),
    }),

  unloadAdapter: (model: string, adapter?: string) =>
    apiFetch<any>('/v1/adapters/unload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, adapter }),
    }),

  // Chat
  chat: (messages: Message[], opts?: {
    model?: string;
    temperature?: number;
    max_tokens?: number;
    stream?: boolean;
    top_p?: number;
    frequency_penalty?: number;
    presence_penalty?: number;
    tools?: any[];
    tool_choice?: string;
    response_format?: Record<string, string>;
    adapters?: string[];
    adapter?: string;
    draft_model?: string;
    prefer_speculative?: boolean;
    prefer_prefix_cache?: boolean;
    prefill_step_size?: number;
    num_draft_tokens?: number;
    system_prompt?: string;
    priority?: 'interactive' | 'batch';
  }) => {
    const body: Record<string, any> = {
      model: opts?.model || 'chat-standard',
      messages: (opts?.system_prompt
        ? [{ role: 'system', content: opts.system_prompt }, ...messages]
        : messages) as any,
      temperature: opts?.temperature ?? 0.7,
      max_tokens: opts?.max_tokens ?? 2048,
      stream: opts?.stream ?? true,
    };
    if (opts?.top_p !== undefined) body.top_p = opts.top_p;
    if (opts?.frequency_penalty !== undefined) body.frequency_penalty = opts.frequency_penalty;
    if (opts?.presence_penalty !== undefined) body.presence_penalty = opts.presence_penalty;
    if (opts?.tools) body.tools = opts.tools;
    if (opts?.tool_choice) body.tool_choice = opts.tool_choice;
    if (opts?.response_format) body.response_format = opts.response_format;
    if (opts?.adapters?.length) body.adapters = opts.adapters;
    if (opts?.adapter) body.adapter = opts.adapter;
    if (opts?.draft_model) body.draft_model = opts.draft_model;
    if (opts?.prefer_speculative !== undefined) body.prefer_speculative = opts.prefer_speculative;
    if (opts?.prefer_prefix_cache !== undefined) body.prefer_prefix_cache = opts.prefer_prefix_cache;
    if (opts?.prefill_step_size !== undefined) body.prefill_step_size = opts.prefill_step_size;
    if (opts?.num_draft_tokens !== undefined) body.num_draft_tokens = opts.num_draft_tokens;
    if (opts?.priority) body.priority = opts.priority;

    return fetch(`${getBaseUrl()}/v1/chat/completions`, {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
    });
  },

  // Code & Text Completions (FIM supported)
  complete: (opts: {
    model: string;
    prompt: string;
    suffix?: string;
    max_tokens?: number;
    temperature?: number;
    stop?: string[];
    stream?: boolean;
  }) => {
    return fetch(`${getBaseUrl()}/v1/completions`, {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        model: opts.model,
        prompt: opts.prompt,
        suffix: opts.suffix,
        max_tokens: opts.max_tokens ?? 256,
        temperature: opts.temperature ?? 0.2,
        stop: opts.stop,
        stream: opts.stream ?? true,
      }),
    });
  },

  // Images
  generateImage: (
    prompt: string,
    model = 'image-standard',
    size = '1024x1024',
    n = 1,
    steps = 4,
    guidance = 0.0,
    negative_prompt?: string,
    seed?: number,
    adapters?: string[],
    adapter_scales?: number[],
  ) =>
    apiFetch<ImageGenerationResponse>('/v1/images/generations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        prompt,
        size,
        n,
        steps,
        guidance,
        negative_prompt: negative_prompt || undefined,
        seed: seed !== undefined && seed >= 0 ? seed : undefined,
        adapters: adapters && adapters.length > 0 ? adapters : undefined,
        adapter_scales: adapter_scales && adapter_scales.length > 0 ? adapter_scales : undefined,
        response_format: 'b64_json',
      }),
    }),

  // Audio generation
  generateAudio: (prompt: string, model = 'music-compact', duration = 3.0) =>
    apiFetch<AudioGenerationResponse>('/v1/audio/generations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, prompt, duration_seconds: duration, response_format: 'b64_json' }),
    }),

  // Transcription
  transcribe: (file: File, model = 'transcribe-compact', language?: string, responseFormat = 'verbose_json') => {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('model', model);
    fd.append('response_format', responseFormat);
    if (language) fd.append('language', language);
    return apiFetch<TranscriptionResponse>('/v1/audio/transcriptions', {
      method: 'POST',
      body: fd,
    });
  },

  // Translation (to English)
  translate: (file: File, model = 'transcribe-compact', prompt?: string, responseFormat = 'verbose_json') => {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('model', model);
    fd.append('response_format', responseFormat);
    if (prompt) fd.append('prompt', prompt);
    return apiFetch<TranscriptionResponse>('/v1/audio/translations', {
      method: 'POST',
      body: fd,
    });
  },

  // Embeddings
  embeddings: (input: string | string[], model = 'embed-compact') =>
    apiFetch<EmbeddingsResponse>('/v1/embeddings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, input, encoding_format: 'float' }),
    }),

  // System
  health: () =>
    apiFetch<HealthResponse>('/v1/health'),

  stats: () =>
    apiFetch<MonitorStats>('/v1/monitor/stats'),

  storage: () =>
    apiFetch<StorageInfo>('/v1/storage'),

  prune: (dryRun = false) =>
    apiFetch('/v1/storage/prune', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dry_run: dryRun }),
    }),

  monitorReset: () =>
    apiFetch('/v1/monitor/reset', { method: 'POST' }),

  memory: () =>
    apiFetch('/v1/memory'),

  clearMemory: () =>
    apiFetch('/v1/memory/clear', { method: 'POST' }),

  unloadAll: () =>
    apiFetch('/v1/models/unload', { method: 'POST' }),

  metricRows: () =>
    apiFetch<{ rows: MetricRow[] }>('/v1/monitor/metric-rows'),

  generateVideo: (prompt: string, model = 'video-compact', opts?: {
    seconds?: number;
    size?: string;
    fps?: number;
    seed?: number;
  }) =>
    apiFetch<any>('/v1/video/generations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        prompt,
        seconds: opts?.seconds ?? 2,
        size: opts?.size ?? '512x320',
        fps: opts?.fps,
        seed: opts?.seed,
        response_format: 'b64_json',
      }),
    }),

  getPolicy: () => apiFetch<any>('/v1/policy'),

  getAudit: (limit = 50) => apiFetch<any>(`/v1/audit?limit=${limit}`),

  deactivatePolicy: () =>
    apiFetch<any>('/v1/policy/deactivate', { method: 'POST' }),
};


export default api;
export { ApiError };
