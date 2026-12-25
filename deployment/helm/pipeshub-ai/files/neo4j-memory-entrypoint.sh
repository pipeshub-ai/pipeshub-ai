#!/bin/sh
# Entrypoint wrapper for the Neo4j container (Compose and Helm). It reads the memory limit the container really has, derives
# the heap, page cache, direct memory and transaction pool from it, then runs the image's own entrypoint.
#
# The arithmetic is the same as backend/python/tests/support/store_memory/budget.py (the typed, property-tested
# reference); tests/unit/services/graph_db/store_memory/test_wrapper_parity.py runs both over the same inputs. Sizes are MiB.
#
# A size the operator sets (NEO4J_server_memory_heap_initial__size, ..._heap_max__size, ..._pagecache_size, the dbms_memory
# names of Neo4j 4, a -XX:MaxDirectMemorySize in NEO4J_server_jvm_additional, and the transaction pool
# NEO4J_dbms_memory_transaction_total_max) is kept; the rest is derived from
# what remains. A container too small for Neo4j, or a Kubernetes pod with no limit, stops here with the reason.
#
# NEO4J_MEMORY_SHARE (default 0.25): the share of the host's memory used when the container has no limit and this is not
# Kubernetes. PIPESHUB_NEO4J_MEMORY_DRY_RUN=1 prints the settings and exits (tests). PIPESHUB_CGROUP_ROOT,
# PIPESHUB_MEMINFO and PIPESHUB_NPROC point the probe at fake files and a CPU count (tests).
set -eu

# The constants of budget.py.
JVM_BASE=120 CODE_CACHE=192 METASPACE=256 GC_PERCENT=5 THREAD_NATIVE=4 GC_THREADS_MAX=8 COMPILER_THREADS_MAX=4 FREE_PERCENT=10
DIRECT_PERCENT=5 DIRECT_MIN=64 DIRECT_MAX=512
HEAP_PERCENT=50 HEAP_CEILING=31744 HEAP_FLOOR=1280
CACHE_FLOOR=64 TX_PERCENT=30 TX_CAP_DIVISOR=2 TX_POOL_MIN=10
UNLIMITED_FLOOR=4611686018427387904  # a cgroup limit at or above 2^62 is "no limit"
# A Neo4j size: at most 12 digits (so no product below can wrap 64 bits) and an optional unit: k, m, g or t in either case,
# optionally followed by iB or B, or B alone. Same pattern as budget.py SIZE_PATTERN and the Helm chart's neo4jSizePattern.
SIZE_PATTERN='^[0-9]{1,12}((\.[0-9]{1,6})?[kKmMgGtT]([iI]?[bB])?|[bB])?$'
# NEO4J_MEMORY_SHARE: 0 < share <= 1 written as a decimal.
SHARE_PATTERN='^(1(\.0+)?|0?\.[0-9]+|0\.?)$'

MAX_SIZE_MIB=1073741824
die() { echo "neo4j memory: $*" >&2; exit 1; }

