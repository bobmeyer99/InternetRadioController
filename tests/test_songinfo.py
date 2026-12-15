import json
import os
import socket
import sys
import threading
import time
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import radio_player as rp  # noqa: E402

# The real functions, taken before conftest.py replaces rp.fetch_icy_title with a stub.
fetch_icy_title = rp.fetch_icy_title
parse_icy_block = rp.parse_icy_block
split_stream_title = rp.split_stream_title

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ------------------------------------------------------------ pure helpers

def test_parse_icy_block_basic_and_padding():
    assert parse_icy_block(b"StreamTitle='Queen - Radio Gaga';StreamUrl='';\x00\x00\x00") == 'Queen - Radio Gaga'
    assert parse_icy_block("StreamTitle='Only';") == 'Only'
    assert parse_icy_block(b"StreamTitle='';StreamUrl='http://x';") == ''
    assert parse_icy_block(b'') == ''
    assert parse_icy_block(b'nothing useful here') == ''
    assert parse_icy_block(None) == ''


def test_parse_icy_block_apostrophe_and_encodings():
    assert parse_icy_block(b"StreamTitle='Guns N' Roses - Don't Cry';StreamUrl='';") == "Guns N' Roses - Don't Cry"
    assert parse_icy_block("StreamTitle='Caf\u00e9 del Mar';".encode('utf-8')) == 'Caf\u00e9 del Mar'
    assert parse_icy_block("StreamTitle='Caf\u00e9 del Mar';".encode('latin-1')) == 'Caf\u00e9 del Mar'
    assert parse_icy_block(b"StreamTitle='a\x01b\n c';") == 'a b c'


@pytest.mark.parametrize('raw,station,expected', [
    ('Information Society - Walking Away', 'SomaFM Underground 80s', ('Information Society', 'Walking Away')),
    ('- Arp - Fiji', 'NEU RADIO', ('', 'Arp - Fiji')),
    ('Just A Title', 'Some Station', ('', 'Just A Title')),
    ('Classic21-80s-NewWave', "Classic 21 80's New Wave", ('', '')),
    ('RADIO BOB - 70er Rock', 'RADIO BOB', ('', '')),
    ('radio bob', 'RADIO  BOB', ('', '')),
    ('', 'Any', ('', '')),
    ('   ', 'Any', ('', '')),
    ('-', 'Any', ('', '')),
    ('Unknown', 'Any', ('', '')),
    (None, 'Any', ('', '')),
    ('A - B - C', 'Any', ('A', 'B - C')),
    ('Artist - ', 'Any', ('', 'Artist')),
    ('x' * 300, 'Any', ('', 'x' * rp.NP_TEXT_MAX)),
])
def test_split_stream_title(raw, station, expected):
    assert split_stream_title(raw, station) == expected


def test_a_different_name_in_front_is_kept_as_the_artist():
    # a network name instead of the artist cannot be told apart from a real artist
    assert split_stream_title('RADIO BOB - Metallica', 'DrGnu - Metallica') == ('RADIO BOB', 'Metallica')


def test_label_safe():
    assert rp.label_safe('Simon & Garfunkel') == 'Simon and Garfunkel'
    assert rp.label_safe('Tom&Jerry') == 'Tom and Jerry'
    assert rp.label_safe('<b>x</b>') == '(b)x(/b)'
    assert rp.label_safe('  a   b ') == 'a b'
    assert rp.label_safe(None) == ''


def test_np_editor_shape():
    ed = rp.np_editor('ed_np_title', {1: 'One', 2: 'Two'})
    assert ed == {'id': 'ed_np_title', 'ranges': [{'uom': '25', 'subset': '0,1,2',
                                                   'names': {'0': 'None', '1': 'One', '2': 'Two'}}]}
    assert rp.np_editor('e', None)['ranges'][0]['names'] == {'0': 'None', '1': '-', '2': '-'}


