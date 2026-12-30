# -*- coding: utf-8 -*-
"""本地文档搜索 - HTTP 服务（纯标准库，无需 Flask）
启动后浏览器访问 http://127.0.0.1:8765
"""
import os
import sys
import re
import json
import time
import calendar
import webbrowser
import threading
from datetime import datetime, timedelta
from datetime import time as dt_time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

import config
import indexer
import search
import autostart

# 实例标识（用于单实例检测：新启动的进程先探测端口上是否已是 DocHunt）
APP_ID = 'dochunt-local-search'
_activate_cb = None


def set_activate_callback(cb):
    """桌面版注册：收到 /api/activate 时唤起已有主窗口（供重复双击快捷方式时调用）。"""
    global _activate_cb
    _activate_cb = cb


DEFAULT_SETTINGS = {
    'default_ext': '',            # 默认文件类型，空串表示全部
    'default_sort': 'relevance',  # 默认排序：relevance / mtime / name
    'page_size': 60,              # 每页条数：30 / 60 / 100
    'show_history': True,         # 是否在搜索框下拉展示历史搜索记录（并记录新搜索词）
    'font_size': 'normal',        # 文字大小：small / normal / large / xlarge
    'accent': 'blue',             # 主题颜色：blue / green / purple / orange / red / graphite
    'close_action': 'tray',       # 点击关闭按钮：tray=最小化到系统托盘（默认） / exit=直接退出
    'auto_start': False,          # 开机自启动（写入当前用户注册表 Run 项）
    'result_view': 'list',        # 结果展示方式：list 单列 / grid2 双列 / grid3 三列 / table 表格 / tile 磁贴
    'rebuild_enabled': False,     # 定时完全重建索引：是否开启
    'rebuild_freq': 'daily',      # 定时频率：daily 每天 / weekly 每周 / monthly 每月
    'rebuild_time': '03:00',      # 定时时间 HH:MM（24 小时制）
    'rebuild_weekday': 1,         # 每周几：1=周一 … 7=周日
    'rebuild_day': 1,             # 每月几号：1~31（当月没有该日时按当月最后一天）
}
FONT_SIZE_VALUES = ('small', 'normal', 'large', 'xlarge')
ACCENT_VALUES = ('blue', 'green', 'purple', 'orange', 'red', 'graphite')
CLOSE_ACTIONS = ('tray', 'exit')
RESULT_VIEW_VALUES = ('list', 'grid2', 'grid3', 'table', 'tile')
REBUILD_FREQ_VALUES = ('daily', 'weekly', 'monthly')
_TIME_RE = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')
_last_settings_error = ''


def _as_bool(v, default=True):
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ('1', 'true', 'yes', 'on')
    if v is None:
        return default
    return bool(v)
SORT_VALUES = ('relevance', 'mtime', 'name')
PAGE_SIZES = (30, 60, 100)

_index_pending = None   # 索引进行中又收到新请求时的待补跑任务：{'force': bool, 'only': list|None}
_index_job_lock = threading.Lock()


def _norm_hhmm(v):
    """把 'H:MM' / 'HH:MM' 规范化为 'HH:MM'；非法返回空串。"""
    m = _TIME_RE.match(str(v if v is not None else '').strip())
    if not m:
        return ''
    return '%02d:%02d' % (int(m.group(1)), int(m.group(2)))


def _run_index(force=False, only=None):
    """索引后台线程：执行 build_index；若期间又有新的索引请求，结束后自动补跑一轮。
    被用户「停止」取消时不再补跑排队任务，并清除取消标志。"""
    global _index_pending
    job = {'force': force, 'only': only}
    while True:
        res = indexer.build_index(force=job['force'], only_folders=job['only'])
        if isinstance(res, dict) and res.get('cancelled'):
            _index_pending = None
            indexer.clear_cancel()
            break
        job = _index_pending
        _index_pending = None
        if not job:
            break


def _start_index_job(force=False, only=None):
    """开始一轮索引任务：空闲则启动后台线程并等它进入「运行中」；已有任务在跑则排队补跑。
    返回 True 表示已启动新线程，False 表示已排入待补跑队列。"""
    global _index_pending
    with _index_job_lock:
        if indexer.get_progress().get('running'):
            _index_pending = {'force': force, 'only': only}
            return False
        t = threading.Thread(target=_run_index, args=(force, only), daemon=True)
        t.start()
        # 等后台线程进入「运行中」再返回，避免前端首次轮询误判为已完成
        for _ in range(100):
            if indexer.get_progress().get('running') or not t.is_alive():
                break
            time.sleep(0.01)
        return True


