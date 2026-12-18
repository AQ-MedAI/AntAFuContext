import test from 'node:test';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {runInstall} from '../packaging/install-process.mjs';
test('installer deadline terminates only its own process group',async()=>{
 const unrelated=spawn(process.execPath,['-e','setInterval(()=>{},1000)']);let pid;
 try{
  await assert.rejects(runInstall(process.execPath,['-e','setInterval(()=>{},1000)'],{...process.env,AFU_INSTALL_TIMEOUT_MS:'100'},p=>pid=p),/INSTALL_TIMEOUT/);
  assert.throws(()=>process.kill(pid,0),{code:'ESRCH'});
  process.kill(unrelated.pid,0);
 }finally{unrelated.kill();await new Promise(r=>unrelated.once('exit',r));}
});
test('missing installer is a bounded classified error',async()=>{
 await assert.rejects(runInstall('/afu-missing-binary',[],process.env),/INSTALL_EXECUTABLE_UNAVAILABLE/);
});
