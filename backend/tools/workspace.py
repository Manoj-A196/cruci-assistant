"""Workspace-only file operations. This module is also enforced on the PC agent."""
from pathlib import Path
import fnmatch,hashlib,json,os,re,shutil,tempfile,uuid
from backend.config import get_effective_runtime_config

TEXT={'.txt','.md','.csv','.json','.log','.rst','.tex','.tsv'}
PROTECTED={'desktop.ini','thumbs.db','credentials.json','settings.json','node_modules','__pycache__','data/.session_secret'}
def root():
    return get_effective_runtime_config()['college_workspace'].resolve()


def resolve(name):
    base=root()
    s=str(name or '.')
    if s.startswith(('\\\\','//')) or '\0' in s:
        raise ValueError('Local workspace paths only')
    p=Path(s)
    if p.is_absolute():p=p.relative_to(base)
    if p.anchor:raise ValueError('Use a workspace-relative path')
    current=base
    for piece in p.parts:
        if piece.startswith('.') or piece.endswith((' ','.')) or ':' in piece or piece.casefold() in PROTECTED or re.search(r'(secret|credential|service.account|\.pem$|\.p8$|\.key$|\.env|\.pfx$|\.kdbx$)',piece,re.I) or Path(piece).is_reserved():
            raise ValueError('Protected path')
        current=current/piece
        if current.is_symlink() or (current.exists() and (getattr(current.stat(),'st_file_attributes',0)&1024 or (current.is_file() and current.stat().st_nlink>1))):
            raise ValueError('Linked paths are not allowed')
    current.resolve().relative_to(base)
    return current


def sha(p):
    if not p.is_file() or p.stat().st_size>128*1024**2:raise ValueError('Choose a regular file under 128 MiB')
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()


def inspect_file(path):
    p=resolve(path)
    return {'path':str(p.relative_to(root())),'exists':p.exists(),'bytes':p.stat().st_size if p.is_file() else 0,
            'revision':sha(p) if p.is_file() else 'folder' if p.exists() else 'absent'}


def entries(path,pattern='*',deep=False):
    base=resolve(path)
    if not base.is_dir():raise ValueError('Directory unavailable')
    found=[]; count=0
    for top,dirs,files in os.walk(base,followlinks=False):
        good=[]
        for name in sorted(dirs+files):
            count+=1
            if count>4000 or len(found)>=80:return {'entries':found,'truncated':True}
            try:p=resolve(Path(top)/name)
            except (ValueError,OSError):continue
            if p.is_dir():good.append(name)
            if fnmatch.fnmatch(name.casefold(),pattern.casefold()):
                found.append({'path':str(p.relative_to(root())),'folder':p.is_dir(),'bytes':p.stat().st_size if p.is_file() else 0})
        dirs[:]=good
        if not deep:break
    return {'entries':found,'truncated':False}


def read(path,max_chars=8000):
    p=resolve(path)
    if not p.is_file() or p.suffix.lower() not in TEXT or p.stat().st_size>2_000_000:
        raise ValueError('Select a small text file')
    n=max(1,min(int(max_chars),16000))
    with p.open('r',encoding='utf-8-sig') as f:content=f.read(n+1)
    return {**inspect_file(path),'content':content[:n],'truncated':len(content)>n}


def bin_dir():
    folder=root()/'.cruci-recovery'
    if folder.is_symlink() or (folder.exists() and getattr(folder.stat(),'st_file_attributes',0)&1024):
        raise ValueError('Recovery folder unavailable')
    folder.mkdir(exist_ok=True)
    return folder


