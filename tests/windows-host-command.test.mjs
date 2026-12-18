import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,mkdirSync,writeFileSync,rmSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {spawnSync} from 'node:child_process';
import {hostCommand} from '../packaging/install-guide.mjs';

test('Windows removed-host routing preserves long and shell-sensitive arguments', {skip:process.platform!=='win32'},()=>{
 const root=mkdtempSync(join(tmpdir(),'afu-host-'));
 try{
  const bin=join(root,'node_modules','.bin'),pkg=join(root,'node_modules','@deepseek-ai','dsh');
  mkdirSync(bin,{recursive:true});mkdirSync(pkg,{recursive:true});
  writeFileSync(join(bin,'dsh.cmd'),'@exit /b 99');
  writeFileSync(join(pkg,'package.json'),JSON.stringify({name:'@deepseek-ai/dsh',bin:{dsh:'cli.js'}}));
  writeFileSync(join(pkg,'cli.js'),'process.stdout.write(JSON.stringify(process.argv.slice(2)))');
  const [exe,...prefix]=hostCommand('dsh',{PATH:bin});
  const args=['x'.repeat(12000),'中文 %PATH% & | >'];
  const result=spawnSync(exe,[...prefix,...args],{encoding:'utf8',shell:false});
  assert.equal(result.status,0);assert.deepEqual(JSON.parse(result.stdout),args);
  writeFileSync(join(root,'outside.js'),'');
  writeFileSync(join(pkg,'package.json'),JSON.stringify({name:'@deepseek-ai/dsh',bin:{dsh:'../../../outside.js'}}));
  assert.throws(()=>hostCommand('dsh',{PATH:bin}),/INVALID_HOST_ENTRY/);
 }finally{rmSync(root,{recursive:true,force:true});}
});

test('POSIX host routing stays native',()=>{
 assert.deepEqual(hostCommand('pi',{},'linux'),['pi']);
 assert.deepEqual(hostCommand('dsh',{},'darwin'),['dsh']);
});
