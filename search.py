# -*- coding: utf-8 -*-
"""本地文档搜索 - 查询逻辑
FTS5 trigram 精准匹配（>=3字） + LIKE 兜底（1~2字 / FTS零命中）。
支持中文检索与拼音检索；支持按相关度/时间/名称排序。
"""
import os
import queue
import re
import sqlite3
import threading

from config import DB_PATH, ALL_INDEXABLE as _DOC_EXTS

# ---------------- 只读连接池 ----------------
# 每个请求复用连接，保留 128MB 页缓存 + mmap，避免每次查询都重建缓存。
_POOL = queue.LifoQueue()
_POOL_MAX = 6
_CONN_POOL_LOCK = threading.Lock()


def _new_conn():
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA cache_size=-131072')      # 128MB
        con.execute('PRAGMA mmap_size=2000000000')    # 2GB mmap
        con.execute('PRAGMA temp_store=MEMORY')
    except sqlite3.OperationalError:
        pass
    return con


def _get_conn():
    try:
        return _POOL.get_nowait()
    except queue.Empty:
        return _new_conn()


def _put_conn(con):
    if con is None:
        return
    if _POOL.qsize() < _POOL_MAX:
        _POOL.put(con)
    else:
        try:
            con.close()
        except Exception:
            pass


def _like_escape(s):
    """转义 LIKE 模式里的特殊字符（\\、%、_），配合 ESCAPE '\\' 使用。
    不转义的话，搜索单个 % 或 _ 会被当成通配符，返回几乎所有文档。"""
    return str(s).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


_LIKE_ESCAPE = " ESCAPE '\\'"


def _strip_path_quotes(raw):
    """清理路径筛选输入：去首尾空白/零宽字符、去成对引号（资源管理器「复制文件地址」会带双引号）、
    去 Windows 长路径前缀（\\\\?\\ 等）。"""
    s = str(raw or '').strip().lstrip('\ufeff\u200b').strip()
    pairs = {'"': '"', "'": "'", '\u201c': '\u201d', '\u2018': '\u2019', '\u300c': '\u300d'}
    while len(s) >= 2 and pairs.get(s[0]) == s[-1]:
        s = s[1:-1].strip()
    for pre in ('\\\\?\\', '\\\\.\\'):
        if s.startswith(pre):
            s = s[len(pre):]
    return s.strip()


def _folder_clause(folder_filter):
    """把「路径」筛选输入解析为 SQL 条件与参数，返回 (clause, params)；空输入返回 (None, [])。

    兼容各种复制/输入方式：
      - 完整文件夹路径：D:\\资料\\报告（正/反斜杠、尾随斜杠、盘符大小写、带引号均可），按目录边界匹配；
      - 具体文件路径：D:\\资料\\报告\\a.pdf → 只匹配该文件；
      - 只写盘符：D: 或 D:\\ → 匹配整个盘；
      - 只写文件夹名或相对路径片段：报告 / 资料\\报告 → 匹配任意层级下的同名目录（按目录边界）。
    """
    s = _strip_path_quotes(folder_filter)
    if not s:
        return None, []
    s = s.replace('/', '\\')
    if re.match(r'^[a-zA-Z]:$', s):
        s += '\\'
    is_abs = bool(re.match(r'^[a-zA-Z]:\\', s)) or s.startswith('\\\\')
    if is_abs:
        norm = os.path.normpath(s)
        looks_file = False
        try:
            if os.path.isdir(norm):
                looks_file = False
            elif os.path.isfile(norm):
                looks_file = True
        except OSError:
            pass
        if not looks_file:
            ext = os.path.splitext(norm)[1].lower()
            # 本地不存在该路径时按扩展名判断：形如 ...\\xxx.pdf 的按具体文件精确匹配
            if ext in _DOC_EXTS and '\\' in norm[3:]:
                looks_file = True
        if looks_file:
            return "f.path LIKE ?" + _LIKE_ESCAPE, [_like_escape(norm)]
        prefix = norm.rstrip('\\') + '\\'
        return "f.path LIKE ?" + _LIKE_ESCAPE, [_like_escape(prefix) + '%']
    # 非完整路径：文件夹名 / 相对路径片段 → 按路径片段匹配（如「专题报告」匹配 ...\\专题报告\\...）
    frag = re.sub(r'\\+', '\\\\', s).strip('\\')
    while frag.startswith('.\\'):
        frag = frag[2:]
    frag = frag.strip('\\')
    if not frag or frag in ('.', '..'):
        return None, []
    return "f.path LIKE ?" + _LIKE_ESCAPE, ['%' + _like_escape('\\' + frag + '\\') + '%']


# ---------------- 短词 LIKE 扫描结果缓存 ----------------
# 1~2 字关键词（或 FTS 零命中）需要全表扫描正文（真实索引约 5.6GB），同一短词重复搜索、
# 翻页都会重新扫描。这里按 (关键词, 筛选条件, 排序) 缓存完整结果，用数据库文件的 mtime/size 校验失效。
_LIKE_CACHE = {}
_LIKE_CACHE_MAX = 6
_LIKE_CACHE_MAX_ROWS = 20000
_LIKE_CACHE_LOCK = threading.Lock()


