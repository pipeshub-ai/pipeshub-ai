"""The floor calibration keeps the loss it is given."""

import pytest

from app.scripts.calibrate_rerank_floor import floor_for_loss


def test_the_floor_loses_at_most_the_allowed_share_of_queries() -> None:
    per_query = [[float(i), float(i) + 5] for i in range(200)]
    floor = floor_for_loss(per_query, 0.01)
    lost = sum(min(scores) < floor for scores in per_query)
    assert lost == 2
    assert floor_for_loss(per_query, 0.0) < 0.0 + 1e-9


def test_a_set_with_no_relevant_candidate_is_refused() -> None:
    with pytest.raises(ValueError):
        floor_for_loss([[], []], 0.01)
