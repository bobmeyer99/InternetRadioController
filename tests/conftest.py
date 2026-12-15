"""Keeps the older tests off the network.

Since 1.2.0 a station that starts playing triggers a check of its stream for the song name.
The older tests use made-up station addresses such as http://x/1, so that check is replaced by
a stub that finds nothing. tests/test_songinfo.py imports the real function itself.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import radio_player as rp  # noqa: E402


@pytest.fixture(autouse=True)
def _no_stream_checks(monkeypatch):
    monkeypatch.setattr(rp, 'fetch_icy_title', lambda *a, **k: None)
