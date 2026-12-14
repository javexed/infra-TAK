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
"""On a TAK Server cluster member the console refuses single-host changes.

A native TAK Server cluster (CoreConfig <cluster enabled="true">) shares its CA, users,
database and configuration across members. The console on one member sees one host, so
rotating its CA, upgrading it, restarting it alone or rewriting its CoreConfig breaks the
cluster. On a member those requests get 409 and the CoreConfig self-repairs stand down.
Everywhere else nothing changes.

Proofs, against the shipped text of app.py (cut out by name, run against fakes):
  1. a single server, two server, container install, Kubernetes cluster or unreadable
     CoreConfig is not a member; a native cluster is, whichever CoreConfig copy says so;
  2. the answer is cached, so a burst of requests reads CoreConfig once;
  3. on a member, a signed-in POST/DELETE to a listed route gets 409, naming the cluster's
     management VM when the deployment gives its https address; GETs, unlisted routes and
     requests that are not signed in pass through untouched;
  4. off a cluster, every listed route passes through untouched;
  5. every listed path is a real route;
  6. the CoreConfig Step-8 heal and the LDAP credential resync return before doing anything
     on a member;
  7. so does the 8446 certificate install (which restarts TAK Server), and a deploy on a
     member does not then wait for a certificate to put on 8446.
"""

import ast
import json
import pathlib
import re
import types

import pytest

APP = pathlib.Path(__file__).resolve().parent.parent / 'app.py'
SRC = APP.read_text()
TREE = ast.parse(SRC)

SINGLE = '<Configuration><network><input name="stdssl" port="8089"/></network></Configuration>'
CLUSTER = ('<Configuration><cluster enabled="true" kubernetes="false" '
           'natsURL="nats://tak-nats:4222"/></Configuration>')
CLUSTER_OFF = '<Configuration><cluster enabled="false"/></Configuration>'
K8S = '<Configuration><cluster enabled="true" kubernetes="true"/></Configuration>'
LOOKALIKE = '<Configuration><clusterSettings enabled="true"/></Configuration>'


def _segment(name):
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.Assign)):
            names = [node.name] if isinstance(node, ast.FunctionDef) else [
                t.id for t in node.targets if isinstance(t, ast.Name)]
            if name in names:
                return node
    raise AssertionError(f'{name} not found in app.py')


def _source(name):
    node = _segment(name)
    src = ast.get_source_segment(SRC, node)
    # Decorators are not part of the segment; the hook's @app.before_request is checked apart.
    return src


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t


class _Request:
    def __init__(self, method='POST', path='/'):
        self.method, self.path = method, path


def _load(files=None, container=False):
    """The guard's code from app.py, with fakes for what it calls."""
    files = dict(files or {})
    reads = []

    def _read_priv(path):
        reads.append(path)
        if path not in files:
            raise FileNotFoundError(path)
        if isinstance(files[path], Exception):
            raise files[path]
        return files[path]

    clock = _Clock()
    ns = {
        're': re, 'json': json, 'time': clock, 'reads': reads, 'files': files,
        '_read_priv': _read_priv,
        '_tak_is_container': lambda: container,
        'request': _Request(), 'session': {},
        'jsonify': lambda body: body,
        'app': types.SimpleNamespace(before_request=lambda f: f),
    }
    for name in ('_TAK_CLUSTER_CORECONFIGS', '_TAK_CLUSTER_TAG', '_tak_cluster_cache',
                 '_tak_cluster_member', '_TAK_CLUSTER_REFUSED', '_tak_cluster_refused_path',
                 'refuse_single_host_changes_on_a_cluster_member', '_tak_cluster_management_url'):
        exec(compile(ast.Module(body=[_segment(name)], type_ignores=[]), str(APP), 'exec'), ns)
    ns['clock'] = clock
    return ns


# --- 1. who is a member ---------------------------------------------------------------

