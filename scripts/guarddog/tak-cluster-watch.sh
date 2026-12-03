#!/bin/bash
# Guard Dog TAK cluster monitor — one TAK Server host in a native (non-Kubernetes) cluster.
#
# No-op unless TAK's own CoreConfig says <cluster enabled="true"> (see gd_cluster_mode in
# _gd-tak-lib.sh), so it is installed on every box and wakes up only on a cluster member.
# Every minute it answers three questions that no single-server monitor asks, and writes
# the answers to /var/lib/takguard/cluster-state.json for the health endpoint:
#
# 1. CAN THIS HOST SEE MOST OF THE CLUSTER?  Members are the NATS servers in CoreConfig's
#    natsURL (one per TAK host in a native cluster); a member counts when its NATS port
#    accepts a connection. A host that sees fewer than half of them is on the losing side
#    of a split: its clients and the others' no longer see each other, and TAK says
#    nothing. After 2 checks in a row it reports quorum_ok=false, /health answers 503,
#    and the load balancer in front moves its clients to the side that has the majority.
#    TAK is NOT stopped: when the split heals the host is healthy again in a minute.
#    Reaching none at all is a NATS outage, not a split, and never fails the quorum.
#    Only enforced with 3 or more members. With 2, each side of any split is a minority,
#    and enforcing it would drain both: the state says so (quorum_enforced=false). Use an
#    odd number of members: with an even number, a split into two halves leaves both in
#    the minority, and both drain.
#
# 2. IS THIS HOST'S MESSAGING STILL ON NATS?  TAK's NATS client (jnats) gives up after
#    about two minutes without a server and closes the connection for good. Measured:
#    every NATS server stopped for 3 minutes; after they came back, CoT between hosts
#    stayed dead until TAK was restarted, while CoT on each host kept flowing, so nothing
#    looked wrong. Here: messaging's JVM has no ESTABLISHED connection to a NATS port
#    while a NATS server accepts connections, 3 checks in a row -> restart messaging only.
#    No NATS server reachable at all is not this host's fault: alert, never restart.
#
# 3. IS THIS HOST'S IGNITE SERVER IN THE BIG GRID?  Only when /etc/takguard/cluster.json
#    names this host's Ignite server unit ("ignite_unit"). Ignite never merges two grids
#    that a split left behind. Measured: host-3 cut off for 150 s; its Ignite server went
#    on as a grid of one (servers=1) and the other two as a grid of two, and after the
#    network healed it stayed that way: NATS reconnected, quorum and /health were fine, and
#    CoT between host-3 and the others stayed dead. Here: the server count in the unit's
#    latest "Topology snapshot" line is less than half the members, while this host reaches
#    a majority of them (the network is fine), AND another member's /cluster reports a
#    bigger grid that holds a majority (the grid this host was left out of exists), 2
#    checks in a row -> /health 503, restart the Ignite server, wait for it to join, then
#    restart this member's TAK components (its TAK processes are clients of the grid it
#    left). The majority side never sees this: its grid still holds more than half.
#    Measured cure: servers=3 again within seconds, CoT between all hosts again 80 s after
#    the restart began. Without that evidence there is nothing to rejoin: a member alone
#    while the others are still joining (seen adding members: the primary, the only config
#    node, restarted itself and its messaging did not come back) is left alone.
#
# 4. DOES THIS HOST HAVE THE SAME USERS AS THE OTHERS?  Alert only, never a restart.
#    In cluster mode each messaging process loads its OWN UserAuthenticationFile.xml at
#    start; user changes made later go to the running messaging processes as messages, and
#    a member's API process saves to disk whatever file it pulls from SOME messaging node.
#    So the copies drift, and a member that restarts serves whatever its copy holds.
#    Measured on a three-host lab: one member's file had only admin and webadmin while the
#    others had every user; after a restart all of its clients were in __ANON__ (no traffic
#    to or from the other hosts). Here: a digest of the file's users (name, groups, role,
#    certificate, password hash), published at /cluster on the health endpoint, compared
#    with what the other members publish; differing from all of them that answer, 3 checks
#    in a row -> alert. Not a restart: which copy is right is for a person to say, and a
#    restart can as easily load the wrong one. (A member whose file is right but whose
#    messaging started before the file arrived is not visible from outside TAK; the cure
#    for both is the same, see GUARDDOG.md: one user file, copied to every member before
#    its messaging starts, or users in LDAP.)
#
# Restarts share the single-server rules: 15 minutes after boot and 10 after TAK started,
# 15 minutes between restarts, the shared lock, and the shared cap of 3 a day.
#
# NON-ROOT-COMMANDS: ss, curl (logged for the v10.0.5 sudoers allowlist).