# size_mib TEXT [zero_ok]: a Neo4j size ("2G", "1536m", "1.5g", "2GiB", plain bytes) in whole MiB, rounded down. With zero_ok a zero size is 0 (Neo4j's "no limit"
# for the two transaction-memory settings); otherwise a size below 1 MiB is refused.
NL='
'
bad_size() { die "cannot read the memory size '$1': use digits and k, m, g or t, optionally with iB or B (2g, 1536m, 2GiB)"; }
size_mib() {
  case $1 in *"$NL"*) die "cannot read the memory size '$1': it has a line break" ;; esac
  printf %s "$1" | grep -E "$SIZE_PATTERN" >/dev/null || bad_size "$1"
  s=$(printf %s "$1" | tr 'A-Z' 'a-z')
  s=${s%b}; s=${s%i}
  unit=${s##*[0-9]}
  n=${s%"$unit"}
  ip=${n%%.*} frac=
  case $n in *.*) frac=${n#*.} ;; esac
  # BSD grep (macOS) drops the {1,12} and {1,6} bounds of SIZE_PATTERN inside its optional unit group, so 17 digits or a 7-digit
  # fraction pass it and then wrap 64 bits below: the lengths are checked here too.
  [ ${#ip} -le 12 ] && [ ${#frac} -le 6 ] || bad_size "$1"
  while [ ${#ip} -gt 1 ] && [ "${ip#0}" != "$ip" ]; do ip=${ip#0}; done  # 010 is ten, not octal eight
  fnum=$frac
  while [ ${#fnum} -gt 1 ] && [ "${fnum#0}" != "$fnum" ]; do fnum=${fnum#0}; done
  [ -n "$fnum" ] || fnum=0
  fden=1; i=0; while [ $i -lt ${#frac} ]; do fden=$((fden * 10)); i=$((i + 1)); done
  # whole MiB, exact: the fraction is at most 6 digits, so fnum * unit stays far below 2^63
  case $unit in
    '') m=$((ip / 1048576)) ;; k) m=$((ip / 1024)) ;; m) m=$ip ;;
    g) m=$((ip * 1024 + fnum * 1024 / fden)) ;; t) m=$((ip * 1048576 + fnum * 1048576 / fden)) ;;
  esac
  if [ "$m" -lt 1 ]; then
    [ -n "${2:-}" ] && [ "$ip" = 0 ] && [ "$fnum" = 0 ] && { echo 0; return 0; }
    die "the memory size '$1' is below 1 MiB"
  fi
  # A size above a pebibyte is a typo, and it must not send the search for the smallest limit through a billion candidates.
  [ "$m" -le $MAX_SIZE_MIB ] || die "the memory size '$1' is above 1 PiB"
  echo "$m"
}

# bytes_mib DIGITS: bytes to MiB; empty when not a number or at/above 2^62 ("no limit").
bytes_mib() {
  case $1 in ''|*[!0-9]*) return 0 ;; esac
  # Compared as text of equal length: 19 digits can overflow 64 bits.
  if [ ${#1} -gt 19 ] || { [ ${#1} -eq 19 ] && [ -n "$(awk -v v="$1" -v f="$UNLIMITED_FLOOR" 'BEGIN { if (v >= f "") print 1 }')" ]; }; then return 0; fi
  echo $(($1 / 1048576))
}

# min_mib A B: the smaller of two limits in MiB, an empty one meaning "no limit".
min_mib() {
  if [ -z "$1" ]; then echo "$2"; elif [ -z "$2" ] || [ "$1" -le "$2" ]; then echo "$1"; else echo "$2"; fi
}

# env_size NAME...: the first of these environment variables that is set and not empty, as MiB; empty if none.
env_size() {
  for name in "$@"; do
    eval "v=\${$name:-}"
    [ -z "$v" ] || { size_mib "$v"; return 0; }
  done
}

cg=${PIPESHUB_CGROUP_ROOT:-/sys/fs/cgroup}
meminfo=${PIPESHUB_MEMINFO:-/proc/meminfo}
proc_cg=${PIPESHUB_PROC_CGROUP:-/proc/self/cgroup}

# probe: the limit of this container's own cgroup. LIMIT is MiB, empty = unlimited; KNOWN=0 when it cannot be told.
# With a private cgroup namespace the container's cgroup is the mount's root; with the host's namespace (Docker's
# default-cgroupns-mode=host) it is the path in /proc/self/cgroup below the mount, and the smallest limit from there to the
# root counts.
limit= KNOWN=1
# read_limit FILE: the file's limit in MiB into LIMIT_READ (empty = "no limit"), read ONCE; non-zero when it exists and cannot be read.
read_limit() {
  [ -e "$1" ] || { LIMIT_READ=; return 2; }                       # no such file: the group has no limit of its own (the caller says what that means)
  txt=$(tr -d ' \n' < "$1" 2>/dev/null) || return 1                # there and unreadable: an unknown limit
  LIMIT_READ=$(bytes_mib "$txt")
}
# walk_limits DIR TOP: the smallest limit from DIR up to TOP (TOP included when $3 is 1); KNOWN=0 when a limit file there cannot be read.
walk_limits() {
  wdir=$1
  while :; do
    if [ "$wdir" != "$2" ] || [ "${3:-0}" = 1 ]; then
      read_limit "$wdir/memory.max" && rc=0 || rc=$?   # (not a bare call: set -e would stop the wrapper on the non-zero codes)
      if [ "$rc" = 0 ]; then found=1; limit=$(min_mib "$limit" "$LIMIT_READ"); elif [ "$rc" = 1 ]; then KNOWN=0; fi
    fi
    [ "$wdir" != "$2" ] && [ -n "${wdir%/*}" ] || break
    wdir=${wdir%/*}
  done
}
rel=$(sed -n 's/^0:://p' "$proc_cg" 2>/dev/null | sed -n 1p)
found=0
if [ -r "$cg/memory.max" ]; then                                   # cgroup v2, own namespace
  read_limit "$cg/memory.max" || KNOWN=0
  limit=${LIMIT_READ:-}
  # A process in a child group of that namespace (/proc/self/cgroup says 0::/child) is held by the tighter of the child's and its
  # ancestors' limits too. A path that does not resolve below the mount is NOT an unknown limit: when the mount root has its own memory.max, the
  # mount IS the container's group (a runtime that bind-mounts the container's cgroup there while /proc/self/cgroup still names the host path),
  # so the root's limit is the one that applies.
  if [ -n "$rel" ] && [ "$rel" != / ] && [ -d "$cg$rel" ]; then walk_limits "$cg$rel" "$cg" 0; fi
elif [ -r "$cg/cgroup.controllers" ] && grep -qw memory "$cg/cgroup.controllers" 2>/dev/null; then   # cgroup v2, the host's namespace (or a nested group)
  # The group must exist below the mount (a path that does not resolve would otherwise read "max" from some parent and size the store from
  # the host). It may have no memory.max of its own and inherit its ancestors'; a limit file that is there and cannot be read is unknown.
  if [ "$rel" = / ]; then walk_limits "$cg" "$cg" 1
  elif [ -d "$cg$rel" ]; then walk_limits "$cg$rel" "$cg" 1; [ "$found" = 1 ] || KNOWN=0
  else KNOWN=0; fi
elif [ -d "$cg/memory" ]; then                                     # cgroup v1
  rel=$(awk -F: '$2 ~ /(^|,)memory(,|$)/ { print $3; exit }' "$proc_cg" 2>/dev/null)
  # The container's own memory group when the host's hierarchy is visible (it resolves below the mount); else the mount's root.
  dir="$cg/memory"; [ -z "$rel" ] || [ "$rel" = / ] || ! [ -r "$cg/memory$rel/memory.limit_in_bytes" ] || dir="$cg/memory$rel"
  if [ -r "$dir/memory.limit_in_bytes" ]; then
    limit=$(bytes_mib "$(tr -d ' \n' < "$dir/memory.limit_in_bytes")")
    [ ! -r "$dir/memory.stat" ] || limit=$(min_mib "$limit" "$(bytes_mib "$(awk '$1 == "hierarchical_memory_limit" {print $2}' "$dir/memory.stat")")")
  else
    KNOWN=0
  fi
fi

# cpus: the CPUs this container may use: its quota (v2 cpu.max, v1 cpu.cfs_quota_us) rounded up, the smallest from its own group up
# to the root, never more than the CPUs the process may run on (nproc), at least 1. Same rules as container.py cpus().
quota_cpus() { # quota_cpus QUOTA PERIOD
  case $1 in ''|*[!0-9]*|0) return 0 ;; esac
  case ${2:-100000} in ''|*[!0-9]*|0) return 0 ;; esac
  echo $((($1 + ${2:-100000} - 1) / ${2:-100000}))
}
cpus=${PIPESHUB_NPROC:-$(nproc 2>/dev/null || echo 1)}
case $cpus in ''|*[!0-9]*|0) cpus=1 ;; esac
take_cpus() { [ -z "$1" ] || { [ "$1" -ge 1 ] || set -- 1; [ "$1" -ge "$cpus" ] || cpus=$1; }; }
cpu_file() { # cpu_file DIR: apply DIR/cpu.max
  [ -r "$1/cpu.max" ] || return 0
  set -- $(cat "$1/cpu.max")
  take_cpus "$(quota_cpus "${1:-}" "${2:-100000}")"
}
# cpu_walk DIR TOP: apply the cpu.max of DIR and of every ancestor up to TOP (a quota is enforced hierarchically)
cpu_walk() {
  cdir=$1
  while :; do
    cpu_file "$cdir"
    [ "$cdir" != "$2" ] && [ -n "${cdir%/*}" ] || break
    cdir=${cdir%/*}
  done
}
if [ -r "$cg/cpu.max" ] || [ -r "$cg/cgroup.controllers" ]; then
  # The process's own group when /proc/self/cgroup names one below the mount (a host namespace, or a child group), else the mount root.
  crel=$(sed -n 's/^0:://p' "$proc_cg" 2>/dev/null | sed -n 1p)
  cdir="$cg$crel"
  { [ -n "$crel" ] && [ "$crel" != / ] && [ -d "$cdir" ]; } || cdir=$cg
  cpu_walk "$cdir" "$cg"
else
  for sub in cpu "cpu,cpuacct"; do
    if [ -r "$cg/$sub/cpu.cfs_quota_us" ]; then
      crel=$(awk -F: -v want="$sub" '{ n = split($2, a, ","); m = split(want, b, ","); ok = 1; for (j = 1; j <= m; j++) { f = 0; for (i = 1; i <= n; i++) if (a[i] == b[j]) f = 1; if (!f) ok = 0 } if (ok) { print $3; exit } }' "$proc_cg" 2>/dev/null)
      cdir="$cg/$sub$crel"
      { [ -n "$crel" ] && [ "$crel" != / ] && [ -r "$cdir/cpu.cfs_quota_us" ]; } || cdir="$cg/$sub"
      while :; do
        [ ! -r "$cdir/cpu.cfs_quota_us" ] || take_cpus "$(quota_cpus "$(tr -d ' \n' < "$cdir/cpu.cfs_quota_us")" "$(tr -d ' \n' < "$cdir/cpu.cfs_period_us" 2>/dev/null)")"
        [ "$cdir" != "$cg/$sub" ] && [ -n "${cdir%/*}" ] || break
        cdir=${cdir%/*}
      done
      break
    fi
  done
fi
# The operator's own JVM flags. Neo4j appends its own -Xmx/-Xms after server.jvm.additional, so a heap flag there is silently
# ignored: refuse it like JAVA_OPTS. A flag that sets what this wrapper caps (GC and JIT threads, code cache, metaspace) is kept,
# and the reserve is computed from the operator's value, not ours. set -f: the value is split into words, and a word
# such as -XX:Foo=* must not be expanded as a file name. Any whitespace (a newline too) separates words.
o_direct= o_par= o_conc= o_comp= o_code= o_meta= jvm_seen=
[ -z "${JAVA_OPTS:-}" ] || die "JAVA_OPTS is set: Neo4j then drops its own JVM options, including the heap derived here. Put JVM flags in NEO4J_server_jvm_additional instead."
set -f
# jvm_size_mib TEXT: a size in the JVM's own syntax (digits, optionally k, m or g: no decimals, no iB), whole MiB. The wrapper forwards the text
# unchanged, and HotSpot refuses 1.5g, so a decimal here would be budgeted as 1536 MiB and then stop the JVM.
jvm_size_mib() {
  printf %s "$1" | grep -E '^[0-9]{1,12}[kKmMgG]?$' >/dev/null || die "the JVM flag value '$1' is not a size the JVM reads: use whole numbers with k, m or g (for example 256m)"
  size_mib "$1"
}
for tok in ${NEO4J_server_jvm_additional:-}; do
  # An option is a word that STARTS with the flag (after an optional server.jvm.additional=), not one that mentions it in a property's value.
  t=${tok#server.jvm.additional=}
  jvm_seen="$jvm_seen $t"   # the options as words, however they were separated (space, tab, newline), for the checks below
  case $t in
    -Xmx*|-Xms*|-XX:MaxHeapSize=*|-XX:InitialHeapSize=*|-XX:MaxRAM*) die "NEO4J_server_jvm_additional sets '$tok': Neo4j appends its own -Xmx and -Xms last, so it would be ignored. Size the heap with NEO4J_server_memory_heap_max__size and NEO4J_server_memory_heap_initial__size." ;;
    -XX:MaxDirectMemorySize=*) o_direct=$(jvm_size_mib "${t#-XX:MaxDirectMemorySize=}") ;;
    -XX:ReservedCodeCacheSize=*) o_code=$(jvm_size_mib "${t#-XX:ReservedCodeCacheSize=}") ;;
    -XX:MaxMetaspaceSize=*) o_meta=$(jvm_size_mib "${t#-XX:MaxMetaspaceSize=}") ;;
    -XX:ParallelGCThreads=*) o_par=${t#-XX:ParallelGCThreads=} ;;
    -XX:ConcGCThreads=*) o_conc=${t#-XX:ConcGCThreads=} ;;
    -XX:CICompilerCount=*) o_comp=${t#-XX:CICompilerCount=} ;;
  esac
done
set +f
# HotSpot needs at least two compiler threads while tiered compilation is on (the default); one is allowed only with -XX:-TieredCompilation.
if [ "$o_comp" = 1 ]; then
  case " $jvm_seen " in *" -XX:-TieredCompilation "*) ;; *) die "-XX:CICompilerCount=1 needs -XX:-TieredCompilation: with tiered compilation (the default) the JVM refuses to start below 2 compiler threads" ;; esac
fi
for v in "$o_par" "$o_conc" "$o_comp"; do
  case $v in ''|[1-9]|[1-9][0-9]|[1-9][0-9][0-9]) ;; *) die "a JVM thread count in NEO4J_server_jvm_additional must be a whole number from 1 to 999, got '$v'" ;; esac
done
# The JVM's threads are capped by flags, so beyond GC_THREADS_MAX CPUs nothing more is held.
par=$cpus; [ "$par" -le $GC_THREADS_MAX ] || par=$GC_THREADS_MAX
conc=$((par / 4)); [ "$conc" -ge 1 ] || conc=1
comp=$cpus; [ "$comp" -le $COMPILER_THREADS_MAX ] || comp=$COMPILER_THREADS_MAX; [ "$comp" -ge 2 ] || comp=2
[ -z "$o_par" ] || par=$o_par
[ -z "$o_conc" ] || conc=$o_conc
[ -z "$o_comp" ] || comp=$o_comp
code_cache=${o_code:-$CODE_CACHE} metaspace=${o_meta:-$METASPACE}

NOT_KNOWN_MSG="cannot tell this container's memory limit from $proc_cg and $cg (a cgroup namespace or mount this wrapper does not read): set NEO4J_server_memory_heap_max__size and NEO4J_server_memory_pagecache_size yourself"
if [ "$KNOWN" = 0 ]; then
  # Fail closed: a limit may exist. Both sizes given by the operator need no limit.
  [ -n "${NEO4J_server_memory_heap_max__size:-}${NEO4J_dbms_memory_heap_max__size:-}" ] && [ -n "${NEO4J_server_memory_pagecache_size:-}${NEO4J_dbms_memory_pagecache_size:-}" ] || die "$NOT_KNOWN_MSG"
  limit=$(awk '/^MemTotal:/ {print int($2 / 1024)}' "$meminfo" 2>/dev/null || true)
  [ -n "$limit" ] || die "$NOT_KNOWN_MSG"
  echo "neo4j memory: the container's memory limit could not be read; the sizes you set are used as given and ${limit}m (the host's memory) is used only where a number is needed. They are not checked against the container's limit." >&2
elif [ -z "$limit" ]; then
  [ -z "${KUBERNETES_SERVICE_HOST:-}" ] || die "the Neo4j pod has no memory limit: set resources.limits.memory (the store sizes its heap and page cache from it, and an unbounded pod is killed by the node under pressure)"
  host_kb=$(awk '/^MemTotal:/ {print $2}' "$meminfo" 2>/dev/null || true)
  [ -n "$host_kb" ] || die "the container has no memory limit and the host memory is unknown: set a memory limit"
  share_text=${NEO4J_MEMORY_SHARE:-0.25}
  case $share_text in *"$NL"*) die "NEO4J_MEMORY_SHARE must be above 0 and at most 1, got '$share_text'" ;; esac
  printf %s "$share_text" | grep -E "$SHARE_PATTERN" >/dev/null || die "NEO4J_MEMORY_SHARE must be above 0 and at most 1, got '$share_text'"
  # whole percent, half up, from the decimal digits (0.145 is 15; binary floating point makes it 14.499...)
  share=$(awk -v s="$share_text" 'BEGIN { n = split(s, a, "."); ip = a[1] + 0; f = substr(a[2] "000", 1, 3); p = ip * 100 + substr(f, 1, 2) + (substr(f, 3, 1) >= 5 ? 1 : 0); if (p >= 1 && p <= 100) print p }')
  [ -n "$share" ] || die "NEO4J_MEMORY_SHARE must be above 0 and at most 1, got '$share_text'"
  limit=$((host_kb / 1024 * share / 100))
  echo "neo4j memory: no container memory limit; using ${share}% of the host: ${limit}m" >&2
fi

# reserve_of / direct_of LIMIT: set R / D (no subshell: L_min below loops over every limit).
reserve_of() { R=$((JVM_BASE + code_cache + metaspace + $1 * GC_PERCENT / 100 + THREAD_NATIVE * (par + conc + comp) + $1 * FREE_PERCENT / 100)); }
direct_of() { D=$(($1 * DIRECT_PERCENT / 100)); [ "$D" -ge $DIRECT_MIN ] || D=$DIRECT_MIN; [ "$D" -le $DIRECT_MAX ] || D=$DIRECT_MAX; }
# L_min: the smallest limit whose derived heap is at least HEAP_FLOOR.
# The search starts at a lower bound that cannot exceed the answer (the terms above are floored, so each is at least its real value minus 1), not at
# the heap floor: a native-memory pin of a terabyte would otherwise walk a billion candidates before the refusal.
heap_need=$(( (HEAP_FLOOR * 100 + HEAP_PERCENT - 1) / HEAP_PERCENT ))
l_min=$(( (heap_need + JVM_BASE + code_cache + metaspace + THREAD_NATIVE * (par + conc + comp) + DIRECT_MIN - 2) * 100 / (100 - GC_PERCENT - FREE_PERCENT) - 1 ))
[ "$l_min" -ge $HEAP_FLOOR ] || l_min=$HEAP_FLOOR
while reserve_of $l_min; direct_of $l_min; [ $(( (l_min - R - D) * HEAP_PERCENT / 100 )) -lt $HEAP_FLOOR ]; do l_min=$((l_min + 1)); done
reserve_of "$limit"; direct_of "$limit"
# The smallest limit is about the heap this wrapper derives. An operator who pins the heap (and the page cache) has chosen the split: below the
# minimum that is a warning, not a refusal (a laptop's .env that lowered the limit as the old guidance said must still start).
# A pin of the heap, the page cache or direct memory changes the split the minimum is computed for, so the actual split is checked below
# (the heap and page-cache floors) instead of the default-only minimum.
o_pinned=${NEO4J_server_memory_heap_max__size:-${NEO4J_dbms_memory_heap_max__size:-${NEO4J_server_memory_pagecache_size:-${NEO4J_dbms_memory_pagecache_size:-$o_direct}}}}
[ -n "$o_pinned" ] || [ "$limit" -ge "$l_min" ] || die "${limit} MiB is too small for Neo4j: it needs at least ${l_min} MiB so that the heap is ${HEAP_FLOOR} MiB or more after ${R} MiB for native memory and ${D} MiB for direct memory. Raise the container's memory limit."

# Overrides.
o_heap=$(env_size NEO4J_server_memory_heap_max__size NEO4J_dbms_memory_heap_max__size)
o_initial=$(env_size NEO4J_server_memory_heap_initial__size NEO4J_dbms_memory_heap_initial__size)
o_cache=$(env_size NEO4J_server_memory_pagecache_size NEO4J_dbms_memory_pagecache_size)
# JAVA_OPTS REPLACES every JVM option Neo4j builds (-Xms, -Xmx, the server.jvm.additional defaults): the JVM would run on default
# ergonomics at 25 % of the container, whatever was derived. Refuse it rather than size a heap that never reaches the JVM.
[ -z "${JAVA_OPTS:-}" ] || die "JAVA_OPTS is set: Neo4j then drops its own JVM options, including the heap derived here. Put JVM flags in NEO4J_server_jvm_additional instead."

reserve=$R
direct=${o_direct:-$D}
avail=$((limit - reserve - direct))
if [ -n "$o_heap" ] && [ -n "$o_cache" ]; then heap=$o_heap cache=$o_cache
elif [ -n "$o_heap" ]; then heap=$o_heap cache=$((avail - o_heap))
elif [ -n "$o_cache" ]; then heap=$((avail - o_cache)); [ "$heap" -le $HEAP_CEILING ] || heap=$HEAP_CEILING; cache=$o_cache
else heap=$((avail * HEAP_PERCENT / 100)); [ "$heap" -le $HEAP_CEILING ] || heap=$HEAP_CEILING; cache=$((avail - heap))
fi
if [ "$heap" -lt $HEAP_FLOOR ]; then
  # A derived heap below the floor is refused (the container is too small or the page cache too big). A heap the operator pinned is theirs.
  [ -n "$o_heap" ] || die "the heap would be ${heap} MiB, below the ${HEAP_FLOOR} MiB Neo4j needs: lower the page cache or raise the memory limit"
  echo "neo4j memory: WARNING the heap is ${heap} MiB, below the ${HEAP_FLOOR} MiB this wrapper derives as the smallest that keeps garbage collection cheap; it was set by NEO4J_server_memory_heap_max__size" >&2
fi
if [ "$cache" -lt $CACHE_FLOOR ]; then
  # A derived cache below the floor is refused; one the operator pinned is theirs (Neo4j sets no minimum).
  [ -n "$o_cache" ] || die "the page cache would be ${cache} MiB, below ${CACHE_FLOOR} MiB: lower the heap or raise the memory limit"
  echo "neo4j memory: WARNING the page cache is ${cache} MiB, below the ${CACHE_FLOOR} MiB this wrapper derives as the smallest useful one; it was set by NEO4J_server_memory_pagecache_size" >&2
fi
initial=${o_initial:-$heap}
[ "$initial" -le "$heap" ] || die "the initial heap (${initial} MiB) is above the maximum heap (${heap} MiB)"
# The heap is pre-touched at start (-XX:+AlwaysPreTouch, initial = maximum): the JVM holds the initial heap, its own native memory and the direct memory
# at once, and when that is more than the limit the container is killed at start and, restarted, killed again. That is certain, not a risk: refuse it.
native=$((reserve - limit * FREE_PERCENT / 100))
[ $((initial + native + direct)) -le "$limit" ] || die "the initial heap ${initial} MiB + ${native} MiB for the JVM's native memory + ${direct} MiB of direct memory is $((initial + native + direct)) MiB, more than the ${limit} MiB limit: the container would be killed as it starts. Lower the heap (NEO4J_HEAP_INITIAL / NEO4J_HEAP_MAX) or raise the memory limit."
tx_pool=$((heap * TX_PERCENT / 100))
if [ "$KNOWN" = 1 ] && [ $((heap + cache + reserve + direct)) -gt "$limit" ]; then
  echo "neo4j memory: WARNING heap ${heap} + page cache ${cache} + native ${reserve} + direct ${direct} MiB exceed the ${limit} MiB limit: the container can be killed for memory" >&2
fi

# The settings: Neo4j 5 names; the Neo4j 4 names the operator may have set are dropped so the two never conflict.
unset NEO4J_dbms_memory_heap_initial__size NEO4J_dbms_memory_heap_max__size NEO4J_dbms_memory_pagecache_size
# The flags go in NEO4J_server_jvm_additional, one `server.jvm.additional=` line each (the image writes an environment value as a
# line, so a following line in the value is one more setting). The operator's own value stays first.
jvm_additional=${NEO4J_server_jvm_additional:-}
jvm_flags=
add_flag() { # add_flag FLAG: append it unless the operator's value has it
  # present only as a whole option (a word that starts with it), not as text inside another option's value
  case " $jvm_seen" in *" $2"*|*" ${3:-$2}"*) return ;; esac
  jvm_flags="$jvm_flags $1"
  if [ -n "$jvm_additional" ]; then jvm_additional="$jvm_additional$NL""server.jvm.additional=$1"; else jvm_additional=$1; fi
}
add_flag "-XX:MaxDirectMemorySize=${direct}m" "-XX:MaxDirectMemorySize="
add_flag "-XX:+ExitOnOutOfMemoryError" "-XX:+ExitOnOutOfMemoryError" "-XX:-ExitOnOutOfMemoryError"
add_flag "-XX:ReservedCodeCacheSize=${CODE_CACHE}m" "-XX:ReservedCodeCacheSize="
add_flag "-XX:MaxMetaspaceSize=${METASPACE}m" "-XX:MaxMetaspaceSize="
add_flag "-XX:ParallelGCThreads=${par}" "-XX:ParallelGCThreads="
add_flag "-XX:ConcGCThreads=${conc}" "-XX:ConcGCThreads="
add_flag "-XX:CICompilerCount=${comp}" "-XX:CICompilerCount="
java_opts=${jvm_flags# }

# The transaction pool is derived too, unless the operator set it (NEO4J_dbms_memory_transaction_total_max).
tx_pinned=
if [ -n "${NEO4J_dbms_memory_transaction_total_max:-}" ]; then tx_pool=$(size_mib "$NEO4J_dbms_memory_transaction_total_max" zero_ok); tx_pinned=1; fi
# Neo4j 5.26 accepts 0 (no limit) or at least 10 MiB for the global pool, and refuses to start otherwise. A pool DERIVED as 0 from a tiny pinned
# heap would mean "no limit" to Neo4j, the opposite of a bound: only a 0 the operator wrote is accepted.
{ [ -n "$tx_pinned" ] && [ "$tx_pool" -eq 0 ]; } || [ "$tx_pool" -ge $TX_POOL_MIN ] || die "the transaction pool is ${tx_pool} MiB: Neo4j needs 0 (no limit) or at least ${TX_POOL_MIN} MiB"

# One statement may take at most this much of the pool, so a heavy one is refused (MemoryLimitExceeded) while the rest of the
# pool, and the server, keep working: with -XX:+ExitOnOutOfMemoryError a heap OOM would restart the store for everyone.
if [ -n "${NEO4J_db_memory_transaction_max:-}" ]; then tx_cap=$(size_mib "$NEO4J_db_memory_transaction_max" zero_ok); else tx_cap=$((tx_pool / TX_CAP_DIVISOR)); fi

export NEO4J_server_memory_heap_initial__size="${initial}m" NEO4J_server_memory_heap_max__size="${heap}m" \
  NEO4J_server_memory_pagecache_size="${cache}m" NEO4J_dbms_memory_transaction_total_max="${tx_pool}m" \
  NEO4J_db_memory_transaction_max="${tx_cap}m" NEO4J_server_jvm_additional="$jvm_additional"

echo "neo4j memory: $([ "$KNOWN" = 1 ] && echo limit || echo "host memory (container limit unknown)") ${limit}m -> heap ${initial}m..${heap}m, page cache ${cache}m, direct ${direct}m, transactions ${tx_pool}m (${tx_cap}m each)" >&2
if [ "${PIPESHUB_NEO4J_MEMORY_DRY_RUN:-}" = 1 ]; then
  printf 'limit=%s\ncpus=%s\ngc_threads=%s\nreserve=%s\ndirect=%s\nheap_initial=%s\nheap_max=%s\npage_cache=%s\ntx_pool=%s\ntx_cap=%s\njvm_flags=%s\nl_min=%s\n' \
    "$limit" "$cpus" "$par" "$reserve" "$direct" "$initial" "$heap" "$cache" "$tx_pool" "$tx_cap" "$java_opts" "$l_min"
  exit 0
fi
exec /startup/docker-entrypoint.sh "$@"
