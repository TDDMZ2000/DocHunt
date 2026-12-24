# -*- coding: utf-8 -*-
"""本地文档搜索 - HTTP 服务（纯标准库，无需 Flask）
启动后浏览器访问 http://127.0.0.1:8765
"""
import os
import sys
import re
import json
import time
import webbrowser
import threading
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
}
FONT_SIZE_VALUES = ('small', 'normal', 'large', 'xlarge')
ACCENT_VALUES = ('blue', 'green', 'purple', 'orange', 'red', 'graphite')
CLOSE_ACTIONS = ('tray', 'exit')
RESULT_VIEW_VALUES = ('list', 'grid2', 'grid3', 'table', 'tile')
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


def _run_index(force=False, only=None):
    """索引后台线程：执行 build_index；若期间又有新的索引请求，结束后自动补跑一轮。"""
    global _index_pending
    job = {'force': force, 'only': only}
    while True:
        indexer.build_index(force=job['force'], only_folders=job['only'])
        job = _index_pending
        _index_pending = None
        if not job:
            break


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
    return s


def save_settings(new):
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

        elif path == '/api/export':
            kw = qs.get('q', [''])[0]
            ext = qs.get('ext', [''])[0]
            folder = qs.get('folder', [''])[0]
            sort = qs.get('sort', ['relevance'])[0]
            try:
                rows = search.search_all_for_export(kw, ext, folder, sort)
                import csv, io
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(['文件名', '路径', '类型', '大小(字节)', '修改时间', '命中片段'])
                import datetime
                for r in rows:
                    mt = datetime.datetime.fromtimestamp(r['mtime']).strftime('%Y-%m-%d %H:%M') if r.get('mtime') else ''
                    snip = re.sub(r'<[^>]+>', '', r.get('snippet', ''))
                    writer.writerow([r['name'], r['path'], r['ext'], r['size'], mt, snip])
                data = ('\ufeff' + buf.getvalue()).encode('utf-8')  # BOM 便于 Excel 打开
                self.send_response(200)
                self.send_header('Content-Type', 'text/csv; charset=utf-8')
                self.send_header('Content-Disposition',
                                 'attachment; filename="DocHunt_search_results.csv"')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self._send_json({'error': str(e)})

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
            force = bool(data.get('force', False))
            only = data.get('only')
            if isinstance(only, str):
                only = [only]
            if not isinstance(only, list) or not only:
                only = None
            if indexer.get_progress().get('running'):
                # 已有索引进度在跑：标记待补跑，不重复启动线程
                global _index_pending
                _index_pending = {'force': force, 'only': only}
                self._send_json({'ok': True, 'message': '索引已在进行中，完成后会自动继续'})
            else:
                # 异步执行，避免阻塞 HTTP 服务
                t = threading.Thread(target=_run_index, args=(force, only), daemon=True)
                t.start()
                # 等后台线程进入「运行中」再返回，避免前端首次轮询误判为已完成
                for _ in range(100):
                    if indexer.get_progress().get('running') or not t.is_alive():
                        break
                    time.sleep(0.01)
                self._send_json({'ok': True, 'message': '索引已启动'})

        else:
            self.send_error(404)


def main():
    indexer.init_db()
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