@pytest.mark.parametrize('files,container,member', [
    ({'/opt/tak/CoreConfig.xml': SINGLE}, False, False),                      # single server
    ({'/opt/tak/CoreConfig.xml': CLUSTER_OFF}, False, False),                 # cluster off
    ({'/opt/tak/CoreConfig.xml': CLUSTER}, False, True),                      # native cluster
    ({'/opt/tak/CoreConfig.xml': SINGLE,
      '/opt/tak/conf/CoreConfig.xml': CLUSTER}, False, True),                 # 5.8 runs conf/
    ({'/opt/tak/CoreConfig.xml': K8S}, False, False),                         # Kubernetes
    ({'/opt/tak/CoreConfig.xml': CLUSTER}, True, False),                      # container install
    ({'/opt/tak/CoreConfig.xml': LOOKALIKE}, False, False),                   # not <cluster>
    ({'/opt/tak/CoreConfig.xml': PermissionError('denied')}, False, False),   # unreadable
    ({}, False, False),                                                       # no TAK Server
    ({'/opt/tak/CoreConfig.xml': CLUSTER.encode()}, False, True),             # bytes from a broker
])
def test_member(files, container, member):
    ns = _load(files, container)
    assert ns['_tak_cluster_member']() is member


def test_answer_is_cached_for_30_seconds():
    ns = _load({'/opt/tak/CoreConfig.xml': CLUSTER})
    assert ns['_tak_cluster_member']() is True
    first = len(ns['reads'])
    ns['files']['/opt/tak/CoreConfig.xml'] = SINGLE
    ns['clock'].t += 29
    assert ns['_tak_cluster_member']() is True
    assert len(ns['reads']) == first
    ns['clock'].t += 2
    assert ns['_tak_cluster_member']() is False


# --- 3 and 4. the request hook ----------------------------------------------------------

REFUSED = ['/api/takserver/rotate-intca', '/api/takserver/rotate-rootca',
           '/api/takserver/update', '/api/takserver/control', '/api/takserver/uninstall',
           '/api/deploy/takserver', '/api/takserver/two-server/deploy-server-one',
           '/api/takserver/plugins/install-jar', '/api/console/stack-backup/nightly/restore',
           '/api/console/uninstall-all', '/api/takserver/58-migrate',
           '/api/caddy/deploy', '/api/caddy/custom-cert', '/api/caddy/ssl-mode']


def _hook(ns, method, path, signed_in=True):
    ns['request'].method, ns['request'].path = method, path
    ns['session'].clear()
    if signed_in:
        ns['session']['authenticated'] = True
    return ns['refuse_single_host_changes_on_a_cluster_member']()


@pytest.mark.parametrize('path', REFUSED)
def test_member_refuses_single_host_changes(path):
    ns = _load({'/opt/tak/CoreConfig.xml': CLUSTER})
    body, status = _hook(ns, 'POST', path)
    assert status == 409
    assert body['cluster_member'] is True
    assert 'cluster' in body['error']


@pytest.mark.parametrize('method,path,signed_in', [
    ('GET', '/api/takserver/update/log', True),            # status and logs stay readable
    ('GET', '/api/takserver/server-cert/signer', True),
    ('POST', '/api/takserver/update/status', True),         # not on the list
    ('POST', '/api/takserver/update-config/status', True),
    ('POST', '/api/takserver/snapshot/run', True),          # backups are allowed
    ('POST', '/api/console/stack-backup/run', True),
    ('POST', '/api/takserver/update', False),               # not signed in: the route's 401
])
def test_member_lets_the_rest_through(method, path, signed_in):
    ns = _load({'/opt/tak/CoreConfig.xml': CLUSTER})
    assert _hook(ns, method, path, signed_in) is None


@pytest.mark.parametrize('cc', [SINGLE, CLUSTER_OFF, K8S])
@pytest.mark.parametrize('path', REFUSED)
def test_off_a_cluster_nothing_changes(cc, path):
    ns = _load({'/opt/tak/CoreConfig.xml': cc})
    assert _hook(ns, 'POST', path) is None


