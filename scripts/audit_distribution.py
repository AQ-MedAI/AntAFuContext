"""Inspect the actual npm archive including its embedded wheel; no secret values printed."""
import argparse
import hashlib
import io
import json
import os
import re
import tarfile
import zipfile
from pathlib import Path

# Optional organization-specific denylist stays outside the public repository.
# Release maintainers can supply it without embedding private identifiers here.
PRIVATE_PATTERN = os.environ.get("AFU_AUDIT_PRIVATE_PATTERN")
INTERNAL=re.compile(r'(?i)(?:https?://[^\s/]+\.(?:internal|corp|local|inc)(?:[/:]|$)|/Users/|/home/(?!example(?:/|$))[^/\s]+/|/private/tmp/)'
                    + ("|(?:" + PRIVATE_PATTERN + ")" if PRIVATE_PATTERN else ""))

CREDENTIAL=re.compile(r'(?i)(?:sk-[a-z0-9]{20,}|npm_[a-z0-9]{20,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)')
QWEN_SHA='b2b1b8dfb5cc5f024bafc373121c6aba3f66f9a5a0269e243470a1de16a33186'

def audit(archive):
    issues=[]; count=0
    def check(name,data):
        nonlocal count
        count+=1
        parts=Path(name).parts
        if '..' in parts or Path(name).is_absolute():issues.append({'file':name,'reason':'unsafe_path'})
        if any(p in ('.env','.npmrc','auth.json','node_modules','tests','logs','.git') for p in parts) or name.endswith(('.sqlite','.sqlite3','.db','.jsonl','.pem','.key')):issues.append({'file':name,'reason':'unexpected_asset'})
        if name.endswith('/qwen.tiktoken'):
            if hashlib.sha256(data).hexdigest()!=QWEN_SHA:issues.append({'file':name,'reason':'tokenizer_provenance_mismatch'})
            return
        text=data.decode('utf-8',errors='replace')
        if INTERNAL.search(text):issues.append({'file':name,'reason':'internal_reference'})
        if CREDENTIAL.search(text):issues.append({'file':name,'reason':'credential_pattern'})
    with tarfile.open(archive) as tar:
        for entry in tar.getmembers():
            if not entry.isfile():
                if not entry.isdir():issues.append({'file':entry.name,'reason':'unexpected_link'})
                continue
            data=tar.extractfile(entry).read()
            if entry.name.endswith('.whl'):
                with zipfile.ZipFile(io.BytesIO(data)) as wheel:
                    for name in wheel.namelist():check('wheel/'+name,wheel.read(name))
            else:check(entry.name,data)
    return {'files_reviewed':count,'sha256':hashlib.sha256(Path(archive).read_bytes()).hexdigest(),'issues':issues}

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('archive',type=Path);a=p.parse_args();result=audit(a.archive)
    print(json.dumps(result,indent=2));raise SystemExit(bool(result['issues']))
