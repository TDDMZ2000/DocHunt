# -*- coding: utf-8 -*-
"""DocHunt 拼音索引重建工具（命令行）

当拼音转换规则升级（例如 2026-12-22 多音字改为按词组转换）后，重新生成 files_pinyin 表。
- 多进程并行转换（默认 4 进程，可用 --workers 指定）；
- 只更新发生变化的行，纯英文/数字正文直接跳过；
- 按块提交，可随时中断，重跑即可补齐；
- 与界面索引 / fast_index.py 共用同一把索引写锁，避免同时写库。

用法：
    python rebuild_pinyin.py [--workers 4]
"""
import os
import re
import sys
import time
import sqlite3
import multiprocessing as mp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config
import indexer
from indexer import to_pinyin

CHUNK = 80
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')


def _has_cjk(s):
    return bool(s) and _CJK_RE.search(s) is not None


def _work(item):
    """工作进程：把文件名与正文（前 60000 字）转成拼音串。"""
    rowid, name, body = item
    try:
        name_py = to_pinyin(name or '', 500)
    except Exception:
        name_py = ''
    try:
        body_py = to_pinyin(body or '', 60000) if body else ''
    except Exception:
        body_py = ''
    return rowid, name_py, body_py


def main():
    workers = min(4, os.cpu_count() or 1)
    limit = 0
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == '--workers' and i + 1 < len(args):
            workers = max(1, int(args[i + 1]))
        if a == '--limit' and i + 1 < len(args):
            limit = max(0, int(args[i + 1]))

    indexer.init_db()
    lock = indexer.IndexLock()
    if not lock.acquire():
        print('另一个索引任务正在运行（界面索引或 fast_index.py），请等待其完成后再试。', flush=True)
        sys.exit(1)
    con = None
    pool = None
    try:
        con = sqlite3.connect(config.DB_PATH)
        con.execute('PRAGMA synchronous=FULL')
        total = con.execute("SELECT COUNT(*) FROM files WHERE status='ok'").fetchone()[0]
        print('[%s] 开始重建拼音索引：%d 个 ok 文件，%d 进程' % (
            time.strftime('%H:%M:%S'), total, workers), flush=True)

        pool = mp.Pool(workers)
        stats = {'updated': 0, 'inserted': 0, 'unchanged': 0, 'skipped_ascii': 0}
        done = 0
        last_rowid = 0
        t0 = time.time()
        while True:
            chunk = con.execute('''
                SELECT f.rowid, f.name, substr(fts.body, 1, 60000)
                FROM files f JOIN files_fts fts ON fts.rowid = f.rowid
                WHERE f.status='ok' AND f.rowid > ?
                ORDER BY f.rowid LIMIT ?
            ''', (last_rowid, CHUNK)).fetchall()
            if not chunk:
                break
            last_rowid = chunk[-1][0]
            ids = [r[0] for r in chunk]
            old = {}
            q = ('SELECT rowid, name_py, body_py FROM files_pinyin WHERE rowid IN (%s)'
                 % ','.join('?' for _ in ids))
            for rid, npy, bpy in con.execute(q, ids):
                old[rid] = (npy or '', bpy or '')

            todo = []
            for rid, name, body in chunk:
                if rid in old and not _has_cjk(name) and not _has_cjk(body):
                    stats['skipped_ascii'] += 1
                    done += 1
                    continue
                todo.append((rid, name or '', body or ''))

            results = pool.map(_work, todo, chunksize=1) if todo else []
            for rid, name_py, body_py in results:
                done += 1
                old_pair = old.get(rid)
                new_pair = (name_py, body_py)
                if old_pair == new_pair:
                    stats['unchanged'] += 1
                    continue
                con.execute('DELETE FROM files_pinyin WHERE rowid=?', (rid,))
                if name_py or body_py:
                    con.execute(
                        'INSERT INTO files_pinyin(rowid, path, name_py, body_py) '
                        'SELECT rowid, path, ?, ? FROM files WHERE rowid=?',
                        (name_py, body_py, rid))
                if old_pair is None:
                    stats['inserted'] += 1
                else:
                    stats['updated'] += 1
            con.commit()
            el = time.time() - t0
            rate = done / el if el > 0 else 0
            eta = (total - done) / rate / 60 if rate > 0 else 0
            print('[%s] %d/%d 更新%d 新增%d 未变%d 纯英文跳过%d 速度%.1f/s 剩余约%.1f分钟' % (
                time.strftime('%H:%M:%S'), done, total, stats['updated'], stats['inserted'],
                stats['unchanged'], stats['skipped_ascii'], rate, eta), flush=True)
            if limit and done >= limit:
                break

        print('[%s] FINISHED 更新 %d，新增 %d，未变 %d，纯英文跳过 %d，用时 %.1f 分钟' % (
            time.strftime('%H:%M:%S'), stats['updated'], stats['inserted'],
            stats['unchanged'], stats['skipped_ascii'], (time.time() - t0) / 60), flush=True)
    finally:
        if pool is not None:
            try:
                pool.close()
                pool.join()
            except Exception:
                pass
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
        lock.release()


if __name__ == '__main__':
    main()
