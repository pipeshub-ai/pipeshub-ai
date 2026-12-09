"""One reader for how much memory a record really uses against what it declares, and the reserve for records whose
memory has not landed yet. Pure functions, no state; the memory caps (``policy``) and any pool controller share them.

A record admitted a moment ago has allocated only part of what it will hold. Dividing all the memory above idle by
every admitted record's declared size reads too small a ratio when most records are part-landed at every sample (holds
close to the sample interval), and the headroom left looks bigger than it is. So:

* ``observed_ratio`` reads the ratio over the records already held at the previous sample while they make up enough of
  the reservation, and over every record otherwise. It never returns less than ``PRIOR_RATIO`` and never "unknown":
  with nothing to read (nothing held, or nothing landed) the answer is the prior.
* ``unlanded_reserve`` is the memory the records admitted since the last sample may still allocate, at that ratio. It is
  never zero for a record whose declared size is not already held by the caller: a caller with no ledger (``declared_held``
  False) gets ``declared x ratio`` per record, a caller whose ledger already holds the declared part gets the excess.

``PRIOR_RATIO`` is 1.0: a record is assumed to use what it declares until memory says otherwise, which is also what the
free-memory form before the reservation charged for it. A caller must not treat "unknown" as "owes nothing"; the prior is
how this module says it.

Known biases (closed-loop sims hold; stated so nobody reads more into them): the landing horizon is one sample interval;
records admitted since the last sample are assumed to hold at least their declared size already; a record held but not
allocating reads as landed; a record that finished and was replaced inside one interval counts as admitted (conservative);
the in-use read and the completion count race by one record per sample.
"""
from __future__ import annotations

PRIOR_RATIO = 1.0
# The ratio is read over the records held at the previous sample while they are at least this share of the reservation;
# with fewer (holds close to the sample interval) every record is read.
SURVIVOR_MIN_SHARE = 0.3


def admitted_since_last(in_use: int, previous_in_use: int, completions: int) -> int:
    """Records admitted since the previous sample: the change in what is held plus what finished meanwhile, bounded
    by what is held now. A caller that knows better (a phase per record) passes its own count."""
    return max(0, min(in_use, in_use - previous_in_use + max(0, completions)))


def observed_ratio(memory_above_idle: float, declared_in_use: float, declared_unlanded: float = 0.0) -> float:
    """Memory per declared unit, at least ``PRIOR_RATIO``. All figures in one unit (GiB); ``declared_unlanded`` is part of
    ``declared_in_use``. Never unknown: with no declared memory held, or no record old enough to read, the prior."""
    if declared_in_use <= 0:
        return PRIOR_RATIO
    if declared_unlanded <= (1.0 - SURVIVOR_MIN_SHARE) * declared_in_use:
        # Records admitted since the last sample are taken to hold their declared size already and are left out.
        landed = declared_in_use - declared_unlanded
        read = (memory_above_idle - declared_unlanded) / landed if landed > 0 else None
    else:
        read = memory_above_idle / declared_in_use
    return PRIOR_RATIO if read is None else max(PRIOR_RATIO, read)


def unlanded_reserve(declared_unlanded: float, ratio: float | None, *, declared_held: bool) -> float:
    """Memory records admitted since the last sample may still allocate, at *ratio* (``None`` = the prior).

    *declared_held* says whether the caller's ledger already counts these records' declared size (a reservation
    ledger does; a headroom read straight from the working set does not). Held: only the excess over the declared
    size is owed. Not held: the whole ``declared x ratio``, which is never zero for a record."""
    effective = PRIOR_RATIO if ratio is None else max(PRIOR_RATIO, ratio)
    owed = declared_unlanded * (effective - 1.0 if declared_held else effective)
    return max(0.0, owed)