def _db_stamp():
    try:
        st = os.stat(DB_PATH)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _like_cache_get(key):
    stamp = _db_stamp()
    with _LIKE_CACHE_LOCK:
        ent = _LIKE_CACHE.get(key)
        if ent is None:
            return None
        if ent[0] != stamp:
            _LIKE_CACHE.pop(key, None)
            return None
        return ent[1], ent[2]


def _like_cache_put(key, rows, total):
    if total > _LIKE_CACHE_MAX_ROWS:
        return
    stamp = _db_stamp()
    with _LIKE_CACHE_LOCK:
        if len(_LIKE_CACHE) >= _LIKE_CACHE_MAX and key not in _LIKE_CACHE:
            try:
                _LIKE_CACHE.pop(next(iter(_LIKE_CACHE)))
            except StopIteration:
                pass
        _LIKE_CACHE[key] = (stamp, rows, total)


def _run_parallel(fns):
    """并行执行若干查询函数（各自从池中取连接），返回结果列表。"""
    if len(fns) == 1:
        return [fns[0]()]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(fns)) as ex:
        futs = [ex.submit(f) for f in fns]
        return [f.result() for f in futs]


def warmup(connections=4):
    """启动后在后台预热连接池与 SQLite 缓存，避免首次搜索冷启动。"""
    cons = []
    try:
        for _ in range(min(connections, _POOL_MAX)):
            con = _get_conn()
            try:
                con.execute('SELECT COUNT(*) FROM files').fetchone()
                con.execute('SELECT rowid FROM files_fts LIMIT 1').fetchone()
            except sqlite3.OperationalError:
                pass
            cons.append(con)
    except Exception:
        pass
    finally:
        for con in cons:
            _put_conn(con)


def _fts_query(kw):
    """把用户输入转成 FTS5 MATCH 表达式。多词用 AND。"""
    words = re.findall(r'[\w\u4e00-\u9fff]+', kw)
    if not words:
        return None
    return ' AND '.join('"%s"' % w.replace('"', '') for w in words)


def is_pinyin_query(kw):
    """是否为纯字母/数字输入（无中文），至少3个字母。"""
    letters = re.sub(r'[^a-zA-Z]', '', kw)
    return len(letters) >= 3 and not re.search(r'[\u4e00-\u9fff]', kw)


_PINYIN_SYLLABLES = None
_PINYIN_LIKE_CACHE = {}
_TONE_MAP = str.maketrans({
    'ā': 'a', 'á': 'a', 'ǎ': 'a', 'à': 'a',
    'ē': 'e', 'é': 'e', 'ě': 'e', 'è': 'e',
    'ī': 'i', 'í': 'i', 'ǐ': 'i', 'ì': 'i',
    'ō': 'o', 'ó': 'o', 'ǒ': 'o', 'ò': 'o',
    'ū': 'u', 'ú': 'u', 'ǔ': 'u', 'ù': 'u',
    'ǖ': 'v', 'ǘ': 'v', 'ǚ': 'v', 'ǜ': 'v', 'ü': 'v',
    'ń': 'n', 'ň': 'n', 'ǹ': 'n', 'ḿ': 'm',
})


def _pinyin_syllables():
    """从 pypinyin 字典构建合法拼音音节集合（如 she / ji / hong / shui）。"""
    global _PINYIN_SYLLABLES
    if _PINYIN_SYLLABLES is not None:
        return _PINYIN_SYLLABLES
    s = set()
    try:
        from pypinyin.pinyin_dict import pinyin_dict
        for v in pinyin_dict.values():
            for item in str(v).split(','):
                it = item.strip().translate(_TONE_MAP).lower()
                if it and it.isalpha() and it.isascii():
                    s.add(it)
    except Exception:
        pass
    _PINYIN_SYLLABLES = s
    return s


def looks_like_pinyin(kw):
    """判断纯字母输入能否完整切分为合法拼音音节（如 sheji=she+ji、hongshui=hong+shui）。
    用于区分「拼音检索」与「英文检索」：design 无法切分，走主索引字面检索；
    sheji 可切分，优先走拼音索引（零结果再回退主索引）。"""
    letters = re.sub(r'[^a-zA-Z]', '', kw).lower()
    if len(letters) < 3 or re.search(r'[\u4e00-\u9fff]', kw):
        return False
    cached = _PINYIN_LIKE_CACHE.get(letters)
    if cached is not None:
        return cached
    syls = _pinyin_syllables()
    if not syls:
        res = True
    else:
        n = len(letters)
        ok = [False] * (n + 1)
        ok[0] = True
        for i in range(1, n + 1):
            for l in range(1, min(6, i) + 1):
                if ok[i - l] and letters[i - l:i] in syls:
                    ok[i] = True
                    break
        res = ok[n]
    if len(_PINYIN_LIKE_CACHE) < 500:
        _PINYIN_LIKE_CACHE[letters] = res
    return res