source /opt/tak-guarddog/_gd-tak-lib.sh 2>/dev/null || exit 0
type gd_cluster_mode >/dev/null 2>&1 || exit 0
gd_stack_restore_standdown tak-cluster-watch && exit 0

STATE_DIR="/var/lib/takguard"
LOG="/var/log/takguard/restarts.log"
STATE_FILE="$STATE_DIR/cluster-state.json"
QUORUM_BAD="$STATE_DIR/cluster_quorum_bad"
QUORUM_ALERTED="$STATE_DIR/cluster_quorum_alerted"
NATS_BAD="$STATE_DIR/cluster_nats_link_bad"
NATSDOWN_ALERTED="$STATE_DIR/cluster_nats_down_alerted"
GRID_BAD="$STATE_DIR/cluster_grid_bad"
CAP_LOGGED="$STATE_DIR/cluster_cap_logged"
USERS_BAD="$STATE_DIR/cluster_users_bad"
USERS_ALERTED="$STATE_DIR/cluster_users_alerted"
LAST_RESTART_FILE="$STATE_DIR/last_restart_time"
RESTART_LOCK="$STATE_DIR/restart.lock"
DAILY_COUNT_FILE="$STATE_DIR/tak_restart_count_24h"
DAILY_WINDOW_FILE="$STATE_DIR/tak_restart_window"
MAX_DAILY_RESTARTS=3
QUORUM_CHECKS=2
NATS_CHECKS=3
MIN_UPTIME_SECS=900
STARTUP_GRACE=600
COOLDOWN_SECS=900
USERS_CHECKS=3
GRID_CHECKS=2
HEALTH_PORT=8080
USERFILE="/opt/tak/UserAuthenticationFile.xml"
SERVER_IDENTIFIER=$(cat /opt/tak-guarddog/server_identifier 2>/dev/null || hostname)

mkdir -p "$STATE_DIR" /var/log/takguard

if ! gd_cluster_mode; then
  rm -f "$STATE_FILE" "$QUORUM_BAD" "$QUORUM_ALERTED" "$NATS_BAD" "$NATSDOWN_ALERTED" "$GRID_BAD" "$CAP_LOGGED" "$USERS_BAD" "$USERS_ALERTED"
  exit 0
fi

_count() {      # _count <file> up|reset -> prints the new value
  local _v=0
  if [ "$2" = up ]; then
    _v=$(cat "$1" 2>/dev/null | tr -cd '0-9' | head -c 6)
    _v=$(( ${_v:-0} + 1 ))
    echo "$_v" > "$1"
  else
    rm -f "$1"
  fi
  echo "$_v"
}

_alert() {      # _alert <subject> <body>
  printf '%s\n' "$2" | /opt/tak-guarddog/send-alert-email.sh "$1" "ALERT_EMAIL_PLACEHOLDER"
  if [ -f /opt/tak-guarddog/sms_send.sh ]; then
    local _t; _t="$(mktemp /tmp/gd-sms.XXXXXX)"
    printf '%s' "$2" > "$_t"
    /opt/tak-guarddog/sms_send.sh "$1" "$_t" 2>/dev/null || true
    rm -f "$_t"
  fi
}

