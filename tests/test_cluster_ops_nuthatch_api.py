"""Nuthatch's hosts and problems in the console (cluster-ops.json monitoring[].api).

The deployment gives the console a read-only Nuthatch token in a root-owned file; the console
asks Nuthatch's /api/v1/query from the server, and the browser sees only hosts and problems.
"""
import ast
import io
import json
import os
import pathlib
import sys
import types
import urllib.error

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import cluster_ops as co  # noqa: E402

SRC = (REPO / 'app.py').read_text()
API = {'url': 'http://127.0.0.1:7780', 'token_file': '/etc/infratak/nuthatch-console.token'}
NUTHATCH = {'id': 'nuthatch', 'label': 'Nuthatch', 'url': 'https://nuthatch.example.com/',
            'status': 'http://127.0.0.1:6559/metrics'}


def _conf(tmp_path, monkeypatch, tool):
    path = tmp_path / 'cluster-ops.json'
    path.write_text(json.dumps({'version': 1, 'cluster': 'tak', 'operations': [], 'monitoring': [tool]}))
    path.chmod(0o640)
    real = os.lstat

    def lstat(p, *a, **kw):
        st = real(p, *a, **kw)
        if str(p) != str(path):
            return st
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, st.st_gid, st.st_size,
                               int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
    monkeypatch.setattr(co.os, 'lstat', lstat)
    return co.load(str(path))


def test_the_api_entry_is_read(tmp_path, monkeypatch):
    conf = _conf(tmp_path, monkeypatch, dict(NUTHATCH, api=API))
    assert co.monitoring_tool(conf, 'nuthatch')['api'] == API


@pytest.mark.parametrize('api', [
    'http://127.0.0.1:7780', {'url': 'javascript:x', 'token_file': API['token_file']},
    {'url': API['url'], 'token_file': '/root/token'}, {'url': API['url'], 'token_file': 'nuthatch.token'},
    {'url': API['url'], 'token_file': '/etc/infratak/../shadow'}, {'url': API['url']},
])
def test_a_bad_api_entry_is_left_out_and_the_tool_stays(tmp_path, monkeypatch, api):
    tool = co.monitoring_tool(_conf(tmp_path, monkeypatch, dict(NUTHATCH, api=api)), 'nuthatch')
    assert tool is not None and 'api' not in tool


def test_grafana_takes_no_api(tmp_path, monkeypatch):
    graf = {'id': 'grafana', 'label': 'Grafana', 'url': 'http://g/', 'status': 'http://g/api/health', 'api': API}
    assert 'api' not in co.monitoring_tool(_conf(tmp_path, monkeypatch, graf), 'grafana')


@pytest.fixture
def token(tmp_path, monkeypatch):
    path = tmp_path / 'nuthatch-console.token'
    path.write_text('nh_abcdefghijklmnop\n')
    path.chmod(0o640)
    owner = {'uid': 0}
    real = os.lstat

    def lstat(p, *a, **kw):
        st = real(p, *a, **kw)
        if str(p) != str(path):
            return st
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, owner['uid'], st.st_gid,
                               st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
    monkeypatch.setattr(co.os, 'lstat', lstat)
    return types.SimpleNamespace(path=path, owner=owner, tool=dict(NUTHATCH, api=dict(API, token_file=str(path))))


def test_the_token_is_read_from_roots_file(token):
    assert co._read_token(str(token.path)) == 'nh_abcdefghijklmnop'


@pytest.mark.parametrize('mode', [0o644, 0o604, 0o660, 0o666])
def test_a_token_others_may_read_or_the_group_write_is_not_used(token, mode):
    token.path.chmod(mode)
    assert co._read_token(str(token.path)) is None


def test_a_token_someone_else_owns_is_not_used(token):
    token.owner['uid'] = 1000
    assert co._read_token(str(token.path)) is None


def test_a_token_with_odd_characters_is_not_used(token):
    token.path.write_text('nh_abc\r\nX-Evil: 1')
    assert co._read_token(str(token.path)) is None


class _Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


HOSTS = [
    {'name': 'tak-2', 'state': 0, 'plugin_output': 'PING OK', 'last_state_change': 100, 'acknowledged': 0,
     'scheduled_downtime_depth': 1, 'groups': ['tak'], 'backend': 'checkd'},
    {'name': 'pg-1', 'state': 1, 'plugin_output': 'CRITICAL - Host Unreachable', 'last_state_change': 200,
     'acknowledged': 1, 'scheduled_downtime_depth': 0, 'groups': ['database'], 'backend': 'checkd'},
    {'name': 'mgmt', 'state': 0, 'plugin_output': 'PING OK', 'last_state_change': 5, 'acknowledged': 0,
     'scheduled_downtime_depth': 0, 'groups': [], 'backend': 'checkd'},
]
SERVICES = [
    {'host_name': 'tak-2', 'description': 'Security updates', 'state': 1, 'plugin_output': '3 pending',
     'last_state_change': 50, 'acknowledged': 0, 'scheduled_downtime_depth': 0, 'host_groups': ['tak'],
     'backend': 'checkd'},
]


