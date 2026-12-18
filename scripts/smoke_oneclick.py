"""Local-package acceptance with no Python/npm on PATH; never sends model requests."""
import json,os,signal,subprocess,tempfile,time
from pathlib import Path
import argparse
p=argparse.ArgumentParser();p.add_argument('--cli',required=True);p.add_argument('--node',required=True);p.add_argument('--bundles');a=p.parse_args()
root=Path(tempfile.mkdtemp(prefix='afu-no-python-oneclick-'));hosts=root/'hosts';hosts.mkdir();(hosts/'claude').write_text('#!/bin/sh\nexit 0\n');(hosts/'claude').chmod(0o700)
env={**os.environ,'PATH':str(hosts),'AFU_STATE_DIR':str(root/'state'),'AFU_RUNTIME_DIR':str(root/'cache')}
if a.bundles:env['AFU_BUNDLE_DIR']=a.bundles
else:env.pop('AFU_BUNDLE_DIR',None)
cmd=[a.node,a.cli];start=time.monotonic()
try:
 r=subprocess.run([*cmd,'install','--no-autostart','--config-dir',str(root/'config'),'--upstream','http://127.0.0.1:9'],env=env,capture_output=True,text=True,timeout=180)
 (root/'install.stderr').write_text(r.stderr)
 if r.returncode:print(json.dumps({'root':str(root),'exit':r.returncode,'log':str(root/'install.stderr')}));raise SystemExit(1)
 result=json.loads(r.stdout);assert result['installed']
 r=subprocess.run([*cmd,'status','claude','--config-dir',str(root/'config'),'--json'],env=env,capture_output=True,text=True,timeout=20);s=json.loads(r.stdout)['installations'][0];assert s['healthy']
 same=subprocess.run([*cmd,'install','--no-autostart','--config-dir',str(root/'config'),'--upstream','http://127.0.0.1:9'],env=env,capture_output=True,text=True,timeout=30);assert same.returncode==0
 again=subprocess.run([*cmd,'status','claude','--config-dir',str(root/'config'),'--json'],env=env,capture_output=True,text=True,timeout=20);assert json.loads(again.stdout)['installations'][0]['running']['pid']==s['running']['pid']
 assert subprocess.run([*cmd,'remove','claude','--config-dir',str(root/'config')],env=env,capture_output=True,timeout=20).returncode==0
 print(json.dumps({'root':str(root),'installed':True,'healthy':True,'removed':True,'idempotent':True,'elapsed_seconds':round(time.monotonic()-start,2),'python_on_path':False,'npm_on_path':False,'real_host_chat_tested':False}))
finally:
 for p in (root/'state/native').glob('*/pid'):
  try:os.kill(int(p.read_text()),signal.SIGTERM)
  except ProcessLookupError:pass
