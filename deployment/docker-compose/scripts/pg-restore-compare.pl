# Run by pg-restore.sh in a one-off pg-restore-copy container (program given with -e, `docker compose config --format json pg-backup
# pg-restore-copy` on stdin) before anything is restored:
#   perl -e <this file>
# pg-restore-copy extends pg-backup inside docker-compose.postgres-backup.yml, so a Compose file of the operator's that changes pg-backup
# (the repository's path, a mounted credential file, a PGBACKREST_* variable, a wrapper entrypoint) changes nothing for the restore. The
# restore would then read another repository than the scheduler writes, and finish "successfully" with an older backup. This exits 10,
# naming what differs (never a value: the environment holds the repository's credentials), when the two resolved service definitions
# differ. EVERY key is compared except the ignore list below, so a key nobody thought of still refuses (fail closed). Any other non-zero
# exit (a missing perl module, a die) is "the check could not run": pg-restore.sh says so and exits 5.
use strict;
use warnings;
use JSON::PP;

my $cfg = decode_json(join "", <STDIN>);
my ($sched, $copy) = map { $cfg->{services}{$_} or die "pg-restore: the compose project has no $_ service\n" } qw(pg-backup pg-restore-copy);

# Not compared, each for a reason that is not "the restore does not care about this on a whim":
my %ignored = map { $_ => 1 } (
  # by design the copy differs, or never starts the scheduler's way
  qw(profiles scale depends_on ports healthcheck command restart init stop_grace_period stop_signal),
  # how the long-lived scheduler is described, supervised and capped; none of it is read by pgBackRest
  qw(labels logging annotations cap_add),
  qw(mem_limit mem_reservation memswap_limit mem_swappiness cpus cpu_shares cpu_count cpu_percent cpu_period cpu_quota cpu_rt_period
     cpu_rt_runtime cpuset pids_limit oom_kill_disable oom_score_adj blkio_config),
  # entrypoint and networks are not ignored: handled below
);
# environment names read only by the scheduler (pg-backup.sh and its metrics script), which the copy never runs. TZ is NOT here: without
# an offset in the target, TZ decides which backup set pgBackRest picks and the verdict of the reach check (pg-restore-reach.pl); where
# recovery stops is decided by the restored server's own `timezone` setting, not by TZ.
my %scheduler_only = map { $_ => 1 } qw(PG_BACKUP_FULL_DAYS PG_BACKUP_INCR_HOURS PG_BACKUP_RETRY_SECS PG_BACKUP_GAP_HOLD_DAYS
  PG_BACKUP_LOCK PG_BACKUP_LOCK_WAIT_SECS PG_BACKUP_METRICS_FILE PG_BACKUP_METRICS_PORT PG_BACKUP_OK_FILE PG_BACKUP_STATE_DIR
  PG_BACKUP_VOLUME_DIR PGBACKREST_LOG_LEVEL_CONSOLE);

# Lists compared as sets. Every other list is compared in order, so a key nobody listed is still strict: dns and dns_search are searched in
# the order given, so the same names in another order can select another host for an unqualified repository name.
my %unordered = map { $_ => 1 } qw(cap_drop security_opt tmpfs extra_hosts devices group_add secrets configs);

sub canon { return JSON::PP->new->canonical->allow_nonref->encode($_[0]) }
sub mount { my $m = shift; return join "|", map { defined $_ ? $_ : "" } @$m{qw(type source target)}, canon($m) }
sub netaliases { my $n = shift || {}; return { map { $_ => join(",", sort @{ ($n->{$_} || {})->{aliases} || [] }) } keys %$n } }
sub same { return canon($_[0]) eq canon($_[1]) }

my @diff;
# the restore steps that name no entrypoint of their own run the image's, and those that do (perl, sh, pg_controldata, the server) would
# not run a wrapper at all: a wrapper on either service would reach only some of the steps, and what it sets (a repository path,
# credentials) would be missing from the others: set it in environment: on both
push @diff, "entrypoint (the restore steps would not all run it; set what a wrapper sets in environment: on both services)"
  if defined $sched->{entrypoint} || defined $copy->{entrypoint};   # Compose writes an unset key as null

my %keys = map { $_ => 1 } keys(%$sched), keys(%$copy);
for my $k (sort keys %keys) {
  next if $ignored{$k} || $k eq 'entrypoint';
  my ($x, $y) = ($sched->{$k}, $copy->{$k});
  if ($k eq 'environment') {
    $x = { %{ $x || {} } }; $y = { %{ $y || {} } };
    delete @$x{ keys %scheduler_only }; delete @$y{ keys %scheduler_only };
    push @diff, map { "environment $_" } sort grep { exists $x->{$_} != exists $y->{$_} || !same($x->{$_}, $y->{$_}) } keys %{ { %$x, %$y } };
  } elsif ($k eq 'volumes') {
    my %mx = map { mount($_) => 1 } @{ $x || [] }; my %my = map { mount($_) => 1 } @{ $y || [] };
    push @diff, map { "volume " . (split /\|/, $_)[2] } sort grep { !$my{$_} } keys %mx;
    push @diff, map { "volume " . (split /\|/, $_)[2] } sort grep { !$mx{$_} } keys %my;
  } elsif ($k eq 'networks') {
    # the networks a service is on, with its aliases there: both decide what a name (the repository's host) resolves to. Per-network
    # addresses, priority and driver options cannot change that, so they are not compared.
    my ($nx, $ny) = (netaliases($x), netaliases($y));
    push @diff, map { "network $_" } sort grep { !exists $ny->{$_} || !exists $nx->{$_} || $nx->{$_} ne $ny->{$_} } keys %{ { %$nx, %$ny } };
  } elsif ($k eq 'deploy') {
    # only what is not the replica count or the resource limits (ignored above for the top-level spellings)
    my ($dx, $dy) = map { my %d = %{ $_ || {} }; delete @d{qw(replicas resources)}; \%d } ($x, $y);
    push @diff, "deploy" unless same($dx, $dy);
  } elsif (ref $x eq 'ARRAY' && ref $y eq 'ARRAY' && $unordered{$k}) {
    # a list whose order has no effect (the items are a set)
    my %sx = map { canon($_) => 1 } @$x; my %sy = map { canon($_) => 1 } @$y;
    push @diff, $k unless join("\0", sort keys %sx) eq join("\0", sort keys %sy);
  } else {
    push @diff, $k unless same($x, $y);   # null and absent are the same: an unset key
  }
}
my %seen; @diff = grep { !$seen{$_}++ } @diff;
exit 0 unless @diff;
print STDERR "pg-restore: pg-backup and pg-restore-copy differ in: ", join(", ", @diff), "\n",
  "pg-restore: pg-restore-copy extends pg-backup inside docker-compose.postgres-backup.yml only, so a Compose file of your own that changes\n",
  "pg-restore: pg-backup (a repository path or credential, a mount) must change pg-restore-copy the same way, or the restore would read\n",
  "pg-restore: another repository than the one backups go to; nothing was restored (postgres/README.md, \"Restore to a point in time\")\n";
exit 10;
