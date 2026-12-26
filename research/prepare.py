"""Fetch pinned public input bytes. The local model is optional, never sent to a hosted API."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tarfile
import urllib.request

BFCL = "ShishirPatil/gorilla/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/data/"
BBH = "suzgunmirac/BIG-Bench-Hard/9ee07bd481feebf959a6b59d61ea57bdcf30964d/bbh/"
LOCOMO = "snap-research/locomo/3eb6f2c585f5e1699204e3c3bdf7adc5c28cb376/data/"
MODEL = "ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a"
VERSION="0.1.0-alpha.1"


def location(name):
    if name.startswith('possible_answer-'): return BFCL+name.replace('-','/',1)
    if name.startswith('BFCL_'): return BFCL+name
    return (LOCOMO if name=='locomo10.json' else BBH)+name


def datasets(root):
    root.mkdir(parents=True,exist_ok=True)
    rows=Path(__file__).with_name('sources.sha256').read_text().splitlines()
    # Separately pinned diagnostic, outside the original sample.
    rows.append('82dd63ba502eb2520c6b5d1d9a5c4b590e03ff261565175561f6228a367d1991  BFCL_v4_simple_python.json')
    for line in rows:
        digest,name=line.split()
        path=root/name
        if path.exists():
            if sha256(path.read_bytes()).hexdigest()!=digest: raise ValueError('check existing '+name)
            continue
        url='https://raw.githubusercontent.com/'+location(name)
        with urllib.request.urlopen(url, timeout=150) as stream:
            raw=stream.read()
        if sha256(raw).hexdigest()!=digest: raise ValueError('check remote '+name)
        path.write_bytes(raw)


def weights(root):
    """Read data files only from the five TriPilot packages. Never import npm code here."""
    path=root/'qwen.gguf'
    if path.exists():
        if sha256(path.read_bytes()).hexdigest()!=MODEL: raise ValueError('unexpected existing weights')
        return
    parts=root/'weights'
    parts.mkdir(exist_ok=True)
    def payload(name,member):
        tar=parts/f'{name}-{VERSION}.tgz'
        if not tar.exists():
            subprocess.run(['npm','pack','--ignore-scripts',name+'@'+VERSION],cwd=parts,check=True)
        with tarfile.open(tar) as t:
            return t.extractfile('package/'+member).read()
    meta=json.loads(payload('tripilot-model-qwen','provenance.json'))['model']
    if meta['sha256']!=MODEL or len(meta['parts'])!=5: raise ValueError('unexpected model manifest')
    digest=sha256()
    tmp=path.with_suffix('.partial')
    with tmp.open('wb') as f:
        for i,entry in enumerate(meta['parts'],1):
            block=payload('tripilot-model-qwen-part-'+str(i),'artifacts/weights.part')
            if sha256(block).hexdigest()!=entry['sha256']: raise ValueError('wrong weights part')
            digest.update(block)
            f.write(block)
    if digest.hexdigest()!=MODEL: raise ValueError('bad weights')
    tmp.replace(path)


def tokenizer(root):
    """Optional local o200k cache when using the npm data distribution."""
    cache=root/'tokens'
    cache.mkdir(exist_ok=True)
    target=cache/'fb374d419588a4632f3f557e76b4b70aebbca790'
    expected='446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d'
    if target.exists():
        if sha256(target.read_bytes()).hexdigest()!=expected: raise ValueError('invalid encoding')
        return
    archive=cache/'tiktoken-1.0.22.tgz'
    if not archive.exists():
        subprocess.run(['npm','pack','--ignore-scripts','tiktoken@1.0.22'],cwd=cache,check=True)
    with tarfile.open(archive) as t:
        entries=json.load(t.extractfile('package/encoders/o200k_base.json'))['bpe_ranks'].split()[2:]
    data=b''.join(f'{v} {i}\n'.encode() for i,v in enumerate(entries))
    if sha256(data).hexdigest()!=expected: raise ValueError('tokenizer mismatch')
    target.write_bytes(data)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('dir',type=Path)
    parser.add_argument('--model',action='store_true')
    parser.add_argument('--tokenizer',action='store_true')
    args=parser.parse_args()
    datasets(args.dir/'public')
    if args.model: weights(args.dir)
    if args.tokenizer: tokenizer(args.dir)
