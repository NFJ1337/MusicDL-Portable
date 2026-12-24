'''
Function:
    A modern web-based music search / download / player powered by musicdl.

    The hard, slow part of musicdl is search: for every track it resolves the real
    audio URL (network round-trips), which is why a naive blocking call feels frozen.
    This server never blocks on that. It drives musicdl's per-result `_search` itself,
    watches the shared result list grow, and streams every track to the browser the
    instant it is resolved (Server-Sent Events). A per-source watchdog abandons any
    source that hangs, so one stuck platform can never freeze the whole UI.

Author:
    Built on top of CharlesPikachu/musicdl.
'''
import os
import re
import time
import uuid
import json
import hashlib
import logging
import queue
import threading
import requests
from flask import Flask, request, Response, jsonify, send_file, send_from_directory, stream_with_context
from urllib.parse import urlparse

from musicdl import musicdl
from musicdl.modules.utils import SongInfo


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, 'static')


def _default_download_directory():
    configured = os.environ.get('MUSICDL_DEFAULT_DOWNLOAD_DIR')
    if configured:
        return os.path.abspath(os.path.expandvars(os.path.expanduser(configured.strip('"'))))
    from platformdirs import user_music_dir
    return os.path.join(user_music_dir(), 'Musicdl')


DEFAULT_DOWNLOAD_DIR = _default_download_directory()
DOWNLOAD_DIR = os.environ.get('MUSICDL_DOWNLOAD_DIR') or DEFAULT_DOWNLOAD_DIR
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
LOGGER = logging.getLogger(__name__)

# All sources exposed by the desktop UI. NetEase, QQ and Kugou are the defaults.
SUPPORTED_SOURCES = {
    'NeteaseMusicClient': {'label': '网易云音乐', 'short': 'Netease', 'default': True},
    'QQMusicClient':      {'label': 'QQ音乐',   'short': 'QQ',      'default': True},
    'KugouMusicClient':   {'label': '酷狗音乐', 'short': 'Kugou',   'default': True},
    'KuwoMusicClient':    {'label': '酷我音乐', 'short': 'Kuwo',    'default': False},
    'JooxMusicClient':    {'label': 'JOOX',     'short': 'JOOX',    'default': False},
    'MiguMusicClient':    {'label': '咪咕音乐', 'short': 'Migu',    'default': False},
    'QianqianMusicClient':{'label': '千千音乐', 'short': 'Qianqian', 'default': False},
}
SOURCE_ORDER = [
    'NeteaseMusicClient', 'QQMusicClient', 'KugouMusicClient', 'KuwoMusicClient',
    'JooxMusicClient', 'MiguMusicClient', 'QianqianMusicClient',
]
SOURCE_KEY_TO_ID = {
    'netease': 'NeteaseMusicClient',
    'qq': 'QQMusicClient',
    'kugou': 'KugouMusicClient',
    'kuwo': 'KuwoMusicClient',
    'joox': 'JooxMusicClient',
    'migu': 'MiguMusicClient',
    'qianqian': 'QianqianMusicClient',
}

SEARCH_SIZE_PER_SOURCE = 8       # how many tracks to try to resolve per source
PER_SOURCE_TIMEOUT = 55          # seconds before a hanging source is abandoned
SOURCE_SEARCH_SIZE_OVERRIDES = {
    'KugouMusicClient': 4,
    'QianqianMusicClient': 5,
}
SOURCE_TIMEOUTS = {
    'KugouMusicClient': 80,
    'QianqianMusicClient': 50,
    'QQMusicClient': 70,
    'JooxMusicClient': 70,
}
SETTINGS_FILE = os.environ.get('MUSICDL_SETTINGS_FILE') or os.path.join(HERE, 'settings.json')
RESULT_EXT_TO_MIME = {
    'mp3': 'audio/mpeg', 'flac': 'audio/flac', 'wav': 'audio/wav',
    'm4a': 'audio/mp4', 'aac': 'audio/aac', 'ape': 'audio/x-ape', 'ogg': 'audio/ogg',
}

DEFAULT_SETTINGS = {
    'volume': 0.75,
    'muted': False,
    'sources': None,
    'avatar': '',
    'close_behavior': 'ask',
    'download_dir': DEFAULT_DOWNLOAD_DIR,
}
CLOSE_BEHAVIORS = {'ask', 'hide_to_tray', 'exit'}
SETTINGS_LOCK = threading.Lock()
MAX_AVATAR_DATA_URL_LENGTH = 5 * 1024 * 1024
AVATAR_DATA_URL_PREFIXES = {
    'data:image/png;base64',
    'data:image/jpeg;base64',
    'data:image/webp;base64',
    'data:image/gif;base64',
}


def _normalize_avatar(value):
    """Accept only a bounded, locally persisted image data URL."""
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value or len(value) > MAX_AVATAR_DATA_URL_LENGTH:
        return ''
    prefix, separator, payload = value.partition(',')
    if not separator or prefix.lower() not in AVATAR_DATA_URL_PREFIXES or not payload:
        return ''
    if not re.fullmatch(r'[A-Za-z0-9+/]+={0,2}', payload):
        return ''
    return value


def _normalize_download_directory(value, fallback=DEFAULT_DOWNLOAD_DIR):
    if not isinstance(value, str) or not value.strip():
        return fallback
    expanded = os.path.expandvars(os.path.expanduser(value.strip().strip('"')))
    if not os.path.isabs(expanded):
        return fallback
    return os.path.abspath(os.path.normpath(expanded))


def _normalize_settings(raw):
    raw = raw if isinstance(raw, dict) else {}
    try:
        volume = float(raw.get('volume', DEFAULT_SETTINGS['volume']))
    except (TypeError, ValueError):
        volume = DEFAULT_SETTINGS['volume']
    volume = min(1.0, max(0.0, volume))
    sources = raw.get('sources')
    if isinstance(sources, list):
        sources = [s for s in sources if isinstance(s, str) and s in SUPPORTED_SOURCES]
        sources = list(dict.fromkeys(sources)) or None
    else:
        sources = None
    close_behavior = str(raw.get('close_behavior', DEFAULT_SETTINGS['close_behavior'])).strip().lower()
    if close_behavior not in CLOSE_BEHAVIORS:
        close_behavior = DEFAULT_SETTINGS['close_behavior']
    return {
        'volume': volume,
        'muted': bool(raw.get('muted', DEFAULT_SETTINGS['muted'])),
        'sources': sources,
        'avatar': _normalize_avatar(raw.get('avatar', DEFAULT_SETTINGS['avatar'])),
        'close_behavior': close_behavior,
        'download_dir': _normalize_download_directory(
            raw.get('download_dir', DEFAULT_SETTINGS['download_dir'])
        ),
    }


def _load_settings():
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as fp:
            return _normalize_settings(json.load(fp))
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_SETTINGS)


def _save_settings(settings):
    os.makedirs(os.path.dirname(os.path.abspath(SETTINGS_FILE)), exist_ok=True)
    tmp_path = SETTINGS_FILE + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as fp:
        json.dump(settings, fp, ensure_ascii=False, indent=2)
    os.replace(tmp_path, SETTINGS_FILE)


def _match_text(value):
    return re.sub(r'[\W_]+', '', str(value or '').lower(), flags=re.UNICODE)


