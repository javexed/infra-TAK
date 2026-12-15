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
health.

A tool may also ask this console's Caddy to serve it under a name, so that it has the
certificate the console's other sites have:

    {"id": "nuthatch", "label": "Nuthatch", "url": "https://nuthatch.example.com/",
     "status": "http://127.0.0.1:6559/metrics",
     "site": {"name": "nuthatch.example.com", "upstream": "http://127.0.0.1:7780",
              "allowed_from": ["10.0.0.0/24"]}}

upstream is where Caddy sends it (an https:// upstream's own certificate is not checked: the
tool's, made by itself); allowed_from, if given, is who may open the site.

A site may also ask for Authentik's sign-in check in front of the tool, for a tool that takes
the user Authentik names when the proxy proves it is the proxy (Nuthatch's [proxy_login]):

    "site": {..., "authentik": {"secret_header": "X-Nuthatch-Proxy-Auth"}}

With Authentik installed and an application in it for the site (a forward-auth proxy
provider whose external host is the site), the site then passes only who Authentik signs in, hands the tool
X-Authentik-Username, and sends the secret in secret_header: Caddy reads it from
<caddy's home>/infratak-proxy-auth-<id>, a file the deployment writes (0400, caddy's) with the
value the tool also has. Without Authentik the site is as without it, and the tool its own login.

Nuthatch may also give the console a read-only API token, for the Problems list on its page,
the state of each host on the Cluster operations page, and the count in the menu:

    {"id": "nuthatch", ..., "api": {"url": "http://127.0.0.1:7780",
                                    "token_file": "/etc/infratak/nuthatch-console.token"}}

The token is one Nuthatch makes with Read-only ticked (it reads, and sends no command); the
deployment writes it to token_file, root's, readable by the console's group, never by others.
The console asks Nuthatch from the server; the browser never sees the token.

And the cluster's web certificate, when the deployment has an operation that puts the
certificate this console holds on every member's 8446:

    "web_cert": {"name": "tak.example.com", "upstream": "10.0.0.20:8446", "operation": "web-cert"}

name is what devices connect to (the load balancers' address); this console's Caddy serves a
site for it, proxied to upstream, so Caddy obtains and renews its certificate here. The
operation records what it installed in /var/lib/infratak-ops/web-cert.json, root's:

    {"action": "install", "sha256": "<the certificate's, hex>", "at": "<when>"}   (or "revert")

Standard library only; app.py holds the routes.
"""
import contextlib
import fcntl
import ipaddress
import json
import os
import re
import secrets
import ssl
import stat
import threading
import time
import urllib.error
import urllib.parse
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
_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
HOST_NAME = re.compile(rf'{_LABEL}(?:\.{_LABEL})+')
UPSTREAM = re.compile(rf'(?:[0-9]{{1,3}}(?:\.[0-9]{{1,3}}){{3}}|{_LABEL}(?:\.{_LABEL})*):[0-9]{{1,5}}')
SITE_UPSTREAM = re.compile(rf'https?://{UPSTREAM.pattern}')
# The header a site's Authentik check sends the tool's secret in.
SECRET_HEADER = re.compile(r'X-[A-Za-z0-9-]{1,60}')
SHA256_HEX = re.compile(r'[0-9a-f]{64}')
# Nuthatch's API: where the console's token is, and what a token looks like.
TOKEN_FILE = re.compile(r'/etc/infratak/[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
TOKEN = re.compile(r'[A-Za-z0-9_.~+/=-]{8,200}')
WEB_CERT_STATE = os.path.join(STATE, 'web-cert.json')


class Refused(Exception):
    """A request the runner would refuse, with the reason for the operator."""


def present(path=CONF):
    """Cheap: is this console told it manages a cluster (for the menu)."""
    return os.path.isfile(path)


def _root_json(path):
    """-> the JSON in a regular file owned by root that only root can write, or None."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            return None
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load(path=CONF):
    """-> the configuration, or None when there is none or it cannot be trusted.

    Trusted = a regular file owned by root that only root can write, as the runner insists:
    a list anyone else could change would offer operations the runner then refuses."""
    conf = _root_json(path)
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
                          'url': t['url'], 'status': t['status'], 'site': _site(t.get('site'))})
            api = _api(t.get('api')) if t['id'] == 'nuthatch' else None
            if api:
                tools[-1]['api'] = api
    return {'cluster': str(conf.get('cluster') or ''), 'operations': ops, 'monitoring': tools,
            'web_cert': _web_cert(conf.get('web_cert'), ops)}


