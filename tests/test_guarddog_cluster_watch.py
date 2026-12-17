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
"""Guard Dog on a native TAK Server cluster member (tak-cluster-watch.sh and the cluster
branches of _gd-tak-lib.sh, tak-process-watch.sh, tak-8089-watch.sh, tak-health-endpoint.py).

A cluster member runs takserver-messaging / -api / -config ... and never takserver.service,
so before this every TAK check stood down on a working cluster and /health answered 503.

The REAL scripts run here with their absolute paths pointed into a sandbox and systemctl,
pgrep, pkill, ss, curl, timeout (the TCP probe), logger and sleep stubbed; every call is
recorded.
"""

import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time

import pytest

# The system's tools, and the python3 running these tests: the scripts call python3, which a
# server has in /usr/bin and a Python container elsewhere.
BIN = '/usr/bin:/bin:' + os.path.dirname(sys.executable)

REPO = pathlib.Path(__file__).resolve().parent.parent
GD = REPO / 'scripts' / 'guarddog'
LIB = (GD / '_gd-tak-lib.sh').read_text()
WATCH = (GD / 'tak-cluster-watch.sh').read_text()
PROCESS = (GD / 'tak-process-watch.sh').read_text()
PORT8089 = (GD / 'tak-8089-watch.sh').read_text()

NATS3 = 'nats://10.99.0.1:4222,nats://10.99.0.2:4222,nats://10.99.0.3:4222'
NATS5 = NATS3 + ',nats://10.99.0.4:4222,nats://10.99.0.5:4222'
CLUSTER_CC = '<Configuration><cluster enabled="true" kubernetes="false" natsURL="%s"/></Configuration>'
USERS = ('<UserAuthenticationFile>'
         '<User identifier="admin" password="x"><groupList>__ANON__</groupList></User>'
         '<User identifier="user1" password="x"><groupList>BLUE</groupList></User>'
         '<!-- <User identifier="commented" password="x"/> -->'
         '<User identifier="user4" password="x"><groupList>RED</groupList></User>'
         '</UserAuthenticationFile>')

SYSTEMCTL = r'''#!/bin/bash
echo "systemctl $*" >> "$CALLS"
case "$1" in
  is-active) [ "$2" = --quiet ] && u=$3 || u=$2
             case " ${ACTIVE:-takserver-messaging} " in *" $u "*) exit 0 ;; esac; exit 3 ;;
  is-failed) exit 1 ;;
  is-system-running) echo "${SYSTEM_STATE:-running}" ;;
  show) echo "${MONO:-100000000}" ;;
  cat) exit 0 ;;
  start) [ "$2" = takserver-config ] && echo "Started TAK Server config Microservice" >> "$CONFIG_LOG" ;;
esac
exit 0
'''

PGREP = r'''#!/bin/bash
echo "pgrep $*" >> "$CALLS"
pat="${@: -1}"
for p in ${PROCS-spring.profiles.active=messaging spring.profiles.active=api}; do
  if [ "$p" = "$pat" ]; then
    case " $* " in *" -o "*) echo 4242 ;; esac
    exit 0
  fi
done
exit 1
'''

# gd_tcp_up runs `timeout 4 bash -c "exec 3<>/dev/tcp/HOST/PORT"`: answer from $REACH.
TIMEOUT = r'''#!/bin/bash
hp=$(printf '%s' "$*" | grep -oE '/dev/tcp/[^ "]+' | cut -d/ -f4-)
echo "probe $hp" >> "$CALLS"
case " ${REACH-10.99.0.1/4222 10.99.0.2/4222 10.99.0.3/4222} " in *" $hp "*) exit 0 ;; esac
[ -n "$SLOW" ] && sleep "$SLOW"        # a member cut off: the probe waits out its timeout
exit 1
'''

# curl http://HOST:8080/cluster -> {"userfile": <digest>[, "grid_servers": <n>]} from $PEERS
# ("host=digest host=digest[:n]").
CURL = r'''#!/bin/bash
echo "curl $*" >> "$CALLS"
url="${@: -1}"; h=${url#http://}; h=${h%%:*}
for kv in $PEERS; do
  [ "${kv%%=*}" = "$h" ] || continue
  v=${kv#*=}
  case "$v" in *:*) printf '{"userfile": "%s", "grid_servers": %s}' "${v%%:*}" "${v#*:}" ;;
               *)   printf '{"userfile": "%s"}' "$v" ;; esac
  exit 0
done
[ -n "$SLOW" ] && sleep "$SLOW"
exit 7
'''

# `ip -o addr show`: this host is $SELF (10.99.0.3 unless told otherwise).
IP = r'''#!/bin/bash
echo "2: br-tak    inet ${SELF-10.99.0.3}/24 brd 10.99.0.255 scope global br-tak"
'''

LINKED = '0 0 10.99.0.3:41234 10.99.0.2:4222 users:(("java",pid=4242,fd=200))'
UNLINKED = '0 0 192.168.1.23:8089 192.168.1.69:5555 users:(("java",pid=4242,fd=201))'


