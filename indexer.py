# -*- coding: utf-8 -*-
"""DocHunt - 索引器
解析 PDF / DOCX / XLSX / PPTX / EPUB / 文本 等文件正文，写入 SQLite FTS5 索引。
支持增量索引（路径 + 修改时间 + 大小），按批提交保证中断不丢进度。
"""
import os
import re
import sys
import time
import sqlite3
import threading

from config import (
    ROOT, DB_PATH, SKIP_DIRS, TEXT_EXT, OFFICE_EXT, PDF_EXT,
    EPUB_EXT, OLD_OFFICE_EXT, ALL_INDEXABLE,
    MAX_CHARS_PER_FILE, MAX_FILE_SIZE, LOCK_PATH,
)

# 解析进度回调
_progress = {'running': False, 'phase': '', 'current': 0, 'total': 0,
             'message': '', 'added': 0, 'updated': 0, 'skipped': 0,
             'errors': 0, 'deleted': 0, 'cancelling': False}
_lock = threading.Lock()

# 取消标志：界面「停止」按钮（indexer.request_cancel）请求中断当前索引任务；
# build_index 在扫描目录、处理每个文件、清理失效记录时检查，命中后提交已完成部分并退出。
_cancel = threading.Event()

# 大小写不敏感跳过目录
_SKIP_LOWER = {d.lower() for d in SKIP_DIRS}

# 每批提交的文件数 / 最长提交间隔（秒）
COMMIT_EVERY = 20
COMMIT_SECONDS = 3.0


def get_progress():
    with _lock:
        return dict(_progress)


def _set_progress(**kw):
    with _lock:
        _progress.update(kw)


def request_cancel():
    """请求中断当前正在运行的索引任务（在下一个检查点生效；已完成的批次会保留在索引库中）。"""
    _cancel.set()
    with _lock:
        if _progress.get('running'):
            _progress['cancelling'] = True


def clear_cancel():
    """清除取消标志（新一轮索引开始时调用）。"""
    _cancel.clear()


def is_cancel_requested():
    """当前是否已请求取消索引。"""
    return _cancel.is_set()


# ---------------- 路径工具 ----------------

def _norm_folder(path):
    p = os.path.abspath(path)
    if len(p) == 3 and p[1:3] == ':\\':
        return p
    return p.rstrip('\\/')


def _is_child(child, parent):
    """child 是否位于 parent 目录之内（不含相等）。"""
    base = parent.rstrip('\\/') + os.sep
    return child != parent and child.lower().startswith(base.lower())


_ISJUNCTION = getattr(os.path, 'isjunction', None)


def _is_link_dir(path):
    """是否为符号链接 / 目录联接（跟随可能造成循环或重复扫描）。"""
    try:
        if os.path.islink(path):
            return True
        if _ISJUNCTION is not None and _ISJUNCTION(path):
            return True
    except OSError:
        return True
    return False


# ---------------- 索引写锁（跨进程互斥） ----------------
# 界面增量索引、fast_index.py、rebuild_pinyin.py 在写库前都要先获取该锁，
# 防止两个进程同时写 SQLite 造成锁库 / 重复解析。进程异常退出时操作系统会自动释放。

class IndexLock:
    """基于文件字节锁的跨进程互斥锁（Windows 用 msvcrt.locking，其他系统用 fcntl）。"""

    def __init__(self, path=None):
        self.path = path or LOCK_PATH
        self._fd = None

    def acquire(self):
        if self._fd is not None:
            return True
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o666)
        except OSError:
            return False
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            return False
        # 记录持有者 PID（仅便于排查，不影响锁）
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, str(os.getpid()).encode('ascii'))
            os.lseek(fd, 0, os.SEEK_SET)
        except OSError:
            pass
        self._fd = fd
        return True

    def release(self):
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


