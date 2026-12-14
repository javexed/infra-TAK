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
"""A cluster's web certificate, from its management console (cluster-ops.json "web_cert").

Proofs:
  1. the entry is used only whole: a host name, an upstream, a listed operation that installs;
     the operation's record is root's alone;
  2. the TAK Server site is one helper: on the TAK host it proxies to 127.0.0.1:8446 as before,
     on the management console to the load balancers, and only with the entry;
  3. the console sends a new certificate to the members only when they already serve one,
     it names the cluster, and it differs from theirs; once per certificate, again after a
     day; never over another run;
  4. an upload says what happened to the members.
"""

import ast
import datetime
import hashlib
import json
import os
import pathlib
import re
import ssl
import subprocess
import sys
import tempfile
import types

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import cluster_ops as co  # noqa: E402

SRC = (REPO / 'app.py').read_text()
TREE = ast.parse(SRC)
PAGE = (REPO / 'templates' / 'caddy.html').read_text()

OPS = [{'id': 'restart', 'label': 'Ordered restart'},
       {'id': 'web-cert', 'label': 'Web certificate (8446)',
        'vars': {'web_cert_action': {'type': 'enum', 'values': ['install', 'revert']}}}]
WEB = {'name': 'tak.example.com', 'upstream': '10.0.0.20:8446', 'operation': 'web-cert'}


def _function(name):
    for node in TREE.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(SRC, node)
    raise AssertionError(f'{name} not in app.py')


def _load(names, ns):
    exec(compile('\n\n'.join(_function(n) for n in names), 'app.py', 'exec'), ns)
    return ns


@pytest.fixture
def root_owned(monkeypatch):
    """Files the tests write count as root's unless listed in `others`."""
    others = set()
    real = os.lstat

    def lstat(p, *a, **kw):
        st = real(p, *a, **kw)
        uid = 1000 if str(p) in others else 0
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, uid, st.st_gid,
                               st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
    monkeypatch.setattr(co.os, 'lstat', lstat)
    return others


def _conf(tmp_path, **extra):
    path = tmp_path / 'cluster-ops.json'
    path.write_text(json.dumps(dict({'version': 1, 'cluster': 'tak', 'operations': OPS}, **extra)))
    path.chmod(0o644)
    return str(path)


# 1 -------------------------------------------------------------------------------------

def test_no_entry_no_web_certificate(tmp_path, root_owned):
    assert co.load(_conf(tmp_path))['web_cert'] is None


def test_the_entry(tmp_path, root_owned):
    assert co.load(_conf(tmp_path, web_cert=dict(WEB, name='TAK.Example.com')))['web_cert'] == WEB


@pytest.mark.parametrize('bad', [
    dict(WEB, name='tak'),                                # not a host name with a domain
    dict(WEB, name='tak.example.com\n    import x'),      # a line into the Caddyfile
    dict(WEB, name='tak.example.com {'),
    dict(WEB, name='*.example.com'),
    dict(WEB, upstream='10.0.0.20'),                      # no port
    dict(WEB, upstream='10.0.0.20:8446 {'),
    dict(WEB, operation='restart'),                       # takes no web_cert_action
    dict(WEB, operation='nope'),                          # not listed
    'tak.example.com',
])
def test_an_entry_that_is_not_whole_is_ignored(tmp_path, root_owned, bad):
    conf = co.load(_conf(tmp_path, web_cert=bad))
    assert conf['web_cert'] is None
    assert [o['id'] for o in conf['operations']] == ['restart', 'web-cert']


def test_the_operations_record(tmp_path, root_owned):
    path = tmp_path / 'web-cert.json'
    path.write_text(json.dumps({'action': 'install', 'sha256': 'ab' * 32, 'at': '2026-12-08T13:50Z'}))
    assert co.web_cert_installed(str(path)) == {'action': 'install', 'sha256': 'ab' * 32,
                                                'at': '2026-12-08T13:50Z'}
    path.write_text(json.dumps({'action': 'revert', 'at': 'x'}))
    assert co.web_cert_installed(str(path))['action'] == 'revert'


@pytest.mark.parametrize('rec', [{'action': 'install', 'sha256': 'AB' * 32}, {'action': 'install'},
                                 {'action': 'other', 'sha256': 'ab' * 32}, ['install'], 'x'])
def test_a_record_that_is_not_whole_is_none(tmp_path, root_owned, rec):
    path = tmp_path / 'web-cert.json'
    path.write_text(json.dumps(rec))
    assert co.web_cert_installed(str(path)) is None


def test_a_record_someone_else_could_write_is_none(tmp_path, root_owned):
    path = tmp_path / 'web-cert.json'
    path.write_text(json.dumps({'action': 'install', 'sha256': 'ab' * 32}))
    root_owned.add(str(path))
    assert co.web_cert_installed(str(path)) is None
    root_owned.clear()
    path.chmod(0o666)
    assert co.web_cert_installed(str(path)) is None