def _site(site):
    """A monitoring tool's "site" entry, if it is whole: a host name, an http(s)://host:port
    upstream, and the networks allowed_from lists ([] = anyone)."""
    if not isinstance(site, dict):
        return None
    name, upstream = str(site.get('name', '')).lower(), str(site.get('upstream', ''))
    allowed = site.get('allowed_from', [])
    if (not HOST_NAME.fullmatch(name) or len(name) > 253 or not SITE_UPSTREAM.fullmatch(upstream)
            or not isinstance(allowed, list)):
        return None
    try:
        nets = [str(ipaddress.ip_network(str(a), strict=False)) for a in allowed]
    except ValueError:
        return None
    out = {'name': name, 'upstream': upstream, 'allowed_from': nets}
    if 'authentik' in site:
        sso = site['authentik']
        header = str(sso.get('secret_header', '')) if isinstance(sso, dict) else ''
        if not SECRET_HEADER.fullmatch(header) or header.lower().startswith('x-authentik-'):
            return None
        out['authentik'] = {'secret_header': header}
    return out


def _api(api):
    """Nuthatch's "api" entry, if it is whole: an http(s) URL and a token file in /etc/infratak."""
    if not isinstance(api, dict):
        return None
    url, token_file = str(api.get('url', '')).rstrip('/'), str(api.get('token_file', ''))
    if not HTTP_URL.fullmatch(url) or not TOKEN_FILE.fullmatch(token_file) or '..' in token_file:
        return None
    return {'url': url, 'token_file': token_file}