# ---------------- 数据库 ----------------

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    # 使用 DELETE 日志模式 + FULL 同步：每次 commit 都落盘主库，
    # 避免强制终止/断电时 WAL 中未 checkpoint 的数据丢失。
    con.execute('PRAGMA journal_mode=DELETE')
    con.execute('PRAGMA synchronous=FULL')
    con.execute('''
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            ext TEXT,
            size INTEGER,
            mtime REAL,
            indexed_at REAL,
            chars INTEGER,
            status TEXT,          -- ok / error / skipped
            error TEXT
        )
    ''')
    con.execute('''
        CREATE TABLE IF NOT EXISTS folders (
            path TEXT PRIMARY KEY,
            added_at REAL
        )
    ''')
    # FTS5 普通表（自存正文）：trigram 分词，中文 3 字子串精准匹配
    # path 设为 UNINDEXED 以避免路径污染检索；rowid 与 files 表保持一致
    try:
        con.execute('''
            CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
                path UNINDEXED, name, body,
                tokenize='trigram'
            )
        ''')
    except sqlite3.OperationalError:
        pass
    # 拼音索引表：正文与文件名的拼音串，支持拼音搜索
    try:
        con.execute('''
            CREATE VIRTUAL TABLE IF NOT EXISTS files_pinyin USING fts5(
                path UNINDEXED, name_py, body_py,
                tokenize='trigram'
            )
        ''')
    except sqlite3.OperationalError:
        pass
    con.commit()
    con.close()


def add_folder(path):
    path = _norm_folder(path)
    if not os.path.isdir(path):
        raise ValueError('目录不存在: ' + path)
    init_db()
    con = sqlite3.connect(DB_PATH)
    con.execute('INSERT OR IGNORE INTO folders VALUES (?,?)', (path, time.time()))
    # 新加入的是父目录时，移除其下已有的子目录条目，避免重复扫描
    for (p,) in con.execute('SELECT path FROM folders WHERE path<>?', (path,)).fetchall():
        if _is_child(p, path):
            con.execute('DELETE FROM folders WHERE path=?', (p,))
    con.commit()
    con.close()


def remove_folder(path):
    path = _norm_folder(path)
    init_db()
    con = sqlite3.connect(DB_PATH)
    con.execute('DELETE FROM folders WHERE path=?', (path,))
    # 删除该目录下的文件记录及对应的 FTS 行（按 rowid 精确删除，不动其它目录）
    rows = con.execute('SELECT rowid, path FROM files').fetchall()
    removed = 0
    for rowid, p in rows:
        if p == path or _is_child(p, path):
            for tbl in ('files', 'files_fts', 'files_pinyin'):
                con.execute('DELETE FROM %s WHERE rowid=?' % tbl, (rowid,))
            removed += 1
    con.commit()
    con.close()
    return removed


def list_folders():
    init_db()
    con = sqlite3.connect(DB_PATH)
    rows = con.execute('SELECT path, added_at FROM folders ORDER BY added_at').fetchall()
    con.close()
    return [{'path': p, 'added_at': a} for p, a in rows]


def rebuild_fts():
    """清空 FTS 索引（需重新 build_index(force=True) 填充）。"""
    con = sqlite3.connect(DB_PATH)
    con.execute('DELETE FROM files_fts')
    try:
        con.execute('DELETE FROM files_pinyin')
    except sqlite3.OperationalError:
        pass
    con.commit()
    con.close()


# ---------------- 文本解析 ----------------

def _decode_text(path):
    """文本编码自动探测：UTF-8 -> UTF-8 BOM -> GBK -> Big5 -> latin-1"""
    with open(path, 'rb') as f:
        raw = f.read(MAX_FILE_SIZE)
    for enc in ('utf-8-sig', 'utf-8', 'gb18030', 'big5', 'latin-1'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='ignore')


def parse_pdf(path):
    try:
        import pymupdf
        doc = pymupdf.open(path)
        parts = []
        for i, page in enumerate(doc):
            try:
                txt = page.get_text()
            except Exception:
                txt = ''
            if txt.strip():
                parts.append(txt)
            if sum(len(x) for x in parts) > MAX_CHARS_PER_FILE:
                break
        doc.close()
        return '\n'.join(parts)
    except Exception as e:
        return '__ERROR__' + str(e)


def parse_docx(path):
    try:
        from docx import Document
        d = Document(path)
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(' '.join(c.text for c in row.cells))
        return '\n'.join(parts)[:MAX_CHARS_PER_FILE]
    except Exception as e:
        return '__ERROR__' + str(e)