def _serve(monkeypatch, replies, seen):
    def urlopen(api, req, timeout):
        seen.append({'url': req.full_url, 'auth': req.get_header('Authorization'),
                     'body': json.loads(req.data), 'method': req.get_method()})
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return _Reply(json.dumps(r).encode())
    monkeypatch.setattr(co, '_nh_open', urlopen)


def test_hosts_and_problems_from_nuthatch(token, monkeypatch):
    seen = []
    _serve(monkeypatch, [{'rows': HOSTS, 'total': None, 'errors': {}}, {'rows': SERVICES, 'total': 1, 'errors': {}}], seen)
    h = co.nuthatch_health(token.tool)
    assert [s['url'] for s in seen] == ['http://127.0.0.1:7780/api/v1/query'] * 2
    assert all(s['auth'] == 'Bearer nh_abcdefghijklmnop' and s['method'] == 'POST' for s in seen)
    assert seen[0]['body']['table'] == 'hosts' and 'headers' not in seen[0]['body']
    assert seen[1]['body']['table'] == 'services' and seen[1]['body']['headers'] == ['Filter: state != 0']
    assert h['available'] and h['error'] == ''
    assert [(x['role'], x['name'], x['state']) for x in h['hosts']] == [
        ('', 'mgmt', 'UP'), ('database', 'pg-1', 'DOWN'), ('tak', 'tak-2', 'UP')]
    pg = h['hosts'][1]
    assert pg['acknowledged'] and not pg['downtime'] and pg['output'] == 'CRITICAL - Host Unreachable'
    assert h['hosts'][2]['downtime']
    assert h['services'] == [{'host': 'tak-2', 'service': 'Security updates', 'role': 'tak', 'state': 'WARNING',
                              'output': '3 pending', 'since': 50, 'acknowledged': False, 'downtime': False}]


def test_no_api_entry_nothing_to_show(monkeypatch):
    monkeypatch.setattr(co, '_nh_open', lambda *a, **k: pytest.fail('asked without a token'))
    assert co.nuthatch_health(NUTHATCH) == {'available': False, 'error': '', 'hosts': [], 'services': []}


def test_no_usable_token_says_so_and_asks_nothing(token, monkeypatch):
    token.path.chmod(0o644)
    monkeypatch.setattr(co, '_nh_open', lambda *a, **k: pytest.fail('asked with a bad token'))
    h = co.nuthatch_health(token.tool)
    assert h['available'] and 'no usable token' in h['error'] and h['hosts'] == []


@pytest.mark.parametrize('error,said', [
    (urllib.error.HTTPError('u', 401, 'x', {}, None), "Nuthatch refused the console's token"),
    (urllib.error.HTTPError('u', 403, 'x', {}, None), "Nuthatch refused the console's token"),
    (urllib.error.HTTPError('u', 500, 'x', {}, None), 'Nuthatch answered 500'),
    (urllib.error.HTTPError('u', 400, 'x', {}, io.BytesIO(b'{"error": "no such column: groups"}')),
     'Nuthatch answered 400: no such column: groups'),
    (urllib.error.HTTPError('u', 302, 'x', {}, None), 'Nuthatch answered 302 (a redirect, not followed)'),
    (urllib.error.URLError('Connection refused'), 'Connection refused'),
    (ValueError("Nuthatch's engine did not answer: checkd: no answer"), "Nuthatch's engine did not answer: checkd: no answer"),
])
def test_errors_are_said_not_raised(token, monkeypatch, error, said):
    _serve(monkeypatch, [error], [])
    h = co.nuthatch_health(token.tool)
    assert h == {'available': True, 'error': said, 'hosts': [], 'services': []}


@pytest.mark.parametrize('answer', [[], None, {'rows': 'x'}, {'error': 'log in first'}])
def test_an_answer_that_is_not_nuthatchs(token, monkeypatch, answer):
    _serve(monkeypatch, [answer], [])
    h = co.nuthatch_health(token.tool)
    assert h['available'] and h['error'] and h['hosts'] == []


def test_an_engine_that_did_not_answer_is_an_error_not_all_well(token, monkeypatch):
    # Nuthatch answers 200 with no rows and, beside them, why: never "every host up".
    _serve(monkeypatch, [{'rows': [], 'total': 0, 'errors': {'checkd': 'connect ECONNREFUSED'}}], [])
    h = co.nuthatch_health(token.tool)
    assert h == {'available': True, 'error': "Nuthatch's engine did not answer: checkd: connect ECONNREFUSED",
                 'hosts': [], 'services': []}