def _order_clause(sort, fts_table=None):
    """根据排序方式返回 ORDER BY 子句。"""
    if sort == 'mtime':
        return 'f.mtime DESC'
    if sort == 'name':
        return 'f.name COLLATE NOCASE ASC'
    # 默认相关度
    if fts_table:
        return 'bm25(%s)' % fts_table
    return 'f.mtime DESC'


_PY_CHAR = {}


def _char_to_pinyin(ch):
    from pypinyin import lazy_pinyin, Style
    v = _PY_CHAR.get(ch)
    if v is None:
        r = lazy_pinyin(ch, style=Style.NORMAL, errors=lambda x: '')
        v = r[0] if r else ch.lower()
        _PY_CHAR[ch] = v
    return v


_PY_MAP_CACHE = {}


def _build_pinyin_text(src):
    """把中文文本转成拼音串并记录每个字符对应的拼音区间，映射规则与 indexer.to_pinyin 一致：
    连续中文按整段交给 pypinyin（利用词组上下文正确处理多音字），字母数字小写保留，其他转空格。
    返回 (py_text, pos_map)，pos_map 每项为 (拼音起, 拼音止, 字符起, 字符止)。
    结果做少量缓存：同一文档预览里前后跳转命中时无需重复转换。"""
    key = (hash(src), len(src))
    cached = _PY_MAP_CACHE.get(key)
    if cached is not None:
        return cached
    from pypinyin import lazy_pinyin, Style
    parts = []
    pos_map = []
    cur = 0
    n = len(src)
    i = 0
    while i < n:
        ch = src[i]
        if '\u4e00' <= ch <= '\u9fff':
            j = i + 1
            while j < n and '\u4e00' <= src[j] <= '\u9fff':
                j += 1
            run = src[i:j]
            try:
                syls = lazy_pinyin(run, style=Style.NORMAL, errors=lambda x: x)
            except Exception:
                syls = []
            if len(syls) != len(run):
                syls = [_char_to_pinyin(c) for c in run]
            for k, seg in enumerate(syls):
                seg = seg.lower()
                parts.append(seg)
                pos_map.append((cur, cur + len(seg), i + k, i + k + 1))
                cur += len(seg)
            i = j
        else:
            seg = ch.lower() if ch.isalnum() else ' '
            parts.append(seg)
            pos_map.append((cur, cur + len(seg), i, i + 1))
            cur += len(seg)
            i += 1
    result = (''.join(parts), pos_map)
    if len(_PY_MAP_CACHE) >= 4:
        _PY_MAP_CACHE.clear()
    _PY_MAP_CACHE[key] = result
    return result


def _locate_pinyin_hits(body, keyword, max_scan=60000, limit=2000):
    """定位拼音关键词在正文中的全部命中（汉字字符区间），返回 [(start, end), ...]。
    映射规则与 indexer.to_pinyin 保持一致（整段中文按词组转拼音，多音字与索引一致）。
    仅扫描前 max_scan 个字符（与拼音索引的 60000 字上限一致）。"""
    needle = re.sub(r'[^a-z0-9]', '', keyword.lower())
    if not needle or not body:
        return []
    try:
        import pypinyin  # noqa: F401
    except ImportError:
        return []
    src = body[:max_scan]
    py_text, pos_map = _build_pinyin_text(src)
    hits = []
    start_idx = 0
    n = len(needle)
    pi = 0
    while len(hits) < limit:
        idx = py_text.find(needle, start_idx)
        if idx < 0:
            break
        end_py = idx + n
        while pi < len(pos_map) and pos_map[pi][1] <= idx:
            pi += 1
        k = pi
        cs = ce = None
        while k < len(pos_map) and pos_map[k][0] < end_py:
            ps, pe, a, b = pos_map[k]
            if ps >= end_py:
                break
            if cs is None:
                cs = a
            ce = b
            k += 1
        if cs is not None:
            hits.append((cs, ce))
        start_idx = idx + n
    return hits


def _locate_pinyin(body, keyword, max_scan=60000):
    hits = _locate_pinyin_hits(body, keyword, max_scan, limit=1)
    return hits[0] if hits else None


def _pinyin_snippet(body, py_kw, max_chars=180):
    """在中文正文中定位拼音命中位置，返回带 <mark> 的片段。
    与 _locate_pinyin_hits 共享缓存化的单字拼音映射，避免逐字调用 lazy_pinyin。"""
    if not body:
        return ''
    try:
        import pypinyin  # noqa: F401
    except ImportError:
        return body[:max_chars]
    src = body[:8000]
    # 先扫前 2500 字（命中往往在前面），找不到再扩到 8000 字，减少逐字转换开销
    hits = _locate_pinyin_hits(src[:2500], py_kw, max_scan=2500, limit=1)
    if not hits:
        hits = _locate_pinyin_hits(src, py_kw, max_scan=8000, limit=1)
    if not hits:
        return src[:max_chars]
    start_char, end_char = hits[0]
    lo = max(0, start_char - 40)
    hi = min(len(src), end_char + 60)
    before = src[lo:start_char]
    hit = src[start_char:end_char]
    after = src[end_char:hi]
    esc = lambda s: s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('\n', ' ').replace('\r', ' ')
    return ('…' if lo > 0 else '') + esc(before) + '<mark>' + esc(hit) + '</mark>' + esc(after) + ('…' if hi < len(src) else '')


