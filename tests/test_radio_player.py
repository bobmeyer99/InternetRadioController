import os
import subprocess
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import radio_player as rp  # noqa: E402

BT_AND_USB = '''Installed devices:
pcm0: <Intel Jasper Lake (HDMI/DP 8ch)> (play)
pcm1: <Anlya.cn ATE1133> (play/rec) default
Installed devices from userspace:
dsp: <Virtual OSS> (play/rec)
'''

USB_ONLY = '''Installed devices:
pcm0: <Intel Jasper Lake (HDMI/DP 8ch)> (play)
pcm1: <Anlya.cn ATE1133> (play/rec) default
Installed devices from userspace:
'''

HDMI_ONLY = '''Installed devices:
pcm0: <Intel Jasper Lake (HDMI/DP 8ch)> (play) default
Installed devices from userspace:
No devices installed from userspace.
'''

ALWAYS = lambda p: True  # noqa: E731


def test_jack_found_by_name_whatever_its_number():
    assert rp.find_jack_device('ATE1133', USB_ONLY, ALWAYS) == '/dev/dsp1'
    moved = USB_ONLY.replace('pcm1', 'pcm2')
    assert rp.find_jack_device('ate1133', moved, ALWAYS) == '/dev/dsp2'


def test_jack_missing():
    assert rp.find_jack_device('ATE1133', HDMI_ONLY, ALWAYS) is None
    assert rp.find_jack_device('', USB_ONLY, ALWAYS) is None


def test_bluetooth_needs_virtual_oss():
    assert rp.find_bluetooth_device(BT_AND_USB, ALWAYS) == '/dev/dsp'
    assert rp.find_bluetooth_device(USB_ONLY, ALWAYS) is None


def test_auto_prefers_bluetooth_then_jack():
    assert rp.resolve_output(rp.OUT_AUTO, 'ATE1133', BT_AND_USB, ALWAYS) == ('/dev/dsp', rp.OUT_BT)
    assert rp.resolve_output(rp.OUT_AUTO, 'ATE1133', USB_ONLY, ALWAYS) == ('/dev/dsp1', rp.OUT_JACK)
    assert rp.resolve_output(rp.OUT_AUTO, 'ATE1133', HDMI_ONLY, ALWAYS)[0] is None


def test_forced_outputs_never_fall_back():
    assert rp.resolve_output(rp.OUT_BT, 'ATE1133', USB_ONLY, ALWAYS)[0] is None
    assert rp.resolve_output(rp.OUT_JACK, 'ATE1133', BT_AND_USB, ALWAYS) == ('/dev/dsp1', rp.OUT_JACK)


def test_never_picks_hdmi():
    assert rp.resolve_output(rp.OUT_AUTO, 'ATE1133', HDMI_ONLY, ALWAYS)[0] is None


def test_volume_curve():
    assert rp.volume_to_gain(0) == 0
    assert rp.volume_to_gain(100) == 1.0
    assert rp.volume_to_gain(25) < rp.volume_to_gain(50) < rp.volume_to_gain(75)
    assert rp.volume_to_gain('bad') == rp.volume_to_gain(50)
    assert rp.volume_to_gain(500) == 1.0


def test_normalize_filters_and_dedupes():
    data = [
        {'name': '  A  Station ', 'url_resolved': 'http://x/a', 'codec': 'MP3', 'bitrate': 128},
        {'name': 'dup', 'url_resolved': 'http://x/a'},
        {'name': 'bad', 'url_resolved': 'file:///etc/passwd'},
        {'name': 'rtsp', 'url': 'rtsp://x/y'},
        {'name': 'B', 'url': 'https://x/b'},
    ]
    out = rp.normalize_stations(data, 10)
    assert [s['url'] for s in out] == ['http://x/a', 'https://x/b']
    assert out[0]['name'] == 'A Station'
    assert len(rp.normalize_stations(data, 1)) == 1


