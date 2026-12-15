"""The TAK cluster diagram in the console: Nuthatch draws it (GET /api/v1/diagram), the console
asks with its read-only token from the server, and the page shows it in a sandboxed frame."""
import ast
import io
import os
import pathlib
import sys
import types
import urllib.error
import urllib.parse

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import cluster_ops as co  # noqa: E402

SRC = (REPO / 'app.py').read_text()
PAGE = (REPO / 'templates' / 'cluster_monitoring.html').read_text()
API = {'url': 'http://127.0.0.1:7780', 'token_file': '/etc/infratak/nuthatch-console.token'}
NUTHATCH = {'id': 'nuthatch', 'label': 'Nuthatch', 'url': 'https://nuthatch.example.com/',
            'status': 'http://127.0.0.1:6559/metrics'}
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 600"><rect width="1" height="1"/></svg>'


@pytest.fixture
def token(tmp_path, monkeypatch):
    path = tmp_path / 'nuthatch-console.token'
    path.write_text('nh_abcdefghijklmnop\n')
    path.chmod(0o640)
    real = os.lstat

    def lstat(p, *a, **kw):
        st = real(p, *a, **kw)
        if str(p) != str(path):
            return st
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, st.st_gid,
                               st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
    monkeypatch.setattr(co.os, 'lstat', lstat)
    return types.SimpleNamespace(path=path, tool=dict(NUTHATCH, api=dict(API, token_file=str(path))))


class _Reply(io.BytesIO):
    def __init__(self, body, kind):
        super().__init__(body)
        self.headers = {'Content-Type': kind}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _serve(monkeypatch, reply, seen, kind='image/svg+xml; charset=utf-8'):
    def urlopen(api, req, timeout):
        seen.append({'url': req.full_url, 'auth': req.get_header('Authorization'), 'method': req.get_method()})
        if isinstance(reply, Exception):
            raise reply
        return _Reply(reply.encode() if isinstance(reply, str) else reply, kind)
    monkeypatch.setattr(co, '_nh_open', urlopen)


def test_the_diagram_from_nuthatch(token, monkeypatch):
    seen = []
    _serve(monkeypatch, SVG, seen)
    d = co.nuthatch_diagram(token.tool)
    assert d == {'available': True, 'error': '', 'svg': SVG}
    url = urllib.parse.urlsplit(seen[0]['url'])
    assert url.path == '/api/v1/diagram' and seen[0]['method'] == 'GET'
    assert urllib.parse.parse_qs(url.query) == {'title': ['TAK cluster'], 'format': ['svg'],
                                                'base': ['https://nuthatch.example.com']}
    assert seen[0]['auth'] == 'Bearer nh_abcdefghijklmnop'


def test_no_api_entry_nothing_to_show(monkeypatch):
    _serve(monkeypatch, AssertionError('asked'), [])
    assert co.nuthatch_diagram(NUTHATCH) == {'available': False, 'error': '', 'svg': ''}


@pytest.mark.parametrize('code', [404, 403])
def test_no_diagram_on_nuthatch_nothing_to_show(token, monkeypatch, code):
    # 404: no dashboard of that title; 403: a Nuthatch before 0.4.0 (no diagrams for a read-only token).
    _serve(monkeypatch, urllib.error.HTTPError('u', code, 'no', {}, None), [])
    assert co.nuthatch_diagram(token.tool) == {'available': False, 'error': '', 'svg': ''}


def test_no_usable_token_says_so(token, monkeypatch):
    token.path.chmod(0o644)
    _serve(monkeypatch, AssertionError('asked'), [])
    d = co.nuthatch_diagram(token.tool)
    assert d['available'] and 'no usable token' in d['error'] and d['svg'] == ''


@pytest.mark.parametrize('error,said', [
    (urllib.error.HTTPError('u', 401, 'no', {}, None), "refused the console's token"),
    (urllib.error.HTTPError('u', 500, 'no', {}, None), 'answered 500'),
    (urllib.error.HTTPError('u', 301, 'no', {}, None), 'a redirect, not followed'),
    (urllib.error.URLError('refused'), 'Nuthatch did not answer: refused'),
    (TimeoutError('slow'), 'did not answer'),
])
def test_errors_are_said_not_raised(token, monkeypatch, error, said):
    _serve(monkeypatch, error, [])
    d = co.nuthatch_diagram(token.tool)
    assert d['available'] and said in d['error'] and d['svg'] == ''


@pytest.mark.parametrize('body,kind', [
    (SVG, 'text/html'),
    ('<html><script>1</script></html>', 'image/svg+xml'),
    ('<svg>' + 'x' * co.DIAGRAM_MAX + '</svg>', 'image/svg+xml'),
])
def test_what_is_not_a_diagram_is_not_shown(token, monkeypatch, body, kind):
    _serve(monkeypatch, body, [], kind)
    d = co.nuthatch_diagram(token.tool)
    assert d['available'] and d['error'] == 'not a diagram from Nuthatch' and d['svg'] == ''


def _function(name):
    return next(n for n in ast.walk(ast.parse(SRC)) if isinstance(n, ast.FunctionDef) and n.name == name)


def test_the_route_is_signed_in():
    fn = _function('cluster_monitoring_nuthatch_diagram')
    deco = [ast.get_source_segment(SRC, d) for d in fn.decorator_list]
    assert deco == ["app.route('/api/cluster-monitoring/nuthatch/diagram')", 'login_required']
    assert '_cluster_ops.nuthatch_diagram(tool)' in ast.get_source_segment(SRC, fn)


def test_the_page_shows_it_only_in_a_sandboxed_frame():
    frame = PAGE[PAGE.index('<iframe id="nh-diagram"'):]
    frame = frame[:frame.index('>') + 1]
    assert 'sandbox="allow-top-navigation-by-user-activation"' in frame
    assert 'allow-scripts' not in PAGE and 'allow-same-origin' not in PAGE
    assert 'frame.srcdoc = DIAGRAM_PAGE + d.svg' in PAGE
    assert "default-src \\'none\\'" in PAGE
    # Never put in the console's own page.
    assert 'innerHTML' not in PAGE
    assert 'token_file' not in PAGE and 'Bearer' not in PAGE
