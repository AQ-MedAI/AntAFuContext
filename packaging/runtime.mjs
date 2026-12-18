import {obtainPack} from './prebuilt.mjs';
import {cpSync} from 'node:fs';
import {runInstall} from './install-process.mjs';
/** Isolated, recoverable bootstrap. Never touches host integrations. */
import {spawnSync} from 'node:child_process';
import {existsSync,mkdirSync,readFileSync,writeFileSync,rmSync,statSync,renameSync} from 'node:fs';
import {join,resolve,dirname,basename} from 'node:path';
import {homedir} from 'node:os';
import {randomUUID} from 'node:crypto';
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const read=p=>{try{return JSON.parse(readFileSync(p,'utf8'));}catch{return null;}};
const alive=pid=>{if(!Number.isSafeInteger(pid)||pid<=0)return false;try{process.kill(pid,0);return true;}catch(e){return e.code!=='ESRCH';}};
export function recoverLock(lock, now=Date.now()) {
  // Serialize recovery contenders inside the old lock. Never steal a living owner.
  const guard=join(lock,'recover');
  let age;
  try{age=now-(statSync(lock).birthtimeMs || statSync(lock).mtimeMs);}catch{return false;}
  try{mkdirSync(guard);writeFileSync(join(guard,'owner.json'),JSON.stringify({pid:process.pid}));}
  catch{
    try {
      const reaper=read(join(guard,'owner.json'));
      if(reaper ? !alive(reaper.pid) : now-statSync(guard).mtimeMs>180000)rmSync(guard,{recursive:true,force:true});
    } catch {}
    return false;
  }
  let moved=false;
  try{
    const owner=read(join(lock,'owner.json'));
    if(owner && (alive(owner.pid)||alive(owner.childPid)))return false;
    // Missing/partial ownership may be a just-created lock, not a crashed install.
    if(!owner && age<180000)return false;
    const tomb=lock+'.abandoned-'+randomUUID();
    renameSync(lock,tomb);moved=true;rmSync(tomb,{recursive:true,force:true});return true;
  }catch{return false;}finally{if(!moved)rmSync(guard,{recursive:true,force:true});}
}
export function importProbeSucceeded(result,platform=process.platform){
  if(platform==='win32'&&result.error?.code==='ETIMEDOUT')throw Error('IMPORT_CHECK_TIMED_OUT: existing cache preserved; retry when the machine is less busy');
  return result.status===0;
}
export function runtimeReady(location, build) {
  const marker=read(join(location,'afu-ready.json'));
  const python=join(location,process.platform==='win32'?'Scripts/python.exe':'bin/python');
  if(marker?.build!==build || !existsSync(python))return false;
  // A surviving marker is not proof that imports and the interpreter still work.
  return importProbeSucceeded(spawnSync(python,['-c','import afu_context.local_cli, aiohttp, tiktoken'],{stdio:'ignore',timeout:process.platform==='win32'?30000:10000}));
}
export async function prepareRuntime(root,manifest,env=process.env) {
  const base=env.AFU_RUNTIME_DIR ?? join(homedir(),'.local/share/afu-context/runtimes');
  const location=join(base,manifest.build), lock=location+'.lock';
  const token=randomUUID();
  const current=()=>{
    const pointer=read(join(base,manifest.build+'.location.json'))?.location;
    // a cache pointer may select only this build's sibling repair directories.
    if(typeof pointer==='string' && dirname(resolve(pointer))===resolve(base) && basename(pointer).startsWith(manifest.build+'-repair-'))return pointer;
    return location;
  };
  mkdirSync(base,{recursive:true,mode:0o700});
  if(runtimeReady(current(),manifest.build))return current();
  const deadline=Date.now()+180000;
  while(true){
    try{mkdirSync(lock,{mode:0o700});writeFileSync(join(lock,'owner.json'),JSON.stringify({pid:process.pid,token}),{mode:0o600});break;}
    catch(e){if(e.code!=='EEXIST')throw e;}
    recoverLock(lock);
    if(runtimeReady(current(),manifest.build))return current();
    if(Date.now()>deadline)throw Error('Runtime installation is still owned by another process: '+lock);
    await sleep(300);
  }
  const owns=()=>read(join(lock,'owner.json'))?.token===token;
  const run=async(command,args)=>{
    if(!owns())throw Error('Runtime installation ownership changed');
    try{await runInstall(command,args,env,pid=>writeFileSync(join(lock,'owner.json'),JSON.stringify({pid:process.pid,childPid:pid,token}),{mode:0o600}));}
    finally{if(owns())writeFileSync(join(lock,'owner.json'),JSON.stringify({pid:process.pid,token}),{mode:0o600});}
  };
  let createdTarget;
  try{
    if(runtimeReady(current(),manifest.build))return current();
    if(manifest.prebuilt && process.platform!=='win32'){
      const payload=await obtainPack(root,manifest,'runtime',env,pid=>writeFileSync(join(lock,'owner.json'),JSON.stringify({pid:process.pid,childPid:pid,token}),{mode:0o600}));
      const target=existsSync(location)?location+'-repair-'+randomUUID():location;
      createdTarget=target;
      cpSync(payload,target,{recursive:true,verbatimSymlinks:true});
      const python=join(target,'bin/python');
      await run(python,['-c','import afu_context.local_cli, aiohttp, tiktoken']);
      writeFileSync(join(target,'afu-release.json'),JSON.stringify(manifest),{mode:0o600});
      writeFileSync(join(target,'afu-ready.json'),JSON.stringify({build:manifest.build,cache_protocol:1}),{mode:0o600});
      if(target!==location){const pointer=join(base,manifest.build+'.location.json'),temp=pointer+'.'+token;writeFileSync(temp,JSON.stringify({location:target}),{mode:0o600});renameSync(temp,pointer);}
      return target;
    }
    const choices=env.AFU_PYTHON ? [[env.AFU_PYTHON,[]]] : process.platform==='win32' ? [['py',['-3']],['python',[]]] : [['python3',[]],['python',[]]];
    const selected=choices.find(([cmd,args])=>spawnSync(cmd,[...args,'-c','import sys;sys.exit(sys.version_info<(3,11))'],{stdio:'ignore',timeout:10000}).status===0);
    if(!selected)throw Error('Python 3.11+ is required. Install it or set AFU_PYTHON.');
    // Keep a damaged environment at its old path so existing processes/files are not removed.
    // New preparation uses a fresh directory; the venv must be created at its final path.
    let target=location;
    if(existsSync(location))target=location+'-repair-'+randomUUID();
    const python=join(target,process.platform==='win32'?'Scripts/python.exe':'bin/python');
    createdTarget=target;
    await run(selected[0],[...selected[1],'-m','venv',target]);
    const inputs=['-c',join(root,'python/constraints.txt'),join(root,'python',manifest.wheel)];
    if(spawnSync('uv',['--version'],{stdio:'ignore',timeout:10000}).status===0)await run('uv',['pip','install','--python',python,...inputs]);
    else await run(python,['-m','pip','install','--disable-pip-version-check',...inputs]);
    await run(python,['-c','import afu_context.local_cli, aiohttp, tiktoken']);
    writeFileSync(join(target,'afu-release.json'),JSON.stringify(manifest),{mode:0o600});
    writeFileSync(join(target,'afu-ready.json'),JSON.stringify({build:manifest.build,cache_protocol:1}),{mode:0o600});
    if(target!==location){
      const pointer=join(base,manifest.build+'.location.json');
      const temporary=pointer+'.'+token;
      writeFileSync(temporary,JSON.stringify({location:target}),{mode:0o600});renameSync(temporary,pointer);
    }
    return target;
  }catch(error){
    if(owns()&&createdTarget)rmSync(createdTarget,{recursive:true,force:true});
    throw error;
  }finally{if(owns())rmSync(lock,{recursive:true,force:true});}
}
