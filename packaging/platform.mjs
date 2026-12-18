import {obtainPack} from './prebuilt.mjs';
import {runInstall} from './install-process.mjs';
/** Host-only dependencies live outside the installed npm package. */
import {mkdirSync,readFileSync,writeFileSync,existsSync,rmSync,cpSync,renameSync,realpathSync} from 'node:fs';
import {join,dirname,delimiter,basename} from 'node:path';
import {homedir} from 'node:os';

import {spawnSync} from 'node:child_process';
import {pathToFileURL} from 'node:url';
import {randomUUID} from 'node:crypto';
import {recoverLock,importProbeSucceeded} from './runtime.mjs';
const read=p=>{try{return JSON.parse(readFileSync(p,'utf8'));}catch{return null;}};
export function npmInvocation(env=process.env,platform=process.platform){
  if(platform!=='win32')return ['npm',[]];
  const candidates=[join(dirname(process.execPath),'node_modules/npm/bin/npm-cli.js'),
    ...String(env.PATH??env.Path??'').split(delimiter).map(p=>join(p,'node_modules/npm/bin/npm-cli.js'))];
  const cli=candidates.find(p=>existsSync(p));
  if(!cli)throw Error('Cannot locate npm-cli.js; install Node.js with npm');
  return [process.execPath,[cli]];
}
export async function preparePlatform(root,manifest,args,env=process.env){
  const host=['install','upgrade'].includes(args[0])?args[1]:args[0];
  if(!['pi','dsh'].includes(host))return root;
  const dependencies=read(join(root,'platform-dependencies.json'))?.[host];
  if(!dependencies)throw Error('Missing platform dependency manifest');
  const base=env.AFU_RUNTIME_DIR??join(homedir(),'.local/share/afu-context/runtimes');
  const canonical=join(base,manifest.build+'-'+host),pointer=canonical+'.location.json',lock=canonical+'.lock',token=randomUUID();
  let target=canonical;
  const refresh=()=>{const name=read(pointer)?.name;target=typeof name==='string'&&name.startsWith(manifest.build+'-'+host)&&!/[\\/]/.test(name)?join(base,name):canonical;};
  refresh();
  const ready=()=>read(join(target,'platform-ready.json'))?.build===manifest.build && Object.keys(dependencies).every(name=>existsSync(join(target,'node_modules',name,'package.json'))) && importProbeSucceeded(spawnSync(process.execPath,['--input-type=module','-e','await import(process.argv[1])',pathToFileURL(join(target,'src/afu_host_integrations',host,'dist/index.js')).href],{env,stdio:'ignore',timeout:process.platform==='win32'?30000:10000}));
  mkdirSync(base,{recursive:true,mode:0o700});
  const deadline=Date.now()+180000;
  while(true){
    refresh();if(ready())return target;
    try{mkdirSync(lock);writeFileSync(join(lock,'owner.json'),JSON.stringify({pid:process.pid,token}));break;}
    catch(e){if(e.code!=='EEXIST')throw e;}
    recoverLock(lock);if(Date.now()>deadline)throw Error('Platform installation still pending');
    await new Promise(r=>setTimeout(r,300));
  }
  const owns=()=>read(join(lock,'owner.json'))?.token===token;
  if(!owns())return target;
  let createdTarget;
  try{
    refresh();if(ready())return target;
    // Never repair in place: an older host may still import files from this tree.
    target=canonical+'-generation-'+randomUUID();
    createdTarget=target;
    mkdirSync(target,{recursive:true,mode:0o700});
    for(const name of ['src/afu_host_integrations','scripts'])cpSync(join(root,name),join(target,name),{recursive:true});
    cpSync(join(root,'release.json'),join(target,'release.json'));
    cpSync(join(root,'platform-locks',host,'package.json'),join(target,'package.json'));
    cpSync(join(root,'platform-locks',host,'package-lock.json'),join(target,'package-lock.json'));
    // fixed package names/versions from the release, no shell interpolation.
    const [executable,prefix]=npmInvocation(env);
    if(manifest.prebuilt && process.platform!=='win32'){
      const payload=await obtainPack(root,manifest,host,env,pid=>writeFileSync(join(lock,'owner.json'),JSON.stringify({pid:process.pid,childPid:pid,token}),{mode:0o600}));
      cpSync(join(payload,'node_modules'),join(target,'node_modules'),{recursive:true,verbatimSymlinks:true});
    }else {
      // npm treats a Windows junction alias as a linked package. Use its real
      // prefix so npm ci validates the shipped lock against the actual root.
      const installTarget=process.platform==='win32'?realpathSync(target):target;
      await runInstall(executable,[...prefix,'ci','--registry=https://registry.npmjs.org','--prefix',installTarget,'--ignore-scripts','--no-audit','--no-fund'],env,pid=>writeFileSync(join(lock,'owner.json'),JSON.stringify({pid:process.pid,childPid:pid,token})));
    }
    // Import the real adapters: a package.json marker alone misses broken files
    // and corrupt transitive dependencies. No model request is made by imports.
    await runInstall(process.execPath,['--input-type=module','-e','await import(process.argv[1])',pathToFileURL(join(target,'src/afu_host_integrations',host,'dist/index.js')).href],env);
    writeFileSync(join(target,'platform-ready.json'),JSON.stringify({build:manifest.build,cache_protocol:1}),{mode:0o600});
    const temp=pointer+'.'+token;writeFileSync(temp,JSON.stringify({name:process.platform==='win32'?basename(target):target.slice(base.length+1)}),{mode:0o600});renameSync(temp,pointer);return target;
  }catch(error){
    if(owns()&&createdTarget)rmSync(createdTarget,{recursive:true,force:true});
    throw error;
  }finally{if(owns())rmSync(lock,{recursive:true,force:true});}
}