@pytest.mark.parametrize('cluster_json, sentence', [
    ('{"management_url": "https://mgmt.example.org:5001/"}',
     ' Use Cluster operations on the management VM: https://mgmt.example.org:5001/cluster-ops'),
    ('{"management_url": "https://10.0.0.5"}',
     ' Use Cluster operations on the management VM: https://10.0.0.5/cluster-ops'),
    ('{"management_url": "http://mgmt:5001"}', ''),            # https only
    ('{"management_url": "https://x\\"><script>"}', ''),       # a host and a port, nothing else
    ('{"management_url": "javascript:alert(1)"}', ''),
    ('{}', ''),
    ('not json', ''),
    (None, ''),                                                # no cluster.json
])
def test_the_refusal_names_the_management_vm(cluster_json, sentence):
    files = {'/opt/tak/CoreConfig.xml': CLUSTER}
    if cluster_json is not None:
        files['/etc/takguard/cluster.json'] = cluster_json
    body, status = _hook(_load(files), 'POST', '/api/takserver/update')
    assert status == 409
    assert body['error'].endswith("with the cluster's own tooling." + sentence)


def test_hook_is_registered_before_request():
    node = _segment('refuse_single_host_changes_on_a_cluster_member')
    assert any(ast.unparse(d) == 'app.before_request' for d in node.decorator_list)


def test_hook_reads_nothing_for_unlisted_routes():
    ns = _load({'/opt/tak/CoreConfig.xml': CLUSTER})
    _hook(ns, 'POST', '/api/takportal/sync')
    assert ns['reads'] == []


# --- 5. the list names real routes -------------------------------------------------------

def test_every_refused_path_is_a_route():
    routes = set(re.findall(r"@app\.route\('([^']+)'", SRC))
    ns = _load()
    for p in ns['_TAK_CLUSTER_REFUSED']:
        hits = [r for r in routes if (r.startswith(p) if p.endswith('/') else r == p)]
        assert hits, f'{p} matches no route'
    assert any(r.startswith('/api/console/stack-backup/') and r.endswith('/restore') for r in routes)


# --- 6. the self-repairs stand down on a member ------------------------------------------

@pytest.mark.parametrize('name,returns', [
    ('_heal_takserver_coreconfig_step8', 'None'),
    ('_resync_ldap_credential_to_coreconfig', "(False, 'cluster_member')"),
])
def test_self_repairs_return_first_on_a_member(name, returns):
    body = [n for n in _segment(name).body
            if not (isinstance(n, ast.Expr) and isinstance(getattr(n, 'value', None), ast.Constant))]
    body = [n for n in body if not isinstance(n, ast.Import)]
    first = body[0]
    assert isinstance(first, ast.If)
    assert ast.unparse(first.test) == '_tak_cluster_member()'
    assert isinstance(first.body[0], ast.Return)
    assert ast.unparse(first.body[0].value) == returns


# --- 7. 8446 is the cluster's ----------------------------------------------------------------

def test_the_8446_install_returns_first_on_a_member():
    body = [n for n in _segment('install_le_cert_on_8446').body
            if not (isinstance(n, ast.Expr) and isinstance(getattr(n, 'value', None), ast.Constant))]
    first = body[0]
    assert isinstance(first, ast.If)
    assert ast.unparse(first.test) == '_tak_cluster_member()'
    assert isinstance(first.body[-1], ast.Return)
    assert ast.unparse(first.body[-1].value) == 'False'


def test_a_deploy_on_a_member_does_not_wait_for_a_certificate():
    src = ast.get_source_segment(SRC, _segment('_install_le_cert_on_8446_at_deploy'))
    assert re.search(r"if not ok and .* and not _tak_cluster_member\(\):\n\s+log_step", src)
