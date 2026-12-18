/** Release-owned platform packs, copied only after manifest verification. */
import {createRequire} from 'node:module';
import {readFileSync,existsSync,lstatSync,realpathSync,readdirSync,mkdirSync,mkdtempSync,renameSync,rmSync,writeFileSync} from 'node:fs';
import {join,resolve,sep} from 'node:path';
import {createHash} from 'node:crypto';
import {homedir} from 'node:os';
import {runInstall} from './install-process.mjs';
export function packName(kind){
 if(!['runtime','pi','dsh'].includes(kind))throw Error('INVALID_PACK_KIND');
 if(!['darwin','linux','win32'].includes(process.platform)||!['arm64','x64'].includes(process.arch))throw Error('UNSUPPORTED_PLATFORM');
 return `afu-context-${kind}-${process.platform}-${process.arch}`;
}
export function verifyPack(folder,manifest,kind){
 const info=JSON.parse(readFileSync(join(folder,'pack-manifest.json'),'utf8'));
 if(info.build!==manifest.build||info.kind!==kind||info.platform!==process.platform||info.arch!==process.arch)throw Error('PLATFORM_PACK_MISMATCH');
 const root=realpathSync(folder);
 const listed=new Set(Object.keys(info.files));
 function walk(dir){for(const entry of readdirSync(dir,{withFileTypes:true})){const file=join(dir,entry.name);if(entry.isDirectory())walk(file);else {const name=file.slice(root.length+1).split(sep).join('/');if(!listed.has(name))throw Error('PACK_UNLISTED_FILE');if(lstatSync(file).isSymbolicLink()&&lstatSync(realpathSync(file)).isDirectory())throw Error('PACK_DIRECTORY_LINK');}}}
 walk(join(root,'payload'));
 // signed npm integrity plus per-file release hashes; forbid escaping
 // paths/symlinks before copying any executable into the private runtime.
 for(const [name,hash] of Object.entries(info.files)){
  const file=resolve(root,name);
  if(!file.startsWith(root+sep)||!realpathSync(file).startsWith(root+sep))throw Error('PACK_PATH_ESCAPE');
  const stat=lstatSync(file);
  const actual=createHash('sha256').update(readFileSync(file)).digest('hex');
  if(!stat.isFile()&&!stat.isSymbolicLink()||actual!==hash)throw Error('PACK_INTEGRITY_FAILED');
 }
 if(!info.files['payload/'+(kind==='runtime'?'bin/python3':'package.json')])throw Error('PACK_ENTRY_MISSING');
 return join(folder,'payload');
}
export async function obtainPack(root,manifest,kind,env=process.env,onChild=()=>{}){
 const name=packName(kind);let folder;
 if(env.AFU_BUNDLE_DIR)folder=join(resolve(env.AFU_BUNDLE_DIR),name);
 else{
  try{folder=createRequire(join(root,'package.json')).resolve(name+'/package.json').replace(/[/\\]package.json$/,'');}catch{}
  if(!folder){
   const base=resolve(env.AFU_RUNTIME_DIR??join(homedir(),'.local/share/afu-context/runtimes'),'downloads',manifest.build+'-'+kind);
   // only release-owned sibling generations can be selected by this pointer.
   let cached=base;
   try{const selected=JSON.parse(readFileSync(base+'.json','utf8')).generation;
    if(typeof selected==='string'&&selected.startsWith(manifest.build+'-'+kind+'-')&&!/[\\/]/.test(selected))cached=join(resolve(base,'..'),selected);
   }catch{}
   try{return verifyPack(join(cached,'node_modules',name),manifest,kind);}catch{}
   mkdirSync(resolve(base,'..'),{recursive:true,mode:0o700});
   const stage=mkdtempSync(base+'-');let committed=false;
   try{
    console.error(`AFU: downloading ${kind} pack for ${process.platform}/${process.arch}`);
    // npm retries transient fetch failures and validates its content-addressed cache.
    await runInstall('npm',['install','--prefix',stage,'--registry=https://registry.npmjs.org','--ignore-scripts','--no-audit','--no-fund','--package-lock=false','--fetch-retries=2','--fetch-retry-mintimeout=1000','--fetch-retry-maxtimeout=5000','--fetch-timeout=30000',name+'@'+manifest.version],env,onChild);
    folder=join(stage,'node_modules',name);
    const payload=verifyPack(folder,manifest,kind);
    const temporary=stage+'.json';
    writeFileSync(temporary,JSON.stringify({generation:stage.slice(resolve(base,'..').length+1)}),{mode:0o600});
    renameSync(temporary,base+'.json');committed=true;
    return payload;
   }finally{
    // Never delete a previously usable pack; only this attempt's unpublished files.
    if(!committed){rmSync(stage,{recursive:true,force:true});rmSync(stage+'.json',{force:true});}
   }
  }
 }
 return verifyPack(folder,manifest,kind);
}