def _finish(rows, keyword, pinyin_mode, words=None):
    """统一处理片段转义与高亮。多词查询时高亮片段中出现的所有词。"""
    hl_words = [w for w in (words or [keyword]) if w]
    results = []
    for r in rows:
        snip = r['snip'] if 'snip' in r.keys() else ''
        if snip:
            if not pinyin_mode:
                snip = snip.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                snip = snip.replace('&lt;mark&gt;', '<mark>').replace('&lt;/mark&gt;', '</mark>')
                snip = snip.replace('\n', ' ').replace('\r', ' ')
                if '<mark>' not in snip and hl_words:
                    pat = '|'.join(re.escape(w) for w in sorted(set(hl_words), key=len, reverse=True))
                    try:
                        snip = re.sub(pat, lambda m: '<mark>%s</mark>' % m.group(0),
                                      snip, count=3, flags=re.I)
                    except re.error:
                        pass
        results.append({
            'path': r['path'], 'name': r['name'], 'ext': r['ext'] or '',
            'size': r['size'] or 0, 'mtime': r['mtime'] or 0,
            'snippet': snip,
        })
    return results


def _search_pinyin(keyword, params, where_extra, limit, offset, sort):
    """拼音索引检索（files_pinyin 表）：返回 (总命中数, 结果行列表)。
    片段只取正文前 8000 字，结果与计数并行查询。"""
    py = re.sub(r'[^a-z0-9]', '', keyword.lower())
    if not py:
        return 0, []
    fq = '"%s"' % py.replace('"', '')

    def _pinyin_rows():
        con = _get_conn()
        try:
            # 第一步：只查元数据（不碰大正文表），确定分页后的目标行
            sql = '''
                SELECT f.rowid AS rid, f.path, f.name, f.ext, f.size, f.mtime
                FROM files_pinyin py
                JOIN files f ON f.rowid = py.rowid
                WHERE files_pinyin MATCH ? AND f.status='ok' ''' + where_extra + '''
                ORDER BY ''' + _order_clause(sort, 'files_pinyin') + ''' LIMIT ? OFFSET ?
            '''
            base = con.execute(sql, [fq] + params + [limit, offset]).fetchall()
            if not base:
                return []
            # 第二步：只取当前页这些行的正文前 8000 字（供生成拼音片段）
            ids = [r['rid'] for r in base]
            q = ('SELECT rowid, substr(body, 1, 8000) AS body FROM files_fts '
                 'WHERE rowid IN (%s)' % ','.join('?' for _ in ids))
            bodies = {r[0]: r[1] for r in con.execute(q, ids).fetchall()}
            return [dict(r) | {'body': bodies.get(r['rid']) or ''} for r in base]
        finally:
            _put_conn(con)

    def _pinyin_count():
        con = _get_conn()
        try:
            sql = '''
                SELECT COUNT(*) FROM files_pinyin py JOIN files f ON f.rowid=py.rowid
                WHERE files_pinyin MATCH ? AND f.status='ok' ''' + where_extra
            return con.execute(sql, [fq] + params).fetchone()[0]
        finally:
            _put_conn(con)

    try:
        found, total = _run_parallel([_pinyin_rows, _pinyin_count])
        rows = []
        for r in found:
            r['snip'] = _pinyin_snippet(r.get('body') or '', py)
            rows.append(r)
        return total, rows
    except sqlite3.OperationalError as e:
        print('pinyin search error:', e)
        return 0, []


