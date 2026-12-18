/** Web agents mount presets that carry their own compaction group; swap AFU in as each one registers. */
import {AgentPresetRegistry} from '@deepseek-ai/dsh-agent-preset-registry';

const provider=new URL('./provider.mjs',import.meta.url).href;
const commands=new URL('./commands.mjs',import.meta.url).href;
const wrapped=Symbol.for('afu-context.dsh-presets');

/** Copy of a preset's plugin list with active basic compaction replaced; the input is untouched. */
export function withAfuCompaction(rows,module=provider,commandModule=commands) {
  return rows.flatMap(row=>{
    if (!row || typeof row!=='object' || row.disabled) return [row];
    // AFU's commands live in the same scope as its compaction engine.
    if (row.name==='@deepseek-ai/dsh-compaction-basic') return [{...row,name:module},...(commandModule?[{id:'afu-commands',name:commandModule}]:[])];
    return [row.group && Array.isArray(row.config) ? {...row,config:withAfuCompaction(row.config,module,commandModule)} : row];
  });
}

const prototype=AgentPresetRegistry.prototype;
if (!prototype[wrapped]) {
  const register=prototype.register;
  prototype[wrapped]=true;
  prototype.register=function(definition) {
    return register.call(this,{...definition,plugins:withAfuCompaction(definition.plugins)});
  };
}

export const name='afu-context-presets';
export function apply() {}
