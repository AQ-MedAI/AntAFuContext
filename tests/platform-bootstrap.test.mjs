import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,mkdirSync,writeFileSync,readFileSync,rmSync,existsSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {preparePlatform} from '../packaging/platform.mjs';
test('native commands never install host dependencies',async()=>{
 for(const args of [['install','claude'],['install','codex'],['status'],['remove','pi'],['ui']])
  assert.equal(await preparePlatform('/does-not-exist',{build:'fixture'},args),'/does-not-exist');
});
test('platform generations install once and repair without overwriting active files',async()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-platform-'));
 const root=join(dir,'package'),base=join(dir,'cache');mkdirSync(root);
 for(const name of ['src/afu_host_integrations','scripts'])mkdirSync(join(root,name),{recursive:true});
 for(const host of ['pi','dsh']){
  mkdirSync(join(root,'src/afu_host_integrations',host,'dist'),{recursive:true});writeFileSync(join(root,'src/afu_host_integrations',host,'dist/index.js'),'export const fixture=true;');
  mkdirSync(join(root,'platform-locks',host),{recursive:true});
  writeFileSync(join(root,'platform-locks',host,'package.json'),JSON.stringify({name:'fixture',version:'1.0.0',type:'module',dependencies:{}}));
  writeFileSync(join(root,'platform-locks',host,'package-lock.json'),JSON.stringify({name:'fixture',version:'1.0.0',lockfileVersion:3,packages:{'':{name:'fixture',version:'1.0.0',dependencies:{}}}}));
 }
 writeFileSync(join(root,'release.json'),'{}');
 writeFileSync(join(root,'platform-dependencies.json'),JSON.stringify({pi:{},dsh:{}}));
 // A user-supplied path need not be normalized. Reusing it must not truncate
 // the generation name stored in the location pointer.
 const env={...process.env,AFU_RUNTIME_DIR:process.platform==='win32'?base+'/../cache/':base};
 try{
  const paths=await Promise.all([preparePlatform(root,{build:'fixture'},['install','pi'],env),preparePlatform(root,{build:'fixture'},['install','pi'],env)]);
  assert.equal(paths[0],paths[1]);assert.ok(!existsSync(join(base,'fixture-dsh.location.json')));
  writeFileSync(join(paths[0],'keep'),'live session');rmSync(join(paths[0],'src/afu_host_integrations/pi/dist/index.js'));
  const repaired=await preparePlatform(root,{build:'fixture'},['pi'],env);
  assert.notEqual(repaired,paths[0]);assert.equal(readFileSync(join(paths[0],'keep'),'utf8'),'live session');
 }finally{rmSync(dir,{recursive:true,force:true});}
});
