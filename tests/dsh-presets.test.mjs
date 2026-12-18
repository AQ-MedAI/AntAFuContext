import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,readFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {presetAdapter} from '../scripts/dsh-presets.mjs';
import {load} from 'js-yaml';

test('preset snapshot keeps realms/assets, coalesces concurrent mounts and leaves source unchanged',async()=>{
 const root=await mkdtemp(join(tmpdir(),'afu-preset-test-'));
 try {
  const original=join(root,'agent.cordis.yml');
  const source='- id: scoped\n  name: cordis:group\n  group: true\n  isolate: {compaction: true}\n  config:\n    - id: basic\n      name: "@deepseek-ai/dsh-compaction-basic"\n';
  await writeFile(original,source);await writeFile(join(root,'asset.txt'),'keep');
  const scratch=await mkdtemp(join(tmpdir(),'afu-preset-output-'));
  try {
   class Native {async resolveMountable(){return {id:'standard',path:original,trust:'system'};}}
   const Adapter=presetAdapter(Native,'/adapter.js',scratch);const instance=new Adapter();
   const [a,b]=await Promise.all([instance.resolveMountable(),instance.resolveMountable()]);
   assert.equal(a.path,b.path);assert.notEqual(a.path,original);
   assert.equal(await readFile(original,'utf8'),source);
   const tree=load(await readFile(a.path,'utf8'));
   assert.equal(tree[0].isolate.compaction,true);assert.equal(tree[0].config[0].disabled,true);
   assert.equal(tree[0].config[1].name,'/adapter.js');
   assert.equal(await readFile(join(a.path,'..','asset.txt'),'utf8'),'keep');
   await writeFile(original,source.replace('id: basic','id: other'));
   assert.notEqual((await instance.resolveMountable()).path,a.path);
  }finally{await rm(scratch,{recursive:true,force:true});}
 }finally{await rm(root,{recursive:true,force:true});}
});
test('custom compaction and original native errors remain native',async()=>{
 class Broken {async resolveMountable(){throw Error('broken native preset');}}
 await assert.rejects(new (presetAdapter(Broken,'/a','/tmp'))().resolveMountable(),/broken native preset/);
});
test('snapshot does not follow a composition symlink when writing; failures fall back',async()=>{
 const {symlink,mkdir}=await import('node:fs/promises');
 const root=await mkdtemp(join(tmpdir(),'afu-preset-link-'));
 try {
  const original=join(root,'original.yml'),presetDir=join(root,'preset'),scratch=join(root,'scratch');
  await mkdir(presetDir);await mkdir(scratch);
  const source='- id: basic\n  name: "@deepseek-ai/dsh-compaction-basic"\n';
  await writeFile(original,source);await symlink(original,join(presetDir,'agent.cordis.yml'));
  const preset={id:'user',path:join(presetDir,'agent.cordis.yml'),trust:'user'};
  let warnings=0;
  class Native {ctx={logger:{warn(){warnings++;}}};async resolveMountable(){return preset;}}
  const Adapter=presetAdapter(Native,'/adapter.js',scratch);
  assert.notEqual((await new Adapter().resolveMountable()).path,preset.path);
  assert.equal(await readFile(original,'utf8'),source);
  const Broken=presetAdapter(Native,'/adapter.js',join(root,'missing'));
  assert.equal(await new Broken().resolveMountable(),preset);assert.equal(warnings,1);
  await writeFile(original,'- id: custom\n  name: custom-compaction\n');
  assert.equal(await new Adapter().resolveMountable(),preset);
 } finally {await rm(root,{recursive:true,force:true});}
});
