"""Fixed synthetic backend bootstrap. No target/child/network before bounded GO."""
import json,os,queue,re,sys,threading
from pathlib import Path

def allocate_stand_root(root):
    root=Path(root)
    if not root.is_absolute() or root!=root.resolve(strict=True):raise RuntimeError('OWN_CANONICAL_STATE_REQUIRED')
    state=root/'direct-state';state.mkdir()  # Existing stand expects caller-owned empty directory.
    return state

SOURCES=('runtime-unified','terminan','math')
PIN_BYTES=64*1024*1024

def file_sha256(path):
    import hashlib
    path=Path(path);result=hashlib.sha256();total=0
    with path.open('rb') as source:
        while chunk:=source.read(65536):
            total+=len(chunk)
            if total>PIN_BYTES:raise RuntimeError('TOOL_PIN_BOUND')
            result.update(chunk)
    return result.hexdigest()

def verify_tool_pins(git,git_sha256,runtime_sha256,executable=None):
    """Caller-supplied pins (ls5_smoke verified package tools); never self-derived."""
    for value in (git_sha256,runtime_sha256):
        if type(value) is not str or re.fullmatch('[0-9a-f]{64}',value) is None:raise RuntimeError('BOOTSTRAP_ARGUMENTS')
    if file_sha256(git)!=git_sha256:raise RuntimeError('GIT_PIN_MISMATCH')
    if file_sha256(sys.executable if executable is None else executable)!=runtime_sha256:raise RuntimeError('RUNTIME_PIN_MISMATCH')

def prepare_private_runtime(root):
    """Fresh private bytecode cache and temp dir INSIDE own state (audit scope)."""
    root=Path(root);cache=root/'pycache';temp=root/'tmp'
    for path in (cache,temp):
        path.mkdir(mode=0o700)
        if os.name!='nt':os.chmod(path,0o700)
    import tempfile
    sys.pycache_prefix=str(cache);tempfile.tempdir=str(temp)
    return cache,temp

def validate_child_audit(executable,argv,git,platform):
    """Only the pinned Git, as SourceFence.git launches it: [git,'--no-replace-objects',...].

    Windows CPython audits the list2cmdline STRING (executable may be None);
    POSIX audits the vector with executable=argv[0]. Anything else is denied.
    """
    import subprocess
    prefix=[str(git),'--no-replace-objects']
    if platform=='nt':
        valid=(executable is None or str(executable)==str(git)) and type(argv) is str and argv.startswith(subprocess.list2cmdline(prefix)+' ')
    elif platform=='posix':
        valid=executable is not None and os.fsdecode(executable)==str(git) and isinstance(argv,(list,tuple)) and len(argv)>2 and [os.fsdecode(item) if isinstance(item,(str,bytes)) else item for item in argv[:2]]==prefix
    else:valid=False
    if not valid:raise RuntimeError('NON_SOURCE_GIT_CHILD_DENIED')

def validate_state_path(value,root):
    if isinstance(value,int):return
    text=os.fsdecode(value)
    if text.startswith('file:'):
        from urllib.parse import urlsplit,unquote
        uri=urlsplit(text)
        if uri.scheme!='file' or uri.netloc or uri.fragment or uri.query!='mode=ro':raise RuntimeError('SQLITE_URI_SCOPE')
        decoded=unquote(uri.path)
        if os.name=='nt' and len(decoded)>2 and decoded[0]=='/' and decoded[2]==':':decoded=decoded[1:]
        path=Path(decoded)
        if path.as_uri()+'?mode=ro'!=text:raise RuntimeError('SQLITE_URI_CANONICAL')
    else:path=Path(text)
    if '..' in path.parts:raise RuntimeError('STATE_PATH_ALIAS')
    if os.name=='nt' and ':' in str(path)[2:]:raise RuntimeError('STATE_STREAM_DENIED')
    resolved=path.resolve()
    if resolved!=root and not resolved.is_relative_to(root):raise RuntimeError('WRITE_OUTSIDE_OWN_STATE')

