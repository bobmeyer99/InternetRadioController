"""Radio player node for the eisy Internet Radio plugin.

Searches the Radio Browser directory and plays streams with ffmpeg on either the
Bluetooth speaker (virtual_oss, /dev/dsp) or the USB-audio back jack (found by
name in /dev/sndstat, because its /dev/dspN number can change).
"""
import json
import os
import random
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import deque

import udi_interface

LOGGER = udi_interface.LOGGER
Node = udi_interface.Node

USER_AGENT = 'eisy-internet-radio/1.0.4'
SERVERS_URL = 'https://all.api.radio-browser.info/json/servers'
FALLBACK_SERVERS = ['de1.api.radio-browser.info']
BT_DEVICE = '/dev/dsp'
MAX_FAVORITES = 100
SEARCH_NOTICE_SECONDS = 60
LIST_NOTICE_MAX = 60
STATION_EDITOR_ID = 'ed_station_sel'
CLICK_MIN_GAP = 60          # seconds before the same station may be counted again (1.0.4)
UUID_RE = re.compile(r'^[0-9A-Fa-f-]{8,40}$')

# Playback state (the ST driver)
STOPPED, PLAYING, STARTING, ERROR, NO_OUTPUT = 0, 1, 2, 3, 4
STATE_TEXT = {0: 'Stopped', 1: 'Playing', 2: 'Starting', 3: 'Error', 4: 'No speaker found'}
# Output choice
OUT_AUTO, OUT_BT, OUT_JACK = 0, 1, 2
OUT_NAMES = {0: 'Auto', 1: 'Bluetooth', 2: 'Back jack'}
# Search state (the SEARCH_ST driver)
SRCH_IDLE, SRCH_BUSY, SRCH_DONE, SRCH_NONE, SRCH_FAIL = 0, 1, 2, 3, 4
SRCH_TEXT = {0: 'Idle', 1: 'Searching', 2: 'Done', 3: 'No results', 4: 'Failed'}


# ----------------------------------------------------------------- helpers

def read_sndstat(path='/dev/sndstat'):
    try:
        with open(path, 'r') as f:
            return f.read()
    except OSError:
        return ''


def find_bluetooth_device(sndstat=None, exists=os.path.exists):
    """/dev/dsp exists only while virtual_oss is serving a connected Bluetooth speaker."""
    text = read_sndstat() if sndstat is None else sndstat
    if re.search(r'^dsp:\s*<Virtual OSS>', text, re.M) and exists(BT_DEVICE):
        return BT_DEVICE
    return None


def find_jack_device(match, sndstat=None, exists=os.path.exists):
    """Find /dev/dspN for the sound card whose name contains `match`."""
    text = read_sndstat() if sndstat is None else sndstat
    needle = (match or '').strip().lower()
    if not needle:
        return None
    for m in re.finditer(r'^pcm(\d+):\s*<([^>]*)>', text, re.M):
        if needle in m.group(2).lower():
            dev = '/dev/dsp%s' % m.group(1)
            if exists(dev):
                return dev
    return None


def resolve_output(mode, jack_match, sndstat=None, exists=os.path.exists):
    """Return (device_path_or_None, kind) for the requested output mode."""
    text = read_sndstat() if sndstat is None else sndstat
    bt = find_bluetooth_device(text, exists)
    jack = find_jack_device(jack_match, text, exists)
    if mode == OUT_BT:
        return (bt, OUT_BT)
    if mode == OUT_JACK:
        return (jack, OUT_JACK)
    if bt:
        return (bt, OUT_BT)
    if jack:
        return (jack, OUT_JACK)
    return (None, OUT_AUTO)


def volume_to_gain(pct):
    try:
        pct = max(0, min(100, int(pct)))
    except (TypeError, ValueError):
        pct = 50
    return round((pct / 100.0) ** 1.6, 4)


def find_ffmpeg():
    for p in ('/usr/local/bin/ffmpeg', '/usr/bin/ffmpeg'):
        if os.path.exists(p):
            return p
    return shutil.which('ffmpeg')