def _search_fts(keyword, params, where_extra, limit, offset, sort):
    """主索引检索（FTS5 trigram 字面匹配 + LIKE 兜底），返回 (总命中数, 结果行列表)。"""
    fq = _fts_query(keyword)
    rows = []
    total = 0
    if fq:
        words = re.findall(r'[\w\u4e00-\u9fff]+', keyword)
        probe = words[0] if len(words) > 1 else keyword

        def _fts_rows():
            con = _get_conn()
            try:
                # 不用 snippet()（对超大正文很慢），改用 INSTR 截取关键词附近片段，高亮交给 _finish
                sql = '''
                    SELECT f.path, f.name, f.ext, f.size, f.mtime,
                           substr(fts.body, MAX(1, INSTR(LOWER(fts.body), LOWER(?)) - 40), 160) AS snip
                    FROM files_fts fts JOIN files f ON f.rowid = fts.rowid
                    WHERE files_fts MATCH ? AND f.status='ok' ''' + where_extra + '''
                    ORDER BY ''' + _order_clause(sort, 'files_fts') + ''' LIMIT ? OFFSET ?
                '''
                return con.execute(sql, [probe, fq] + params + [limit, offset]).fetchall()
            finally:
                _put_conn(con)

        def _fts_count():
            con = _get_conn()
            try:
                sql = '''
                    SELECT COUNT(*) FROM files_fts JOIN files f ON f.rowid=files_fts.rowid
                    WHERE files_fts MATCH ? AND f.status='ok' ''' + where_extra
                return con.execute(sql, [fq] + params).fetchone()[0]
            finally:
                _put_conn(con)

        try:
            rows, total = _run_parallel([_fts_rows, _fts_count])
        except sqlite3.OperationalError:
            rows, total = [], 0

    # LIKE 兜底（1~2 字关键词或 FTS 零命中）：
    # 按 rowid 范围把全表扫描切成多段，多个线程并行扫描后合并、排序、分页；
    # 结果写入短词缓存，同一关键词重复搜索 / 翻页时直接命中缓存，不再全表扫描。
    if total == 0 and not rows:
        cache_key = ('fts', keyword, where_extra, tuple(params), sort)
        cached = _like_cache_get(cache_key)
        if cached is not None:
            all_rows, total = cached
            return total, all_rows[offset:offset + limit]
        like_kw = '%' + _like_escape(keyword) + '%'
        try:
            c0 = _get_conn()
            try:
                rng = c0.execute('SELECT MIN(rowid), MAX(rowid) FROM files').fetchone()
            finally:
                _put_conn(c0)
            lo, hi = (rng[0], rng[1]) if rng and rng[0] is not None else (0, -1)
            chunks = []
            if hi >= lo:
                span = hi - lo + 1
                n_parts = 4
                for i in range(n_parts):
                    a = lo + span * i // n_parts
                    b = lo + span * (i + 1) // n_parts - 1
                    if a <= b:
                        chunks.append((a, b))

            def _like_part(a, b):
                con = _get_conn()
                try:
                    sql = '''
                        SELECT f.path, f.name, f.ext, f.size, f.mtime,
                               substr(fts.body, MAX(1, INSTR(fts.body, ?)-30), 120) AS snip
                        FROM files f JOIN files_fts fts ON fts.rowid = f.rowid
                        WHERE f.rowid BETWEEN ? AND ? AND f.status='ok'
                          AND (f.name LIKE ?''' + _LIKE_ESCAPE + ''' OR fts.body LIKE ?''' + _LIKE_ESCAPE + ''')
                    ''' + where_extra
                    return con.execute(sql, [keyword, a, b, like_kw, like_kw] + params).fetchall()
                finally:
                    _put_conn(con)

            if chunks:
                parts = _run_parallel([(lambda a=a, b=b: _like_part(a, b)) for a, b in chunks])
                all_rows = []
                for part in parts:
                    all_rows.extend(part)
                total = len(all_rows)
                if sort == 'name':
                    all_rows.sort(key=lambda r: (r['name'] or '').lower())
                else:   # 相关度（兜底时等同按修改时间）与 mtime 排序一致
                    all_rows.sort(key=lambda r: -(r['mtime'] or 0))
                _like_cache_put(cache_key, [dict(r) for r in all_rows], total)
                rows = all_rows[offset:offset + limit]
        except sqlite3.OperationalError as e:
            print('LIKE fallback error:', e)
    return total, rows


def _split_words(kw):
    """把查询按空白/标点拆成词列表（去重、保持原顺序）。"""
    words = []
    seen = set()
    for w in re.findall(r'[\w\u4e00-\u9fff]+', kw or ''):
        if w and w not in seen:
            seen.add(w)
            words.append(w)
    return words


def _like_all_clause(words, out_params):
    """生成「每个词都出现在文件名或正文中」的 LIKE 过滤子句，参数追加到 out_params。
    列别名固定为 files f 与 files_fts fts（与调用方 SQL 的 JOIN 一致）。"""
    parts = []
    for w in words:
        like = '%' + _like_escape(w) + '%'
        parts.append('(f.name LIKE ?' + _LIKE_ESCAPE + ' OR fts.body LIKE ?' + _LIKE_ESCAPE + ')')
        out_params.extend([like, like])
    return (' AND ' + ' AND '.join(parts)) if parts else ''


def _like_scan_multi(words, params, where_extra, limit, offset, sort):
    """多词 AND 的全表 LIKE 兜底：按 rowid 分 4 段并行扫描后合并排序分页（结果带短词缓存）。"""
    cache_key = ('multi', tuple(words), where_extra, tuple(params), sort)
    cached = _like_cache_get(cache_key)
    if cached is not None:
        all_rows, total = cached
        return total, all_rows[offset:offset + limit]
    try:
        c0 = _get_conn()
        try:
            rng = c0.execute('SELECT MIN(rowid), MAX(rowid) FROM files').fetchone()
        finally:
            _put_conn(c0)
        lo, hi = (rng[0], rng[1]) if rng and rng[0] is not None else (0, -1)
        chunks = []
        if hi >= lo:
            span = hi - lo + 1
            n_parts = 4
            for i in range(n_parts):
                a = lo + span * i // n_parts
                b = lo + span * (i + 1) // n_parts - 1
                if a <= b:
                    chunks.append((a, b))
        if not chunks:
            return 0, []

        def _part(a, b):
            con = _get_conn()
            try:
                cp = []
                clause = _like_all_clause(words, cp)
                sql = '''
                    SELECT f.path, f.name, f.ext, f.size, f.mtime,
                           substr(fts.body, MAX(1, INSTR(fts.body, ?)-30), 120) AS snip
                    FROM files f JOIN files_fts fts ON fts.rowid = f.rowid
                    WHERE f.rowid BETWEEN ? AND ? AND f.status='ok'
                ''' + clause + where_extra
                return con.execute(sql, [words[0], a, b] + cp + params).fetchall()
            finally:
                _put_conn(con)

        parts = _run_parallel([(lambda a=a, b=b: _part(a, b)) for a, b in chunks])
        all_rows = []
        for part in parts:
            all_rows.extend(part)
        total = len(all_rows)
        if sort == 'name':
            all_rows.sort(key=lambda r: (r['name'] or '').lower())
        else:
            all_rows.sort(key=lambda r: -(r['mtime'] or 0))
        _like_cache_put(cache_key, [dict(r) for r in all_rows], total)
        return total, all_rows[offset:offset + limit]
    except sqlite3.OperationalError as e:
        print('LIKE multi error:', e)
        return 0, []


