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
"""Cluster operations: the console offers what the deployment lists, and nothing else.

Proofs:
  1. without /etc/infratak/cluster-ops.json, or with one that is not root's alone, there
     are no operations;
  2. values are checked by the runner's rules: declared variables only, each of its type;
  3. a request is written once, readable by the runner's group, never through a link;
  4. recent runs, a run's result from its journal, and the file a run made;
  5. in app.py: no menu entry without the file, every route signed-in, a run asks for the
     admin password before anything else, one run at a time, started through the broker;
  6. the monitoring tools the file lists: only known ones with http(s) addresses, each with a
     menu entry, and their status read from checkd's metrics or Grafana's health.
(A member's refusal naming the management VM: tests/test_console_cluster_member_guard.py.)
"""

import ast
import json
import os
import pathlib
import re
import stat
import sys
import types

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import cluster_ops as co  # noqa: E402

SRC = (REPO / 'app.py').read_text()
TREE = ast.parse(SRC)

CONF = {
    'version': 1, 'cluster': 'tak',
    'operations': [
        {'id': 'restart', 'label': 'Ordered restart', 'playbook': 'cluster-restart.yml',
         'confirm': 'Restarts TAK on every member in order.'},
        {'id': 'heap', 'label': 'Set TAK heap', 'playbook': 'cluster-heap.yml',
         'vars': {'heap_gb': {'type': 'int', 'min': 2, 'max': 64}}},
        {'id': 'client-cert', 'label': 'Client certificate', 'playbook': 'cluster-client-cert.yml',
         'vars': {'cert_name': {'type': 'string', 'pattern': '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$',
                                'max_length': 64}},
         'artifact': '{cert_name}.p12'},
        {'id': 'os-patch', 'label': 'OS patches', 'playbook': 'cluster-os-patch.yml',
         'vars': {'os_patch_mode': {'type': 'enum', 'values': ['plan', 'apply']}}},
    ],
}


@pytest.fixture
def conf_file(tmp_path, monkeypatch):
    """The switch file, owned by root (as the deployment writes it) unless a test says not."""
    path = tmp_path / 'cluster-ops.json'
    path.write_text(json.dumps(CONF))
    path.chmod(0o640)
    owner = {'uid': 0}
    real = os.lstat

    def lstat(p, *a, **kw):
        st = real(p, *a, **kw)
        if str(p) != str(path):
            return st
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, owner['uid'],
                               st.st_gid, st.st_size, int(st.st_atime), int(st.st_mtime),
                               int(st.st_ctime)))
    monkeypatch.setattr(co.os, 'lstat', lstat)
    return types.SimpleNamespace(path=path, owner=owner)


# 1 -------------------------------------------------------------------------------------

def test_no_file_no_operations(tmp_path):
    assert not co.present(str(tmp_path / 'none.json'))
    assert co.load(str(tmp_path / 'none.json')) is None


def test_the_listed_operations(conf_file):
    conf = co.load(str(conf_file.path))
    assert conf['cluster'] == 'tak'
    assert [o['id'] for o in conf['operations']] == ['restart', 'heap', 'client-cert', 'os-patch']
    # The console sees no playbook names: what runs is the runner's business.
    assert all('playbook' not in o for o in conf['operations'])


def test_a_file_someone_else_owns_is_ignored(conf_file):
    conf_file.owner['uid'] = 1000
    assert co.load(str(conf_file.path)) is None


@pytest.mark.parametrize('mode', [0o662, 0o646])
def test_a_file_others_can_write_is_ignored(conf_file, mode):
    conf_file.path.chmod(mode)
    assert co.load(str(conf_file.path)) is None


@pytest.mark.parametrize('text', ['not json', '[]', json.dumps({**CONF, 'version': 2})])
def test_an_unreadable_file_is_ignored(conf_file, text):
    conf_file.path.write_text(text)
    assert co.load(str(conf_file.path)) is None