# ---------------- 定时完全重建索引 ----------------
# 后台守护线程每 SCHEDULE_INTERVAL 秒检查一次设置：到达设定时间（每天 / 每周 / 每月 HH:MM）后
# 在 SCHEDULE_WINDOW 秒窗口内触发一次完全重建（force=True）。正在索引时排队，当前任务结束后执行。

SCHEDULE_INTERVAL = 15      # 调度线程检查间隔（秒）
SCHEDULE_WINDOW = 90        # 到点后多少秒内检查到仍触发（避免休眠 / 卡顿错过整分）
_sched_thread = None
_sched_lock = threading.Lock()
_sched_last_key = None      # 已触发过的定时点标识（'YYYY-MM-DD HH:MM'），防止同一时间点重复触发


def _sched_due_point(now, freq, hour, minute, weekday=1, day=1):
    """计算 now 之前（含当时）最近一次应触发的定时时间点。"""
    if freq == 'weekly':
        cand = datetime.combine(now.date(), dt_time(hour, minute))
        cand -= timedelta(days=(now.isoweekday() - weekday) % 7)
        if cand > now:
            cand -= timedelta(days=7)
        return cand
    if freq == 'monthly':
        def at_day(y, m):
            last = calendar.monthrange(y, m)[1]
            return datetime(y, m, min(day, last), hour, minute)
        cand = at_day(now.year, now.month)
        if cand > now:
            y, m = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
            cand = at_day(y, m)
        return cand
    cand = datetime.combine(now.date(), dt_time(hour, minute))
    if cand > now:
        cand -= timedelta(days=1)
    return cand


def _scheduler_tick(now=None, settings=None):
    """调度检查一次：若当前处于定时重建触发窗口且该时间点尚未触发，则启动完全重建。
    返回是否触发。now / settings 可注入，便于测试。"""
    global _sched_last_key
    now = now or datetime.now()
    s = settings if settings is not None else load_settings()
    if not _as_bool(s.get('rebuild_enabled'), False):
        return False
    hm = _norm_hhmm(s.get('rebuild_time'))
    if not hm:
        return False
    freq = s.get('rebuild_freq') if s.get('rebuild_freq') in REBUILD_FREQ_VALUES else 'daily'
    try:
        weekday = min(7, max(1, int(s.get('rebuild_weekday', 1))))
    except (TypeError, ValueError):
        weekday = 1
    try:
        day = min(31, max(1, int(s.get('rebuild_day', 1))))
    except (TypeError, ValueError):
        day = 1
    cand = _sched_due_point(now, freq, int(hm[:2]), int(hm[3:]), weekday, day)
    delta = (now - cand).total_seconds()
    if delta < 0 or delta > SCHEDULE_WINDOW:
        return False
    key = cand.strftime('%Y-%m-%d %H:%M')
    if key == _sched_last_key:
        return False
    _sched_last_key = key
    _start_index_job(force=True)
    return True


def _scheduler_loop():
    while True:
        try:
            _scheduler_tick()
        except Exception:
            pass
        time.sleep(SCHEDULE_INTERVAL)


def ensure_scheduler():
    """启动后台定时调度线程（幂等；桌面版 start_server 与浏览器版 main 启动时调用）。"""
    global _sched_thread
    if _sched_thread is not None and _sched_thread.is_alive():
        return
    with _sched_lock:
        if _sched_thread is not None and _sched_thread.is_alive():
            return
        _sched_thread = threading.Thread(target=_scheduler_loop, name='dochunt-scheduler', daemon=True)
        _sched_thread.start()


