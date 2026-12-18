/** Compose a disposable overlay using DSH's own YAML and patch semantics. */
import {readFileSync, writeFileSync, realpathSync, existsSync} from 'node:fs';
import {createRequire} from 'node:module';
import {join,isAbsolute,dirname,basename} from 'node:path';
import {pathToFileURL} from 'node:url';
import {load,dump} from 'js-yaml';
import {entryListSchema,applyEntryPatches} from '@deepseek-ai/cordis-plugin-include';

export function moduleReference(value) {
  // convert only local absolute paths, never reinterpret package names or URLs.
  return process.platform === 'win32' && isAbsolute(value) ? pathToFileURL(value).href : value;
}

/** Copy of a preset's plugin list with each active basic compaction entry
 * disabled and an AFU entry inserted beside it; null when there is none. */
export function rewritePlugins(rows,module,commands) {
  const ids=new Set();
  (function collect(list){for(const r of list){if(r&&typeof r==='object'){if(r.id)ids.add(r.id);if(r.group&&Array.isArray(r.config))collect(r.config);}}})(rows);
  let found=false;
  const walk=list=>list.flatMap(row=>{
    if (!row || typeof row!=='object' || row.disabled) return [row];
    if (row.name==='@deepseek-ai/dsh-compaction-basic') {
      if (!row.id) throw Error('Compaction scope must have stable entry ids');
      const id='afu-'+row.id;
      if (ids.has(id)) throw Error('AFU entry already exists');
      found=true;
      return [{...row,disabled:true},{...row,id,name:module},...(commands?[{id:'afu-commands',name:commands}]:[])];
    }
    if (row.group && Array.isArray(row.config)) return [{...row,config:walk(row.config)}];
    return [row];
  });
  const plugins=walk(rows);
  return found?plugins:null;
}

export function overlay(entries,module,presetModule,commands) {
  if (!Array.isArray(entries)) throw Error('Expected a composed DSH entry list');
  const ids=new Set(), matches=[], presets=[];
  function visit(rows,parent=null) {
    for (const row of rows) {
      if (!row || typeof row!=='object') throw Error('Invalid DSH entry');
      if (row.id) {if(ids.has(row.id))throw Error('Ambiguous duplicate DSH entry id');ids.add(row.id);}
      if (row.disabled) continue;
      if (row.name==='@deepseek-ai/dsh-agent-presets') presets.push({row,parent});
      if (row.name==='@deepseek-ai/dsh-compaction-basic') matches.push({row,parent});
      if(row.group && Array.isArray(row.config))visit(row.config,row);
    }
  }
  visit(entries);
  if (presetModule) matches.push(...presets);
  // DSH 0.2+: agents mount declarative presets (@deepseek-ai/dsh-agent-preset)
  // whose config.plugins carry their own compaction group; the root provider
  // is disabled. Rewrite each preset's plugin list the same way.
  const presetPatches=[];
  for (const row of entries) {
    if (!row || row.disabled || row.name!=='@deepseek-ai/dsh-agent-preset' || !Array.isArray(row.config?.plugins)) continue;
    const plugins=rewritePlugins(row.config.plugins,module,commands);
    if (plugins===null) continue;
    if (!row.id) throw Error('Compaction scope must have stable entry ids');
    presetPatches.push({id:row.id,name:row.name,config:{...row.config,plugins}});
  }
  if (!matches.length && !presetPatches.length) throw Error('No active basic compaction provider in the composed profile');
  const patches=[...presetPatches];
  for (const {row,parent} of matches) {
    if(!row.id || (parent && !parent.id))throw Error('Compaction scope must have stable entry ids');
    const id='afu-'+row.id;
    if(ids.has(id))throw Error('AFU entry already exists');
    patches.push({id:row.id,name:row.name,disabled:true});
    const isPresets=row.name==='@deepseek-ai/dsh-agent-presets';
    patches.push({...parent && {id:parent.id},insert:[{...row,id,name:isPresets?presetModule:module},
      ...(commands && !isPresets && !ids.has('afu-commands')?[{id:'afu-commands',name:commands}]:[])]});
  }
  const warnings=[];applyEntryPatches(entries,patches,(x)=>warnings.push(x));
  if(warnings.length)throw Error('DSH overlay did not match the composed tree');
  return patches;
}
if(process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) {
  try {
    const tree=load(readFileSync(0,'utf8'),{schema:entryListSchema});
    let presetModule;
    let module=process.argv[2];
    if (process.argv[3] && process.argv[4]) {
      const requireHost=createRequire(realpathSync(process.argv[4]));
      // Extend the compaction engine the running DSH ships, as the installed
      // bundle does (host-autoload): the session format belongs to the host
      // release (0.2 rejects commits built by the 0.1 engine AFU bundles).
      // The shim publishes the host's modules before importing the adapter.
      // An installed bundle passes its own provider.mjs, which already does.
      if (basename(process.argv[2]) !== 'provider.mjs') {
        module=join(process.argv[3],'provider.mjs');
        writeFileSync(module, `import {createRequire} from 'node:module';\nimport {pathToFileURL} from 'node:url';\ntry {\n  const host=createRequire(${JSON.stringify(realpathSync(process.argv[4]))});\n  const load=name=>import(pathToFileURL(host.resolve(name)).href);\n  const [basic,llm]=await Promise.all([load('@deepseek-ai/dsh-compaction-basic'),load('@deepseek-ai/dsh-llm')]);\n  globalThis.__afuDshHost={BasicCompactionEngine:basic.BasicCompactionEngine,BlockAssembler:llm.BlockAssembler,createUserMessage:llm.createUserMessage};\n} catch {}\nexport default (await import(${JSON.stringify(pathToFileURL(process.argv[2]).href)})).default;\n`, {mode:0o600});
      }
      try {
        const native=requireHost.resolve('@deepseek-ai/dsh-agent-presets');
        presetModule=join(process.argv[3],'presets.mjs');
        writeFileSync(presetModule, `import Native from ${JSON.stringify(pathToFileURL(native).href)};\nimport {presetAdapter} from ${JSON.stringify(new URL('./dsh-presets.mjs',import.meta.url).href)};\nexport default presetAdapter(Native, ${JSON.stringify(moduleReference(module))}, ${JSON.stringify(process.argv[3])});\n`, {mode:0o600});
      } catch (error) { if(error.code!=='MODULE_NOT_FOUND') throw error; }
    }
    // The commands module sits beside the provider module: commands.mjs in an
    // installed bundle (host-autoload), commands.js in a source checkout.
    const commands=process.argv[2] ? moduleReference(['commands.mjs','commands.js'].map(n=>join(dirname(process.argv[2]),n)).find(p=>existsSync(p)) ?? join(dirname(process.argv[2]),'commands.mjs')) : undefined;
    const patches=overlay(tree,moduleReference(module),presetModule && moduleReference(presetModule),commands);
    if (process.argv[5]==='web-compat') {
      const picker=tree.find(row=>!row.disabled && row.name==='@deepseek-ai/dsh-host-directory-picker-auto');
      if (picker) {
        if(!picker.id) throw Error('Directory picker has no stable ID');
        patches.push({id:picker.id,name:picker.name,disabled:true}, {insert:[
          {id:'afu-directory-backend',name:'@deepseek-ai/dsh-host-directory-picker-browse'},
          {id:'afu-directory-ui',name:'@deepseek-ai/dsh-client-ui-directory-picker-browse'}
        ]});
      }
    }
    process.stdout.write(dump(patches,{schema:entryListSchema}));
  }
  catch {process.stderr.write('AFU: cannot safely locate DSH compaction scopes\n');process.exitCode=2;}
}
