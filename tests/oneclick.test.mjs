import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,mkdirSync,writeFileSync,rmSync,symlinkSync,readdirSync,readFileSync,cpSync,existsSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {createHash} from 'node:crypto';
import {spawnSync} from 'node:child_process';
import {guide} from '../packaging/install-guide.mjs';
import {verifyPack,obtainPack,packName} from '../packaging/prebuilt.mjs';
test('one-host auto selection, ambiguous selection and missing host are explicit',async()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-guide-'));const env={PATH:dir,AFU_STATE_DIR:join(dir,'state')};
 try{
  await assert.rejects(guide(['install'],env),/HOST_NOT_FOUND/);
  writeFileSync(join(dir,'claude'),'fixture',{mode:0o700});
  assert.deepEqual(await guide(['install','--no-autostart'],env),['install','claude','--no-autostart']);
  writeFileSync(join(dir,'codex'),'fixture',{mode:0o700});
  await assert.rejects(guide(['install'],env),/HOST_SELECTION_REQUIRED/);
 }finally{rmSync(dir,{recursive:true,force:true});}
});
test('packs reject corruption, mismatched builds, extra files and escaping symlinks',()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-pack-'));mkdirSync(join(dir,'payload/bin'),{recursive:true});
 const entry='payload/bin/python3',hash=createHash('sha256').update('fixture').digest('hex');
 const manifest={build:'test',kind:'runtime',platform:process.platform,arch:process.arch,files:{[entry]:hash}};
 const write=()=>writeFileSync(join(dir,'pack-manifest.json'),JSON.stringify(manifest));
 try{
  writeFileSync(join(dir,entry),'fixture');write();assert.equal(verifyPack(dir,{build:'test'},'runtime'),join(dir,'payload'));
  assert.throws(()=>verifyPack(dir,{build:'other'},'runtime'),/MISMATCH/);
  writeFileSync(join(dir,entry),'bad');assert.throws(()=>verifyPack(dir,{build:'test'},'runtime'),/INTEGRITY/);
  writeFileSync(join(dir,entry),'fixture');writeFileSync(join(dir,'payload/extra'),'bad');assert.throws(()=>verifyPack(dir,{build:'test'},'runtime'),/UNLISTED/);rmSync(join(dir,'payload/extra'));
  if(process.platform!=='win32'){
   rmSync(join(dir,entry));symlinkSync('/etc/hosts',join(dir,entry));assert.throws(()=>verifyPack(dir,{build:'test'},'runtime'),/ESCAPE/);
  }
 }finally{rmSync(dir,{recursive:true,force:true});}
});

test('failed pack download is discarded; corrupt cache recovers without deleting old files',{skip:process.platform==='win32' && 'POSIX executable npm fixture; Windows does not use prebuilt packs'},async()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-pack-fetch-'));const bin=join(dir,'bin');mkdirSync(bin);
 const fixture=join(dir,'fixture');mkdirSync(join(fixture,'payload/bin'),{recursive:true});
 const entry='payload/bin/python3';writeFileSync(join(fixture,entry),'fixture');
 writeFileSync(join(fixture,'pack-manifest.json'),JSON.stringify({build:'test',kind:'runtime',platform:process.platform,arch:process.arch,files:{[entry]:createHash('sha256').update('fixture').digest('hex')}}));
 // Executable fixture exercises the real bounded subprocess and cache transaction.
 writeFileSync(join(bin,'npm'),`#!${process.execPath}
 const fs=require('fs'),p=require('path');const dest=process.argv[process.argv.indexOf('--prefix')+1];
 fs.mkdirSync(dest,{recursive:true});fs.writeFileSync(p.join(dest,'partial'),'partial');
 if(process.env.FAIL_FETCH==='1')process.exit(1);
 fs.cpSync(process.env.FIXTURE,p.join(dest,'node_modules',process.env.PACK),{recursive:true});
 `,{mode:0o700});
 const env={PATH:bin,AFU_RUNTIME_DIR:join(dir,'cache'),FIXTURE:fixture,PACK:packName('runtime')};
 const manifest={build:'test',version:'0.1.0'};const root=join(dir,'app');mkdirSync(root);writeFileSync(join(root,'package.json'),'{}');
 try{
  await assert.rejects(obtainPack(root,manifest,'runtime',{...env,FAIL_FETCH:'1'}),/INSTALL_FAILED/);
  assert.deepEqual(readdirSync(join(dir,'cache/downloads')),[]);
  let child;const first=await obtainPack(root,manifest,'runtime',env,pid=>child=pid);assert.ok(child>0);
  assert.equal(await obtainPack(root,manifest,'runtime',{...env,PATH:'/nonexistent'}),first);
  writeFileSync(join(first,'bin/python3'),'damaged');
  const next=await obtainPack(root,manifest,'runtime',env);assert.notEqual(next,first);
  assert.equal(readFileSync(join(first,'bin/python3'),'utf8'),'damaged');
  assert.equal(readFileSync(join(next,'bin/python3'),'utf8'),'fixture');
 }finally{rmSync(dir,{recursive:true,force:true});}
});

