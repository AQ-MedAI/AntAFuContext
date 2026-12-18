import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,mkdirSync,writeFileSync,existsSync,rmSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {spawn} from 'node:child_process';
import {recoverLock,runtimeReady,prepareRuntime,importProbeSucceeded} from '../packaging/runtime.mjs';
test('Windows import timeout preserves cache instead of starting repair',()=>{
 assert.throws(()=>importProbeSucceeded({status:null,error:{code:'ETIMEDOUT'}},'win32'),/existing cache preserved/);
 assert.equal(importProbeSucceeded({status:1},'win32'),false);
 assert.equal(importProbeSucceeded({status:0},'win32'),true);
 for(const platform of ['linux','darwin'])assert.equal(importProbeSucceeded({status:null,error:{code:'ETIMEDOUT'}},platform),false);
});
async function deadPid(){const c=spawn(process.execPath,['-e','']);await new Promise(r=>c.once('exit',r));return c.pid;}
test('bootstrap recovers dead owner and abandoned ownership gap, protects living owner/installer',async()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-lock-check-'));const lock=join(dir,'lock');const dead=await deadPid();
 const make=owner=>{mkdirSync(lock);if(owner)writeFileSync(join(lock,'owner.json'),JSON.stringify(owner));};
 try{
  make({pid:process.pid});assert.equal(recoverLock(lock),false);assert.ok(existsSync(lock));rmSync(lock,{recursive:true});
  make({pid:dead,childPid:process.pid});assert.equal(recoverLock(lock),false);rmSync(lock,{recursive:true});
  make({pid:dead});assert.equal(recoverLock(lock),true);assert.equal(existsSync(lock),false);
  make();assert.equal(recoverLock(lock),false);assert.equal(recoverLock(lock,Date.now()+181000),true);
 }finally{rmSync(dir,{recursive:true,force:true});}
});
test('ready marker alone does not validate a damaged interpreter',()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-ready-check-'));
 try{writeFileSync(join(dir,'afu-ready.json'),JSON.stringify({build:'fixture'}));assert.equal(runtimeReady(dir,'fixture'),false);}finally{rmSync(dir,{recursive:true,force:true});}
});
test('real damaged cache repairs once under concurrent startup, preserves old files and reuses repair', {skip:!process.env.AFU_TEST_PACKAGE,timeout:120000},async()=>{
 const root=process.env.AFU_TEST_PACKAGE;const {readFileSync}=await import('node:fs');
 const manifest=JSON.parse(readFileSync(join(root,'release.json')));const dir=mkdtempSync(join(tmpdir(),'afu-repair-check-'));const original=join(dir,manifest.build);
 mkdirSync(original);writeFileSync(join(original,'afu-ready.json'),JSON.stringify({build:manifest.build}));writeFileSync(join(original,'preserve'),'old session file');
 const env={...process.env,AFU_RUNTIME_DIR:dir};
 try{
  const paths=await Promise.all([prepareRuntime(root,manifest,env),prepareRuntime(root,manifest,env)]);
  assert.equal(paths[0],paths[1]);assert.notEqual(paths[0],original);assert.equal(readFileSync(join(original,'preserve'),'utf8'),'old session file');
  assert.equal(await prepareRuntime(root,manifest,env),paths[0]);assert.ok(runtimeReady(paths[0],manifest.build));
 }finally{rmSync(dir,{recursive:true,force:true});}
});