def load_settings():
    """读取 settings.json，缺失或非法字段用默认值补齐。"""
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(config.SETTINGS_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            s.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
    except (OSError, ValueError):
        pass
    if not isinstance(s.get('default_ext'), str):
        s['default_ext'] = ''
    if s.get('default_sort') not in SORT_VALUES:
        s['default_sort'] = 'relevance'
    try:
        s['page_size'] = int(s.get('page_size'))
    except (TypeError, ValueError):
        s['page_size'] = 60
    if s['page_size'] not in PAGE_SIZES:
        s['page_size'] = 60
    s['show_history'] = _as_bool(s.get('show_history'), True)
    if s.get('font_size') not in FONT_SIZE_VALUES:
        s['font_size'] = 'normal'
    if s.get('accent') not in ACCENT_VALUES:
        s['accent'] = 'blue'
    if s.get('close_action') not in CLOSE_ACTIONS:
        s['close_action'] = 'tray'
    s['auto_start'] = _as_bool(s.get('auto_start'), False)
    if s.get('result_view') not in RESULT_VIEW_VALUES:
        s['result_view'] = 'list'
    s['rebuild_enabled'] = _as_bool(s.get('rebuild_enabled'), False)
    if s.get('rebuild_freq') not in REBUILD_FREQ_VALUES:
        s['rebuild_freq'] = 'daily'
    s['rebuild_time'] = _norm_hhmm(s.get('rebuild_time')) or '03:00'
    try:
        s['rebuild_weekday'] = int(s.get('rebuild_weekday'))
    except (TypeError, ValueError):
        s['rebuild_weekday'] = 1
    if not 1 <= s['rebuild_weekday'] <= 7:
        s['rebuild_weekday'] = 1
    try:
        s['rebuild_day'] = int(s.get('rebuild_day'))
    except (TypeError, ValueError):
        s['rebuild_day'] = 1
    if not 1 <= s['rebuild_day'] <= 31:
        s['rebuild_day'] = 1
    return s


_settings_save_lock = threading.Lock()


def save_settings(new):
    """合并并保存设置到 settings.json（加锁串行化，避免并发 POST 互相覆盖）。"""
    with _settings_save_lock:
        return _save_settings_inner(new)


def _save_settings_inner(new):
    """合并并保存设置到 settings.json。"""
    global _last_settings_error
    _last_settings_error = ''
    s = load_settings()
    if isinstance(new, dict):
        if 'default_ext' in new:
            v = str(new.get('default_ext') or '').strip().lower()
            v = re.sub(r'[^a-z0-9.,]', '', v)          # 只允许扩展名列表字符
            s['default_ext'] = v
        if new.get('default_sort') in SORT_VALUES:
            s['default_sort'] = new['default_sort']
        if 'page_size' in new:
            try:
                ps = int(new.get('page_size'))
                if ps in PAGE_SIZES:
                    s['page_size'] = ps
            except (TypeError, ValueError):
                pass
        if 'show_history' in new:
            s['show_history'] = _as_bool(new.get('show_history'), True)
        if new.get('font_size') in FONT_SIZE_VALUES:
            s['font_size'] = new['font_size']
        if new.get('accent') in ACCENT_VALUES:
            s['accent'] = new['accent']
        if new.get('close_action') in CLOSE_ACTIONS:
            s['close_action'] = new['close_action']
        if new.get('result_view') in RESULT_VIEW_VALUES:
            s['result_view'] = new['result_view']
        if 'rebuild_enabled' in new:
            s['rebuild_enabled'] = _as_bool(new.get('rebuild_enabled'), False)
        if new.get('rebuild_freq') in REBUILD_FREQ_VALUES:
            s['rebuild_freq'] = new['rebuild_freq']
        if 'rebuild_time' in new:
            nt = _norm_hhmm(new.get('rebuild_time'))
            if nt:
                s['rebuild_time'] = nt
        if 'rebuild_weekday' in new:
            try:
                wd = int(new.get('rebuild_weekday'))
                if 1 <= wd <= 7:
                    s['rebuild_weekday'] = wd
            except (TypeError, ValueError):
                pass
        if 'rebuild_day' in new:
            try:
                dy = int(new.get('rebuild_day'))
                if 1 <= dy <= 31:
                    s['rebuild_day'] = dy
            except (TypeError, ValueError):
                pass
        if 'auto_start' in new:
            want = _as_bool(new.get('auto_start'), False)
            if not autostart.supported():
                s['auto_start'] = want
            else:
                current = autostart.is_enabled()
                if want == current:
                    s['auto_start'] = current
                else:
                    ok, err = autostart.set_enabled(want)
                    if ok:
                        s['auto_start'] = want
                    else:
                        s['auto_start'] = autostart.is_enabled()
                        _last_settings_error = '开机自启动设置失败：' + (err or '未知错误')
    tmp = config.SETTINGS_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, config.SETTINGS_PATH)
    return s


def _list_drives():
    """列出本机磁盘驱动器（盘符、卷标、容量）。"""
    import shutil
    try:
        import string
    except Exception:
        string = None
    res = []
    roots = []
    try:
        roots = list(os.listdrives())
    except Exception:
        if string is not None:
            roots = [d + ':\\' for d in string.ascii_uppercase if os.path.isdir(d + ':\\')]
    for root in roots:
        info = {'path': root, 'name': root.rstrip('\\') or root, 'label': '',
                'total': 0, 'used': 0, 'free': 0}
        try:
            total, used, free = shutil.disk_usage(root)
            info.update(total=total, used=used, free=free)
        except OSError:
            pass
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(261)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root), buf, 260, None, None, None, None, 0)
            if ok:
                info['label'] = buf.value
        except Exception:
            pass
        res.append(info)
    return res