def parse_xlsx(path):
    try:
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
        parts = []
        for ws in wb.worksheets:
            parts.append('【工作表】' + ws.title)
            n = 0
            for row in ws.iter_rows(values_only=True):
                vals = [str(v) for v in row if v is not None]
                if vals:
                    parts.append(' '.join(vals))
                    n += 1
                if n > 20000:
                    break
        wb.close()
        return '\n'.join(parts)[:MAX_CHARS_PER_FILE]
    except Exception as e:
        return '__ERROR__' + str(e)


def parse_pptx(path):
    try:
        from pptx import Presentation
        prs = Presentation(path)
        parts = []
        for slide in prs.slides:
            for shape in slide.shapes:
                if getattr(shape, 'has_text_frame', False):
                    t = shape.text_frame.text.strip()
                    if t:
                        parts.append(t)
                if getattr(shape, 'has_table', False):
                    for row in shape.table.rows:
                        parts.append(' '.join(c.text for c in row.cells))
        return '\n'.join(parts)[:MAX_CHARS_PER_FILE]
    except Exception as e:
        return '__ERROR__' + str(e)


def parse_epub(path):
    try:
        import zipfile
        from html import unescape
        parts = []
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.lower().endswith(('.html', '.xhtml', '.htm')):
                    raw = z.read(n)
                    txt = raw.decode('utf-8', errors='ignore')
                    txt = re.sub(r'<script.*?</script>', ' ', txt, flags=re.S | re.I)
                    txt = re.sub(r'<style.*?</style>', ' ', txt, flags=re.S | re.I)
                    txt = re.sub(r'<[^>]+>', ' ', txt)
                    parts.append(unescape(txt))
        return '\n'.join(parts)[:MAX_CHARS_PER_FILE]
    except Exception as e:
        return '__ERROR__' + str(e)


def parse_old_office(path):
    """老版 doc/xls/ppt：尝试 antiword / catdoc / xlrd，失败则提取 OLE 中的可读字符串。"""
    import shutil
    import subprocess
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == '.doc':
            for tool in ('antiword', 'catdoc'):
                if shutil.which(tool):
                    r = subprocess.run([tool, path], capture_output=True, timeout=30)
                    if r.returncode == 0:
                        return r.stdout.decode('utf-8', errors='ignore')
        if ext == '.xls':
            try:
                import xlrd
                book = xlrd.open_workbook(path)
                parts = []
                for sh in book.sheets():
                    for r in range(sh.nrows):
                        parts.append(' '.join(str(c.value) for c in sh.row(r)))
                return '\n'.join(parts)[:MAX_CHARS_PER_FILE]
            except ImportError:
                pass
        # 兜底：提取 OLE 流中的可读文本
        raw = open(path, 'rb').read(MAX_FILE_SIZE)
        # UTF-16LE 中文片段
        txt = raw.decode('utf-16-le', errors='ignore')
        chunks = re.findall(r'[\u4e00-\u9fffA-Za-z0-9，。、；：（）]{6,}', txt)
        if chunks:
            return '\n'.join(chunks)[:MAX_CHARS_PER_FILE]
        return ''
    except Exception as e:
        return '__ERROR__' + str(e)


def parse_file(path, ext):
    if ext in PDF_EXT:
        return parse_pdf(path)
    if ext == '.docx':
        return parse_docx(path)
    if ext == '.xlsx':
        return parse_xlsx(path)
    if ext == '.pptx':
        return parse_pptx(path)
    if ext in EPUB_EXT:
        return parse_epub(path)
    if ext in OLD_OFFICE_EXT:
        return parse_old_office(path)
    if ext in TEXT_EXT:
        return _decode_text(path)[:MAX_CHARS_PER_FILE]
    return ''


# ---------------- 拼音转换 ----------------

_py_cache = {}


def _single_pinyin(ch):
    """单字拼音兜底（仅在整段转换异常时使用）。"""
    try:
        from pypinyin import lazy_pinyin, Style
        py = lazy_pinyin(ch, style=Style.NORMAL, errors=lambda x: '')
        return (py[0] if py else ch.lower())
    except Exception:
        return ch.lower()


