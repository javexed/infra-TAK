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
"""A cluster's monitoring tools served under a name by its management console's Caddy
(cluster-ops.json "monitoring", "site").

Proofs:
  1. the entry is used only whole: a host name, an http(s)://host:port upstream, networks;
     a tool without one is listed as before;
  2. the generator adds a site for each, with the console's certificate: proxied to the tool,
     limited to allowed_from when given, never a second site for a name already served;
  3. Caddy accepts what it writes;
  4. the tool's page says what signing in once through Authentik needs, and links to set up
     what is missing.
"""

import ast
import json
import os
import pathlib
import subprocess
import sys
import types

import jinja2
import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import cluster_ops as co  # noqa: E402

SRC = (REPO / 'app.py').read_text()
TREE = ast.parse(SRC)

NUTHATCH = {'id': 'nuthatch', 'label': 'Nuthatch', 'url': 'https://nuthatch.example.com/',
            'status': 'http://127.0.0.1:6559/metrics'}
SITE = {'name': 'nuthatch.example.com', 'upstream': 'http://127.0.0.1:7780', 'allowed_from': []}


def _function(name):
    for node in TREE.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(SRC, node)
    raise AssertionError(f'{name} not in app.py')


@pytest.fixture
def root_owned(monkeypatch):
    real = os.lstat

    def lstat(p, *a, **kw):
        st = real(p, *a, **kw)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, st.st_gid,
                               st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
    monkeypatch.setattr(co.os, 'lstat', lstat)


def _tools(tmp_path, *tools):
    path = tmp_path / 'cluster-ops.json'
    path.write_text(json.dumps({'version': 1, 'operations': [], 'monitoring': list(tools)}))
    path.chmod(0o644)
    return co.load(str(path))['monitoring']


# 1 -------------------------------------------------------------------------------------

def test_a_tool_without_a_site(tmp_path, root_owned):
    assert _tools(tmp_path, NUTHATCH) == [dict(NUTHATCH, site=None)]


def test_the_site(tmp_path, root_owned):
    site = dict(SITE, name='Nuthatch.Example.com', allowed_from=['10.0.0.7/24', '10.1.0.5'])
    assert _tools(tmp_path, dict(NUTHATCH, site=site))[0]['site'] == dict(
        SITE, allowed_from=['10.0.0.0/24', '10.1.0.5/32'])


@pytest.mark.parametrize('bad', [
    dict(SITE, name='nuthatch'),                                  # no domain
    dict(SITE, name='nuthatch.example.com {'),                    # a line into the Caddyfile
    dict(SITE, name='nuthatch.example.com\n    import x'),
    dict(SITE, upstream='127.0.0.1:7780'),                        # no scheme
    dict(SITE, upstream='ftp://127.0.0.1:7780'),
    dict(SITE, upstream='http://127.0.0.1'),                      # no port
    dict(SITE, upstream='http://127.0.0.1:7780/x'),
    dict(SITE, upstream='http://127.0.0.1:7780 {'),
    dict(SITE, allowed_from=['10.0.0.0/24 {']),
    dict(SITE, allowed_from=['nowhere']),
    dict(SITE, allowed_from='10.0.0.0/24'),
    'nuthatch.example.com',
])
def test_a_site_that_is_not_whole_is_ignored(tmp_path, root_owned, bad):
    assert _tools(tmp_path, dict(NUTHATCH, site=bad)) == [dict(NUTHATCH, site=None)]


# 2 -------------------------------------------------------------------------------------

def _lines(tools, web_cert=None, served=(), ak_up='', fa_app=None):
    conf = {'monitoring': tools, 'web_cert': web_cert} if tools is not None else None
    ns = {'_cluster_ops': types.SimpleNamespace(load=lambda: conf),
          '_get_all_service_domains': lambda s: {'infratak': 'infratak.example.com',
                                                 **{f's{i}': n for i, n in enumerate(served)}},
          '_cluster_monitoring_secret_path': lambda t: f'/var/lib/caddy/infratak-proxy-auth-{t}',
          're': __import__('re')}
    for name in ('_caddy_forward_auth_lines',):
        exec(compile(_function(name), 'app.py', 'exec'), ns)
    for name in ('_CADDY_APP_SLUG_RE', '_CADDY_APP_HEADER', '_CADDY_APP_LOCK_MATCHER', '_CADDY_APP_LOCK_TEXT',
                 '_CADDY_FORWARD_AUTH_URI', '_CADDY_FORWARD_AUTH_PIN'):
        node = next(n for n in TREE.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == name)
        exec(compile(ast.get_source_segment(SRC, node), 'app.py', 'exec'), ns)
    exec(compile(_function('_caddy_cluster_monitoring_site_lines'), 'app.py', 'exec'), ns)
    return ns['_caddy_cluster_monitoring_site_lines']({}, ak_up, fa_app)