def describe_search(text, by, country, count, same=False):
    """One-line, human-readable outcome of a station search (1.0.2)."""
    text = (text or '').strip()
    country = (country or '').strip()
    if not text and not country:
        what = 'top stations worldwide'
        if count <= 0:
            return 'No stations found'
        msg = 'Found %d %s' % (count, what)
    else:
        if text:
            what = ("genre '%s'" if by == 'tag' else "'%s'") % text
            if country:
                what += ' in %s' % country
        else:
            what = 'country %s' % country
        if count <= 0:
            return 'No stations found for %s' % what
        msg = 'Found %d station%s for %s' % (count, '' if count == 1 else 's', what)
    if same:
        msg += ' (same list as before)'
    return msg


def build_station_editor(stations):
    """The 'ed_station_sel' editor with one named choice per station (1.0.3).

    Choice 0 means 'no station'; choice N is stations[N-1]. Sent to the system with
    updateJsonProfile (add/replace by editor id) every time the list changes.
    """
    names = {'0': 'None'}
    for i, s in enumerate(stations or [], 1):
        names[str(i)] = ('%d. %s' % (i, s.get('name') or 'Unnamed station'))[:60]
    return {'id': STATION_EDITOR_ID,
            'ranges': [{'uom': '56', 'subset': ','.join(names.keys()), 'names': names}]}


def station_list_text(stations, limit=LIST_NOTICE_MAX):
    """One banner line listing the stations by number, or '' when there are none."""
    if not stations:
        return ''
    parts = ['%d. %s' % (i, s.get('name') or 'Unnamed station')
             for i, s in enumerate(stations[:limit], 1)]
    text = 'Stations (choose with Select Station): ' + ' | '.join(parts)
    if len(stations) > limit:
        text += ' | ...and %d more' % (len(stations) - limit)
    return text


# ------------------------------------------- stray-ffmpeg protection (1.0.1)
#
# ffmpeg is started in its own session so a stop can signal its whole group.
# The price: if the plugin process is killed (restart, crash) ffmpeg is NOT
# stopped with it, keeps playing, and nothing can reach it any more. Two
# safeguards:
#   1. a tiny watchdog shell process per stream that kills ffmpeg as soon as
#      the plugin process is gone, however it died;
#   2. a pid file, so the next start can stop a leftover ffmpeg.

WATCHDOG_SH = '''
parent=$1; child=$2; name=$3
ps -o command= -p "$child" 2>/dev/null | grep -q "$name" || exit 0
while kill -0 "$parent" 2>/dev/null; do
  kill -0 "$child" 2>/dev/null || exit 0
  sleep 1
done
kill -TERM -- "-$child" 2>/dev/null || kill -TERM "$child" 2>/dev/null
sleep 2
if kill -0 "$child" 2>/dev/null; then
  kill -KILL -- "-$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null
fi
exit 0
'''


