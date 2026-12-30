# -*- coding: utf-8 -*-
"""DocHunt - 桌面窗口版入口
后台线程启动本地 HTTP 服务，用系统原生 WebView2 窗口加载界面。
无边框窗口 + 自绘标题栏（右上角最小化 / 最大化 / 关闭）。
关闭按钮行为可在设置中选择：最小化到系统托盘（默认，后台继续运行）或直接退出软件。
支持 --autostart 参数（开机自启动时静默启动到系统托盘，不弹出主窗口）。
推荐用 pythonw.exe 启动（不出现命令行窗口）。
"""
import os
import sys
import json
import time
import threading
import traceback
import webbrowser

import config
import indexer

_T0 = time.time()
_EXITING = False        # 真正退出标志（区分「关闭窗口隐藏到托盘」）
_TRAY = None            # TrayIcon 实例（保持引用，避免被回收）
_LOADED_EVT = threading.Event()   # 页面加载完成事件（托盘图标等非关键初始化等它之后再创建，避免占用 UI 线程）


def _trace(msg):
    """可选启动耗时追踪：写入 %TEMP%\\dochunt_start.log，不影响正常运行。"""
    try:
        import tempfile
        p = os.path.join(tempfile.gettempdir(), 'dochunt_start.log')
        with open(p, 'a', encoding='utf-8') as f:
            f.write('%.3f  %s\n' % (time.time() - _T0, msg))
    except Exception:
        pass


def _log_error(msg):
    try:
        import tempfile
        p = os.path.join(tempfile.gettempdir(), 'dochunt_error.log')
        with open(p, 'a', encoding='utf-8') as f:
            f.write('[%s] %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg))
    except Exception:
        pass


_SINGLE_MUTEX = None    # 单实例互斥体句柄（进程存活期间保持，进程退出自动释放）


def _acquire_single_mutex():
    """获取单实例命名互斥体；已有 DocHunt 实例时返回 None。非 Windows 直接放行。"""
    global _SINGLE_MUTEX
    if os.name != 'nt':
        return True
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.CreateMutexW(None, False, 'Local\\DocHunt_SingleInstance')
        if not handle:
            return True                     # 创建失败时不阻止启动
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS：已有实例
            kernel32.CloseHandle(handle)
            return None
        _SINGLE_MUTEX = handle
        return True
    except Exception:
        return True


def _local_opener():
    """访问本机 127.0.0.1 用的 opener：绕过系统代理。
    注意：Windows 上 urllib 默认会读取 IE/系统代理设置，把 127.0.0.1 的请求也转发给代理，
    未开代理或端口无人监听时会卡到超时（实测启动时白白多等 1.6 秒）。"""
    import urllib.request
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ping_existing(port, timeout=1.2):
    """探测端口上是否已有服务。返回 ('dochunt', info) / ('other', None) / (None, None)。
    先用短超时 TCP 连接快速判断端口是否有人监听（正常启动时没人监听，可立即返回，不必等 HTTP 超时）。"""
    import socket
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.25):
            pass
    except OSError:
        return None, None
    import urllib.request
    url = 'http://127.0.0.1:%d/api/ping' % port
    try:
        req = urllib.request.Request(url, headers={'Connection': 'close'})
        with _local_opener().open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode('utf-8', errors='ignore'))
        if isinstance(data, dict) and data.get('app') == 'dochunt-local-search':
            return 'dochunt', data
        return 'other', None
    except Exception:
        return 'other', None


def _activate_existing(port):
    """调用已有 DocHunt 实例的 /api/activate 唤起其主窗口（从托盘/最小化恢复）。"""
    try:
        import urllib.request
        req = urllib.request.Request(
            'http://127.0.0.1:%d/api/activate' % port, data=b'{}',
            headers={'Content-Type': 'application/json', 'Connection': 'close'})
        with _local_opener().open(req, timeout=2.0) as r:
            r.read()
        return True
    except Exception:
        return False


def _show_error_box(title, text):
    """无控制台模式下用系统消息框提示错误（pythonw 启动时用户能看到原因）。"""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        user32.MessageBoxW.restype = ctypes.c_int
        user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        _log_error('%s: %s' % (title, text))


def _hard_exit():
    """兜底：强制结束整个进程，确保退出后不残留后台服务。"""
    try:
        os._exit(0)
    except Exception:
        pass