def _browse_folder(path=''):
    """文件夹浏览接口：path 为空返回驱动器列表，否则返回该目录下的子文件夹。"""
    if not path:
        return {'mode': 'drives', 'drives': _list_drives(), 'path': '', 'parent': None, 'folders': []}
    p = os.path.abspath(path)
    if not (len(p) == 3 and p[1:3] == ':\\'):
        p = p.rstrip('\\/')
        if len(p) == 2 and p[1] == ':':
            p += '\\'
    if not os.path.isdir(p):
        return {'error': '文件夹不存在或无法访问：%s' % path}
    dirs = []
    try:
        with os.scandir(p) as it:
            for e in it:
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                    nm = e.name
                    if nm.lower() in ('$recycle.bin', 'system volume information', 'config.msi'):
                        continue
                    dirs.append({'name': nm, 'path': e.path, 'hidden': nm.startswith('.')})
                except OSError:
                    continue
    except PermissionError:
        return {'error': '没有权限访问该文件夹：%s' % p}
    except OSError as e:
        return {'error': '读取文件夹失败：%s' % e}
    dirs.sort(key=lambda d: (d['hidden'], d['name'].lower()))
    if len(p) == 3 and p[1:3] == ':\\':
        parent = None
    else:
        parent = os.path.dirname(p)
        if not parent or (len(parent) == 2 and parent[1] == ':'):
            parent = parent + '\\' if parent else None
    return {'mode': 'folder', 'drives': [], 'path': p, 'parent': parent, 'folders': dirs}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # 静默访问日志，避免刷屏
        pass

    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path, content_type):
        try:
            with open(path, 'rb') as f:
                data = f.read()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)
        except FileNotFoundError:
            self.send_error(404)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == '/' or path == '/index.html':
            self._send_file(os.path.join(config.WEB_DIR, 'index.html'),
                            'text/html; charset=utf-8')
        elif path == '/api/ping':
            # 单实例探测：新启动的 DocHunt 通过它判断端口上是否已有 DocHunt 在运行
            self._send_json({'ok': True, 'app': APP_ID, 'pid': os.getpid()})
        elif path == '/api/search':
            kw = qs.get('q', [''])[0]
            ext = qs.get('ext', [''])[0]
            folder = qs.get('folder', [''])[0]
            sort = qs.get('sort', ['relevance'])[0]
            try:
                limit = min(int(qs.get('limit', ['60'])[0]), 500)
                offset = max(int(qs.get('offset', ['0'])[0]), 0)
            except ValueError:
                limit, offset = 60, 0
            try:
                total, rows = search.search(kw, ext, folder, limit, offset, sort)
                self._send_json({'total': total, 'results': rows, 'keyword': kw})
            except Exception as e:
                self._send_json({'error': str(e), 'total': 0, 'results': []})

        elif path == '/api/preview':
            p = qs.get('path', [''])[0]
            kw = qs.get('kw', [''])[0]
            try:
                try:
                    mx = int(qs.get('max', ['6000'])[0])
                except ValueError:
                    mx = 6000
                hit = qs.get('hit', [None])[0]
                self._send_json(search.get_preview_context(p, kw, mx, hit))
            except Exception as e:
                self._send_json({'error': str(e)})

        elif path == '/api/folders':
            self._send_json({'folders': indexer.list_folders()})

        elif path == '/api/settings':
            s = load_settings()
            if autostart.supported():
                s['auto_start'] = autostart.is_enabled()   # 以注册表实际状态为准
            self._send_json(s)

        elif path == '/api/browse':
            p = qs.get('path', [''])[0]
            try:
                self._send_json(_browse_folder(p))
            except Exception as e:
                self._send_json({'error': str(e)})

        elif path == '/api/stats':
            self._send_json(indexer.get_stats())

        elif path == '/api/progress':
            self._send_json(indexer.get_progress())

        elif path == '/api/open':
            p = qs.get('path', [''])[0]
            if not os.path.exists(p):
                self._send_json({'error': '文件不存在'})
            else:
                try:
                    os.startfile(p)
                    self._send_json({'ok': True})
                except Exception as e:
                    self._send_json({'error': str(e)})

        elif path == '/api/reveal':
            p = qs.get('path', [''])[0]
            if not os.path.exists(p):
                self._send_json({'error': '文件不存在'})
            else:
                try:
                    import subprocess
                    subprocess.Popen(['explorer', '/select,', os.path.normpath(p)])
                    self._send_json({'ok': True})
                except Exception as e:
                    self._send_json({'error': str(e)})

        elif path == '/favicon.ico':
            self._send_file(os.path.join(config.RES_DIR, 'dochunt.ico'), 'image/x-icon')

        elif path.startswith('/fonts/'):
            # 内置字体静态资源（本地 woff2 / css），限制在 web/fonts 目录内，防止路径穿越
            rel = path[len('/fonts/'):]
            base = os.path.realpath(os.path.join(config.WEB_DIR, 'fonts'))
            full = os.path.realpath(os.path.join(base, rel))
            if (full.startswith(base + os.sep) and
                    full.lower().endswith(('.css', '.woff2'))):
                ct = ('text/css; charset=utf-8' if full.lower().endswith('.css')
                      else 'font/woff2')
                self._send_file(full, ct)
            else:
                self.send_error(404)

        else:
            self.send_error(404)

    def do_POST(self):
        global _index_pending
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length).decode('utf-8') if length else '{}'
        try:
            data = json.loads(body)
        except Exception:
            data = {}

        if path == '/api/activate':
            # 唤起已有 DocHunt 窗口（重复双击快捷方式时由新进程调用）
            ok = False
            if _activate_cb is not None:
                try:
                    ok = bool(_activate_cb())
                except Exception:
                    ok = False
            self._send_json({'ok': True, 'activated': ok})

        elif path == '/api/add_folder':
            folder = data.get('path', '')
            try:
                indexer.add_folder(folder)
                self._send_json({'ok': True})
            except Exception as e:
                self._send_json({'error': str(e)})

        elif path == '/api/remove_folder':
            folder = data.get('path', '')
            try:
                indexer.remove_folder(folder)
                self._send_json({'ok': True})
            except Exception as e:
                self._send_json({'error': str(e)})

        elif path == '/api/settings':
            try:
                s = save_settings(data)
                resp = {'ok': True, 'settings': s}
                if _last_settings_error:
                    resp['warning'] = _last_settings_error
                self._send_json(resp)
            except Exception as e:
                self._send_json({'ok': False, 'error': str(e)})

        elif path == '/api/index':
            force = _as_bool(data.get('force', False), False)
            only = data.get('only')
            if isinstance(only, str):
                only = [only]
            if not isinstance(only, list) or not only:
                only = None
            if _start_index_job(force, only):
                self._send_json({'ok': True, 'message': '索引已启动'})
            else:
                # 已有索引进度在跑：标记待补跑，不重复启动线程
                self._send_json({'ok': True, 'message': '索引已在进行中，完成后会自动继续'})

        elif path == '/api/index/stop':
            # 停止正在进行的索引：置取消标志并丢弃排队任务；索引线程在下一个检查点停下并保存已完成部分
            if not indexer.get_progress().get('running'):
                self._send_json({'ok': True, 'stopped': False, 'message': '当前没有正在进行的索引任务'})
            else:
                _index_pending = None
                indexer.request_cancel()
                self._send_json({'ok': True, 'stopped': True, 'message': '正在停止索引…'})

        else:
            self.send_error(404)


