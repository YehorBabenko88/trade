"""Four exact owner sources and raw-built installed SDKs; never full E2E/native.

This orchestrator invokes Git/build/Python/Node ONLY on reviewed hosted runners.
Local acceptance executes the separate strict inert run_installed path directly.
"""
import argparse,hashlib,json,os,pathlib,re,shutil,subprocess,sys,tempfile,tomllib,venv,zipfile
ROOT=pathlib.Path(__file__).resolve().parents[1]

def call(command,**kwargs):return subprocess.run([str(x) for x in command],check=True,timeout=180,**kwargs)

def require_external_output(output,roots):
 if any(output.resolve().is_relative_to(path.resolve()) for path in roots):raise ValueError('OUTPUT_INSIDE_SOURCE_REJECTED')

def require_source_origin(fence,repository):
 origin=fence.git('remote','get-url','origin').decode().strip()
 canonical=('https://github.com/'+repository,'https://github.com/'+repository+'.git','git@github.com:'+repository+'.git')
 if origin not in canonical:
  # Explicit custody transport, never an arbitrary origin alias. Report the
  # actual archive URL and retain the original owner's exact commit AND tree.
  archive='https://github.com/YehorBabenko88/r41-custody-archive'
  if repository not in OWNER_ARCHIVE_TREES or origin not in (archive,archive+'.git'):
   raise ValueError('SOURCE_REPOSITORY_ORIGIN_REJECTED')
  head=fence.git('rev-parse','HEAD').decode().strip()
  tree=fence.git('rev-parse','HEAD^{tree}').decode().strip()
  if OWNER_ARCHIVE_TREES[repository].get(head)!=tree:raise ValueError('ARCHIVED_OWNER_SOURCE_PIN_REJECTED')
 return origin

GRID_ARCHIVE_TREES={
 '67969e4aa99f2a07b8273379ea9b3a0bfa3d1311':'8eccfdec4f1047e9ba6b5ad2586d4a3867fcc6e6',
 'a44ce268c39170dfd377b25c75aa3648fcf3476e':'897af62a263e05ba80ac7e8a1a4f2cd6eb2929bf',
 'e1ea525273aa2181e7357ca84a774ac2fb30ced0':'79d6e0cda4343e8797ead152def6ade91ec84127',
 '58cfe0f51bc05bb0ee2ed09368a9b64679358c63':'18d10d013ca111af63668842f3a22c646a7f1da5',
 'ecc2c5d95997bfb68dd2242bca4146184e0485f3':'721490f32afde3d4d8e2b26b42d65c7ef37a5960',
 'f19f7feee0f63da34a20607a8cae59191180aa7c':'dbe8322c0b7233835594c4d0cf29cc9a25949bac',
 '53b842df817d37b006809d73f9b6195348d32cc2':'19a12a6b76f89ee6c170051bc34f50290295f406',
 'fa7323d9e1973a85856e93f4e9bf6ac41d3098a5':'8658d5a3d9ea9d4b01f666318e2727a11a407907',
}
OWNER_ARCHIVE_TREES={
 'YehorBabenko88/bybit-cluster-grid':GRID_ARCHIVE_TREES,
 'YehorBabenko88/math':{
  'a5868944bf1bae813403a32b22d329c1da6f8238':'a7bde29a8ae5ae4e9587c7b7ddac2821dffc65dc'},
 'YehorBabenko88/Terminan':{
  '75a906d36574bfdc19acd966e79a6c168dc71ad4':'65da122388e0140cddb5b87cae9ccf0023c5227b',
  'd7df874f0d9b2561749e686d4419f8e1538c84d0':'9de0d6e081f2fd594de794e55805a8833561a4be',
  '81793290113a457ee8c038600639c3b8cbe78020':'bfd17eb140603273763ae60be377e1821b0c033a'},
 'YehorBabenko88/unified-system':{
  '01d7cf17f47a6bfa930a36808a4b0065c5f0f053':'599f39e91ea83fb1233b3bd5fb407755626b9468'},
}

