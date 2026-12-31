/** AFU compaction for `dsh plugin add`: a thin loader over the runtime prepared by `install dsh --runtime-only`. */
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import {homedir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import * as basic from '@deepseek-ai/dsh-compaction-basic';

const BasicCompactionEngine = basic.BasicCompactionEngine ?? basic.default;

export function runtimeRecord(env=process.env) {
  const state=env.AFU_STATE_DIR ?? join(homedir(),'.local/share/afu-context');
  try {
    const record=JSON.parse(readFileSync(join(state,'dsh-runtime.json'),'utf8'));
    // Accept only local file URLs. A stale path is an adapter load error.
    if (typeof record.adapter==='string' && fileURLToPath(record.adapter)) return record;
  } catch { return undefined; }
}

async function engine() {
  const record=runtimeRecord();
  if (record) {
    try {
      Object.assign(process.env,record.settings);
      // Extend the engine this DSH ships, not a copy from AFU's runtime.
      const {BlockAssembler,createUserMessage}=await import('@deepseek-ai/dsh-llm');
      let version;
      try { version=createRequire(import.meta.url)('@deepseek-ai/dsh-compaction-basic/package.json').version; }
      catch { /* Host metadata is optional. */ }
      globalThis.__afuDshHost={version,BasicCompactionEngine,BlockAssembler,createUserMessage};
      const adapter = (await import(record.adapter)).default;
      if (typeof adapter !== 'function') throw new Error('Invalid adapter export');
      return adapter;
    } catch {
      process.stderr.write('AFU: adapter load failed, using DSH compaction.\n');
      return BasicCompactionEngine;
    }
  }
  let runtimePackage = 'antafucontext';
  try {
    const {version} = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8'));
    runtimePackage = `antafucontext@${version}`;
  } catch { /* The source checkout has no adjacent npm manifest. */ }
  process.stderr.write(`AFU: runtime not found, using DSH compaction. Run: npx ${runtimePackage} install dsh --runtime-only\n`);
  return BasicCompactionEngine;
}

export default await engine();
