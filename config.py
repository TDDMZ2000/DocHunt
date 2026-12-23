# -*- coding: utf-8 -*-
"""本地文档搜索 - 配置"""
import os
import sys

# 软件根目录（源码运行时为本文件所在目录；PyInstaller 打包后为 exe 所在目录，用于放 index、settings.json）
if getattr(sys, 'frozen', False):
    ROOT = os.path.dirname(os.path.abspath(sys.executable))
    # 打包进 exe 的只读资源目录（web、图标等）
    RES_DIR = getattr(sys, '_MEIPASS', ROOT)
else:
    ROOT = os.path.dirname(os.path.abspath(__file__))
    RES_DIR = ROOT
# 索引数据单独放在 index 子目录
DATA_DIR = os.path.join(ROOT, 'index')
WEB_DIR = os.path.join(RES_DIR, 'web')
DB_PATH = os.path.join(DATA_DIR, 'search.db')
# WebView2 配置/缓存目录（随索引目录存放，放在 SSD 上启动更快、复用缓存）
WEBVIEW_DATA_DIR = os.path.join(DATA_DIR, 'webview_data')
# 软件设置（默认筛选类型等），与索引分开存放，随软件目录保留
SETTINGS_PATH = os.path.join(ROOT, 'settings.json')
# 索引写入互斥锁文件（界面索引 / fast_index.py / rebuild_pinyin.py 共用，防止多进程同时写库）
LOCK_PATH = os.path.join(DATA_DIR, 'index.lock')

# 服务端口
PORT = 8765

# 索引时跳过的目录名
SKIP_DIRS = {
    '.git', '.svn', '.hg', 'node_modules', '__pycache__', '.venv', 'venv',
    'AppData', 'ProgramData', '$Recycle.Bin', 'System Volume Information',
    '.workbuddy', '.cache', '.idea', '.vscode', 'site-packages',
    'dist', 'build', 'target', '.next', '.nuxt',
    # Windows 兼容性目录联接（指向 AppData 等）与系统缓存目录
    'Application Data', 'Cookies', 'Local Settings', 'My Documents', 'NetHood',
    'PrintHood', 'Recent', 'SendTo', 'Templates', 'Start Menu', 'History',
    'OneDriveTemp', 'MSOCache', 'PerfLogs', 'Recovery',
}

# 支持正文解析的扩展名
TEXT_EXT = {
    '.txt', '.md', '.markdown', '.rst', '.log', '.csv', '.tsv',
    '.py', '.js', '.ts', '.jsx', '.tsx', '.java', '.c', '.cpp', '.h',
    '.hpp', '.cs', '.go', '.rs', '.php', '.rb', '.sh', '.bat', '.ps1',
    '.sql', '.json', '.yaml', '.yml', '.xml', '.html', '.htm', '.css',
    '.ini', '.cfg', '.conf', '.toml', '.properties', '.dockerfile',
}
OFFICE_EXT = {'.docx', '.xlsx', '.pptx'}
PDF_EXT = {'.pdf'}
EPUB_EXT = {'.epub'}
OLD_OFFICE_EXT = {'.doc', '.xls', '.ppt'}

ALL_INDEXABLE = TEXT_EXT | OFFICE_EXT | PDF_EXT | EPUB_EXT | OLD_OFFICE_EXT

# 单文件正文最大索引字符数（防止超大文件拖垮索引）
MAX_CHARS_PER_FILE = 2_000_000
# 单文件大小上限 200MB
MAX_FILE_SIZE = 200 * 1024 * 1024
