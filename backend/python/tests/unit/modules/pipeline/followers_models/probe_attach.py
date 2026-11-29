# ruff: noqa: ANN201, ANN202, C408, E402, E701, E702, RUF005
# The model checker is written as compact transitions and closures; style rules for ordinary code do not apply.
"""Port of the the design review's attach_model.py (design review): the r0 failure the design had to fix."""
"""Own model of the duplicate-copy enrichment D3/D4 for the ATTACH path (writer A) vs classify end (writer B),
with crashes, at-least-once redelivery and the retry sweep. Not the author's TC-5.

A (attach a copy to a twin whose extraction is pending), design order:
  a1 read twin (pending)        a2 copy twin edges   a3 write vrid
  a4 final write (COMPLETED, NOT_STARTED)            a5 re-read twin; if final, reconcile (D4a)
  ARM = arm twin flag (due := fresh); its position is the variant under test.
  Redelivery after an A crash: a COMPLETED copy is acked (events.py: "The handler acknowledges a
  redelivered event for a COMPLETED record"); otherwise A restarts from a1.
B (classify end): b1 twin taxonomy+outcome final; b2 release reads twin (pending flag, due);
  b3 sibling lookup by vrid (snapshot); b4 reconcile snapshot; b5 clear flag iff due unchanged (D4b).
  A crash of B re-runs b2..b5 (stage redelivery reruns _finish -> release).
Sweep (D3): flag set and twin final -> reconcile current siblings, clear iff due unchanged.
Invariant at quiescence: copy COMPLETED, has taxonomy, extraction == twin outcome.
Variant FIX: marker on the copy written in a4 itself; sweep reconciles marked copies of a final
twin and the outcome write clears the marker.
"""
import itertools


def run(variant, schedule, a_crash_at, b_crash_at):
    s = dict(t_ext='Q', t_tax=False, flag=False, due=0, dues=0,
             c_status='NEW', c_vrid=False, c_tax=False, c_ext=None, c_mark=False)
    def arm():
        s['dues'] += 1; s['flag'] = True; s['due'] = s['dues']
    def reconcile(snapshot_has_copy):
        if not snapshot_has_copy: return
        if s['t_tax']: s['c_tax'] = True
        if s['t_ext'] == 'F' and s['c_status'] == 'C' and s['c_ext'] == 'NS':
            s['c_ext'] = 'F'; s['c_mark'] = False
    a_steps = ['a1', 'a2', 'a3', 'a4', 'a5']
    pos = {'V1_arm_before_vrid': 2, 'V2_arm_before_final': 3, 'V3_arm_after_final': 4}.get(variant)
    if pos is not None:
        a_steps = a_steps[:pos] + ['arm'] + a_steps[pos:]
    b_steps = ['b1', 'b2', 'b3', 'b4', 'b5']
    loc = {}
    def do_a(step):
        if step == 'a1':
            s['c_status'] = 'IP'; loc['a_pending'] = s['t_ext'] != 'F'
        elif step == 'a2':
            if s['t_tax']: s['c_tax'] = True
        elif step == 'a3':
            s['c_vrid'] = True
        elif step == 'arm':
            if loc['a_pending']: arm()
        elif step == 'a4':
            s['c_status'] = 'C'
            s['c_ext'] = 'NS' if loc['a_pending'] else 'F'
            if variant == 'FIX' and loc['a_pending']: s['c_mark'] = True
        elif step == 'a5':
            if s['t_ext'] == 'F': reconcile(True)
    def do_b(step):
        if step == 'b1':
            s['t_tax'] = True; s['t_ext'] = 'F'
        elif step == 'b2':
            loc['b_due'] = s['due']; loc['b_flag'] = s['flag']
        elif step == 'b3':
            loc['b_snap'] = s['c_vrid']
        elif step == 'b4':
            reconcile(loc['b_snap'])
        elif step == 'b5':
            if s['flag'] and s['due'] == loc['b_due']: s['flag'] = False
    # interleave A (possibly cut by a crash) and B (possibly cut by a crash)
    a_run = a_steps[:a_crash_at] if a_crash_at is not None else a_steps
    b_run = b_steps[:b_crash_at] if b_crash_at is not None else b_steps
    ai = bi = 0
    for who in schedule:
        if who == 'A' and ai < len(a_run): do_a(a_run[ai]); ai += 1
        elif who == 'B' and bi < len(b_run): do_b(b_run[bi]); bi += 1
    while ai < len(a_run): do_a(a_run[ai]); ai += 1
    while bi < len(b_run): do_b(b_run[bi]); bi += 1
    # recovery: B redelivered (b2..b5), A redelivered
    if b_crash_at is not None:
        for st in ['b2', 'b3', 'b4', 'b5']: do_b(st)
    if a_crash_at is not None and s['c_status'] != 'C':
        loc.clear(); loc.update({})
        for st in a_steps: do_a(st)
    # sweeps until quiescent
    for _ in range(3):
        if s['flag'] and s['t_ext'] == 'F':
            d = s['due']; reconcile(s['c_vrid'])
            if s['due'] == d: s['flag'] = False
        if variant == 'FIX' and s['c_mark'] and s['t_ext'] == 'F':
            reconcile(True)
    ok = s['c_status'] == 'C' and s['c_tax'] and s['c_ext'] == 'F'
    return ok, s

def explore(variant):
    na = 6 if variant != 'FIX' else 5
    nb = 5
    total = bad = 0; example = None
    for a_crash in [None] + list(range(1, na)):
        for b_crash in [None] + list(range(1, nb)):
            for slots in itertools.combinations(range(na + nb), na):
                sched = ['B'] * (na + nb)
                for i in slots: sched[i] = 'A'
                ok, st = run(variant, sched, a_crash, b_crash)
                total += 1
                if not ok:
                    bad += 1
                    if example is None: example = (''.join(sched), a_crash, b_crash, st)
    return total, bad, example



def attach_counts():
    """{variant: (schedules, lost)} for the the design review's attach-path model (design review)."""
    out = {}
    for v in ['V1_arm_before_vrid', 'V2_arm_before_final', 'V3_arm_after_final', 'NO_CRASH_V1', 'FIX']:
        if v == 'NO_CRASH_V1':
            bad = 0
            total = 0
            for slots in itertools.combinations(range(11), 6):
                sched = ['B'] * 11
                for i in slots:
                    sched[i] = 'A'
                ok, _ = run('V1_arm_before_vrid', sched, None, None)
                total += 1
                bad += (not ok)
            out[v] = (total, bad)
            continue
        total, bad, _ = explore(v)
        out[v] = (total, bad)
    return out