def test_command_value_forms():
    assert rp._cmd_value({'value': '42'}) == '42'
    assert rp._cmd_value({'query': {'x.uom51': '7'}}) == '7'
    assert rp._cmd_value(None) is None
    assert rp._to_int('42.0') == 42
    assert rp._to_int('zzz', 5) == 5


# ---------------------------------------------- stray-ffmpeg protection (1.0.1)

def _detached_sleep():
    '''Start `sleep 300` detached from this test process (so init reaps it, no zombie).
    Returns its pid.'''
    p = subprocess.Popen(['/bin/sh', '-c', 'sleep 300 >/dev/null 2>&1 </dev/null & echo $!'],
                         stdout=subprocess.PIPE, start_new_session=True)
    out = p.communicate()[0].decode().strip()
    return int(out)


def _wait_gone(pid, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if not rp._pid_alive(pid):
            return True
        time.sleep(0.2)
    return not rp._pid_alive(pid)


def test_reap_with_no_or_bad_pid_file(tmp_path):
    f = str(tmp_path / 'ffmpeg.pid')
    assert rp.reap_stale_ffmpeg(f) is False            # no file
    open(f, 'w').write('not a number')
    assert rp.reap_stale_ffmpeg(f) is False            # garbage
    assert not os.path.exists(f)


def test_reap_leaves_a_process_that_is_not_ffmpeg(tmp_path):
    pid = _detached_sleep()
    try:
        f = str(tmp_path / 'ffmpeg.pid')
        open(f, 'w').write(str(pid))
        assert rp.reap_stale_ffmpeg(f) is False        # real pid_is_ffmpeg check: it's `sleep`
        assert rp._pid_alive(pid)
        assert not os.path.exists(f)
    finally:
        os.kill(pid, 9)


def test_reap_stops_a_leftover_ffmpeg(tmp_path):
    pid = _detached_sleep()
    try:
        f = str(tmp_path / 'ffmpeg.pid')
        open(f, 'w').write(str(pid))
        assert rp.reap_stale_ffmpeg(f, is_ffmpeg=lambda p: True) is True
        assert _wait_gone(pid, 5)
        assert not os.path.exists(f)
    finally:
        if rp._pid_alive(pid):
            os.kill(pid, 9)


def test_reap_never_touches_itself_or_init(tmp_path):
    f = str(tmp_path / 'ffmpeg.pid')
    for pid in (os.getpid(), 1, 0, -5):
        open(f, 'w').write(str(pid))
        assert rp.reap_stale_ffmpeg(f, is_ffmpeg=lambda p: True) is False


def test_pid_is_ffmpeg_rejects_other_processes():
    assert rp.pid_is_ffmpeg(os.getpid()) is False
    assert rp.pid_is_ffmpeg(999999) is False


def test_watchdog_stops_child_when_parent_dies():
    parent = _detached_sleep()      # stands in for the plugin process
    child = _detached_sleep()       # stands in for ffmpeg
    try:
        wd = rp.spawn_watchdog(parent, child, name='sleep')
        assert wd is not None
        time.sleep(1.5)
        assert rp._pid_alive(child), 'child must keep running while the parent is alive'
        os.kill(parent, 9)
        assert _wait_gone(child, 10), 'child should be stopped after the parent died'
    finally:
        for p in (parent, child):
            if rp._pid_alive(p):
                os.kill(p, 9)


def test_watchdog_leaves_child_alone_if_name_does_not_match():
    parent = _detached_sleep()
    child = _detached_sleep()
    try:
        wd = rp.spawn_watchdog(parent, child, name='ffmpeg')   # child is really `sleep`
        assert wd is not None
        time.sleep(1.0)
        os.kill(parent, 9)
        time.sleep(4)
        assert rp._pid_alive(child)
    finally:
        for p in (parent, child):
            if rp._pid_alive(p):
                os.kill(p, 9)


# ------------------------------------------------------ search feedback (1.0.2)

def test_describe_search_wording():
    d = rp.describe_search
    assert d('jazz', 'name', '', 25) == "Found 25 stations for 'jazz'"
    assert d('jazz', 'name', '', 1) == "Found 1 station for 'jazz'"
    assert d('jazz', 'name', '', 25, same=True) == "Found 25 stations for 'jazz' (same list as before)"
    assert d('classical', 'tag', 'US', 10) == "Found 10 stations for genre 'classical' in US"
    assert d('', 'name', 'DE', 5) == 'Found 5 stations for country DE'
    assert d('', 'name', '', 25) == 'Found 25 top stations worldwide'
    assert d('zzzz', 'name', '', 0) == "No stations found for 'zzzz'"
    assert d('', 'name', '', 0) == 'No stations found'
    assert d(None, None, None, 3) == 'Found 3 top stations worldwide'


def _station(n):
    return {'name': 'S%d' % n, 'url': 'http://x/%d' % n, 'codec': '', 'bitrate': 0,
            'country': '', 'uuid': ''}


def _node(tmp_path):
    ctrl = mock.Mock()
    ctrl.persist_dir = str(tmp_path)
    node = rp.RadioPlayer(mock.MagicMock(), 'ctl', 'radio', 'Radio Player', ctrl)
    calls = []
    node.setDriver = lambda d, v, **kw: calls.append((d, v, kw))
    node.apply_params({'SEARCH_TEXT': 'jazz', 'SEARCH_BY': 'name', 'MAX_RESULTS': '25'})
    return node, calls


def _search_calls(calls):
    return [(v, kw.get('text')) for d, v, kw in calls if d == 'SEARCH_ST']


def test_search_reports_found_then_same_list(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    monkeypatch.setattr(rp, 'search_stations', lambda *a: [_station(1), _station(2)])
    monkeypatch.setattr(rp, 'SEARCH_NOTICE_SECONDS', 3600)
    node._search_busy = True
    node._do_search(1)
    seen = _search_calls(calls)
    assert seen[0] == (rp.SRCH_DONE, "Found 2 stations for 'jazz'")
    assert node._search_busy is False
    assert len(node._stations) == 2
    calls.clear()
    node._search_busy = True
    node._do_search(2)
    assert _search_calls(calls)[0] == (rp.SRCH_DONE, "Found 2 stations for 'jazz' (same list as before)")


def test_search_reports_no_results_and_failure(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    monkeypatch.setattr(rp, 'search_stations', lambda *a: [])
    node._search_busy = True
    node._do_search(1)
    state, text = _search_calls(calls)[0]
    assert state == rp.SRCH_NONE and text.startswith("No stations found for 'jazz'")
    calls.clear()

    def boom(*a):
        raise RuntimeError('network down')
    monkeypatch.setattr(rp, 'search_stations', boom)
    node._search_busy = True
    node._do_search(2)
    state, text = _search_calls(calls)[0]
    assert state == rp.SRCH_FAIL and 'network down' in text
    assert node._search_busy is False


def test_search_async_shows_searching_and_refuses_overlap(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    started = []
    monkeypatch.setattr(rp.threading, 'Thread',
                        lambda target=None, args=(), daemon=None: mock.Mock(start=lambda: started.append(args)))
    assert node.search_async() is True
    assert _search_calls(calls)[0] == (rp.SRCH_BUSY, 'Searching for "jazz"...')
    assert started == [(1,)]
    assert node.search_async() is False          # second press while busy
    assert started == [(1,)]


def test_forced_report_so_repeat_results_still_update(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    monkeypatch.setattr(rp, 'search_stations', lambda *a: [_station(1)])
    monkeypatch.setattr(rp, 'SEARCH_NOTICE_SECONDS', 3600)
    node._search_busy = True
    node._do_search(1)
    assert [kw.get('force') for d, v, kw in calls if d == 'SEARCH_ST'][0] is True


# ------------------------------------------------ visible station list (1.0.3)

class _SyncThread:
    '''Stand-in for threading.Thread that runs the target immediately.'''
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


def test_station_editor_names_every_station():
    ed = rp.build_station_editor([_station(1), _station(2)])
    r = ed['ranges'][0]
    assert ed['id'] == 'ed_station_sel'
    assert r['uom'] == '56'
    assert r['subset'] == '0,1,2'
    assert r['names'] == {'0': 'None', '1': '1. S1', '2': '2. S2'}
    empty = rp.build_station_editor([])['ranges'][0]
    assert empty['subset'] == '0' and empty['names'] == {'0': 'None'}
    long_name = rp.build_station_editor([{'name': 'x' * 200}])['ranges'][0]['names']['1']
    assert len(long_name) <= 60


def test_station_list_text():
    assert rp.station_list_text([]) == ''
    t = rp.station_list_text([_station(1), _station(2)])
    assert '1. S1' in t and '2. S2' in t
    many = [_station(i) for i in range(1, 100)]
    t = rp.station_list_text(many, limit=5)
    assert '5. S5' in t and '6. S6' not in t and '94 more' in t


def test_no_results_keeps_the_previous_list(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    node._results = [_station(1), _station(2)]
    node._rebuild_list()
    monkeypatch.setattr(rp, 'search_stations', lambda *a: [])
    node._search_busy = True
    node._do_search(1)
    assert len(node._stations) == 2 and len(node._results) == 2
    state, text = _search_calls(calls)[0]
    assert state == rp.SRCH_NONE
    assert 'previous list of 2 stations was kept' in text
    drivers = {d: v for d, v, kw in calls}
    assert drivers.get('STATION_COUNT') == 2


def test_publish_sends_editor_once_and_again_on_change(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    monkeypatch.setattr(rp.threading, 'Thread', _SyncThread)
    node._results = [_station(1), _station(2)]
    node._rebuild_list()
    node._publish_list()
    assert node.poly.updateJsonProfile.call_count == 1
    doc, opts = node.poly.updateJsonProfile.call_args[0]
    assert opts == {'waitResponse': True}
    assert doc['editors'][0]['id'] == 'ed_station_sel'
    assert doc['editors'][0]['ranges'][0]['subset'] == '0,1,2'
    node._publish_list()                       # nothing changed -> nothing sent
    assert node.poly.updateJsonProfile.call_count == 1
    node._results.append(_station(3))
    node._rebuild_list()
    node._publish_list()
    assert node.poly.updateJsonProfile.call_count == 2
    assert node.poly.updateJsonProfile.call_args[0][0]['editors'][0]['ranges'][0]['subset'] == '0,1,2,3'


def test_failed_editor_update_is_retried_next_time(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    monkeypatch.setattr(rp.threading, 'Thread', _SyncThread)
    node._results = [_station(1)]
    node._rebuild_list()
    node.poly.updateJsonProfile.side_effect = RuntimeError('host busy')
    node._publish_list()
    assert node.poly.updateJsonProfile.call_count == 1
    node.poly.updateJsonProfile.side_effect = None
    node._publish_list()
    assert node.poly.updateJsonProfile.call_count == 2


def test_search_publishes_the_list(tmp_path, monkeypatch):
    node, calls = _node(tmp_path)
    monkeypatch.setattr(rp.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rp.threading, 'Timer', lambda *a, **k: mock.Mock())
    monkeypatch.setattr(rp, 'search_stations', lambda *a: [_station(1), _station(2), _station(3)])
    node._search_busy = True
    node._do_search(1)
    assert node.poly.updateJsonProfile.call_count == 1
    assert node.poly.updateJsonProfile.call_args[0][0]['editors'][0]['ranges'][0]['subset'] == '0,1,2,3'
    notices = [c for c in node.poly.Notices.__setitem__.call_args_list if c[0][0] == 'radio_list']
    assert notices and '3. S3' in notices[-1][0][1]