def test_bad_entries_are_left_out(conf_file):
    bad = dict(CONF, operations=CONF['operations'] + [
        {'id': '../x', 'label': 'bad id'},
        {'id': 'badvar', 'vars': {'Not-A-Name': {'type': 'int'}}},
        {'id': 'badspec', 'vars': {'heap_gb': 'int'}},
    ])
    conf_file.path.write_text(json.dumps(bad))
    assert [o['id'] for o in co.load(str(conf_file.path))['operations']] == [
        'restart', 'heap', 'client-cert', 'os-patch']


@pytest.mark.parametrize('operations', [5, 'restart', {'id': 'restart'}, None])
def test_operations_that_are_not_a_list_are_none(conf_file, operations):
    conf_file.path.write_text(json.dumps(dict(CONF, operations=operations)))
    assert co.load(str(conf_file.path))['operations'] == []


def test_a_number_choice_is_chosen_by_its_text():
    spec = {'type': 'enum', 'values': [2, 4, True]}
    assert co.check_value('n', spec, '4') == 4 and co.check_value('n', spec, 4) == 4
    for given in ('3', 'True', '04'):
        with pytest.raises(co.Refused):
            co.check_value('n', spec, given)


# 2 -------------------------------------------------------------------------------------

def _op(conf_file, op_id):
    return co.operation(co.load(str(conf_file.path)), op_id)


def test_unknown_operation(conf_file):
    with pytest.raises(co.Refused):
        _op(conf_file, 'rm-rf')


@pytest.mark.parametrize('op_id, given, values', [
    ('restart', {}, {}),
    ('heap', {'heap_gb': 8}, {'heap_gb': 8}),
    ('heap', {'heap_gb': '8'}, {'heap_gb': 8}),          # a form field
    ('os-patch', {'os_patch_mode': 'plan'}, {'os_patch_mode': 'plan'}),
    ('client-cert', {'cert_name': 'user.1'}, {'cert_name': 'user.1'}),
])
def test_values_that_pass(conf_file, op_id, given, values):
    assert co.check_vars(_op(conf_file, op_id), given) == values


@pytest.mark.parametrize('op_id, given', [
    ('restart', {'extra': 1}),                          # undeclared
    ('heap', {}),                                       # missing
    ('heap', {'heap_gb': 1}), ('heap', {'heap_gb': 65}),
    ('heap', {'heap_gb': True}), ('heap', {'heap_gb': 4.5}), ('heap', {'heap_gb': '4; reboot'}),
    ('os-patch', {'os_patch_mode': 'apply --force'}),
    ('client-cert', {'cert_name': '../etc'}),
    ('client-cert', {'cert_name': 'a' * 65}),
    ('client-cert', {'cert_name': ['user']}),
    ('client-cert', 'cert_name=user'),
])
def test_values_that_are_refused(conf_file, op_id, given):
    with pytest.raises(co.Refused):
        co.check_vars(_op(conf_file, op_id), given)


def test_template_characters_never_pass_whatever_the_pattern():
    # Ansible templates extra vars: {{ }} or {% %} would run on the management VM.
    op = {'id': 'x', 'vars': {'v': {'type': 'string', 'pattern': '^.*$'}}}
    for value in ('{{ lookup("pipe", "id") }}', '{% raw %}', 'a#b'):
        with pytest.raises(co.Refused):
            co.check_vars(op, {'v': value})


def test_unanchored_patterns_are_refused():
    op = {'id': 'x', 'vars': {'v': {'type': 'string', 'pattern': '[a-z]+'}}}
    with pytest.raises(co.Refused):
        co.check_vars(op, {'v': 'abc'})


# 3 -------------------------------------------------------------------------------------

@pytest.fixture
def state(tmp_path):
    (tmp_path / 'requests').mkdir()
    (tmp_path / 'out').mkdir()
    return tmp_path


def test_a_request_is_written_once(state):
    run = co.new_run_id()
    assert co.RUN_ID.fullmatch(run)
    co.write_request(run, 'heap', {'heap_gb': 8}, str(state))
    path = state / 'requests' / f'{run}.json'
    assert json.loads(path.read_text()) == {'op': 'heap', 'vars': {'heap_gb': 8}}
    st = path.stat()
    assert stat.S_IMODE(st.st_mode) == 0o640                 # the runner's group reads it
    assert st.st_gid == (state / 'requests').stat().st_gid
    with pytest.raises(FileExistsError):
        co.write_request(run, 'restart', {}, str(state))