@pytest.fixture
def box(tmp_path):
    calls = tmp_path / 'calls.log'
    state, logs, gd, stubs = (tmp_path / d for d in ('state', 'log', 'gd', 'bin'))
    tak = tmp_path / 'tak'
    etc = tmp_path / 'etc'
    for d in (state, logs, gd, stubs, tak / 'work', tak / 'logs', etc):
        d.mkdir(parents=True)

    def sandbox(text):
        return (text.replace('/var/lib/takguard', str(state))
                    .replace('/var/log/takguard', str(logs))
                    .replace('/opt/tak-guarddog/', str(gd) + '/')
                    .replace('/opt/tak/', str(tak) + '/')
                    .replace('/etc/takguard', str(etc))
                    .replace('/etc/systemd/system', str(tmp_path / 'systemd'))
                    .replace('/proc/uptime', str(tmp_path / 'uptime')))

    (gd / '_gd-tak-lib.sh').write_text(sandbox(LIB))
    scripts = {}
    for name, text in (('cluster', WATCH), ('process', PROCESS), ('8089', PORT8089)):
        p = tmp_path / ('%s.sh' % name)
        p.write_text(sandbox(text))
        scripts[name] = p

    def every(seconds):
        # The tests below count checks of a minute each, as the monitor ran before; the ones
        # about the shipped interval call box.every(20).
        scripts['cluster'].write_text(sandbox(WATCH.replace('\nCHECK_EVERY=20\n', '\nCHECK_EVERY=%d\n' % seconds)))
    every(60)
    (gd / 'send-alert-email.sh').write_text(
        '#!/bin/sh\necho "alert $1" >> "$CALLS"\ncat >> %s\n' % (tmp_path / 'alerts.txt'))
    (stubs / 'journalctl').write_text(
        '#!/bin/bash\necho "journalctl $*" >> "$CALLS"\n'
        '[ -n "$TOPO" ] && echo "[22:02:15] Topology snapshot [ver=53, locNode=7a72ffa8, servers=$TOPO, clients=4, state=ACTIVE]"\n'
        'exit 0\n')
    for name, body in (('systemctl', SYSTEMCTL), ('pgrep', PGREP), ('timeout', TIMEOUT), ('curl', CURL), ('ip', IP),
                       ('ss', '#!/bin/bash\necho "ss $*" >> "$CALLS"\nprintf "%s\\n" "${SS-$LINKED}"\n')):
        (stubs / name).write_text(body)
    for name in ('pkill', 'logger'):
        (stubs / name).write_text('#!/bin/sh\necho "%s $*" >> "$CALLS"\nexit 0\n' % name)
    for f in stubs.iterdir():
        f.chmod(0o755)
    (gd / 'send-alert-email.sh').chmod(0o755)
    # sleep is stubbed for the script, but not for the stubs' own delays (SLOW).
    (stubs / 'sleep').write_text('#!/bin/sh\necho "sleep $*" >> "$CALLS"\n[ -n "$SLOW" ] && exec /bin/sleep "$@"\nexit 0\n')
    (stubs / 'sleep').chmod(0o755)

    def setup(nats=NATS3, cluster=True, users=USERS, users_age=600, cluster_json=None):
        (tak / 'CoreConfig.xml').write_text(CLUSTER_CC % nats if cluster else '<Configuration/>')
        uf = tak / 'UserAuthenticationFile.xml'
        uf.write_text(users)
        old = time.time() - users_age
        os.utime(uf, (old, old))
        cj = etc / 'cluster.json'
        if cluster_json is None:
            cj.unlink(missing_ok=True)
        else:
            cj.write_text(json.dumps(cluster_json))

    def run(script='cluster', uptime=5000, **env_extra):
        (tmp_path / 'uptime').write_text('%d.42 9999.00\n' % uptime)
        if calls.exists():
            calls.unlink()
        env = {'PATH': '%s:%s:/usr/sbin:/sbin' % (stubs, BIN), 'CALLS': str(calls),
               'CONFIG_LOG': str(tak / 'logs' / 'takserver-config.log'), 'LINKED': LINKED}
        env.update(env_extra)
        r = subprocess.run(['bash', str(scripts[script])], capture_output=True, text=True, env=env, timeout=60)
        assert r.returncode == 0, r.stderr
        return calls.read_text() if calls.exists() else ''

    run.setup = setup
    run.every = every
    run.state = state
    run.restarts = logs / 'restarts.log'
    run.alerts = tmp_path / 'alerts.txt'
    run.tak = tak

    def cstate():
        return json.loads((state / 'cluster-state.json').read_text())
    run.cstate = cstate
    setup()
    return run


def _lines(calls):
    return calls.splitlines()


def _restarted(calls):
    return [l for l in _lines(calls) if l.startswith(('systemctl stop', 'systemctl start'))]


# ── not a cluster ────────────────────────────────────────────────────────────

def test_single_server_box_is_left_alone(box):
    box.setup(cluster=False)
    (box.state / 'cluster-state.json').write_text('{"at": 1}')
    calls = box(ACTIVE='takserver')
    assert not (box.state / 'cluster-state.json').exists()
    assert 'curl' not in calls and 'probe' not in calls and not _restarted(calls)


def test_kubernetes_cluster_is_left_alone(box):
    box.setup()
    (box.tak / 'CoreConfig.xml').write_text('<cluster enabled="true" kubernetes="true" natsURL="%s"/>' % NATS3)
    calls = box()
    assert not (box.state / 'cluster-state.json').exists() and 'probe' not in calls


# ── healthy member ───────────────────────────────────────────────────────────

def test_healthy_member_writes_a_healthy_state_and_does_nothing(box):
    calls = box()
    s = box.cstate()
    assert (s['members'], s['reachable'], s['quorum_enforced']) == (3, 3, True)
    assert s['quorum_ok'] and s['nats_link'] == 'up' and s['nats_link_ok'] and s['users_ok']
    assert s['role'] == 'secondary' and s['components'] == ['messaging', 'api']
    assert not _restarted(calls) and not box.alerts.exists()


def test_cluster_json_sets_role_and_components(box):
    box.setup(cluster_json={'role': 'primary', 'components': ['retention', 'api', 'messaging', 'config', 'bogus']})
    box()
    s = box.cstate()
    assert s['role'] == 'primary' and s['components'] == ['config', 'messaging', 'api', 'retention']


def test_cluster_json_lists_the_members_when_natsurl_is_host_local(box):
    box.setup(nats='nats://tak-nats:4222',
              cluster_json={'role': 'secondary', 'components': ['messaging', 'api'],
                            'nats': ['10.99.0.1:4222', '10.99.0.2', '10.99.0.3:4222', 'bad host;x']})
    calls = box()
    s = box.cstate()
    assert (s['members'], s['reachable'], s['quorum_enforced']) == (3, 3, True)
    assert 'probe 10.99.0.2/4222' in _lines(calls) and 'probe tak-nats/4222' not in _lines(calls)


def test_default_port_when_the_url_names_none(box):
    box.setup(nats='nats://10.99.0.1,nats://10.99.0.2,nats://10.99.0.3')
    calls = box()
    assert 'probe 10.99.0.1/4222' in _lines(calls) and box.cstate()['reachable'] == 3


# ── 1. quorum ────────────────────────────────────────────────────────────────

def test_minority_reports_unhealthy_after_two_checks_and_recovers(box):
    box(REACH='10.99.0.3/4222')
    assert box.cstate()['quorum_ok'] is True                 # one check is not a split
    calls = box(REACH='10.99.0.3/4222')
    s = box.cstate()
    assert s['quorum_ok'] is False and s['reachable'] == 1
    assert 'cut off from the cluster' in calls and not _restarted(calls)
    calls = box(REACH='10.99.0.3/4222')
    assert 'alert' not in calls                              # one alert per split
    calls = box()
    assert box.cstate()['quorum_ok'] is True and 'rejoined the cluster' in calls


def test_reaching_no_member_is_a_nats_outage_not_a_split(box):
    for _ in range(3):
        box(REACH='')
    assert box.cstate()['quorum_ok'] is True


def test_majority_side_stays_healthy(box):
    box(REACH='10.99.0.1/4222 10.99.0.2/4222')
    box(REACH='10.99.0.1/4222 10.99.0.2/4222')
    assert box.cstate()['quorum_ok'] is True


def test_two_members_never_enforce_a_quorum(box):
    box.setup(nats='nats://10.99.0.1:4222,nats://10.99.0.2:4222')
    for _ in range(3):
        box(REACH='10.99.0.1/4222')
    s = box.cstate()
    assert s['quorum_enforced'] is False and s['quorum_ok'] is True


def test_no_restart_while_in_the_minority(box):
    for _ in range(4):
        calls = box(REACH='10.99.0.3/4222', SS=UNLINKED)
    assert not _restarted(calls)


# ── 2. messaging's NATS link ─────────────────────────────────────────────────

