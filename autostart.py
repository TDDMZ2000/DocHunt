# -*- coding: utf-8 -*-
"""开机自启动管理：写入/删除当前用户注册表 Run 项（无需管理员权限）。"""
import os
import sys

RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
APP_NAME = 'DocHunt'

try:
    import winreg
except ImportError:  # 非 Windows
    winreg = None


def supported():
    return winreg is not None


def _pythonw():
    """优先使用 pythonw.exe（启动时不出现命令行窗口）。"""
    exe = sys.executable or ''
    if exe.lower().endswith('python.exe'):
        cand = os.path.join(os.path.dirname(exe), 'pythonw.exe')
        if os.path.isfile(cand):
            return cand
    return exe


def build_command():
    """开机自启动执行的命令行：pythonw.exe "<软件目录>\\desktop.py" --autostart
    （PyInstaller 打包后直接为 "<exe 路径>" --autostart）"""
    if getattr(sys, 'frozen', False):
        return '"%s" --autostart' % os.path.abspath(sys.executable)
    root = os.path.dirname(os.path.abspath(__file__))
    desktop = os.path.join(root, 'desktop.py')
    return '"%s" "%s" --autostart' % (_pythonw(), desktop)


def get_command():
    """读取当前注册的自启动命令；未启用时返回 ''。"""
    if winreg is None:
        return ''
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, APP_NAME)
            return val if isinstance(val, str) else ''
    except OSError:
        return ''


def is_enabled():
    return bool(get_command())


def set_enabled(enabled):
    """启用或禁用开机自启动，返回 (ok, error)。"""
    if winreg is None:
        return False, '仅支持 Windows 系统'
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, build_command())
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
        return True, ''
    except OSError as e:
        return False, str(e)


def refresh_if_enabled():
    """软件目录移动后，把已启用的自启动命令刷新为当前路径。"""
    if is_enabled():
        old = get_command()
        new = build_command()
        if old != new:
            set_enabled(True)
