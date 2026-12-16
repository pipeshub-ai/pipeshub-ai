#!/usr/bin/env bash
# The restore drill reaches the stack's pg-backup container by name (`bk`), never through `compose exec` on a service: its restored
# copies are one-off containers of the same service and stay up until the end of an iteration, and Compose before 2.39.3 lets
# `exec` pick one of them, so a check meant for the stack ran against a copy and failed with pgBackRest [058].
# Static, no Docker. A compose exec is any `dc`, `compose` or `pipeshub-compose.sh` call (flags such as -p or -f allowed before
# `exec`, tabs and line continuations too) that names no `--index` and not the `postgres` service. The cases at the end prove
# that each spelling is caught. Fails on the drill as it was.
set -euo pipefail
cd "$(dirname "$0")"
drill=postgres_backup_restore_test.sh
fail=0

# the offending commands in a file: continuation lines joined, comments and tabs dropped; prints "lineno: command"
offenders() {
  perl -e '
    my ($n, $buf, $start) = (0, "", 0);
    while (my $l = <>) {
      $n++; chomp $l; $start ||= $n;
      if ($l =~ s/\\\s*$//) { $buf .= "$l "; next }
      $buf .= $l; my $c = $buf; $buf = ""; my $at = $start; $start = 0;
      $c =~ s/\t/ /g; next if $c =~ /^\s*#/;
      # every command of the line (split at ; && || | and $( ), so that a later one is seen too
      for my $cmd (split /;|&&|\|\||\||\$\(|`/, $c) {
        next unless $cmd =~ /(?:^|[\s\/])(?:dc|compose|pipeshub-compose\.sh)(?=\s)(?:\s+-\S+(?:\s+\S+)?)*?\s+exec(?=\s)/;
        next if $cmd =~ /--index\b/;
        next if $cmd =~ /\sexec(?:\s+-\S+)*\s+"?postgres"?(?=\s)/;
        $cmd =~ s/^\s+//; print "$at: $cmd\n";
      }
    }' "$1"
}

n="$(offenders "$drill" | wc -l)"
if [ "$n" = 0 ]; then echo "ok   the drill has no compose exec on a service"; else echo "FAIL the drill has $n compose exec calls; use bk"; offenders "$drill" | cut -c1-140; fail=1; fi
if grep -q '^bk() { \$DOCKER exec -i "\$proj-pg-backup-1" "\$@"; }$' "$drill"; then echo "ok   bk names the stack's container"; else echo "FAIL bk is missing or does not name \$proj-pg-backup-1"; fail=1; fi

# self-test: each spelling is caught, and the safe ones are not
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
caught() { printf '%b\n' "$2" > "$tmp/f"; if [ -n "$(offenders "$tmp/f")" ]; then echo "ok   caught: $1"; else echo "FAIL not caught: $1"; fail=1; fi; }
passed() { printf '%b\n' "$2" > "$tmp/f"; if [ -z "$(offenders "$tmp/f")" ]; then echo "ok   allowed: $1"; else echo "FAIL wrongly caught: $1"; fail=1; fi; }
caught "plain"                      'dc exec -T pg-backup pgbackrest check'
caught "dc with -p"                 'dc -p "$proj" exec -T pg-backup pgbackrest check'
caught "compose with -f"            '$DOCKER compose -f x.yml exec -T pg-backup pgbackrest check'
caught "compose with two flags"     'docker compose -p p -f x.yml exec pg-backup true'
caught "pipeshub-compose.sh"        'scripts/pipeshub-compose.sh exec -T pg-backup pgbackrest check'
caught "service in a variable"      'svc=pg-backup; dc exec -T "$svc" true'
caught "a tab before exec"          'dc\texec -T pg-backup true'
caught "a line continuation"        'dc exec -T \\\n    pg-backup pgbackrest check'
caught "inside a command substitution" 'x="$(dc exec -T pg-backup pgbackrest info)"'
caught "after a pipe"               'echo x | dc exec -T pg-backup cat'
passed "--index 1"                  'dc exec -T --index 1 pg-backup true'
passed "the postgres service"       'scripts/pipeshub-compose.sh exec -T postgres psql -U postgres'
passed "docker exec by name"        '$DOCKER exec -i "$proj-pg-backup-1" pgbackrest check'
passed "a comment"                  '# dc exec -T pg-backup pgbackrest check'
exit "$fail"