def to_pinyin(text, max_chars=60000):
    """把中文文本转为连续拼音串（小写、无分隔），用于拼音检索。
    连续中文按整段交给 pypinyin 转换，利用词组上下文正确处理多音字
    （如 重庆→chongqing、银行→yinhang、长城→changcheng、音乐→yinyue）；
    非中文的字母数字保留（小写），其他字符转为空格。只处理前 max_chars 字符以控制索引体积。"""
    if not text:
        return ''
    text = text[:max_chars]
    key = (hash(text), len(text))
    if key in _py_cache:
        return _py_cache[key]
    try:
        from pypinyin import lazy_pinyin, Style
        parts = []
        n = len(text)
        i = 0
        while i < n:
            ch = text[i]
            if '\u4e00' <= ch <= '\u9fff':
                j = i + 1
                while j < n and '\u4e00' <= text[j] <= '\u9fff':
                    j += 1
                run = text[i:j]
                try:
                    syls = lazy_pinyin(run, style=Style.NORMAL, errors=lambda x: x)
                except Exception:
                    syls = []
                if len(syls) == len(run):
                    parts.append(''.join(s.lower() for s in syls))
                else:
                    parts.append(''.join(_single_pinyin(c) for c in run))
                i = j
            elif ch.isalnum():
                parts.append(ch.lower())
                i += 1
            else:
                parts.append(' ')
                i += 1
        result = ''.join(parts)
    except ImportError:
        result = ''
    if len(_py_cache) < 200:
        _py_cache[key] = result
    return result


# ---------------- 索引流程 ----------------

def _collect_folders(con):
    folders = [p for (p,) in con.execute('SELECT path FROM folders ORDER BY path').fetchall()]
    roots = []
    for f in folders:
        if any(_is_child(f, g) for g in folders):
            continue
        roots.append(f)
    return roots


def _finish_cancelled(con, stats, cur, total):
    """被取消后的收尾：提交已完成的部分（含当前未提交的批次），关闭连接并更新进度为「已取消」。"""
    try:
        if con is not None:
            con.commit()
            con.close()
    except Exception:
        pass
    done = stats['added'] + stats['updated']
    if total:
        msg = ('索引已取消：已保存已完成的 %d 个文件（新增 %d，更新 %d，跳过 %d，失败 %d）'
               % (done, stats['added'], stats['updated'], stats['skipped'], stats['errors']))
    else:
        msg = '索引已取消（尚未开始建立索引，索引库未改动）'
    _set_progress(running=False, phase='已取消', current=cur, total=total,
                  cancelling=False,
                  added=stats['added'], updated=stats['updated'],
                  skipped=stats['skipped'], errors=stats['errors'],
                  deleted=stats['deleted'], message=msg)
    return {'cancelled': True, 'error': '已取消', **stats}


