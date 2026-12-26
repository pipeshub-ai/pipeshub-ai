#!/usr/bin/perl
# Run by pg-restore.sh in a one-off pg-restore-copy container (program on stdin) before anything is restored:
#   perl - time|lsn <target> [<backup label>] [<timeline>]
# Exits 4, naming the latest reachable point and the backup to restore it from, when the WAL in the pgBackRest repository cannot carry
# recovery from the backup pgBackRest would pick to the target. Recovery "will shut down with a fatal error" when "archive recovery
# ends before the target is reached" (https://www.postgresql.org/docs/17/runtime-config-wal.html, recovery_target_action), and with
# restart: always the server would crash-loop. Exits 0 when the target is reachable, and also when it cannot tell (with a warning), so
# pgBackRest and PostgreSQL report what this does not cover.
#
# Everything is read from the repository itself, with the commands that work on every repository type and decrypt
# (https://pgbackrest.org/command.html): `info` for the backups and their WAL range ("archive start/stop"), `repo-ls --recurse` for the
# archived segments and timeline history files, `repo-get` for the content of one (compressed as archived, so it is decompressed here).
# archive-get would decompress too, but it reads pg_control from the data directory, which an empty volume after a lost machine lacks.
use strict;
use warnings;
use JSON::PP;
use Time::Local qw(timegm timelocal);
use File::Temp qw(tempdir);
use POSIX qw(strftime floor);

my ($type, $target, $set, $tline) = @ARGV;
my $stanza = $ENV{PGBACKREST_STANZA} or die "pg-restore: PGBACKREST_STANZA is not set\n";
my $tmp = tempdir(CLEANUP => 1);
sub cantell { print STDERR "pg-restore: warning: $_[0]; restoring without checking that the target is reachable\n"; exit 0; }

sub out {   # stdout of a command (no shell; stderr discarded), or undef when it fails; a leading 1 keeps the output of a failed one
  my $any = $_[0] eq '1' ? shift : 0;
  my $pid = open(my $fh, '-|') // return undef;
  if (!$pid) { open(STDERR, '>', '/dev/null'); exec { $_[0] } @_; exit 127; }
  binmode $fh; local $/; my $o = <$fh>;
  close $fh or $any or return undef;
  return $o // '';
}

