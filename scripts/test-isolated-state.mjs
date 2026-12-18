// Loaded with `node --import` by adapter tests: their telemetry must never write
// into the user's real AFU state directory (~/.local/share/afu-context).
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
process.env.AFU_STATE_DIR = mkdtempSync(join(tmpdir(), 'afu-adapter-test-'));
