# ruff: noqa: ANN201, ANN202, C408, E701, E702
# The model checker is written as compact transitions and closures; style rules for ordinary code do not apply.
"""OQ-3 probe: classify ends FAILED, later a re-run of the same (vrid, rev) ends COMPLETED
(redrive_unchanged claims FAILED, ingress.py:65-86 + coordinator _UNFINISHED). Does each copy end
with the revision's final classification? Variants: r1 (FAILED clears the marker) vs KEEP (FAILED is
written but the marker stays; the later hook settles). Exhaustive over interleavings of attach A
(a1 read, a4 COMPLETED+owed write, a5 inline settle write, a6 clear), B1 (FAILED + hook) and B2
(re-run COMPLETED + hook), B2 after B1."""
import itertools


def run(variant, sched):
    S = {'st': 'Q'}; c = dict(st='NEW', ext=None, owed=False, tax=False)
    seen = {}
    def settle_write():
        seen['st'] = S['st']
        if c['owed'] and S['st'] == 'C': c['tax'] = True
    def settle_clear():
        if not c['owed'] or 'st' not in seen: return
        if seen['st'] == 'C': c['ext'] = 'C'; c['owed'] = False
        elif seen['st'] == 'F':
            c['ext'] = 'F'
            if variant == 'r1': c['owed'] = False
    A = [lambda: c.update(st='IP'), lambda: c.update(st='C', ext='NS', owed=True), settle_write, settle_clear]
    def hook():
        if c['owed'] and c['st'] == 'C': settle_write(); settle_clear()
    B = [lambda: S.update(st='F'), hook, lambda: S.update(st='C'), hook]
    ai = bi = 0
    for w in sched:
        if w == 'A': A[ai](); ai += 1
        else: B[bi](); bi += 1
    # sweep: r1 sweeps owed copies; KEEP sweeps them too (state F -> leave, C -> settle)
    if c['owed']: settle_write(); settle_clear()
    return c['ext'] == 'C' and c['tax'] and not c['owed']


def failed_then_success_counts():
    """{variant: (schedules, copies left without the revision's final classification)}."""
    out = {}
    for v in ('r1', 'KEEP'):
        bad = tot = 0
        for slots in itertools.combinations(range(8), 4):
            s = ['B'] * 8
            for i in slots:
                s[i] = 'A'
            tot += 1
            bad += not run(v, s)
        out[v] = (tot, bad)
    return out