def apply(action,path,revision,destination='',content='',recovery=''):
    src=resolve(path)
    if inspect_file(path)['revision']!=revision or src==root():raise ValueError('Source changed')
    key=uuid.uuid4().hex
    undo=None
    if action=='mkdir':
        src.mkdir()
        if not src.is_dir():raise ValueError('Directory was not created')
        return inspect_file(path)
    if action=='restore':
        if not re.fullmatch('[0-9a-f]{32}',recovery):raise ValueError('Invalid recovery ID')
        folder=bin_dir()
        meta=json.loads((folder/(recovery+'.json')).read_text())
        if src!=resolve(meta['path']) or revision!=meta['after']:raise ValueError('Restore target changed')
        backup=folder/recovery
        if backup.is_symlink() or sha(backup)!=meta['digest']:raise ValueError('Backup changed')
        os.replace(backup,src)
        if sha(src)!=meta['digest']:raise ValueError('Restore verification failed')
        return inspect_file(path)
    if action in ('move','rename','copy'):
        dst=resolve(destination)
        if dst.exists() or not dst.parent.is_dir():raise ValueError('Choose a vacant destination in an existing folder')
        if src.suffix.lower()!=dst.suffix.lower() or not src.is_file():raise ValueError('Keep original file extension')
        with src.open('rb') as f,dst.open('xb') as out:shutil.copyfileobj(f,out)
        if sha(dst)!=revision or sha(src)!=revision:raise ValueError('Copy verification failed. Original retained.')
        if action!='copy':src.unlink()
        return {**inspect_file(destination),'source_present':src.exists()}
    if action not in ('write','append','trash'):raise ValueError('Unsupported action')
    if action=='trash' and not src.is_file():raise ValueError('Select one file')
    if action!='trash' and (src.suffix.lower() not in TEXT or len(content)>40000):raise ValueError('Only bounded text edits allowed')
    if src.exists() and not src.is_file():raise ValueError('Select a file')
    if action!='trash':
        if src.exists() and src.stat().st_size>2_000_000:raise ValueError('File too large to edit')
        prior=src.read_bytes() if src.exists() else b''
        prior.decode('utf-8-sig')
        content=content.replace('\r\n','\n')
        if b'\r\n' in prior:content=content.replace('\n','\r\n')
        raw=(prior if action=='append' else b'\xef\xbb\xbf' if prior.startswith(b'\xef\xbb\xbf') else b'')+content.encode()
        after=hashlib.sha256(raw).hexdigest()
    else:after='absent'
    if src.exists():
        folder=bin_dir()
        backup=folder/key
        shutil.copyfile(src,backup)
        if sha(backup)!=revision:raise ValueError('Original changed')
        (folder/(key+'.json')).write_text(json.dumps({'path':path,'after':after,'digest':revision}))
        undo=key
    if action=='trash':
        if sha(src)!=revision:raise ValueError('Original changed')
        src.unlink()
    elif revision=='absent':
        with src.open('xb') as f:f.write(raw)
    else:
        with tempfile.NamedTemporaryFile(dir=src.parent,delete=False,prefix='.cruci-') as f:
            f.write(raw)
        tmp=Path(f.name)
        try:
            if sha(src)!=revision:raise ValueError('Original changed')
            os.replace(tmp,src)
        finally:tmp.unlink(missing_ok=True)
    info=inspect_file(path)
    if info['revision']!=after:raise ValueError('File verification failed')
    return {**info,'recovery_id':undo}


def handle(action,path='',pattern='*',max_chars=8000,**args):
    try:
        if action in ('list','search'):res=entries(path,pattern,action=='search')
        elif action=='read':res=read(path,max_chars)
        elif action=='stat':res=inspect_file(path)
        elif action=='duplicates':
            listing=entries(path,pattern,True)
            groups={}
            for e in listing['entries']:
                if not e['folder'] and e['bytes']<=16*1024**2:
                    groups.setdefault(sha(resolve(e['path'])),[]).append(e['path'])
            res={'duplicates':[v for v in groups.values() if len(v)>1],'truncated':listing['truncated']}
        else:res=apply(action,path,**args)
        return {'ok':True,**res}
    except (ValueError,TypeError,OSError,KeyError):
        return {'ok':False,'error':'Workspace check failed. Verify the path, type, destination and file version before retrying.'}
