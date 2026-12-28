export interface OrchClientConfig {
  hubUrl: string;
  runId: string;
  stageId: string;
  participant: string;
  hubToken?: string;
  adapter?: string;
}

export interface OrchEnvelope<T = Record<string, unknown>> {
  run_id: string;
  event: string;
  schema_version: string;
  producer: string;
  stage_id: string;
  step_id?: string;
  timestamp: string;
  payload: T;
}

export class OrchClientError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly faultClass?: string,
    readonly details?: unknown,
  ) {
    super(faultClass ? `[${faultClass}] ${message}` : message);
    this.name = 'OrchClientError';
  }
}

export function isOrchestratedEnv(env: NodeJS.ProcessEnv = process.env): boolean {
  return Boolean(env.ORCH_HUB_URL && env.ORCH_RUN_ID);
}

export class OrchClient {
  private readonly baseUrl: string;

  constructor(readonly config: OrchClientConfig) {
    this.baseUrl = `${config.hubUrl.replace(/\/+$/, '')}/runs/${config.runId}`;
  }

  static fromEnv(env: NodeJS.ProcessEnv = process.env): OrchClient {
    const hubUrl = env.ORCH_HUB_URL;
    const runId = env.ORCH_RUN_ID;
    if (!hubUrl || !runId) {
      throw new Error('OrchClient.fromEnv() requires ORCH_HUB_URL and ORCH_RUN_ID');
    }
    return new OrchClient({
      hubUrl,
      runId,
      stageId: env.ORCH_STAGE_ID ?? 'default',
      participant: env.ORCH_PARTICIPANT ?? 'default',
      hubToken: env.ORCH_HUB_TOKEN,
      adapter: env.ORCH_ADAPTER,
    });
  }

  async emit<T = Record<string, unknown>>(
    event: string,
    payload: T,
    opts?: { stepId?: string; schemaVersion?: string; allowOverwrite?: boolean },
  ): Promise<OrchEnvelope<T>> {
    const data = await this.request<{ ok: true; envelope: OrchEnvelope<T> }>('/events', {
      method: 'POST',
      body: JSON.stringify({
        event,
        payload,
        producer: this.config.participant,
        stage_id: this.config.stageId,
        step_id: opts?.stepId,
        schema_version: opts?.schemaVersion ?? '1.0',
        allow_overwrite: opts?.allowOverwrite ?? false,
      }),
    });
    return data.envelope;
  }

  async wait<T = Record<string, unknown>>(event: string, timeoutMs = 60000): Promise<T> {
    const q = new URLSearchParams({
      timeout_ms: String(timeoutMs),
      consumer: this.config.participant,
    });
    const data = await this.request<{ ok: true; envelope: OrchEnvelope<T> }>(
      `/events/${encodeURIComponent(event)}/wait?${q.toString()}`,
      { method: 'GET' },
    );
    return data.envelope.payload;
  }

  async get<T = Record<string, unknown>>(event: string): Promise<T> {
    const data = await this.request<{ ok: true; envelope: OrchEnvelope<T> }>(
      `/events/${encodeURIComponent(event)}`,
      { method: 'GET' },
    );
    return data.envelope.payload;
  }

  async reportBeginningCondition(input: {
    sourceEvent: string;
    mode?: 'pre_stage' | 'in_session' | 'both';
    passed: boolean;
    checks: Array<{
      field: string;
      operator: string;
      expected: unknown;
      actual: unknown;
      passed: boolean;
      message?: string;
    }>;
    durationMs?: number;
    error?: string;
  }): Promise<{ id: string; passed: boolean }> {
    const data = await this.request<{
      ok: true;
      beginning_condition: { id: string; passed: boolean };
    }>('/beginning-conditions', {
      method: 'POST',
      body: JSON.stringify({
        stage_id: this.config.stageId,
        participant: this.config.participant,
        source_event: input.sourceEvent,
        mode: input.mode ?? process.env.ORCH_BEGINNING_CONDITION_MODE ?? 'in_session',
        passed: input.passed,
        checks: input.checks,
        duration_ms: input.durationMs ?? 0,
        error: input.error,
      }),
    });
    return data.beginning_condition;
  }