def _resolve_score(payload, title, artist):
    score = 0
    result_title = _match_text(payload.get('song_name'))
    result_artist = _match_text(payload.get('singers'))
    wanted_title = _match_text(title)
    wanted_artist = _match_text(artist)
    if wanted_title and result_title == wanted_title:
        score += 2
    elif wanted_title and (wanted_title in result_title or result_title in wanted_title):
        score += 1
    if wanted_artist and result_artist == wanted_artist:
        score += 2
    elif wanted_artist and (wanted_artist in result_artist or result_artist in wanted_artist):
        score += 1
    return score


# ---------------------------------------------------------------------------
# musicdl client manager (one MusicClient, lazily built, holds all sources)
# ---------------------------------------------------------------------------
class ClientManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._mc = None

    def _build(self):
        cfg = {s: {'search_size_per_source': SEARCH_SIZE_PER_SOURCE, 'disable_print': True}
               for s in SUPPORTED_SOURCES}
        for source, size in SOURCE_SEARCH_SIZE_OVERRIDES.items():
            if source in cfg:
                cfg[source]['search_size_per_source'] = size
        return musicdl.MusicClient(music_sources=list(SUPPORTED_SOURCES.keys()),
                                   init_music_clients_cfg=cfg)

    def client(self, source):
        with self._lock:
            if self._mc is None:
                self._mc = self._build()
        return self._mc.music_clients[source]


MANAGER = ClientManager()


# ---------------------------------------------------------------------------
# in-memory registry: token -> resolved track (so play/download need no re-search)
# ---------------------------------------------------------------------------
class TrackRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._tracks = {}

    def add(self, song_info, source):
        token = uuid.uuid4().hex[:16]
        client = MANAGER.client(source)
        headers = dict(getattr(client, 'default_download_headers', {}) or {})
        headers.update(dict(getattr(song_info, 'default_download_headers', {}) or {}))
        cookies = dict(getattr(client, 'default_download_cookies', {}) or {})
        cookies.update(dict(getattr(song_info, 'default_download_cookies', {}) or {}))
        with self._lock:
            self._tracks[token] = {
                'song_info': song_info,
                'source': source,
                'headers': headers,
                'cookies': cookies,
            }
        return token

    def get(self, token):
        with self._lock:
            return self._tracks.get(token)


REGISTRY = TrackRegistry()


class _NullProgress:
    '''A no-op stand-in for rich.Progress so we can call musicdl's `_search`
    without rendering anything to a terminal.'''
    def add_task(self, *a, **k): return 0
    def update(self, *a, **k): pass
    def advance(self, *a, **k): pass
    def __getattr__(self, _): return lambda *a, **k: None


def _track_payload(song_info, token):
    '''Serialize a SongInfo into the minimal JSON the frontend needs.'''
    def s(v):
        return '' if v is None else str(v)
    ext = s(song_info.ext).lower().lstrip('.')
    return {
        'token': token,
        'identifier': s(getattr(song_info, 'identifier', '')),
        'source_id': s(song_info.source),
        'source': SUPPORTED_SOURCES.get(s(song_info.source), {}).get('short', s(song_info.source)),
        'source_label': SUPPORTED_SOURCES.get(s(song_info.source), {}).get('label', s(song_info.source)),
        'song_name': s(song_info.song_name) or '未知曲目',
        'singers': s(song_info.singers) or '未知艺人',
        'album': s(song_info.album),
        'ext': ext,
        'file_size': s(song_info.file_size),
        'duration': s(song_info.duration),
        'cover_url': s(song_info.cover_url),
        'has_lyric': bool(getattr(song_info, 'lyric', None)),
        'lossless': ext in {'flac', 'wav', 'ape', 'alac'},
    }


