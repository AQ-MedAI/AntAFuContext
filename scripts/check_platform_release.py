"""Read-only release gate: all advertised packs must exist and match the CLI."""
import argparse,json,tarfile
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('directory',type=Path);a=p.parse_args()
with tarfile.open(a.directory/'afu-context-0.1.0.tgz') as t:
 release=json.load(t.extractfile('package/release.json'));package=json.load(t.extractfile('package/package.json'))
missing=[]
for runtime,version in package.get('optionalDependencies',{}).items():
 for kind in ['runtime','pi','dsh']:
  name=runtime.replace('-runtime-','-'+kind+'-');file=a.directory/(name+'-'+version+'.tgz')
  if not file.exists():missing.append(file.name);continue
  with tarfile.open(file) as t:
   manifest=json.load(t.extractfile('package/pack-manifest.json'))
   if manifest['build']!=release['build']:raise ValueError('companion build mismatch')
print(json.dumps({'ready_for_publication':not missing,'missing_packs':missing,'published':False},indent=2))
raise SystemExit(bool(missing))