def spawn_watchdog(parent_pid, child_pid, name='ffmpeg', sh='/bin/sh'):
    """Start a watchdog that stops `child_pid` if `parent_pid` disappears."""
    try:
        wd = subprocess.Popen([sh, '-c', WATCHDOG_SH, 'sh', str(parent_pid), str(child_pid), name],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
    except Exception as e:
        LOGGER.warning('Could not start the ffmpeg watchdog: %s', e)
        return None
    threading.Thread(target=wd.wait, daemon=True).start()   # reap it, no zombie
    return wd


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _signal_pid(pid, sig):
    """Signal the process group led by pid, else just the process. True if delivered."""
    try:
        os.killpg(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        pass
    except OSError:
        pass
    try:
        os.kill(pid, sig)
        return True
    except OSError:
        return False


def pid_is_ffmpeg(pid):
    """True only if pid is really an 'ffmpeg ... -f oss' process (guards against pid reuse)."""
    try:
        out = subprocess.run(['ps', '-o', 'command=', '-p', str(pid)], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return False
    return 'ffmpeg' in out and '-f oss' in out


def reap_stale_ffmpeg(pid_file, is_ffmpeg=pid_is_ffmpeg):
    """Stop an ffmpeg left over from a previous run. Returns True if one was stopped."""
    try:
        with open(pid_file, 'r') as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        pid = 0
    stopped = False
    if pid > 1 and pid != os.getpid() and _pid_alive(pid) and is_ffmpeg(pid):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not _signal_pid(pid, sig):
                break
            stopped = True
            for _ in range(30):
                if not _pid_alive(pid):
                    break
                time.sleep(0.1)
            if not _pid_alive(pid):
                break
    try:
        os.remove(pid_file)
    except OSError:
        pass
    return stopped


def http_get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def list_servers():
    """Radio Browser mirrors, in random order, with a built-in fallback."""
    names = []
    try:
        data = http_get_json(SERVERS_URL, 10)
        names = sorted({d['name'] for d in data if d.get('name')})
        random.shuffle(names)
    except Exception as e:
        LOGGER.warning('Could not fetch Radio Browser server list: %s', e)
    return names + [s for s in FALLBACK_SERVERS if s not in names]


def normalize_stations(data, limit):
    out, seen = [], set()
    for s in data or []:
        url = (s.get('url_resolved') or s.get('url') or '').strip()
        if not url.lower().startswith(('http://', 'https://')) or url in seen:
            continue
        seen.add(url)
        name = ' '.join((s.get('name') or '').split())[:60] or 'Unnamed station'
        out.append({
            'name': name,
            'url': url,
            'codec': s.get('codec') or '',
            'bitrate': s.get('bitrate') or 0,
            'country': s.get('countrycode') or '',
            'uuid': s.get('stationuuid') or '',
        })
        if len(out) >= limit:
            break
    return out


def search_stations(text, by, country, limit):
    errors = []
    for host in list_servers()[:3]:
        try:
            if text or country:
                q = {'limit': limit * 2, 'hidebroken': 'true', 'order': 'clickcount', 'reverse': 'true'}
                if text:
                    q['tag' if by == 'tag' else 'name'] = text
                if country:
                    q['countrycode'] = country
                url = 'https://%s/json/stations/search?%s' % (host, urllib.parse.urlencode(q))
            else:
                url = 'https://%s/json/stations/topclick/%d?hidebroken=true' % (host, limit * 2)
            return normalize_stations(http_get_json(url, 20), limit)
        except Exception as e:
            errors.append('%s: %s' % (host, e))
    raise RuntimeError('; '.join(errors) or 'no Radio Browser server answered')


def report_click(uuid, hosts=None, fetch=None):
    """Tell Radio Browser a station was played (its 'click counter', 1.0.4).

    GET https://<server>/json/url/<stationuuid> counts one click and answers
    {"ok": true, ...}. Tries up to two servers. Returns True if one confirmed it.
    Never raises: counting is a courtesy and must never disturb playback.
    """
    uuid = str(uuid or '').strip()
    if not UUID_RE.match(uuid):
        return False
    fetch = fetch or http_get_json
    try:
        names = list_servers() if hosts is None else list(hosts)
    except Exception:
        names = list(FALLBACK_SERVERS)
    for host in names[:2]:
        try:
            reply = fetch('https://%s/json/url/%s' % (host, uuid), 10)
            if isinstance(reply, dict) and reply.get('ok'):
                return True
            LOGGER.debug('Click report to %s was not accepted: %s', host, reply)
        except Exception as e:
            LOGGER.debug('Click report to %s failed: %s', host, e)
    return False


def load_json(path, default):
    try:
        with open(path, 'r') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _cmd_value(command):
    if not isinstance(command, dict):
        return None
    v = command.get('value')
    if v is None:
        q = command.get('query')
        if isinstance(q, dict) and q:
            v = next(iter(q.values()))
    return v


def _to_int(v, default=None):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _clean_station(s):
    if not isinstance(s, dict) or not str(s.get('url', '')).lower().startswith(('http://', 'https://')):
        return None
    return {
        'name': str(s.get('name') or 'Unnamed station')[:60],
        'url': str(s['url']),
        'codec': str(s.get('codec') or ''),
        'bitrate': s.get('bitrate') or 0,
        'country': str(s.get('country') or ''),
        'uuid': str(s.get('uuid') or ''),
    }


# ------------------------------------------------------------------- node

class RadioPlayer(Node):
    id = 'radio_player'
    drivers = [
        {'driver': 'ST', 'value': 0, 'uom': 25, 'name': 'Playback'},
        {'driver': 'STATION_NO', 'value': 0, 'uom': 56, 'name': 'Station'},
        {'driver': 'STATION_COUNT', 'value': 0, 'uom': 56, 'name': 'Stations in List'},
        {'driver': 'SVOL', 'value': 50, 'uom': 51, 'name': 'Volume'},
        {'driver': 'OUTPUT', 'value': 0, 'uom': 25, 'name': 'Output'},
        {'driver': 'SEARCH_ST', 'value': 0, 'uom': 25, 'name': 'Search'},
    ]

    def __init__(self, poly, primary, address, name, ctrl):
        super(RadioPlayer, self).__init__(poly, primary, address, name)
        self._ctrl = ctrl
        self._lock = threading.RLock()
        self._push_lock = threading.Lock()
        self._editor_key = None     # last station editor sent to the system
        self._proc = None
        self._token = 0
        self._want = False          # the customer wants audio playing
        self._pstate = STOPPED
        self._active_kind = 0
        self._launched = 0.0
        self._restarts = 0
        self._favorites = []
        self._results = []
        self._stations = []
        self._idx = -1
        self._current = None
        self._cur_url = ''
        self._volume = 50
        self._mode = OUT_AUTO
        self._search_busy = False
        self._srch = SRCH_IDLE      # SEARCH_ST value
        self._srch_msg = None       # text shown with it
        self._srch_seq = 0          # which search a pending notice-clear belongs to
        self._click_uuid = ''       # station the customer just chose, not yet counted (1.0.4)
        self._last_click = {}       # station uuid -> when it was last counted
        self.count_clicks = True
        self.search_text = 'jazz'
        self.search_by = 'name'
        self.country = ''
        self.max_results = 25
        self.jack_match = 'ATE1133'
        pdir = getattr(ctrl, 'persist_dir', None) or os.path.join(os.getcwd(), 'persist')
        try:
            os.makedirs(pdir, exist_ok=True)
        except OSError as e:
            LOGGER.error('Cannot create persist dir %s: %s', pdir, e)
        self._state_file = os.path.join(pdir, 'radio_state.json')
        self._pid_file = os.path.join(pdir, 'ffmpeg.pid')

    # ---- setup / settings
    def setup(self, params):
        # Stop any ffmpeg a previous run of this plugin left behind.
        try:
            if reap_stale_ffmpeg(self._pid_file):
                LOGGER.warning('Stopped an ffmpeg left running by the previous plugin process')
        except Exception as e:
            LOGGER.error('Could not check for a leftover ffmpeg: %s', e)
        self.apply_params(params)
        self._load_state()
        with self._lock:
            self._rebuild_list()
        self._publish_list()
        self.update_drivers()
        if not self._stations:
            self.search_async()

    def apply_params(self, params):
        params = params or {}
        self.search_text = str(params.get('SEARCH_TEXT', 'jazz') or '').strip()
        by = str(params.get('SEARCH_BY', 'name') or 'name').strip().lower()
        self.search_by = 'tag' if by in ('genre', 'tag') else 'name'
        cc = str(params.get('COUNTRY_CODE', '') or '').strip().upper()
        self.country = cc if re.fullmatch(r'[A-Z]{2}', cc) else ''
        n = _to_int(params.get('MAX_RESULTS'), 25)
        self.max_results = max(5, min(50, n))
        self.jack_match = str(params.get('JACK_NAME_MATCH', 'ATE1133') or 'ATE1133').strip()
        cl = str(params.get('COUNT_CLICKS', 'yes') or 'yes').strip().lower()
        self.count_clicks = cl not in ('no', 'false', '0', 'off', 'n')
        LOGGER.info('Settings: text=%r by=%s country=%r max=%d jack=%r count_clicks=%s', self.search_text,
                    self.search_by, self.country, self.max_results, self.jack_match, self.count_clicks)

    def _load_state(self):
        d = load_json(self._state_file, {})
        with self._lock:
            self._favorites = [s for s in (_clean_station(x) for x in d.get('favorites', [])) if s]
            self._results = [s for s in (_clean_station(x) for x in d.get('results', [])) if s]
            v = _to_int(d.get('volume'), 50)
            self._volume = max(0, min(100, v))
            m = _to_int(d.get('output'), OUT_AUTO)
            self._mode = m if m in (OUT_AUTO, OUT_BT, OUT_JACK) else OUT_AUTO
            self._cur_url = str(d.get('current_url') or '')

    def _save_state(self):
        try:
            save_json(self._state_file, {
                'favorites': self._favorites, 'results': self._results,
                'volume': self._volume, 'output': self._mode, 'current_url': self._cur_url,
            })
        except OSError as e:
            LOGGER.error('Could not save radio state: %s', e)

    def _write_pid(self, pid):
        try:
            with open(self._pid_file, 'w') as f:
                f.write(str(pid))
        except OSError as e:
            LOGGER.warning('Could not write %s: %s', self._pid_file, e)

    def _clear_pid(self, pid):
        """Remove the pid file, but only if it still names this pid."""
        try:
            with open(self._pid_file, 'r') as f:
                if f.read().strip() != str(pid):
                    return
            os.remove(self._pid_file)
        except OSError:
            pass

    def _rebuild_list(self):
        """Favorites first, then search results. Keeps the current station's position."""
        fav_urls = {s['url'] for s in self._favorites}
        lst = [dict(s) for s in self._favorites]
        lst += [dict(s) for s in self._results if s['url'] not in fav_urls]
        self._stations = lst
        self._idx = -1
        for i, s in enumerate(lst):
            if s['url'] == self._cur_url:
                self._idx = i
                break
        if self._idx < 0 and self._current and self._want and self._current.get('url') == self._cur_url:
            pos = len(self._favorites)
            self._stations.insert(pos, dict(self._current))
            self._idx = pos

    # ---- making the station list visible (1.0.3)
    def _publish_list(self):
        """Show the list: a banner on the config page, the log, and the node's station choices."""
        try:
            with self._lock:
                stations = [dict(s) for s in self._stations]
            text = station_list_text(stations)
            if text:
                self._notice('radio_list', text)
                LOGGER.info('Station list: %s', ' | '.join(
                    '%d. %s' % (i, s['name']) for i, s in enumerate(stations, 1)))
            else:
                self._clear_notice('radio_list')
            self._push_station_editor(stations)
        except Exception as e:
            LOGGER.error('Could not publish the station list: %s', e)

    def _push_station_editor(self, stations):
        editor = build_station_editor(stations)
        key = json.dumps(editor, sort_keys=True)
        with self._lock:
            if key == self._editor_key:
                return
            self._editor_key = key
        # updateJsonProfile(waitResponse) blocks, so never run it on the caller's thread.
        threading.Thread(target=self._send_editor, args=(editor, key), daemon=True).start()

    def _send_editor(self, editor, key):
        with self._push_lock:
            try:
                resp = self.poly.updateJsonProfile({'editors': [editor]}, {'waitResponse': True})
                n = len(editor['ranges'][0]['names']) - 1
                LOGGER.info('Station choices updated (%d stations): %s', n, resp)
            except Exception as e:
                LOGGER.warning('Could not update the station choices: %s', e)
                with self._lock:
                    if self._editor_key == key:
                        self._editor_key = None     # try again next time

    # ---- drivers / notices
    def _set(self, driver, value, text=None, force=False):
        try:
            kw = {}
            if text:
                kw['text'] = text
            if force:
                kw['force'] = True
            self.setDriver(driver, value, **kw)
        except TypeError:
            self.setDriver(driver, value)
        except Exception as e:
            LOGGER.error('setDriver %s failed: %s', driver, e)

    def _set_st(self):
        text = STATE_TEXT.get(self._pstate)
        if self._pstate == PLAYING and self._active_kind in OUT_NAMES:
            text = 'Playing on %s' % OUT_NAMES[self._active_kind]
        self._set('ST', self._pstate, text)

    def _set_search(self, state, msg=None):
        """Show the search state (and an outcome message) on the node."""
        self._srch = state
        self._srch_msg = msg
        self._set('SEARCH_ST', state, msg or SRCH_TEXT.get(state), force=True)

    def update_drivers(self):
        with self._lock:
            self._set_st()
            name = self._stations[self._idx]['name'] if 0 <= self._idx < len(self._stations) else None
            self._set('STATION_NO', self._idx + 1 if self._idx >= 0 else 0, name)
            self._set('STATION_COUNT', len(self._stations))
            self._set('SVOL', self._volume)
            self._set('OUTPUT', self._mode)
            self._set('SEARCH_ST', self._srch, self._srch_msg or SRCH_TEXT.get(self._srch))

    def _set_state(self, st):
        self._pstate = st
        self._set_st()

    def _notice(self, key, text):
        try:
            self.poly.Notices[key] = text
        except Exception as e:
            LOGGER.warning('Notice failed: %s', e)

    def _clear_notice(self, key):
        try:
            self.poly.Notices.delete(key)
        except Exception:
            pass

    # ---- playback
    def _kill_proc(self):
        with self._lock:
            proc = self._proc
            self._proc = None
            self._token += 1
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            for sig, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                except Exception:
                    try:
                        proc.send_signal(sig)
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self._clear_pid(proc.pid)

    def _start_stream(self):
        """(Re)start ffmpeg on the current station and the chosen output."""
        with self._lock:
            self._kill_proc()
            if not (0 <= self._idx < len(self._stations)):
                self._want = False
                self._active_kind = 0
                self._set_state(STOPPED)
                return
            station = self._stations[self._idx]
            dev, kind = resolve_output(self._mode, self.jack_match)
            if not dev:
                self._active_kind = 0
                self._set_state(NO_OUTPUT)
                if self._mode == OUT_BT:
                    why = 'No Bluetooth speaker is connected.'
                elif self._mode == OUT_JACK:
                    why = 'The back earphone jack (USB audio) was not found.'
                else:
                    why = 'No Bluetooth speaker is connected and the back jack was not found.'
                self._notice('radio_output', why + ' Playback will resume automatically when one appears.')
                return
            self._clear_notice('radio_output')
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                self._want = False
                self._set_state(ERROR)
                self._notice('radio_stream', 'ffmpeg was not found on this system.')
                return
            cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostats',
                   '-protocol_whitelist', 'http,https,tcp,tls,crypto',
                   '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5',
                   '-rw_timeout', '20000000',
                   '-i', station['url'], '-vn',
                   '-af', 'volume@v=%s:eval=once' % volume_to_gain(self._volume),
                   '-ar', '48000', '-ac', '2', '-f', 'oss', dev]
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, close_fds=True, start_new_session=True)
            except Exception as e:
                LOGGER.error('Could not start ffmpeg: %s', e)
                self._want = False
                self._set_state(ERROR)
                self._notice('radio_stream', 'Could not start playback: %s' % e)
                return
            self._proc = proc
            self._write_pid(proc.pid)
            spawn_watchdog(os.getpid(), proc.pid)
            self._token += 1
            token = self._token
            self._active_kind = kind
            self._launched = time.time()
            self._cur_url = station['url']
            self._current = dict(station)
            self._save_state()
            self._set_state(STARTING)
            self.update_drivers()
            LOGGER.info('Playing "%s" on %s (%s)', station['name'], dev, OUT_NAMES.get(kind))
        threading.Thread(target=self._watch, args=(proc, token), daemon=True).start()
        t = threading.Timer(4.0, self._mark_playing, (token,))
        t.daemon = True
        t.start()

    def _watch(self, proc, token):
        tail = deque(maxlen=8)
        try:
            for raw in proc.stderr:
                line = raw.decode('utf-8', 'replace').strip()
                if line:
                    tail.append(line)
                    LOGGER.debug('ffmpeg: %s', line)
        except Exception:
            pass
        rc = proc.wait()
        self._clear_pid(proc.pid)
        self._on_exit(token, rc, list(tail))

    def _mark_playing(self, token):
        click = None
        with self._lock:
            if token == self._token and self._proc is not None and self._proc.poll() is None:
                self._clear_notice('radio_stream')
                self._set_state(PLAYING)
                click = self._take_click()
        if click:
            threading.Thread(target=self._send_click, args=(click,), daemon=True).start()

    # ---- Radio Browser click counter (1.0.4)
    def _queue_click(self):
        """Remember that the customer just chose the current station (lock held)."""
        s = self._stations[self._idx] if 0 <= self._idx < len(self._stations) else None
        self._click_uuid = (s.get('uuid') or '') if s else ''

    def _take_click(self):
        """The station uuid to report now, or None (lock held).

        Only a deliberate start leaves a click queued, so retries, auto-resume and
        output changes never count. The same station is not counted twice in a minute.
        """
        uuid, self._click_uuid = self._click_uuid, ''
        if not uuid or not self.count_clicks:
            return None
        if not self._current or self._current.get('uuid') != uuid:
            return None
        now = time.time()
        if now - self._last_click.get(uuid, 0) < CLICK_MIN_GAP:
            return None
        if len(self._last_click) > 200:
            self._last_click.clear()
        self._last_click[uuid] = now
        return uuid

    def _send_click(self, uuid):
        try:
            ok = report_click(uuid)
            LOGGER.info('Radio Browser click %s for station %s',
                        'recorded' if ok else 'could not be recorded', uuid)
        except Exception as e:
            LOGGER.debug('Click report failed: %s', e)

    def _on_exit(self, token, rc, tail):
        with self._lock:
            if token != self._token:
                return  # stopped or replaced on purpose
            self._proc = None
            if not self._want:
                self._set_state(STOPPED)
                return
            if time.time() - self._launched > 60:
                self._restarts = 0
            self._restarts += 1
            n = self._restarts
            last = tail[-1] if tail else 'exit code %s' % rc
        LOGGER.warning('Stream ended (rc=%s, attempt %d): %s', rc, n, last)
        if n <= 3:
            with self._lock:
                self._set_state(STARTING)
            time.sleep(3)
            with self._lock:
                if self._token != token or not self._want or self._proc is not None:
                    return
            self._start_stream()
        else:
            with self._lock:
                self._want = False
                self._active_kind = 0
                self._set_state(ERROR)
                self._notice('radio_stream', 'The station stopped and could not be restarted: %s' % last)

    def _send_volume(self):
        with self._lock:
            proc = self._proc
            gain = volume_to_gain(self._volume)
        if proc is not None and proc.poll() is None and proc.stdin:
            try:
                proc.stdin.write(('cvolume@v -1 volume %s\n' % gain).encode())
                proc.stdin.flush()
            except Exception as e:
                LOGGER.warning('Live volume change failed: %s', e)

    def poll(self):
        """Called from the controller's short poll."""
        with self._lock:
            if not self._want:
                return
            waiting = self._pstate == NO_OUTPUT
            bt_gone = (self._active_kind == OUT_BT and self._proc is not None
                       and find_bluetooth_device() is None)
        if waiting:
            self._start_stream()
        elif bt_gone:
            LOGGER.warning('Bluetooth speaker went away; restarting on the available output')
            self._start_stream()

    def shutdown(self):
        with self._lock:
            self._want = False
        self._kill_proc()

    # ---- search
    def search_async(self):
        """Start a station search in the background. Returns False if one is already running."""
        with self._lock:
            if self._search_busy:
                LOGGER.info('Search requested while another search is still running')
                return False
            self._search_busy = True
            self._srch_seq += 1
            seq = self._srch_seq
            self._set_search(SRCH_BUSY, 'Searching for %s...' % (
                ('"%s"' % self.search_text) if self.search_text else 'top stations'))
        self._notice('radio_search', 'Searching for stations...')
        threading.Thread(target=self._do_search, args=(seq,), daemon=True).start()
        return True

    def _expire_search_notice(self, seq):
        """Remove the result banner after a while, unless a newer search has started."""
        with self._lock:
            if seq != self._srch_seq or self._search_busy:
                return
        self._clear_notice('radio_search')

    def _do_search(self, seq=None):
        state, msg = SRCH_FAIL, 'Search failed'
        keep_notice = False
        try:
            LOGGER.info('Searching Radio Browser: text=%r by=%s country=%r', self.search_text,
                        self.search_by, self.country)
            found = search_stations(self.search_text, self.search_by, self.country, self.max_results)
            with self._lock:
                old = [s['url'] for s in self._results]
                if found:
                    self._results = found
                    self._rebuild_list()
                    self._save_state()
                kept = len(self._stations)
            same = bool(old) and old == [s['url'] for s in found]
            msg = describe_search(self.search_text, self.search_by, self.country, len(found), same)
            state = SRCH_DONE if found else SRCH_NONE
            if not found:
                # 1.0.3: a search that finds nothing keeps the current list.
                msg += '.'
                if kept:
                    msg += ' Your previous list of %d station%s was kept.' % (kept, '' if kept == 1 else 's')
                msg += ' Change SEARCH_TEXT and search again.'
                keep_notice = True
            LOGGER.info('Search result: %s', msg)
            if found:
                self._publish_list()
        except Exception as e:
            LOGGER.error('Station search failed: %s', e)
            msg = ('Station search failed: %s' % e)[:200]
            keep_notice = True
        finally:
            with self._lock:
                self._search_busy = False
                self._set_search(state, msg)
            self._notice('radio_search', msg)
            if not keep_notice:
                t = threading.Timer(SEARCH_NOTICE_SECONDS, self._expire_search_notice, (seq,))
                t.daemon = True
                t.start()
            self.update_drivers()

    # ---- commands (each is called as fun(self, command))
    def cmd_play(self, command=None):
        with self._lock:
            if not self._stations:
                self._notice('radio_search', 'The station list is empty. Press Search Stations first.')
                return
            if self._idx < 0:
                self._idx = 0
            self._want = True
            self._restarts = 0
            self._queue_click()
        self._start_stream()

    def cmd_stop(self, command=None):
        with self._lock:
            self._want = False
            self._click_uuid = ''
        self._kill_proc()
        with self._lock:
            self._active_kind = 0
            self._set_state(STOPPED)
        self._clear_notice('radio_output')
        self._clear_notice('radio_stream')

    def _step(self, delta):
        with self._lock:
            n = len(self._stations)
            if not n:
                self._notice('radio_search', 'The station list is empty. Press Search Stations first.')
                return
            if self._idx < 0:
                self._idx = 0 if delta > 0 else n - 1
            else:
                self._idx = (self._idx + delta) % n
            self._want = True
            self._restarts = 0
            self._queue_click()
        self._start_stream()

    def cmd_next(self, command=None):
        self._step(1)

    def cmd_prev(self, command=None):
        self._step(-1)

    def cmd_select(self, command=None):
        n = _to_int(_cmd_value(command))
        with self._lock:
            if n is None or not (1 <= n <= len(self._stations)):
                LOGGER.warning('Select Station: %r is not between 1 and %d', n, len(self._stations))
                return
            self._idx = n - 1
            self._want = True
            self._restarts = 0
            self._queue_click()
        self._start_stream()

    def cmd_volume(self, command=None):
        v = _to_int(_cmd_value(command))
        if v is None:
            return
        with self._lock:
            self._volume = max(0, min(100, v))
            self._save_state()
        self._set('SVOL', self._volume)
        self._send_volume()

    def cmd_output(self, command=None):
        m = _to_int(_cmd_value(command))
        if m not in (OUT_AUTO, OUT_BT, OUT_JACK):
            return
        with self._lock:
            self._mode = m
            self._save_state()
            playing = self._want
        self._set('OUTPUT', m)
        if playing:
            self._start_stream()

    def cmd_save_fav(self, command=None):
        with self._lock:
            if not (0 <= self._idx < len(self._stations)):
                LOGGER.warning('Save to Favorites: no station selected')
                return
            s = self._stations[self._idx]
            if any(f['url'] == s['url'] for f in self._favorites):
                return
            if len(self._favorites) >= MAX_FAVORITES:
                self._notice('radio_search', 'Favorites are full (%d).' % MAX_FAVORITES)
                return
            self._favorites.append(_clean_station(s))
            self._cur_url = s['url']
            self._rebuild_list()
            self._save_state()
        self._publish_list()
        self.update_drivers()

    def cmd_del_fav(self, command=None):
        with self._lock:
            if not (0 <= self._idx < len(self._stations)):
                return
            url = self._stations[self._idx]['url']
            self._favorites = [f for f in self._favorites if f['url'] != url]
            self._cur_url = url
            self._rebuild_list()
            self._save_state()
        self._publish_list()
        self.update_drivers()

    def cmd_search(self, command=None):
        self.search_async()

    commands = {
        'PLAYSTN': cmd_play,
        'STOPSTN': cmd_stop,
        'NEXTSTN': cmd_next,
        'PREVSTN': cmd_prev,
        'SETSTN': cmd_select,
        'SETVOL': cmd_volume,
        'SETOUT': cmd_output,
        'SAVEFAV': cmd_save_fav,
        'DELFAV': cmd_del_fav,
        'SEARCH': cmd_search,
    }
