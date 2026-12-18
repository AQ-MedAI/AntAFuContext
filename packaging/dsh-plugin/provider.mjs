/** AFU compaction for `dsh plugin add`: a thin loader over the runtime prepared by `install dsh --runtime-only`. */
import {existsSync,readFileSync} from 'node:fs';
import {homedir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {BasicCompactionEngine} from '@deepseek-ai/dsh-compaction-basic';
import {BlockAssembler,createUserMessage} from '@deepseek-ai/dsh-llm';

export function runtimeRecord(env=process.env) {
  const state=env.AFU_STATE_DIR ?? join(homedir(),'.local/share/afu-context');
  try {
    const record=JSON.parse(readFileSync(join(state,'dsh-runtime.json'),'utf8'));
    return typeof record.adapter==='string' && existsSync(fileURLToPath(record.adapter)) ? record : undefined;
  } catch { return undefined; }
}

async function engine() {
  const record=runtimeRecord();
  if (record) {
    try {
      Object.assign(process.env,record.settings);
      // Extend the engine this DSH ships, not a copy from AFU's runtime.
      globalThis.__afuDshHost={BasicCompactionEngine,BlockAssembler,createUserMessage};
      return (await import(record.adapter)).default;
    } catch { /* DSH's own compaction stays active below. */ }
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