# ---------------------------------------------------------------------------
# streaming search: drive musicdl per result, emit each track as it resolves
# ---------------------------------------------------------------------------
def search_stream(keyword, sources, timeout_override=None):
    '''Generator yielding SSE messages. Every source runs concurrently; each
    resolved track is pushed the moment musicdl appends it to its result list.'''
    out = queue.Queue()
    seen_identifiers = set()
    seen_lock = threading.Lock()
    active = {'n': 0}

    def emit(event, data):
        out.put(f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n')

    def run_source(source):
        try:
            client = MANAGER.client(source)
            progress = _NullProgress()
            try:
                search_urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
            except Exception as err:
                emit('source_error', {'source': source, 'message': str(err)})
                return
            buckets = [[] for _ in search_urls]
            threads = []
            for i, url in enumerate(search_urls):
                t = threading.Thread(
                    target=_safe_search,
                    args=(client, keyword, url, buckets[i], progress),
                    daemon=True,
                )
                t.start()
                threads.append(t)

            source_timeout = (
                float(timeout_override)
                if timeout_override is not None
                else SOURCE_TIMEOUTS.get(source, PER_SOURCE_TIMEOUT)
            )
            deadline = time.time() + source_timeout
            cursors = [0] * len(buckets)
            count = 0
            while True:
                drained = _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
                count += drained
                alive = any(t.is_alive() for t in threads)
                if not alive or time.time() > deadline:
                    break
                time.sleep(0.12)
            # final flush of anything that landed at the very end
            count += _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
            timed_out = any(t.is_alive() for t in threads)
            emit('source_done', {'source': source, 'count': count, 'timed_out': timed_out})
        except Exception as err:
            emit('source_error', {'source': source, 'message': str(err)})
        finally:
            with seen_lock:
                active['n'] -= 1
                if active['n'] == 0:
                    out.put(None)  # sentinel: all sources finished

    valid = [s for s in SOURCE_ORDER if s in sources]
    if not valid:
        yield 'event: done\ndata: {"count": 0}\n\n'
        return

    active['n'] = len(valid)
    for source in valid:
        emit('source_start', {'source': source,
                              'label': SUPPORTED_SOURCES[source]['label']})
        threading.Thread(target=run_source, args=(source,), daemon=True).start()

    total = 0
    while True:
        msg = out.get()
        if msg is None:
            break
        if msg.startswith('event: result'):
            total += 1
        yield msg
    yield f'event: done\ndata: {{"count": {total}}}\n\n'


def _safe_search(client, keyword, url, bucket, progress):
    try:
        client._search(keyword=keyword, search_url=url, request_overrides={},
                        song_infos=bucket, progress=progress)
    except Exception as err:
        # Keep one failing source/URL from taking down the streaming search.
        print(f'musicdl search error: {type(err).__name__}: {err}', flush=True)


def _drain(buckets, cursors, source, seen, lock, emit):
    '''Emit every newly-appeared track across all page buckets; dedup by id.'''
    emitted = 0
    for i, bucket in enumerate(buckets):
        while cursors[i] < len(bucket):
            song_info = bucket[cursors[i]]
            cursors[i] += 1
            try:
                ident = str(getattr(song_info, 'identifier', None))
                with lock:
                    if ident in seen:
                        continue
                    seen.add(ident)
                token = REGISTRY.add(song_info, source)
                emit('result', _track_payload(song_info, token))
                emitted += 1
            except Exception:
                continue
    return emitted


# ---------------------------------------------------------------------------
# downloads: chunked, with live progress, using the musicdl-resolved URL
# ---------------------------------------------------------------------------
DOWNLOADS = {}
DL_LOCK = threading.Lock()


def _safe_name(name):
    name = re.sub(r'[\\/:*?"<>|]', '_', name or 'track').strip()
    return name[:120] or 'track'


def run_download(download_id, token):
    entry = REGISTRY.get(token)
    if not entry:
        _set_dl(download_id, status='error', message='曲目已过期，请重新搜索')
        return
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        _set_dl(download_id, status='error', message='该曲目没有可用的下载地址')
        return

    sub = DOWNLOAD_DIR
    os.makedirs(sub, exist_ok=True)
    ext = (str(song.ext) or 'mp3').lstrip('.')
    fname = f"{_safe_name(str(song.song_name))} - {_safe_name(str(song.singers))}.{ext}"
    path = os.path.join(sub, fname)

    try:
        with requests.get(url, headers=entry['headers'], cookies=entry['cookies'],
                          stream=True, timeout=(10, 30), verify=False) as resp:
            resp.raise_for_status()
            total = int(float(resp.headers.get('Content-Length', 0) or 0))
            if total <= 0:
                total = int(getattr(song, 'file_size_bytes', 0) or 0)
            _set_dl(download_id, status='downloading', total=total, downloaded=0,
                    name=fname, path=path)
            done = 0
            last = time.time()
            last_bytes = 0
            tmp = path + '.part'
            with open(tmp, 'wb') as fp:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    fp.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last >= 0.25:
                        speed = (done - last_bytes) / (now - last)
                        _set_dl(download_id, downloaded=done, total=total, speed=speed)
                        last, last_bytes = now, done
            os.replace(tmp, path)
            _write_download_lyric(path, getattr(song, 'lyric', '') or '')
            _set_dl(download_id, status='done', downloaded=done,
                    total=total or done, speed=0, name=fname, path=path)
    except Exception as err:
        _set_dl(download_id, status='error', message=str(err))


def _set_dl(download_id, **fields):
    with DL_LOCK:
        rec = DOWNLOADS.setdefault(download_id, {})
        rec.update(fields)
        rec['updated'] = time.time()


def _get_dl(download_id):
    with DL_LOCK:
        return dict(DOWNLOADS.get(download_id, {}))


SOURCE_BY_DOWNLOAD_FOLDER = {
    str(meta.get('short') or '').lower(): (source_id, meta)
    for source_id, meta in SUPPORTED_SOURCES.items()
}
LOSSLESS_DOWNLOAD_EXTS = {'flac', 'wav', 'ape', 'alac', 'aiff'}
DOWNLOAD_LYRIC_LOCK = threading.Lock()
DOWNLOAD_COVER_LOCK = threading.Lock()


def _format_file_size(size_bytes):
    size = float(size_bytes or 0)
    if size >= 1024 ** 3:
        return f'{size / (1024 ** 3):.2f} GB'
    return f'{size / (1024 ** 2):.2f} MB'


def _download_library_records():
    root = os.path.realpath(os.path.abspath(DOWNLOAD_DIR))
    if not os.path.isdir(root):
        return root, []
    records = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not name.startswith('.')]
        for filename in filenames:
            ext = os.path.splitext(filename)[1].lstrip('.').lower()
            if ext not in RESULT_EXT_TO_MIME:
                continue
            path = os.path.realpath(os.path.join(dirpath, filename))
            try:
                if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
                    continue
                stat = os.stat(path)
            except OSError:
                continue
            rel_path = os.path.relpath(path, root).replace('\\', '/')
            parts = rel_path.split('/')
            folder = parts[0] if len(parts) > 1 else ''
            source_id, source_meta = SOURCE_BY_DOWNLOAD_FOLDER.get(folder.lower(), ('LocalDownload', {}))
            stem = os.path.splitext(filename)[0]
            if ' - ' in stem:
                title, artist = stem.rsplit(' - ', 1)
            else:
                title, artist = stem, ''
            records.append({
                'id': hashlib.sha1(rel_path.encode('utf-8')).hexdigest()[:16],
                'filename': filename,
                'relative_path': rel_path,
                'folder': folder,
                'source_id': source_id,
                'source_label': source_meta.get('label') or '本地下载',
                'title': title.strip() or stem,
                'artist': artist.strip(),
                'ext': ext,
                'lossless': ext in LOSSLESS_DOWNLOAD_EXTS,
                'size_bytes': stat.st_size,
                'size_label': _format_file_size(stat.st_size),
                'modified': int(stat.st_mtime),
            })
    records.sort(key=lambda item: (-item['modified'], item['title'].lower()))
    return root, records


def _resolve_download_library_file(download_id):
    root, records = _download_library_records()
    record = next((item for item in records if item['id'] == download_id), None)
    if record is None:
        return root, None, None
    path = os.path.realpath(os.path.join(root, *record['relative_path'].split('/')))
    try:
        if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
            return root, None, None
    except OSError:
        return root, None, None
    return root, path, record


def _download_lyric_path(audio_path):
    return os.path.splitext(audio_path)[0] + '.lrc'


def _download_cover_path(audio_path):
    return os.path.splitext(audio_path)[0] + '.cover.jpg'


def _download_mid_path(audio_path):
    return os.path.splitext(audio_path)[0] + '.qqmid'


def _download_qq_mid(audio_path, title, artist):
    mid_path = _download_mid_path(audio_path)
    try:
        if os.path.isfile(mid_path):
            with open(mid_path, 'r', encoding='utf-8') as fp:
                cached = fp.read().strip()
            if re.fullmatch(r'[A-Za-z0-9]{8,24}', cached):
                return cached
    except OSError:
        pass
    mid = _fast_qq_mid(title, artist)
    if mid:
        try:
            with open(mid_path, 'w', encoding='utf-8') as fp:
                fp.write(mid)
        except OSError:
            pass
    return mid


def _write_download_lyric(audio_path, lyric):
    text = str(lyric or '').strip()
    if not text or text.upper() == 'NULL':
        return ''
    lyric_path = _download_lyric_path(audio_path)
    try:
        tmp_path = lyric_path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8', newline='\n') as fp:
            fp.write(text)
        os.replace(tmp_path, lyric_path)
    except OSError as exc:
        LOGGER.info('Unable to save download lyric %s: %s', lyric_path, exc)
    return text


def _write_download_cover(audio_path, image_bytes):
    if not image_bytes or len(image_bytes) < 256:
        return False
    cover_path = _download_cover_path(audio_path)
    try:
        tmp_path = cover_path + '.tmp'
        with open(tmp_path, 'wb') as fp:
            fp.write(image_bytes)
        os.replace(tmp_path, cover_path)
        return True
    except OSError as exc:
        LOGGER.info('Unable to save download cover %s: %s', cover_path, exc)
        return False