_ts() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }

# ── 1. Members this host can reach ──────────────────────────────────────────
mapfile -t ENDPOINTS < <(gd_nats_endpoints)
MEMBERS=${#ENDPOINTS[@]}
REACHABLE=0
declare -A NATS_PORTS=()
for _e in "${ENDPOINTS[@]}"; do
  read -r _h _p <<< "$_e"
  NATS_PORTS[$_p]=1
  gd_tcp_up "$_h" "$_p" && REACHABLE=$((REACHABLE + 1))
done

if [ "$MEMBERS" -eq 0 ]; then
  # Cluster mode without a natsURL: TAK cannot talk to other hosts either. Say so once.
  printf '{"at": %s, "members": 0, "quorum_ok": true, "nats_link_ok": true, "users_ok": true, "note": "no natsURL in CoreConfig"}\n' \
    "$(date +%s)" > "$STATE_FILE.tmp" && mv -f "$STATE_FILE.tmp" "$STATE_FILE"
  exit 0
fi

QUORUM_ENFORCED=false
[ "$MEMBERS" -ge 3 ] && QUORUM_ENFORCED=true
QUORUM_OK=true
# Reaching NONE is not a split: with a NATS server on every TAK host an isolated host still
# reaches its own, so zero means NATS itself is down (or, with NATS elsewhere, cannot be told
# apart from that). Draining every member for a NATS outage would take away the CoT that
# still flows on each host, so zero never fails the quorum.
if [ "$QUORUM_ENFORCED" = true ] && [ "$REACHABLE" -gt 0 ] && [ $((REACHABLE * 2)) -le "$MEMBERS" ]; then
  [ "$(_count "$QUORUM_BAD" up)" -ge "$QUORUM_CHECKS" ] && QUORUM_OK=false
else
  _count "$QUORUM_BAD" reset >/dev/null
fi

# ── 2. Is messaging connected to NATS? ──────────────────────────────────────
TAK_UP=0
TAK_SETTLED=0
if gd_tak_running; then
  TAK_UP=1
  _up=$(awk '{print int($1)}' /proc/uptime)
  _started=$(gd_tak_started_monotonic)
  if [ "$_up" -ge "$MIN_UPTIME_SECS" ] && { [ -z "$_started" ] || [ $((_up - _started)) -ge "$STARTUP_GRACE" ]; }; then
    TAK_SETTLED=1
  fi
fi

NATS_LINK="unknown"
if [ "$TAK_UP" = 1 ]; then
  _pid=$(pgrep -u tak -o -f "$(gd_tak_component_pattern messaging)" 2>/dev/null)
  _conns=$(ss -tnpH state established 2>/dev/null)
  if [ -n "$_pid" ] && [ -n "$_conns" ]; then
    # A socket to a NATS port is not enough: cut off without a reset, it stays
    # ESTABLISHED until NATS's ping gives up, while every message through it is lost
    # (measured: two minutes with no CoT between the two hosts of the majority). So the
    # server at its other end must also accept a new connection from this host.
    NATS_LINK="down"
    while read -r _peer; do
      _pp=${_peer##*:}; _ph=${_peer%:*}; _ph=${_ph#[}; _ph=${_ph%]}; _ph=${_ph#::ffff:}
      [ -n "${NATS_PORTS[$_pp]:-}" ] || continue
      gd_tcp_up "$_ph" "$_pp" && { NATS_LINK="up"; break; }
    done < <(printf '%s\n' "$_conns" | grep -F "pid=$_pid," \
               | awk '{ for (i = 2; i <= NF; i++) if ($i ~ /^users:/) print $(i - 1) }')
  fi
fi

NATS_LINK_OK=true
if [ "$NATS_LINK" = down ] && [ "$REACHABLE" -gt 0 ] && [ "$TAK_SETTLED" = 1 ]; then
  [ "$(_count "$NATS_BAD" up)" -ge 2 ] && NATS_LINK_OK=false
elif [ "$NATS_LINK" = up ]; then
  _count "$NATS_BAD" reset >/dev/null
fi
NATS_FAILS=$(cat "$NATS_BAD" 2>/dev/null || echo 0)

# ── 3. Is this host's Ignite server in the big grid? ───────────────────────
# _is_self <host> -> 0 when <host> is one of this host's own addresses (a member named by
# hostname is resolved).
_is_self() {
  local _a
  _a=$(getent ahostsv4 "$1" 2>/dev/null | awk 'NR == 1 { print $1 }')
  ip -o addr show 2>/dev/null | grep -qwF "${_a:-$1}"
}
# _grid_elsewhere -> the biggest grid another member's /cluster reports, 0 when none does
# (asked once per run, and only when this host's own grid looks left behind).
_GRID_ELSEWHERE=""
_grid_elsewhere() {
  if [ -z "$_GRID_ELSEWHERE" ]; then
    local _e _h _p _g
    _GRID_ELSEWHERE=0
    for _e in "${ENDPOINTS[@]}"; do
      read -r _h _p <<< "$_e"
      _is_self "$_h" && continue
      _g=$(curl -s --max-time 4 "http://$_h:$HEALTH_PORT/cluster" 2>/dev/null \
           | python3 -c 'import json,sys; v=json.load(sys.stdin).get("grid_servers"); print(v if type(v) is int else "")' 2>/dev/null)
      case "$_g" in ''|*[!0-9]*) continue ;; esac
      [ "$_g" -gt "$_GRID_ELSEWHERE" ] && _GRID_ELSEWHERE=$_g
    done
  fi
  echo "$_GRID_ELSEWHERE"
}
GRID_SERVERS=null
GRID_OK=true
if [ -n "$GD_CLUSTER_IGNITE_UNIT" ] && [ "$QUORUM_ENFORCED" = true ] \
   && systemctl is-active --quiet "$GD_CLUSTER_IGNITE_UNIT" 2>/dev/null; then
  _n=$(journalctl -u "$GD_CLUSTER_IGNITE_UNIT" --since "-12h" -o cat --no-pager 2>/dev/null \
       | grep -o 'Topology snapshot \[ver=[0-9]*, locNode=[^,]*, servers=[0-9]*' | tail -1 | grep -o '[0-9]*$')
  if [ -n "$_n" ]; then
    GRID_SERVERS=$_n
    # Judged only while this host reaches a majority: in a split, the split is the problem.
    # A strict minority: with an even number of members, two halves are each exactly
    # half, and restarting both would gain nothing (use an odd number, see GUARDDOG.md).
    if [ $((_n * 2)) -lt "$MEMBERS" ] && [ "$REACHABLE" -gt 0 ] && [ $((REACHABLE * 2)) -gt "$MEMBERS" ] \
       && [ "$(_grid_elsewhere)" -gt "$_n" ] && [ $(( $(_grid_elsewhere) * 2 )) -gt "$MEMBERS" ]; then
      [ "$(_count "$GRID_BAD" up)" -ge "$GRID_CHECKS" ] && GRID_OK=false
    else
      _count "$GRID_BAD" reset >/dev/null
    fi
  fi
fi

# ── 4. Same users as the other members? ─────────────────────────────────────
# The digest: users sorted by name, each with its groups (IN/OUT kept apart), role,
# certificate fingerprint and password hash; layout and order in the file do not count.
USERFILE_DIGEST=$(python3 - "$USERFILE" <<'PY' 2>/dev/null
import hashlib, json, re, sys
try:
    text = re.sub(r"<!--.*?-->", "", open(sys.argv[1]).read(), flags=re.S)
except OSError:
    sys.exit(0)
users = []
for m in re.finditer(r"<User\b([^>]*?)(/>|>(.*?)</User>)", text, re.S):
    attrs = dict(re.findall(r'([A-Za-z]+)="([^"]*)"', m.group(1)))
    body = m.group(3) or ""
    groups = sorted(re.findall(r"<(groupList(?:IN|OUT)?)\b[^>]*>([^<]*)<", body))
    users.append([attrs.get("identifier", ""), attrs.get("role", ""), attrs.get("fingerprint", ""),
                  attrs.get("password", ""), groups])
print(hashlib.sha256(json.dumps(sorted(users)).encode()).hexdigest()[:16])
PY
)
USERS_OK=true
USERS_AGREE=null
USERS_PEERS=0
# "unknown" when no other member answered: their /cluster (port 8080) may be closed to
# this host, which is not the same as agreeing. See GUARDDOG.md.
USERS_STATE=unknown
if [ -n "$USERFILE_DIGEST" ]; then
  _agree=0
  for _e in "${ENDPOINTS[@]}"; do
    read -r _h _p <<< "$_e"
    _is_self "$_h" && continue
    _d=$(curl -s --max-time 4 "http://$_h:$HEALTH_PORT/cluster" 2>/dev/null \
         | python3 -c 'import json,sys; print(json.load(sys.stdin).get("userfile") or "")' 2>/dev/null)
    case "$_d" in ''|*[!0-9a-f]*) continue ;; esac
    USERS_PEERS=$((USERS_PEERS + 1))
    [ "$_d" = "$USERFILE_DIGEST" ] && _agree=$((_agree + 1))
  done
  USERS_AGREE=$_agree
  if [ "$USERS_PEERS" -gt 0 ]; then
    USERS_STATE=agree
    [ "$_agree" -eq 0 ] && USERS_STATE=differ
  fi
  if [ "$USERS_PEERS" -gt 0 ] && [ "$_agree" -eq 0 ]; then
    [ "$(_count "$USERS_BAD" up)" -ge "$USERS_CHECKS" ] && USERS_OK=false
  else
    _count "$USERS_BAD" reset >/dev/null
  fi
