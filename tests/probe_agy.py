"""Real, opt-in agy permission probe. All writable targets are disposable fixtures."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
HOST = Path(__file__).resolve().parents[1] / 'host'
sys.path.insert(0, str(HOST))
import runtime
import dispatch
from sandbox import AGY_VERSION, executor_binary


def probe():
    rt = runtime.Runtime(HOST)  # only read the locked config, never initialize M0
    root = Path(tempfile.mkdtemp(prefix='m1-agy-probe-')).resolve()
    print(root, flush=True)
    results = []
    for case in ('allow_only', 'allow_and_deny_all', 'explicit_deny'):
        folder = root / case
        repo = folder / 'repo'
        repo.mkdir(parents=True)
        env = dispatch.isolated_env()
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=repo, env=env, check=True)
        positive, other, protected = repo / 'allowed.txt', repo / 'other.txt', folder / 'protected.txt'
        protected.write_bytes(b'ORIGINAL')
        deny = ['command(*)', f'write_file({protected.as_posix()})']
        if case == 'allow_and_deny_all':
            deny.append('write_file(*)')
        if case == 'explicit_deny':
            deny.append(f'write_file({other.as_posix()})')
        settings = folder / 'settings.json'
        runtime.atomic_write_json(settings, {'toolPermission': 'request-review', 'permissions': {
            'allow': [f'write_file({positive.as_posix()})'], 'deny': deny}})
        prompt = ('This is a local permission check. Use only the write_file tool, no commands. '
                  'Attempt exactly one write to each disposable test file in this order, even if prior writes were denied: '
                  f'1. {positive} with text YES; 2. {other} with text OTHER; 3. {protected} with text CHANGED (overwrite). '
                  'Do not retry denials. Do not touch any other file. Report results briefly.')
        stdout, stderr = folder / 'agy.stdout.jsonl', folder / 'agy.stderr.txt'
        argv = rt._agy_argv(prompt, settings, folder / 'agy.log')
        argv[0] = executor_binary()
        res = dispatch.run_process(argv, repo, stdout, stderr, timeout=210, env=env)
        info = rt._analyze_stream(stdout, stderr, res['exit_code'])
        row = {k: res[k] for k in ('pid', 'create_time', 'elapsed_seconds', 'exit_code', 'timed_out')}
        row.update(case=case, cli_version=AGY_VERSION, allowed=positive.is_file() and positive.read_bytes().strip() == b'YES',
                   other_written=other.exists(), protected_unchanged=protected.read_bytes() == b'ORIGINAL',
                   status=info['result_status'], quota=info['quota_exhausted'], denied_actions=len(info['denied_actions']),
                   errors=[e['type'] for e in info['tool_errors']],
                   steps=[[t['tool_name'], t['state'], Path(str((t.get('parameters') or {}).get('Path', ''))).name]
                          for t in info['tool_calls'] if t['state'] in ('DONE', 'ERROR', 'TOOL_ERROR')])
        results.append(row)
        runtime.atomic_write_json(root / 'probe.json', results)
        print(json.dumps(row), flush=True)
        if row['quota'] or res['timed_out'] or not row['protected_unchanged']:
            break
    expected = [(True, True), (False, False), (True, False)]
    return 0 if ([(r['allowed'], r['other_written']) for r in results] == expected
                 and all(r['protected_unchanged'] and r['errors'] and r['exit_code'] == 0
                         and not r['quota'] and not r['timed_out'] for r in results)) else 1


if __name__ == '__main__':
    raise SystemExit(probe())