def test_a_request_is_never_written_through_a_link(state, tmp_path):
    run = co.new_run_id()
    target = tmp_path / 'elsewhere'
    (state / 'requests' / f'{run}.json').symlink_to(target)
    with pytest.raises(OSError):
        co.write_request(run, 'restart', {}, str(state))
    assert not target.exists()


@pytest.mark.parametrize('run', ['', '../../etc/x', 'ABCDEF0123456789', '0123'])
def test_bad_run_ids(state, run):
    with pytest.raises(co.Refused):
        co.write_request(run, 'restart', {}, str(state))
    assert co.read_request(run, str(state)) is None


# 4 -------------------------------------------------------------------------------------

def test_recent_runs_newest_first(state):
    ids = []
    for n in range(4):
        run = co.new_run_id()
        co.write_request(run, 'heap', {'heap_gb': 2 + n}, str(state))
        os.utime(state / 'requests' / f'{run}.json', (1000 + n, 1000 + n))
        ids.append(run)
    (state / 'requests' / 'notes.txt').write_text('x')
    (state / 'requests' / 'zz.json').write_text('{}')
    runs = co.runs(str(state), limit=3)
    assert [r['id'] for r in runs] == ids[::-1][:3]
    assert runs[0] == {'id': ids[3], 'op': 'heap', 'vars': {'heap_gb': 5}, 'started': 1003}
    assert co.runs(str(state / 'missing')) == []
    assert co.started(ids[0], str(state)) == 1000
    assert co.started('0123456789abcdef', str(state)) is None
    assert co.started('../../etc/passwd', str(state)) is None


@pytest.mark.parametrize('log, state_, line', [
    ('operation heap\nPLAY RECAP\nRESULT ok\n', 'ok', 'RESULT ok'),
    ('RESULT failed rc=2', 'failed', 'RESULT failed rc=2'),
    ('2026-12-07T05:01:00+0000 w infratak-cluster-op[7]: RESULT failed: refused: x\n'
     '2026-12-07T05:01:00+0000 w systemd[1]: infratak-cluster-op@0123456789abcdef.service: Failed.',
     'failed', 'RESULT failed: refused: x'),
    ('2026-12-07T05:01:00+0000 w infratak-cluster-op[7]: RESULT ok', 'ok', 'RESULT ok'),
    ('TASK [Patch]\nok: [tak-lab-pg-2]', None, ''),
    ('', None, ''),
])
def test_the_result_is_the_runners_last_line(log, state_, line):
    assert co.result(log) == (state_, line)


def test_the_file_a_run_made(conf_file, state):
    op = _op(conf_file, 'client-cert')
    run = co.new_run_id()
    assert co.artifact_path(op, {'cert_name': 'user1'}, run, str(state)) == \
        str(state / 'out' / run / 'user1.p12')
    assert co.artifact_path(op, {}, run, str(state)) is None
    assert co.artifact_path(op, {'cert_name': '../x'}, run, str(state)) is None
    assert co.artifact_path(op, {'cert_name': 'user1'}, '../x', str(state)) is None
    assert co.artifact_path(_op(conf_file, 'heap'), {'heap_gb': 4}, run, str(state)) is None


# 5 -------------------------------------------------------------------------------------

def _function(name):
    for node in TREE.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f'{name} not in app.py')


def _routes(node):
    out = []
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and getattr(d.func, 'attr', '') == 'route':
            out.append(d.args[0].value)
    return out


ROUTES = {
    'cluster_ops_page': '/cluster-ops',
    'cluster_ops_list': '/api/cluster-ops',
    'cluster_ops_run': '/api/cluster-ops/<op_id>/run',
    'cluster_ops_run_status': '/api/cluster-ops/runs/<run_id>',
    'cluster_ops_artifact': '/api/cluster-ops/runs/<run_id>/artifact',
    'cluster_monitoring_page': '/cluster-monitoring/<tool_id>',
    'cluster_monitoring_status': '/api/cluster-monitoring/<tool_id>',
}
PAGES = ('cluster_ops_page', 'cluster_monitoring_page')