CANONICAL_PROFILE=dict(os_id='ubuntu',os_version_id='24.04',machine='x86_64',python=(3,13))

def canonical_build_profile():
 """Exact canonical build cell (MASTER r87: Ubuntu 24.04 x86_64 CPython 3.13); refuse anything else."""
 import platform
 try:release=platform.freedesktop_os_release()
 except OSError:release={}
 profile=dict(os_id=release.get('ID'),os_version_id=release.get('VERSION_ID'),machine=platform.machine(),
              python=tuple(sys.version_info[:2]),implementation=sys.implementation.name)
 expected=dict(CANONICAL_PROFILE,implementation='cpython')
 if profile!=expected:raise ValueError('UNI_CANONICAL_BUILD_PLATFORM')
 return dict(profile,python_full=sys.version.split()[0],platform=platform.platform(),
             image_os=os.environ.get('ImageOS'),image_version=os.environ.get('ImageVersion'))

def qualify_uni_declared_dependencies(fence,out,wheel,python,scratch):
 """Canonical Ubuntu 3.13 receipt; full runtime/API remains a separate gate."""
 import platform
 build_profile=canonical_build_profile()
 from urllib.parse import unquote,urlsplit
 lock_name='docs/ci/requirements-unittest.lock'
 source_name='docs/ci/unittest-dependencies.source.json'
 lock_raw=fence.blobs[fence.files[lock_name]]
 source_raw=fence.blobs[fence.files[source_name]]
 catalogue=json.loads(source_raw)
 approved={}
 for package,spec in catalogue['packages'].items():
  for item in spec['wheels']:
   if item['filename'] in approved:raise ValueError('UNI_DEPENDENCY_CATALOG_DUPLICATE')
   approved[item['filename']]=(package,spec['version'],item['sha256'],item['bytes'])
 bundle=out/'uni-declared-dependencies';bundle.mkdir()
 lock=scratch/'reviewed-unittest.lock';lock.write_bytes(lock_raw)
 all_wheels=scratch/'verified-wheelhouse';all_wheels.mkdir()
 # Use the sole integrated lock, not a second hand-maintained dependency lock.
 call([python,'-m','pip','download','--only-binary=:all:','--require-hashes','--dest',all_wheels,'-r',lock],cwd=scratch)
 for path in all_wheels.iterdir():
  entry=approved.get(path.name)
  if entry is None or hashlib.sha256(path.read_bytes()).hexdigest()!=entry[2] or path.stat().st_size!=entry[3]:
   raise ValueError('UNI_DEPENDENCY_SOURCE_RECEIPT_MISMATCH')
 report=scratch/'resolve.json'
 call([python,'-m','pip','install','--dry-run','--ignore-installed','--no-index','--only-binary=:all:',
       '--find-links',all_wheels,'--report',report,wheel],cwd=scratch)
 resolution=json.loads(report.read_bytes())
 selected=[];owner_seen=False;deps=bundle/'deps';deps.mkdir()
 norm=lambda name:re.sub(r'[-_.]+','-',name).lower()
 for item in resolution['install']:
  location=urlsplit(item['download_info']['url'])
  if location.scheme!='file' or location.netloc not in ('','localhost'):raise ValueError('UNI_NONLOCAL_RESOLUTION')
  name=pathlib.Path(unquote(location.path)).name
  digest=item['download_info']['archive_info']['hashes']['sha256']
  metadata=item['metadata']
  if name==wheel.name:
   if owner_seen or digest!=hashlib.sha256(wheel.read_bytes()).hexdigest() or norm(metadata['name'])!='unified-system':
    raise ValueError('UNI_RESOLVED_OWNER_MISMATCH')
   owner_seen=True;continue
  path=all_wheels/name
  entry=approved.get(name)
  if entry is None or not path.is_file() or digest!=entry[2] or norm(metadata['name'])!=norm(entry[0]) or metadata['version']!=entry[1]:
   raise ValueError('UNI_RESOLVED_DEPENDENCY_MISMATCH')
  if any(norm(x['name'])==norm(entry[0]) for x in selected):raise ValueError('UNI_DUPLICATE_DEPENDENCY')
  shutil.copyfile(path,deps/name)
  selected.append(dict(name=entry[0],version=entry[1],filename=name,sha256=digest,bytes=entry[3]))
 if not owner_seen or not selected:raise ValueError('UNI_DECLARED_CLOSURE_EMPTY')
 selected.sort(key=lambda x:norm(x['name']))
 # Derived, artifact-specific receipt; source of authority remains existing lock/catalogue.
 derived=bundle/'requirements.lock'
 derived.write_text(''.join(f"{x['name']}=={x['version']} --hash=sha256:{x['sha256']}\n" for x in selected),encoding='utf8')
 call([python,'-m','pip','install','--no-index','--find-links',deps,'--only-binary=:all:','--require-hashes','-r',derived],cwd=scratch)
 with (bundle/'pip-check.log').open('wb') as log:
  call([python,'-I','-m','pip','check'],cwd=scratch,stdout=log,stderr=subprocess.STDOUT)
 # Deliberately keep missing operational capabilities visible, including non-wheel source resources.
 probe="import importlib.util,json,pathlib,sysconfig; site=pathlib.Path(sysconfig.get_paths()['purelib']); print(json.dumps({'roots':{n:importlib.util.find_spec(n) is not None for n in ('httpx','cryptography','yaml','tzdata','integration','jsonschema','psutil','psycopg','market_data','terminan','market_math','grid')},'resources':{p:(site/p).is_file() for p in ('release/contracts/control-mux-closed-review4/control-mux-closed.schema.json','docs/control-mux/contracts/reconciliation-v3-review2.schema.json','unified_system/control_mux/contracts/control-mux-closed.schema.json','unified_system/control_mux/contracts/reconciliation-v3-review2.schema.json')}}))"
 result=json.loads(subprocess.check_output([str(python),'-I','-B','-c',probe],cwd=scratch,text=True,timeout=30))
 if not all(result['roots'][n] for n in ('httpx','cryptography','yaml','tzdata')) or any(result['roots'][n] for n in ('market_data','terminan','market_math','grid')):
  raise ValueError('UNI_DECLARED_IMPORT_SCOPE_MISMATCH')
 receipt=dict(schema='unified.uni-declared-dependency-receipt.v1',declared_closure='PASS_SCOPED',
              runtime_closure='BLOCKED',api_isolation='BLOCKED',native_installation='NOT_RUN',release_status='NO_GO',
              platform=platform.platform(),os_release=platform.freedesktop_os_release(),python=sys.version,build_profile=build_profile,
              source_lock_sha256=hashlib.sha256(lock_raw).hexdigest(),source_catalogue_sha256=hashlib.sha256(source_raw).hexdigest(),
              derived_lock_sha256=hashlib.sha256(derived.read_bytes()).hexdigest(),wheel_sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
              dependencies=selected,installed_inventory=result,run_id=os.environ.get('GITHUB_RUN_ID'),job=os.environ.get('GITHUB_JOB'),attempt=os.environ.get('GITHUB_RUN_ATTEMPT'))
 (bundle/'receipt.json').write_text(json.dumps(receipt,sort_keys=True,indent=2)+'\n',encoding='utf8')
 return receipt