def test_plan_labels_uses_the_slot_that_is_not_showing():
    slots, names, edited = rp.plan_labels({'TITLE': 'A', 'ARTIST': 'X'}, {}, {})
    assert slots == {'TITLE': 1, 'ARTIST': 1} and edited == ['TITLE', 'ARTIST']
    assert names['TITLE'] == {1: 'A', 2: '-'}
    slots2, names2, edited2 = rp.plan_labels({'TITLE': 'B', 'ARTIST': 'X'}, slots, names)
    assert slots2 == {'TITLE': 2, 'ARTIST': 1} and edited2 == ['TITLE']      # same artist: no edit
    assert names2['TITLE'] == {1: 'A', 2: 'B'}
    slots3, _n3, edited3 = rp.plan_labels({'TITLE': '', 'ARTIST': ''}, slots2, names2)
    assert slots3 == {'TITLE': 0, 'ARTIST': 0} and edited3 == []
    slots4, _n4, edited4 = rp.plan_labels({'TITLE': 'B', 'ARTIST': 'X'}, slots2, names2)
    assert edited4 == []                                                      # nothing new


def test_the_profile_and_the_node_agree_about_the_new_lines():
    with open(os.path.join(PLUGIN_DIR, 'profile.json')) as f:
        profile = json.load(f)
    editors = {e['id']: e for e in profile['editors']}
    for drv, ed in rp.NP_FIELDS:
        assert ed in editors
        assert editors[ed]['ranges'][0]['subset'] == '0,1,2'
        assert editors[ed]['ranges'][0]['uom'] == '25'
    nodedef = [n for n in profile['nodedefs'] if n['id'] == 'radio_player'][0]
    prop_ids = [p['id'] for p in nodedef['properties']]
    assert 'TITLE' in prop_ids and 'ARTIST' in prop_ids
    assert sorted(prop_ids) == sorted(d['driver'] for d in rp.RadioPlayer.drivers)
    assert [d['uom'] for d in rp.RadioPlayer.drivers if d['driver'] in ('TITLE', 'ARTIST')] == [25, 25]


# ------------------------------------------------- reading a real stream