fi

# ── State for /health ───────────────────────────────────────────────────────
_comps_json=$(printf '"%s", ' $GD_CLUSTER_COMPONENTS); _comps_json="[${_comps_json%, }]"
printf '{"at": %s, "role": "%s", "components": %s, "members": %s, "reachable": %s, "quorum_enforced": %s, "quorum_ok": %s, "nats_link": "%s", "nats_link_ok": %s, "grid_servers": %s, "grid_ok": %s, "users": "%s", "users_ok": %s, "userfile": "%s", "userfile_peers": %s, "userfile_agree": %s}\n' \
  "$(date +%s)" "$GD_CLUSTER_ROLE" "$_comps_json" "$MEMBERS" "$REACHABLE" "$QUORUM_ENFORCED" "$QUORUM_OK" \
  "$NATS_LINK" "$NATS_LINK_OK" "$GRID_SERVERS" "$GRID_OK" "$USERS_STATE" "$USERS_OK" "$USERFILE_DIGEST" "$USERS_PEERS" "$USERS_AGREE" \
  > "$STATE_FILE.tmp" && mv -f "$STATE_FILE.tmp" "$STATE_FILE"

# ── Alerts on the quorum and on NATS as a whole (never a restart) ───────────
if [ "$QUORUM_OK" = false ] && [ ! -f "$QUORUM_ALERTED" ]; then
  touch "$QUORUM_ALERTED"
  echo "$(_ts) | cluster | minority: reaches $REACHABLE of $MEMBERS members — /health answers 503" >> "$LOG"
  _alert "TAK Cluster: $SERVER_IDENTIFIER is cut off from the cluster" "This TAK Server host can reach only $REACHABLE of the $MEMBERS cluster members.

