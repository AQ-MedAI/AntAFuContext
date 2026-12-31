import test from 'node:test';import assert from 'node:assert/strict';
import {overlay,moduleReference} from '../scripts/dsh-overlay.mjs';
import {applyEntryPatches} from '@deepseek-ai/cordis-plugin-include';
const basic={id:'basic',name:'@deepseek-ai/dsh-compaction-basic',config:{auto:true},isolate:{compaction:'scope'}};
test('overlay preserves top-level and nested native scopes without mutating originals',()=>{
 for(const nested of [false,true]){
  const tree=nested?[{id:'agent',group:true,config:[basic]}]:[basic];
  const patches=overlay(tree,'/fixture/adapter.js');const warnings=[];
  const result=applyEntryPatches(tree,patches,(x)=>warnings.push(x));const rows=nested?result[0].config:result;
  assert.deepEqual(warnings,[]);assert.equal(rows[0].disabled,true);assert.equal(rows[1].name,'/fixture/adapter.js');
  assert.deepEqual(rows[1].isolate,basic.isolate);assert.equal(basic.disabled,undefined);
 }
});
test('unknown, duplicate and anonymous scopes do not silently claim activation',()=>{
 assert.throws(()=>overlay([],'a'));assert.throws(()=>overlay([basic,basic],'a'));
 assert.throws(()=>overlay([{group:true,config:[basic]}],'a'));
});
test('Web overlay replaces preset service without activating disabled global compaction',()=>{
 const tree=[{...basic,disabled:true},{id:'presets',name:'@deepseek-ai/dsh-agent-presets',config:{default:'standard',includeUserRoot:true}}];
 const patched=applyEntryPatches(tree,overlay(tree,'/adapter.js','/presets.mjs'));
 assert.equal(patched[0].disabled,true);assert.equal(patched[1].disabled,true);
 assert.equal(patched[2].name,'/presets.mjs');assert.equal(patched[2].config.default,'standard');
 assert.equal(tree[1].disabled,undefined);
});

test('Windows absolute module paths become encoded file URLs',()=>{
 const original='C:\\测试 空格\\adapter.js';
 if(process.platform==='win32') {
  assert.equal(moduleReference(original), 'file:///C:/%E6%B5%8B%E8%AF%95%20%E7%A9%BA%E6%A0%BC/adapter.js');
 } else assert.equal(moduleReference(original),original);
 assert.equal(moduleReference('@scope/plugin'),'@scope/plugin');
 assert.equal(moduleReference('file:///C:/adapter.js'),'file:///C:/adapter.js');
});

test('the overlay CLI shims a source adapter onto the host engine, and leaves an installed provider.mjs alone', async () => {
 const {execFileSync}=await import('node:child_process');
 const {mkdtempSync,writeFileSync,readFileSync,existsSync,rmSync,realpathSync}=await import('node:fs');
 const {join}=await import('node:path');
 const {tmpdir}=await import('node:os');
 const {dump}=await import('js-yaml');
 const {fileURLToPath}=await import('node:url');
 const script=fileURLToPath(new URL('../scripts/dsh-overlay.mjs',import.meta.url));
 const host=realpathSync(process.execPath);  // any real file: createRequire only needs a path
 const tree=dump([basic]);
 const dir=mkdtempSync(join(tmpdir(),'afu-overlay-'));
 try {
  // Launcher: the source adapter gets a provider.mjs shim beside presets.mjs.
  const adapter=join(dir,'index.js'); writeFileSync(adapter,'export default class {}\n');
  const scratch=join(dir,'scratch'); (await import('node:fs')).mkdirSync(scratch);
  const out=execFileSync(process.execPath,[script,adapter,scratch,host,'default'],{input:tree}).toString();
  assert.ok(existsSync(join(scratch,'provider.mjs')));
  assert.match(readFileSync(join(scratch,'provider.mjs'),'utf8'),/__afuDshHost/);
  assert.match(out,/scratch\/provider\.mjs/);
  // Installed bundle (host-autoload): its own provider.mjs is the module and is never rewritten.
  const bundle=join(dir,'bundle'); (await import('node:fs')).mkdirSync(bundle);
  const provider=join(bundle,'provider.mjs'); writeFileSync(provider,'// Managed by AFU file:///x\nexport default 1;\n');
  const out2=execFileSync(process.execPath,[script,provider,bundle,host,'default'],{input:tree}).toString();
  assert.equal(readFileSync(provider,'utf8'),'// Managed by AFU file:///x\nexport default 1;\n');
  assert.match(out2,/bundle\/provider\.mjs/);
 } finally { rmSync(dir,{recursive:true,force:true}); }
});
