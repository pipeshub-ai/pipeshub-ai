#!/usr/bin/env bash
# The restore drill reaches the stack's pg-backup container by name (`bk`, or `docker exec <name>`), never through `compose exec`:
# its restored copies are one-off containers of the same service and stay up until the end of an iteration, and Compose before
# 2.39.3 lets `exec` pick one of them, so a check meant for the stack ran against a copy and failed with pgBackRest [058].
# Static, no Docker, and no shell grammar, so that it fails closed. Each physical line stands alone: a line with the word `exec` and
# any of the words `dc`, `compose`, `docker-compose` or `pipeshub-compose.sh` is an offence, quoted or not, comment or not. So is a
# line holding only `exec` after a line that ends in a backslash and holds one of those words. The one exemption is an inline
# `# exec-target-ok: <reason>` on the same line, with a reason that is not empty. The cases at the end prove the rule.
set -euo pipefail
cd "$(dirname "$0")"
drill=postgres_backup_restore_test.sh
fail=0

# the offending lines of a file: prints "lineno: text"
offenders() {
  perl -e '
    my $open = 0;   # the previous line ended in a backslash and held a compose word
    while (my $l = <>) {
      chomp $l; (my $c = $l) =~ s/\t/ /g;
      my $word = $c =~ /\b(?:dc|compose|docker-compose|pipeshub-compose\.sh)\b/;
      my $exec = $c =~ /\bexec\b/;
      my $hit = ($exec && $word) || ($open && $c =~ /^\s*exec\b/);
      $open = $word && $c =~ /\\\s*$/;
      next unless $hit;
      next if $c =~ /#\s*exec-target-ok:\s*\S/;
      $c =~ s/^\s+//; print "$.: $c\n";
    }' "$1"
}

n="$(offenders "$drill" | wc -l)"
if [ "$n" = 0 ]; then echo "ok   the drill has no unmarked compose exec"; else echo "FAIL the drill has $n compose exec lines; use bk, or mark one with '# exec-target-ok: <reason>'"; offenders "$drill" | cut -c1-140; fail=1; fi
if grep -q '^bk() { \$DOCKER exec -i "\$proj-pg-backup-1" "\$@"; }$' "$drill"; then echo "ok   bk names the stack's container"; else echo "FAIL bk is missing or does not name \$proj-pg-backup-1"; fail=1; fi

# self-test: every spelling is caught, a marked line with a reason is allowed
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
caught() { printf '%b\n' "$2" > "$tmp/f"; if [ -n "$(offenders "$tmp/f")" ]; then echo "ok   caught: $1"; else echo "FAIL not caught: $1"; fail=1; fi; }
passed() { printf '%b\n' "$2" > "$tmp/f"; if [ -z "$(offenders "$tmp/f")" ]; then echo "ok   allowed: $1"; else echo "FAIL wrongly caught: $1"; fail=1; fi; }
caught "plain"                       'dc exec -T pg-backup pgbackrest check'
caught "dc with -p"                  'dc -p "$proj" exec -T pg-backup pgbackrest check'
caught "compose with -f"             '$DOCKER compose -f x.yml exec -T pg-backup pgbackrest check'
caught "compose with two flags"      'docker compose -p p -f x.yml exec pg-backup true'
caught "pipeshub-compose.sh"         'scripts/pipeshub-compose.sh exec -T pg-backup pgbackrest check'
caught "service in a variable"       'svc=pg-backup; dc exec -T "$svc" true'
caught "a tab before exec"           'dc\texec -T pg-backup true'
caught "a line continuation"         'dc exec -T \\\n    pg-backup pgbackrest check'
caught "inside a command substitution" 'x="$(dc exec -T pg-backup pgbackrest info)"'
caught "after a pipe"                'echo x | dc exec -T pg-backup cat'
caught "-u postgres before the service" 'dc exec -T -u postgres pg-backup pgbackrest check'
caught "--user postgres before the service" 'dc exec --user postgres pg-backup pgbackrest check'
caught "-e and -w values"            'dc exec -e A=postgres -w /tmp pg-backup true'
caught "--index in a trailing comment" 'dc exec -T pg-backup pgbackrest check # TODO: add --index 1'
caught "--index in the command arguments" "dc exec -T pg-backup sh -c 'echo --index'"
caught "-e with a quoted value holding the service name" "dc exec -e 'PGAPPNAME=backup postgres' pg-backup pgbackrest check"
caught "-e with a double-quoted value" 'dc exec -e "PGAPPNAME=backup postgres" pg-backup pgbackrest check'
caught "--index 0"                   'dc exec --index 0 pg-backup true'
caught "--index=0"                   'dc exec --index=0 pg-backup true'
caught "--index 1 without a marker"  'dc exec -T --index 1 pg-backup true'
caught "the postgres service without a marker" 'scripts/pipeshub-compose.sh exec -T postgres psql -U postgres'
caught "after a real semicolon, a quoted one before it" "echo 'a;b'; dc exec -T pg-backup true"
caught "after a real pipe, a quoted one before it" 'echo "a|b" | dc exec -T pg-backup cat'
caught "after a semicolon inside a double-quoted substitution" 'x="$(true;dc exec -T pg-backup true)"'
caught "inside a backtick substitution in double quotes" 'x="`dc exec -T pg-backup true`"'
caught "a substitution that runs the postgres service" 'x="$(dc exec -T postgres true)"'
caught "a marker with no reason"     'dc exec -T postgres true  # exec-target-ok:'
caught "a marker with a blank reason" 'dc exec -T postgres true  # exec-target-ok:   '
passed "a marker with a reason"      'dc exec -T postgres true  # exec-target-ok: the postgres service has no one-off copies'
passed "a marker on the line that holds exec" 'dc \\\n  exec -T --index 1 pg-backup true  # exec-target-ok: --index 1 is the stack container'
passed "docker exec by name"         '$DOCKER exec -i "$proj-pg-backup-1" pgbackrest check'
passed "bk"                          'bk pgbackrest check'
caught "a comment ending in a backslash, then a real exec" '# note \\\ndc exec -T pg-backup true'
caught "a quoted command name"        '"dc" exec -T pg-backup true'
caught "a quoted option value with a space" 'dc -f "my compose.yml" exec -T pg-backup true'
caught "docker-compose"               'docker-compose exec -T pg-backup true'
caught "exec on the line after the command and a backslash" 'dc \\\n  exec -T pg-backup true'
caught "a comment that names the form" '# never use dc exec pg-backup'
passed "a comment with a marker"      '# never use dc exec pg-backup  # exec-target-ok: names the form to avoid'
passed "a comment ending in a backslash, no exec after it" '# note \\\nbk true'
exit "$fail"