def _search_multi_fts(words, params, where_extra, limit, offset, sort):
    """多词 AND 主索引检索：>=3 字符的词走 FTS5 MATCH，1~2 字的短词用 LIKE 过滤；
    全部是短词（如「小狗 小猫」）时退化为分块并行 LIKE 扫描。"""
    fts_words = [w for w in words if len(w) >= 3]
    short_words = [w for w in words if len(w) < 3]
    if not fts_words:
        return _like_scan_multi(words, params, where_extra, limit, offset, sort)
    fq = ' AND '.join('"%s"' % w.replace('"', '') for w in fts_words)
    probe = fts_words[0]
    sp = []
    short_sql = _like_all_clause(short_words, sp)

    def _fts_rows():
        con = _get_conn()
        try:
            sql = '''
                SELECT f.path, f.name, f.ext, f.size, f.mtime,
                       substr(fts.body, MAX(1, INSTR(LOWER(fts.body), LOWER(?)) - 40), 160) AS snip
                FROM files_fts fts JOIN files f ON f.rowid = fts.rowid
                WHERE files_fts MATCH ? AND f.status='ok' ''' + where_extra + short_sql + '''
                ORDER BY ''' + _order_clause(sort, 'files_fts') + ''' LIMIT ? OFFSET ?
            '''
            return con.execute(sql, [probe, fq] + params + sp + [limit, offset]).fetchall()
        finally:
            _put_conn(con)

    def _fts_count():
        con = _get_conn()
        try:
            sql = '''
                SELECT COUNT(*) FROM files_fts fts JOIN files f ON f.rowid=fts.rowid
                WHERE files_fts MATCH ? AND f.status='ok' ''' + where_extra + short_sql
            return con.execute(sql, [fq] + params + sp).fetchone()[0]
        finally:
            _put_conn(con)

    try:
        rows, total = _run_parallel([_fts_rows, _fts_count])
    except sqlite3.OperationalError as e:
        print('FTS multi error:', e)
        rows, total = [], 0
    return total, rows


def _pinyin_snippet_multi(body, pys, max_chars=180):
    """多词拼音片段：定位所有拼音词在正文中对应的汉字区间，围绕第一处命中截取并高亮全部命中。"""
    if not body:
        return ''
    try:
        import pypinyin  # noqa: F401
    except ImportError:
        return body[:max_chars]
    src = body[:8000]
    raw = []
    for p in pys:
        raw.extend(_locate_pinyin_hits(src, p, max_scan=8000, limit=200))
    if not raw:
        return src[:max_chars]
    raw.sort()
    merged = []
    for s, e in raw:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    lo = max(0, merged[0][0] - 40)
    hi = min(len(src), lo + max_chars)
    if hi - lo < max_chars:
        lo = max(0, hi - max_chars)
    esc = lambda s: s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('\n', ' ').replace('\r', ' ')
    out = []
    cur = lo
    for s, e in merged:
        if e <= lo or s >= hi:
            continue
        s2, e2 = max(s, lo), min(e, hi)
        if s2 > cur:
            out.append(esc(src[cur:s2]))
        out.append('<mark>' + esc(src[s2:e2]) + '</mark>')
        cur = e2
    if cur < hi:
        out.append(esc(src[cur:hi]))
    return ('…' if lo > 0 else '') + ''.join(out) + ('…' if hi < len(src) else '')