# pgBackRest's own time format for --target (src/command/restore/select.c.inc: "YYYY-MM-DD HH:MM:SS with optional msec and optional
# timezone (+/- HH or HHMM or HH:MM) - if timezone is omitted, local time is assumed")
sub epoch {
  my ($s) = @_;
  $s =~ /^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d):(\d\d)(\.\d+)?\s*(?:(Z|UTC|GMT)|([+-])(\d\d)(?::?(\d\d))?)?$/ or return undef;
  my @t = ($6, $5, $4, $3, $2 - 1, $1);
  my $frac = $7 // 0;
  return timelocal(@t) + $frac unless defined $8 || defined $9;
  my $off = defined $9 ? ($9 eq '-' ? -1 : 1) * ($10 * 3600 + ($11 // 0) * 60) : 0;
  return timegm(@t) - $off + $frac;
}
sub utc { my ($e) = @_; my $s = floor($e); return strftime('%Y-%m-%d %H:%M:%S', gmtime $s) . sprintf('.%06d+00', ($e - $s) * 1e6); }
sub lsn { my ($h, $l) = $_[0] =~ m{^([0-9A-Fa-f]+)/([0-9A-Fa-f]+)$} or return undef; return hex($h) * 2**32 + hex($l); }

my $want;
if ($type eq 'time') { $want = epoch($target) // exit 0; }   # pgBackRest names a format it rejects itself
else { $want = lsn($target) // exit 0; }

my $info = out(qw(pgbackrest --log-level-console=warn --output=json info)) // cantell('pgbackrest info failed');
my ($st) = grep { $_->{name} eq $stanza } @{ decode_json($info) };
$st or cantell("the repository has no stanza $stanza");
my @repos = sort { $a <=> $b } map { $_->{key} } @{ $st->{repo} || [] };
my @backups = sort { $a->{timestamp}{stop} <=> $b->{timestamp}{stop} } @{ $st->{backup} || [] };

# The backup pgBackRest picks (select.c.inc): the given set; else, repository by repository, the newest one whose stop time is before the
# target time, or whose stop LSN is at or before the target LSN. None: pgBackRest says so itself.
my $bk;
if (defined $set && $set ne '') { ($bk) = grep { $_->{label} eq $set } @backups; }
else {
  for my $r (@repos) {
    ($bk) = reverse grep {
      $_->{database}{'repo-key'} == $r
        && ($type eq 'time' ? $_->{timestamp}{stop} < int($want) : defined $_->{lsn}{stop} && lsn($_->{lsn}{stop}) <= $want)
    } @backups;
    last if $bk;
  }
}
exit 0 unless $bk && $bk->{archive}{stop};
my $repo = $bk->{database}{'repo-key'};
my ($arch) = grep { $_->{database}{id} == $bk->{database}{id} && $_->{database}{'repo-key'} == $repo } @{ $st->{archive} || [] };
$arch or cantell("no archive is listed for backup $bk->{label}");
my $dir = "archive/$stanza/$arch->{id}";

# Every archived segment and history file, from every repository: archive-get falls back to the next repository for a missing segment
my (%seg, %hist);   # $seg{segment number}{timeline} = [repo, path]; $hist{timeline} = [repo, path]
for my $r (@repos) {
  my $ls = out('pgbackrest', '--log-level-console=warn', "--repo=$r", '--output=json', '--recurse', 'repo-ls', $dir)
    // cantell("could not list the archive of repository $r, so a segment missing from it cannot be told from one not read");
  for my $p (keys %{ decode_json($ls) }) {
    my $f = (split m{/}, $p)[-1];
    if ($f =~ /^([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})-[0-9a-f]{40}(?:\.\w+)?$/) {   # not .partial or .backup
      $seg{"$2$3"}{hex $1} //= [$r, "$dir/$p"];
    } elsif ($f =~ /^([0-9A-F]{8})\.history(?:\.\w+)?$/) { $hist{hex $1} //= [$r, "$dir/$p"]; }
  }
}

sub fetch {   # [repo, path] -> a local copy, decompressed, named $name
  my ($at, $name) = @_;
  my $raw = out('pgbackrest', '--log-level-console=warn', "--repo=$at->[0]", 'repo-get', $at->[1]) // cantell("could not read $at->[1]");
  my %tool = (gz => 'gzip', zst => 'zstd', lz4 => 'lz4', bz2 => 'bzip2');
  my ($ext) = $at->[1] =~ /\.(gz|zst|lz4|bz2)$/;
  open(my $fh, '>', "$tmp/raw") or die $!; binmode $fh; print $fh $raw; close $fh;
  my $data = $ext ? out($tool{$ext}, '-dc', "$tmp/raw") // cantell("could not decompress $at->[1] with $tool{$ext}") : $raw;
  open($fh, '>', "$tmp/$name") or die $!; binmode $fh; print $fh $data; close $fh;
  return length $data;
}

# segment numbers: <log><seg> over a segment size read from the backup's own last segment
my $stop = $bk->{archive}{stop};
my $btl = hex substr($stop, 0, 8);
my $at = $seg{ substr($stop, 8) }{$btl} or do {
  print STDERR "pg-restore: the repository lacks WAL segment $stop, which backup $bk->{label} needs to be consistent; nothing was restored\n";
  exit 4;
};
my $segsize = fetch($at, $stop) or cantell("WAL segment $stop is empty");
my $per = 2**32 / $segsize;
sub num { my ($k) = @_; return hex(substr($k, 0, 8)) * $per + hex(substr($k, 8, 8)); }
sub key { my ($n) = @_; return sprintf('%08X%08X', floor($n / $per), $n % $per); }

# Recovery follows the given timeline, else the newest (recovery_target_timeline 'latest'), through its history file: lines of "<parent
# timeline> <switch LSN> <reason>" (https://www.postgresql.org/docs/17/continuous-archiving.html, 25.3.6). A segment is read from the
# newest timeline of that history that had begun by then and has it, and never again from an older one than the segment before
# ("don't bother looking at too-old TLIs", XLogFileReadAnyTLI in xlogrecovery.c). What an older timeline wrote after the switch is not
# part of the history, so its segments count only up to there.
my $inf = 9**9**9;
my $last = $tline || (sort { $b <=> $a } ($btl, keys %hist))[0];
exit 0 unless $last == $btl || $hist{$last};   # pgBackRest refuses a timeline it has no history of itself
my @chain = ([$last, 0, $inf]);   # [timeline, its first segment number, the LSN it ends at], newest first
if ($last != $btl && fetch($hist{$last}, 'history')) {
  open(my $fh, '<', "$tmp/history") or die $!;
  my @sw = map { /^\s*(\d+)\s+([0-9A-Fa-f]+\/[0-9A-Fa-f]+)/ ? [$1, lsn($2)] : () } <$fh>;
  $chain[0][1] = floor($sw[-1][1] / $segsize) if @sw;
  push @chain, [$sw[$_][0], $_ ? floor($sw[$_ - 1][1] / $segsize) : 0, $sw[$_][1]] for reverse 0 .. $#sw;
}
my $first = num(substr($stop, 8));
my ($end, %path) = ($first);   # $path{segment number} = [[repo, path], chain entry]: what recovery reads, up to $end
for (my ($n, $tl) = ($first, 0);; $n++) {
  my ($c) = grep { $_->[0] >= $tl && $_->[1] <= $n && $n * $segsize < $_->[2] && $seg{ key($n) }{ $_->[0] } } @chain or last;
  $path{$n} = [$seg{ key($n) }{ $c->[0] }, $c];
  ($end, $tl) = ($n, $c->[0]);
}
exit 0 unless $path{$first};   # the backup is not part of that history: pgBackRest refuses it itself

# pg_waldump of one segment, by default the one recovery reads: the LSN of its last record, then [LSN, time] of each commit or abort (the
# records a time target stops at)
sub walinfo {
  my ($n, $at) = @_;
  my ($f, $c) = @{ $at || $path{$n} };
  my $name = sprintf('%08X', $c->[0]) . key($n);
  fetch($f, $name);
  # it ends each segment with an error (the next one is not there): the output counts, not the status
  my $o = out(1, 'pg_waldump', "$tmp/$name") // '';
  unlink "$tmp/$name";
  my ($rec, @commits);
  for (split /\n/, $o) {
    if (/\blsn: ([0-9A-F]+\/[0-9A-F]+)/) { last if lsn($1) >= $c->[2]; $rec = $1; }
    if (/desc: (?:COMMIT|ABORT)(?:_PREPARED)? (?:\d+: )?(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?) (\S+)/) {
      my ($when, $zone) = ($1, $2);
      push @commits, [lsn($rec), epoch($when . ($zone =~ /^(UTC|GMT)$/ ? '+00' : ''))];
    }
  }
  return ($rec, @commits);
}
# the time of the first commit at or after an LSN in the given segments ([segment number, walinfo's second argument], in order)
sub since {
  my ($from, @segs) = @_;
  for (@segs) {
    my (undef, @commits) = walinfo(@$_);
    for (@commits) { return $_->[1] if $_->[0] >= $from; }
  }
  return;
}
sub segname { my ($n) = @_; my ($c) = $path{$n} ? $path{$n}[1] : grep { $_->[1] <= $n } @chain; return sprintf('%08X', $c->[0]) . key($n); }
my ($rec, @commits) = walinfo($end);
my $commit = @commits ? $commits[-1][1] : undef;
defined $rec or cantell('pg_waldump could not read WAL segment ' . segname($end));
# recovery to an LSN stops at the first record at or after it ("record->ReadRecPtr >= recoveryTargetLSN", recoveryStopsAfter in
# src/backend/access/transam/xlogrecovery.c, with recovery_target_inclusive on, the default): no commit is needed
exit 0 if $type eq 'lsn' && lsn($rec) >= $want;
# back to the backup's own last segment, or 64 segments at most: commits after its end in none of them means none in reach at all
my $n = $end;
for (; !defined $commit && $n > $first && $n > $end - 64; $n--) { (undef, @commits) = walinfo($n - 1); $commit = $commits[-1][1] if @commits; }
my $none = !defined $commit && $n == $first;

# What the older timelines wrote after a switch: an in-place restore leaves it in the repository, and a target may mean it
my $older;   # the newest older timeline that goes on after its switch, up to the target for an LSN
for my $i (1 .. $#chain) {
  my ($tl, undef, $switch) = @{ $chain[$i] };
  last if $tl < $btl;
  my @own = map { [$_, [$seg{ key($_) }{$tl}, [$tl, 0, $inf]]] } sort { $a <=> $b }
    grep { ($_ + 1) * $segsize > $switch } map { num($_) } grep { $seg{$_}{$tl} } keys %seg;
  if ($type eq 'lsn') { $older //= $tl if $want >= $switch && grep { $_->[0] == floor($want / $segsize) } @own; next; }
  my $was = since($switch, @own) // next;
  $older //= $tl;
  # recovery stops at the first commit later than the target. Before the new timeline's first commit that is the state at the switch,
  # although the older timeline had committed more by then: not what was there at that time
  next if $was > $want;
  my $new = since($switch, map { [$_] } grep { ($_ + 1) * $segsize > $switch } sort { $a <=> $b } keys %path) // next;
  next if $new <= $want;
  print STDERR "pg-restore: the target $target lies between an earlier restore and the first commit after it: timeline $chain[$i - 1][0], which that",
    " restore started, has its first commit at ", utc($new), ", and recovery along it would give the older state the restore went back to.",
    " Nothing was restored.\n",
    "pg-restore: for the state at the target time, before that restore, follow the older history: add --timeline $tl --set $bk->{label}\n";
  exit 4;
}

if ($type eq 'time') {
  cantell('no commit was found in the last 64 WAL segments the backup reaches') unless defined $commit || $none;
  # recovery to a time stops only at a commit or abort later than it: "stopsHere = (recordXtime > recoveryTargetTime)" with
  # recovery_target_inclusive on (recoveryStopsBefore, xlogrecovery.c), so a commit exactly at the target does not stop it
  exit 0 if defined $commit && $commit > $want;
}

print STDERR "pg-restore: the target $target cannot be reached: from backup $bk->{label}, the repository's WAL runs without a break only",
  " to segment ", segname($end), " (record $rec); segment ", segname($end + 1), " is not in the repository (WAL dropped there, or not archived yet).",
  " Recovery would end before the target and the server would stop. Nothing was restored.\n";
print STDERR "pg-restore: the latest reachable point from that backup is ",
  (defined $commit ? "its last commit, at " . utc($commit) : $none ? "the end of the backup itself (no commit after it is archived)"
   : "record $rec (no commit found near it)"),
  ": restore it with: scripts/pg-restore.sh latest --set $bk->{label}", ($tline ? " --timeline $tline" : ''), "\n";
print STDERR "pg-restore: this followed timeline $last, which an earlier restore started; what timeline $older wrote after that is still in",
  " the repository: for a target there, add --timeline $older --set $bk->{label}\n" if $older;
my ($after) = grep {
  my ($tl, $from) = (hex substr($_->{archive}{start}, 0, 8), num(substr($_->{archive}{start}, 8)));
  $_->{database}{'repo-key'} == $repo && $from > $end && grep { $_->[0] == $tl && $_->[1] <= $from && $from * $segsize < $_->[2] } @chain;
} @backups;
print STDERR "pg-restore: backup $after->{label} begins after that point (it stopped at ", utc($after->{timestamp}{stop}),
  "): a target after that time is reached from it\n" if $after;
exit 4;