def test_the_generator_adds_the_sites():
    src = _function('generate_caddyfile')
    assert ("lines += _caddy_cluster_monitoring_site_lines(settings, ak_up if ak.get('installed') else '', _fa_app)"
            in src)


def test_a_site_proxied_to_the_tool():
    lines = _lines([dict(NUTHATCH, site=SITE)])
    assert lines == ["# Nuthatch, the cluster's monitoring",
                     'nuthatch.example.com {',
                     '    reverse_proxy http://127.0.0.1:7780 {',
                     '        header_up Host {host}',
                     '    }',
                     '}',
                     '']


def test_a_tool_with_its_own_certificate_is_not_checked():
    lines = _lines([dict(NUTHATCH, site=dict(SITE, upstream='https://127.0.0.1:7780'))])
    assert '    reverse_proxy https://127.0.0.1:7780 {' in lines
    assert '            tls_insecure_skip_verify' in lines


def test_only_from_allowed_from():
    lines = _lines([dict(NUTHATCH, site=dict(SITE, allowed_from=['10.0.0.0/24', '10.1.0.5/32']))])
    assert lines[2:4] == ['    @outside not remote_ip 10.0.0.0/24 10.1.0.5/32',
                          '    respond @outside 403']


def test_one_site_per_tool_that_asks():
    grafana = {'id': 'grafana', 'label': 'Grafana', 'url': 'x', 'status': 'x',
               'site': dict(SITE, name='grafana.example.com', upstream='http://10.0.0.6:3000')}
    lines = _lines([dict(NUTHATCH, site=None), grafana])
    assert [l for l in lines if l.endswith(' {') and not l.startswith(' ')] == ['grafana.example.com {']


@pytest.mark.parametrize('taken', [
    {'served': ['nuthatch.example.com']},
    {'web_cert': {'name': 'nuthatch.example.com'}},
])
def test_no_second_site_for_a_name_already_served(taken):
    assert _lines([dict(NUTHATCH, site=SITE)], **taken) == []


def test_nothing_without_the_file():
    assert _lines(None) == []


# Authentik in front ---------------------------------------------------------------------

SSO = dict(SITE, authentik={'secret_header': 'X-Nuthatch-Proxy-Auth'})
AK = 'http://127.0.0.1:9090'


def test_a_site_that_asks_for_authentik(tmp_path, root_owned):
    assert _tools(tmp_path, dict(NUTHATCH, site=SSO))[0]['site'] == SSO


@pytest.mark.parametrize('bad', [
    {'secret_header': 'X-Nuthatch-Proxy-Auth {'},                   # a line into the Caddyfile
    {'secret_header': 'Nuthatch-Proxy-Auth'},                       # not an X- header
    {'secret_header': 'X-Authentik-Username'},                      # one Authentik sets
    {'secret_header': ''},
    {},
    'X-Nuthatch-Proxy-Auth',
])
def test_an_authentik_entry_that_is_not_whole_drops_the_site(tmp_path, root_owned, bad):
    assert _tools(tmp_path, dict(NUTHATCH, site=dict(SITE, authentik=bad))) == [dict(NUTHATCH, site=None)]


def test_without_authentik_installed_the_site_is_as_before():
    assert _lines([dict(NUTHATCH, site=SSO)]) == _lines([dict(NUTHATCH, site=SITE)])


def test_with_authentik_the_check_then_the_secret_then_the_tool():
    lines = _lines([dict(NUTHATCH, site=SSO)], ak_up=AK, fa_app=lambda host: 'nuthatch')
    text = '\n'.join(lines)
    # Every client-sent copy removed before anything else.
    for h in ('X-Authentik-Username', 'X-Authentik-Groups', 'X-Nuthatch-Proxy-Auth'):
        assert text.index(f'request_header -{h}') < text.index('forward_auth')
    assert f'        reverse_proxy /outpost.goauthentik.io/* {AK}' in lines
    assert '            copy_headers X-Authentik-Username X-Authentik-Meta-App' in lines
    # The application compare (ops #1108).
    assert any('not header X-Authentik-Meta-App nuthatch' in l for l in lines)
    secret = '        request_header X-Nuthatch-Proxy-Auth {file./var/lib/caddy/infratak-proxy-auth-nuthatch}'
    assert secret in lines
    # The secret only after the check, the tool last, all in one route (written order).
    assert text.index('forward_auth') < text.index(secret.strip()) < text.index('reverse_proxy http://127.0.0.1:7780')
    assert lines[2] == '    route {' and lines[-3:] == ['    }', '}', '']


