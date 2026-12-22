"""`tests.support.descriptors.open_under` counts only what is open under its folder."""

from __future__ import annotations

import os

from tests.support.descriptors import open_under


def test_it_counts_descriptors_under_its_folder_only(tmp_path) -> None:
    inside, outside = tmp_path / "inside", tmp_path / "outside"
    inside.mkdir()
    outside.mkdir()
    (inside / "deep").mkdir()
    assert open_under(inside) == 0
    files = [open(inside / "a", "w"), open(inside / "deep" / "b", "w"), open(outside / "c", "w")]
    try:
        assert open_under(inside) == 2
        assert open_under(outside) == 1
    finally:
        for f in files:
            f.close()
    assert open_under(inside) == 0


def test_a_folder_whose_name_starts_another_is_not_counted(tmp_path) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo-2").mkdir()
    fd = os.open(tmp_path / "repo-2" / "x", os.O_CREAT | os.O_WRONLY)
    try:
        assert open_under(tmp_path / "repo") == 0
    finally:
        os.close(fd)
