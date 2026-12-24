/** Read host capabilities without starting plugins or changing its profile. */
import {createRequire} from 'node:module';
import {realpathSync,readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
const host=createRequire(realpathSync(process.argv[2]));
try {
  const boot=await import(pathToFileURL(host.resolve('@deepseek-ai/dsh-app-boot')).href);
  boot.loadLayeredEnv('afu');
  const dir=boot.resolveProfileDir(process.argv[3]);
  const manifest=JSON.parse(readFileSync(new URL('package.json',pathToFileURL(dir+'/')),'utf8'));
  let compatible=false;
  // Prefer dsh-hmr.watchConfig, with cordis-plugin-hmr.registerConfig as a compatibility fallback.
  try {
    const {default:Hmr}=await import(pathToFileURL(host.resolve('@deepseek-ai/dsh-hmr')).href);
    compatible=typeof Hmr?.prototype?.watchConfig==='function';
  } catch {}
  if (!compatible) {
    try {
      const {default:Hmr}=await import(pathToFileURL(host.resolve('@deepseek-ai/cordis-plugin-hmr')).href);
      compatible=typeof Hmr?.prototype?.registerConfig==='function';
    } catch {}
  }
  process.stdout.write(JSON.stringify({profileDir:dir,patchReload:manifest.dsh?.profile?.patchReload??'live',hmrCompatible:compatible}));
} catch { process.exitCode=2; }