def _search_pinyin_multi(words, params, where_extra, limit, offset, sort):
    """多词 AND 拼音检索（files_pinyin）：>=3 字符的拼音串走 MATCH，更短的用 LIKE 过滤。
    全部拼音串都 <3 字符时返回零结果（由调用方回退主索引）。"""
    pys = []
    for w in words:
        p = re.sub(r'[^a-z0-9]', '', w.lower())
        if p and p not in pys:
            pys.append(p)
    if not pys:
        return 0, []
    fts_pys = [p for p in pys if len(p) >= 3]
    if not fts_pys:
        return 0, []
    short_pys = [p for p in pys if len(p) < 3]
    fq = ' AND '.join('"%s"' % p.replace('"', '') for p in fts_pys)
    sp = []
    short_sql = ''
    for p in short_pys:
        short_sql += ' AND (py.name_py LIKE ? OR py.body_py LIKE ?)'
        like = '%' + p + '%'
        sp.extend([like, like])

    def _rows():
        con = _get_conn()
        try:
            sql = '''
                SELECT f.rowid AS rid, f.path, f.name, f.ext, f.size, f.mtime
                FROM files_pinyin py JOIN files f ON f.rowid = py.rowid
                WHERE files_pinyin MATCH ? AND f.status='ok' ''' + where_extra + short_sql + '''
                ORDER BY ''' + _order_clause(sort, 'files_pinyin') + ''' LIMIT ? OFFSET ?
            '''
            base = con.execute(sql, [fq] + params + sp + [limit, offset]).fetchall()
            if not base:
                return []
            ids = [r['rid'] for r in base]
            q = ('SELECT rowid, substr(body, 1, 8000) AS body FROM files_fts '
                 'WHERE rowid IN (%s)' % ','.join('?' for _ in ids))
            bodies = {r[0]: r[1] for r in con.execute(q, ids).fetchall()}
            return [dict(r) | {'body': bodies.get(r['rid']) or ''} for r in base]
        finally:
            _put_conn(con)

    def _count():
        con = _get_conn()
        try:
            sql = '''
                SELECT COUNT(*) FROM files_pinyin py JOIN files f ON f.rowid=py.rowid
                WHERE files_pinyin MATCH ? AND f.status='ok' ''' + where_extra + short_sql
            return con.execute(sql, [fq] + params + sp).fetchone()[0]
        finally:
            _put_conn(con)

    try:
        found, total = _run_parallel([_rows, _count])
    except sqlite3.OperationalError as e:
        print('pinyin multi error:', e)
        return 0, []
    rows = []
    for r in found:
        r['snip'] = _pinyin_snippet_multi(r.get('body') or '', pys)
        rows.append(r)
    return total, rows


def _search_multi(keyword, words, params, where_extra, limit, offset, sort):
    """多词查询（空白/标点分隔）：要求每个词都出现（AND）。
    纯字母且每个词都能切分为拼音音节时，与单词检索一致：先走拼音索引，零结果再回退主索引；
    其余情况（含中文/英文单词）先走主索引，纯字母组合零结果时再试拼音索引。"""
    letters_only = all(re.fullmatch(r'[a-zA-Z0-9]+', w) for w in words)
    all_pinyin = letters_only and all(
        len(re.sub(r'[^a-zA-Z]', '', w)) >= 3 and looks_like_pinyin(w) for w in words)
    pinyin_mode = False
    total, rows = 0, []
    if all_pinyin:
        total, rows = _search_pinyin_multi(words, params, where_extra, limit, offset, sort)
        if total > 0:
            pinyin_mode = True
        else:
            total, rows = _search_multi_fts(words, params, where_extra, limit, offset, sort)
    else:
        # 非全拼音组合（含中文、英文词、字母数字混排）：只走主索引字面检索。
        # 不再回退拼音索引：否则 AND / the / for 这类英文词会在连续拼音串里跨音节误命中，高亮随机汉字。
        total, rows = _search_multi_fts(words, params, where_extra, limit, offset, sort)
    return total, _finish(rows, keyword, pinyin_mode, words)


def search(keyword, ext_filter=None, folder_filter=None, limit=100, offset=0, sort='relevance'):
    """返回 (总命中数, 结果列表)。支持中文、英文与拼音检索；空格分隔多词时要求同时包含（AND）。"""
    if not keyword or not keyword.strip():
        return 0, []
    keyword = keyword.strip()

    extra = []
    params = []
    if ext_filter:
        exts = [e.strip().lower() for e in ext_filter.split(',') if e.strip()]
        if exts:
            extra.append("f.ext IN (%s)" % ','.join('?' for _ in exts))
            params.extend(exts)
    fclause, fparams = _folder_clause(folder_filter)
    if fclause:
        extra.append(fclause)
        params.extend(fparams)
    where_extra = (' AND ' + ' AND '.join(extra)) if extra else ''

    # 多词查询（如「小狗 小猫」「设计洪水 可行性」）：要求每个词都出现（AND）
    words = _split_words(keyword)
    if len(words) >= 2:
        return _search_multi(keyword, words, params, where_extra, limit, offset, sort)
    if len(words) == 1 and len(re.findall(r'[\w\u4e00-\u9fff]+', keyword)) >= 2:
        # 重复词（如「小狗 小狗」）按单词处理
        keyword = words[0]

    pinyin_mode = False
    total, rows = 0, []
    if is_pinyin_query(keyword):
        if looks_like_pinyin(keyword):
            # 可完整切分为拼音音节（如 sheji / hongshui）：先走拼音索引，零结果回退主索引
            total, rows = _search_pinyin(keyword, params, where_extra, limit, offset, sort)
            if total > 0:
                pinyin_mode = True
            else:
                total, rows = _search_fts(keyword, params, where_extra, limit, offset, sort)
        else:
            # 纯英文/字母数字（如 design / pdf2025 / AND）：无法完整切分为拼音音节，只走主索引字面检索
            # （不再回退拼音索引：否则 AND / the / for 这类英文词会在连续拼音串里跨音节误命中，高亮随机汉字）
            total, rows = _search_fts(keyword, params, where_extra, limit, offset, sort)
    else:
        total, rows = _search_fts(keyword, params, where_extra, limit, offset, sort)

    return total, _finish(rows, keyword, pinyin_mode)


