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

gd_cluster_mode || exit 0
# shellcheck disable=SC2086
gd_cluster_start $GD_CLUSTER_COMPONENTS
