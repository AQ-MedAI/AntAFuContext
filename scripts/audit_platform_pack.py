"""Audit a companion tarball without extracting or executing its contents."""
import argparse,hashlib,json,tarfile
from pathlib import PurePosixPath
from audit_distribution import CREDENTIAL,INTERNAL,QWEN_SHA
p=argparse.ArgumentParser();p.add_argument('archive');p.add_argument('--build',required=True);a=p.parse_args()
issues=[];total=0
with tarfile.open(a.archive) as tar:
 members=tar.getmembers();files={}
 if len(members)>100000:raise ValueError('excessive file count')
 for m in members:
  if m.isdir():continue
  if not m.isfile() or '..' in PurePosixPath(m.name).parts or m.name.startswith('/'):raise ValueError('unsafe member')
  total+=m.size
  if total>512*1024*1024:raise ValueError('excessive expanded size')
  if m.name in files:raise ValueError('duplicate member')
  files[m.name]=m
 manifest=json.load(tar.extractfile(files['package/pack-manifest.json']))
 if manifest['build']!=a.build:raise ValueError('build mismatch')
 expected={'package/'+name for name in manifest['files']}
 actual={name for name in files if name.startswith('package/payload/')}
 if expected!=actual:raise ValueError('payload manifest mismatch')
 for name in sorted(expected, key=lambda name: files[name].offset_data):
  data=tar.extractfile(files[name]).read();digest=hashlib.sha256(data).hexdigest()
  if digest!=manifest['files'][name[8:]]:raise ValueError('payload hash mismatch')
  if name.endswith('/qwen.tiktoken') and digest==QWEN_SHA:continue
  if name.endswith(('.py','.js','.mjs','.json','.toml','.cfg','.md','.txt')):
   text=data.decode('utf-8',errors='replace')
   if CREDENTIAL.search(text):issues.append({'file':name,'reason':'credential_pattern'})
   # Vendor packages are public upstream content, not AFU business source.
   if '/afu_context' in name and INTERNAL.search(text):issues.append({'file':name,'reason':'internal_reference'})
print(json.dumps({'files_verified':len(expected),'expanded_bytes':total,'sha256':hashlib.sha256(open(a.archive,'rb').read()).hexdigest(),'issues':issues},indent=2))
raise SystemExit(bool(issues))
