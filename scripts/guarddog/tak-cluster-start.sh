#!/bin/bash
# Guard Dog: a TAK Server cluster member (native, off Kubernetes) at boot.
#
#   tak-cluster-start.sh            tak-cluster-start.service: start this member's
#                                   components in TAK's order (gd_cluster_start in
#                                   _gd-tak-lib.sh): config first; on a secondary,
#                                   messaging once the primary's 8443 answers.
#   tak-cluster-start.sh condition  takserver.service's ExecCondition (the drop-in
#                                   cluster-member.conf): exit 1, so systemd skips
#                                   takserver.service, on a cluster member; 0 elsewhere.
#   tak-cluster-start.sh stop       tak-cluster-start.service's ExecStop: when the machine
#                                   is shutting down, drain (below). The unit is ordered
#                                   after the TAK units and tak-health, so systemd stops
#                                   it, and waits for this, before them.
#   tak-cluster-start.sh drain [s]  /health answers 503 from now (the flag
#                                   /run/takguard/drain), then wait s seconds (10): the
#                                   load balancer moves clients away before TAK stops,
#                                   instead of finding out from calls that fail. For any
#                                   planned stop; /run is empty again after a reboot.
#   tak-cluster-start.sh undrain    /health answers as the checks say again.
#
# takserver.service starts config, messaging and api at once, and a config service on a
# secondary; Guard Dog's tak-post-start.service Wants= it, so without this it starts at
# every boot. On a single server or a container both modes do nothing, and takserver.service
# starts as it always has. The condition reads CoreConfig at every start, so infra-TAK's
# own Update, run on a member made standalone first, starts takserver.service as usual.
source /opt/tak-guarddog/_gd-tak-lib.sh 2>/dev/null || exit 0
type gd_cluster_mode >/dev/null 2>&1 || exit 0

if [ "${1:-}" = condition ]; then
  gd_cluster_mode && exit 1
  exit 0
fi

DRAIN_FLAG=/run/takguard/drain
gd_cluster_mode || exit 0

case "${1:-}" in
  stop)
    [ "$(systemctl is-system-running 2>/dev/null)" = stopping ] || exit 0
    set -- drain ;;
esac
case "${1:-}" in
  drain)
    mkdir -p "${DRAIN_FLAG%/*}" && touch "$DRAIN_FLAG"
    # tak-health keeps an answer 3 s; HAProxy marks a server down after 2 failed checks 2 s
    # apart (the deployment's lb), so 10 s covers both with room to spare.
    _s=${2:-10}; case "$_s" in ''|*[!0-9]*) _s=10 ;; esac
    sleep "$_s"
    exit 0 ;;
  undrain)
    rm -f "$DRAIN_FLAG"
    exit 0 ;;
esac

rm -f "$DRAIN_FLAG"     # started again after a planned stop without a reboot
# shellcheck disable=SC2086
gd_cluster_start $GD_CLUSTER_COMPONENTS