def _get_form():
    """获取主窗口对应的 WinForms Form 实例（未创建时返回 None）。"""
    try:
        import webview
        from webview.platforms import winforms
        win = webview.windows[0]
        return winforms.BrowserView.instances.get(win.uid)
    except Exception:
        return None


def _run_on_ui(form, fn):
    """在 WinForms UI 线程上执行 fn（已在 UI 线程则直接执行）。"""
    try:
        from System import Func, Type
        if form.InvokeRequired:
            form.Invoke(Func[Type](fn))
        else:
            fn()
    except Exception:
        _log_error('UI 线程调用失败\n' + traceback.format_exc())


def _close_action():
    """读取设置中的关闭按钮行为：'tray'（默认）或 'exit'。"""
    try:
        from app import load_settings
        action = str(load_settings().get('close_action') or 'tray').lower()
        if action in ('tray', 'exit'):
            return action
    except Exception:
        pass
    return 'tray'


def _show_main_window():
    """从托盘恢复并激活主窗口。"""
    form = _get_form()
    if form is None:
        return False

    def _do():
        try:
            import clr
            clr.AddReference('System.Windows.Forms')
            from System.Windows.Forms import FormWindowState
            if form.WindowState == FormWindowState.Minimized:
                form.WindowState = FormWindowState.Normal
            form.Show()
            form.Activate()
            form.BringToFront()
        except Exception:
            _log_error('显示主窗口失败\n' + traceback.format_exc())

    threading.Thread(target=lambda: _run_on_ui(form, _do), daemon=True).start()
    return True


def _hide_to_tray():
    """隐藏主窗口（任务栏按钮消失），保留托盘图标与后台服务。"""
    form = _get_form()
    if form is None:
        return False
    try:
        _run_on_ui(form, lambda: form.Hide())
        if _TRAY is not None:
            _run_on_ui(form, lambda: _TRAY.show_balloon(
                'DocHunt 仍在后台运行', '单击托盘图标可重新打开窗口；右键图标可退出软件。'))
        _trace('window hidden to tray')
        return True
    except Exception:
        _log_error('隐藏到托盘失败\n' + traceback.format_exc())
        return False


def _quit_app():
    """彻底退出软件（窗口、后台服务、托盘图标一并结束）。"""
    global _EXITING
    _EXITING = True
    _trace('quit requested')

    def _close():
        try:
            import webview
            if webview.windows:
                webview.windows[0].destroy()
        except Exception:
            pass

    threading.Thread(target=_close, daemon=True).start()
    # 正常情况下 webview.start() 返回后会在 finally 中退出；
    # 这里再加一个 0.8 秒兜底，防止个别情况下主循环未返回导致进程残留。
    threading.Timer(0.8, _hard_exit).start()


def _on_window_closing():
    """窗口关闭事件（右上角关闭 / Alt+F4 / 任务栏关闭）。
    返回 False 取消系统关闭，改为隐藏到托盘；返回 True 允许关闭。"""
    if _EXITING:
        return True
    if _close_action() == 'exit':
        return True
    try:
        form = _get_form()
        if form is not None:
            # FormClosing 回调本身就在 UI 线程上，直接 Hide 即可
            try:
                form.Hide()
            except Exception:
                _run_on_ui(form, lambda: form.Hide())
        if _TRAY is not None:
            try:
                _TRAY.show_balloon('DocHunt 仍在后台运行', '单击托盘图标可重新打开窗口；右键图标可退出软件。')
            except Exception:
                pass
        _trace('close intercepted -> hidden to tray')
        return False        # 取消关闭，留在后台
    except Exception:
        _log_error('关闭拦截失败\n' + traceback.format_exc())
        return True