  async attach(
    filePath: string,
    opts?: { kind?: string; label?: string; stepId?: string },
  ): Promise<{ id: string; stored_path: string }> {
    const host = new URL(this.config.hubUrl).hostname.toLowerCase();
    const isRemote =
      process.env.ORCH_REMOTE_MODE === '1' ||
      !['127.0.0.1', 'localhost', '::1'].includes(host);

    if (isRemote) {
      const fs = await import('node:fs');
      const path = await import('node:path');
      const rawBytes = fs.readFileSync(filePath);
      const fileName = path.basename(filePath);
      const headers: Record<string, string> = {
        'Content-Type': 'application/octet-stream',
        'Content-Length': String(rawBytes.length),
        'X-Orch-Filename': encodeURIComponent(fileName),
        'X-Orch-Kind': encodeURIComponent(opts?.kind ?? 'file'),
        'X-Orch-Label': encodeURIComponent(opts?.label ?? fileName),
        'X-Orch-Participant': encodeURIComponent(this.config.participant),
        'X-Orch-Stage-Id': encodeURIComponent(this.config.stageId),
      };
      if (opts?.stepId) {
        headers['X-Orch-Step-Id'] = encodeURIComponent(opts.stepId);
      }
      if (this.config.hubToken) {
        headers['Authorization'] = `Bearer ${this.config.hubToken}`;
      }
      const res = await fetch(`${this.baseRunUrl}/artifacts/upload`, {
        method: 'POST',
        headers,
        body: rawBytes,
      });
      if (!res.ok) {
        throw new Error(`BatonOrch artifact upload failed (${res.status}): ${await res.text()}`);
      }
      const parsed = (await res.json()) as { ok: true; artifact: { id: string; stored_path: string } };
      return parsed.artifact;
    }

    const data = await this.request<{ ok: true; artifact: { id: string; stored_path: string } }>(
      '/artifacts',
      {
        method: 'POST',
        body: JSON.stringify({
          file_path: filePath,
          kind: opts?.kind ?? 'file',
          label: opts?.label,
          participant: this.config.participant,
          stage_id: this.config.stageId,
          step_id: opts?.stepId,
        }),
      },
    );
    return data.artifact;
  }

  async registerCompensation(input: {
    resourceType: string;
    resourceRef: string;
    command: string[];
    cwd?: string;
    env?: Record<string, string>;
    adapter?: string;
  }): Promise<string> {
    const data = await this.request<{ ok: true; compensation_id: string }>('/compensations', {
      method: 'POST',
      body: JSON.stringify({
        stage_id: this.config.stageId,
        participant: this.config.participant,
        adapter: input.adapter ?? this.config.adapter,
        resource_type: input.resourceType,
        resource_ref: input.resourceRef,
        command: input.command,
        cwd: input.cwd ?? process.cwd(),
        env: input.env,
      }),
    });
    return data.compensation_id;
  }

  async trace(input: {
    label: string;
    kind?: 'http' | 'db' | 'step' | 'note';
    method?: string;
    url?: string;
    statusCode?: number;
    durationMs?: number;
    request?: unknown;
    response?: unknown;
    dbName?: string;
    dbTable?: string;
    dbOperation?: 'SELECT' | 'INSERT' | 'UPDATE' | 'DELETE' | 'DDL' | 'OTHER';
    sql?: string;
    rowCount?: number;
    affectedRows?: number;
    timestamp?: string;
  }): Promise<{ id: string }> {
    const data = await this.request<{ ok: true; trace: { id: string } }>('/traces', {
      method: 'POST',
      body: JSON.stringify({
        stage_id: this.config.stageId,
        participant: this.config.participant,
        timestamp: input.timestamp ?? new Date().toISOString(),
        kind: input.kind ?? 'http',
        label: input.label,
        method: input.method,
        url: input.url,
        status_code: input.statusCode,
        duration_ms: input.durationMs,
        request: input.request,
        response: input.response,
        db_name: input.dbName,
        db_table: input.dbTable,
        db_operation: input.dbOperation,
        sql: input.sql,
        row_count: input.rowCount,
        affected_rows: input.affectedRows,
      }),
    });
    return data.trace;
  }

