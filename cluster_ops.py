# SPDX-License-Identifier: AGPL-3.0-or-later
# infra-TAK — TAK Infrastructure Platform
# Copyright (C) 2026 Andreas Johansson (TAKWERX)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Cluster operations: the console's side of a runner the deployment installs.

On the management VM of a native TAK Server cluster the deployment (not infra-TAK) installs
a runner, infratak-cluster-op@<run>.service, and lists the operations it may run in a file
only root can change, /etc/infratak/cluster-ops.json:

    {"version": 1, "cluster": "tak", "operations": [
        {"id": "restart", "label": "Ordered restart", "confirm": "..."},
        {"id": "heap", "label": "Set TAK heap", "vars": {"heap_gb": {"type": "int", "min": 2, "max": 64}}},
        {"id": "client-cert", "label": "...", "vars": {"cert_name": {"type": "string",
         "pattern": "^[A-Za-z0-9._-]{1,64}$"}}, "artifact": "{cert_name}.p12"}]}

The console writes a request, /var/lib/infratak-ops/requests/<run>.json = {"op", "vars"},
and starts the unit through the broker (systemctl start). The runner checks the request
against the same file again and is the authority; the console checks first so the operator
gets the answer at once. The run's output is the unit's journal, ending in "RESULT ok" or
"RESULT failed ...", and a file the operation makes is in /var/lib/infratak-ops/out/<run>/.

Without the file there are no operations: no page, no menu entry, the routes answer 404.

The file may also list the cluster's monitoring tools, which the deployment installs beside
the cluster, each with its own menu entry and page (a summary, and a link to the tool):

    "monitoring": [
        {"id": "nuthatch", "label": "Nuthatch", "url": "https://10.0.0.5:7780/",
         "status": "http://127.0.0.1:6559/metrics"},
        {"id": "grafana", "label": "Grafana", "url": "http://10.0.0.6:3000/",
         "status": "http://10.0.0.6:3000/api/health"}]

The id says how to read the status URL: checkd's metrics (Nuthatch's engine) or Grafana's
health. Standard library only; app.py holds the routes.
"""
import contextlib
import fcntl
import json
import os
import re
import secrets
import ssl
import stat
import urllib.request

CONF = '/etc/infratak/cluster-ops.json'
STATE = '/var/lib/infratak-ops'
UNIT = 'infratak-cluster-op@{}.service'
UNIT_GLOB = 'infratak-cluster-op@*.service'

RUN_ID = re.compile(r'[0-9a-f]{16}')
OP_ID = re.compile(r'[a-z][a-z0-9-]{0,31}')
VAR_NAME = re.compile(r'[a-z][a-z0-9_]{0,31}')
ARTIFACT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
MONITORING = ('nuthatch', 'grafana')
HTTP_URL = re.compile(r'https?://[^\s"<>]{1,200}')


class Refused(Exception):
    """A request the runner would refuse, with the reason for the operator."""


def present(path=CONF):
    """Cheap: is this console told it manages a cluster (for the menu)."""
    return os.path.isfile(path)


def load(path=CONF):
    """-> the configuration, or None when there is none or it cannot be trusted.

    Trusted = a regular file owned by root that only root can write, as the runner insists:
    a list anyone else could change would offer operations the runner then refuses."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            return None
        with open(path, encoding='utf-8') as f:
            conf = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(conf, dict) or conf.get('version') != 1:
        return None
    ops = []
    listed = conf.get('operations')
    for op in listed if isinstance(listed, list) else []:
        if not isinstance(op, dict) or not OP_ID.fullmatch(str(op.get('id', ''))):
            continue
        spec = op.get('vars') or {}
        if not isinstance(spec, dict) or not all(VAR_NAME.fullmatch(str(n)) and isinstance(v, dict)
                                                 for n, v in spec.items()):
            continue
        ops.append({'id': op['id'], 'label': str(op.get('label') or op['id']),
                    'confirm': str(op.get('confirm') or ''), 'vars': spec,
                    'artifact': str(op.get('artifact') or '')})
    tools = []
    listed = conf.get('monitoring')
    for t in listed if isinstance(listed, list) else []:
        if (isinstance(t, dict) and t.get('id') in MONITORING
                and HTTP_URL.fullmatch(str(t.get('url', ''))) and HTTP_URL.fullmatch(str(t.get('status', '')))):
            tools.append({'id': t['id'], 'label': str(t.get('label') or t['id']),
                          'url': t['url'], 'status': t['status']})
    return {'cluster': str(conf.get('cluster') or ''), 'operations': ops, 'monitoring': tools}


