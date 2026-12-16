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
    use Text::ParseWords;
    my ($n, $buf, $start) = (0, "", 0);
    while (my $l = <>) {
      $n++; chomp $l; $start ||= $n;
      if ($l =~ s/\\\s*$//) { $buf .= "$l "; next }
      $buf .= $l; my $c = $buf; $buf = ""; my $at = $start; $start = 0;
      $c =~ s/\t/ /g; next if $c =~ /^\s*#/;
      # every command of the line, split at ; && || | $( and ` but only where the shell would: nothing splits inside single quotes,
      # and inside double quotes only a command substitution does
      my (@cmds, $cur, $q) = ((), "", "");
      my @ch = split //, $c;
      for (my $i = 0; $i <= $#ch; $i++) {
        my $ch = $ch[$i]; my $nx = $i < $#ch ? $ch[$i + 1] : "";
        if ($ch eq "\\" && $q ne "\x27") { $cur .= $ch . $nx; $i++; next }
        if ($q eq "") { if ($ch eq "\x27" || $ch eq "\"") { $q = $ch } }
        elsif ($ch eq $q) { $q = "" }
        my $sub = ($ch eq "\x60" && $q ne "\x27") || ($ch eq "\$" && $nx eq "(" && $q ne "\x27");
        my $sep = $q eq "" && ($ch eq ";" || $ch eq "|" || ($ch eq "&" && $nx eq "&"));
        if ($sub || $sep) { push @cmds, $cur; $cur = ""; $i++ if ($sub && $ch eq "\$") || ($sep && $nx eq $ch); next }
        $cur .= $ch;
      }
      push @cmds, $cur;
      for my $cmd (@cmds) {
        next unless $cmd =~ /(?:^|[\s\/])(?:dc|compose|pipeshub-compose\.sh)(?=\s)(?:\s+-\S+(?:\s+\S+)?)*?\s+exec(?=\s)(.*)$/;
        my $rest = $1; $rest =~ s/\s#.*$//;   # a trailing comment names no container
        # exec options come before the service: skip them (and the values of -u -e -w --index), the first word left is the service
        my ($index, $svc, @w) = (0, "", shellwords($rest));   # quote-aware, nothing is evaluated
        while (@w) {
          my $w = shift @w;
          # index 0 selects no replica in Compose, so only an integer above 0 names the stack
          if ($w =~ /^--index(?:=(.*))?$/) { my $v = defined $1 ? $1 : shift @w; $index = 1 if defined $v && $v =~ /^[1-9][0-9]*$/; next }
          if ($w =~ /^(?:-[uew]|--user|--env|--workdir)$/) { shift @w; next }
          next if $w =~ /^-/;
          $svc = $w; last;
        }
        next if $index || $svc eq "postgres";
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
caught "-u postgres before the service"  'dc exec -T -u postgres pg-backup pgbackrest check'
caught "--user postgres before the service" 'dc exec --user postgres pg-backup pgbackrest check'
caught "-e and -w values before the service" 'dc exec -e A=postgres -w /tmp pg-backup true'
caught "--index in a comment after it"   'dc exec -T pg-backup pgbackrest check # TODO: add --index 1'
caught "--index in the command's own arguments" "dc exec -T pg-backup sh -c 'echo --index'"
passed "--index=1 form"                  'dc exec --index=1 pg-backup true'
passed "-u with the postgres service"    'dc exec -u root postgres true'
caught "-e with a quoted value holding the service name" "dc exec -e 'PGAPPNAME=backup postgres' pg-backup pgbackrest check"
caught "-e with a double-quoted value holding the service name" 'dc exec -e "PGAPPNAME=backup postgres" pg-backup pgbackrest check'
caught "--index 0 (the same as none)" 'dc exec --index 0 pg-backup true'
caught "--index=0 (the same as none)" 'dc exec --index=0 pg-backup true'
passed "--index=2"                       'dc exec --index=2 pg-backup true'
passed "-e with a quoted value, postgres service" "dc exec -e 'A=b c' postgres true"
passed "a quoted semicolon in the postgres command" "dc exec -T postgres psql -c 'select 1;'"
passed "a quoted pipe in the postgres command" 'dc exec -T postgres sh -c "a | b"'
caught "after a real semicolon, with a quoted one before it" "echo 'a;b'; dc exec -T pg-backup true"
caught "after a real pipe, with a quoted one before it" 'echo "a|b" | dc exec -T pg-backup cat'
caught "inside a double-quoted command substitution" 'x="$(dc exec -T pg-backup pgbackrest info)"'
passed "--index 1"                  'dc exec -T --index 1 pg-backup true'
passed "the postgres service"       'scripts/pipeshub-compose.sh exec -T postgres psql -U postgres'
passed "docker exec by name"        '$DOCKER exec -i "$proj-pg-backup-1" pgbackrest check'
passed "a comment"                  '# dc exec -T pg-backup pgbackrest check'
exit "$fail"
