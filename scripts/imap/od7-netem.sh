#!/usr/bin/env bash
# OD-7 netem hook for `cargo xtask imap-od7-run --netem-hook`.
#
#   od7-netem.sh apply <delay_us> <port[,port...]>
#   od7-netem.sh clear
#
# `apply` delays every IPv4 packet on loopback whose source or destination port
# is one of the given cluster ports by <delay_us>. A request and its response
# each cross the delay once, so the round trip grows by twice <delay_us>; the
# OD-7 scenario passes half the emulated RTT. Client (HC/2) ports are not listed
# and stay undelayed. `apply` refuses to replace a root qdisc it did not create.
# `clear` removes only the qdisc that `apply` created.
#
# The script needs CAP_NET_ADMIN. When not run as root it uses `sudo -n`, which
# fails instead of prompting.
set -euo pipefail
IFS=$'\n\t'

DEV=lo

usage() {
  echo "usage: od7-netem.sh apply <delay_us> <port[,port...]> | clear" >&2
  exit 2
}

tc_cmd() {
  if ((EUID == 0)); then
    tc "$@"
  else
    sudo -n tc "$@"
  fi
}

ours() {
  # The root qdisc that apply installs: prio, handle 1:, four bands.
  tc qdisc show dev "$DEV" | grep -Eq '^qdisc prio 1: root .*bands 4 '
}

case "${1:-}" in
  apply)
    (($# == 3)) || usage
    delay="$2"
    ports="$3"
    [[ "$delay" =~ ^[1-9][0-9]*$ ]] || usage
    [[ "$ports" =~ ^[0-9]+(,[0-9]+)*$ ]] || usage
    root="$(tc qdisc show dev "$DEV" | head -n 1)"
    if ours; then
      tc_cmd qdisc del dev "$DEV" root
    elif [[ "$root" != *noqueue* ]]; then
      echo "od7-netem: refusing to replace existing root qdisc on $DEV: $root" >&2
      exit 1
    fi
    tc_cmd qdisc add dev "$DEV" root handle 1: prio bands 4 \
      priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1
    tc_cmd qdisc add dev "$DEV" parent 1:4 handle 40: netem delay "${delay}us"
    IFS=',' read -r -a list <<<"$ports"
    for port in "${list[@]}"; do
      ((port > 0 && port < 65536)) || usage
      tc_cmd filter add dev "$DEV" parent 1: protocol ip prio 1 u32 \
        match ip dport "$port" 0xffff flowid 1:4
      tc_cmd filter add dev "$DEV" parent 1: protocol ip prio 1 u32 \
        match ip sport "$port" 0xffff flowid 1:4
    done
    echo "od7-netem: delay ${delay}us on $DEV ports $ports"
    ;;
  clear)
    (($# == 1)) || usage
    if ours; then
      tc_cmd qdisc del dev "$DEV" root
      echo "od7-netem: cleared $DEV"
    else
      echo "od7-netem: no OD-7 qdisc on $DEV"
    fi
    ;;
  *)
    usage
    ;;
esac