def main():
    if not(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):raise RuntimeError('SITE_FREE_BOOTSTRAP_REQUIRED')
    if len(sys.argv)!=8:raise RuntimeError('BOOTSTRAP_ARGUMENTS')
    nonce,package_raw,run_raw,git_raw,git_sha256,runtime_sha256,role=sys.argv[1:]
    if (re.fullmatch('[0-9a-f]{32}',nonce) is None or role!='SYNTHETIC_DIRECT_ONLY'
            or any(re.fullmatch('[0-9a-f]{64}',pin) is None for pin in (git_sha256,runtime_sha256))):raise RuntimeError('BOOTSTRAP_ARGUMENTS')
    # Only stdlib startup and bounded own stdin precede the parent-owned GO.
    print(json.dumps(dict(pid=os.getpid(),nonce=nonce),separators=(',',':')),flush=True)
    received=queue.Queue(maxsize=1)
    def reader():
        try:received.put(sys.stdin.buffer.readline(1025))
        except BaseException:received.put(b'')
    threading.Thread(target=reader,daemon=True).start()
    try:frame=received.get(timeout=5)
    except queue.Empty:raise RuntimeError('BOOTSTRAP_GO_TIMEOUT') from None
    if frame!=('GO '+nonce+'\n').encode('ascii'):raise RuntimeError('BOOTSTRAP_GO_REFUSED')
    package=Path(package_raw).resolve(strict=True);root=Path(run_raw).resolve(strict=True);git=Path(git_raw)
    if not git.is_absolute() or git.resolve(strict=True)!=git:raise RuntimeError('ABSOLUTE_CANONICAL_GIT_REQUIRED')
    if package==root or root.is_relative_to(package):raise RuntimeError('STATE_INSIDE_PACKAGE')
    # The caller (ls5_smoke) verified these package tool pins; re-check actual bytes here.
    verify_tool_pins(git,git_sha256,runtime_sha256)
    unified,terminan,math=(package/'sources'/name for name in SOURCES)
    prepare_private_runtime(root)
    sys.path.insert(0,str(unified))
    def own_write(value):
        validate_state_path(value,root)
    def audit(event,args):
        if event.startswith('socket.'):raise RuntimeError('BACKEND_NETWORK_DENIED')
        if event in ('os.system','os.exec','os.spawn','os.startfile','os.fork','os.forkpty'):raise RuntimeError('NON_SOURCE_GIT_CHILD_DENIED')
        if event=='open':
            path,mode,flags=args
            if (isinstance(mode,str) and any(x in mode for x in 'wax+')) or (isinstance(flags,int) and flags&(os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)):own_write(path)
        elif event=='sqlite3.connect':own_write(args[0])
        elif event in ('os.mkdir','os.remove','os.rmdir','os.chmod','os.utime'):own_write(args[0])
        elif event in ('os.rename','os.replace'):
            own_write(args[0]);own_write(args[1])
        elif event in ('subprocess.Popen','os.posix_spawn'):
            try:validate_child_audit(args[0],args[1],git,os.name)
            except RuntimeError:
                print('SOURCE_GIT_AUDIT_DENIED',file=sys.stderr,flush=True);raise
    sys.addaudithook(audit)
    from unified_system.gateway_target_adapter import DisposableTargetStand,prepare_target,template_request,EXPECTED_ARTIFACT_SHA
    request=json.dumps(template_request(),sort_keys=True,separators=(',',':'),allow_nan=False).encode('ascii')
    state=allocate_stand_root(root)
    stand=DisposableTargetStand(str(state),terminan_source_root=str(terminan),math_source_root=str(math),
        git_executable=str(git),git_sha256=git_sha256,runtime_sha256=runtime_sha256)
    try:
        value=stand.execute(prepare_target(request),context=stand.local_test_context())
        if value['status']!='DIRECT_TARGET_PASS' or stand.invocations!=1:
            print('DIRECT_TARGET_COMPLETION_UNAVAILABLE',file=sys.stderr,flush=True)
            raise RuntimeError('ACTUAL_DIRECT_TARGET_NOT_COMPLETED')
        envelope=json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode('ascii')
        artifact=json.dumps(value['result'],sort_keys=True,separators=(',',':'),allow_nan=False).encode('ascii')
        import hashlib
        if hashlib.sha256(artifact).hexdigest()!=EXPECTED_ARTIFACT_SHA:raise RuntimeError('ACTUAL_ARTIFACT_DIGEST')
        for name,raw in [('fresh-request.json',request),('fresh-envelope.json',envelope),('fresh-artifact.json',artifact)]:
            if not 0<len(raw)<=16384:raise RuntimeError('OUTPUT_BOUND')
            with (root/name).open('xb') as stream:stream.write(raw)
        print(json.dumps(dict(status='DIRECT_TARGET_PASS',artifact_sha256=hashlib.sha256(artifact).hexdigest(),publication='LOCAL_UNATTESTED',native_admission=False),separators=(',',':')),flush=True)
    finally:stand.close()

if __name__=='__main__':
    try:main()
    except BaseException as error:
        known={'GIT_PIN_MISMATCH','RUNTIME_PIN_MISMATCH','BOOTSTRAP_ARGUMENTS','DISPOSABLE_STAND_UNAVAILABLE','LOCAL_TEST_SCOPE_DENIED','TARGET_CONTRACT_REJECTED','TARGET_SOURCE_UNAVAILABLE','TARGET_INPUT_UNAVAILABLE','TARGET_DATASET_UNAVAILABLE'}
        code=str(error) if str(error) in known else 'DETAILS_WITHHELD'
        print('SYNTHETIC_BOOTSTRAP_FAILED:'+type(error).__name__+':'+code,file=sys.stderr,flush=True);raise SystemExit(71)