def _setup_tray_when_ready(win):
    """等窗口实例就绪后在 UI 线程创建托盘图标（webview.start 的回调线程中执行）。"""
    global _TRAY
    try:
        from webview.platforms import winforms
        form = None
        for _ in range(200):          # 最多等 10 秒
            form = winforms.BrowserView.instances.get(win.uid)
            if form is not None:
                break
            time.sleep(0.05)
        if form is None:
            _log_error('托盘初始化：未找到窗口实例')
            return

        # 等页面加载完成（或最多等 2.5 秒）再创建托盘图标：
        # 托盘创建要占用 UI 线程，推迟到页面出来之后，不与 WebView2 初始化抢时间。
        _LOADED_EVT.wait(2.5)

        from tray import TrayIcon
        icon_path = os.path.join(config.RES_DIR, 'dochunt.ico')
        made = {}

        def _make():
            try:
                made['tray'] = TrayIcon(
                    icon_path,
                    'DocHunt 本地文档搜索',
                    on_open=_show_main_window,
                    on_exit=lambda: threading.Thread(target=_quit_app, daemon=True).start(),
                )
            except Exception:
                _log_error('托盘图标创建失败\n' + traceback.format_exc())
        _run_on_ui(form, _make)
        _TRAY = made.get('tray')
        if _TRAY is not None:
            _trace('tray icon created')
    except Exception:
        _log_error('托盘初始化异常\n' + traceback.format_exc())


