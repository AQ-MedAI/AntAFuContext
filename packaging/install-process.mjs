/** Bounded child lifetime, restricted to the process group created by this call. */
import {spawn} from 'node:child_process';
export function runInstall(command,args,env=process.env,onChild=()=>{}){
 const ms=Number(env.AFU_INSTALL_TIMEOUT_MS??180000);
 if(!Number.isFinite(ms)||ms<1||ms>600000)throw Error('INVALID_INSTALL_TIMEOUT');
 return new Promise((resolve,reject)=>{
  const child=spawn(command,args,{env,stdio:['inherit',2,2],shell:false,detached:process.platform!=='win32'});
  let reason=null,killTimer;
  const signal=s=>{if(!child.pid||child.exitCode!==null)return;try{process.platform==='win32'?child.kill(s):process.kill(-child.pid,s);}catch(e){if(e.code!=='ESRCH')throw e;}};
  const cancel=code=>{if(reason)return;reason=code;signal('SIGTERM');killTimer=setTimeout(()=>signal('SIGKILL'),2000);};
  const interrupted=()=>cancel('INSTALL_INTERRUPTED');
  const timer=setTimeout(()=>cancel('INSTALL_TIMEOUT'),ms);
  process.on('SIGINT',interrupted);process.on('SIGTERM',interrupted);
  const cleanup=()=>{clearTimeout(timer);clearTimeout(killTimer);process.off('SIGINT',interrupted);process.off('SIGTERM',interrupted);};
  child.once('error',()=>{cleanup();reject(Error('INSTALL_EXECUTABLE_UNAVAILABLE'));});
  child.once('exit',code=>{cleanup();code===0&&!reason?resolve():reject(Error(reason??'INSTALL_FAILED_CHECK_DOWNLOAD_LOG'));});
  try{if(child.pid)onChild(child.pid);}catch{cancel('INSTALL_OWNERSHIP_LOST');}
 });
}
