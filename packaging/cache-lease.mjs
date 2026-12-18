import {mkdirSync,writeFileSync,rmSync} from 'node:fs';
import {join} from 'node:path';
import {homedir} from 'node:os';
import {randomUUID,createHash} from 'node:crypto';
import {recoverLock} from './runtime.mjs';
export async function holdCache(build,env=process.env){
 if(!/^[a-f0-9]{64}$/.test(build))throw Error('Invalid build identity');
 const base=env.AFU_RUNTIME_DIR??join(homedir(),'.local/share/afu-context/runtimes');
 mkdirSync(base,{recursive:true,mode:0o700});
 const guard=join(base,'.gc-lock');const end=Date.now()+10000;
 while(true){try{mkdirSync(guard);writeFileSync(join(guard,'owner.json'),JSON.stringify({pid:process.pid}));break;}catch(e){if(e.code!=='EEXIST')throw e;recoverLock(guard);if(Date.now()>end)throw Error('CACHE_GC_BUSY');await new Promise(r=>setTimeout(r,50));}}
 const file=join(base,'.clients',randomUUID()+'.json');
 const state=env.AFU_STATE_DIR??join(homedir(),'.local/share/afu-context');
 try{mkdirSync(join(base,'.owners'),{recursive:true,mode:0o700});writeFileSync(join(base,'.owners',createHash('sha256').update(state).digest('hex')+'.json'),JSON.stringify({state}),{mode:0o600});mkdirSync(join(base,'.clients'),{recursive:true,mode:0o700});writeFileSync(file,JSON.stringify({pid:process.pid,build}),{mode:0o600});}finally{rmSync(guard,{recursive:true,force:true});}
 const release=()=>rmSync(file,{force:true});process.once('exit',release);return release;
}