def monitoring_tool(conf, tool_id):
    """-> the monitoring tool of that id, or None."""
    for t in conf['monitoring']:
        if t['id'] == tool_id:
            return t
    return None


_CHECKD_OBJECTS = re.compile(r'^checkd_objects\{kind="(host|service)",state="([A-Z]+)"\}\s+(\d+)', re.M)


def monitoring_status(tool, timeout=4):
    """-> {'up': bool, 'error': str, 'summary': {...}} from the tool's status URL.

    nuthatch: hosts and services by state, from checkd's metrics. grafana: its version and
    whether its database answers (/api/health, which needs no login). Certificates are not checked: the tools serve
    self-signed ones, and the URL comes from the root-owned file, not from a request."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(tool['status'], timeout=timeout, context=ctx) as r:
            body = r.read(1 << 20).decode('utf-8', 'replace')
    except Exception as e:  # unreachable, refused, timed out, HTTP error
        return {'up': False, 'error': str(getattr(e, 'reason', e)), 'summary': {}}
    if tool['id'] == 'nuthatch':
        summary = {'host': {}, 'service': {}}
        for kind, state, n in _CHECKD_OBJECTS.findall(body):
            summary[kind][state] = int(n)
        return {'up': True, 'error': '', 'summary': summary}
    try:
        info = json.loads(body)
    except ValueError:
        info = None
    if not isinstance(info, dict) or 'database' not in info:
        return {'up': False, 'error': 'not Grafana (no health answer)', 'summary': {}}
    return {'up': True, 'error': '', 'summary': {'version': str(info.get('version', '')),
                                                  'database': info.get('database') == 'ok'}}


def operation(conf, op_id):
    for op in conf['operations']:
        if op['id'] == op_id:
            return op
    raise Refused(f'unknown operation {op_id!r}')


def check_value(name, spec, value):
    """-> the value, if it passes its declared type (the runner's rules)."""
    kind = spec.get('type')
    if kind == 'int':
        if isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,9}', value.strip()):
            value = int(value)               # from a form field
        if isinstance(value, bool) or not isinstance(value, int):
            raise Refused(f'{name}: a whole number is needed')
        if not spec.get('min', value) <= value <= spec.get('max', value):
            raise Refused(f'{name}: must be {spec.get("min")} to {spec.get("max")}')
        return value
    if kind == 'enum':
        # A form sends text: "4" chooses a declared 4. The declared value is what is used.
        for choice in spec.get('values', []):
            if choice == value or (isinstance(value, str) and not isinstance(choice, bool)
                                   and str(choice) == value):
                return choice
        raise Refused(f'{name}: must be one of {", ".join(map(str, spec.get("values", [])))}')
    if kind == 'string':
        pattern = str(spec.get('pattern', ''))
        if not isinstance(value, str) or not pattern.startswith('^') or not pattern.endswith('$'):
            raise Refused(f'{name}: not a valid value')
        if len(value) > int(spec.get('max_length', 64)) or not re.fullmatch(pattern[1:-1], value):
            raise Refused(f'{name}: does not match {pattern}')
        if any(c in value for c in '{}%#'):
            raise Refused(f'{name}: {{ }} % # are never allowed')
        return value
    raise Refused(f'{name}: unknown type {kind!r}')