def _read_token(path):
    """-> the token in a regular file owned by root that others can neither read nor write, or
    None. The deployment makes it root's, 0640, in the console's group."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o027:
            return None
        with open(path, encoding='utf-8') as f:
            token = f.read(512).strip()
    except OSError:
        return None
    return token if TOKEN.fullmatch(token) else None


# What the console asks Nuthatch for: every host (a cluster has few), and the services that are
# not OK. Livestatus columns; groups are the deployment's roles (tak, database, loadbalancer...).
_NH_HOSTS = {'table': 'hosts', 'columns': ['name', 'state', 'plugin_output', 'last_state_change',
                                           'acknowledged', 'scheduled_downtime_depth', 'groups']}
_NH_SERVICES = {'table': 'services', 'columns': ['host_name', 'description', 'state', 'plugin_output',
                                                 'last_state_change', 'acknowledged',
                                                 'scheduled_downtime_depth', 'host_groups'],
                'headers': ['Filter: state != 0'],
                'sort': [{'column': 'state', 'desc': True}], 'limit': 200}
HOST_STATES = {0: 'UP', 1: 'DOWN', 2: 'UNREACHABLE'}
SERVICE_STATES = {0: 'OK', 1: 'WARNING', 2: 'CRITICAL', 3: 'UNKNOWN'}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The token goes to the api URL only: a redirect is an error, not followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _loopback(url):
    host = urllib.parse.urlsplit(url).hostname or ''
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == 'localhost'


def _nh_open(api, req, timeout):
    """Ask Nuthatch with the token. On this machine (the deployment's 127.0.0.1) its own
    self-signed certificate is taken; anywhere else the certificate is checked."""
    ctx = ssl.create_default_context()
    if _loopback(api['url']):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ctx)).open(req, timeout=timeout)


def _nh_refused(e):
    """What an HTTP error from Nuthatch says, with its own reason when it gives one."""
    if e.code in (401, 403):
        return 'Nuthatch refused the console\'s token'
    if 300 <= e.code < 400:
        return f'Nuthatch answered {e.code} (a redirect, not followed)'
    try:
        why = json.loads(e.read(4096).decode('utf-8', 'replace')).get('error')
    except Exception:
        why = None
    return f'Nuthatch answered {e.code}' + (f': {_text(why, 200)}' if isinstance(why, str) and why else '')


def _nh_error(e):
    return str(getattr(e, 'reason', e))


def _nh_query(api, token, query, timeout):
    req = urllib.request.Request(api['url'] + '/api/v1/query', data=json.dumps(query).encode(),
                                 method='POST', headers={'Authorization': f'Bearer {token}',
                                                         'Content-Type': 'application/json'})
    with _nh_open(api, req, timeout) as r:
        answer = json.loads(r.read(4 << 20).decode('utf-8', 'replace'))
    rows = answer.get('rows') if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        raise ValueError('not an answer from Nuthatch')
    # A monitoring engine that did not answer: Nuthatch says so beside the rows it has.
    errors = answer.get('errors')
    if isinstance(errors, dict) and errors:
        raise ValueError('Nuthatch\'s engine did not answer: '
                         + '; '.join(f'{_text(k, 40)}: {_text(v, 120)}' for k, v in errors.items()))
    return [r for r in rows if isinstance(r, dict)]


def _text(v, n=300):
    return str(v if v is not None else '')[:n]


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


# The deployment's host groups, one per role; a host in other groups too keeps its role.
ROLES = ('tak', 'database', 'loadbalancer', 'other')
_WORST = {'CRITICAL': 3, 'UNKNOWN': 2, 'WARNING': 1}


def _role(groups):
    if not isinstance(groups, list) or not groups:
        return ''
    return next((g for g in groups if g in ROLES), _text(groups[0], 40))


def nuthatch_health(tool, timeout=6):
    """-> {'available', 'error', 'hosts': [...], 'services': [...]} from Nuthatch's API with the
    console's read-only token. hosts: every host; services: those not OK, worst first
    (critical, unknown, warning). available is False when the deployment gave the console no
    token (nothing to show). No hosts at all is an error, never "all well"."""
    api = (tool or {}).get('api')
    if not api:
        return {'available': False, 'error': '', 'hosts': [], 'services': []}
    token = _read_token(api['token_file'])
    if token is None:
        return {'available': True, 'error': f'no usable token in {api["token_file"]} (root\'s, 0640, the console\'s group)',
                'hosts': [], 'services': []}
    try:
        hosts = _nh_query(api, token, _NH_HOSTS, timeout)
        services = _nh_query(api, token, _NH_SERVICES, timeout)
    except urllib.error.HTTPError as e:
        return {'available': True, 'error': _nh_refused(e), 'hosts': [], 'services': []}
    except Exception as e:  # unreachable, refused, timed out, not JSON, the engine down
        return {'available': True, 'error': _nh_error(e), 'hosts': [], 'services': []}
    if not hosts:
        return {'available': True, 'error': 'Nuthatch shows the console\'s token no hosts',
                'hosts': [], 'services': []}
    out_hosts = sorted(({'name': _text(h.get('name'), 120), 'role': _role(h.get('groups')),
                         'state': HOST_STATES.get(_num(h.get('state')), 'UNKNOWN'),
                         'output': _text(h.get('plugin_output')), 'since': _num(h.get('last_state_change')),
                         'acknowledged': bool(h.get('acknowledged')),
                         'downtime': _num(h.get('scheduled_downtime_depth')) > 0} for h in hosts),
                       key=lambda h: (h['role'], h['name']))
    out_services = [{'host': _text(s.get('host_name'), 120), 'service': _text(s.get('description'), 120),
                     'role': _role(s.get('host_groups')),
                     'state': SERVICE_STATES.get(_num(s.get('state')), 'UNKNOWN'),
                     'output': _text(s.get('plugin_output')), 'since': _num(s.get('last_state_change')),
                     'acknowledged': bool(s.get('acknowledged')),
                     'downtime': _num(s.get('scheduled_downtime_depth')) > 0} for s in services]
    out_services.sort(key=lambda s: -_WORST.get(s['state'], 0))
    return {'available': True, 'error': '', 'hosts': out_hosts, 'services': out_services}


# The diagram the deployment puts on a shared Nuthatch dashboard (its monitoring role).
DIAGRAM_TITLE = 'TAK cluster'
DIAGRAM_MAX = 4 << 20


def nuthatch_diagram(tool, title=DIAGRAM_TITLE, timeout=8):
    """-> {'available', 'error', 'svg'}: the diagram on Nuthatch's dashboard called title, drawn
    in the states of what it shows, from Nuthatch's /api/v1/diagram with the console's read-only
    token. Each shape links to its page on Nuthatch's site (the tool's url). Nuthatch made the SVG
    safe to show; the page still shows it only in a sandboxed frame. available is False when the
    deployment gave the console no token, or Nuthatch has no such diagram: none of that title
    (404), or a Nuthatch before 0.4.0, whose read-only tokens may not ask for one (403)."""
    none = {'available': False, 'error': '', 'svg': ''}
    api = (tool or {}).get('api')
    if not api:
        return none
    token = _read_token(api['token_file'])
    if token is None:
        return dict(none, available=True, error=f'no usable token in {api["token_file"]}')
    query = urllib.parse.urlencode({'title': title, 'format': 'svg', 'base': tool['url'].rstrip('/')})
    req = urllib.request.Request(f'{api["url"]}/api/v1/diagram?{query}',
                                 headers={'Authorization': f'Bearer {token}'})
    try:
        with _nh_open(api, req, timeout) as r:
            kind = str(r.headers.get('Content-Type', '')).split(';')[0].strip()
            body = r.read(DIAGRAM_MAX + 1)
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return none
        return dict(none, available=True, error=_nh_refused(e))
    except Exception as e:  # unreachable, refused, timed out
        return dict(none, available=True, error=f'Nuthatch did not answer: {_text(_nh_error(e), 200)}')
    svg = body.decode('utf-8', 'replace').lstrip()
    if kind != 'image/svg+xml' or len(body) > DIAGRAM_MAX or not svg.startswith('<svg'):
        return dict(none, available=True, error='not a diagram from Nuthatch')
    return {'available': True, 'error': '', 'svg': svg}


_cache = {}
_cache_lock = threading.Lock()


def cached(key, seconds, ask):
    """ask(), or its answer from the last `seconds`: every open page polls, and one answer serves
    them all for a while, so a Nuthatch that does not answer holds few of the console's threads."""
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < seconds:
            return hit[1]
    answer = ask()
    with _cache_lock:
        _cache[key] = (time.monotonic(), answer)
    return answer