def build_index(force=False, progress_cb=None, only_folders=None):
    """扫描已添加文件夹，增量建立索引。按批提交，中断后已完成的批次不会丢失。
    only_folders：仅扫描指定文件夹（如刚新增的文件夹），并只清理该范围内已消失的文件，
    不触碰其它目录的索引记录 —— 用于新增文件夹后快速增量索引。
    取消：其他线程调用 request_cancel() 后，会在扫描 / 解析 / 清理的检查点尽快停下，
    已提交的批次以及取消时未提交的当前批次都会保留，进度 phase 变为「已取消」。"""
    if _progress['running']:
        return {'error': '索引正在进行中'}
    lock = IndexLock()
    if not lock.acquire():
        _set_progress(running=False, phase='错误', cancelling=False,
                      message='另一个索引任务正在运行（如 fast_index.py 或拼音重建），请等待其完成后再试')
        return {'error': '另一个索引任务正在运行，请等待其完成后再试'}
    _cancel.clear()
    _set_progress(running=True, phase='准备', current=0, total=0,
                  message='正在准备索引...', added=0, updated=0, skipped=0,
                  errors=0, deleted=0, cancelling=False)

    stats = {'added': 0, 'updated': 0, 'skipped': 0, 'errors': 0, 'deleted': 0}
    con = None
    try:
        init_db()
        con = sqlite3.connect(DB_PATH)
        con.execute('PRAGMA synchronous=FULL')
        roots = _collect_folders(con)

        if not roots:
            _set_progress(running=False, phase='完成', message='请先添加搜索文件夹')
            return {'error': '请先添加搜索文件夹', **stats}

        # 仅扫描指定文件夹模式（新增文件夹后的快速索引）
        scan_roots = roots
        if only_folders:
            picked = []
            for f in only_folders:
                fp = _norm_folder(f)
                if os.path.isdir(fp) and fp not in picked:
                    picked.append(fp)
            if picked:
                scan_roots = picked

        # 收集所有待索引文件（去重；跳过忽略目录、隐藏目录及符号链接/目录联接）
        _set_progress(phase='扫描', message='正在扫描文件夹…', current=0, total=0)
        candidates = []
        seen = set()
        dirs_seen = 0
        last_report = time.time()
        cancelled = False
        for folder in scan_roots:
            if _cancel.is_set():
                cancelled = True
                break
            if not os.path.isdir(folder):
                continue
            for root, dirs, files in os.walk(folder, topdown=True, onerror=lambda e: None):
                if _cancel.is_set():
                    cancelled = True
                    break
                dirs_seen += 1
                keep = []
                for d in dirs:
                    if d.lower() in _SKIP_LOWER or d.startswith('.'):
                        continue
                    if _is_link_dir(os.path.join(root, d)):
                        continue
                    keep.append(d)
                dirs[:] = keep
                for fn in files:
                    if _cancel.is_set():
                        cancelled = True
                        break
                    if fn.startswith('~$'):
                        continue
                    ext = os.path.splitext(fn)[1].lower()
                    if ext not in ALL_INDEXABLE:
                        continue
                    p = os.path.join(root, fn)
                    if p in seen:
                        continue
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if st.st_size > MAX_FILE_SIZE:
                        continue
                    seen.add(p)
                    candidates.append((p, ext, st.st_size, st.st_mtime))
                # 扫描阶段实时进度（每 0.4 秒刷新已扫描目录数 / 候选文件数）
                now = time.time()
                if now - last_report > 0.4:
                    last_report = now
                    _set_progress(phase='扫描', current=0, total=0,
                                  message='正在扫描文件夹… 已扫描 %s 个目录，发现 %s 个候选文件'
                                          % ('{:,}'.format(dirs_seen), '{:,}'.format(len(candidates))))
                if cancelled:
                    break
            if cancelled:
                break
        if cancelled:
            return _finish_cancelled(con, stats, 0, 0)

        total = len(candidates)
        _set_progress(phase='索引', current=0, total=total,
                      message='扫描完成：%s 个目录、%s 个候选文件'
                              % ('{:,}'.format(dirs_seen), '{:,}'.format(total)))

        # 已有记录：path -> (rowid, size, mtime)
        existing = {}
        for rowid, p, sz, mt in con.execute('SELECT rowid, path, size, mtime FROM files'):
            existing[p] = (rowid, sz, mt)

        pending = 0
        last_commit = time.time()
        done_count = 0
        for i, (p, ext, size, mtime) in enumerate(candidates):
            if _cancel.is_set():
                break
            old = existing.get(p)
            need = force or old is None or old[1] != size or abs((old[2] or 0) - mtime) > 1
            if not need:
                stats['skipped'] += 1
            else:
                try:
                    body = parse_file(p, ext)
                except Exception as e:
                    body = '__ERROR__' + str(e)
                if body.startswith('__ERROR__'):
                    stats['errors'] += 1
                    status, err, body = 'error', body[9:200], ''
                else:
                    status, err = 'ok', None
                    if old is None:
                        stats['added'] += 1
                    else:
                        stats['updated'] += 1

                name = os.path.basename(p)
                now = time.time()
                if old is None:
                    cur = con.execute('''
                        INSERT INTO files
                        (path,name,ext,size,mtime,indexed_at,chars,status,error)
                        VALUES (?,?,?,?,?,?,?,?,?)
                    ''', (p, name, ext, size, mtime, now, len(body), status, err))
                    rowid = cur.lastrowid
                else:
                    rowid = old[0]
                    con.execute('''
                        UPDATE files SET name=?,ext=?,size=?,mtime=?,indexed_at=?,
                        chars=?,status=?,error=? WHERE rowid=?
                    ''', (name, ext, size, mtime, now, len(body), status, err, rowid))
                    con.execute('DELETE FROM files_fts WHERE rowid=?', (rowid,))
                    con.execute('DELETE FROM files_pinyin WHERE rowid=?', (rowid,))

                con.execute(
                    'INSERT INTO files_fts(rowid, path, name, body) VALUES (?,?,?,?)',
                    (rowid, p, name, body))
                name_py, body_py = '', ''
                try:
                    name_py = to_pinyin(name, 500)
                    if body:
                        body_py = to_pinyin(body, 60000)
                except Exception:
                    name_py, body_py = '', ''
                if name_py or body_py:
                    con.execute(
                        'INSERT INTO files_pinyin(rowid, path, name_py, body_py) VALUES (?,?,?,?)',
                        (rowid, p, name_py, body_py))

                pending += 1
                if pending >= COMMIT_EVERY or time.time() - last_commit > COMMIT_SECONDS:
                    con.commit()
                    pending = 0
                    last_commit = time.time()

            if i % 5 == 0 or i == total - 1 or progress_cb:
                _set_progress(current=i + 1, total=total, added=stats['added'],
                              updated=stats['updated'], skipped=stats['skipped'],
                              errors=stats['errors'],
                              message='%s  (%d/%d · 新增%d 更新%d 跳过%d 失败%d)'
                                      % (os.path.basename(p), i + 1, total,
                                         stats['added'], stats['updated'],
                                         stats['skipped'], stats['errors']))
                if progress_cb:
                    progress_cb(i + 1, total)
            done_count = i + 1

        if _cancel.is_set():
            # 用户取消：提交已完成的批次与当前未提交的改动，不做后续的失效文件清理
            return _finish_cancelled(con, stats, done_count, total)

        # 删除已不存在的文件（按 rowid 精确清理三张表）；仅扫描部分目录时只清理该范围内的
        scoped = bool(only_folders)
        for p, (rowid, _, _) in existing.items():
            if _cancel.is_set():
                return _finish_cancelled(con, stats, total, total)
            if p in seen:
                continue
            if scoped and not any(p == r or _is_child(p, r) for r in scan_roots):
                continue
            for tbl in ('files', 'files_fts', 'files_pinyin'):
                con.execute('DELETE FROM %s WHERE rowid=?' % tbl, (rowid,))
            stats['deleted'] += 1
        con.commit()
        con.close()
        con = None
        _set_progress(running=False, phase='完成', current=total, total=total,
                      added=stats['added'], updated=stats['updated'],
                      skipped=stats['skipped'], errors=stats['errors'],
                      deleted=stats['deleted'], cancelling=False,
                      message='索引完成：新增 %d，更新 %d，跳过 %d，失败 %d，移除 %d'
                              % (stats['added'], stats['updated'],
                                 stats['skipped'], stats['errors'], stats['deleted']))
        return stats
    except Exception as e:
        try:
            if con is not None:
                con.commit()
                con.close()
        except Exception:
            pass
        _set_progress(running=False, phase='错误', message=str(e), cancelling=False)
        return {'error': str(e), **stats}
    finally:
        lock.release()


def get_stats():
    init_db()
    con = sqlite3.connect(DB_PATH)
    files_n = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    ok_n = con.execute("SELECT COUNT(*) FROM files WHERE status='ok'").fetchone()[0]
    err_n = con.execute("SELECT COUNT(*) FROM files WHERE status='error'").fetchone()[0]
    total_size = con.execute('SELECT COALESCE(SUM(size),0) FROM files').fetchone()[0]
    last_indexed = con.execute('SELECT MAX(indexed_at) FROM files').fetchone()[0] or 0
    folders_n = con.execute('SELECT COUNT(*) FROM folders').fetchone()[0]
    con.close()
    try:
        db_size = os.path.getsize(DB_PATH)
    except OSError:
        db_size = 0
    return {'files': files_n, 'ok': ok_n, 'errors': err_n, 'total_size': total_size,
            'db_size': db_size, 'last_indexed': last_indexed, 'folders': folders_n}