def test_lost_nats_link_restarts_messaging_only_after_three_checks(box):
    for _ in range(2):
        calls = box(SS=UNLINKED)
        assert not _restarted(calls)
    assert box.cstate()['nats_link_ok'] is False             # /health drains it from the 2nd check
    calls = box(SS=UNLINKED)
    assert _restarted(calls) == ['systemctl stop takserver-messaging', 'systemctl start takserver-messaging']
    assert 'pkill -9 -u tak -f spring.profiles.active=messaging' in _lines(calls)
    assert 'pkill -9 -u tak' not in _lines(calls)            # never the whole tak user
    assert 'no connection to NATS' in box.restarts.read_text()
    assert (box.state / 'tak_restart_count_24h').read_text().strip() == '1'
    assert not (box.state / 'restart.lock').exists()
    assert not (box.state / 'cluster_nats_link_bad').exists()
    assert box.cstate()['restarting'] is True                # /health 503 until the next check
    box()
    assert box.cstate()['restarting'] is False


def test_link_back_resets_the_count(box):
    box(SS=UNLINKED)
    box(SS=UNLINKED)
    box()
    calls = box(SS=UNLINKED)
    assert not _restarted(calls)


def test_link_to_a_nats_server_this_host_cannot_reach_is_down(box):
    # N10: messaging's socket to another host's NATS stays ESTABLISHED after a silent cut.
    reach = '10.99.0.1/4222 10.99.0.3/4222'                  # majority, but not messaging's server
    box(REACH=reach)
    calls = box(REACH=reach)
    s = box.cstate()
    assert s['quorum_ok'] is True and s['nats_link'] == 'down' and s['nats_link_ok'] is False
    assert not _restarted(calls)
    calls = box(REACH=reach)
    assert _restarted(calls) == ['systemctl stop takserver-messaging', 'systemctl start takserver-messaging']


def test_no_nats_reachable_alerts_once_and_never_restarts(box):
    for _ in range(4):
        calls = box(REACH='', SS=UNLINKED)
        assert not _restarted(calls)
    assert box.alerts.read_text().count('accepts a connection from this host') == 1


def test_secondary_waits_for_the_primary_before_starting_messaging(box):
    box.setup(cluster_json={'role': 'secondary', 'components': ['messaging', 'api'], 'primary': '10.0.0.20'})
    for _ in range(3):
        calls = box(SS=UNLINKED, REACH='10.99.0.1/4222 10.99.0.2/4222 10.99.0.3/4222 10.0.0.20/8443')
    lines = _lines(calls)
    assert lines.index('probe 10.0.0.20/8443') < lines.index('systemctl start takserver-messaging')


def test_startup_grace_holds_every_restart(box):
    for _ in range(4):
        calls = box(SS=UNLINKED, MONO='4800000000')          # TAK started 200 s ago
    assert not _restarted(calls)


@pytest.mark.parametrize('blocker', ['lock', 'cooldown', 'cap'])
def test_shared_guards_hold_the_restart(box, blocker):
    now = int(time.time())
    if blocker == 'lock':
        (box.state / 'restart.lock').write_text('')
    elif blocker == 'cooldown':
        (box.state / 'last_restart_time').write_text('%d\n' % (now - 60))
    else:
        (box.state / 'tak_restart_window').write_text('%d\n' % now)
        (box.state / 'tak_restart_count_24h').write_text('3\n')
    for _ in range(3):
        calls = box(SS=UNLINKED)
    assert not _restarted(calls)
    if blocker == 'cap':
        box(SS=UNLINKED)
        assert box.restarts.read_text().count('daily restart cap (3) reached') == 1
        assert 'daily restart cap (3) is reached' in box.alerts.read_text()


# ── 3. the Ignite grid left behind by a split ───────────────────────────────

IGN = {'role': 'secondary', 'components': ['messaging', 'api'], 'ignite_unit': 'tak-ignite'}
IGN_ACTIVE = 'takserver-messaging tak-ignite'


# The other two members, in the grid of two this host was left out of.
SPLIT_PEERS = '10.99.0.1=aaaaaaaaaaaaaaaa:2 10.99.0.2=aaaaaaaaaaaaaaaa:2'


def test_grid_of_one_after_a_split_stops_tak_rejoins_ignite_then_starts_tak(box):
    box.setup(cluster_json=IGN)
    calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, PEERS=SPLIT_PEERS)
    assert not _restarted(calls)
    calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, PEERS=SPLIT_PEERS)
    lines = _lines(calls)
    # TAK's processes of the left-behind grid must not be running when the server rejoins.
    assert (lines.index('systemctl stop takserver-messaging') < lines.index('systemctl restart tak-ignite')
            < lines.index('systemctl start takserver-messaging'))
    assert _restarted(calls) == ['systemctl stop takserver-api', 'systemctl stop takserver-messaging',
                                 'systemctl start takserver-messaging', 'systemctl start takserver-api']
    assert 'grid of 1 of 3 members' in box.restarts.read_text()
    assert not (box.state / 'cluster_grid_bad').exists()


def test_a_host_left_behind_leaves_the_load_balancer_at_the_first_check(box):
    # Right after a split heals: quorum is fine again, but this host's clients reach no one.
    box.setup(cluster_json=IGN)
    calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, PEERS=SPLIT_PEERS)
    assert box.cstate()['grid_ok'] is False and box.cstate()['quorum_ok'] is True
    assert not _restarted(calls) and 'restart tak-ignite' not in calls


def test_grid_failure_fails_health_while_the_restart_is_held(box):
    box.setup(cluster_json=IGN)
    (box.state / 'restart.lock').write_text('')
    for _ in range(3):
        calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, PEERS=SPLIT_PEERS)
        assert box.cstate()['grid_ok'] is False and not _restarted(calls)


# Adding members: this host's grid is one server because the others are still joining.
# Nothing reports a bigger grid, so there is nothing to rejoin - restarting would only
# take this host (seen: the primary, the only config node) down.
@pytest.mark.parametrize('peers', ['', '10.99.0.1=aaaaaaaaaaaaaaaa 10.99.0.2=aaaaaaaaaaaaaaaa',
                                   '10.99.0.1=aaaaaaaaaaaaaaaa:1 10.99.0.2=aaaaaaaaaaaaaaaa:1',
                                   '10.99.0.1=aaaaaaaaaaaaaaaa:null 10.99.0.2=aaaaaaaaaaaaaaaa:null'])
def test_grid_of_one_with_no_bigger_grid_elsewhere_is_left_alone(box, peers):
    box.setup(cluster_json=IGN)
    for _ in range(3):                        # every run: the old rule acted on the second
        calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, PEERS=peers)
        s = box.cstate()
        assert s['grid_ok'] is True and s['grid_servers'] == 1 and not _restarted(calls)
        assert 'restart tak-ignite' not in calls


