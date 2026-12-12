import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import radio_player as rp  # noqa: E402


def _st(n):
    return {'name': 'S%d' % n, 'url': 'http://x/%d' % n, 'codec': '', 'bitrate': 0,
            'country': '', 'uuid': '%08d' % n}


class _SyncThread:
    '''Stand-in for threading.Thread that runs the target immediately.'''
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


def _node(tmp_path, monkeypatch, results=3, favorites=0):
    ctrl = mock.Mock()
    ctrl.persist_dir = str(tmp_path)
    node = rp.RadioPlayer(mock.MagicMock(), 'ctl', 'radio', 'Radio Player', ctrl)
    calls = []
    node.setDriver = lambda d, v, **kw: calls.append((d, v, kw))
    monkeypatch.setattr(rp.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rp.threading, 'Timer', lambda *a, **k: mock.Mock())
    started = []
    monkeypatch.setattr(node, '_start_stream', lambda: started.append(node._idx))
    node._results = [_st(i) for i in range(1, results + 1)]
    node._favorites = [_st(i) for i in range(101, 101 + favorites)]
    node._rebuild_list()
    return node, calls, started


def _notices(node, key):
    return [c[0][1] for c in node.poly.Notices.__setitem__.call_args_list if c[0][0] == key]


def _fav_urls(node):
    return [f['url'] for f in node._favorites]


def _last(calls, driver):
    return [(v, kw.get('text')) for d, v, kw in calls if d == driver][-1]


# ----------------------------------------------------------------- editors

def test_the_limit_is_ten():
    assert rp.MAX_FAVORITES == 10


def test_fav_editor_names_every_favorite():
    ed = rp.build_fav_editor([_st(101), _st(102)])
    r = ed['ranges'][0]
    assert ed['id'] == 'ed_fav_sel'
    assert r['uom'] == '56'
    assert r['subset'] == '0,1,2'
    assert r['names'] == {'0': 'None', '1': '1. S101', '2': '2. S102'}
    empty = rp.build_fav_editor([])['ranges'][0]
    assert empty['subset'] == '0' and empty['names'] == {'0': 'None'}


