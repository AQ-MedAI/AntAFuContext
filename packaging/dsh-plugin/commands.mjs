/** /afuctx-status and /afuctx-dashboard, served by the runtime that `install dsh --runtime-only` prepared. */
import {runtimeRecord} from './provider.mjs';

const record=runtimeRecord();
let module={name:'afu-context-commands',inject:['commands'],apply(){}};
if (record) {
  try {
    Object.assign(process.env,record.settings);
    module=(await import(new URL('commands.js',record.adapter).href)).default;
  } catch { /* No commands without the runtime; compaction falls back on its own. */ }
}
export const name=module.name, inject=module.inject, apply=module.apply;
export default module;