_MAX_NAV_HITS = 2000


def get_preview_context(path, keyword='', max_chars=6000, hit=None):
    """返回关键词所在位置的上下文预览（供弹窗使用），并给出全部命中位置供前后跳转。

    返回 dict：
      text       截取出的上下文文本
      match      是否定位到关键词
      mode       kw=关键词直接命中 / pinyin=拼音定位到对应汉字 / none
      before/after  前后是否还有被截断的内容
      ranges     相对 text 的高亮区间列表 [[start, end], ...]
      cur        当前命中相对 text 的区间 [start, end] 或 None
      hit_index  当前是第几处命中（0 起）
      total_hits 全文命中总数
      hits       全部命中在正文中的绝对区间 [[start, end], ...]
      doc_len    正文总字符数
    hit：指定查看第几处命中（0 起）；None 或越界时取第一处 / 最后一处。
    """
    path = os.path.normpath(path)
    con = _get_conn()
    try:
        r = con.execute('''
            SELECT fts.body FROM files_fts fts JOIN files f ON f.rowid=fts.rowid
            WHERE f.path=?
        ''', (path,)).fetchone()
    finally:
        _put_conn(con)
    body = (r[0] if r and r[0] else '') or ''
    result = {'text': '', 'match': False, 'mode': 'none',
              'before': False, 'after': False, 'ranges': [], 'cur': None,
              'hit_index': 0, 'total_hits': 0, 'hits': [], 'doc_len': len(body)}
    if not body:
        return result
    if not max_chars or max_chars <= 0:
        max_chars = 6000
    kw = (keyword or '').strip()
    if not kw:
        result['text'] = body[:max_chars]
        result['after'] = len(body) > max_chars
        return result

    hits = []
    mode = 'kw'
    words = re.findall(r'[\w\u4e00-\u9fff]+', kw)
    if words:
        pat = re.compile('|'.join(re.escape(w) for w in sorted(set(words), key=len, reverse=True)), re.I)
        for m in pat.finditer(body):
            hits.append((m.start(), m.end()))
            if len(hits) >= _MAX_NAV_HITS:
                break
    if not hits and is_pinyin_query(kw):
        if len(words) > 1:
            # 多词拼音：逐词定位拼音对应的汉字区间，排序合并重叠后作为高亮位置
            raw = []
            for w in words:
                p = re.sub(r'[^a-z0-9]', '', w.lower())
                if p:
                    raw.extend(_locate_pinyin_hits(body, p, limit=_MAX_NAV_HITS))
            raw.sort()
            merged = []
            for s, e in raw:
                if merged and s <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], e))
                else:
                    merged.append((s, e))
            hits = merged[:_MAX_NAV_HITS]
        else:
            hits = _locate_pinyin_hits(body, kw, limit=_MAX_NAV_HITS)
        mode = 'pinyin' if hits else 'kw'
    if not hits:
        # 正文里找不到关键词（例如仅文件名命中），退回显示开头
        result['text'] = body[:max_chars]
        result['after'] = len(body) > max_chars
        return result

    try:
        idx = int(hit) if hit is not None else 0
    except (TypeError, ValueError):
        idx = 0
    idx = max(0, min(idx, len(hits) - 1))
    s, e = hits[idx]

    pre = max_chars // 3            # 关键词前保留约 1/3 上下文，后保留 2/3
    start = max(0, s - pre)
    end = min(len(body), start + max_chars)
    if end - start < max_chars:
        start = max(0, end - max_chars)
    text = body[start:end]

    ranges = []
    for hs, he in hits:
        if he <= start:
            continue
        if hs >= end:
            break
        rs, re_ = max(hs, start) - start, min(he, end) - start
        if re_ > rs:
            ranges.append([rs, re_])

    result.update(text=text, match=True, mode=mode,
                  before=start > 0, after=end < len(body),
                  ranges=ranges, cur=[s - start, e - start],
                  hit_index=idx, total_hits=len(hits),
                  hits=[[hs, he] for hs, he in hits])
    return result


def get_preview(path, max_chars=6000):
    """读取某文件的已索引正文预览（开头部分，兼容旧调用）。"""
    return get_preview_context(path, '', max_chars)['text']


def get_file_info(path):
    con = sqlite3.connect(DB_PATH)
    r = con.execute('SELECT * FROM files WHERE path=?', (path,)).fetchone()
    con.close()
    if not r:
        return None
    return {'path': r[0], 'name': r[1], 'ext': r[2], 'size': r[3],
            'mtime': r[4], 'chars': r[6], 'status': r[7], 'error': r[8]}
