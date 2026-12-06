"""helper/connector_sharing.py: no extension means no sharing step; an extension's answer is used."""

from __future__ import annotations

from types import SimpleNamespace

from helper import connector_sharing, suite_extensions


def test_no_extension_means_nothing_to_share(monkeypatch):
    monkeypatch.setattr(suite_extensions, "modules", lambda name, root=None: [])
    assert connector_sharing.for_connector(object(), "c1") is None


def test_extension_that_manages_nothing_is_skipped_then_the_next_one_answers(monkeypatch):
    sharing = object()
    modules = [SimpleNamespace(sharing=lambda client, cid: None), SimpleNamespace(), SimpleNamespace(sharing=lambda client, cid: sharing)]
    monkeypatch.setattr(suite_extensions, "modules", lambda name, root=None: modules)
    assert connector_sharing.for_connector(object(), "c1") is sharing