# 2 -------------------------------------------------------------------------------------

def _site_ns(conf=None, served=()):
    return _load(['_caddy_tak_site_lines', '_caddy_cluster_tak_site_lines'], {
        '_caddy_https_port': lambda s: 443, 'CADDY_HTTPS_PORT_DEFAULT': 443,
        '_caddy_stream_close_delay_lines': lambda indent: [f'{indent}stream_close_delay 5m'],
        '_pub_hostport': lambda h, s: h,
        '_cluster_ops': types.SimpleNamespace(load=lambda: conf),
        '_get_all_service_domains': lambda s: {'infratak': 'infratak.example.com',
                                               **{f's{i}': n for i, n in enumerate(served)}},
    })


def test_the_tak_host_site_is_as_before():
    lines = _site_ns()['_caddy_tak_site_lines']('takserver.example.com', '127.0.0.1:8446', {})
    text = '\n'.join(lines)
    assert lines[0] == 'takserver.example.com {'
    assert '    reverse_proxy 127.0.0.1:8446 {' in lines
    assert '        header_up Host {host}' in lines
    assert '        header_down Location 127.0.0.1:8446 takserver.example.com' in lines
    assert 'tls_insecure_skip_verify' in text and lines[-2:] == ['}', '']


def test_the_generator_uses_the_helper_on_the_tak_host_and_the_cluster_site_otherwise():
    src = _function('generate_caddyfile')
    assert "lines += _caddy_tak_site_lines(tak_host, '127.0.0.1:8446', settings)" in src
    assert re.search(r"    else:\n        lines \+= _caddy_cluster_tak_site_lines\(settings\)", src)
    assert 'reverse_proxy 127.0.0.1:8446' not in src


def test_the_management_console_serves_the_clusters_name():
    lines = _site_ns({'web_cert': WEB})['_caddy_cluster_tak_site_lines']({})
    assert lines[0].startswith('# ') and lines[1] == 'tak.example.com {'
    assert '    reverse_proxy 10.0.0.20:8446 {' in lines
    assert '        header_down Location 10.0.0.20:8446 tak.example.com' in lines


@pytest.mark.parametrize('conf', [None, {'web_cert': None}])
def test_no_cluster_site_without_the_entry(conf):
    assert _site_ns(conf)['_caddy_cluster_tak_site_lines']({}) == []


def test_no_second_site_for_a_name_this_console_serves():
    assert _site_ns({'web_cert': WEB}, served=['tak.example.com'])['_caddy_cluster_tak_site_lines']({}) == []


@pytest.mark.skipif(subprocess.run(['which', 'caddy'], capture_output=True).returncode != 0,
                    reason='caddy is not installed')
def test_caddy_accepts_the_cluster_site(tmp_path):
    lines = _site_ns({'web_cert': WEB})['_caddy_cluster_tak_site_lines']({})
    f = tmp_path / 'Caddyfile'
    f.write_text('{\n    local_certs\n}\n' + '\n'.join(lines) + '\n')
    r = subprocess.run(['caddy', 'validate', '--adapter', 'caddyfile', '--config', str(f)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]


# 3 -------------------------------------------------------------------------------------

def _pem(name):
    """A self-signed certificate for name."""
    d = tempfile.mkdtemp()
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '30',
                    '-keyout', f'{d}/k', '-out', f'{d}/c', '-subj', f'/CN={name}',
                    '-addext', f'subjectAltName=DNS:{name}'], check=True, capture_output=True)
    return pathlib.Path(f'{d}/c').read_text()


def _sha(pem):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


class Console:
    """_web_cert_follow with the console around it faked."""

    def __init__(self, pem, mode='fqdn', record='same', running='', web=WEB):
        self.pem, self.starts, self.logs = pem, [], []
        self.running = running
        conf = {'operations': OPS, 'web_cert': web}
        if record == 'same':
            rec = {'action': 'install', 'sha256': _sha(pem), 'at': 't'}
        elif record == 'other':
            rec = {'action': 'install', 'sha256': 'ab' * 32, 'at': 't'}
        else:
            rec = record
        self.ns = _load(['_pem_leaf_sha256', '_web_cert_source', '_web_cert_names', '_web_cert_follow'], {
            're': re, 'ssl': ssl, 'hashlib': hashlib, 'tempfile': tempfile, 'time': __import__('time'),
            'WEB_CERT_RETRY_S': 24 * 3600, '_web_cert_started': {},
            '_cluster_ops': types.SimpleNamespace(load=lambda: conf, web_cert_installed=lambda: rec,
                                                  operation=co.operation, check_vars=co.check_vars),
            'load_settings': lambda: {'ssl_mode': mode},
            '_custom_cert_paths': lambda: ('/custom.crt', '/custom.key'),
            '_caddy_acme_cert_base': lambda h: '/var/lib/caddy/acme',
            '_read_priv': self.read, '_read_own_or_priv': self.read,
            '_extract_cert_names': _extract_cert_names, '_cert_name_matches': _cert_name_matches,
            '_cluster_op_start': self.start,
        })

    def read(self, path):
        self.read_path = path
        return self.pem

    def start(self, op, values):
        if self.running:
            return '', self.running, ''
        self.starts.append((op['id'], values))
        return '0123456789abcdef', '', ''

    def follow(self):
        return self.ns['_web_cert_follow'](log=self.logs.append)