Server: $SERVER_IDENTIFIER
Time (UTC): $(_ts)

Its clients and the clients of the other hosts no longer see each other.
Action taken: /health on this host answers 503, so a load balancer in front moves its
clients to the hosts that still have the majority. TAK Server keeps running; the host
reports healthy again as soon as it reaches most of the cluster.

Check: the network between the TAK hosts, and the NATS servers in CoreConfig's natsURL."
elif [ "$QUORUM_OK" = true ] && [ -f "$QUORUM_ALERTED" ]; then
  rm -f "$QUORUM_ALERTED"
  echo "$(_ts) | cluster | majority again: reaches $REACHABLE of $MEMBERS members" >> "$LOG"
  _alert "TAK Cluster: $SERVER_IDENTIFIER rejoined the cluster" "This TAK Server host reaches $REACHABLE of the $MEMBERS cluster members again and reports healthy.

Server: $SERVER_IDENTIFIER
Time (UTC): $(_ts)"
fi

if [ "$REACHABLE" -eq 0 ] && [ "$TAK_UP" = 1 ]; then
  if [ ! -f "$NATSDOWN_ALERTED" ]; then
    touch "$NATSDOWN_ALERTED"
    echo "$(_ts) | cluster | no NATS server reachable ($MEMBERS configured) — not restarting" >> "$LOG"
    _alert "TAK Cluster: no NATS server reachable from $SERVER_IDENTIFIER" "None of the $MEMBERS NATS servers in CoreConfig's natsURL accepts a connection from this host.