def _fetch_qq_cover_for_download(mid):
    if not mid:
        return None
    try:
        metadata = _fetch_qq_song_metadata(mid)
        album_mid = str(((metadata.get('album') or {}).get('mid')) or '')
        cover_url = f'https://y.gtimg.cn/music/photo_new/T002R800x800M000{album_mid}.jpg'
        if _is_valid_qq_cover_url(cover_url):
            response = requests.get(cover_url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=(3, 8))
            response.raise_for_status()
            if response.content and 'image' in str(response.headers.get('Content-Type') or '').lower():
                return response.content
    except Exception as exc:
        LOGGER.info('Download cover metadata lookup unavailable for mid=%s: %s', mid, exc)

    try:
        response = requests.get(
            'https://api.xunhuisi.store/API/QQMusic/Song.php',
            params={'mid': mid, 'type': 'json'},
            headers={'User-Agent': 'Mozilla/5.0'},
            timeout=(3, 7),
        )
        response.raise_for_status()
        cover_url = str(response.json().get('cover') or '')
        if cover_url.startswith(('http://', 'https://')):
            image = requests.get(cover_url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=(3, 8))
            image.raise_for_status()
            return image.content
    except Exception as exc:
        LOGGER.info('Download cover fallback unavailable for mid=%s: %s', mid, exc)
    return None


def _fetch_qq_lyric_for_download(title, artist, mid=None):
    mid = mid or _fast_qq_mid(title, artist)
    if not mid:
        return ''

    try:
        response = requests.get(
            'https://api.xunhuisi.store/API/QQMusic/Song.php',
            params={'mid': mid, 'type': 'json'},
            headers={'User-Agent': 'Mozilla/5.0'},
            timeout=(3, 7),
        )
        response.raise_for_status()
        data = response.json()
        result_title = str(data.get('title') or data.get('song_name') or '')
        result_artist = str(data.get('singer') or data.get('singer_name') or '')
        if title and artist:
            score = _resolve_score(
                {'song_name': result_title, 'singers': result_artist},
                title,
                artist,
            )
            if score < 3:
                raise ValueError('lyric metadata mismatch')
        lyric = str(data.get('lyric') or '').strip()
        if lyric:
            return lyric
    except Exception as exc:
        LOGGER.info('Download lyric primary lookup unavailable for %s - %s: %s', title, artist, exc)

    try:
        response = requests.get(
            'https://api.vkeys.cn/v2/music/tencent/lyric',
            params={'mid': mid},
            headers={'User-Agent': 'Mozilla/5.0'},
            timeout=(3, 7),
        )
        response.raise_for_status()
        data = response.json().get('data') or {}
        return str(data.get('lrc') or '').strip()
    except Exception as exc:
        LOGGER.info('Download lyric fallback unavailable for %s - %s: %s', title, artist, exc)
    return ''


def _lyric_cache_matches(payload, title_key, artist_key, source, identifier):
    if not isinstance(payload, dict):
        return False
    if _match_text(payload.get('song_name')) != title_key:
        return False
    if artist_key and _match_text(payload.get('singers')) != artist_key:
        return False
    payload_source = str(payload.get('source') or payload.get('source_id') or '')
    if source and payload_source and payload_source != source:
        return False
    payload_identifier = str(payload.get('identifier') or '')
    if identifier and payload_identifier and payload_identifier != identifier:
        return False
    return True


def _persist_song_lyric(song, lyric):
    title_key = _match_text(getattr(song, 'song_name', ''))
    if not title_key or not lyric:
        return
    artist_key = _match_text(getattr(song, 'singers', ''))
    source = str(getattr(song, 'source', '') or '')
    identifier = str(getattr(song, 'identifier', '') or '')

    with RESOLVE_STATE_LOCK:
        for cached in RESOLVE_CACHE.values():
            payload = cached.get('payload')
            if _lyric_cache_matches(payload, title_key, artist_key, source, identifier):
                payload['has_lyric'] = True

    with RESOLVE_DISK_LOCK:
        _load_disk_resolution_cache_locked()
        changed = False
        for record in RESOLVE_DISK_CACHE.values():
            track = record.get('track')
            if _lyric_cache_matches(track, title_key, artist_key, source, identifier):
                track['lyric'] = lyric
                payload = record.get('payload')
                if isinstance(payload, dict):
                    payload['has_lyric'] = True
                changed = True
        if changed:
            _write_disk_resolution_cache_locked()


def _ensure_entry_lyric(entry):
    song = entry.get('song_info') if isinstance(entry, dict) else None
    if song is None:
        return ''
    lyric = str(getattr(song, 'lyric', '') or '').strip()
    if lyric:
        return lyric
    title = str(getattr(song, 'song_name', '') or '').strip()
    artist = str(getattr(song, 'singers', '') or '').strip()
    if not title:
        return ''
    source = str(entry.get('source') or getattr(song, 'source', '') or '')
    identifier = str(getattr(song, 'identifier', '') or '').strip()
    qq_mid = ''
    if (
        source == 'QQMusicClient'
        and re.fullmatch(r'[A-Za-z0-9]{8,24}', identifier)
        and not identifier.isdigit()
    ):
        qq_mid = identifier
    lyric = _fetch_qq_lyric_for_download(title, artist, qq_mid or None)
    if not lyric:
        return ''
    try:
        song.lyric = lyric
    except Exception:
        pass
    _persist_song_lyric(song, lyric)
    LOGGER.info('Resolved fallback lyric: %s - %s (%d chars)', title, artist, len(lyric))
    return lyric


# ---------------------------------------------------------------------------
# Flask app + routes
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)
requests.packages.urllib3.disable_warnings()


@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'index.html')


@app.route('/static/<path:fname>')
def static_files(fname):
    return send_from_directory(STATIC_DIR, fname)


@app.route('/api/sources')
def api_sources():
    return jsonify([
        {'id': sid, 'label': SUPPORTED_SOURCES[sid]['label'],
         'short': SUPPORTED_SOURCES[sid]['short'], 'default': SUPPORTED_SOURCES[sid]['default']}
        for sid in SOURCE_ORDER
    ])


@app.route('/api/settings', methods=['GET', 'POST'])
def api_settings():
    global DOWNLOAD_DIR
    if request.method == 'GET':
        with SETTINGS_LOCK:
            payload = _load_settings()
        payload['default_download_dir'] = DEFAULT_DOWNLOAD_DIR
        return jsonify(payload)

    incoming = request.get_json(force=True, silent=True) or {}
    requested_download_dir = None
    if 'download_dir' in incoming:
        raw_dir = str(incoming.get('download_dir') or '').strip().strip('"')
        if not raw_dir:
            requested_download_dir = DEFAULT_DOWNLOAD_DIR
        else:
            expanded = os.path.expandvars(os.path.expanduser(raw_dir))
            if not os.path.isabs(expanded):
                return jsonify({'error': '下载目录必须是完整的绝对路径。'}), 400
            requested_download_dir = os.path.abspath(os.path.normpath(expanded))
        try:
            os.makedirs(requested_download_dir, exist_ok=True)
        except OSError as err:
            return jsonify({'error': f'无法创建下载目录：{err}'}), 400

    with SETTINGS_LOCK:
        current = _load_settings()
        merged = dict(current)
        for key in ('volume', 'muted', 'sources', 'avatar', 'close_behavior'):
            if key in incoming:
                merged[key] = incoming[key]
        if requested_download_dir is not None:
            merged['download_dir'] = requested_download_dir
        settings = _normalize_settings(merged)
        _save_settings(settings)
    DOWNLOAD_DIR = settings['download_dir']
    os.environ['MUSICDL_DOWNLOAD_DIR'] = DOWNLOAD_DIR
    response = dict(settings)
    response['default_download_dir'] = DEFAULT_DOWNLOAD_DIR
    return jsonify(response)


