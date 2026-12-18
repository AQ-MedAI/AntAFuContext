import {spawnSync} from 'node:child_process';
import {accessSync,statSync,constants,mkdirSync,rmSync,mkdtempSync,readFileSync,realpathSync} from 'node:fs';
import {join,delimiter,resolve,dirname,relative,isAbsolute} from 'node:path';
import {homedir} from 'node:os';
import {createInterface} from 'node:readline/promises';
export function hostCommand(host,env=process.env,platform=process.platform){
 if(platform!=='win32')return [host];
 const packages={pi:'@earendil-works/pi-coding-agent',dsh:'@deepseek-ai/dsh'};
 if(!packages[host])return [host];
 for(const dir of (env.PATH??env.Path??'').split(delimiter)){
  for(const ext of ['.exe','.cmd','.bat']){
   const binary=join(dir,host+ext);
   try{if(!statSync(binary).isFile())continue;}catch{continue;}
   if(ext==='.exe')return [binary];
   const folder=dirname(realpathSync(binary));
   for(const base of [join(folder,'node_modules',packages[host]),join(folder,'..',packages[host])]){
    let data;try{data=JSON.parse(readFileSync(join(base,'package.json'),'utf8'));}catch(e){if(e.code==='ENOENT')continue;throw e;}
    const entry=typeof data.bin==='string'?data.bin:data.bin?.[host];
    if(data.name!==packages[host]||typeof entry!=='string')continue;
    const target=realpathSync(resolve(base,entry)),path=relative(realpathSync(base),target);
    if(path==='..'||path.startsWith('..\\')||path.startsWith('../')||isAbsolute(path)||!statSync(target).isFile())throw Error('INVALID_HOST_ENTRY');
    return [process.execPath,target];
   }
   throw Error('HOST_NPM_ENTRY_UNAVAILABLE');
  }
 }
 throw Error('HOST_EXECUTABLE_UNAVAILABLE');
}
export function hostAvailable(host,env=process.env){
 return (env.PATH??env.Path??'').split(delimiter).some(dir=>['',...(process.platform==='win32'?['.exe','.cmd']:[])].some(ext=>{try{accessSync(join(dir,host+ext),constants.X_OK);return statSync(join(dir,host+ext)).isFile();}catch{return false;}}));
}
export async function guide(args,env=process.env){
 if(args[0]!=='install'&&args[0]!=='upgrade')return args;
 const hosts=['claude','codex','pi','dsh'];let host=hosts.includes(args[1])?args[1]:null;
 if(!host){
  const available=hosts.filter(h=>hostAvailable(h,env));
  if(!available.length)throw Error('HOST_NOT_FOUND: install and sign into your host first');
  if(available.length===1)host=available[0];
  else{
   if(!process.stdin.isTTY)throw Error('HOST_SELECTION_REQUIRED: use install '+available.join('|'));
   const input=createInterface({input:process.stdin,output:process.stderr});
   try{console.error(available.map((h,i)=>`${i+1}. ${h}`).join('\n'));host=available[Number(await input.question('Select host: '))-1];}finally{input.close();}
   if(!host)throw Error('INVALID_HOST_SELECTION');
  }
  args=[args[0],host,...args.slice(1)];
 }
 if(!hostAvailable(host,env))throw Error('HOST_NOT_FOUND: '+host);
 const at=args.indexOf('--state');const state=at>=0?resolve(args[at+1]):env.AFU_STATE_DIR??join(homedir(),'.local/share/afu-context');
 mkdirSync(state,{recursive:true,mode:0o700});const check=mkdtempSync(join(state,'.write-check-'));rmSync(check,{recursive:true});
 if(['claude','codex'].includes(host)&&!args.includes('--no-autostart')){
  const probe=process.platform==='linux'?['systemctl',['--user','show-environment']]:process.platform==='darwin'?['launchctl',['print',`gui/${process.getuid()}`]]:null;
  if(probe&&spawnSync(probe[0],probe[1],{env,stdio:'ignore',timeout:5000}).status!==0)throw Error(process.platform==='linux' ? `USER_SERVICE_UNAVAILABLE: no host settings changed. Enable your systemd user service, or rerun the same command with --no-autostart (example: afu ${args[0]} ${host} --no-autostart). Keep your existing --config-dir/--state and other options. Manual mode starts the gateway now but does not register login/reboot recovery; rerun it after reboot before using the host.` : 'USER_SERVICE_UNAVAILABLE: no host settings changed; enable your user service manager first');
 }
 console.error(`AFU: preflight passed for ${host}; preparing private runtime`);
 return args;
}
