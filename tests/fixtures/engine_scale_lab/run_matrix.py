#!/usr/bin/env python3
"""Run the compiled fixture without changing machines, installing tools or claiming mobile evidence."""
import argparse,hashlib,json,os,pathlib,statistics,subprocess,time,uuid
from verify_timestamps import verify as verify_timestamps
p=argparse.ArgumentParser()
p.add_argument('--build',type=pathlib.Path,required=True)
p.add_argument('--out',type=pathlib.Path,required=True)
p.add_argument('--device-uuid', help='Select the exact Vulkan device for all GPU attempts')
a=p.parse_args();a.out.mkdir(parents=True,exist_ok=False)
root=pathlib.Path(__file__).resolve().parent
repo=root.parents[2]
sha=subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
dirty=subprocess.check_output(['git','-C',str(repo),'status','--porcelain'],text=True).strip()
sha256=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
def executable(name):
 return a.build / (name + ('.exe' if os.name=='nt' else ''))

manifest={'layer':'VulkanIntegration','source_sha':sha,'source_dirty':bool(dirty),
 'binary_sha256':sha256(executable('engine_scale_lab')),'fixture_files':{str(f.relative_to(root)):sha256(f) for f in sorted(root.rglob('*')) if f.is_file() and 'build' not in f.relative_to(root).parts and '__pycache__' not in f.relative_to(root).parts},
 'environment':{k:os.environ.get(k) for k in ['VK_DRIVER_FILES','VK_ICD_FILENAMES','VK_LAYER_PATH','VK_LAYER_ENABLES']},
 'mobile_status':'NOT_RUN','performance_claim':'Diagnostic synchronized correctness run includes readbacks; no speedup or thermal claim',
 'runs':[]}
commands = [
    ('host', ['host_contracts']),
    ('1k', ['engine_scale_lab', '--instances', '1000']),
    ('10k', ['engine_scale_lab', '--instances', '10000']),
    ('100k', ['engine_scale_lab', '--instances', '100000']),
    ('forced-low', ['engine_scale_lab', '--instances', '1000', '--force-low']),
    ('disable-first-instance', ['engine_scale_lab', '--instances', '1000',
                                '--disable-feature', 'firstInstance']),
    ('disable-multi-draw-indirect', ['engine_scale_lab', '--instances', '1000',
                                     '--disable-feature', 'multiDrawIndirect']),
    ('disable-draw-indirect-count', ['engine_scale_lab', '--instances', '1000',
                                     '--disable-feature', 'drawIndirectCount']),
]
DISABLED = {'disable-first-instance': 'firstInstance',
            'disable-multi-draw-indirect': 'multiDrawIndirect',
            'disable-draw-indirect-count': 'drawIndirectCount'}
attempts = []
for name, args in commands:
    command = [str(executable(args[0])), *args[1:]]
    if name != 'host':
        command += ['--shaders', str(a.build / 'shaders'), '--artifacts', str(a.out / (name + '-images'))]
        if a.device_uuid:
            command += ['--device-uuid', a.device_uuid]
    attempts.append({'attempt_id': str(uuid.uuid4()), 'name': name, 'command': command})
plan = a.out / 'run-plan-v22.json'
plan.write_text(json.dumps({'schema': 'engine-scale-diagnostic-plan-v22', 'mode': 'diagnostic',
                            'registered_unix_ns': time.time_ns(), 'source_sha': sha,
                            'binary_sha256': manifest['binary_sha256'],
                            'shader_sha256': {path.name: sha256(path) for path in sorted((a.build / 'shaders').glob('*.spv'))},
                            'attempts': attempts}, indent=2) + '\n', encoding='utf-8')
plan_sha = sha256(plan)


def journal(attempt, event, **fields):
    row = {'schema': 'engine-scale-attempt-v22', 'plan_sha256': plan_sha,
           'attempt_id': attempt['attempt_id'], 'name': attempt['name'],
           'event': event, 'wall_unix_ns': time.time_ns(), **fields}
    with (a.out / 'run-ledger.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(row, separators=(',', ':')) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


active = None
try:
 for attempt in attempts:
  name,cmd=attempt['name'],attempt['command']
  journal(attempt,'started')
  active=attempt
  exit_code=None
  start=time.monotonic()
  with (a.out/(name+'.jsonl')).open('w') as stdout,(a.out/(name+'.stderr')).open('w') as stderr:
   result=subprocess.run(cmd,stdout=stdout,stderr=stderr,timeout=600,check=False)
  exit_code=result.returncode
  rows=[json.loads(line) for line in (a.out/(name+'.jsonl')).read_text().splitlines() if line.startswith('{')]
  status='PASS' if result.returncode==0 and rows and rows[-1].get('status')=='PASS' else 'FAIL'
  timings=[r['host_wall_ms_with_readbacks'] for r in rows if 'host_wall_ms_with_readbacks' in r]
  rec={'name':name,'command':cmd,'exit_code':result.returncode,'status':status,'elapsed_seconds':time.monotonic()-start,'stdout_sha256':sha256(a.out/(name+'.jsonl')),'stderr_sha256':sha256(a.out/(name+'.stderr')),'device':next((r for r in rows if 'device' in r),None),
       'capability_snapshot':next((r['capability_snapshot'] for r in rows if 'capability_snapshot' in r),None)}
  if status=='PASS' and name!='host':
   if a.device_uuid and (rec['capability_snapshot'] or {}).get('device_uuid')!=a.device_uuid:
    raise ValueError('run did not select the requested Vulkan device UUID')
   rec['diagnostic_timestamps']=verify_timestamps(rows,rec['capability_snapshot'])
   if name in DISABLED:
    capability=rec['capability_snapshot'] or {}
    feature=DISABLED[name]
    must_be_off={feature} | ({'drawIndirectCount'} if feature=='firstInstance' else set())
    if capability.get('disabled_features') != [feature] or any(
            (capability.get('enabled') or {}).get(field) for field in must_be_off):
     raise ValueError(f'{name}: disabled feature was not recorded as off')
  if timings:
   values=sorted(timings);rec['diagnostic_mixed_path_wall_ms']={'p50':statistics.median(values),'p95':values[min(len(values)-1,int(len(values)*.95))],'p99':values[min(len(values)-1,int(len(values)*.99))],'not_fair_performance_comparison':True}
  manifest['runs'].append(rec)
  journal(attempt,'finished',status=status,exit_code=exit_code)
  active=None
  if status!='PASS':raise RuntimeError('Failed '+name+'; original output retained')
 manifest['status']='PASS'
except Exception as exc:
 if active is not None:
  journal(active,'finished',status='TIMEOUT' if isinstance(exc,subprocess.TimeoutExpired) else 'FAILED',
          exit_code=exit_code,error=str(exc))
 manifest['status']='FAIL';manifest['error']=str(exc)
finally:
 manifest['artifacts']={str(f.relative_to(a.out)):sha256(f) for f in sorted(a.out.rglob('*')) if f.is_file()}
 (a.out/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
print(json.dumps({'status':manifest['status'],'runs':[{k:r[k] for k in ['name','status','exit_code']} for r in manifest['runs']]}))
raise SystemExit(manifest['status']!='PASS')