def build_uni_preview(fence,head,out,build_python,rel):
 """Build the existing UNI Python owner independently; not runtime/API admission."""
 import ast,base64,csv,io
 packages=('unified_system/','scheduler_components/')
 sql_prefix='sql/collector/'
 selected={name:fence.blobs[blob] for name,blob in fence.files.items()
           if name=='pyproject.toml' or name.startswith(packages) or name.startswith(sql_prefix)}
 required={'pyproject.toml','unified_system/__init__.py','unified_system/__main__.py',
           'unified_system/windows-toolchain.catalog.json','scheduler_components/__init__.py',
           sql_prefix+'001_collector_metadata_v1.sql',sql_prefix+'readback_v1.sql'}
 if not required<=selected.keys():raise ValueError('UNI_PACKAGE_SOURCE_REQUIRED')
 peer_roots={'market_data','grid','market_math','market_compute_api','history_statistics',
             'math_backtest','terminan','strattester','meta_analyse'}
 foreign=[];external=set()
 for name,raw in sorted(selected.items()):
  if not name.endswith('.py'):continue
  for node in ast.walk(ast.parse(raw,filename=name)):
   roots=([alias.name.split('.')[0] for alias in node.names] if isinstance(node,ast.Import)
          else [node.module.split('.')[0]] if isinstance(node,ast.ImportFrom) and node.level==0 and node.module else [])
   for root in roots:
    if root in peer_roots:foreign.append(dict(path=name,line=node.lineno,root=root))
    elif root not in sys.stdlib_module_names and root not in {'unified_system','scheduler_components'}:external.add(root)
 wheels=out/'uni-wheels';wheels.mkdir()
 with tempfile.TemporaryDirectory(prefix='uni-preview-',dir=out) as scratch:
  scratch=pathlib.Path(scratch);source=scratch/'source';source.mkdir()
  for name,raw in selected.items():
   path=source/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
  call([build_python,'-m','pip','wheel','--no-index','--no-deps','--no-build-isolation','--wheel-dir',wheels,source],
       env={**os.environ,'SOURCE_DATE_EPOCH':'315532800'})
  files=list(wheels.glob('*.whl'))
  if len(files)!=1:raise ValueError('ONE_UNI_WHEEL_REQUIRED')
  wheel=files[0];members={}
  with zipfile.ZipFile(wheel) as archive:
   names=archive.namelist()
   if len(names)!=len(set(names)):raise ValueError('DUPLICATE_UNI_WHEEL_MEMBER')
   records=[n for n in names if n.endswith('.dist-info/RECORD')]
   if len(records)!=1:raise ValueError('UNI_RECORD_REQUIRED')
   record=records[0];rows=list(csv.reader(io.StringIO(archive.read(record).decode('utf-8'))))
   if any(len(row)!=3 for row in rows) or len(rows)!=len(names) or {row[0] for row in rows}!=set(names):raise ValueError('UNI_RECORD_CLOSURE')
   for name,digest,size in rows:
    raw=archive.read(name)
    if name==record:
     if digest or size:raise ValueError('UNI_RECORD_SELF_HASH')
    elif digest!='sha256='+base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=') or size!=str(len(raw)):
     raise ValueError('UNI_RECORD_MISMATCH')
    if name.startswith(packages):source_name=name
    elif '.data/data/share/unified-system/sql/collector/' in name:
     source_name=sql_prefix+name.rsplit('/',1)[1]
    elif name.startswith(record.rsplit('/',1)[0]+'/'):continue
    else:raise ValueError('FOREIGN_UNI_WHEEL_MEMBER')
    if source_name in members or selected.get(source_name)!=raw:raise ValueError('UNI_RAW_SOURCE_MISMATCH')
    members[source_name]=hashlib.sha256(raw).hexdigest()
  if set(members)!=set(selected)-{'pyproject.toml'}:raise ValueError('UNI_SOURCE_MEMBER_CLOSURE')
  envdir=scratch/'installed';venv.EnvBuilder(with_pip=True).create(envdir);python=envdir/rel
  call([python,'-m','pip','install','--no-index','--no-deps',wheel],cwd=scratch)
  smoke="import importlib.util,pathlib,sysconfig,unified_system,scheduler_components; site=pathlib.Path(sysconfig.get_paths()['purelib']).resolve(); assert all(pathlib.Path(m.__file__).resolve().is_relative_to(site) for m in (unified_system,scheduler_components)); assert all(importlib.util.find_spec(n) is None for n in "+repr(sorted(peer_roots)) + "); print('UNI_OWNER_IMPORTS_ONLY')"
  with (out/'uni-wheel-preview.log').open('wb') as log:
   call([python,'-I','-B','-c',smoke],cwd=scratch,stdout=log,stderr=subprocess.STDOUT)
   call([python,'-I','-B','-m','unified_system','--help'],cwd=scratch,stdout=log,stderr=subprocess.STDOUT)
   refused=subprocess.run([str(python),'-I','-B','-m','unified_system','--config',str(scratch/'missing.json')],cwd=scratch,stdout=log,stderr=subprocess.STDOUT,timeout=30)
   if refused.returncode!=1:raise ValueError('UNI_MISSING_CONFIG_NOT_REFUSED')
  declared={'declared_closure':'NOT_RUN','reason':'SEPARATE_CANONICAL_UBUNTU_3_13_CELL'}
  if sys.platform=='linux' and sys.version_info[:2]==(3,13):
   declared=qualify_uni_declared_dependencies(fence,out,wheel,python,scratch)
  proof=dict(schema='unified.uni-wheel-preview.v1',head=head,tree=fence.git('rev-parse','HEAD^{tree}').decode().strip(),
             wheel=dict(file=wheel.name,bytes=wheel.stat().st_size,sha256=hashlib.sha256(wheel.read_bytes()).hexdigest()),
             raw_members_sha256=members,scope='RAW_WHEEL_AND_SELECTED_NO_DEPS_IMPORT_CLI_ONLY',
             foreign_static_imports=foreign,external_static_roots=sorted(external),
             api_isolation='BLOCKED' if foreign else 'NOT_RUN',dependency_closure='BLOCKED',declared_dependencies=declared,
             native_installation='NOT_RUN',release_status='NO_GO',execution_authority=False,trading_authorized=False)
  (out/'uni-wheel-preview.json').write_text(json.dumps(proof,sort_keys=True,indent=2)+'\n',encoding='utf8')
  return proof