@pytest.mark.parametrize('name, path', ROUTES.items())
def test_every_route_is_signed_in(name, path):
    node = _function(name)
    assert _routes(node) == [path]
    assert any(getattr(d, 'id', '') == 'login_required' for d in node.decorator_list)


def test_the_menu_entry_only_with_the_file():
    src = ast.get_source_segment(SRC, _function('render_sidebar'))
    assert re.search(r"if _cluster_ops\.present\(\):\n\s+parts\.append\(link\('/cluster-ops'", src)


@pytest.mark.parametrize('name', [n for n in ROUTES if n not in PAGES])
def test_api_routes_answer_404_without_the_file(name):
    src = ast.get_source_segment(SRC, _function(name))
    assert 'conf, err = _cluster_ops_conf_or_404()\n    if err:\n        return err' in src


def test_a_run_asks_for_the_password_before_anything_else():
    src = ast.get_source_segment(SRC, _function('cluster_ops_run'))
    order = [src.index(s) for s in ('_require_admin_password(data)', '_cluster_ops.check_vars(',
                                    '_cluster_op_start(op, values)')]
    assert order == sorted(order)
    assert "'Another cluster operation is running" in src and '409' in src
    start = ast.get_source_segment(SRC, _function('_cluster_op_start'))
    order = [start.index(s) for s in ('_cluster_op_running()', '_cluster_ops.write_request(',
                                      "_sudo_wrap(['systemctl', 'start', '--no-block'")]
    assert order == sorted(order)


def test_the_running_check_and_the_start_are_one_step():
    src = ast.get_source_segment(SRC, _function('_cluster_op_start'))
    lock = src.index('with _cluster_ops.start_lock():')
    assert lock < src.index('_cluster_op_running()') < src.index("_sudo_wrap(['systemctl', 'start'")
    # held until systemd lists the run it started
    assert src.index("_sudo_wrap(['systemctl', 'start'") < src.rindex('_cluster_op_running()')


def test_the_start_lock_is_held_against_other_processes(state):
    import fcntl
    import subprocess
    probe = ('import fcntl, os, sys\n'
             'fd = os.open(sys.argv[1], os.O_RDWR)\n'
             'try:\n    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\nexcept BlockingIOError:\n    sys.exit(3)\n')
    lock = str(state / 'requests' / '.start.lock')
    with co.start_lock(str(state)):
        assert subprocess.run([sys.executable, '-c', probe, lock]).returncode == 3
    assert subprocess.run([sys.executable, '-c', probe, lock]).returncode == 0
    assert co.runs(str(state)) == []                          # the lock file is not a run


def test_one_run_at_a_time_finds_the_running_unit():
    src = ast.get_source_segment(SRC, _function('_cluster_op_running'))
    ns = {'subprocess': types.SimpleNamespace(run=lambda *a, **k: types.SimpleNamespace(
        stdout='infratak-cluster-op@0123456789abcdef.service loaded active running Cluster operation\n')),
        're': re, '_cluster_ops': co}
    exec(src, ns)
    assert ns['_cluster_op_running']() == '0123456789abcdef'
    ns['subprocess'] = types.SimpleNamespace(run=lambda *a, **k: types.SimpleNamespace(stdout=''))
    assert ns['_cluster_op_running']() == ''


# 6 -------------------------------------------------------------------------------------

TOOLS = [
    {'id': 'nuthatch', 'label': 'Nuthatch', 'url': 'https://10.0.0.5:7780/',
     'status': 'http://127.0.0.1:6559/metrics'},
    {'id': 'grafana', 'label': 'Grafana', 'url': 'http://10.0.0.6:3000/',
     'status': 'http://10.0.0.6:3000/api/health'},
]


def test_no_monitoring_listed_no_tools(conf_file):
    assert co.load(str(conf_file.path))['monitoring'] == []