RESOLVE_CACHE_TTL = 30 * 60
RESOLVE_DISK_CACHE_TTL = 6 * 60 * 60
RESOLVE_CACHE_FILE = os.environ.get('MUSICDL_RESOLVE_CACHE_FILE') or os.path.join(
    os.path.dirname(os.path.abspath(SETTINGS_FILE)),
    'resolve_cache.json',
)
MAX_WARM_TRACKS = 24
MAX_WARM_WORKERS = 4
RESOLVE_CACHE = {}
RESOLVE_DISK_CACHE = {}
RESOLVE_DISK_CACHE_LOADED = False
RESOLVE_LOCKS = {}
RESOLVE_STATE_LOCK = threading.Lock()
RESOLVE_DISK_LOCK = threading.Lock()
WARM_PENDING = set()
WARM_PENDING_LOCK = threading.Lock()


def _normalize_resolve_request(data):
    data = data if isinstance(data, dict) else {}
    source_id = data.get('source_id') or SOURCE_KEY_TO_ID.get(str(data.get('source') or '').lower())
    if source_id not in SUPPORTED_SOURCES:
        raise ValueError('unsupported music source')
    title = str(data.get('title') or '').strip()
    artist = str(data.get('artist') or '').strip()
    identifier = str(data.get('identifier') or '').strip()
    keyword = str(data.get('keyword') or '').strip() or f'{title} {artist}'.strip()
    if not keyword:
        raise ValueError('missing track metadata')
    return {
        'source_id': source_id,
        'title': title,
        'artist': artist,
        'identifier': identifier,
        'keyword': keyword,
    }


def _resolve_cache_key(req):
    identifier = req['identifier']
    if identifier:
        return ('id', req['source_id'], identifier)
    title = _match_text(req['title'])
    artist = _match_text(req['artist'])
    return ('meta', req['source_id'], title or _match_text(req['keyword']), artist)


def _get_resolve_lock(key):
    with RESOLVE_STATE_LOCK:
        return RESOLVE_LOCKS.setdefault(key, threading.Lock())


def _load_disk_resolution_cache_locked():
    global RESOLVE_DISK_CACHE_LOADED
    if RESOLVE_DISK_CACHE_LOADED:
        return
    RESOLVE_DISK_CACHE_LOADED = True
    try:
        with open(RESOLVE_CACHE_FILE, 'r', encoding='utf-8') as fp:
            data = json.load(fp)
    except (OSError, ValueError, TypeError):
        return
    now = time.time()
    entries = data.get('entries') if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return
    for record in entries:
        if not isinstance(record, dict):
            continue
        raw_key = record.get('key')
        track = record.get('track')
        payload = record.get('payload')
        try:
            saved_at = float(record.get('saved_at') or 0)
        except (TypeError, ValueError):
            continue
        if (
            not isinstance(raw_key, list)
            or not raw_key
            or not isinstance(track, dict)
            or not isinstance(payload, dict)
            or now - saved_at > RESOLVE_DISK_CACHE_TTL
        ):
            continue
        if not str(track.get('download_url') or '').startswith('http'):
            continue
        RESOLVE_DISK_CACHE[tuple(raw_key)] = record


def _write_disk_resolution_cache_locked():
    try:
        os.makedirs(os.path.dirname(os.path.abspath(RESOLVE_CACHE_FILE)), exist_ok=True)
        records = sorted(
            RESOLVE_DISK_CACHE.values(),
            key=lambda item: float(item.get('saved_at') or 0),
            reverse=True,
        )[:200]
        if len(RESOLVE_DISK_CACHE) > len(records):
            RESOLVE_DISK_CACHE.clear()
            for record in records:
                RESOLVE_DISK_CACHE[tuple(record['key'])] = record
        tmp_path = RESOLVE_CACHE_FILE + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as fp:
            json.dump({'version': 1, 'entries': records}, fp, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp_path, RESOLVE_CACHE_FILE)
    except (OSError, TypeError, ValueError) as exc:
        LOGGER.info('Unable to persist resolve cache: %s', exc)


def _get_cached_resolution(key):
    now = time.monotonic()
    with RESOLVE_STATE_LOCK:
        entry = RESOLVE_CACHE.get(key)
        if entry and now - entry['saved_at'] <= RESOLVE_CACHE_TTL:
            payload = dict(entry['payload'])
            token = payload.get('token')
            if token and REGISTRY.get(token) is not None:
                return payload
        RESOLVE_CACHE.pop(key, None)

    with RESOLVE_DISK_LOCK:
        _load_disk_resolution_cache_locked()
        record = RESOLVE_DISK_CACHE.get(key)
        if not record:
            return None
        if time.time() - float(record.get('saved_at') or 0) > RESOLVE_DISK_CACHE_TTL:
            RESOLVE_DISK_CACHE.pop(key, None)
            _write_disk_resolution_cache_locked()
            return None
        track = dict(record.get('track') or {})
        payload = dict(record.get('payload') or {})

    try:
        song_info = SongInfo.fromdict(track)
        source = str(track.get('source') or payload.get('source_id') or '')
        token = REGISTRY.add(song_info, source)
    except Exception as exc:
        LOGGER.info('Unable to restore persisted resolve for %s: %s', key, exc)
        return None
    payload['token'] = token
    payload['source_id'] = source
    payload['identifier'] = str(getattr(song_info, 'identifier', '') or '')
    with RESOLVE_STATE_LOCK:
        RESOLVE_CACHE[key] = {
            'saved_at': time.monotonic(),
            'payload': dict(payload),
        }
    return payload


def _store_cached_resolution(key, payload):
    cached_payload = dict(payload)
    with RESOLVE_STATE_LOCK:
        RESOLVE_CACHE[key] = {
            'saved_at': time.monotonic(),
            'payload': cached_payload,
        }

    token = cached_payload.get('token')
    entry = REGISTRY.get(token) if token else None
    if not entry:
        return
    song = entry.get('song_info')
    if song is None or not str(getattr(song, 'download_url', '') or '').startswith('http'):
        return
    field_names = (
        'source', 'root_source', 'song_name', 'singers', 'album', 'ext',
        'file_size_bytes', 'file_size', 'duration_s', 'duration', 'bitrate',
        'codec', 'samplerate', 'channels', 'lyric', 'cover_url', 'download_url',
        'download_url_status', 'default_download_headers', 'default_download_cookies',
        'identifier', 'protocol',
    )
    track = {name: getattr(song, name) for name in field_names if hasattr(song, name)}
    stored_payload = {k: v for k, v in cached_payload.items() if k != 'token'}
    record = {
        'key': list(key),
        'saved_at': time.time(),
        'track': track,
        'payload': stored_payload,
    }
    try:
        json.dumps(record, ensure_ascii=False)
    except (TypeError, ValueError):
        return
    with RESOLVE_DISK_LOCK:
        _load_disk_resolution_cache_locked()
        preserved_lyric = ''
        existing = RESOLVE_DISK_CACHE.get(tuple(key))
        if existing:
            existing_lyric = str((existing.get('track') or {}).get('lyric') or '').strip()
            if existing_lyric and not str(track.get('lyric') or '').strip():
                preserved_lyric = existing_lyric
                track['lyric'] = existing_lyric
                stored_payload['has_lyric'] = True
                record['track'] = track
                record['payload'] = stored_payload
        RESOLVE_DISK_CACHE[tuple(key)] = record
        _write_disk_resolution_cache_locked()
    if preserved_lyric:
        try:
            song.lyric = preserved_lyric
        except Exception:
            pass
        with RESOLVE_STATE_LOCK:
            cached = RESOLVE_CACHE.get(key)
            if cached and isinstance(cached.get('payload'), dict):
                cached['payload']['has_lyric'] = True