def start_server():
    """在后台线程启动 HTTP 服务（延迟导入，缩短启动时间）。"""
    from http.server import ThreadingHTTPServer
    import app as _app
    try:
        _app.ensure_scheduler()      # 定时完全重建索引调度线程
    except Exception:
        pass
    server = ThreadingHTTPServer(('127.0.0.1', config.PORT), _app.Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class WindowApi:
    """暴露给网页 JS 调用的窗口控制接口。"""

    def __init__(self):
        self._maximized = False

    def close_window(self):
        """右上角关闭按钮：按设置隐藏到托盘或直接退出。"""
        if _close_action() == 'exit':
            _quit_app()
            return {'action': 'exit'}
        if _hide_to_tray():
            return {'action': 'tray'}
        _quit_app()
        return {'action': 'exit'}

    def hide_to_tray(self):
        """隐藏到系统托盘（供界面或脚本调用）。"""
        if _hide_to_tray():
            return {'action': 'tray'}
        return {'action': 'failed'}

    def show_window(self):
        """从托盘恢复主窗口。"""
        return {'ok': _show_main_window()}

    def quit_app(self):
        """彻底退出软件（不进入托盘）。"""
        _quit_app()
        return {'ok': True}

    def minimize_window(self):
        try:
            import webview
            webview.windows[0].minimize()
        except Exception:
            pass

    def maximize_window(self):
        """切换最大化/还原，返回切换后的状态（True=已最大化），供前端切换按钮图标。"""
        try:
            import webview
            w = webview.windows[0]
            if self._maximized:
                w.restore()
                self._maximized = False
            else:
                w.maximize()
                self._maximized = True
            return self._maximized
        except Exception:
            return False

    def start_resize(self, edge):
        """拖动窗口边缘/四角缩放窗口（无边框窗口默认没有系统缩放区，由前端透明热区触发）。
        edge: n / s / e / w / ne / nw / se / sw。阻塞直到松开鼠标左键。"""
        try:
            if self._maximized:
                return False
            import ctypes
            from ctypes import wintypes
            import webview
            from webview.platforms import winforms

            edge = str(edge or '').lower()
            if edge not in ('n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'):
                return False
            win = webview.windows[0]
            form = winforms.BrowserView.instances.get(win.uid)
            if form is None:
                return False

            user32 = ctypes.windll.user32
            user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
            user32.GetCursorPos.argtypes = [ctypes.c_void_p]
            user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            user32.SetWindowPos.restype = wintypes.BOOL
            user32.GetAsyncKeyState.restype = ctypes.c_short
            user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
            user32.LoadCursorW.restype = ctypes.c_void_p
            user32.SetCursor.argtypes = [ctypes.c_void_p]
            user32.SetCursor.restype = ctypes.c_void_p

            class RECT(ctypes.Structure):
                _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                            ('right', wintypes.LONG), ('bottom', wintypes.LONG)]

            class POINT(ctypes.Structure):
                _fields_ = [('x', wintypes.LONG), ('y', wintypes.LONG)]

            hwnd = form.Handle.ToInt64()
            rect = RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            pt = POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            x0, y0 = rect.left, rect.top
            w0, h0 = rect.right - rect.left, rect.bottom - rect.top
            mx0, my0 = pt.x, pt.y
            scale = getattr(form, '_scale', 1.0) or 1.0
            min_w = int(900 * scale)
            min_h = int(600 * scale)

            # 拖动期间保持对应方向的双箭头光标
            cur_id = {'e': 32644, 'w': 32644, 'n': 32645, 's': 32645,
                      'nw': 32642, 'se': 32642, 'ne': 32643, 'sw': 32643}[edge]
            hcur = user32.LoadCursorW(None, ctypes.c_void_p(cur_id))

            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            last = None
            t_end = time.time() + 120
            while (user32.GetAsyncKeyState(0x01) & 0x8000) and time.time() < t_end:
                if hcur:
                    user32.SetCursor(hcur)
                pt = POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                dx, dy = pt.x - mx0, pt.y - my0
                nx, ny, nw, nh = x0, y0, w0, h0
                if 'e' in edge:
                    nw = w0 + dx
                if 'w' in edge:
                    nw = w0 - dx
                    nx = x0 + dx
                if 's' in edge:
                    nh = h0 + dy
                if 'n' in edge:
                    nh = h0 - dy
                    ny = y0 + dy
                if nw < min_w:
                    nw = min_w
                    if 'w' in edge:
                        nx = x0 + w0 - min_w
                if nh < min_h:
                    nh = min_h
                    if 'n' in edge:
                        ny = y0 + h0 - min_h
                cur = (int(nx), int(ny), int(nw), int(nh))
                if cur != last:
                    user32.SetWindowPos(hwnd, None, cur[0], cur[1], cur[2], cur[3],
                                        SWP_NOZORDER | SWP_NOACTIVATE)
                    last = cur
                time.sleep(0.008)
            return True
        except Exception:
            _log_error('窗口缩放失败\n' + traceback.format_exc())
            return False

    def start_drag(self):
        """按住标题栏拖动窗口（无边框窗口用；前端只在标题栏空白处触发，内容区不再整窗可拖）。
        阻塞直到松开鼠标左键。最大化状态下不拖动。"""
        try:
            if self._maximized:
                return False
            import ctypes
            from ctypes import wintypes
            import webview
            from webview.platforms import winforms

            win = webview.windows[0]
            form = winforms.BrowserView.instances.get(win.uid)
            if form is None:
                return False

            user32 = ctypes.windll.user32
            user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
            user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            user32.SetWindowPos.restype = wintypes.BOOL
            user32.GetAsyncKeyState.restype = ctypes.c_short

            class RECT(ctypes.Structure):
                _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                            ('right', wintypes.LONG), ('bottom', wintypes.LONG)]

            class POINT(ctypes.Structure):
                _fields_ = [('x', wintypes.LONG), ('y', wintypes.LONG)]

            hwnd = form.Handle.ToInt64()
            rect = RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            pt = POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            x0, y0 = rect.left, rect.top
            mx0, my0 = pt.x, pt.y

            SWP_NOSIZE = 0x0001
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            last = None
            t_end = time.time() + 120
            while (user32.GetAsyncKeyState(0x01) & 0x8000) and time.time() < t_end:
                pt = POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                cur = (x0 + pt.x - mx0, y0 + pt.y - my0)
                if cur != last:
                    user32.SetWindowPos(hwnd, None, int(cur[0]), int(cur[1]), 0, 0,
                                        SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
                    last = cur
                time.sleep(0.008)
            return True
        except Exception:
            _log_error('窗口拖动失败\n' + traceback.format_exc())
            return False


def main():
    _trace('main enter (desktop.py imported)')
    auto_start = any(a in ('--autostart', '--minimized', '--tray') for a in sys.argv[1:])

    # 单实例保护：已有 DocHunt 在运行（含最小化到托盘 / 正在启动）时唤起其窗口后退出，
    # 避免重复双击快捷方式启动多个实例争抢 8765 端口。
    if not _acquire_single_mutex():
        for _ in range(20):
            state, _info = _ping_existing(config.PORT, timeout=0.6)
            if state == 'dochunt':
                _activate_existing(config.PORT)
                _trace('existing instance activated, exit')
                return
            time.sleep(0.15)
        _show_error_box('DocHunt 已在运行', 'DocHunt 已经在运行（可能正在启动中），请稍候查看窗口或系统托盘。')
        return
    state, _info = _ping_existing(config.PORT)
    if state == 'dochunt':
        _activate_existing(config.PORT)
        _trace('existing DocHunt detected, activated, exit')
        return
    if state == 'other':
        _show_error_box('DocHunt 无法启动', '端口 %d 已被其他程序占用，DocHunt 无法启动。\n\n'
                        '请关闭占用该端口的程序后重试，或修改 config.py 中的 PORT。' % config.PORT)
        _trace('port occupied by other app, exit')
        return

    url = 'http://127.0.0.1:%d' % config.PORT
    os.makedirs(config.WEB_DIR, exist_ok=True)
    webview_data = config.WEBVIEW_DATA_DIR
    try:
        os.makedirs(webview_data, exist_ok=True)
    except OSError:
        webview_data = None

    # 后端（索引库初始化 + 本地 HTTP 服务 + 搜索连接池预热）放到后台线程启动，
    # 与主线程的 pywebview / WebView2 初始化并行，缩短窗口出现与页面显示时间。
    server_box = {}

    def _boot_backend():
        try:
            indexer.init_db()
        except Exception:
            _log_error('索引库初始化失败\n' + traceback.format_exc())
        # 软件目录可能移动过：已启用开机自启动时，刷新注册表里的启动路径
        try:
            import autostart
            autostart.refresh_if_enabled()
        except Exception:
            pass
        try:
            server_box['server'] = start_server()
        except OSError as e:
            state, _info = _ping_existing(config.PORT, timeout=2.0)
            if state == 'dochunt':
                _activate_existing(config.PORT)
                _trace('bind failed but existing DocHunt found, activated, exit')
            else:
                _show_error_box('DocHunt 无法启动', '端口 %d 已被其他程序占用，DocHunt 无法启动。\n\n'
                                '请关闭占用该端口的程序后重试，或修改 config.py 中的 PORT。\n\n'
                                '错误信息：%s' % (config.PORT, e))
                _trace('bind failed: %s' % e)
            _hard_exit()
            return
        # 注册「唤起主窗口」回调：重复启动 DocHunt 时新进程会调用 /api/activate
        try:
            import app as _app
            _app.set_activate_callback(_show_main_window)
        except Exception:
            pass
        _trace('http server started')
        # 预热搜索连接池 + SQLite 缓存，避免首次搜索冷启动
        try:
            import search
            search.warmup(4)
            _trace('search pool warmed')
        except Exception:
            pass

    threading.Thread(target=_boot_backend, daemon=True).start()

    try:
        import webview
        _trace('pywebview imported')
    except ImportError:
        _log_error('pywebview 未安装，改用浏览器模式\n' + traceback.format_exc())
        for _ in range(100):
            if 'server' in server_box:
                break
            time.sleep(0.05)
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        try:
            if 'server' in server_box:
                server_box['server'].shutdown()
        except Exception:
            pass
        return

    def _on_page_loaded(*a, **k):
        _trace('page loaded event')
        _LOADED_EVT.set()

    try:
        api = WindowApi()
        win = webview.create_window(
            'DocHunt',
            url,
            width=1280,
            height=820,
            min_size=(900, 600),
            resizable=True,
            fullscreen=False,
            hidden=auto_start,          # 开机自启动时静默启动到托盘，不弹主窗口
            frameless=True,
            easy_drag=False,           # 关闭「整窗任意位置可拖」，只允许按住标题栏拖动（见 start_drag）
            background_color='#F5F6F7',
            js_api=api,
        )
        try:
            win.events.loaded += _on_page_loaded
            win.events.closing += _on_window_closing
        except Exception:
            pass
        _trace('window created')
        # 持久化 WebView 配置目录：复用缓存，启动更快，也保留本地偏好
        webview.start(
            _setup_tray_when_ready,
            args=(win,),
            private_mode=False,
            storage_path=webview_data,
            icon=os.path.join(config.RES_DIR, 'dochunt.ico'),
        )
        _trace('webview exited')
    except Exception:
        _log_error('桌面窗口启动失败，改用浏览器模式\n' + traceback.format_exc())
        try:
            webbrowser.open(url)
        except Exception:
            pass
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    finally:
        try:
            if _TRAY is not None:
                _TRAY.dispose()
        except Exception:
            pass
        try:
            srv = server_box.get('server')
            if srv is not None:
                srv.shutdown()
                srv.server_close()
        except Exception:
            pass
        _hard_exit()


if __name__ == '__main__':
    main()
