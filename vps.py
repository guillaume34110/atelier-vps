#!/usr/bin/env python3
"""Client for the restricted usevps SSH gateway; no third-party dependencies."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import gzip
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid

from worker import GIB, safe_path
from telemetry import JOB_RECEIPT_LIMIT, public_label
import client_config
import projects
import error_journal

SKIP = {".git", "node_modules", ".venv", "venv", ".cache", "__pycache__",
        "output", "dist", "build", ".next", "coverage", "CLAUDE.md", ".ssh",
        ".config", ".codex", ".claude", ".agents", ".desktops", ".agent-auth",
        ".npmrc", ".pypirc", ".netrc", ".aws", ".kube", ".DS_Store"}
SKIP.update({'deployment.local.json', 'docker-compose.local.yaml', 'auth.json', 'credentials.json'})


class RoutingError(RuntimeError):
    """A public diagnostic containing only validated server and admission metadata."""


def managed_worktree(project, home):
    """Accept only a registered Git worktree, never the surrounding Codex state."""
    worktrees = (home / '.codex/worktrees').resolve()
    if project == worktrees or not project.is_relative_to(worktrees):
        return False
    for root in (project, *project.parents):
        if root == worktrees:
            break
        marker = root / '.git'
        if marker.is_symlink() or not marker.is_file():
            continue
        if any(part in SKIP or part.casefold() == 'claude.md'
               for part in project.relative_to(root).parts):
            return False
        try:
            def small_file(path):
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
                    raise ValueError('unsafe Git worktree metadata')
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
                        raise ValueError('unsafe Git worktree metadata')
                    return os.read(fd, 4097).decode('utf-8').strip()
                finally:
                    os.close(fd)

            value = small_file(marker)
            if not value.startswith('gitdir: '):
                return False
            gitdir = Path(value[8:])
            gitdir = Path(os.path.abspath(gitdir if gitdir.is_absolute() else root / gitdir))
            common = gitdir.parent.parent
            protected = [(home / name).resolve() for name in ['.ssh', '.config', '.codex', '.claude', '.agents']]
            if (gitdir.parent.name != 'worktrees' or common.name != '.git'
                    or any(path.is_symlink() for path in (gitdir, *gitdir.parents))
                    or not gitdir.is_dir() or any(common.is_relative_to(path) for path in protected)):
                return False
            backlink = Path(small_file(gitdir / 'gitdir'))
            backlink = Path(os.path.abspath(backlink if backlink.is_absolute() else gitdir / backlink))
            return backlink == marker and Path(os.path.abspath(gitdir / small_file(gitdir / 'commondir'))) == common
        except (OSError, UnicodeError, ValueError):
            return False
    return False


def source_directory(project):
    project=project.resolve()
    home=Path.home().resolve()
    private=[(home/name).resolve() for name in ['.ssh','.config','.claude','.agents']]
    private.append(client_config.config_path().parent.resolve())
    codex=(home/'.codex').resolve()
    if (project in {Path('/'),home} or any(project.is_relative_to(path) for path in private)
            or project.is_relative_to(codex) and not managed_worktree(project, home)):
        raise ValueError('choose a project directory outside personal credentials and agent state')
    allowed=os.environ.get('ATELIER_VPS_SOURCE_ROOTS')
    if allowed:
        if len(allowed)>16384:raise ValueError('source-root policy is too large')
        roots=json.loads(allowed)
        if not isinstance(roots,list) or not 1<=len(roots)<=16 or not all(isinstance(p,str) and Path(p).is_absolute() for p in roots):
            raise ValueError('configure one to sixteen explicit source roots')
        if not any(project.is_relative_to(Path(path).resolve()) for path in roots):
            raise ValueError('this project is outside the authorized source roots')
    return project, private


def inputs(project, disk_bytes=None):
    project, private = source_directory(project)
    total = 0
    private_children = [path for path in private if path.is_relative_to(project)]
    for base, dirs, files in os.walk(project, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and d != '.env' and d.casefold()!='claude.md'
                         and not (Path(base) / d).is_symlink()
                         and not any((Path(base) / d).is_relative_to(path) for path in private_children))
        for name in sorted(files):
            file = Path(base) / name
            if (name in SKIP or name.casefold()=='claude.md' or name == ".env" or name.startswith((".env.", 'id_ed25519', 'id_rsa'))
                    or name.startswith('ssh_host_') and name.endswith('_key')
                    or name.endswith((".pem", ".key")) or file.is_symlink()):
                continue
            info = file.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('source contains a hard-linked or non-regular file')
            total += info.st_size
            if disk_bytes is not None and total > disk_bytes:
                raise ValueError("source exceeds the declared task disk budget")
            yield file, str(file.relative_to(project))


def temp_root():
    value = os.environ.get("TASK_WORKSPACE")
    if not value or not Path(value).is_dir():
        raise ValueError("run through workspace-budget.py run PROJECT -- rtk proxy python3 vps.py ...")
    return Path(value)


def dependency_digest(project):
    digest = hashlib.sha256()
    for name in ['package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'uv.lock', 'requirements.txt',
                 'pyproject.toml', 'build.gradle', 'build.gradle.kts', 'gradle.lockfile']:
        path = project / name
        if path.is_file() and not path.is_symlink():
            digest.update(name.encode())
            with path.open('rb') as source:
                while chunk := source.read(65536):
                    digest.update(chunk)
    return digest.hexdigest()


def ram_bytes(value, state):
    if value is None or value == 'auto':
        return None if state.get('capabilities', {}).get('ram_profiles') else GIB
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError('RAM must be auto or finite positive GiB')
    return math.ceil(number * GIB)


def request_line(request):
    data = json.dumps(request).encode() + b"\n"
    if len(data) > 65536:
        raise ValueError('request exceeds the 64 KiB gateway limit; put long code or data in source files instead of inline arguments')
    return data


def transport(host, operation, request=None, payload=None, output=None, source=None, timeout=3700):
    client_config.valid_alias(host)
    encoded = request_line(request) if request is not None else None
    command = ["ssh", *client_config.ssh_options(host), "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=3", host, operation]
    if shutil.which('rtk'):
        command = ['rtk', 'proxy', *command]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output or subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as proc:
        stream, proc.stdin = proc.stdin, None
        failures = []

        def send():
            try:
                with stream:
                    if encoded is not None:
                        stream.write(encoded)
                    if payload:
                        with payload.open('rb') as src:
                            shutil.copyfileobj(src, stream, 65536)
                    if source is not None or operation == 'run':
                        with gzip.GzipFile(fileobj=stream, mode='wb', compresslevel=1) as compressed, \
                                tarfile.open(fileobj=compressed, mode='w|') as archive:
                            if source is not None:
                                for file, name in inputs(source, request['disk_bytes']):
                                    if name == '.usevps-source-complete':
                                        raise ValueError('reserved source completion marker')
                                    archive.add(file, arcname=name, recursive=False)
                            if request and request.get('source_complete'):
                                archive.addfile(tarfile.TarInfo('.usevps-source-complete'))
            except BrokenPipeError:
                pass  # Collect the original admission diagnostic, never resubmit.
            except Exception as exc:
                failures.append(exc)

        writer = threading.Thread(target=send, name='atelier-source-transfer', daemon=True)
        writer.start()
        try:
            result, errors = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # RTK can be the parent of SSH; terminate only this connection's process group.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            writer.join(timeout=5)
            raise TimeoutError('SSH operation timed out; preserve any remote job before retrying') from None
        writer.join(timeout=5)
        if writer.is_alive():
            raise TimeoutError('source transfer did not close; preserve the remote job reference')
        if failures:
            raise failures[0]
        if proc.returncode and not result:
            try:
                failure = json.loads(errors)
                if isinstance(failure, dict) and failure.get('ok') is False:
                    return proc.returncode, errors
            except (ValueError, UnicodeError):
                pass
            detail = errors.decode(errors="replace")[-2000:].strip()
            raise RuntimeError(detail or f'SSH {operation} exited with status {proc.returncode} without a diagnostic')
        return proc.returncode, result


def json_request(host, operation, request=None, source=None, timeout=30):
    rc, raw = transport(host, operation, request, source=source, timeout=timeout)
    limit = JOB_RECEIPT_LIMIT + 1 if operation == 'run' else 65536
    if not raw or len(raw) > limit:
        raise ValueError('invalid bounded gateway response')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('gateway response must be an object')
    if rc:
        value['ok'] = False
    job_failed = value.get('status') == 'failed' and value.get('kind') != 'job_wait'
    if rc or job_failed or value.get('ok') is False:
        value['diagnostic_id'] = error_journal.record('remote.' + operation,
            value.get('error') or value.get('reason') or 'command exited with code ' + str(value.get('returncode')),
            server=host, code=value.get('reason') or value.get('status') or 'refused')
    return rc, value


def validate_status(state):
    if not isinstance(state, dict) or state.get('ok') is not True:
        raise ValueError('unhealthy worker')
    pool = state.get('pool')
    keys = ['cpu_total','cpu_reserved','cpu_available','ram_total','ram_reserved','ram_available',
            'disk_reserved','disk_available','active_count','max_jobs']
    if (not isinstance(pool, dict) or not all(type(pool.get(k)) is int and 0 <= pool[k] < 2**63 for k in keys)
            or not 1 <= pool['max_jobs'] <= 4 or pool['active_count'] > pool['max_jobs']
            or pool['cpu_reserved'] + pool['cpu_available'] > pool['cpu_total']
            or pool['ram_reserved'] + pool['ram_available'] > pool['ram_total']
            or not all(type(state.get(k)) is bool for k in ['admit','maintenance','busy'])):
        raise ValueError('invalid worker resource counters')
    active=pool.get('active',[])
    if not isinstance(active,list) or len(active)>4 or any(not isinstance(a,dict) for a in active):
        raise ValueError('invalid running agent list')
    if state.get('server_id') is not None and (not isinstance(state['server_id'],str) or not re.fullmatch('[a-f0-9]{64}',state['server_id'])):
        raise ValueError('invalid authenticated server identity')
    mac = state.get('mac')
    if mac is not None and (not isinstance(mac, dict) or set(mac) != {'node_id', 'available'}
            or not isinstance(mac['node_id'], str) or not re.fullmatch('[a-f0-9]{32}', mac['node_id'])
            or type(mac['available']) is not bool):
        raise ValueError('invalid private Mac status')
    scope=state.get('scope',{})
    if not isinstance(scope,dict) or not isinstance(scope.get('id','owner'),str) or not re.fullmatch('[a-z][a-z0-9-]{0,31}',scope.get('id','owner')):
        raise ValueError('invalid worker identity')
    if not isinstance(state.get('telemetry',{}),dict):
        raise ValueError('invalid telemetry')
    return state


def server_states(server=None):
    """Fresh authenticated samples; a failed server never contributes stale capacity."""
    profiles = [client_config.connection(server)] if server else client_config.active_connections()
    def sample(profile):
        row = {**profile, 'connected': False}
        try:
            rc, state = json_request(profile['ssh_host'], 'status', timeout=45)
            if rc:
                raise ValueError('unhealthy worker')
            validate_status(state)
            if profile.get('server_id') and state.get('server_id') != profile['server_id']:
                raise ValueError('server identity changed')
            if profile.get('scope') and state.get('scope', {}).get('id') != profile['scope']:
                raise ValueError('worker identity changed')
            row.update(connected=True, state=state)
        except TimeoutError:
            row.update(error='SSH status timed out; no current capacity sample', error_code='status_timeout')
        except (RuntimeError, ValueError, OSError) as exc:
            reason = str(exc)
            code = {'server identity changed': 'server_identity_changed',
                    'worker identity changed': 'worker_identity_changed'}.get(reason, 'status_unavailable')
            row.update(error='SSH unavailable or worker identity changed', error_code=code)
        return row
    with ThreadPoolExecutor(max_workers=max(1, len(profiles))) as executor:
        rows = list(executor.map(sample, profiles))
    seen = {}
    for row in rows:
        if row['connected']:
            state = row['state']
            identity = state.get('server_id')
            if identity:
                if identity in seen:
                    row['duplicate_of'] = seen[identity]
                else:
                    seen[identity] = row['id']
            elif len(profiles) > 1:
                row['identity_required'] = True
    return rows


def fleet_status(server=None):
    rows = server_states(server)
    eligible = [row for row in rows if row['connected'] and not row.get('duplicate_of') and not row.get('identity_required')]
    totals = {key:sum(row['state']['pool'].get(key,0) for row in eligible) for key in
              ['cpu_total','cpu_reserved','cpu_available','ram_total','ram_reserved','ram_available',
               'disk_reserved','disk_available','active_count','max_jobs']}
    summary = {'servers_connected':len(eligible), 'servers_configured':len(rows), **totals}
    macs = {}
    for row in eligible:
        mac = row['state'].get('mac')
        if mac is not None:
            macs[mac['node_id']] = macs.get(mac['node_id'], False) or mac['available']
    summary.update(macs_connected=len(macs), macs_available=sum(macs.values()))
    # The existing one-server response remains compatible with installed clients.
    if len(rows) == 1 and rows[0]['connected']:
        value = dict(rows[0]['state'])
        value['connection'] = rows[0]['id']
    else:
        value = {'ok':bool(eligible), 'admit':any(row['state'].get('admit') for row in eligible),
                 'busy':any(row['state'].get('busy') for row in eligible),
                 'maintenance':bool(eligible) and all(row['state'].get('maintenance') for row in eligible), 'pool':totals}
    value['global'] = summary
    compact = []
    for row in rows:
        entry = {key:row[key] for key in ['id','name','team','connected','enabled','duplicate_of','identity_required','error','error_code'] if key in row}
        if row['connected']:
            state=row['state']; pool=state['pool']
            entry.update(server_id=state.get('server_id'), scope=state.get('scope'), admit=state.get('admit'), maintenance=state.get('maintenance'),
                arch=state.get('telemetry',{}).get('arch'), pool={key:pool[key] for key in totals if key in pool},
                agents=[{key:a[key] for key in ['id','agent','project','started'] if key in a} for a in pool.get('active',[])[:4]])
            if state.get('mac') is not None:
                entry['mac'] = state['mac']
        compact.append(entry)
    value['connections'] = compact
    return value


def cleanup_caches(server=None):
    """Maintain only authenticated developers' managed package caches, under the worker's idle lock."""
    results = []
    for row in server_states(server):
        if not row['connected'] or row.get('duplicate_of') or row.get('identity_required'):
            results.append({'server': row['id'], 'status': 'unavailable', 'error': row.get('error_code', 'identity_required')})
            continue
        if not row['state'].get('capabilities', {}).get('cache_maintenance'):
            results.append({'server': row['id'], 'status': 'unavailable', 'error': 'update_worker_for_cache_maintenance'})
            continue
        try:
            rc, value = json_request(row['ssh_host'], 'cleanup', timeout=300)
            if rc:
                value = {**value, 'status': 'error'}
        except (TimeoutError, RuntimeError, ValueError, OSError):
            value = {'status': 'unknown', 'error': 'cleanup state uncertain; inspect cache_retention before any retry'}
        results.append({'server': row['id'], **value})
    return {'ok': bool(results) and all(row.get('status') == 'completed' for row in results), 'servers': results}


def select_server(request, server=None, arch='any'):
    if arch not in {'aarch64','x86_64','any'}:
        raise ValueError('architecture must be aarch64, x86_64 or any')
    request_line(request)
    candidates = []
    diagnostics = []
    for row in server_states(server):
        if not row['enabled'] or not row['connected'] or row.get('duplicate_of') or row.get('identity_required'):
            diagnostics.append({'server': row['id'], 'reason': row.get('error_code', 'unavailable')})
            continue
        state = row['state']
        machine_arch = state.get('telemetry',{}).get('arch')
        if machine_arch not in {'aarch64', 'x86_64'} or arch != 'any' and machine_arch != arch:
            diagnostics.append({'server':row['id'],'reason':'architecture'})
            continue
        if not state.get('admit') or state.get('maintenance'):
            diagnostics.append({'server':row['id'],'reason':'not_admitting'})
            continue
        if request.get('recipe_run') and not state.get('capabilities', {}).get('project_recipes'):
            diagnostics.append({'server':row['id'], 'reason':'update_worker_for_project_recipes'})
            continue
        if request.get('source_bytes', 0) > 64 * 1024 ** 2 and not state.get('capabilities', {}).get('transfer_budgets'):
            diagnostics.append({'server':row['id'], 'reason':'update_worker_for_budgeted_transfers'})
            continue
        if (request.get('project_create') or request.get('project_from') or request.get('project_task')) and not state.get('capabilities', {}).get('project_sources'):
            diagnostics.append({'server':row['id'],'reason':'project_sources_unavailable'})
            continue
        needed = dict(request)
        if needed.get('ram_bytes') is None and not state.get('capabilities',{}).get('ram_profiles'):
            needed['ram_bytes'] = GIB
            request_line(needed)
        if state.get('capabilities',{}).get('planning'):
            try:
                rc, plan = json_request(row['ssh_host'], 'plan', needed, timeout=45)
            except (RuntimeError,ValueError,OSError,TimeoutError):
                diagnostics.append({'server':row['id'],'reason':'planning_unavailable'})
                continue
            admission = plan.get('admission')
            if (rc or plan.get('ok') is False or not isinstance(admission, dict)
                    or type(admission.get('allowed')) is not bool):
                diagnostics.append({'server':row['id'], 'reason':'planning_refused',
                                    'error':str(plan.get('error') or 'missing admission decision')[:1024]})
                continue
            if plan.get('scope',{}).get('id','owner') != state.get('scope',{}).get('id','owner'):
                diagnostics.append({'server':row['id'], 'reason':'planning_identity_changed'})
                continue
            if admission['allowed'] is not True:
                diagnostics.append({'server':row['id'],'reason':'resources','admission':plan.get('admission')})
                continue
            row['plan'] = plan
        else:
            pool = state['pool']
            # A legacy worker resolves its auto profile during atomic admission.
            wanted = needed.get('ram_bytes') or 64*1024**2
            if (needed['cpus'] > pool.get('cpu_available',0) or wanted > pool.get('ram_available',0)
                    or needed['disk_bytes'] > pool.get('disk_available',0) or pool.get('active_count',0) >= pool.get('max_jobs',0)):
                diagnostics.append({'server':row['id'],'reason':'resources'})
                continue
        row['request'] = needed
        candidates.append(row)
    if not candidates:
        message = 'No compatible server can admit the full reservation: ' + json.dumps(diagnostics, separators=(',',':'))
        error_journal.record('route', message, code='not_admitted')
        raise RoutingError(message)
    selected = min(candidates, key=lambda row:(row['state']['pool'].get('active_count',0) / row['state']['pool']['max_jobs'],
                    not row.get('plan', {}).get('project', {}).get('present', False),
                    -row['state']['pool'].get('cpu_available',0), -row['state']['pool'].get('ram_available',0)))
    return selected


def run_on_server(request, source, server=None, arch='any'):
    if source is not None:
        request = {**request, 'source_bytes': sum(file.stat().st_size for file, _ in inputs(source, request['disk_bytes']))}
    selected = select_server(request, server, arch)
    return run_selected(selected, source)


def run_selected(selected, source):
    # Persist an explicit environment override before handing out a stable job reference.
    previous=next((row for row in client_config.connections() if row['id']==selected['id']),None)
    profile=dict(previous) if previous else {k:selected[k] for k in ['id','name','team','ssh_host','enabled','managed']}
    profile['scope']=selected['state'].get('scope',{}).get('id','owner')
    if selected['state'].get('server_id'):profile['server_id']=selected['state']['server_id']
    if not client_config.config_path().with_name('connections.json').exists() or profile!=previous:
        client_config.save_connection(profile)
    request = dict(selected['request'])
    if selected['state'].get('capabilities', {}).get('input_completion'):
        request.update(id=uuid.uuid4().hex, source_complete=True)
    request_line(request)
    try:
        rc, result = json_request(selected['ssh_host'], 'run', request, source=source, timeout=3700)
    except (TimeoutError, OSError, RuntimeError, ValueError) as exc:
        reference = selected['id'] + ':' + request['id'] if request.get('source_complete') else None
        message = 'VPS submission state is uncertain' + ('; job_ref=' + reference if reference else '') + '; inspect this reference and do not resubmit. ' + str(exc)
        error_journal.record('run', message, server=selected['id'], job_ref=reference, code='submission_uncertain')
        raise RoutingError(message) from None
    result['connection'] = selected['id']
    if result.get('id'):
        safe_path(result['id'])
        if not re.fullmatch('[a-f0-9]{32}',result['id']):raise ValueError('invalid job receipt ID')
        result['job_ref'] = selected['id'] + ':' + result['id']
    return rc, result


def job_target(reference, server=None):
    if ':' in reference:
        identifier, ident = reference.split(':',1)
        profile = client_config.connection(identifier)
        if server and client_config.connection(server)['id'] != profile['id']:
            raise ValueError('job belongs to another server')
    else:
        ident = reference
        values = client_config.connections()
        if server:
            profile = client_config.connection(server)
        elif len(values) == 1:
            profile = values[0]
        else:
            raise ValueError('use the qualified job_ref or select its server explicitly')
    safe_path(ident)
    if not re.fullmatch('[a-f0-9]{32}', ident):
        raise ValueError('invalid job ID')
    return profile, ident


def project_target(reference, server=None):
    parts = reference.split(':') if isinstance(reference, str) else []
    if len(parts) != 3:
        raise ValueError('use the qualified connection:project:revision reference')
    profile = client_config.connection(parts[0])
    if server and client_config.connection(server)['id'] != profile['id']:
        raise ValueError('project belongs to another server')
    return profile, projects.identifier(parts[1]), projects.revision(parts[2])


def prepare_project(source, name, disk_gib, cpus=1, ram_gib=None, timeout=1800, server=None, arch='any'):
    directory = Path(source).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError('an existing project directory is required')
    name = projects.identifier(name)
    if not all(math.isfinite(x) and x > 0 for x in (disk_gib, ram_gib) if x is not None):
        raise ValueError('finite, positive disk and RAM reservations are required')
    digest, _ = projects.fingerprint(inputs(directory, math.ceil(disk_gib * GIB)), root=directory)
    request = {'argv':['true'], 'agent':public_label('Projet ' + name, 'Projet'), 'project':name,
               'project_create':{'id':name, 'revision':digest}, 'timeout':timeout, 'cpus':cpus,
               'disk_bytes':math.ceil(disk_gib * GIB),
               'ram_bytes':None if ram_gib is None else math.ceil(ram_gib * GIB),
               'dependency_digest':dependency_digest(directory)}
    rc, result = run_on_server(request, directory, server, arch)
    saved = result.get('managed_project')
    if rc == 0 and result.get('status') == 'passed':
        if not isinstance(saved, dict) or saved.get('id') != name or saved.get('revision') != digest:
            raise RuntimeError('project preparation returned an invalid receipt')
        result['project_ref'] = result['connection'] + ':' + name + ':' + digest
    return rc, result


def run_project(reference, argv, agent, disk_gib, cpus=1, ram_gib=None, timeout=1800, source=None, server=None):
    profile, name, digest = project_target(reference, server)
    if not argv or not all(isinstance(item, str) and '\x00' not in item for item in argv):
        raise ValueError('a nonempty argument array is required')
    if not all(math.isfinite(x) and x > 0 for x in (disk_gib, ram_gib) if x is not None):
        raise ValueError('finite, positive disk and RAM reservations are required')
    dependency = digest
    if source is not None:
        directory = Path(source).expanduser().resolve()
        if not directory.is_dir() or projects.fingerprint(inputs(directory), root=directory)[0] != digest:
            raise ValueError('local project changed; prepare a new project revision')
        dependency = dependency_digest(directory)
    request = {'argv':argv, 'agent':public_label(agent, 'Agent'), 'project':name,
               'project_from':{'id':name, 'revision':digest}, 'timeout':timeout, 'cpus':cpus,
               'disk_bytes':math.ceil(disk_gib * GIB),
               'ram_bytes':None if ram_gib is None else math.ceil(ram_gib * GIB),
               'dependency_digest':dependency}
    rc, result = run_on_server(request, None, profile['id'], 'any')
    result['project_ref'] = reference
    return rc, result


def wait_for_job(reference, timeout=3600, server=None):
    if type(timeout) is not int or not 0 <= timeout <= 3600:
        raise ValueError('wait timeout must be an integer from 0 to 3600 seconds')
    profile, ident = job_target(reference, server)
    row = server_states(profile['id'])[0]
    if not row['connected']:
        raise RoutingError('Cannot inspect this job: ' + row.get('error_code', 'status_unavailable')
                           + '; preserve its reference and inspect before retrying')
    if not row['state'].get('capabilities', {}).get('job_wait'):
        raise RoutingError('this worker does not support job waiting; update the worker first')
    rc, value = json_request(profile['ssh_host'], 'fetch', {'id': ident, 'wait_timeout': timeout}, timeout=timeout + 30)
    if rc and value.get('error') == 'job not found or already released':
        return {'job_ref': profile['id'] + ':' + ident, 'status': 'unknown', 'timed_out': False}
    if (rc or value.get('kind') != 'job_wait' or value.get('id') != ident
            or value.get('status') not in ('running', 'passed', 'failed', 'unknown')
            or type(value.get('timed_out')) is not bool
            or value['timed_out'] != (value['status'] == 'running')):
        raise RuntimeError('invalid wait response; preserve the job and inspect its state')
    return {'job_ref': profile['id'] + ':' + ident,
            'status': value['status'], 'timed_out': value['timed_out']}


def admin_request(action, server=None, **request):
    profiles=client_config.active_connections()
    if not server and len(profiles)!=1:
        raise ValueError('select the server to administer')
    profile=client_config.connection(server) if server else profiles[0]
    alias=profile.get('admin_ssh_host')
    if not alias:
        raise PermissionError('administrator SSH alias is not configured for this server')
    identity=profile.get('server_id')
    if not identity:
        try:
            state=json_request(profile['ssh_host'],'status',timeout=15)[1]
            identity=state.get('server_id')
        except (RuntimeError,ValueError,OSError,TimeoutError):
            if server or len(profiles)>1:
                raise PermissionError('server identity is required before administration') from None
    if server and not identity:
        raise PermissionError('update the server gateway to verify administrator targeting')
    expected={'expected_server_id':identity} if identity else {}
    rc, current=json_request(alias,'settings',{'action':'get',**expected})
    if rc or current.get('server_id') != identity:
        raise PermissionError('administrator authentication or server identity mismatch')
    if action=='get':return current
    rc, result = json_request(alias,'settings',{'action':action,**expected,**request},timeout=1500 if action == 'apply' else 120)
    if rc:
        raise RuntimeError('administrator request refused; reload settings and check active work')
    return result


def fetch_plan(host, ident, paths):
    state = json_request(host, 'status', timeout=15)[1]
    if not state.get('capabilities', {}).get('transfer_budgets'):
        # Installed older workers cannot preview; preserve their existing protocol.
        return {'bytes': 256 * 1024 ** 2, 'archive_bytes': 280 * 1024 ** 2,
                'disk_bytes': math.ceil(0.6 * GIB)}
    options = {'compression': 'gzip'} if state.get('capabilities', {}).get('gzip_results') else {}
    rc, value = json_request(host, 'fetch', {'id': ident, 'paths': paths, 'preview': True, **options})
    if rc or value.get('ok') is False:
        if value.get('error') == 'job not found or already released':
            raise RoutingError('Job ' + ident + ' is unavailable or already released on its original server. Use the previously verified local results; do not resubmit the calculation or retry image paths that are absent.')
        raise RoutingError('Result preview refused: ' + str(value.get('error', 'unknown refusal'))[:1024] + '; preserve the job and inspect before retrying.')
    if (value.get('ok') is not True
            or any(type(value.get(key)) is not int or value[key] < 0
                   for key in ('bytes', 'archive_bytes', 'disk_bytes'))
            or value['archive_bytes'] < value['bytes']
            or value['disk_bytes'] < value['archive_bytes'] + value['bytes']):
        raise ValueError('invalid result transfer budget; preserve the remote task')
    return value


PNG_PREVIEW_MAX_BYTES = 8 * 1024**2


def png_preview_header(stream):
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 33 <= info.st_size <= PNG_PREVIEW_MAX_BYTES:
        raise ValueError('preview requires a regular PNG of at most 8 MiB')
    header = stream.read(33)
    if len(header) != 33 or header[:8] != b'\x89PNG\r\n\x1a\n' or header[8:16] != b'\x00\x00\x00\x0dIHDR':
        raise ValueError('preview requires a valid PNG, not an error placeholder')
    width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', header[16:29])
    if not (0 < width <= 4096 and 0 < height <= 4096 and depth == 8 and color in (2, 6)
            and compression == filtering == interlace == 0):
        raise ValueError('preview supports noninterlaced 8-bit RGB/RGBA PNG up to 4096x4096')
    return header, width, height, color


def fetched_summary(destination, count):
    images = []
    for file in sorted(destination.rglob('*.png')):
        if file.name.startswith('._') or file.is_symlink() or not file.is_file():
            continue
        try:
            with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
                png_preview_header(stream)
        except (OSError, ValueError):
            continue
        images.append(str(file))
        if len(images) == 8:
            break
    return {'verified_files': count, 'directory': str(destination), 'released': False,
            'preview_images': images,
            'preview_instruction': (
                'Use vps_preview(project, path) with these compatible candidates. If validation fails, report its text once and stop viewing that file.'
                if images else 'No compatible PNG preview in these fetched results. The verified files remain available.')}


def receiving_disk_bytes(budget, directory):
    # exFAT allocates large clusters and macOS adds AppleDouble metadata files.
    files = budget.get('files', 10000)
    directories = budget.get('directories', files)
    if type(files) is not int or not 1 <= files <= 10000:
        raise ValueError('invalid result file count; preserve the remote task')
    if type(directories) is not int or directories < 0:
        raise ValueError('invalid result directory count; preserve the remote task')
    return budget['disk_bytes'] + 2 * (files + directories + 3) * os.statvfs(directory).f_bsize


def unpack_result(archive, destination, max_bytes=256 * 1024 ** 2):
    if destination.exists():
        raise ValueError("result destination already exists")
    destination.mkdir()
    manifest = None
    extracted = {}
    total = 0
    try:
        with tarfile.open(archive, "r:*") as tar:
            for member in tar:
                rel = safe_path(member.name)
                if not member.isfile() or member.size < 0:
                    raise ValueError("invalid result member")
                source = tar.extractfile(member)
                if member.name == "manifest.json":
                    if manifest is not None or member.size > 4 * 1024 ** 2:
                        raise ValueError("invalid manifest")
                    manifest = json.load(source)
                else:
                    total += member.size
                    if total > max_bytes or len(extracted) >= 10000:
                        raise ValueError("result exceeds the receiving disk budget")
                    target = destination.joinpath(*rel.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    digest = hashlib.sha256()
                    with target.open("xb") as out:
                        while chunk := source.read(65536):
                            out.write(chunk)
                            digest.update(chunk)
                    extracted[member.name] = {"bytes": member.size, "sha256": digest.hexdigest()}
        if not manifest or manifest != extracted:
            raise ValueError("result checksum mismatch")
    except Exception:
        # This directory was created for this transfer and has no prior contents.
        shutil.rmtree(destination)
        raise
    return len(extracted)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", help='existing restricted SSH alias; legacy explicit target')
    parser.add_argument('--server', help='registered connection ID')
    commands = parser.add_subparsers(dest="action", required=True)
    status = commands.add_parser("status")
    status.add_argument('--global', dest='global_status', action='store_true',
                        help='compare all registered servers (the default)')
    commands.add_parser('cleanup', help='trim managed package caches while idle; preserve jobs, models and profiles')
    errors = commands.add_parser('errors', help='read private client diagnostics, including failures before execution')
    errors.add_argument('--hours', type=int, default=24)
    errors.add_argument('--report-project', help='write a new private full JSON report below this project/output/vps-errors')
    servers = commands.add_parser('servers', help='list or register a private server connection')
    servers.add_argument('operation', nargs='?', choices=['list','add','enable','disable'], default='list')
    servers.add_argument('--id')
    servers.add_argument('--name')
    servers.add_argument('--team')
    servers.add_argument('--ssh-host')
    servers.add_argument('--admin-host')
    connect = commands.add_parser('connect', help='accept a private invitation from standard input')
    connect.add_argument('--stdin', action='store_true', required=True)
    invites = commands.add_parser('invitations', help='create a private one-device invitation for an applied member')
    invites.add_argument('operation', choices=['create'])
    invites.add_argument('--member', required=True)
    invites.add_argument('--expected-revision', required=True)
    invites.add_argument('--clipboard', action='store_true', help='copy the private link instead of saving a private file')
    request_access = commands.add_parser('access-request', help='prepare a public device request for an existing operator')
    request_access.add_argument('--name', required=True)
    settings = commands.add_parser('settings', help='restricted administrator settings; separate SSH identity required')
    settings.add_argument('operation', choices=['get', 'preview', 'apply'])
    settings.add_argument('--policy', type=Path)
    settings.add_argument('--expected-revision')
    desktop = commands.add_parser('desktop', help='reserved VPS programs and private system screen sharing')
    desktop.add_argument('operation', choices=['status', 'start', 'open', 'stop'])
    desktop.add_argument('--id')
    desktop.add_argument('--provider', choices=['chatgpt', 'claude', 'workbench'], default='chatgpt')
    desktop.add_argument('--pack', dest='packs', action='append', default=[], choices=['geometry', '3d', 'drawing', 'cad', 'agents'])
    desktop.add_argument('--ram-gib', default='auto', help='auto, or an explicit RAM peak for a known workload')
    run = commands.add_parser("run")
    run.add_argument("--source", type=Path, required=True)
    run.add_argument("--timeout", type=int, default=1800)
    run.add_argument("--disk-gib", type=float, default=1)
    run.add_argument("--agent", default=os.environ.get("USEVPS_AGENT"), help="Public agent/task label shown in the Mac widget")
    run.add_argument("--cpus", type=int, default=1, help="reserved cores; unused cores are lent to active jobs")
    run.add_argument("--ram-gib", default='auto', help="auto learns measured peaks with headroom; or explicit GiB")
    run.add_argument('--arch', choices=['aarch64','x86_64','any'], default='any')
    run.add_argument("argv", nargs=argparse.REMAINDER)
    task = commands.add_parser('task', help='route a named recipe and reuse its private VPS project environment')
    task.add_argument('recipe')
    task.add_argument('--source', type=Path, default=Path('.'))
    task.add_argument('--disk-gib', type=float, required=True)
    task.add_argument('--cpus', type=int, default=1)
    task.add_argument('--ram-gib', default='auto')
    task.add_argument('--timeout', type=int, default=900)
    task.add_argument('--agent', default=os.environ.get('USEVPS_AGENT', 'Recette'))
    task.add_argument('--arch', choices=['any', 'aarch64', 'x86_64'], default='any')
    task.add_argument('--plan', action='store_true')
    prepare = commands.add_parser('project-prepare', help='store a versioned project source on the VPS')
    prepare.add_argument('--source', type=Path, required=True)
    prepare.add_argument('--id', required=True)
    prepare.add_argument('--disk-gib', type=float, required=True)
    prepare.add_argument('--cpus', type=int, default=1)
    prepare.add_argument('--ram-gib', default='auto')
    prepare.add_argument('--timeout', type=int, default=1800)
    prepare.add_argument('--arch', choices=['aarch64','x86_64','any'], default='any')
    project_run = commands.add_parser('project-run', help='run a stored project revision')
    project_run.add_argument('project_ref')
    project_run.add_argument('--source', type=Path, help='reject a revision that differs from these local sources')
    project_run.add_argument('--agent', required=True)
    project_run.add_argument('--disk-gib', type=float, required=True)
    project_run.add_argument('--cpus', type=int, default=1)
    project_run.add_argument('--ram-gib', default='auto')
    project_run.add_argument('--timeout', type=int, default=1800)
    project_run.add_argument('argv', nargs=argparse.REMAINDER)
    fetch = commands.add_parser("fetch")
    fetch.add_argument("id")
    fetch.add_argument("paths", nargs="+", help="e.g. work/result.txt stdout.log receipt.json")
    wait = commands.add_parser('wait', help='wait on the server for a running job to finish')
    wait.add_argument('id', help='qualified connection:job reference')
    wait.add_argument('--timeout', type=int, default=3600)
    release = commands.add_parser("release")
    release.add_argument("id")
    release.add_argument("--confirmed", action="store_true", required=True)
    args = parser.parse_args()
    if args.action == 'errors':
        value = error_journal.report(args.hours)
        if args.report_project:
            directory, _ = source_directory(Path(args.report_project).expanduser())
            target = directory / 'output/vps-errors'
            if target.is_symlink():
                raise ValueError('unsafe report directory')
            target.mkdir(parents=True, mode=0o700, exist_ok=True)
            report = target / ('client-' + str(int(time.time())) + '-' + uuid.uuid4().hex[:8] + '.json')
            with report.open('x') as out:
                os.chmod(report, 0o600)
                json.dump(value, out)
            print(json.dumps({'ok': True, 'report': str(report), 'count': value['count'], 'by_operation': value['by_operation']}))
        else:
            print(json.dumps({'ok': True, 'count': value['count'], 'by_operation': value['by_operation'],
                              'events': [{**e, 'error': e['error'][:512]} for e in value['events'][-8:]],
                              'lifetime_count': sum(e['count'] for e in value['lifetime_totals'].values())}))
        return 0
    if args.action == 'task':
        if args.host:
            raise ValueError('recipes require a registered server connection')
        import project_tasks
        rc, result = project_tasks.execute(args.source, args.recipe, args.agent, args.disk_gib,
            args.cpus, None if args.ram_gib == 'auto' else float(args.ram_gib), args.timeout,
            args.server, args.arch, args.plan)
        print(json.dumps(result, ensure_ascii=False))
        return rc
    if args.host and args.server:
        parser.error('choose --host or --server')
    if args.action == 'desktop':
        if args.host:
            parser.error('use a saved --server connection for remote desktop controls')
        import desktop_client
        if args.operation == 'open':
            desktop_client.open_desktop(args.server, args.id)
        else:
            ram = None if args.ram_gib == 'auto' else float(args.ram_gib)
            _, result = desktop_client.request(args.server, args.operation, args.id, args.provider, ram, args.packs)
            print(json.dumps(result))
        return 0
    if args.action == 'invitations':
        import onboarding
        result = onboarding.deliver_invitation(args.member, args.server, args.expected_revision, clipboard=args.clipboard)
        print(json.dumps(result)); return 0
    if args.action in {'servers','connect','access-request'}:
        import onboarding
        if args.action == 'connect':
            link = sys.stdin.buffer.readline(8194)
            if len(link)>8193:
                raise ValueError('invitation exceeds 8 KiB')
            result = onboarding.accept(link.decode().strip())
        elif args.action == 'access-request':
            result = onboarding.access_request(args.name)
        elif args.operation == 'list':
            result = {'connections':client_config.connections()}
        elif args.operation == 'add':
            if not all([args.id,args.name,args.team,args.ssh_host]):
                raise ValueError('server ID, name, team and SSH alias are required')
            result = onboarding.add_alias(args.id,args.name,args.team,args.ssh_host,args.admin_host)
        else:
            result=client_config.connection(args.id or '')
            result['enabled']=args.operation=='enable'
            client_config.save_connection(result)
        print(json.dumps(result,ensure_ascii=False));return 0
    if args.action == 'settings':
        request = {'action': args.operation}
        if args.operation != 'get':
            if not args.policy or args.policy.stat().st_size > 65536 or args.policy.name == 'CLAUDE.md':
                raise ValueError('a bounded JSON policy file is required')
            request['policy'] = json.loads(args.policy.read_text())
        if args.operation == 'apply':
            if not args.expected_revision:
                raise ValueError('preview and pass --expected-revision before applying')
            request['expected_revision'] = args.expected_revision
        # CLI and MCP share the authenticated server binding and revision checks.
        operation=request.pop('action')
        result=admin_request(operation,args.server,**request)
        print(json.dumps(result));return 1 if result.get('ok') is False else 0
    if args.action == "status":
        if args.global_status and (args.host or args.server):
            parser.error('--global cannot be combined with --host or --server')
        if args.host:
            rc, data = transport(args.host,'status',timeout=45)
            print(data.decode().strip());return rc
        result=fleet_status(args.server)
        print(json.dumps(result));return 0 if result['ok'] else 1
    if args.action == 'cleanup':
        if args.host:
            raise ValueError('cleanup requires an authenticated saved server connection')
        result = cleanup_caches(args.server)
        print(json.dumps(result)); return 0 if result['ok'] else 1
    if args.action == "release":
        profile, ident=job_target(args.id,args.server) if not args.host else ({'ssh_host':args.host},args.id)
        rc, data = transport(profile['ssh_host'], "release", {"id": ident},timeout=300)
        print(data.decode().strip())
        return rc
    if args.action == 'wait':
        if args.host:
            raise ValueError('wait requires a saved server connection')
        result = wait_for_job(args.id, args.timeout, args.server)
        print(json.dumps(result))
        return 0 if result['status'] == 'passed' else 1
    if args.action in {'project-prepare', 'project-run'}:
        if args.host:
            raise ValueError('managed projects require a saved server connection')
        ram = None if args.ram_gib == 'auto' else float(args.ram_gib)
        if args.action == 'project-prepare':
            rc, result = prepare_project(args.source, args.id, args.disk_gib, args.cpus, ram,
                                         args.timeout, args.server, args.arch)
        else:
            argv = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
            rc, result = run_project(args.project_ref, argv, args.agent, args.disk_gib,
                                     args.cpus, ram, args.timeout, args.source, args.server)
        print(json.dumps(result))
        return rc
    if args.action == 'run':
        argv = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
        if not argv or not args.source.is_dir():
            raise ValueError('source directory and command are required')
        # Validate the complete manifest before SSH; stream it without a local copy.
        list(inputs(args.source.resolve(), math.ceil(args.disk_gib * GIB)))
        request = {'argv': argv, 'timeout': args.timeout,
                             'agent': public_label(args.agent, 'Agent non identifié'),
                             'project': public_label(args.source.resolve().name, 'Projet non identifié'),
                             'cpus': args.cpus, 'ram_bytes': ram_bytes(args.ram_gib, {'capabilities':{'ram_profiles':True}}),
                             'dependency_digest': dependency_digest(args.source.resolve()),
                             'disk_bytes': int(args.disk_gib * GIB)}
        if args.host:
            state=json_request(args.host,'status',timeout=15)[1]
            request['ram_bytes']=ram_bytes(args.ram_gib,state)
            rc,data=transport(args.host,'run',request,source=args.source.resolve())
            print(data.decode().strip())
        else:
            rc,result=run_on_server(request,args.source.resolve(),args.server,args.arch)
            print(json.dumps(result))
        return rc
    root = temp_root()
    profile, ident=job_target(args.id,args.server) if not args.host else ({'id':'legacy','ssh_host':args.host},args.id)
    budget = fetch_plan(profile['ssh_host'], ident, args.paths)
    free = shutil.disk_usage(root)
    if free.free < max(free.total // 10, GIB) + receiving_disk_bytes(budget, root):
        raise RuntimeError('insufficient local disk reserve; preserve the remote task')
    with tempfile.TemporaryDirectory(prefix="vps-transfer-", dir=root) as staging:
        staging = Path(staging)
        archive = staging / "result.tar"
        with archive.open("wb") as out:
            rc, _ = transport(profile['ssh_host'], "fetch", {"id": ident, "paths": args.paths, 'max_bytes': budget['bytes'],
                              **({'compression': 'gzip'} if budget.get('compression') == 'gzip' else {})},
                              output=out, timeout=3600)
        if rc:
            raise RuntimeError("fetch failed; task remains on server")
        if archive.stat().st_size > budget['archive_bytes']:
            raise ValueError('result archive exceeds its announced disk budget')
        destination = root / ("vps-result-" + profile['id'] + '-' + ident)
        count = unpack_result(archive, destination, budget['bytes'])
        print(json.dumps(fetched_summary(destination, count)))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        ident = error_journal.record('cli', type(exc).__name__ + ': ' + str(exc))
        print(str(exc) + ('; diagnostic_id=' + ident if ident else ''), file=sys.stderr)
        sys.exit(1)