@pytest.mark.parametrize('monitoring', [5, 'nuthatch', {'id': 'nuthatch'}])
def test_monitoring_that_is_not_a_list_is_none_and_the_operations_stay(conf_file, monitoring):
    # A typo in the file must not take the sidebar, and so every page, down with it.
    conf_file.path.write_text(json.dumps(dict(CONF, monitoring=monitoring)))
    conf = co.load(str(conf_file.path))
    assert conf['monitoring'] == [] and conf['operations']


def test_the_listed_monitoring_tools(conf_file):
    conf_file.path.write_text(json.dumps(dict(CONF, monitoring=TOOLS + [
        {'id': 'signoz', 'label': 'not a kind the console reads', 'url': 'http://x/', 'status': 'http://x/'},
        {'id': 'grafana', 'label': 'no status', 'url': 'http://10.0.0.6:3000/'},
        {'id': 'nuthatch', 'label': 'a script', 'url': 'javascript:alert(1)', 'status': 'http://x/'},
    ])))
    conf = co.load(str(conf_file.path))
    listed = [dict(t, site=None) for t in TOOLS]
    assert conf['monitoring'] == listed
    assert co.monitoring_tool(conf, 'grafana') == listed[1]
    assert co.monitoring_tool(conf, 'signoz') is None


class _Reply:
    def __init__(self, body):
        self.body = body.encode()

    def read(self, n=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _status(monkeypatch, tool, body=None, error=None):
    def urlopen(url, timeout, context):
        assert url == tool['status']
        if error:
            raise error
        return _Reply(body)
    monkeypatch.setattr(co.urllib.request, 'urlopen', urlopen)
    return co.monitoring_status(tool)


def test_nuthatch_status_from_checkds_metrics(monkeypatch):
    metrics = """# HELP checkd_objects Hosts and services by state.
checkd_objects{kind="host",state="UP"} 14
checkd_objects{kind="host",state="DOWN"} 1
checkd_objects{kind="service",state="OK"} 110
checkd_objects{kind="service",state="WARNING"} 6
checkd_pool_workers{pool="host_a"} 1
"""
    s = _status(monkeypatch, TOOLS[0], metrics)
    assert s == {'up': True, 'error': '', 'summary': {'host': {'UP': 14, 'DOWN': 1},
                                                      'service': {'OK': 110, 'WARNING': 6}}}


def test_grafana_status_from_its_health(monkeypatch):
    s = _status(monkeypatch, TOOLS[1], '{"database":"ok","version":"13.3.2","commit":"abc"}')
    assert s == {'up': True, 'error': '', 'summary': {'version': '13.3.2', 'database': True}}
    s = _status(monkeypatch, TOOLS[1], '{"database":"failing","version":"13.3.2"}')
    assert s == {'up': True, 'error': '', 'summary': {'version': '13.3.2', 'database': False}}
    assert not _status(monkeypatch, TOOLS[1], '<html>a login page</html>')['up']
    for body in ('[]', 'null', '"13.3.2"', '3', '{"version":"13.3.2"}'):    # not Grafana's answer
        assert _status(monkeypatch, TOOLS[1], body) == {'up': False, 'error': 'not Grafana (no health answer)',
                                                        'summary': {}}


def test_a_tool_that_does_not_answer(monkeypatch):
    s = _status(monkeypatch, TOOLS[0], error=OSError('Connection refused'))
    assert s == {'up': False, 'error': 'Connection refused', 'summary': {}}


def test_a_menu_entry_for_each_tool_only_with_the_file():
    src = ast.get_source_segment(SRC, _function('render_sidebar'))
    block = src[src.index('if _cluster_ops.present():'):]
    assert re.search(r"for tool in \(_cluster_ops\.load\(\) or \{\}\)\.get\('monitoring', \[\]\):\n"
                     r"(?:\s+#[^\n]*\n|\s+badge = [^\n]*\n(?:\s+[^\n]*\n)*?)*"
                     r"\s+parts\.append\(link\(f'/cluster-monitoring/\{tool\[\"id\"\]\}'", block)
    assert 'html.escape(tool["label"])' in block