def test_both_editors_go_out_in_one_call_and_select_station_has_results_only(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node._publish_list()
    assert node.poly.updateJsonProfile.call_count == 1
    doc, opts = node.poly.updateJsonProfile.call_args[0]
    assert opts == {'waitResponse': True}
    assert [e['id'] for e in doc['editors']] == ['ed_station_sel', 'ed_fav_sel']
    assert doc['editors'][0]['ranges'][0]['subset'] == '0,1,2,3'
    assert doc['editors'][1]['ranges'][0]['subset'] == '0,1,2'
    assert 'S101' not in json.dumps(doc['editors'][0])
    node._publish_list()                    # nothing changed -> nothing sent
    assert node.poly.updateJsonProfile.call_count == 1


# -------------------------------------------------------- saving / removing

def test_save_adds_a_favorite_and_leaves_the_results_alone(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3)
    node.cmd_select({'value': '2'})
    node.cmd_save_fav()
    assert _fav_urls(node) == ['http://x/2']
    assert len(node._results) == 3
    node.cmd_save_fav()                     # again: no duplicate
    assert _fav_urls(node) == ['http://x/2']
    assert 'already favorite 1' in _notices(node, 'radio_fav')[-1]
    saved = json.load(open(os.path.join(str(tmp_path), 'radio_state.json')))
    assert [f['url'] for f in saved['favorites']] == ['http://x/2']


def test_cannot_save_more_than_ten(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=12)
    for n in range(1, 12):
        node.cmd_select({'value': str(n)})
        node.cmd_save_fav()
    assert len(node._favorites) == 10
    assert _fav_urls(node)[-1] == 'http://x/10'
    assert 'full' in _notices(node, 'radio_fav')[-1]
    saved = json.load(open(os.path.join(str(tmp_path), 'radio_state.json')))
    assert len(saved['favorites']) == 10


def test_save_with_nothing_selected_says_so(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3)
    node.cmd_save_fav()
    assert node._favorites == []
    assert 'Choose a station first' in _notices(node, 'radio_fav')[-1]


def test_a_playing_station_that_left_the_lists_can_still_be_saved(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3)
    node._want = True
    node._current = _st(9)
    node._cur_url = 'http://x/9'
    node._idx = -1
    node.cmd_save_fav()
    assert _fav_urls(node) == ['http://x/9']
    assert node._src == 'fav' and node._idx == 0


def test_remove_when_the_station_is_also_a_search_result(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=2, favorites=2)
    node._results = [_st(1), _st(102)]
    node.cmd_set_fav({'value': '2'})        # S102, a favorite and also result 2
    node.cmd_del_fav()
    assert _fav_urls(node) == ['http://x/101']
    assert node._src == 'res' and node._idx == 1


def test_remove_a_favorite_that_is_not_in_the_results(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node.cmd_set_fav({'value': '2'})
    node.cmd_del_fav()
    assert _fav_urls(node) == ['http://x/101']
    assert node._src == 'fav' and node._idx == -1
    node.cmd_next()                          # steps on to the first favorite
    assert node._idx == 0 and node._stations[0]['url'] == 'http://x/101'


def test_remove_something_that_is_not_a_favorite(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=1)
    node.cmd_select({'value': '1'})
    node.cmd_del_fav()
    assert len(node._favorites) == 1
    assert 'not one of your favorites' in _notices(node, 'radio_fav')[-1]


# ----------------------------------------------------------------- playing

def test_play_favorite_plays_that_slot(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=3)
    node.cmd_set_fav({'value': '2'})
    assert node._src == 'fav' and node._idx == 1
    assert node._stations[1]['url'] == 'http://x/102'
    assert node._want is True
    assert node._click_uuid == '00000102'
    assert started == [1]


def test_play_favorite_ignores_a_bad_slot(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=3)
    for bad in ({'value': '0'}, {'value': '4'}, {'value': 'x'}, {'value': '-1'}, None, {}):
        node.cmd_set_fav(bad)
    assert started == [] and node._idx == -1 and node._want is False


def test_play_with_nothing_selected_starts_favorite_one(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    assert node._idx == -1
    node.cmd_play()
    assert node._src == 'fav' and node._idx == 0
    assert node._stations[0]['url'] == 'http://x/101'
    assert started == [0]


def test_play_with_nothing_selected_and_no_favorites_starts_result_one(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=0)
    node.cmd_play()
    assert node._src == 'res' and node._idx == 0
    assert node._stations[0]['url'] == 'http://x/1'
    assert started == [0]


def test_play_with_nothing_at_all_says_so(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=0, favorites=0)
    node.cmd_play()
    assert started == [] and node._want is False
    assert 'no stations' in _notices(node, 'radio_search')[-1]


def test_play_replays_the_remembered_station(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node._cur_url = 'http://x/2'
    node._rebuild_list()
    assert node._src == 'res' and node._idx == 1
    node.cmd_play()
    assert node._idx == 1 and started == [1]


def test_a_remembered_favorite_is_found_even_if_the_saved_list_was_the_results(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node._cur_url = 'http://x/102'
    node._rebuild_list()
    assert node._src == 'fav' and node._idx == 1
    node.cmd_play()
    assert node._idx == 1 and started == [1]


def test_play_does_not_jump_away_from_a_playing_station_that_left_the_lists(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node._want = True
    node._current = _st(9)
    node._cur_url = 'http://x/9'
    node._idx = -1
    node.cmd_play()
    assert node._idx == -1 and node._src == 'res'
    assert started == [-1]


def test_next_and_previous_stay_inside_the_current_list(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=3)
    node.cmd_set_fav({'value': '1'})
    node.cmd_next()
    assert node._src == 'fav' and node._idx == 1
    node.cmd_prev()
    node.cmd_prev()                          # wraps round inside the favorites
    assert node._idx == 2 and node._stations[2]['url'] == 'http://x/103'
    node.cmd_select({'value': '1'})
    node.cmd_next()
    assert node._src == 'res' and node._stations[node._idx]['url'] == 'http://x/2'


def test_next_with_no_results_falls_back_to_the_favorites(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=0, favorites=2)
    node.cmd_next()
    assert node._src == 'fav' and node._idx == 0


def test_select_station_only_accepts_search_results(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=5)
    node.cmd_select({'value': '4'})          # only 3 search results, the 5 favorites do not count
    assert started == []
    node.cmd_select({'value': '3'})
    assert started == [2] and node._src == 'res'


# --------------------------------------------------------------- re-ordering

def test_move_favorite_up_and_down(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=3)
    node.cmd_set_fav({'value': '2'})
    node.cmd_fav_up()
    assert _fav_urls(node) == ['http://x/102', 'http://x/101', 'http://x/103']
    assert node._idx == 0                    # still pointing at the same station
    node.cmd_fav_up()                        # already first: nothing moves
    assert _fav_urls(node) == ['http://x/102', 'http://x/101', 'http://x/103']
    assert 'already the first' in _notices(node, 'radio_fav')[-1]
    node.cmd_fav_down()
    node.cmd_fav_down()
    assert _fav_urls(node) == ['http://x/101', 'http://x/103', 'http://x/102']
    node.cmd_fav_down()
    assert _fav_urls(node) == ['http://x/101', 'http://x/103', 'http://x/102']
    assert 'already the last' in _notices(node, 'radio_fav')[-1]
    assert started == [1]                    # moving never restarts the stream


def test_the_new_order_reaches_the_choices_drivers_and_disk(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=3)
    node.cmd_set_fav({'value': '3'})
    node.cmd_fav_up()
    doc = node.poly.updateJsonProfile.call_args[0][0]
    assert doc['editors'][1]['ranges'][0]['names'] == {
        '0': 'None', '1': '1. S101', '2': '2. S103', '3': '3. S102'}
    assert _last(calls, 'FAV_NO') == (2, 'S103')
    other, _c, _s = _node(tmp_path, monkeypatch, results=0, favorites=0)
    other._load_state()
    assert _fav_urls(other) == ['http://x/101', 'http://x/103', 'http://x/102']


def test_move_needs_a_favorite(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node.cmd_select({'value': '1'})
    node.cmd_fav_up()
    node.cmd_fav_down()
    assert _fav_urls(node) == ['http://x/101', 'http://x/102']
    assert 'not one of your favorites' in _notices(node, 'radio_fav')[-1]


def test_a_favorite_playing_from_the_search_results_can_be_moved(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=2, favorites=2)
    node._results = [_st(1), _st(102)]
    node.cmd_select({'value': '2'})          # S102, chosen from the search results
    node.cmd_fav_up()
    assert _fav_urls(node) == ['http://x/102', 'http://x/101']
    assert node._src == 'res' and node._idx == 1


# ------------------------------------------------------ state and drivers

def test_state_keeps_the_first_ten_favorites_and_the_source(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=0, favorites=0)
    state = {'favorites': [_st(100 + i) for i in range(1, 13)], 'results': [_st(1)],
             'volume': 40, 'output': 2, 'current_url': 'http://x/105', 'source': 'fav'}
    json.dump(state, open(os.path.join(str(tmp_path), 'radio_state.json'), 'w'))
    node._load_state()
    node._rebuild_list()
    assert len(node._favorites) == 10
    assert node._src == 'fav' and node._idx == 4
    assert node._volume == 40 and node._mode == 2


def test_state_from_before_1_1_0_still_loads(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=0, favorites=0)
    state = {'favorites': [_st(101)], 'results': [_st(1), _st(2)], 'volume': 50, 'output': 0,
             'current_url': 'http://x/2'}
    json.dump(state, open(os.path.join(str(tmp_path), 'radio_state.json'), 'w'))
    node._load_state()
    node._rebuild_list()
    assert node._src == 'res' and node._idx == 1


def test_drivers_show_the_station_and_favorite_numbers(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node._results = [_st(1), _st(102), _st(3)]
    node.cmd_set_fav({'value': '2'})         # S102 is favorite 2 and search result 2
    node.update_drivers()
    assert _last(calls, 'STATION_NO') == (2, 'S102')
    assert _last(calls, 'FAV_NO') == (2, 'S102')
    assert _last(calls, 'STATION_COUNT') == (3, None)
    node.cmd_select({'value': '3'})
    node.update_drivers()
    assert _last(calls, 'STATION_NO') == (3, 'S3')
    assert _last(calls, 'FAV_NO') == (0, None)


def test_a_new_search_leaves_the_favorites_alone(tmp_path, monkeypatch):
    node, calls, started = _node(tmp_path, monkeypatch, results=3, favorites=2)
    node.cmd_set_fav({'value': '1'})
    monkeypatch.setattr(rp, 'search_stations', lambda *a: [_st(7), _st(8)])
    node._search_busy = True
    node._do_search(1)
    assert _fav_urls(node) == ['http://x/101', 'http://x/102']
    assert [r['url'] for r in node._results] == ['http://x/7', 'http://x/8']
    assert node._src == 'fav' and node._idx == 0