test('runtime import failure removes only newly created repair directory',{skip:process.platform==='win32' && 'POSIX prebuilt runtime; Windows bootstraps a venv'},async()=>{
 const {prepareRuntime}=await import('../packaging/runtime.mjs');
 const dir=mkdtempSync(join(tmpdir(),'afu-import-fail-'));const bundles=join(dir,'packs'),folder=join(bundles,packName('runtime'));mkdirSync(join(folder,'payload/bin'),{recursive:true});
 const script='#!/bin/sh\nexit 1\n',files={};
 for(const n of ['python','python3']){writeFileSync(join(folder,'payload/bin',n),script,{mode:0o700});files['payload/bin/'+n]=createHash('sha256').update(script).digest('hex');}
 writeFileSync(join(folder,'pack-manifest.json'),JSON.stringify({build:'test',kind:'runtime',platform:process.platform,arch:process.arch,files}));
 const cache=join(dir,'cache');mkdirSync(join(cache,'test'),{recursive:true});writeFileSync(join(cache,'test/keep'),'old');
 try{
  await assert.rejects(prepareRuntime(dir,{build:'test',version:'0.1.0',prebuilt:true},{...process.env,AFU_BUNDLE_DIR:bundles,AFU_RUNTIME_DIR:cache}),/INSTALL_FAILED/);
  assert.deepEqual(readdirSync(cache),['test']);assert.equal(readFileSync(join(cache,'test/keep'),'utf8'),'old');
 }finally{rmSync(dir,{recursive:true,force:true});}
});

test('Linux missing user manager explains explicit manual mode without changing options', {skip:process.platform!=='linux'}, async()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-service-guide-'));
 const env={PATH:dir,AFU_STATE_DIR:join(dir,'state')};
 try{
  writeFileSync(join(dir,'codex'),'#!/bin/sh\nexit 0\n',{mode:0o700});
  writeFileSync(join(dir,'systemctl'),'#!/bin/sh\nexit 1\n',{mode:0o700});
  const args=['install','codex','--config-dir',join(dir,'config')];
  await assert.rejects(guide(args,env),e=>e.message.includes('USER_SERVICE_UNAVAILABLE')&&e.message.includes('--no-autostart')&&e.message.includes('--config-dir/--state'));
  assert.deepEqual(await guide([...args,'--no-autostart'],env),[...args,'--no-autostart']);
  assert.equal(readdirSync(dir).includes('config'),false);
 }finally{rmSync(dir,{recursive:true,force:true});}
});

test('launcher --version, update and the update loop run without preparing a runtime',()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-version-'));
 try{
  cpSync('packaging',join(dir,'bin'),{recursive:true});
  writeFileSync(join(dir,'release.json'),JSON.stringify({version:'9.8.7',build:'invalid-must-not-bootstrap'}));
  const launcher=join(dir,'bin/afu.mjs');
  const env={...process.env,AFU_STATE_DIR:join(dir,'state'),AFU_RUNTIME_DIR:join(dir,'cache')};
  for(const flag of ['--version','-v']){
   const r=spawnSync(process.execPath,[launcher,flag],{env,encoding:'utf8',timeout:10000});
   assert.equal(r.status,0,r.stderr);assert.equal(r.stdout.trim(),'9.8.7');
  }
  const help=spawnSync(process.execPath,[launcher,'--help'],{env,encoding:'utf8',timeout:10000});
  assert.match(help.stdout,/afuctx 9\.8\.7/);assert.match(help.stdout,/dashboard/);assert.match(help.stdout,/update/);
  const none=spawnSync(process.execPath,[launcher,'update'],{env,encoding:'utf8',timeout:10000});
  assert.equal(none.status,1);assert.match(none.stderr,/nothing installed to update/);
  // Every recorded integration is upgraded, with the config dir / home / profile it was installed with.
  mkdirSync(join(dir,'state/integrations'),{recursive:true});mkdirSync(join(dir,'state/native/codex-x'),{recursive:true});
  writeFileSync(join(dir,'state/integrations/codex-x.json'),JSON.stringify({location:'codex-x'}));
  writeFileSync(join(dir,'state/native/codex-x/install.json'),JSON.stringify({host:'codex',version:'0.1.0',directory:join(dir,'codex-home')}));
  writeFileSync(join(dir,'state/integrations/dsh.json'),JSON.stringify({host:'dsh',version:'0.1.0',autoload:{web:{manifest:join(dir,'dsh-home/profiles/web/package.json')}}}));
  const run=spawnSync(process.execPath,[launcher,'update'],{env:{...env,PATH:''},encoding:'utf8',timeout:20000});
  assert.match(run.stderr,/updating codex: 0\.1\.0 -> 9\.8\.7/);
  assert.match(run.stderr,/updating dsh \(profile web\): 0\.1\.0 -> 9\.8\.7/);
  assert.equal(existsSync(join(dir,'cache')),false);
 }finally{rmSync(dir,{recursive:true,force:true})}
});
