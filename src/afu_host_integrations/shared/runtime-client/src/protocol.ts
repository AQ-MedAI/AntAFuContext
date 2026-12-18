export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | JsonValue[] | { [key: string]: JsonValue };

export interface SourceRef {
  schema_version?: "1";
  provider: string;
  source_id: string;
  version?: string | null;
}

export type ContextItemKind =
  | "system"
  | "user"
  | "assistant"
  | "tool"
  | "memory"
  | "document"
  | "state"
  | "artifact"
  | "placeholder";

export interface ContextItem {
  schema_version?: "1";
  id: string;
  kind: ContextItemKind;
  content: string | Array<{ [key: string]: JsonValue }>;
  source: SourceRef;
  scope?: Record<string, string>;
  required?: boolean;
  atomic_group?: string | null;
  token_count?: number | null;
  metadata?: Record<string, JsonValue>;
}

export interface ContextRequest {
  schema_version?: "1";
  items: ContextItem[];
  artifacts?: Array<Record<string, JsonValue>>;
  token_budget: number;
  query?: string;
  session_id?: string | null;
  mode?: "sync" | "async" | "active" | null;
  metadata?: Record<string, JsonValue>;
}

export interface CompactUsage {
  input_tokens: number;
  output_tokens: number;
  saved_tokens: number;
  token_budget: number;
  within_budget: boolean;
  overflow_tokens: number;
}

export interface CompactAsyncJob {
  status: string;
  job_id?: string | null;
  source_fingerprint?: string | null;
  error?: string | null;
}

export interface CompactResult {
  schema_version: "1";
  items: ContextItem[];
  logical_items: ContextItem[];
  artifacts: Array<Record<string, JsonValue>>;
  mutations: Array<Record<string, JsonValue>>;
  executions: Array<Record<string, JsonValue>>;
  usage: CompactUsage;
  async_job: CompactAsyncJob;
  diagnostics: Record<string, JsonValue>;
}

export interface AppliedArtifact {
  item: ContextItem;
  artifactId?: string;
  replacedItemIds: string[];
}

export function findAppliedArtifact(result: CompactResult): AppliedArtifact | undefined {
  for (const item of result.items) {
    const replaced = item.metadata?.replaced_item_ids;
    if (item.kind !== "artifact" || !Array.isArray(replaced)) continue;
    const replacedItemIds = replaced.filter((value): value is string => typeof value === "string");
    if (replacedItemIds.length === 0) continue;
    const artifactId = item.metadata?.artifact_id;
    return {
      item,
      replacedItemIds,
      ...(typeof artifactId === "string" ? { artifactId } : {}),
    };
  }
  return undefined;
}

export function normalizeContent(value: unknown): ContextItem["content"] {
  if (typeof value === "string") return value;
  if (Array.isArray(value) && value.every(isJsonObject)) {
    return structuredClone(value) as Array<{ [key: string]: JsonValue }>;
  }
  return safeStringify(value);
}

/** Same weights as the Python HeuristicTokenEstimator. */
function characterWeight(code: number): number {
  if ((code >= 0x4e00 && code <= 0x9fff) || (code >= 0x3400 && code <= 0x4dbf)) return 1;
  if ((code >= 0xac00 && code <= 0xd7af) || (code >= 0x1100 && code <= 0x11ff)) return 1;
  if (code >= 0x3040 && code <= 0x30ff) return 1;
  if (code >= 0x1f000) return 1;
  if (code >= 0x0370) return 0.5;
  return 0.25;
}

export function estimateContentTokens(content: ContextItem["content"]): number {
  const text = typeof content === "string" ? content : JSON.stringify(content);
  let units = 0;
  for (const character of text) units += characterWeight(character.codePointAt(0) ?? 0);
  return text.length === 0 ? 0 : Math.max(1, Math.ceil(units));
}

function isJsonObject(value: unknown): value is { [key: string]: JsonValue } {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  return Object.values(value).every(isJsonValue);
}

function isJsonValue(value: unknown): value is JsonValue {
  if (value === null || typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return true;
  }
  if (Array.isArray(value)) return value.every(isJsonValue);
  return isJsonObject(value);
}

function safeStringify(value: unknown): string {
  try {
    const encoded = JSON.stringify(value);
    return encoded ?? String(value);
  } catch {
    return String(value);
  }
}

/** An opaque observation ID travels with the exact replacement artifact. */
export function observationId(result: CompactResult): string | undefined {
  const applied = findAppliedArtifact(result);
  if (!applied?.artifactId) return undefined;
  const artifact = result.artifacts.find(a => a.id === applied.artifactId);
  const metadata = artifact?.metadata;
  const id = metadata && typeof metadata === "object" && !Array.isArray(metadata) ? metadata.observation_id : undefined;
  return typeof id === "string" && /^[a-f0-9]{24}$/.test(id) ? id : undefined;
}