def main():
    indexer.init_db()
    try:
        ensure_scheduler()          # 定时完全重建索引调度线程（浏览器模式；桌面模式在 desktop.start_server 中启动）
    except Exception:
        pass
    os.makedirs(config.WEB_DIR, exist_ok=True)
    url = 'http://127.0.0.1:%d' % config.PORT
    try:
        server = ThreadingHTTPServer(('127.0.0.1', config.PORT), Handler)
    except OSError as e:
        # 端口被占用：若已是 DocHunt 在运行则直接打开浏览器；否则给出明确提示
        try:
            import urllib.request
            _opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 绕过系统代理
            with _opener.open(url + '/api/ping', timeout=1.5) as r:
                info = json.loads(r.read().decode('utf-8', errors='ignore'))
            if isinstance(info, dict) and info.get('app') == APP_ID:
                print('DocHunt 已在运行，正在打开浏览器：' + url)
                webbrowser.open(url)
                return
        except Exception:
            pass
        print('启动失败：端口 %d 已被其他程序占用。' % config.PORT)
        print('请关闭占用该端口的程序后重试，或修改 config.py 中的 PORT。')
        print('错误信息：%s' % e)
        sys.exit(1)
    print('=' * 50)
    print('  本地文档搜索 已启动')
    print('  打开浏览器访问: ' + url)
    print('  按 Ctrl+C 停止服务')
    print('=' * 50)
    # 自动打开浏览器
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')


if __name__ == '__main__':
    main()
