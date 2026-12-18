#!/usr/bin/env python3
"""Build release platform companions; never publish or change a user integration."""
import argparse,hashlib,json,os,platform,shutil,subprocess,sys
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--release',type=Path,required=True);p.add_argument('--out',type=Path,required=True);p.add_argument('--kind',choices=['runtime','pi','dsh'],required=True);p.add_argument('--source',type=Path,required=True)
p.add_argument('--resume',action='store_true',help='resume an incomplete runtime pack at its original path')
p.add_argument('--wheelhouse',type=Path,help='build using only previously downloaded Python wheels')
a=p.parse_args();release=a.release.resolve();source=a.source.resolve();out=a.out.resolve()
if out.exists() and not a.resume:p.error('output must not exist')
if a.resume and (a.kind!='runtime' or not (out/'payload/bin/python3').exists() or (out/'pack-manifest.json').exists()):p.error('only incomplete runtime packs can resume')
info=json.loads((release/'release.json').read_text());system={'Darwin':'darwin','Linux':'linux'}.get(platform.system());arch={'aarch64':'arm64','arm64':'arm64','x86_64':'x64'}.get(platform.machine())
if not system or not arch:p.error('build on a supported Mac/Linux machine')
name=f'afu-context-{a.kind}-{system}-{arch}';out.mkdir(parents=True,exist_ok=a.resume);payload=out/'payload'
if a.kind=='runtime':
    if not (source/'bin/python3').exists():p.error('source must be a relocatable standalone Python prefix')
    if not a.resume:shutil.copytree(source,payload,symlinks=True,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    sites=list((payload/'lib').glob('python*/site-packages'))
    if len(sites)!=1:raise ValueError('ambiguous Python site-packages')
    shutil.rmtree(sites[0]);sites[0].mkdir()
    offline=['--no-index','--find-links',str(a.wheelhouse.resolve())] if a.wheelhouse else []
    subprocess.run(['uv','pip','install','--link-mode','copy',*offline,'--python',str(payload/'bin/python3'),'--target',str(sites[0]),'-c',str(release/'python/constraints.txt'),str(release/'python'/info['wheel'])],check=True,timeout=180)
    python=payload/'bin/python'
    if not python.exists():python.symlink_to('python3')
    subprocess.run([str(python),'-c','import afu_context.local_cli,aiohttp,tiktoken'],check=True)
else:
    expected=json.loads((release/'platform-dependencies.json').read_text())[a.kind]
    for dependency,version in expected.items():
        installed=json.loads((source/'node_modules'/dependency/'package.json').read_text())
        if installed.get('version')!=version:raise ValueError('platform dependency version mismatch')
    payload.mkdir();shutil.copy2(source/'package.json',payload/'package.json')
    shutil.copytree(source/'node_modules',payload/'node_modules',symlinks=True)
for metadata in payload.rglob('direct_url.json'):metadata.unlink()
for cache in payload.rglob('__pycache__'):shutil.rmtree(cache)
# materialize only internal file links; npm does not ship symlinks.
for f in list(payload.rglob('*')):
    if f.is_symlink():
        if os.path.isabs(os.readlink(f)) or not f.resolve().is_relative_to(payload):raise ValueError('non-relocatable symlink')
        if f.is_dir():raise ValueError('directory symlink unsupported')
        target=f.resolve();data=target.read_bytes();mode=target.stat().st_mode;f.unlink();f.write_bytes(data);f.chmod(mode)
(out/'package.json').write_text(json.dumps({'name':name,'version':info['version'],'os':[system],'cpu':[arch],'files':['payload','pack-manifest.json','LICENSE'],'license':'Apache-2.0','description':'AFU private platform runtime and third-party dependencies; see bundled licenses.'},indent=2)+'\n')
shutil.copy2(release/'LICENSE',out/'LICENSE')
# Freeze exactly the files npm will ship (for example .bin links are excluded).
packed=json.loads(subprocess.check_output(['npm','pack','--dry-run','--json',str(out)],text=True,timeout=60))[0]
included={f['path'] for f in packed['files']}
for f in list(payload.rglob('*')):
    if f.is_file() and str(f.relative_to(out)) not in included:f.unlink()
files={str(f.relative_to(out)):hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(payload.rglob('*')) if f.is_file()}
(out/'pack-manifest.json').write_text(json.dumps({'build':info['build'],'kind':a.kind,'platform':system,'arch':arch,'files':files},indent=2)+'\n')
print(out)
