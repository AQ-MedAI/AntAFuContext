import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,mkdirSync,writeFileSync,cpSync,rmSync,existsSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join,resolve} from 'node:path';
import {spawnSync} from 'node:child_process';
test('removed hosts launch without Python/npm/cache and preserve host arguments',{skip:process.platform==='win32' && 'POSIX shell host fixture'},()=>{
 const dir=mkdtempSync(join(tmpdir(),'afu-removed-'));
 try{
  cpSync('packaging',join(dir,'bin'),{recursive:true});writeFileSync(join(dir,'release.json'),JSON.stringify({build:'invalid-must-not-bootstrap'}));
  mkdirSync(join(dir,'state/integrations'),{recursive:true});mkdirSync(join(dir,'hosts'));
  for(const host of ['pi','dsh']){
   writeFileSync(join(dir,'state/integrations',host+'.json'),'{"removed":true}');
   writeFileSync(join(dir,'hosts',host),'#!/bin/sh\nprintf "%s\\n" "$@"\n',{mode:0o700});
   const result=spawnSync(process.execPath,[join(dir,'bin/afu.mjs'),host,'--','--help','hello;not-a-shell-command'],{env:{...process.env,PATH:join(dir,'hosts'),AFU_STATE_DIR:join(dir,'state'),AFU_RUNTIME_DIR:join(dir,'cache')},encoding:'utf8',timeout:5000});
   assert.equal(result.status,0,result.stderr);assert.equal(result.stdout.trim(),'--help\nhello;not-a-shell-command');assert.equal(existsSync(join(dir,'cache')),false);
  }
 }finally{rmSync(dir,{recursive:true,force:true});}
});