def test_no_hosts_at_all_is_an_error_not_all_well(token, monkeypatch):
    _serve(monkeypatch, [{'rows': [], 'errors': {}}, {'rows': [], 'errors': {}}], [])
    h = co.nuthatch_health(token.tool)
    assert h['error'] == "Nuthatch shows the console's token no hosts" and h['hosts'] == []


def test_worst_first_and_the_role_among_other_groups(token, monkeypatch):
    services = [dict(SERVICES[0], description=d, state=st) for d, st in (('a', 1), ('b', 3), ('c', 2))]
    hosts = [dict(HOSTS[0], groups=['linux', 'tak'])]
    _serve(monkeypatch, [{'rows': hosts}, {'rows': services}], [])
    h = co.nuthatch_health(token.tool)
    assert [s['state'] for s in h['services']] == ['CRITICAL', 'UNKNOWN', 'WARNING']
    assert h['hosts'][0]['role'] == 'tak'


def test_the_token_goes_to_the_api_url_only(monkeypatch):
    made = []

    def build_opener(*handlers):
        made.append(handlers)
        return types.SimpleNamespace(open=lambda req, timeout: 'opened')
    monkeypatch.setattr(co.urllib.request, 'build_opener', build_opener)
    for url, checked in (('https://127.0.0.1:7780', False), ('https://localhost:7780', False),
                         ('https://nuthatch.example.com', True), ('https://192.0.2.10:7780', True)):
        assert co._nh_open({'url': url}, None, 5) == 'opened'
        handlers = made.pop()
        assert co._NoRedirect in handlers
        ctx = next(h for h in handlers if isinstance(h, co.urllib.request.HTTPSHandler))._context
        assert (ctx.verify_mode == co.ssl.CERT_REQUIRED and ctx.check_hostname) is checked, url
    assert co._NoRedirect().redirect_request(None, None, 302, 'Found', {}, 'https://elsewhere/') is None


def test_one_answer_serves_every_page_for_a_while():
    asked = []
    key = ('test', object())
    assert co.cached(key, 60, lambda: asked.append(1) or 'a') == 'a'
    assert co.cached(key, 60, lambda: asked.append(1) or 'b') == 'a'
    assert co.cached(key, 0, lambda: asked.append(1) or 'c') == 'c'
    assert len(asked) == 2


def test_odd_values_do_not_break_it(token, monkeypatch):
    odd = [{'name': None, 'state': 'x', 'groups': 'tak', 'plugin_output': 7, 'last_state_change': True},
           'not a row']
    _serve(monkeypatch, [{'rows': odd}, {'rows': [{'state': 9}]}], [])
    h = co.nuthatch_health(token.tool)
    assert h['hosts'] == [{'name': '', 'role': '', 'state': 'UP', 'output': '7', 'since': 0,
                           'acknowledged': False, 'downtime': False}]
    assert h['services'][0]['state'] == 'UNKNOWN'


def _function(name):
    return next(n for n in ast.walk(ast.parse(SRC)) if isinstance(n, ast.FunctionDef) and n.name == name)


def test_the_route_is_signed_in_and_asks_with_the_server():
    fn = _function('cluster_monitoring_nuthatch_health')
    deco = [ast.get_source_segment(SRC, d) for d in fn.decorator_list]
    assert deco == ["app.route('/api/cluster-monitoring/nuthatch/health')", 'login_required']
    body = ast.get_source_segment(SRC, fn)
    assert '_cluster_ops.nuthatch_health(tool)' in body and '_cluster_ops.cached(' in body


def test_the_browser_never_gets_the_token():
    # The pages ask the console's route; nothing hands them the token file or its content.
    for page in ('templates/cluster_monitoring.html', 'templates/cluster_ops.html'):
        text = (REPO / page).read_text()
        assert '/api/cluster-monitoring/nuthatch/health' in text
        assert 'token_file' not in text and 'Bearer' not in text and 'tool.api' not in text
    page = ast.get_source_segment(SRC, _function('cluster_ops_page'))
    assert "nuthatch_health=bool(nh and nh.get('api'))" in page and 'token' not in page


def test_the_menu_badge_only_with_a_token_and_as_the_page_counts():
    # Without an api entry the menu is as before; with one, the badge reads the same hosts and
    # problems as the page (acknowledged and downtime left out), not while the tab is hidden.
    sidebar = ast.get_source_segment(SRC, _function('render_sidebar'))
    assert "if tool['id'] == 'nuthatch' and tool.get('api') else ''" in sidebar
    assert "fetch('/api/cluster-monitoring/nuthatch/health'," in SRC
    assert "fetch('/api/cluster-monitoring/nuthatch'," not in SRC
    assert 'if(document.hidden)return;' in SRC and '!x.acknowledged&&!x.downtime' in SRC
