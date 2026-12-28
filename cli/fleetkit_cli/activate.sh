# Runs on the host, sent by prove.py; the host needs nothing installed first.
#
#   start <id> <toplevel> [strict]
#                           activate <toplevel> on trial, in a unit of its own
#                           that outlives this connection. A unit that failed
#                           before does not count against it, unless `strict`
#   settle <id> <seconds>   report the trial, waiting up to <seconds> for it to
#                           move on. Asked while it waits for the deployer, it
#                           confirms: a connection made after the activation is
#                           the proof that the host can still be reached.
#   recheck <id>            run the checks once more: passing, or failing and why
#   back <id> <why>         go back after all, from a trial that had ended well
#
# The trial: `switch-to-configuration test` (the boot default stays the old
# system, so a reboot also returns to it), the checks until they pass twice in
# a row, then the confirmation; only then the system becomes the profile. If a
# step fails, or no confirmation comes, the previous system is activated again
# by the host itself. If the trial is killed, ExecStopPost starts a second unit
# that does the same: not itself, because switch-to-configuration waits for every
# systemd job, and the stop of this unit is one.
#
# Every answer is one line: fleetkit:<state> <the running toplevel> <detail>
set -u
export PATH=/run/current-system/sw/bin:$PATH
RUN=/run/fleetkit PROFILE=/nix/var/nix/profiles/system
cmd=$1 id=$2
S=$RUN/$id

live() { readlink -e /run/current-system; }
say() { printf '%s %s\n' "$1" "$(printf '%s' "${2:-}" | tr -s '\n\t ' ' ' | cut -c1-600)" >"$S.tmp" && mv "$S.tmp" "$S.state"; }
state() { cut -d' ' -f1 "$S.state" 2>/dev/null; }
answer() { printf 'fleetkit:%s %s %s\n' "$(state)" "$(live)" "$(cut -s -d' ' -f2- "$S.state")"; }
settled() { case "$(state)" in healthy | unhealthy | rolled-back | rollback-failed) return 0 ;; esac; return 1; }
# A unit that crashes and is started again never becomes `failed`.
failed() { systemctl list-units --state=failed,auto-restart --plain --no-legend | cut -d' ' -f1 | sort; }
conf() { # <toplevel>: its settings, or the defaults of nixos/deploy.nix
  ROLLBACK=1 CHECK_TIMEOUT=120 CONFIRM_TIMEOUT=120
  [ -r "$1/etc/fleetkit/deploy.conf" ] && . "$1/etc/fleetkit/deploy.conf"
}
permanent() { # <toplevel>; the boot entry also when the profile has it already: an earlier deploy may have stopped between the two
  { [ "$(readlink -e $PROFILE)" = "$1" ] || nix-env -p $PROFILE --set "$1"; } && "$1/bin/switch-to-configuration" boot
}
back() { # <why>: the end of a trial that failed
  prev=$(cat "$S.prev") new=$(cat "$S.new")
  if [ "$ROLLBACK" = 0 ] || [ "$prev" = "$new" ]; then
    say unhealthy "$1"
    return
  fi
  say rolling-back "$1"
  "$prev/bin/switch-to-configuration" test >>"$S.log" 2>&1
  rc=$?
  # Made permanent only half: neither may a restart bring the new one back.
  [ "$(readlink -e $PROFILE)" != "$new" ] || permanent "$prev" >>"$S.log" 2>&1
  if [ "$(live)" = "$prev" ]; then
    say rolled-back "$1$([ $rc = 0 ] || echo "; the previous system activated with exit $rc")"
  else
    say rollback-failed "$1; the previous system did not activate (exit $rc)"
  fi
}
check() { # -> what is wrong, nothing when all is well
  new=$(cat "$S.new")
  comm -13 "$S.failed" <(failed) | sed 's/^/unit failed or keeps restarting: /'
  for c in "$new"/etc/fleetkit/checks/*; do
    [ -x "$c" ] || continue
    out=$("$c" 2>&1) || printf 'check %s failed (exit %s): %s\n' "${c##*/}" $? "$(printf '%s' "$out" | tail -n 3)"
  done
}

case $cmd in
start)
  new=$3
  mkdir -p -m 700 $RUN
  if [ -n "$(systemctl list-units --plain --no-legend 'fleetkit-activate*')" ]; then
    echo "fleetkit:busy $(live) another activation is running on this host"
    exit 0
  fi
  [ -x "$new/bin/switch-to-configuration" ] || { echo "fleetkit:absent $(live) $new is not on this host"; exit 0; }
  live >"$S.prev"
  echo "$new" >"$S.new"
  [ "${4:-}" = strict ] && : >"$S.failed" || failed >"$S.failed"
  say activating
  conf "$new"
  bash=$(readlink -e "$(command -v bash)")
  systemd-run --quiet --collect --unit=fleetkit-activate \
    --property=RuntimeMaxSec=$((900 + CHECK_TIMEOUT + CONFIRM_TIMEOUT)) \
    --property="ExecStopPost=$bash $S.sh stopped $id" "$bash" "$S.sh" trial "$id" || say unhealthy "the activation could not be started"
  answer
  ;;
trial)
  new=$(cat "$S.new")
  conf "$new"
  # A release that cannot go back must not come back after a reboot either.
  [ "$ROLLBACK" = 1 ] || permanent "$new" >>"$S.log" 2>&1
  if [ "$(live)" != "$new" ]; then
    "$new/bin/switch-to-configuration" test >"$S.log" 2>&1
    rc=$?
    [ $rc = 0 ] || { back "activation exited $rc: $(grep -v '^$' "$S.log" | tail -n 3)"; exit 0; }
  fi
  say checking
  end=$((SECONDS + CHECK_TIMEOUT)) passed=0 why=
  while :; do
    wrong=$(check)
    # What was wrong last is the reason, also when this look found nothing.
    if [ -z "$wrong" ]; then passed=$((passed + 1)); else passed=0 why=$wrong; fi
    [ $passed -lt 2 ] || break
    [ $SECONDS -lt $end ] || { back "${why:-the checks did not pass twice in time}"; exit 0; }
    sleep 3
  done
  say waiting
  end=$((SECONDS + CONFIRM_TIMEOUT))
  until [ -e "$S.confirm" ]; do
    [ $SECONDS -lt $end ] || { back "the deployer did not reach this host again"; exit 0; }
    sleep 1
  done
  permanent "$new" >>"$S.log" 2>&1 || { back "the system could not be made permanent: $(tail -n 3 "$S.log")"; exit 0; }
  say healthy
  ;;
stopped)
  settled || systemd-run --quiet --collect --no-block --unit=fleetkit-activate-back "$(readlink -e "$(command -v bash)")" "$S.sh" back "$id"
  ;;
back)
  conf "$(cat "$S.new")"
  back "${3:-the activation was stopped before it ended}"
  ;;
recheck)
  wrong=$(check | tr -s '\n\t ' ' ' | cut -c1-600)
  echo "fleetkit:$([ -z "$wrong" ] && echo passing || echo failing) $(live) $wrong"
  ;;
settle)
  [ -e "$S.state" ] || { echo "fleetkit:unknown $(live) this host knows nothing of the activation (restarted?)"; exit 0; }
  # A connection from before the activation proves nothing: it only reports,
  # and the deployer asks again on a new one.
  [ "$(state)" = waiting ] && touch "$S.confirm"
  end=$((SECONDS + $3))
  until settled || [ $SECONDS -ge $end ] || { [ "$(state)" = waiting ] && [ ! -e "$S.confirm" ]; }; do sleep 1; done
  answer
  ;;
esac