  async traceDb(input: {
    dbName: string;
    sql: string;
    params?: unknown;
    durationMs?: number;
    rowCount?: number;
    affectedRows?: number;
    sampleRows?: unknown[];
    error?: string;
    timestamp?: string;
  }): Promise<{ id: string }> {
    const parsed = parseSqlMeta(input.sql);
    const label = `${parsed.operation} ${input.dbName}.${parsed.table}`;
    return this.trace({
      kind: 'db',
      label,
      dbName: input.dbName,
      dbTable: parsed.table,
      dbOperation: parsed.operation,
      sql: input.sql.replace(/\s+/g, ' ').trim().slice(0, 2000),
      durationMs: input.durationMs,
      rowCount: input.rowCount,
      affectedRows: input.affectedRows,
      statusCode: input.error ? 500 : undefined,
      request: { params: input.params ?? [] },
      response: input.error
        ? { error: input.error }
        : { rows: (input.sampleRows ?? []).slice(0, 5), row_count: input.rowCount, affected_rows: input.affectedRows },
      timestamp: input.timestamp,
    });
  }

  async bddStep(input: {
    id?: string;
    featureName?: string;
    scenarioName?: string;
    keyword: string;
    text: string;
    status: 'passed' | 'failed' | 'skipped' | 'running';
    startedAt?: string;
    endedAt?: string;
    durationMs?: number;
    error?: string;
  }): Promise<{ id: string }> {
    const data = await this.request<{ ok: true; step: { id: string } }>('/bdd-steps', {
      method: 'POST',
      body: JSON.stringify({
        id: input.id,
        stage_id: this.config.stageId,
        participant: this.config.participant,
        feature_name: input.featureName ?? '',
        scenario_name: input.scenarioName ?? '',
        keyword: input.keyword,
        text: input.text,
        status: input.status,
        started_at: input.startedAt,
        ended_at: input.endedAt,
        duration_ms: input.durationMs,
        error: input.error,
      }),
    });
    return data.step;
  }

  async heartbeat(): Promise<void> {
    await this.request('/heartbeat', {
      method: 'POST',
      body: JSON.stringify({ participant: this.config.participant }),
    });
  }

  private async request<R>(subPath: string, init: RequestInit): Promise<R> {
    const authHeaders: Record<string, string> = this.config.hubToken
      ? { Authorization: `Bearer ${this.config.hubToken}` }
      : {};
    const resp = await fetch(`${this.baseUrl}${subPath}`, {
      ...init,
      headers: {
        'Content-Type': 'application/json',
        ...authHeaders,
        ...(init.headers ?? {}),
      },
    });
    const body = (await resp.json()) as Record<string, unknown>;
    if (!resp.ok) {
      throw new OrchClientError(
        String(body.error ?? `HTTP ${resp.status}`),
        resp.status,
        typeof body.fault_class === 'string' ? body.fault_class : undefined,
        body.details,
      );
    }
    return body as R;
  }
}

function parseSqlMeta(sql: string): {
  operation: 'SELECT' | 'INSERT' | 'UPDATE' | 'DELETE' | 'DDL' | 'OTHER';
  table: string;
} {
  const clean = sql.replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/--[^\n]*/g, ' ').trim();
  const first = (clean.match(/^([A-Za-z]+)/)?.[1] ?? '').toUpperCase();
  let operation: 'SELECT' | 'INSERT' | 'UPDATE' | 'DELETE' | 'DDL' | 'OTHER' = 'OTHER';
  if (first === 'SELECT' || first === 'SHOW' || first === 'DESCRIBE' || first === 'WITH') operation = 'SELECT';
  else if (first === 'INSERT' || first === 'REPLACE') operation = 'INSERT';
  else if (first === 'UPDATE') operation = 'UPDATE';
  else if (first === 'DELETE') operation = 'DELETE';
  else if (first === 'CREATE' || first === 'ALTER' || first === 'DROP' || first === 'TRUNCATE') operation = 'DDL';

  const patterns = [
    /(?:INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO)\s+`?([A-Za-z0-9_.]+)`?/i,
    /UPDATE\s+`?([A-Za-z0-9_.]+)`?/i,
    /DELETE\s+FROM\s+`?([A-Za-z0-9_.]+)`?/i,
    /FROM\s+`?([A-Za-z0-9_.]+)`?/i,
  ];
  for (const re of patterns) {
    const m = clean.match(re);
    if (m?.[1]) return { operation, table: m[1] };
  }
  return { operation, table: 'query' };
}