def test_the_primary_alone_while_members_join_is_left_alone(box):
    box.setup(cluster_json={'role': 'primary', 'components': ['config', 'messaging', 'api', 'retention'],
                            'ignite_unit': 'tak-ignite'})
    for _ in range(3):
        calls = box(TOPO='1', ACTIVE='takserver-config ' + IGN_ACTIVE, PEERS='')
        assert box.cstate()['grid_ok'] is True and not _restarted(calls)
        assert 'restart tak-ignite' not in calls


@pytest.mark.parametrize('topo', ['2', '3'])
def test_majority_grid_is_fine(box, topo):
    box.setup(cluster_json=IGN)
    for _ in range(3):
        calls = box(TOPO=topo, ACTIVE=IGN_ACTIVE)
    s = box.cstate()
    assert s['grid_ok'] is True and s['grid_servers'] == int(topo) and not _restarted(calls)


def test_grid_is_not_judged_while_this_host_is_in_the_minority(box):
    box.setup(cluster_json=IGN)
    for _ in range(3):
        calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, REACH='10.99.0.3/4222')
    assert box.cstate()['grid_ok'] is True and not _restarted(calls)


def test_no_ignite_unit_named_means_no_grid_check(box):
    for _ in range(3):
        calls = box(TOPO='1')
    assert box.cstate()['grid_servers'] is None and 'journalctl' not in calls


def test_a_stopped_ignite_unit_is_not_judged(box):
    box.setup(cluster_json=IGN)
    for _ in range(3):
        calls = box(TOPO='1')                                  # tak-ignite not active
    assert box.cstate()['grid_ok'] is True and not _restarted(calls)


def test_ignite_unit_name_is_validated(box):
    box.setup(cluster_json=dict(IGN, ignite_unit='x; rm -rf /'))
    box(TOPO='1', ACTIVE=IGN_ACTIVE)
    assert box.cstate()['grid_servers'] is None


# ── 4. same users as the other members ──────────────────────────────────────

SUB_FAIL = ('2026-12-06-20:17:33.576 [epollEventLoopGroup-4-5] WARN c.b.marti.service.SubmissionService - '
            'Remote exception adding subscription: Netty Dummy TCP Channel server on local port 8089 '
            'client: /192.168.1.24:41974\n')


def _messaging_log(box, text, mode='a'):
    with open(box.tak / 'logs' / 'takserver-messaging.log', mode) as f:
        f.write(text)


def test_new_subscription_failures_fail_health_for_one_check(box):
    _messaging_log(box, SUB_FAIL * 3, 'w')           # before the first check: not counted
    box()
    assert box.cstate()['subscriptions_ok'] is True and box.cstate()['subscription_failures'] == 0
    _messaging_log(box, 'INFO something else\n' + SUB_FAIL * 2)
    calls = box()
    s = box.cstate()
    assert s['subscriptions_ok'] is False and s['subscription_failures'] == 2 and not _restarted(calls)
    assert '2 new client(s) could not subscribe' in box.restarts.read_text()
    box()                                             # nothing new: healthy again
    assert box.cstate()['subscriptions_ok'] is True and box.cstate()['subscription_failures'] == 0


def test_a_rotated_messaging_log_is_read_from_the_start(box):
    _messaging_log(box, 'INFO a long line before rotation\n' * 50, 'w')
    box()
    (box.tak / 'logs' / 'takserver-messaging.log').unlink()
    _messaging_log(box, SUB_FAIL, 'w')               # new file, shorter than the old one
    box()
    assert box.cstate()['subscription_failures'] == 1


def test_no_messaging_log_is_not_a_failure(box):
    box()
    box()
    assert box.cstate()['subscriptions_ok'] is True


def _digest(box):
    box()
    return box.cstate()['userfile']


def test_matching_users_agree_with_every_peer(box):
    d = _digest(box)
    calls = box(PEERS='10.99.0.1=%s 10.99.0.2=%s' % (d, d))
    s = box.cstate()
    assert (s['users_ok'], s['userfile_peers'], s['userfile_agree']) == (True, 2, 2)
    assert 'http://10.99.0.3:8080/cluster' not in calls          # never asks itself


def test_users_differing_from_every_peer_alert_once_and_never_restart(box):
    _digest(box)
    for _ in range(2):
        calls = box(PEERS='10.99.0.1=aaaaaaaaaaaaaaaa 10.99.0.2=aaaaaaaaaaaaaaaa')
        assert box.cstate()['users_ok'] is True                  # 3 checks in a row first
    for _ in range(3):
        calls = box(PEERS='10.99.0.1=aaaaaaaaaaaaaaaa 10.99.0.2=aaaaaaaaaaaaaaaa')
        assert not _restarted(calls)
    assert box.cstate()['users_ok'] is False
    assert box.alerts.read_text().count('does not match the copy on any of the 2 other') == 1


def test_one_agreeing_peer_is_enough(box):
    d = _digest(box)
    for _ in range(4):
        box(PEERS='10.99.0.1=%s 10.99.0.2=aaaaaaaaaaaaaaaa' % d)
    assert box.cstate()['users_ok'] is True


def test_no_peer_answering_is_not_a_difference(box):
    for _ in range(4):
        box(PEERS='')
    s = box.cstate()
    assert s['users_ok'] is True and s['userfile_peers'] == 0


def test_digest_ignores_layout_and_order_but_not_groups(box):
    d1 = _digest(box)
    box.setup(users=USERS.replace('<User identifier="user1"', '\n  <User   identifier="user1"')
                         .replace('</UserAuthenticationFile>', '\n</UserAuthenticationFile>\n'))
    assert _digest(box) == d1
    reordered = ('<UserAuthenticationFile>'
                 '<User identifier="user4" password="x"><groupList>RED</groupList></User>'
                 '<User identifier="admin" password="x"><groupList>__ANON__</groupList></User>'
                 '<User identifier="user1" password="x"><groupList>BLUE</groupList></User>'
                 '</UserAuthenticationFile>')
    box.setup(users=reordered)
    assert _digest(box) == d1
    box.setup(users=reordered.replace('RED', 'BLUE'))
    assert _digest(box) != d1


# ── library: a full restart of a primary ─────────────────────────────────────

def test_full_restart_of_a_primary_starts_config_first(box, tmp_path):
    box.setup(cluster_json={'role': 'primary', 'components': ['config', 'messaging', 'api', 'retention']})
    (box.tak / 'logs' / 'takserver-config.log').write_text('old line\nStarted TAK Server config Microservice\n')
    probe = tmp_path / 'probe.sh'
    probe.write_text('source %s\ngd_tak_restart\n' % (tmp_path / 'gd' / '_gd-tak-lib.sh'))
    (tmp_path / 'uptime').write_text('5000.0 1.0\n')
    env = {'PATH': '%s:%s' % (tmp_path / 'bin', BIN), 'CALLS': str(tmp_path / 'calls.log'),
           'CONFIG_LOG': str(box.tak / 'logs' / 'takserver-config.log')}
    subprocess.run(['bash', str(probe)], check=True, env=env, timeout=60)
    calls = (tmp_path / 'calls.log').read_text()
    assert _restarted(calls) == [
        'systemctl stop takserver-retention', 'systemctl stop takserver-api', 'systemctl stop takserver-messaging',
        'systemctl stop takserver-config', 'systemctl start takserver-config', 'systemctl start takserver-messaging',
        'systemctl start takserver-api', 'systemctl start takserver-retention']
    assert 'takserver ' not in calls.replace('takserver-', '')   # never takserver.service
    assert not (box.tak / 'work').exists()