def check_vars(op, given):
    """-> the validated values for every variable the operation declares, nothing else."""
    if not isinstance(given, dict):
        raise Refused('vars must be an object')
    declared = op['vars']
    unknown = set(given) - set(declared)
    if unknown:
        raise Refused(f'operation {op["id"]} takes no {", ".join(sorted(unknown))}')
    missing = set(declared) - set(given)
    if missing:
        raise Refused(f'operation {op["id"]} needs {", ".join(sorted(missing))}')
    return {name: check_value(name, declared[name], given[name]) for name in declared}


def new_run_id():
    return secrets.token_hex(8)


def write_request(run_id, op_id, values, state=STATE):
    """Write requests/<run>.json once. The file takes the directory's group (the group the
    runner reads it through), whoever the console runs as."""
    if not RUN_ID.fullmatch(run_id):
        raise Refused('bad run id')
    d = os.path.join(state, 'requests')
    path = os.path.join(d, f'{run_id}.json')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    try:
        os.fchown(fd, -1, os.stat(d).st_gid)
        os.write(fd, json.dumps({'op': op_id, 'vars': values}).encode())
    finally:
        os.close(fd)


@contextlib.contextmanager
def start_lock(state=STATE):
    """Held while the console checks that nothing runs and starts a run: two requests at once
    (two tabs, two people, gunicorn's threads) would both see nothing running."""
    fd = os.open(os.path.join(state, 'requests', '.start.lock'),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o640)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_request(run_id, state=STATE):
    """-> {"op", "vars"} of a run, or None."""
    if not RUN_ID.fullmatch(run_id or ''):
        return None
    try:
        fd = os.open(os.path.join(state, 'requests', f'{run_id}.json'), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding='utf-8') as f:
            req = json.loads(f.read(4097))
    except (OSError, ValueError):
        return None
    return req if isinstance(req, dict) else None


def started(run_id, state=STATE):
    """-> when the run was requested (epoch seconds), or None."""
    if not RUN_ID.fullmatch(run_id or ''):
        return None
    try:
        return os.stat(os.path.join(state, 'requests', f'{run_id}.json')).st_mtime
    except OSError:
        return None


def runs(state=STATE, limit=20):
    """-> the latest runs, newest first: [{"id", "op", "vars", "started"}]."""
    try:
        names = os.listdir(os.path.join(state, 'requests'))
    except OSError:
        return []
    found = []
    for n in names:
        run_id = n[:-5]
        when = started(run_id, state) if n.endswith('.json') else None
        if when is not None:
            found.append((when, run_id))
    out = []
    for when, run_id in sorted(found, reverse=True)[:limit]:
        req = read_request(run_id, state) or {}
        out.append({'id': run_id, 'op': str(req.get('op', '')), 'vars': req.get('vars') or {},
                    'started': int(when)})
    return out


_RESULT = re.compile(r'(?:^|\]: )(RESULT (ok|failed\b.*))$')


def result(log):
    """The runner's last line -> ('ok' | 'failed', the line), or (None, '') while it runs.
    Journal lines may carry journalctl's "<time> <host> <unit>[<pid>]: " in front."""
    for line in reversed((log or '').splitlines()):
        m = _RESULT.search(line.rstrip())
        if m:
            return ('ok' if m.group(2) == 'ok' else 'failed'), m.group(1)
    return None, ''


def artifact_path(op, values, run_id, state=STATE):
    """-> the path of the file the operation declares for this run, or None."""
    template = op.get('artifact') or ''
    if not template or not RUN_ID.fullmatch(run_id or ''):
        return None
    try:
        name = template.format(**values)
    except (KeyError, IndexError, ValueError):
        return None
    if not ARTIFACT.fullmatch(name):
        return None
    return os.path.join(state, 'out', run_id, name)
