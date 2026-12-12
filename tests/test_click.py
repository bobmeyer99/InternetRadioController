import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import radio_player as rp  # noqa: E402

UUID1 = 'd1a54d2e-623e-4970-ab11-35f7b56c5ec3'
UUID2 = '11111111-2222-3333-4444-555555555555'


def _st(n, uuid):
    return {'name': 'S%d' % n, 'url': 'http://x/%d' % n, 'codec': '', 'bitrate': 0,
            'country': '', 'uuid': uuid}


class _SyncThread:
    '''Stand-in for threading.Thread that runs the target immediately.'''
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


def _node(tmp_path, monkeypatch, params=None):
    ctrl = mock.Mock()
    ctrl.persist_dir = str(tmp_path)
    node = rp.RadioPlayer(mock.MagicMock(), 'ctl', 'radio', 'Radio Player', ctrl)
    node.setDriver = lambda d, v, **kw: None
    node.apply_params(params or {})
    sent = []
    monkeypatch.setattr(rp, 'report_click', lambda u, *a, **k: sent.append(u) or True)
    monkeypatch.setattr(rp.threading, 'Thread', _SyncThread)
    node._stations = [_st(1, UUID1), _st(2, UUID2)]
    node._results = [dict(s) for s in node._stations]      # 1.1.0: Select Station uses the results
    return node, sent


def _playing(node, idx, token=7):
    '''Pretend ffmpeg has been running for a few seconds on station idx.'''
    proc = mock.Mock()
    proc.poll.return_value = None
    node._proc = proc
    node._token = token
    node._idx = idx
    node._current = dict(node._stations[idx])
    return token


# ------------------------------------------------------------ report_click

def test_report_click_calls_the_documented_url():
    seen = []

    def fetch(url, timeout):
        seen.append(url)
        return {'ok': True, 'message': 'retrieved station url', 'stationuuid': UUID1, 'url': 'http://x'}

    assert rp.report_click(UUID1, hosts=['a.example'], fetch=fetch) is True
    assert seen == ['https://a.example/json/url/' + UUID1]


def test_report_click_refuses_a_bad_uuid():
    def fetch(*a):
        raise AssertionError('must not be called')

    for bad in ('', None, '../etc/passwd', 'abc def', UUID1 + '?x=1', 'zz', UUID1 + '/../x'):
        assert rp.report_click(bad, hosts=['a.example'], fetch=fetch) is False


def test_report_click_tries_the_next_server_and_never_raises():
    def fetch(url, timeout):
        if 'bad.example' in url:
            raise OSError('down')
        return {'ok': True}

    assert rp.report_click(UUID1, hosts=['bad.example', 'good.example'], fetch=fetch) is True

    def down(url, timeout):
        raise OSError('down')

    assert rp.report_click(UUID1, hosts=['a', 'b', 'c'], fetch=down) is False
    assert rp.report_click(UUID1, hosts=['a'], fetch=lambda u, t: {'ok': False}) is False
    assert rp.report_click(UUID1, hosts=['a'], fetch=lambda u, t: 'not json object') is False


# ---------------------------------------------------- when a click counts

def test_a_deliberate_start_is_counted_once_when_playback_begins(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    node._click_uuid = UUID1
    tok = _playing(node, 0)
    node._mark_playing(tok)
    assert sent == [UUID1]
    node._mark_playing(tok)
    assert sent == [UUID1]


def test_retry_autoresume_and_output_change_are_not_counted(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    tok = _playing(node, 0)
    node._mark_playing(tok)     # nothing queued: not a deliberate start
    assert sent == []


def test_nothing_is_counted_until_it_really_plays(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    node._click_uuid = UUID1
    tok = _playing(node, 0)
    node._proc.poll.return_value = 1        # ffmpeg already died
    node._mark_playing(tok)
    assert sent == []
    assert node._click_uuid == UUID1        # still waiting for a real start
    node._mark_playing(tok + 5)             # a stale timer from an older stream
    assert sent == []
    node._proc.poll.return_value = None
    node._mark_playing(tok)
    assert sent == [UUID1]


def test_same_station_is_not_counted_twice_within_a_minute(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    tok = _playing(node, 0)
    node._click_uuid = UUID1
    node._mark_playing(tok)
    node._click_uuid = UUID1
    node._mark_playing(tok)
    assert sent == [UUID1]
    node._last_click[UUID1] = time.time() - rp.CLICK_MIN_GAP - 1
    node._click_uuid = UUID1
    node._mark_playing(tok)
    assert sent == [UUID1, UUID1]


def test_switching_station_is_counted(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    node._click_uuid = UUID1
    node._mark_playing(_playing(node, 0))
    node._click_uuid = UUID2
    node._mark_playing(_playing(node, 1, token=8))
    assert sent == [UUID1, UUID2]


def test_a_click_for_a_different_station_than_the_one_playing_is_dropped(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    node._click_uuid = UUID2
    node._mark_playing(_playing(node, 0))
    assert sent == []
    assert node._click_uuid == ''


def test_stations_without_an_id_are_skipped(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    node._stations[0]['uuid'] = ''
    node._idx = 0
    node._queue_click()
    assert node._click_uuid == ''
    node._mark_playing(_playing(node, 0))
    assert sent == []


def test_a_failing_report_never_disturbs_playback(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError('network exploded')

    monkeypatch.setattr(rp, 'report_click', boom)
    node._click_uuid = UUID1
    node._mark_playing(_playing(node, 0))       # must not raise
    assert node._pstate == rp.PLAYING


# ------------------------------------------------- commands queue a click

def test_commands_queue_a_click_for_the_chosen_station(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    monkeypatch.setattr(node, '_start_stream', lambda: None)
    node._idx = 0
    node.cmd_next()
    assert node._click_uuid == UUID2
    node.cmd_prev()
    assert node._click_uuid == UUID1
    node.cmd_select({'value': '2'})
    assert node._click_uuid == UUID2
    node._idx = -1
    node.cmd_play()
    assert node._idx == 0 and node._click_uuid == UUID1
    node.cmd_stop()
    assert node._click_uuid == ''


def test_volume_and_output_changes_queue_nothing(tmp_path, monkeypatch):
    node, sent = _node(tmp_path, monkeypatch)
    monkeypatch.setattr(node, '_start_stream', lambda: None)
    node._idx = 0
    node._want = True
    node.cmd_volume({'value': '40'})
    node.cmd_output({'value': '2'})
    assert node._click_uuid == ''


# ------------------------------------------------------------ the setting

def test_clicks_can_be_turned_off(tmp_path, monkeypatch):
    for off in ('no', 'NO', 'false', '0', 'off'):
        node, sent = _node(tmp_path, monkeypatch, {'COUNT_CLICKS': off})
        assert node.count_clicks is False
        node._click_uuid = UUID1
        node._mark_playing(_playing(node, 0))
        assert sent == []


def test_clicks_are_on_by_default(tmp_path, monkeypatch):
    for params in ({}, {'COUNT_CLICKS': 'yes'}, {'COUNT_CLICKS': 'true'}, {'COUNT_CLICKS': '1'},
                   {'COUNT_CLICKS': ''}):
        node, sent = _node(tmp_path, monkeypatch, params)
        assert node.count_clicks is True
        node._click_uuid = UUID1
        node._mark_playing(_playing(node, 0))
        assert sent == [UUID1]