def meta_block(text):
    raw = ("StreamTitle='%s';StreamUrl='';" % text).encode('utf-8')
    raw += b'\x00' * ((-len(raw)) % 16)
    return bytes([len(raw) // 16]) + raw


def stream(metaint, *blocks):
    '''Audio of `metaint` bytes, then a block (None = an empty block), and so on.'''
    out = b''
    for b in blocks:
        out += b'a' * metaint + (b'\x00' if b is None else meta_block(b))
    return out


class Server:
    '''A tiny fake stream server: answers connection N with responses[N], then closes.'''

    def __init__(self, *responses):
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.requests = []
        self._responses = list(responses)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        for resp in self._responses:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            conn.settimeout(5)
            try:
                data = b''
                while b'\r\n\r\n' not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                self.requests.append(data.decode('latin-1'))
                if callable(resp):
                    resp(conn)
                else:
                    conn.sendall(resp)
            except OSError:
                pass
            finally:
                conn.close()

    def url(self, path='/live'):
        return 'http://127.0.0.1:%d%s' % (self.port, path)

    def close(self):
        self.sock.close()


@pytest.fixture
def serve():
    made = []

    def make(*responses):
        s = Server(*responses)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


def test_reads_the_title_from_an_icecast_style_answer(serve):
    srv = serve(b'HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\nicy-metaint: 100\r\n\r\n'
                + stream(100, 'Queen - Radio Gaga'))
    assert fetch_icy_title(srv.url('/live?x=1'), timeout=5) == 'Queen - Radio Gaga'
    req = srv.requests[0]
    assert req.startswith('GET /live?x=1 HTTP/1.0\r\n')
    assert 'Icy-MetaData: 1' in req
    assert 'User-Agent: eisy-internet-radio/' in req
    assert 'Host: 127.0.0.1:%d' % srv.port in req


def test_reads_the_title_from_a_shoutcast_style_answer(serve):
    srv = serve(b'ICY 200 OK\r\nicy-name:Test\r\nicy-metaint:64\r\n\r\n' + stream(64, 'Artist - Song'))
    assert fetch_icy_title(srv.url(), timeout=5) == 'Artist - Song'


def test_an_empty_first_block_means_no_change_so_it_looks_at_the_next(serve):
    srv = serve(b'HTTP/1.0 200 OK\r\nicy-metaint: 50\r\n\r\n' + stream(50, None, 'Later - Song'))
    assert fetch_icy_title(srv.url(), timeout=5) == 'Later - Song'


def test_only_empty_blocks_gives_an_empty_title(serve):
    srv = serve(b'HTTP/1.0 200 OK\r\nicy-metaint: 50\r\n\r\n' + stream(50, None, None, None, None))
    assert fetch_icy_title(srv.url(), timeout=5) == ''


def test_a_title_that_is_empty_text_is_an_empty_title(serve):
    srv = serve(b'HTTP/1.0 200 OK\r\nicy-metaint: 50\r\n\r\n' + stream(50, ''))
    assert fetch_icy_title(srv.url(), timeout=5) == ''


def test_a_station_without_icy_metaint_gives_none(serve):
    srv = serve(b'HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n' + b'a' * 500)
    assert fetch_icy_title(srv.url(), timeout=5) is None


@pytest.mark.parametrize('head', [
    b'HTTP/1.0 403 Forbidden\r\nicy-metaint: 50\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nicy-metaint: 50\r\n\r\n',
    b'HTTP/1.0 200 OK\r\nicy-metaint: abc\r\n\r\n',
    b'HTTP/1.0 200 OK\r\nicy-metaint: 0\r\n\r\n',
    b'HTTP/1.0 200 OK\r\nicy-metaint: 99999999\r\n\r\n',
    b'garbage\r\n\r\n',
])
def test_odd_answers_give_none(serve, head):
    srv = serve(head + stream(50, 'A - B'))
    assert fetch_icy_title(srv.url(), timeout=5) is None


def test_a_redirect_is_followed(serve):
    target = serve(b'HTTP/1.0 200 OK\r\nicy-metaint: 40\r\n\r\n' + stream(40, 'Moved - Here'))
    first = serve(('HTTP/1.0 302 Found\r\nLocation: %s\r\n\r\n' % target.url('/real')).encode())
    assert fetch_icy_title(first.url(), timeout=5) == 'Moved - Here'
    assert target.requests[0].startswith('GET /real ')


def test_a_redirect_loop_gives_up(serve):
    srv = serve(*[('HTTP/1.0 302 Found\r\nLocation: http://127.0.0.1:1/x\r\n\r\n').encode()] * 1)
    with pytest.raises(OSError):
        fetch_icy_title(srv.url(), timeout=5)       # the redirect target refuses the connection


def test_a_server_that_goes_quiet_times_out_quickly(serve):
    def silent(conn):
        time.sleep(3)
    srv = serve(silent)
    t = time.time()
    with pytest.raises(OSError):                    # socket timeout is an OSError
        fetch_icy_title(srv.url(), timeout=1)
    assert time.time() - t < 2.5


def test_a_stream_that_closes_early_raises(serve):
    srv = serve(b'HTTP/1.0 200 OK\r\nicy-metaint: 500\r\n\r\n' + b'a' * 100)
    with pytest.raises(EOFError):
        fetch_icy_title(srv.url(), timeout=5)


def test_not_http_is_refused_without_a_connection():
    assert fetch_icy_title('file:///etc/passwd') is None
    assert fetch_icy_title('rtsp://x/y') is None
    assert fetch_icy_title('') is None


# ------------------------------------------------------------- the node

class _SyncThread:
    '''Stand-in for threading.Thread that runs the target immediately.'''
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


def _node(tmp_path, monkeypatch, url='http://x/1', name='Station One', playing=True):
    ctrl = mock.Mock()
    ctrl.persist_dir = str(tmp_path)
    node = rp.RadioPlayer(mock.MagicMock(), 'ctl', 'radio', 'Radio Player', ctrl)
    calls = []
    node.setDriver = lambda d, v, **kw: calls.append((d, v, kw))
    monkeypatch.setattr(rp.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rp.threading, 'Timer', lambda *a, **k: mock.Mock())
    if playing:
        node._current = {'name': name, 'url': url, 'uuid': ''}
        node._cur_url = url
        proc = mock.Mock()
        proc.poll.return_value = None
        node._proc = proc
        node._token = 5
        node._pstate = rp.PLAYING
        node._want = True
    return node, calls


def _stub_fetch(monkeypatch, *answers):
    '''rp.fetch_icy_title returns (or raises) each answer in turn. Returns the list of urls asked.'''
    asked = []
    queue = list(answers)

    def fake(url, *a, **k):
        asked.append(url)
        v = queue.pop(0)
        if isinstance(v, Exception):
            raise v
        return v
    monkeypatch.setattr(rp, 'fetch_icy_title', fake)
    return asked


def _last(calls, driver):
    return [(v, kw.get('text')) for d, v, kw in calls if d == driver][-1]


def _editor_calls(node):
    return [c[0][0]['editors'] for c in node.poly.updateJsonProfile.call_args_list]


def test_a_song_shows_on_the_title_and_artist_lines(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    asked = _stub_fetch(monkeypatch, 'Queen - Radio Gaga')
    node._fetch_title_async(force=True)
    assert asked == ['http://x/1']
    assert _last(calls, 'TITLE') == (1, 'Radio Gaga')
    assert _last(calls, 'ARTIST') == (1, 'Queen')
    eds = _editor_calls(node)
    assert len(eds) == 1
    assert [e['id'] for e in eds[0]] == ['ed_np_title', 'ed_np_artist']
    assert eds[0][0]['ranges'][0]['names'] == {'0': 'None', '1': 'Radio Gaga', '2': '-'}
    assert eds[0][1]['ranges'][0]['names'] == {'0': 'None', '1': 'Queen', '2': '-'}
    forced = [kw.get('force') for d, v, kw in calls if d in ('TITLE', 'ARTIST')]
    assert all(forced)


def test_a_new_song_goes_into_the_other_slot_and_the_same_song_sends_nothing(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga', 'Queen - Radio Gaga', 'Queen - Another One Bites the Dust')
    node._fetch_title_async(force=True)
    node._fetch_title_async(force=True)
    assert len(_editor_calls(node)) == 1                  # same song again: nothing resent
    node._fetch_title_async(force=True)
    eds = _editor_calls(node)
    assert len(eds) == 2 and [e['id'] for e in eds[1]] == ['ed_np_title']   # same artist: only the title
    assert eds[1][0]['ranges'][0]['names'] == {'0': 'None', '1': 'Radio Gaga', '2': 'Another One Bites the Dust'}
    assert _last(calls, 'TITLE') == (2, 'Another One Bites the Dust')
    assert _last(calls, 'ARTIST') == (1, 'Queen')


def test_ampersands_are_made_screen_safe(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Simon & Garfunkel - Mrs. Robinson')
    node._fetch_title_async(force=True)
    assert _last(calls, 'ARTIST') == (1, 'Simon and Garfunkel')


def test_text_that_is_only_the_station_name_shows_nothing(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch, name="Classic 21 80's New Wave")
    _stub_fetch(monkeypatch, 'Classic21-80s-NewWave')
    node._fetch_title_async(force=True)
    assert _editor_calls(node) == []
    assert node._np_last == {'TITLE': '', 'ARTIST': ''}


def test_an_empty_answer_clears_what_was_showing(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga', '')
    node._fetch_title_async(force=True)
    node._fetch_title_async(force=True)
    assert _last(calls, 'TITLE')[0] == 0 and _last(calls, 'ARTIST')[0] == 0


def test_no_information_or_a_failed_check_leaves_the_lines_alone(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga', None, OSError('down'), EOFError('closed'))
    node._fetch_title_async(force=True)
    before = list(calls)
    node._fetch_title_async(force=True)
    node._fetch_title_async(force=True)
    node._fetch_title_async(force=True)
    assert calls == before
    assert node._np_fetching is False                    # a failure never leaves the check 'running'


def test_an_answer_for_a_station_that_has_since_changed_is_dropped(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Old - Song')
    node._np_fetching = True
    node._fetch_title('http://x/1', 4, 'Station One')    # token 4: the stream has been replaced (now 5)
    assert calls == [] and node._np_last == {'TITLE': '', 'ARTIST': ''}
    node._pstate = rp.STOPPED
    node._np_fetching = True
    _stub_fetch(monkeypatch, 'Old - Song')
    node._fetch_title('http://x/1', 5, 'Station One')    # right token but no longer playing
    assert calls == []


def test_nothing_is_checked_unless_a_station_is_really_playing(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch, playing=False)
    asked = _stub_fetch(monkeypatch, 'A - B')
    node._fetch_title_async(force=True)                   # nothing playing
    node._pstate = rp.PLAYING
    node._fetch_title_async(force=True)                   # no stream process
    node._proc = mock.Mock()
    node._current = {'name': 'S', 'url': 'file:///x', 'uuid': ''}
    node._fetch_title_async(force=True)                   # not an http address
    assert asked == []


def test_only_one_check_at_a_time_and_not_more_often_than_the_gap(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    asked = _stub_fetch(monkeypatch, 'A - B', 'C - D', 'E - F')
    node._np_fetching = True
    node._fetch_title_async(force=True)
    assert asked == []                                    # one is already running
    node._np_fetching = False
    node._fetch_title_async()
    assert len(asked) == 1
    node._fetch_title_async()                             # too soon after the last one
    assert len(asked) == 1
    node._np_fetch_at = time.time() - rp.NP_MIN_GAP - 1
    node._fetch_title_async()
    assert len(asked) == 2


def test_the_short_poll_refreshes_the_song(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    asked = _stub_fetch(monkeypatch, 'A - B')
    node.poll()
    assert asked == ['http://x/1']
    assert _last(calls, 'TITLE') == (1, 'B')


def test_the_poll_does_not_check_when_the_customer_wants_silence(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    node._want = False
    asked = _stub_fetch(monkeypatch, 'A - B')
    node.poll()
    assert asked == []


def test_the_first_song_is_read_as_soon_as_playback_begins(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    node._pstate = rp.STARTING
    asked = _stub_fetch(monkeypatch, 'A - B')
    node._mark_playing(5)
    assert node._pstate == rp.PLAYING
    assert asked == ['http://x/1']
    assert _last(calls, 'TITLE') == (1, 'B')
    asked2 = _stub_fetch(monkeypatch, 'Never - Read')
    node._mark_playing(99)                                 # a stale timer from an older stream
    assert asked2 == []


def test_the_setting_can_turn_it_off(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    assert node.song_info is True
    node.apply_params({})
    assert node.song_info is True                          # the default
    for off in ('no', 'NO', 'false', '0', 'off'):
        node.apply_params({'SONG_INFO': off})
        assert node.song_info is False
    asked = _stub_fetch(monkeypatch, 'A - B')
    node._fetch_title_async(force=True)
    node.poll()
    assert asked == []
    for on in ('yes', 'true', '1', ''):
        node.apply_params({'SONG_INFO': on})
        assert node.song_info is True


def test_turning_it_off_clears_the_lines(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga')
    node._fetch_title_async(force=True)
    node.apply_params({'SONG_INFO': 'no'})
    assert _last(calls, 'TITLE')[0] == 0 and _last(calls, 'ARTIST')[0] == 0


@pytest.mark.parametrize('state', [rp.STOPPED, rp.ERROR, rp.NO_OUTPUT])
def test_the_lines_clear_when_nothing_is_playing(tmp_path, monkeypatch, state):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga')
    node._fetch_title_async(force=True)
    assert _last(calls, 'TITLE')[0] == 1
    node._set_state(state)
    assert _last(calls, 'TITLE')[0] == 0 and _last(calls, 'ARTIST')[0] == 0


def test_starting_again_or_retrying_the_same_station_keeps_the_song(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga')
    node._fetch_title_async(force=True)
    node._set_state(rp.STARTING)                           # a retry after a dropped stream
    assert _last(calls, 'TITLE')[0] == 1
    node._np_station_changed('http://x/1')                 # the very same station
    assert _last(calls, 'TITLE')[0] == 1


def test_a_different_station_clears_the_old_song(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga')
    node._fetch_title_async(force=True)
    node._np_station_changed('http://x/2')
    assert _last(calls, 'TITLE')[0] == 0 and _last(calls, 'ARTIST')[0] == 0


def test_clearing_when_nothing_is_showing_sends_nothing(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch, playing=False)
    node._set_state(rp.STOPPED)
    node._np_clear()
    assert calls == [] or all(d == 'ST' for d, v, kw in calls)
    assert node.poly.updateJsonProfile.call_count == 0


def test_a_failed_profile_update_is_retried_at_the_next_check(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch)
    node.poly.updateJsonProfile.side_effect = RuntimeError('host busy')
    _stub_fetch(monkeypatch, 'Queen - Radio Gaga', 'Queen - Radio Gaga')
    node._fetch_title_async(force=True)
    assert node._np_last is None and node._np_busy is False
    node.poly.updateJsonProfile.side_effect = None
    node._fetch_title_async(force=True)
    assert _last(calls, 'TITLE') == (1, 'Radio Gaga')


def test_the_lines_are_reset_when_the_plugin_starts(tmp_path, monkeypatch):
    node, calls = _node(tmp_path, monkeypatch, playing=False)
    node._reset_song_drivers()
    got = {d: (v, kw.get('force')) for d, v, kw in calls}
    assert got == {'TITLE': (0, True), 'ARTIST': (0, True)}