def test_a_secondary_with_config_starts_its_own_and_does_not_wait_for_the_primary(box, tmp_path):
    # A second config service is what keeps the cluster serving while the primary is down,
    # so it must not wait for the primary's 8443.
    box.setup(cluster_json={'role': 'secondary', 'components': ['config', 'messaging', 'api'],
                            'primary': '10.0.0.20'})
    (box.tak / 'logs' / 'takserver-config.log').write_text('old line\nStarted TAK Server config Microservice\n')
    probe = tmp_path / 'probe.sh'
    probe.write_text('source %s\ngd_tak_restart\n' % (tmp_path / 'gd' / '_gd-tak-lib.sh'))
    (tmp_path / 'uptime').write_text('5000.0 1.0\n')
    env = {'PATH': '%s:%s' % (tmp_path / 'bin', BIN), 'CALLS': str(tmp_path / 'calls.log'),
           'CONFIG_LOG': str(box.tak / 'logs' / 'takserver-config.log')}
    subprocess.run(['bash', str(probe)], check=True, env=env, timeout=60)
    calls = (tmp_path / 'calls.log').read_text()
    assert _restarted(calls) == [
        'systemctl stop takserver-api', 'systemctl stop takserver-messaging', 'systemctl stop takserver-config',
        'systemctl start takserver-config', 'systemctl start takserver-messaging', 'systemctl start takserver-api']
    assert '10.0.0.20/8443' not in calls

# ── the existing monitors on a cluster member ───────────────────────────────

def test_process_watch_expects_only_this_members_components(box):
    calls = box('process', PROCS='spring.profiles.active=messaging spring.profiles.active=api')
    assert not _restarted(calls)
    assert not (box.state / 'process_fail_count').exists()


def test_process_watch_restarts_a_member_the_cluster_way(box):
    (box.state / 'process_fail_count').write_text('2\n')
    calls = box('process', PROCS='spring.profiles.active=api')
    assert 'systemctl stop takserver-messaging' in _lines(calls)
    assert 'systemctl start takserver-messaging' in _lines(calls)
    assert 'systemctl start takserver' not in _lines(calls)
    assert 'Missing Processes: messaging' in box.alerts.read_text()


def test_process_watch_still_runs_on_a_member_with_takserver_service_inactive(box):
    # Before: gd_tak_running asked takserver.service, which a member never runs, and stood down.
    calls = box('process', PROCS='')
    assert (box.state / 'process_fail_count').read_text().strip() == '1'


def test_8089_watch_checks_the_messaging_unit(box):
    calls = box('8089')
    assert 'systemctl is-active --quiet takserver-messaging' in _lines(calls)
    assert 'systemctl is-active --quiet takserver' not in _lines(calls)


# ── health endpoint ──────────────────────────────────────────────────────────

