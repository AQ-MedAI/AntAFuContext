import { appendFileSync, openSync, closeSync, mkdirSync, statSync, renameSync, constants, readFileSync, existsSync, writeFileSync, unlinkSync } from 'node:fs';
import { gzipSync } from 'node:zlib';
import { join } from 'node:path';
import { homedir } from 'node:os';
import { randomUUID, createHash } from 'node:crypto';

export const sessionHash = (value: string) => createHash('sha256').update(value).digest('hex').slice(0,16);

/**
 * Context window and the token count at which AFU starts a background summary,
 * matching the worker (afu_context.local_worker): an explicit window override,
 * then AFU_TRIGGER_RATIO, else 0.5 for windows of 1M tokens or more and 0.6 below.
 */
export function afuTrigger(hostWindow: number | undefined, env: NodeJS.ProcessEnv = process.env, _platform: NodeJS.Platform = process.platform): {context_window?: number; threshold?: number} {
  const override = env.AFU_HOST_CONTEXT_WINDOW_OVERRIDE;
  const window = override && override !== 'auto' ? Number(override) : hostWindow;
  if (!Number.isSafeInteger(window) || !window || window < 1) return {};
  const configured = env.AFU_TRIGGER_RATIO && env.AFU_TRIGGER_RATIO !== 'auto' ? Number(env.AFU_TRIGGER_RATIO) : NaN;
  const fallback = window >= 1_000_000 ? 0.5 : 0.6;
  const ratio = configured > 0 && configured < 1 ? configured : fallback;
  return {context_window: window, threshold: Math.floor(window * ratio)};
}
const journals = new Map<string, ReturnType<typeof createJournal>>();
export function journal(host: 'pi'|'dsh') {
  let log = journals.get(host);
  if (!log) {
    const created = createJournal(host);
    journals.set(host, created); created('runtime_started');
    // One runtime_stopped per process, however many times the host recycles
    // the adapter (DSH disposes an engine per agent scope).
    process.once('exit', () => created('runtime_stopped'));
    log = created;
  }
  return (event: string, fields?: Record<string, unknown>) => { if (event !== 'runtime_stopped') log!(event, fields); };
}
function createJournal(host: string) {
  const root = join(process.env.AFU_STATE_DIR ?? join(homedir(),'.local/share/afu-context'), 'logs');
  const id = randomUUID().replaceAll('-','');
  const file = join(root,`events-${host}-adapter-${process.pid}-${id}.jsonl`);
  let failed = 0;
  let version = '0.1.0', build = 'development';
  try { const m=JSON.parse(readFileSync(join(process.env.AFU_INSTALL_ROOT ?? process.cwd(),'release.json'),'utf8')); if (/^[a-f0-9]{12,64}$/.test(m.build)) build=m.build; if (typeof m.version === 'string' && /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(m.version)) version=m.version; } catch {}
  return (event: string, fields: Record<string, unknown> = {}) => {
    try {
      const row: Record<string, unknown>={event,host,version,build,runtime_id:id,pid:process.pid,time:new Date().toISOString()};
      // diagnostics never include raw model IDs, credentials, prompts or errors.
      for (const [k,v] of Object.entries(fields)) {
        if (['session','artifact_id','phase','reason','first_unknown_role'].includes(k) && typeof v==='string' && /^[A-Za-z0-9_.:+-]{1,100}$/.test(v)) row[k]=v;
        if (['input_tokens','output_tokens','cache_read_input_tokens','cache_creation_input_tokens','context_window','threshold','estimated_input_tokens','removed_tokens_estimate','duration_ms','host_compaction_ms','anchor_position','unknown_messages'].includes(k) && typeof v==='number' && Number.isFinite(v) && v>=0) row[k]=v;
        if (['cache_usage_known','applied','upstream_success'].includes(k) && typeof v==='boolean') row[k]=v;
      }
      mkdirSync(root,{recursive:true,mode:0o700});
      try { if (statSync(file).size>2*1024*1024) rotate(file); } catch {}
      const lines = failed ? [{event:'journal_write_failed',host,version,build,runtime_id:id,pid:process.pid,time:row.time,failed_writes:failed}, row] : [row];
      const fd=openSync(file,constants.O_WRONLY|constants.O_CREAT|constants.O_APPEND|(constants.O_NOFOLLOW ?? 0),0o600);
      try {appendFileSync(fd,lines.map(l=>JSON.stringify(l)+'\n').join(''));} finally {closeSync(fd);}
      failed = 0;
    } catch { failed++; } // Logging must never break a host request.
  };
}

/** Move a full log to the next numbered, gzip-compressed file; nothing is overwritten. */
function rotate(file: string): void {
  let n = 1;
  const stem = file.replace(/\.jsonl$/, '');
  while (existsSync(`${stem}.${n}.jsonl`) || existsSync(`${stem}.${n}.jsonl.gz`)) n++;
  const plain = `${stem}.${n}.jsonl`;
  renameSync(file, plain);
  try { writeFileSync(plain + '.gz', gzipSync(readFileSync(plain)), {mode:0o600}); unlinkSync(plain); } catch {}
}

const pausedCache = new Map<string, {checked: number; paused: boolean}>();
/**
 * Whether the user paused AFU for this host (afuctx off). Read from the
 * host's record in <state>/integrations at most once a second; any read
 * problem counts as not paused, never as a reason to block the host.
 */
export function afuPaused(host: 'pi'|'dsh', now = Date.now()): boolean {
  const cached = pausedCache.get(host);
  if (cached && now - cached.checked < 1000) return cached.paused;
  let paused = false;
  try {
    const file = join(process.env.AFU_STATE_DIR ?? join(homedir(),'.local/share/afu-context'), 'integrations', `${host}.json`);
    paused = JSON.parse(readFileSync(file, 'utf8')).paused === true;
  } catch { paused = false; }
  pausedCache.set(host, {checked: now, paused});
  return paused;
}
