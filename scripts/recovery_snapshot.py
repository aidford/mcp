import subprocess as sp
import os, pathlib, tempfile, hashlib, re, shutil, sys
P=pathlib.Path
def snapshot(path):
    root=P(path).resolve()
    link=(root/'.git')
    mounted=str(root).startswith('/mnt/c/')
    win=mounted and shutil.which('git.exe') and not (link.is_file() and link.read_text().startswith('gitdir: /'))
    exe=shutil.which('git.exe') if win else 'git'
    def native(p):
        return sp.check_output(['wslpath','-w',str(p)],text=True).strip() if win else str(p)
    def git(*args,index=None,data=None):
        env=dict(os.environ)
        env.pop('GIT_INDEX_FILE',None)
        if index:
            env['GIT_INDEX_FILE']=str(index)
            if win: env['WSLENV']=env.get('WSLENV','')+':GIT_INDEX_FILE/pw'
        r=sp.run([exe,'--no-optional-locks','--literal-pathspecs','-C',native(root),*args],env=env,input=data,capture_output=True)
        if r.returncode: raise RuntimeError('git '+args[0]+': '+r.stderr.decode(errors='replace')[:200])
        return r.stdout
    def txt(*a,**kw): return git(*a,**kw).decode().strip()
    def files(*a): return [x.decode() for x in git(*a).split(bytes([0])) if x]
    base=txt('rev-parse','HEAD')
    initial=git('status','--porcelain','-z')
    staged=files('diff','--cached','--name-only','-z')
    if staged: raise RuntimeError('staged changes require separate review')
    changed=sorted(set(files('diff','--ignore-cr-at-eol','--name-only','--no-renames','-z','HEAD')+files('ls-files','--others','--exclude-standard','-z')))
    if not changed: print('CLEAN',root,flush=True);return
    rejected=[]
    pattern=re.compile(rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,}|sk-[A-Za-z0-9_-]{35,}|AKIA[A-Z0-9]{16}')
    for name in changed:
        p=root/name
        if re.search(r'(^|/)([.]env([.].*)?|credentials[.]json|secrets[.]json|id_rsa|id_ed25519)$|[.](pem|p12|pfx|kdbx|keystore|jks)$',name,re.I): rejected.append(name);continue
        if p.is_symlink() or (p.exists() and (not p.is_file() or p.stat().st_size>10*1024*1024 or pattern.search(p.read_bytes()))):rejected.append(name)
    if rejected: raise RuntimeError('review excluded paths: '+str(rejected))
    with tempfile.TemporaryDirectory(prefix='aidford-index-',dir=root.parent if win else None) as td:
        idx=P(td)/'index'
        expected=native(idx).replace(chr(92),'/').casefold()
        observed=txt('rev-parse','--git-path','index',index=idx).replace(chr(92),'/').casefold()
        if expected!=observed:raise RuntimeError('alternate index not active')
        git('read-tree',base,index=idx)
        git('add','-A','--',*changed,index=idx)
        tree=txt('write-tree',index=idx)
        if tree==txt('rev-parse',base+'^{tree}'): print('NO DIFF',root);return
        slug=re.sub('[^A-Za-z0-9_-]','-',root.name)[:40]+'-'+hashlib.sha256(str(root).encode()).hexdigest()[:8]
        ref='refs/heads/recovery/aidford/'+slug+'-'+base[:8]+'-'+tree[:10]
        existing=sp.run([exe,'-C',native(root),'show-ref','--verify','--quiet',ref],capture_output=True).returncode==0
        if not existing:
            sha=txt('-c','user.name=Aidford recovery','-c','user.email=aidford@local.invalid','commit-tree',tree,'-p',base,'-m','Recovery checkpoint (unreviewed)')
            git('update-ref',ref,sha,'0'*40)
        else:sha=txt('rev-parse',ref)
        print('SAVED',root,len(changed),sha,ref,flush=True)
    print('ORIGINAL STATUS',root,'unchanged' if initial==git('status','--porcelain','-z') else 'changed concurrently; left untouched',flush=True)

if __name__=='__main__':
    failed=False
    for path in sys.argv[1:]:
        try:snapshot(path)
        except Exception as e:print('BLOCKED',path,str(e),flush=True);failed=True
    raise SystemExit(int(failed))