@pytest.fixture
def health(tmp_path, monkeypatch):
    # No __pycache__ next to the Guard Dog scripts: other tests read every file in there.
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    spec = importlib.util.spec_from_file_location('gd_health', GD / 'tak-health-endpoint.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cc = tmp_path / 'CoreConfig.xml'
    st = tmp_path / 'cluster-state.json'
    monkeypatch.setattr(mod, 'CORECONFIG', str(cc))
    monkeypatch.setattr(mod, 'CLUSTER_STATE', str(st))
    monkeypatch.setattr(mod, 'DRAIN_FLAG', str(tmp_path / 'drain'))
    asked = []

    class R:
        def __init__(self, rc, out=''):
            self.returncode, self.stdout = rc, out

    def fake_run(cmd, **kw):
        asked.append(cmd)
        if cmd[:2] == ['systemctl', 'is-active']:
            return R(0 if cmd[2] == 'takserver-messaging' else 3)
        if cmd[0] == 'ss':
            port = cmd[-1].rsplit(':', 1)[-1]
            return R(0, f'LISTEN 0 4096 *:{port} *:*' if port in mod.listening else '')
        return R(0)
    monkeypatch.setattr(mod, '_run', fake_run)
    mod._conf = {}
    mod.cc, mod.st, mod.asked, mod.listening = cc, st, asked, {'8089', '8443'}
    mod.drain = tmp_path / 'drain'
    return mod


def test_health_on_a_member_asks_for_messaging_not_takserver(health):
    health.cc.write_text(CLUSTER_CC % NATS3)
    checks = health.run_checks()
    assert checks['takserver'] is True and checks['healthy'] is True
    assert ['systemctl', 'is-active', 'takserver-messaging'] in health.asked


def test_health_on_a_member_answers_503_while_draining(health):
    health.cc.write_text(CLUSTER_CC % NATS3)
    assert health.run_checks()['healthy'] is True
    health.drain.write_text('')
    c = health.run_checks()
    assert c['healthy'] is False and c['in_service'] is False


def test_health_single_server_unchanged(health):
    health.cc.write_text('<Configuration/>')
    checks = health.run_checks()
    assert checks['takserver'] is False and 'cluster_quorum' not in checks
    assert ['systemctl', 'is-active', 'takserver'] in health.asked
    assert 'port_8443' not in checks and 'in_service' not in checks


def test_health_on_a_member_waits_for_the_api_port(health):
    # Lab: messaging opened 8089 30 s before the API listened on 8443, and the load
    # balancer cut off the API calls it sent there meanwhile.
    health.cc.write_text(CLUSTER_CC % NATS3)
    health.listening = {'8089'}
    checks = health.run_checks()
    assert checks['port_8443'] is False and checks['healthy'] is False
    health.listening = {'8089', '8443'}
    assert health.run_checks()['healthy'] is True


@pytest.mark.parametrize('state,healthy', [
    ({'quorum_ok': True, 'nats_link_ok': True, 'grid_ok': False}, False),
    ({'quorum_ok': False, 'nats_link_ok': True}, False),
    ({'quorum_ok': True, 'nats_link_ok': False}, False),
    ({'quorum_ok': True, 'nats_link_ok': True, 'users_ok': False}, True),
    ({'quorum_ok': True, 'nats_link_ok': True, 'subscriptions_ok': False}, False),
])
def test_health_follows_the_cluster_watch(health, state, healthy):
    health.cc.write_text(CLUSTER_CC % NATS3)
    health.st.write_text(json.dumps(dict(state, at=time.time())))
    assert health.run_checks()['healthy'] is healthy


@pytest.mark.parametrize('age,healthy', [(600, False), (1700, False), (2000, True)])
def test_health_holds_503_while_the_watch_restarts_part_of_the_member(health, age, healthy):
    # A restart run can take minutes (rejoin, sleep 30): longer than a state is trusted.
    health.cc.write_text(CLUSTER_CC % NATS3)
    health.st.write_text(json.dumps({'at': time.time() - age, 'quorum_ok': True, 'restarting': True}))
    assert health.run_checks()['healthy'] is healthy


@pytest.mark.parametrize('content', [None, 'not json', json.dumps({'at': 0, 'quorum_ok': False})])
def test_health_ignores_a_missing_or_stale_cluster_state(health, content):
    health.cc.write_text(CLUSTER_CC % NATS3)
    if content is not None:
        health.st.write_text(content)
    assert health.run_checks()['healthy'] is True


def test_cluster_endpoint_publishes_only_safe_fields(health):
    health.cc.write_text(CLUSTER_CC % NATS3)
    health.st.write_text(json.dumps({'at': 1, 'userfile': 'abc', 'quorum_ok': True, 'secret': 'x'}))
    assert health.cluster_state_public() == {'at': 1, 'userfile': 'abc', 'quorum_ok': True}


def test_cluster_endpoint_is_absent_on_a_single_server(health):
    health.cc.write_text('<Configuration/>')
    assert health.cluster_state_public() is None


# ── review fixes ─────────────────────────────────────────────────────────────

SINGLE_CC = ('<Configuration>\n  <network multicastTTL="5"/>\n'
             '  <cluster enabled="false" kubernetes="false" natsURL="nats://localhost:4222"/>\n'
             '</Configuration>')
COMMENTED_CC = ('<Configuration>\n  <!-- example: <cluster enabled="true" kubernetes="false" natsURL="%s"/> -->\n'
                '  <cluster enabled="false"/>\n</Configuration>' % NATS3)
MULTILINE_CC = '<Configuration>\n  <cluster enabled="true"\n           kubernetes="false"\n           natsURL="%s"/>\n</Configuration>' % NATS3


def _bash_cluster_mode(tmp_path):
    p = tmp_path / 'mode.sh'
    p.write_text('source %s\ngd_cluster_mode && echo yes || echo no\n' % (tmp_path / 'gd' / '_gd-tak-lib.sh'))
    r = subprocess.run(['bash', str(p)], capture_output=True, text=True, timeout=30,
                       env={'PATH': BIN})
    return r.stdout.strip() == 'yes'


@pytest.mark.parametrize('cc,expected', [
    (SINGLE_CC, False), (COMMENTED_CC, False), (MULTILINE_CC, True), (CLUSTER_CC % NATS3, True),
    ('<cluster enabled="true" kubernetes="true"/>', False)])
def test_bash_and_health_agree_on_cluster_mode(box, health, tmp_path, cc, expected):
    (box.tak / 'CoreConfig.xml').write_text(cc)
    health.cc.write_text(cc)
    assert _bash_cluster_mode(tmp_path) is expected
    assert health.cluster_mode() is expected


def test_multiline_cluster_element_still_yields_the_members(box):
    (box.tak / 'CoreConfig.xml').write_text(MULTILINE_CC)
    box()
    assert box.cstate()['members'] == 3


def test_hostile_nats_url_is_never_probed(box):
    box.setup(nats='nats://x$(touch${IFS}PWNED):4222,nats://10.99.0.1:4222')
    calls = box()
    assert 'probe x' not in calls and 'PWNED' not in calls
    assert box.cstate()['members'] == 1


def test_tcp_probe_refuses_a_host_that_is_not_a_name(box, tmp_path):
    # The real `timeout` and bash, not the stub: nothing may run.
    p = tmp_path / 'probe.sh'
    p.write_text('source %s\ngd_tcp_up \'x$(touch${IFS}PWNED)\' 4222; echo rc=$?\n'
                 'gd_tcp_up 127.0.0.1 \'1;touch PWNED2\'; echo rc=$?\n' % (tmp_path / 'gd' / '_gd-tak-lib.sh'))
    r = subprocess.run(['bash', str(p)], capture_output=True, text=True, cwd=str(tmp_path), timeout=30,
                       env={'PATH': BIN})
    assert r.stdout.split() == ['rc=1', 'rc=1']
    assert not (tmp_path / 'PWNED').exists() and not (tmp_path / 'PWNED2').exists()


def test_health_survives_a_coreconfig_that_is_not_utf8(health):
    health.cc.write_bytes(b'<Configuration><auth><File password="caf\xe9"/></auth>'
                          b'<cluster enabled="true" kubernetes="false" natsURL="nats://a:4222"/></Configuration>')
    checks = health.run_checks()
    assert ['systemctl', 'is-active', 'takserver-messaging'] in health.asked and 'healthy' in checks


def test_no_peer_answering_is_unknown_not_agreement(box):
    box(PEERS='')
    s = box.cstate()
    assert s['users'] == 'unknown' and s['users_ok'] is True


def test_peers_named_by_hostname_are_not_this_host(box):
    # localhost resolves to 127.0.0.1, which is this "host" here: it must be skipped.
    box.setup(nats='nats://localhost:4222,nats://10.99.0.1:4222,nats://10.99.0.2:4222')
    calls = box(SELF='127.0.0.1', REACH='localhost/4222 10.99.0.1/4222 10.99.0.2/4222')
    assert 'http://localhost:8080/cluster' not in calls


NATS4 = NATS3 + ',nats://10.99.0.4:4222'


def test_an_even_split_does_not_restart_both_halves(box):
    box.setup(nats=NATS4, cluster_json={'role': 'secondary', 'components': ['messaging', 'api'],
                                        'ignite_unit': 'tak-ignite', 'primary': '10.99.0.1'})
    reach = '10.99.0.1/4222 10.99.0.2/4222 10.99.0.3/4222 10.99.0.4/4222'
    for _ in range(3):
        calls = box(ACTIVE='takserver-messaging tak-ignite', TOPO='2', REACH=reach)
    assert box.cstate()['grid_ok'] is True and not _restarted(calls)


def test_the_restart_lock_goes_when_the_run_is_killed(box, tmp_path):
    box.setup(cluster_json={'role': 'secondary', 'components': ['messaging', 'api'], 'primary': '10.99.0.1'})
    (box.state / 'cluster_nats_link_bad').write_text('3\n')
    killer = tmp_path / 'killer'
    killer.mkdir()
    (killer / 'sleep').write_text('#!/bin/bash\n[ "$1" = 30 ] && kill -TERM $PPID\nexit 0\n')
    (killer / 'sleep').chmod(0o755)
    (tmp_path / 'uptime').write_text('5000.42 9999.00\n')
    env = {'PATH': '%s:%s:%s' % (killer, tmp_path / 'bin', BIN), 'CALLS': str(tmp_path / 'calls.log'),
           'CONFIG_LOG': str(box.tak / 'logs' / 'takserver-config.log'), 'LINKED': LINKED, 'SS': UNLINKED}
    r = subprocess.run(['bash', str(tmp_path / 'cluster.sh')], capture_output=True, text=True, env=env, timeout=60)
    assert 'systemctl start takserver-messaging' in (tmp_path / 'calls.log').read_text()
    assert r.returncode == 143 and not (box.state / 'restart.lock').exists()


def test_an_empty_last_restart_file_does_not_crash_the_cooldown(box):
    box.setup(cluster_json={'role': 'secondary', 'components': ['messaging', 'api'], 'primary': '10.99.0.1'})
    (box.state / 'cluster_nats_link_bad').write_text('3\n')
    (box.state / 'last_restart_time').write_text('')
    calls = box(SS=UNLINKED)
    assert 'systemctl start takserver-messaging' in _lines(calls)


# ── a single server, through the paths the cluster work changed ─────────────

def test_single_server_process_watch_restart_is_upstreams(box):
    (box.tak / 'CoreConfig.xml').write_text(SINGLE_CC)
    (box.state / 'process_fail_count').write_text('2\n')
    calls = box('process', ACTIVE='takserver',
                PROCS='spring.profiles.active=messaging spring.profiles.active=api spring.profiles.active=config takserver-pm.jar')
    assert _restarted(calls) == ['systemctl stop takserver', 'systemctl start takserver']
    assert 'pkill -9 -u tak' in _lines(calls)
    body = box.alerts.read_text()
    assert 'Missing Processes: retention' in body and 'Expected 5 processes:' in body


def test_single_server_8089_watch_restart_is_upstreams(box):
    (box.tak / 'CoreConfig.xml').write_text(SINGLE_CC)
    (box.state / '8089.failcount').write_text('4\n')
    calls = box('8089', ACTIVE='takserver', SS='')
    assert 'systemctl is-active --quiet takserver' in _lines(calls)
    assert _restarted(calls) == ['systemctl stop takserver', 'systemctl start takserver']
    assert 'pkill -9 -u tak' in _lines(calls)


def test_single_server_commented_cluster_example_stays_a_single_server(box):
    (box.tak / 'CoreConfig.xml').write_text(COMMENTED_CC)
    calls = box('8089', ACTIVE='takserver')
    assert 'systemctl is-active --quiet takserver' in _lines(calls)


# ── boot: takserver.service skips itself on a member, and only there ────────

def _start_script(tmp_path):
    p = tmp_path / 'tak-cluster-start.sh'
    p.write_text((GD / 'tak-cluster-start.sh').read_text()
                 .replace('/opt/tak-guarddog/', str(tmp_path / 'gd') + '/')
                 .replace('/run/takguard/', str(tmp_path / 'run') + '/'))
    return p


def _start(tmp_path, *args, **env_extra):
    env = {'PATH': '%s:%s' % (tmp_path / 'bin', BIN), 'CALLS': str(tmp_path / 'calls.log')}
    env.update(env_extra)
    (tmp_path / 'calls.log').unlink(missing_ok=True)
    subprocess.run(['bash', str(_start_script(tmp_path)), *args], check=True, env=env, timeout=30)
    return (tmp_path / 'calls.log').read_text() if (tmp_path / 'calls.log').exists() else ''


def test_drain_takes_the_member_out_then_waits(box, tmp_path):
    calls = _start(tmp_path, 'drain')
    assert (tmp_path / 'run' / 'drain').exists() and 'sleep 10' in calls
    _start(tmp_path, 'drain', '30')
    assert 'sleep 30' in (tmp_path / 'calls.log').read_text()
    _start(tmp_path, 'undrain')
    assert not (tmp_path / 'run' / 'drain').exists()


def test_the_unit_stop_drains_only_when_the_machine_shuts_down(box, tmp_path):
    # Uninstall stops tak-cluster-start.service too: that must not leave the member drained.
    _start(tmp_path, 'stop', SYSTEM_STATE='running')
    assert not (tmp_path / 'run' / 'drain').exists()
    calls = _start(tmp_path, 'stop', SYSTEM_STATE='stopping')
    assert (tmp_path / 'run' / 'drain').exists() and 'sleep 10' in calls
    assert 'systemctl stop' not in calls          # systemd stops TAK itself, after this


def test_drain_does_nothing_on_a_single_server(box, tmp_path):
    (box.tak / 'CoreConfig.xml').write_text(SINGLE_CC)
    _start(tmp_path, 'stop', SYSTEM_STATE='stopping')
    assert not (tmp_path / 'run').exists()


def test_starting_again_ends_a_drain(box, tmp_path):
    box.setup(cluster_json={'role': 'primary', 'components': ['config', 'messaging', 'api', 'retention']})
    _start(tmp_path, 'drain')
    _start(tmp_path, CONFIG_LOG=str(box.tak / 'logs' / 'takserver-config.log'))
    assert not (tmp_path / 'run' / 'drain').exists()


@pytest.mark.parametrize('cc,rc', [(SINGLE_CC, 0), (COMMENTED_CC, 0), (CLUSTER_CC % NATS3, 1),
                                   ('<cluster enabled="true" kubernetes="true"/>', 0)])
def test_takserver_service_condition(box, tmp_path, cc, rc):
    (box.tak / 'CoreConfig.xml').write_text(cc)
    r = subprocess.run(['bash', str(_start_script(tmp_path)), 'condition'], env={'PATH': BIN}, timeout=30)
    assert r.returncode == rc


def test_boot_start_does_nothing_on_a_single_server(box, tmp_path):
    (box.tak / 'CoreConfig.xml').write_text(SINGLE_CC)
    env = {'PATH': '%s:%s' % (tmp_path / 'bin', BIN), 'CALLS': str(tmp_path / 'calls.log')}
    subprocess.run(['bash', str(_start_script(tmp_path))], check=True, env=env, timeout=30)
    assert not (tmp_path / 'calls.log').exists() or 'systemctl start' not in (tmp_path / 'calls.log').read_text()


def test_boot_start_on_a_primary_starts_config_first(box, tmp_path):
    box.setup(cluster_json={'role': 'primary', 'components': ['config', 'messaging', 'api', 'retention']})
    env = {'PATH': '%s:%s' % (tmp_path / 'bin', BIN), 'CALLS': str(tmp_path / 'calls.log'),
           'CONFIG_LOG': str(box.tak / 'logs' / 'takserver-config.log')}
    subprocess.run(['bash', str(_start_script(tmp_path))], check=True, env=env, timeout=60)
    assert _restarted((tmp_path / 'calls.log').read_text()) == [
        'systemctl start takserver-config', 'systemctl start takserver-messaging',
        'systemctl start takserver-api', 'systemctl start takserver-retention']


def test_the_broker_accepts_the_boot_units():
    import ast as _ast
    import re as _re
    spec = importlib.util.spec_from_file_location('takwerx_broker_cluster_boot', REPO / 'broker' / 'takwerx_broker.py')
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    app = (REPO / 'app.py').read_text()
    unit = next(l for l in app.splitlines() if "('tak-cluster-start.service'" in l).strip().rstrip(',')
    name, text = eval(unit, {'_PG_SVC_AFTER': 'postgresql.service postgresql-18.service'})
    dropin = _re.search(r"'cluster-member.conf'\),\s*('.*?')\)", app, _re.S).group(1)
    drain = _re.search(r"'/etc/systemd/system/session-.scope.d/infratak-cluster-drain.conf',\s*('.*?')\)", app, _re.S).group(1)
    assert _ast.literal_eval(drain) == '[Unit]\nBefore=tak-cluster-start.service\n'
    assert b._evaluate({'op': 'exec', 'argv': ['mkdir', '-p', '%s/session-.scope.d' % b.UNIT_DIR]})[0] == 'ALLOW'
    for rel, body in ((name, text), ('takserver.service.d/cluster-member.conf', _ast.literal_eval(dropin)),
                      ('session-.scope.d/infratak-cluster-drain.conf', _ast.literal_eval(drain))):
        v = b._evaluate({'op': 'write', 'path': '%s/%s' % (b.UNIT_DIR, rel), 'mode': 'w',
                         'content_b64': __import__('base64').b64encode(body.encode()).decode()})
        assert v[0] == 'ALLOW', (rel, v)


# ── the interval ─────────────────────────────────────────────────────────────

def test_the_timer_runs_once_a_minute_on_every_box():
    timer = re.search(r"\('takclusterguard\.timer', '([^']*)'\)", (REPO / 'app.py').read_text()).group(1)
    assert 'OnUnitActiveSec=1min' in timer


def test_a_member_checks_as_often_as_it_counts_and_any_other_box_does_not(box, tmp_path):
    assert WATCH.count('\nCHECK_EVERY=20\n') == 1
    box.every(20)
    dropin = tmp_path / 'systemd' / 'takclusterguard.timer.d' / 'cluster-member.conf'
    calls = box()
    assert dropin.read_text() == '[Timer]\nOnUnitActiveSec=\nOnActiveSec=5min\nOnUnitActiveSec=20s\nAccuracySec=1s\n'
    assert 'systemctl daemon-reload' in _lines(calls)
    calls = box()                                             # written once, not every check
    assert 'systemctl daemon-reload' not in _lines(calls)
    box.setup(cluster=False)
    calls = box()
    assert not dropin.exists() and 'systemctl daemon-reload' in _lines(calls)
    calls = box()
    assert 'systemctl daemon-reload' not in _lines(calls)


def test_the_drop_in_keeps_a_trigger_that_fires_after_a_reboot(box, tmp_path):
    # An empty OnUnitActiveSec= clears every trigger, the base unit's OnBootSec too; with
    # OnUnitActiveSec alone the timer never fires until the service has run (lab: no cluster
    # checks on any member after their reboots).
    box.every(20)
    box()
    lines = (tmp_path / 'systemd' / 'takclusterguard.timer.d' / 'cluster-member.conf').read_text().splitlines()
    after_reset = lines[lines.index('OnUnitActiveSec=') + 1:]
    assert any(l.split('=')[0] in ('OnActiveSec', 'OnBootSec', 'OnStartupSec', 'OnCalendar') for l in after_reset)


def test_a_deploy_runs_the_check_once_so_an_old_drop_in_is_replaced():
    # A member that rebooted with the drop-in from before OnActiveSec never runs the check again,
    # and only the check rewrites the drop-in; starting the timer does not run it (lab: host-1 idle
    # for six days, through a Guard Dog redeploy).
    import ast as _ast
    app = (REPO / 'app.py').read_text()
    fn = next(n for n in _ast.walk(_ast.parse(app))
              if isinstance(n, _ast.FunctionDef) and n.name == 'run_guarddog_deploy')
    src = _ast.get_source_segment(app, fn)
    loop = src.index("for t in timers:")
    run = src.index("['systemctl', 'start', '--no-block', 'takclusterguard.service']")
    guard = src.rindex("if 'takclusterguard.timer' in timers:", 0, run)
    assert loop < guard < run < src.index('_guarddog_apply_diskio_timer(settings)')
    spec = importlib.util.spec_from_file_location('takwerx_broker_cluster_kick', REPO / 'broker' / 'takwerx_broker.py')
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    argv = ['systemctl', 'start', '--no-block', 'takclusterguard.service']
    assert b._evaluate({'op': 'exec', 'argv': argv})[0] == 'ALLOW'


def test_uninstall_and_the_broker_know_the_timer_drop_in():
    app = (REPO / 'app.py').read_text()
    assert "'/etc/systemd/system/takclusterguard.timer.d/cluster-member.conf'" in app
    assert "'takclusterguard.timer.d/cluster-member.conf'" in (REPO / 'broker' / 'takwerx_broker.py').read_text()


def test_every_20_s_a_minority_drains_at_the_second_check(box):
    box.every(20)
    box(REACH='10.99.0.3/4222')
    assert box.cstate()['quorum_ok'] is True
    box(REACH='10.99.0.3/4222')
    assert box.cstate()['quorum_ok'] is False


def test_every_20_s_a_lost_nats_link_drains_at_once_and_restarts_after_three_minutes(box):
    box.every(20)
    box(SS=UNLINKED)
    assert box.cstate()['nats_link_ok'] is True
    for _ in range(7):
        calls = box(SS=UNLINKED)
        assert box.cstate()['nats_link_ok'] is False and not _restarted(calls)
    calls = box(SS=UNLINKED)                                  # the 9th check: 3 minutes
    assert 'systemctl start takserver-messaging' in _restarted(calls)
    assert 'no connection to NATS at 9 checks in a row (about 160 s)' in box.restarts.read_text()


def test_every_20_s_a_host_left_out_of_the_grid_rejoins_after_two_minutes(box):
    box.every(20)
    box.setup(cluster_json=IGN)
    for _ in range(5):
        calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, PEERS=SPLIT_PEERS)
        assert box.cstate()['grid_ok'] is False and 'restart tak-ignite' not in calls
    calls = box(TOPO='1', ACTIVE=IGN_ACTIVE, PEERS=SPLIT_PEERS)
    assert 'systemctl restart tak-ignite' in _lines(calls)


def test_every_20_s_differing_users_alert_after_three_minutes(box):
    box.every(20)
    _digest(box)
    for _ in range(8):
        box(PEERS='10.99.0.1=aaaaaaaaaaaaaaaa 10.99.0.2=aaaaaaaaaaaaaaaa')
        assert box.cstate()['users_ok'] is True
    box(PEERS='10.99.0.1=aaaaaaaaaaaaaaaa 10.99.0.2=aaaaaaaaaaaaaaaa')
    assert box.cstate()['users_ok'] is False


def test_members_that_do_not_answer_are_waited_for_at_once(box):
    # Cut off from the four other members of five: each probe and each /cluster fetch waits
    # out its timeout (here 1 s). One after another that was 8 s; at once it is about 2 s.
    box.setup(nats=NATS5)
    t = time.monotonic()
    box(REACH='10.99.0.3/4222', SLOW='1', PEERS='')
    assert time.monotonic() - t < 4
    assert box.cstate()['reachable'] == 1