def _search_resolve_candidate(req, source_id, timeout):
    best = None
    best_score = -1
    for message in search_stream(req['keyword'], [source_id], timeout_override=timeout):
        if not message.startswith('event: result'):
            continue
        data_line = next((line[5:].strip() for line in message.splitlines() if line.startswith('data:')), '')
        try:
            payload = json.loads(data_line)
        except (ValueError, TypeError):
            continue
        if (
            source_id == req['source_id']
            and req['identifier']
            and str(payload.get('identifier') or '') == req['identifier']
        ):
            return payload, 4
        score = _resolve_score(payload, req['title'], req['artist'])
        if score > best_score:
            best, best_score = payload, score
        # Exact title and artist match gives a fast and stable resolution.
        if best_score >= 4:
            return best, best_score
    return best, best_score


def _fast_qq_mid(title, artist):
    query = f'{title} {artist}'.strip()
    if not query:
        return ''
    response = requests.get(
        'https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg',
        params={'key': query, 'format': 'json'},
        headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://y.qq.com/'},
        timeout=(3, 5),
    )
    response.raise_for_status()
    items = response.json().get('data', {}).get('song', {}).get('itemlist', []) or []
    best_mid = ''
    best_score = -1
    for item in items:
        score = _resolve_score(
            {'song_name': item.get('name'), 'singers': item.get('singer')},
            title,
            artist,
        )
        if score > best_score:
            best_score = score
            best_mid = str(item.get('mid') or '')
        if best_score >= 4:
            break
    return best_mid if best_score >= 3 else ''


def _is_valid_qq_cover_url(url):
    return bool(
        isinstance(url, str)
        and re.match(
            r'^https?://y\.gtimg\.cn/music/photo_new/'
            r'T002R\d+x\d+M000[A-Za-z0-9]+\.(?:jpg|jpeg|png)(?:\?.*)?$',
            url,
            flags=re.IGNORECASE,
        )
    )


def _fetch_qq_song_metadata(mid):
    '''Fetch authoritative song/album metadata by QQ song mid.

    The lossless parser needs a real album mid to build a valid cover URL.
    Without this lookup it produces the placeholder `T002R800x800M000.jpg`,
    which succeeds at URL construction but returns 404 from the cover proxy.
    '''
    response = requests.get(
        'https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg',
        params={'songmid': mid, 'format': 'json', 'platform': 'yqq'},
        headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://y.qq.com/'},
        timeout=(3, 5),
    )
    response.raise_for_status()
    rows = response.json().get('data') or []
    return rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}


def _resolve_direct_qq(req):
    mid = ''
    identifier = req['identifier']
    if (
        req['source_id'] == 'QQMusicClient'
        and re.fullmatch(r'[A-Za-z0-9]{8,24}', identifier or '')
        and not identifier.isdigit()
    ):
        mid = identifier
    if not mid and req['title'] and req['artist']:
        mid = _fast_qq_mid(req['title'], req['artist'])
    if not mid:
        return None

    started = time.monotonic()
    try:
        qq_client = MANAGER.client('QQMusicClient')
        try:
            search_meta = _fetch_qq_song_metadata(mid)
        except Exception as exc:
            LOGGER.info('Direct QQ metadata unavailable for mid=%s: %s', mid, exc)
            search_meta = {}
        if not search_meta:
            search_meta = {
                'mid': mid,
                'songmid': mid,
                'title': req['title'] or '',
                'songname': req['title'] or '',
                'singer': [{'name': req['artist']}] if req['artist'] else [],
                'album': {'title': req['title'] or '-', 'mid': ''},
                'albumname': req['title'] or '-',
                'interval': 0,
            }
        lossless_info = qq_client._parsewithvkeysapi(search_meta, {})
        lossless_ext = str(getattr(lossless_info, 'ext', '') or '').lower().lstrip('.')
        lossless_url = getattr(lossless_info, 'download_url', None)
        if (
            isinstance(lossless_url, str)
            and lossless_url.startswith('http')
            and lossless_ext in {'flac', 'wav', 'ape', 'alac', 'aiff', 'ogg'}
        ):
            resolved_title = str(getattr(lossless_info, 'song_name', '') or req['title'] or '')
            resolved_artist = str(getattr(lossless_info, 'singers', '') or req['artist'] or '')
            if req['title'] and req['artist']:
                score = _resolve_score(
                    {'song_name': resolved_title, 'singers': resolved_artist},
                    req['title'],
                    req['artist'],
                )
                if score < 3:
                    raise ValueError('lossless metadata mismatch')
            if (
                not getattr(lossless_info, 'lyric', None)
                or not _is_valid_qq_cover_url(getattr(lossless_info, 'cover_url', None))
            ):
                try:
                    lyric_response = requests.get(
                        'https://api.xunhuisi.store/API/QQMusic/Song.php',
                        params={'mid': mid, 'type': 'json'},
                        headers={'User-Agent': 'Mozilla/5.0'},
                        timeout=(3, 5),
                    )
                    lyric_response.raise_for_status()
                    lyric_data = lyric_response.json()
                    if not getattr(lossless_info, 'lyric', None):
                        lossless_info.lyric = str(lyric_data.get('lyric') or '')
                    if not _is_valid_qq_cover_url(getattr(lossless_info, 'cover_url', None)):
                        supplement_cover = str(lyric_data.get('cover') or '')
                        if supplement_cover.startswith(('http://', 'https://')):
                            lossless_info.cover_url = supplement_cover
                except Exception as exc:
                    LOGGER.info('Direct QQ lyric supplement unavailable for mid=%s: %s', mid, exc)
            lossless_info.identifier = mid
            token = REGISTRY.add(lossless_info, 'QQMusicClient')
            payload = _track_payload(lossless_info, token)
            payload['lossless'] = True
            LOGGER.info(
                'Direct QQ lossless resolve in %.2fs: %s - %s (%s, %s)',
                time.monotonic() - started,
                resolved_title,
                resolved_artist,
                lossless_ext,
                mid,
            )
            return payload
    except Exception as exc:
        LOGGER.info('Direct QQ lossless unavailable for %s - %s: %s', req['title'], req['artist'], exc)

    response = requests.get(
        'https://api.xunhuisi.store/API/QQMusic/Song.php',
        params={'mid': mid, 'type': 'json'},
        headers={'User-Agent': 'Mozilla/5.0'},
        timeout=(3, 7),
    )
    response.raise_for_status()
    data = response.json()
    download_url = data.get('music_url') or data.get('url') or ''
    if not isinstance(download_url, str) or not download_url.startswith('http'):
        return None

    song_name = str(data.get('title') or data.get('song_name') or req['title'] or '').strip()
    singers = str(data.get('singer') or data.get('singer_name') or req['artist'] or '').strip()
    if req['title'] and req['artist']:
        score = _resolve_score({'song_name': song_name, 'singers': singers}, req['title'], req['artist'])
        if score < 3:
            LOGGER.info(
                'Direct resolver rejected metadata mismatch: requested=%s - %s, got=%s - %s',
                req['title'], req['artist'], song_name, singers,
            )
            return None

    ext = os.path.splitext(urlparse(download_url).path)[1].lstrip('.').lower() or 'm4a'
    if ext not in RESULT_EXT_TO_MIME:
        ext = 'm4a'
    quality = str(data.get('quality') or '').lower()
    lossless = any(token in quality for token in ('flac', 'lossless', '无损', 'hi-res'))
    song_info = SongInfo(
        raw_data={'direct_resolve': data},
        source='QQMusicClient',
        song_name=song_name,
        singers=singers,
        album=str(data.get('album_name') or data.get('album') or req.get('album') or ''),
        ext=ext,
        bitrate=320000 if not lossless else None,
        lyric=str(data.get('lyric') or ''),
        cover_url=str(data.get('cover') or data.get('pic') or ''),
        download_url=download_url,
        identifier=mid,
    )
    token = REGISTRY.add(song_info, 'QQMusicClient')
    payload = _track_payload(song_info, token)
    payload['lossless'] = bool(lossless)
    LOGGER.info(
        'Direct QQ fallback resolve in %.2fs: %s - %s (%s, %s)',
        time.monotonic() - started, song_name, singers, mid,
        ext,
    )
    return payload