def test_with_authentik_outsiders_are_refused_before_the_check():
    # Caddy runs a route before a respond outside it: the 403 has to be the route's first line,
    # or an address outside allowed_from gets the sign-in, and then the tool.
    lines = _lines([dict(NUTHATCH, site=dict(SSO, allowed_from=['10.0.0.0/24']))],
                   ak_up=AK, fa_app=lambda host: 'nuthatch')
    assert lines[2:5] == ['    @outside not remote_ip 10.0.0.0/24', '    route {',
                          '        respond @outside 403']
    assert '    respond @outside 403' not in lines


@pytest.mark.parametrize('fa_app', [None, lambda host: '', lambda host: 'grafana' if host.startswith('grafana') else ''])
def test_no_check_until_authentik_has_the_application(fa_app):
    assert _lines([dict(NUTHATCH, site=SSO)], ak_up=AK, fa_app=fa_app) == _lines([dict(NUTHATCH, site=SITE)])


def test_a_site_that_does_not_ask_gets_no_check():
    assert not any('forward_auth' in l for l in _lines([dict(NUTHATCH, site=SITE)], ak_up=AK, fa_app=lambda h: 'nuthatch'))


# 3 -------------------------------------------------------------------------------------

@pytest.mark.skipif(subprocess.run(['which', 'caddy'], capture_output=True).returncode != 0,
                    reason='caddy is not installed')
def test_caddy_accepts_the_sites(tmp_path):
    grafana = dict(SITE, name='grafana.example.com', upstream='https://10.0.0.6:3000',
                   allowed_from=['10.0.0.0/24'])
    lines = _lines([dict(NUTHATCH, site=SSO),
                    {'id': 'grafana', 'label': 'Grafana', 'url': 'x', 'status': 'x', 'site': grafana}],
                   ak_up='127.0.0.1:9090', fa_app=lambda host: 'nuthatch')
    f = tmp_path / 'Caddyfile'
    f.write_text('{\n    local_certs\n}\n' + '\n'.join(lines) + '\n')
    r = subprocess.run(['caddy', 'validate', '--adapter', 'caddyfile', '--config', str(f)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]



@pytest.mark.skipif(subprocess.run(['which', 'caddy'], capture_output=True).returncode != 0,
                    reason='caddy is not installed')
def test_caddy_refuses_outsiders_before_the_sign_in(tmp_path):
    lines = _lines([dict(NUTHATCH, site=dict(SSO, allowed_from=['10.0.0.0/24']))],
                   ak_up='127.0.0.1:9090', fa_app=lambda host: 'nuthatch')
    f = tmp_path / 'Caddyfile'
    f.write_text('\n'.join(lines) + '\n')
    r = subprocess.run(['caddy', 'adapt', '--adapter', 'caddyfile', '--config', str(f)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
    first = json.loads(r.stdout)['apps']['http']['servers']['srv0']['routes'][0]['handle'][0]['routes'][0]
    # The site's first handler: the route, whose first step is the 403 for an outside address.
    step = first['handle'][0]['routes'][0]
    assert step['match'][0]['not'][0]['remote_ip']['ranges'] == ['10.0.0.0/24']
    assert step['handle'][0] == {'handler': 'static_response', 'status_code': 403}

# 4 -------------------------------------------------------------------------------------

def _page(site, caddy, authentik):
    env = jinja2.Environment(loader=jinja2.ChoiceLoader([
        jinja2.DictLoader({'base.html': '{% block page_css %}{% endblock %}{% block content %}{% endblock %}'}),
        jinja2.FileSystemLoader(str(REPO / 'templates'))]), autoescape=True)
    tool = dict(NUTHATCH, site=site)
    html = env.get_template('cluster_monitoring.html').render(
        version='x', tool=tool, icon='i', about='a', sso={'caddy': caddy, 'authentik': authentik})
    return html[html.index('id="sso"'):html.index('<script>')]


def test_the_page_offers_caddy_and_authentik_when_missing():
    card = _page(None, False, False)
    assert 'Single sign-on' in card
    assert 'href="/caddy"' in card and 'href="/authentik"' in card


def test_the_page_says_when_both_are_there():
    card = _page(SITE, True, True)
    assert 'href="/caddy"' not in card and 'href="/authentik"' not in card
    assert 'https://nuthatch.example.com/' in card and card.count('state ok') == 2


def test_caddy_without_a_site_for_the_tool_is_not_enough():
    card = _page(None, True, True)
    assert 'href="/caddy"' not in card and 'no site' in card
    assert card.count('state ok') == 1


def test_the_route_tells_the_page():
    src = _function('cluster_monitoring_page')
    assert "modules.get('caddy', {}).get('installed')" in src
    assert "modules.get('authentik', {}).get('installed')" in src and 'sso=sso' in src