def main(argv=None,*,suite='all',cohort_file='integration/four_owner/cohort.json',runner_file='integration/four_owner/run_installed.py'):
 parser=argparse.ArgumentParser(description=__doc__)
 for name in ('root-head','market-data','math','terminan','out'):parser.add_argument('--'+name,required=True)
 parser.add_argument('--mode',choices=('sdk','scientific-runtime'),default='sdk')
 args=parser.parse_args(argv)
 if not (sys.flags.isolated and sys.dont_write_bytecode):raise ValueError('ISOLATED_NO_BYTECODE_REQUIRED')
 if os.environ.get('GITHUB_ACTIONS')!='true' or os.environ.get('RUNNER_ENVIRONMENT')!='github-hosted':raise ValueError('HOSTED_SOURCE_QUALIFICATION_ONLY')
 paths={'unified_system':ROOT,'market_data':pathlib.Path(args.market_data).absolute(),'math':pathlib.Path(args.math).absolute(),'terminan':pathlib.Path(args.terminan).absolute()}
 out=pathlib.Path(args.out).absolute()
 require_external_output(out,paths.values())
 if out.exists() or any(out.resolve().is_relative_to(p.resolve()) for p in paths.values()) or len({p.resolve() for p in paths.values()})!=4:raise ValueError('FRESH_EXTERNAL_COHORT_OUTPUT_REQUIRED')
 out.mkdir();cache=out/'cache';sys.pycache_prefix=str(cache);sys.path.insert(0,str(ROOT))
 from integration.four_owner.contracts import bind_heads
 from integration.source_guard import SourceFence
 cohort_path=ROOT/cohort_file;runner_path=ROOT/runner_file
 if not cohort_path.resolve().is_relative_to(ROOT) or not runner_path.resolve().is_relative_to(ROOT):raise ValueError('QUALIFICATION_INPUT_OUTSIDE_ROOT')
 manifest=json.loads(cohort_path.read_bytes());heads=bind_heads(manifest,args.root_head)
 report=dict(schema='unified.four-owner.source-qualification.v1',qualification='FAIL_INCOMPLETE',release_status='NO_GO',mode=args.mode,suite=suite,sources=heads,scope='SYNTHETIC_SOURCE_CONSISTENCY_ONLY',source_authenticity='NOT_EVALUATED',point_in_time_availability='UNKNOWN',native_installation='NOT_RUN',physical='NOT_RUN',production='NO_GO',execution_authority=False,trading_authorized=False)
 fences={}
 try:
  fences={name:SourceFence(path,heads[name],isolated_cache=cache) for name,path in paths.items()}
  before={name:fence.check() for name,fence in fences.items()};report['source_before']=before
  for module in (sys.modules['integration.source_guard'],sys.modules['integration.four_owner.contracts']):fences['unified_system'].module(module)
  fences['unified_system'].file(__file__,python=True);fences['unified_system'].file(cohort_path);fences['unified_system'].file(runner_path,python=True)
  if manifest.get('enforce_repository_origins') is True:report['source_origins_before']={name:require_source_origin(fence,manifest['sources'][name]['repository']) for name,fence in fences.items()}
  if args.mode=='scientific-runtime':
   config=manifest['scientific_runtime'];test=paths['math']/config['test'];fences['math'].file(test)
   node=shutil.which('node')
   if not node:raise ValueError('PINNED_NODE_RUNTIME_REQUIRED')
   result=subprocess.run([node,'--test','--test-reporter=tap',str(test)],cwd=paths['math'],capture_output=True,text=True,timeout=90)
   (out/'scientific-runtime.log').write_text(result.stdout+result.stderr,encoding='utf8')
   counts={key:int(value) for key,value in re.findall(r'^# (tests|pass|fail|cancelled|skipped|todo) (\d+)$',result.stdout,re.M)}
   names=re.findall(r'^# Subtest: (.+)$',result.stdout,re.M)
   if result.returncode or counts!={'tests':6,'pass':6,'fail':0,'cancelled':0,'skipped':0,'todo':0} or sorted(names)!=sorted(config['case_ids']):raise ValueError('EXACT_SCIENTIFIC_RUNTIME_CASES_FAILED')
   report.update(qualification='PASS_SCOPED',scope=config['scope'],scientific_counts=counts,scientific_case_ids=names)
  else:
   builder=out/'builder';venv.EnvBuilder(with_pip=True).create(builder);rel='Scripts/python.exe' if os.name=='nt' else 'bin/python';build_python=builder/rel
   call([build_python,'-m','pip','install','--no-deps','--only-binary=:all:','setuptools=='+manifest['builders']['setuptools'],'wheel=='+manifest['builders']['wheel']])
   wheels=out/'wheels';wheels.mkdir();bindings={};built={}
   for owner in ('market_data','math','terminan'):
    spec=manifest['sources'][owner];fence=fences[owner];source=out/'build-source'/owner
    selected=[name for name in fence.files if any(name==prefix or prefix.endswith('/') and name.startswith(prefix) for prefix in spec['build_members'])]
    for name in selected:
     target=source/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(fence.blobs[fence.files[name]])
    package=tomllib.loads((source/'pyproject.toml').read_text(encoding='utf8'))
    if package['build-system']['build-backend']!='setuptools.build_meta' or 'backend-path' in package['build-system'] or package['project']['name']!=spec['distribution'] or package['project']['version']!=spec['metadata_version'] or package['project'].get('dynamic'):raise ValueError('STATIC_REVIEWED_SDK_BACKEND_REQUIRED')
    call([build_python,'-m','pip','wheel','--no-index','--no-deps','--no-build-isolation','--wheel-dir',wheels,source],env={**os.environ,'SOURCE_DATE_EPOCH':'315532800'})
    files=list(wheels.glob(spec['distribution'].replace('-','_')+'-*.whl'))
    if len(files)!=1:raise ValueError('ONE_CANONICAL_WHEEL_REQUIRED')
    wheel=files[0];entries=[]
    with zipfile.ZipFile(wheel) as archive:
     for name in archive.namelist():
      if name.endswith('/') or '.dist-info/' in name:continue
      if (owner=='math' and name not in ('market_math.py','market_compute_api.py','history_statistics.py') or owner!='math' and not name.startswith(spec['package']+'/')):raise ValueError('SDK_NAMESPACE_OWNER_MISMATCH')
      source_name='python/'+name if owner=='math' else name
      if source_name not in fence.files or archive.read(name)!=fence.blobs[fence.files[source_name]]:raise ValueError('WHEEL_NOT_EXACT_COMMITTED_SOURCE')
      if name in bindings:raise ValueError('DUPLICATE_SDK_MODULE_OWNER')
      if name.split('/')[0] in ('grid','strattester','meta_analyse') or name=='market_profile_math.py':raise ValueError('RETIRED_MODULE_IN_WHEEL')
      bindings[name]=dict(owner=owner,commit=heads[owner],source_path=source_name,sha256=hashlib.sha256(archive.read(name)).hexdigest());entries.append(name)
    built[owner]=dict(file=str(wheel),sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),raw_members=entries)
   report['uni_wheel_preview']=build_uni_preview(fences['unified_system'],heads['unified_system'],out,build_python,rel)
   root_bindings={name:record['raw_sha256'] for name,record in before['unified_system']['runtime_files'].items()}
   (out/'root-bindings.json').write_text(json.dumps(root_bindings,sort_keys=True),encoding='utf8')
   (out/'sdk-bindings.json').write_text(json.dumps(bindings,sort_keys=True,indent=2),encoding='utf8')
   installed=out/'installed';venv.EnvBuilder(with_pip=True).create(installed);python=installed/rel
   call([python,'-m','pip','install','--no-index','--no-deps',*[built[name]['file'] for name in ('market_data','math','terminan')]])
   site=subprocess.check_output([python,'-I','-B','-c','import sysconfig;print(sysconfig.get_paths()["purelib"])'],text=True).strip()
   child_cache=out/('causal-import-cache' if suite=='causal' else 'sdk-import-cache')
   command=[python,'-I','-S','-B','-X','pycache_prefix='+str(child_cache),runner_path,'--root',ROOT,'--site',site,'--bindings',out/'sdk-bindings.json','--root-bindings',out/'root-bindings.json','--out',out,'--suite',suite,'--cache',child_cache]
   with (out/'installed-tests.log').open('wb') as log:call(command,cwd=out,stdout=log,stderr=subprocess.STDOUT)
   proof=json.loads((out/'installed-tests.json').read_bytes())
   if proof['status']!='PASS_SCOPED':raise ValueError('INSTALLED_SDK_SCOPE_FAILED')
   report.update(qualification='PASS_SCOPED',sdk_wheels=built,installed_test_report=proof)
 except BaseException as exc:
  report['qualification']='FAIL';report['error_type']=type(exc).__name__
  raise
 finally:
  post={};post_errors=[]
  for name,fence in fences.items():
   if fence.before is not None:
    try:post[name]=fence.finish()
    except BaseException as exc:post_errors.append(dict(owner=name,error_type=type(exc).__name__))
  if manifest.get('enforce_repository_origins') is True and not post_errors:
   try:
    report['source_origins_after']={name:require_source_origin(fence,manifest['sources'][name]['repository']) for name,fence in fences.items()}
    if 'source_origins_before' in report and report['source_origins_after']!=report['source_origins_before']:post_errors.append(dict(owner='all',error_type='SOURCE_ORIGIN_CHANGED'))
   except BaseException as exc:post_errors.append(dict(owner='all',error_type=type(exc).__name__))
  report['source_after']=post
  if post_errors:report['qualification']='FAIL';report['source_post_errors']=post_errors
  (out/'evidence.json').write_text(json.dumps(report,sort_keys=True,indent=2)+'\n',encoding='utf8')
  if post_errors:raise ValueError('SOURCE_POSTCHECK_FAILED')
 print(json.dumps(dict(qualification=report['qualification'],release_status='NO_GO',sources=heads,scope=report['scope'])))
 return 0
if __name__=='__main__':raise SystemExit(main())