def _web_cert(wc, ops):
    """The "web_cert" entry, if it is whole: a host name, an upstream, a listed operation that
    takes web_cert_action install."""
    if not isinstance(wc, dict):
        return None
    name, upstream = str(wc.get('name', '')).lower(), str(wc.get('upstream', ''))
    op = next((o for o in ops if o['id'] == wc.get('operation')), None)
    action = (op or {}).get('vars', {}).get('web_cert_action', {})
    if (not HOST_NAME.fullmatch(name) or len(name) > 253 or not UPSTREAM.fullmatch(upstream)
            or action.get('type') != 'enum' or 'install' not in action.get('values', [])):
        return None
    return {'name': name, 'upstream': upstream, 'operation': op['id']}


def web_cert_installed(path=WEB_CERT_STATE):
    """-> what the web-cert operation last did on the members, {"action", "sha256", "at"}, or
    None. Root's only: the operation writes it, and the console starts runs on its word."""
    rec = _root_json(path)
    if not isinstance(rec, dict) or rec.get('action') not in ('install', 'revert'):
        return None
    sha = str(rec.get('sha256', ''))
    if rec['action'] == 'install' and not SHA256_HEX.fullmatch(sha):
        return None
    return {'action': rec['action'], 'sha256': sha if rec['action'] == 'install' else '',
            'at': str(rec.get('at', ''))}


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