_names_ns = _load(['_extract_cert_names', '_cert_name_matches'], {'subprocess': subprocess, 're': re})
_extract_cert_names, _cert_name_matches = _names_ns['_extract_cert_names'], _names_ns['_cert_name_matches']

PEM = _pem('tak.example.com')


def test_a_renewal_goes_to_the_members():
    c = Console(PEM, record='other')
    msg = c.follow()
    assert c.starts == [('web-cert', {'web_cert_action': 'install'})]
    assert 'run 0123456789abcdef' in msg and 'one at a time' in msg
    assert c.read_path == '/var/lib/caddy/acme/tak.example.com/tak.example.com.crt'


def test_an_upload_is_read_from_the_custom_files():
    c = Console(PEM, mode='custom', record='other')
    c.follow()
    assert c.read_path == '/custom.crt' and len(c.starts) == 1


def test_once_per_certificate():
    c = Console(PEM, record='other')
    c.follow()
    assert 'Already sent' in c.follow()
    assert len(c.starts) == 1


def test_what_the_members_serve_already_is_not_sent():
    c = Console(PEM, record='same')
    assert 'already serves' in c.follow() and c.starts == []


@pytest.mark.parametrize('record', [None, {'action': 'revert', 'sha256': '', 'at': 't'}])
def test_never_the_first_install(record):
    c = Console(PEM, record=record)
    msg = c.follow()
    assert c.starts == [] and 'whole cluster restarts once' in msg


@pytest.mark.parametrize('mode', ['internal', 'self-signed'])
def test_not_this_servers_own_ca_or_self_signed(mode):
    c = Console(PEM, mode=mode, record='other')
    assert "8446 keeps TAK Server's own" in c.follow() and c.starts == []


def test_not_a_certificate_for_another_name():
    c = Console(_pem('other.example.com'), mode='custom', record='other')
    assert 'does not name tak.example.com' in c.follow() and c.starts == []


def test_not_before_caddy_has_one():
    c = Console('', record='other')
    assert 'no certificate for tak.example.com yet' in c.follow() and c.starts == []


def test_not_over_another_run_and_tried_again_after_it():
    c = Console(PEM, record='other', running='fedcba9876543210')
    assert 'Another cluster operation is running' in c.follow()
    c.running = ''
    c.follow()
    assert len(c.starts) == 1


def test_nothing_without_the_entry():
    assert Console(PEM, web=None).follow() == ''


def test_checked_hourly_in_the_background():
    loop = _function('_web_cert_follow_loop')
    assert '_web_cert_follow()' in loop and 'time.sleep(WEB_CERT_FOLLOW_INTERVAL_S)' in loop
    assert "threading.Thread(target=_web_cert_follow_loop, daemon=True, name='web-cert-follow').start()" in SRC


# 4 -------------------------------------------------------------------------------------

def test_an_upload_says_what_happened_to_the_members():
    src = _function('caddy_custom_cert')
    assert src.index('_caddy_reload_checked(') < src.index('cluster_msg = _web_cert_follow()')
    assert "msg += ' ' + cluster_msg" in src


def test_the_caddy_page_says_what_the_members_serve():
    assert 'cluster_web_cert=_cluster_web_cert_summary()' in _function('caddy_page')
    assert '{% if cluster_web_cert %}' in PAGE
    assert "cluster_web_cert.installed.action == 'install'" in PAGE
    assert 'the whole cluster restarts once' in PAGE


def test_the_note_is_shown_in_every_certificate_mode():
    """Not inside the Let's Encrypt CA panel, which custom and the local CA hide."""
    lines = PAGE.splitlines()
    start = next(i for i, ln in enumerate(lines) if 'id="acme-ca-panel"' in ln)
    note = next(i for i, ln in enumerate(lines) if '{% if cluster_web_cert %}' in ln)
    depth = sum(len(re.findall(r'<div\b', lines[i])) - len(re.findall(r'</div>', lines[i]))
                for i in range(start, note))
    assert start < note and depth == 0