def _perform_resolve(req):
    try:
        direct = _resolve_direct_qq(req)
        if direct is not None:
            return direct
    except Exception as exc:
        LOGGER.info('Direct resolver unavailable for %s - %s: %s', req['title'], req['artist'], exc)

    primary = req['source_id']
    candidates = []

    # QQ usually resolves exact matches in a few seconds. Use it as the fast
    # lane for slower sources, then fall back to the original source.
    if primary != 'QQMusicClient' and req['title'] and req['artist']:
        payload, score = _search_resolve_candidate(req, 'QQMusicClient', 6.0)
        if payload is not None and score >= 4:
            return payload
        if payload is not None:
            candidates.append((score, payload))

    primary_timeout = 10.0 if primary == 'QQMusicClient' else 12.0
    payload, score = _search_resolve_candidate(req, primary, primary_timeout)
    if payload is not None and score >= 4:
        return payload
    if payload is not None:
        candidates.append((score, payload))

    if primary == 'QQMusicClient':
        payload, score = _search_resolve_candidate(req, 'KuwoMusicClient', 8.0)
        if payload is not None and score >= 4:
            return payload
        if payload is not None:
            candidates.append((score, payload))

    if candidates:
        best_score, best_payload = max(candidates, key=lambda item: item[0])
        if best_score >= 3:
            return best_payload
    raise LookupError('track could not be resolved')


def _resolve_track(data, force=False):
    req = _normalize_resolve_request(data)
    key = _resolve_cache_key(req)
    key_lock = _get_resolve_lock(key)
    with key_lock:
        if not force:
            cached = _get_cached_resolution(key)
            if cached is not None:
                LOGGER.info(
                    'Resolve cache hit: %s - %s (%s)',
                    req['title'], req['artist'], req['source_id'],
                )
                return cached
        started = time.monotonic()
        payload = _perform_resolve(req)
        _store_cached_resolution(key, payload)
        LOGGER.info(
            'Resolved favorite track in %.2fs: %s - %s (%s)',
            time.monotonic() - started,
            req['title'], req['artist'], payload.get('source_id') or req['source_id'],
        )
        return dict(payload)


def _warm_worker(requests):
    keys = [_resolve_cache_key(req) for req in requests]
    try:
        for req, key in zip(requests, keys):
            if _get_cached_resolution(key) is not None:
                continue
            try:
                _resolve_track(req)
            except Exception as exc:
                LOGGER.info(
                    'Favorite warmup skipped %s - %s: %s',
                    req['title'], req['artist'], exc,
                )
    finally:
        with WARM_PENDING_LOCK:
            WARM_PENDING.difference_update(keys)


def _queue_favorite_warmup(tracks):
    requests = []
    keys = []
    with WARM_PENDING_LOCK:
        for raw in tracks[:MAX_WARM_TRACKS]:
            try:
                req = _normalize_resolve_request(raw)
            except ValueError:
                continue
            key = _resolve_cache_key(req)
            if key in WARM_PENDING:
                continue
            WARM_PENDING.add(key)
            requests.append(req)
            keys.append(key)
    if not requests:
        return 0
    worker_count = min(MAX_WARM_WORKERS, len(requests))
    for idx in range(worker_count):
        worker_requests = requests[idx::worker_count]
        threading.Thread(
            target=_warm_worker,
            args=(worker_requests,),
            name=f'musicdl-warm-{idx}',
            daemon=True,
        ).start()
    return len(requests)


@app.route('/api/warm', methods=['POST'])
def api_warm():
    data = request.get_json(force=True, silent=True) or {}
    tracks = data.get('tracks') if isinstance(data, dict) else None
    if not isinstance(tracks, list):
        return jsonify({'error': 'tracks must be a list'}), 400
    queued = _queue_favorite_warmup(tracks)
    return jsonify({'queued': queued}), 202


@app.route('/api/resolve', methods=['POST'])
def api_resolve():
    '''Resolve a persisted favorite/playlist item using a warm in-memory cache.'''
    data = request.get_json(force=True, silent=True) or {}
    try:
        payload = _resolve_track(data, force=bool(data.get('force')))
    except ValueError as err:
        return jsonify({'error': str(err)}), 400
    except LookupError as err:
        return jsonify({'error': str(err)}), 404
    except Exception as err:
        LOGGER.exception('Track resolution failed: %s', err)
        return jsonify({'error': 'track resolve failed'}), 502
    return jsonify(payload)


@app.route('/api/search')
def api_search():
    keyword = (request.args.get('q') or '').strip()
    raw_sources = (request.args.get('sources') or '').strip()
    sources = [s for s in raw_sources.split(',') if s in SUPPORTED_SOURCES]
    if not sources:
        sources = [s for s in SOURCE_ORDER if SUPPORTED_SOURCES[s]['default']]
    if not keyword:
        return jsonify({'error': '请输入搜索关键词'}), 400

    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        for msg in search_stream(keyword, sources):
            yield msg

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/stream/<token>')
def api_stream(token):
    '''Proxy the upstream audio with Range support so <audio> can seek.'''
    entry = REGISTRY.get(token)
    if not entry:
        return 'expired', 404
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return 'no audio url', 404

    upstream_headers = dict(entry['headers'])
    range_header = request.headers.get('Range')
    if range_header:
        upstream_headers['Range'] = range_header

    try:
        up = requests.get(url, headers=upstream_headers, cookies=entry['cookies'],
                          stream=True, timeout=(10, 30), verify=False)
    except Exception as err:
        return f'upstream error: {err}', 502

    ext = (str(song.ext) or 'mp3').lstrip('.').lower()
    resp_headers = {
        'Content-Type': RESULT_EXT_TO_MIME.get(ext, 'application/octet-stream'),
        'Accept-Ranges': 'bytes',
        'Cache-Control': 'no-cache',
    }
    for h in ('Content-Length', 'Content-Range'):
        if h in up.headers:
            resp_headers[h] = up.headers[h]

    def generate():
        try:
            for chunk in up.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return Response(stream_with_context(generate()), status=up.status_code,
                    headers=resp_headers)