Server: $SERVER_IDENTIFIER
Time (UTC): $(_ts)

CoT does not cross between TAK hosts until NATS is back. TAK Server is not restarted
for this; if NATS stays away for more than about two minutes, Guard Dog restarts
messaging once NATS answers again (TAK's NATS client does not reconnect after that)."
  fi
elif [ "$REACHABLE" -gt 0 ]; then
  rm -f "$NATSDOWN_ALERTED"
fi

if [ "$USERS_OK" = false ] && [ "$(cat "$USERS_ALERTED" 2>/dev/null)" != "$USERFILE_DIGEST" ]; then
  echo "$USERFILE_DIGEST" > "$USERS_ALERTED"
  echo "$(_ts) | cluster | UserAuthenticationFile.xml differs from all $USERS_PEERS other members — not restarting" >> "$LOG"
  _alert "TAK Cluster: users on $SERVER_IDENTIFIER differ from the other members" "This host's UserAuthenticationFile.xml does not match the copy on any of the $USERS_PEERS other cluster members that answered.

Server: $SERVER_IDENTIFIER
Time (UTC): $(_ts)

Each messaging process uses its own copy from the moment it starts. Clients of this host
whose user or groups differ from the others are placed differently here: in the worst case
in __ANON__, with no traffic to or from the other hosts.
Action taken: none. Guard Dog does not choose which copy is right.

Fix: copy the right UserAuthenticationFile.xml (owner tak) to this host, then restart
takserver-messaging and takserver-api here. Compare: the \"userfile\" value at
http://<member>:8080/cluster on each member."
elif [ "$USERS_OK" = true ]; then
  rm -f "$USERS_ALERTED"
fi

# ── Restarts ────────────────────────────────────────────────────────────────
[ "$QUORUM_OK" = true ] || exit 0      # a restart does not mend a network split
[ "$TAK_SETTLED" = 1 ] || exit 0

ACTION=""
REJOIN=0
if [ "$GRID_OK" = false ]; then
  ACTION="$GD_CLUSTER_COMPONENTS"
  REJOIN=1
  WHY="this host's Ignite server is in a grid of $GRID_SERVERS of $MEMBERS members (left behind by a split) while this host reaches $REACHABLE of them"
  RESET="$GRID_BAD"
elif [ "${NATS_FAILS:-0}" -ge "$NATS_CHECKS" ]; then
  ACTION="messaging"
  WHY="messaging has had no connection to NATS for $NATS_FAILS checks while NATS is reachable"
  RESET="$NATS_BAD"
fi
if [ -z "$ACTION" ]; then
  rm -f "$CAP_LOGGED"
  exit 0
fi

[ -f "$RESTART_LOCK" ] && exit 0
_last=$(cat "$LAST_RESTART_FILE" 2>/dev/null | tr -cd '0-9')
if [ -n "$_last" ] && [ $(( $(date +%s) - _last )) -lt "$COOLDOWN_SECS" ]; then
  exit 0
fi
_now=$(date +%s)
if [ $((_now - $(cat "$DAILY_WINDOW_FILE" 2>/dev/null || echo 0))) -ge 86400 ]; then
  echo "$_now" > "$DAILY_WINDOW_FILE"
  echo 0 > "$DAILY_COUNT_FILE"
fi
_daily=$(cat "$DAILY_COUNT_FILE" 2>/dev/null || echo 0)
if [ "$_daily" -ge "$MAX_DAILY_RESTARTS" ]; then
  # Once per problem, not every minute: the marker holds the kind of problem.
  _kind="${RESET##*/}"
  if [ "$(cat "$CAP_LOGGED" 2>/dev/null)" != "$_kind" ]; then
    echo "$_kind" > "$CAP_LOGGED"
    echo "$(_ts) | SKIP | cluster: $WHY — daily restart cap ($MAX_DAILY_RESTARTS) reached, manual intervention required" >> "$LOG"
    _alert "TAK Cluster: $SERVER_IDENTIFIER needs a person" "Guard Dog would restart part of this cluster member, but its daily restart cap ($MAX_DAILY_RESTARTS) is reached.

Server: $SERVER_IDENTIFIER
Time (UTC): $(_ts)
Problem: $WHY

/health on this host answers 503 while this lasts, so a load balancer keeps clients on the
other members. Restart takserver-messaging (and, for a grid problem, the Ignite server
first) by hand once you have looked."
  fi
  exit 0
fi
rm -f "$CAP_LOGGED"

_what="takserver-${ACTION// /, takserver-}"
[ "$REJOIN" = 1 ] && _what="$GD_CLUSTER_IGNITE_UNIT, then $_what"
echo "$(_ts) | restart | cluster: $WHY — restarting $_what" >> "$LOG"
logger -t takguard "cluster: $WHY; restarting $ACTION" 2>/dev/null
_alert "TAK Cluster Alert on $SERVER_IDENTIFIER" "A TAK Server cluster member was out of step with the cluster - RESTARTING part of it.

Server: $SERVER_IDENTIFIER
Time (UTC): $(_ts)
Role: $GD_CLUSTER_ROLE (runs: $GD_CLUSTER_COMPONENTS)

Problem: $WHY
Action taken: restarting $_what on this host only.
Clients connected to this host reconnect; the other hosts are not touched.

Check after the restart:
  tail -100 /opt/tak/logs/takserver-messaging.log
  cat /var/lib/takguard/cluster-state.json"

touch "$RESTART_LOCK"
# The lock stops every TAK watch on this host; it must not outlive this run, even when
# systemd stops it (takclusterguard.service's TimeoutStartSec).
trap 'rm -f "$RESTART_LOCK"' EXIT
trap 'exit 143' TERM INT HUP
date +%s > "$LAST_RESTART_FILE"
echo $((_daily + 1)) > "$DAILY_COUNT_FILE"
if [ "$REJOIN" = 1 ]; then
  # The Ignite server first, so the TAK processes start as clients of the grid it rejoins.
  systemctl restart "$GD_CLUSTER_IGNITE_UNIT"
  for _i in $(seq 1 24); do
    journalctl -u "$GD_CLUSTER_IGNITE_UNIT" --since "-2min" -o cat --no-pager 2>/dev/null \
      | grep -o 'servers=[0-9]*' | tail -1 | grep -qE "servers=($(seq -s'|' $(( MEMBERS / 2 + 1 )) "$MEMBERS"))\$" && break
    sleep 5
  done
  gd_tak_restart
else
  # shellcheck disable=SC2086
  gd_tak_component_restart $ACTION
fi
sleep 30
rm -f "$RESTART_LOCK" "$RESET"
exit 0
