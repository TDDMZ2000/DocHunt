# -*- coding: utf-8 -*-
"""Windows 系统托盘图标（WinForms NotifyIcon）。
需在 UI 线程创建；左键单击回调 on_open，右键菜单提供「打开 DocHunt」「退出 DocHunt」。
"""
import os


class TrayIcon:
    def __init__(self, icon_path, title, on_open, on_exit):
        import clr
        clr.AddReference('System.Windows.Forms')
        clr.AddReference('System.Drawing')
        from System.Windows.Forms import (
            NotifyIcon, ContextMenuStrip, ToolStripMenuItem, ToolStripSeparator, MouseButtons,
        )
        from System.Drawing import Icon, SystemIcons

        self._MouseButtons = MouseButtons
        self._on_open_cb = on_open
        self._on_exit_cb = on_exit
        self._balloon_shown = False

        # 右键菜单
        self._menu = ContextMenuStrip()
        item_open = ToolStripMenuItem('打开 DocHunt')
        item_open.Click += self._handle_menu_open
        item_exit = ToolStripMenuItem('退出 DocHunt')
        item_exit.Click += self._handle_menu_exit
        self._menu.Items.Add(item_open)
        self._menu.Items.Add(ToolStripSeparator())
        self._menu.Items.Add(item_exit)

        # 托盘图标
        self.notify = NotifyIcon()
        try:
            self.notify.Icon = Icon(icon_path) if icon_path and os.path.isfile(icon_path) else SystemIcons.Application
        except Exception:
            self.notify.Icon = SystemIcons.Application
        self.notify.Text = (title or 'DocHunt')[:63]
        self.notify.ContextMenuStrip = self._menu
        self.notify.MouseClick += self._handle_mouse_click
        self.notify.Visible = True

    def _handle_mouse_click(self, sender, e):
        try:
            if e.Button == self._MouseButtons.Left:
                self._on_open_cb()
        except Exception:
            pass

    def _handle_menu_open(self, sender, e):
        try:
            self._on_open_cb()
        except Exception:
            pass

    def _handle_menu_exit(self, sender, e):
        try:
            self._on_exit_cb()
        except Exception:
            pass

    def show_balloon(self, title, text):
        """首次最小化到托盘时弹出提示气泡（每次运行只提示一次）。"""
        if self._balloon_shown:
            return
        self._balloon_shown = True
        try:
            self.notify.BalloonTipTitle = title
            self.notify.BalloonTipText = text
            self.notify.ShowBalloonTip(3000)
        except Exception:
            pass

    def dispose(self):
        try:
            self.notify.Visible = False
        except Exception:
            pass
        try:
            self.notify.Dispose()
        except Exception:
            pass
        try:
            self._menu.Dispose()
        except Exception:
            pass