@app.route('/api/cover/<token>')
def api_cover(token):
    '''Proxy cover art (some hosts block hotlinking / need referer).'''
    entry = REGISTRY.get(token)
    if not entry:
        return '', 404
    url = getattr(entry['song_info'], 'cover_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return '', 404
    try:
        up = requests.get(url, headers={'User-Agent': entry['headers'].get('User-Agent', 'Mozilla/5.0')},
                          timeout=(10, 20), verify=False)
        return Response(up.content, status=up.status_code,
                        headers={'Content-Type': up.headers.get('Content-Type', 'image/jpeg'),
                                 'Cache-Control': 'public, max-age=86400'})
    except Exception:
        return '', 502


@app.route('/api/lyric/<token>')
def api_lyric(token):
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'error': 'track token expired'}), 404
    return jsonify({'lyric': _ensure_entry_lyric(entry)})


@app.route('/api/downloads')
def api_downloads():
    root, records = _download_library_records()
    return jsonify({'directory': root, 'tracks': records})


@app.route('/api/downloads/open', methods=['POST'])
def api_downloads_open():
    root = os.path.realpath(os.path.abspath(DOWNLOAD_DIR))
    os.makedirs(root, exist_ok=True)
    try:
        if os.name == 'nt':
            os.startfile(root)
        else:
            return jsonify({'error': 'open folder is only supported on Windows'}), 501
    except Exception as err:
        return jsonify({'error': str(err)}), 500
    return jsonify({'ok': True, 'directory': root})


@app.route('/api/downloads/file/<download_id>')
def api_downloads_file(download_id):
    _, path, record = _resolve_download_library_file(download_id)
    if path is None or record is None:
        return 'not found', 404
    return send_file(
        path,
        mimetype=RESULT_EXT_TO_MIME.get(record['ext'], 'application/octet-stream'),
        as_attachment=request.args.get('download') == '1',
        download_name=record['filename'],
        conditional=True,
        etag=True,
        max_age=0,
    )


@app.route('/api/downloads/lyric/<download_id>')
def api_downloads_lyric(download_id):
    _, path, record = _resolve_download_library_file(download_id)
    if path is None or record is None:
        return jsonify({'error': 'downloaded track not found'}), 404
    lyric_path = _download_lyric_path(path)
    try:
        if os.path.isfile(lyric_path):
            with open(lyric_path, 'r', encoding='utf-8') as fp:
                return jsonify({'lyric': fp.read(), 'source': 'sidecar'})
    except OSError:
        pass

    with DOWNLOAD_LYRIC_LOCK:
        try:
            if os.path.isfile(lyric_path):
                with open(lyric_path, 'r', encoding='utf-8') as fp:
                    return jsonify({'lyric': fp.read(), 'source': 'sidecar'})
        except OSError:
            pass
        mid = _download_qq_mid(path, record['title'], record['artist'])
        lyric = _fetch_qq_lyric_for_download(record['title'], record['artist'], mid)
        if lyric:
            lyric = _write_download_lyric(path, lyric)
        return jsonify({'lyric': lyric, 'source': 'matched' if lyric else 'missing'})


@app.route('/api/downloads/cover/<download_id>')
def api_downloads_cover(download_id):
    _, path, record = _resolve_download_library_file(download_id)
    if path is None or record is None:
        return 'not found', 404
    cover_path = _download_cover_path(path)
    if os.path.isfile(cover_path):
        return send_file(cover_path, mimetype='image/jpeg', conditional=True, max_age=86400)

    with DOWNLOAD_COVER_LOCK:
        if not os.path.isfile(cover_path):
            mid = _download_qq_mid(path, record['title'], record['artist'])
            image = _fetch_qq_cover_for_download(mid)
            if image:
                _write_download_cover(path, image)
        if os.path.isfile(cover_path):
            return send_file(cover_path, mimetype='image/jpeg', conditional=True, max_age=86400)
    return '', 404


@app.route('/api/downloads/delete', methods=['POST'])
def api_downloads_delete():
    data = request.get_json(force=True, silent=True) or {}
    download_id = str(data.get('id') or '').strip()
    _, path, record = _resolve_download_library_file(download_id)
    if path is None or record is None:
        return jsonify({'error': '下载文件不存在。'}), 404
    deleted = []
    try:
        os.remove(path)
        deleted.append(record['filename'])
    except OSError as err:
        LOGGER.warning('Unable to delete downloaded file %s: %s', path, err)
        return jsonify({'error': f'无法删除文件：{err}'}), 409

    stem = os.path.splitext(path)[0]
    stem_name = os.path.basename(stem)
    directory = os.path.dirname(path)
    shared_stem_remains = False
    try:
        for name in os.listdir(directory):
            candidate = os.path.join(directory, name)
            if candidate == path or not os.path.isfile(candidate):
                continue
            if os.path.splitext(name)[0] == stem_name and os.path.splitext(name)[1].lstrip('.').lower() in RESULT_EXT_TO_MIME:
                shared_stem_remains = True
                break
    except OSError:
        shared_stem_remains = True
    if not shared_stem_remains:
        for sidecar in (stem + '.lrc', stem + '.cover.jpg', stem + '.qqmid'):
            try:
                if os.path.isfile(sidecar):
                    os.remove(sidecar)
                    deleted.append(os.path.basename(sidecar))
            except OSError as err:
                LOGGER.info('Unable to delete download sidecar %s: %s', sidecar, err)
    return jsonify({'ok': True, 'deleted': deleted})


@app.route('/api/download', methods=['POST'])
def api_download():
    data = request.get_json(force=True, silent=True) or {}
    token = data.get('token')
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'error': '曲目已过期，请重新搜索'}), 404
    download_id = uuid.uuid4().hex[:16]
    _set_dl(download_id, status='starting', downloaded=0, total=0,
            name=str(entry['song_info'].song_name))
    threading.Thread(target=run_download, args=(download_id, token), daemon=True).start()
    return jsonify({'download_id': download_id})


@app.route('/api/download/<download_id>/progress')
def api_download_progress(download_id):
    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        while True:
            rec = _get_dl(download_id)
            if not rec:
                yield 'event: error\ndata: {"message":"unknown download"}\n\n'
                return
            yield f'event: progress\ndata: {json.dumps(rec, ensure_ascii=False)}\n\n'
            if rec.get('status') in ('done', 'error'):
                return
            time.sleep(0.3)

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/file/<download_id>')
def api_file(download_id):
    rec = _get_dl(download_id)
    if not rec or rec.get('status') != 'done' or not rec.get('path'):
        return 'not ready', 404
    path = rec['path']
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f'\n  Music player running at  http://127.0.0.1:{port}\n')
    app.run(host='127.0.0.1', port=port, threaded=True, debug=False)
