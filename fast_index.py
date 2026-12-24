# -*- coding: utf-8 -*-
"""DocHunt 并行索引器（多进程，命令行）
解析 + 拼音转换在工作进程中并行执行，主进程只负责写 SQLite。
与桌面软件使用同一个索引库，可用于首次全盘建索引或大规模重建；已提交的批次
不会因中断丢失，重复运行自动续传（跳过未变化的文件）。

用法：
    python fast_index.py [--workers 4] [--force]
"""
import os
import sys
import time
import sqlite3
import multiprocessing as mp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config
import indexer
from config import ALL_INDEXABLE, MAX_FILE_SIZE

COMMIT_EVERY = 20
COMMIT_SECONDS = 3.0


def _work(item):
    """工作进程：解析文件 + 生成拼音串。"""
    p, ext, size, mtime = item
    try:
        body = indexer.parse_file(p, ext)
    except Exception as e:
        body = '__ERROR__' + str(e)
    if body.startswith('__ERROR__'):
        status, err, body = 'error', body[9:200], ''
    else:
        status, err = 'ok', None
    name = os.path.basename(p)
    name_py, body_py = '', ''
    try:
        name_py = indexer.to_pinyin(name, 500)
        if body:
            body_py = indexer.to_pinyin(body, 60000)
    except Exception:
        pass
    return (p, name, ext, size, mtime, len(body), status, err, body, name_py, body_py)


def main():
    workers = 4
    force = False
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == '--workers' and i + 1 < len(args):
            workers = max(1, int(args[i + 1]))
        if a == '--force':
            force = True

    indexer.init_db()
    lock = indexer.IndexLock()
    if not lock.acquire():
        print('另一个索引任务正在运行（如界面索引或拼音重建），请等待其完成后再试。', flush=True)
        sys.exit(1)
    try:
        _main_with_lock(workers, force)
    finally:
        lock.release()


def _main_with_lock(workers, force):
    con = sqlite3.connect(config.DB_PATH)
    try:
        _index_all(con, workers, force)
    finally:
        try:
            con.close()
        except Exception:
            pass


def _index_all(con, workers, force):
    con.execute('PRAGMA synchronous=FULL')
    roots = indexer._collect_folders(con)
    existing = {}
    for rowid, p, sz, mt in con.execute('SELECT rowid, path, size, mtime FROM files'):
        existing[p] = (rowid, sz, mt)

    print('[%s] 索引目录: %s' % (time.strftime('%H:%M:%S'), roots), flush=True)
    candidates = []
    seen = set()
    skip_dirs = indexer._SKIP_LOWER
    t_scan = time.time()
    for folder in roots:
        if not os.path.isdir(folder):
            continue
        for root, dirs, files in os.walk(folder, topdown=True, onerror=lambda e: None):
            keep = []
            for d in dirs:
                if d.lower() in skip_dirs or d.startswith('.'):
                    continue
                if indexer._is_link_dir(os.path.join(root, d)):
                    continue
                keep.append(d)
            dirs[:] = keep
            for fn in files:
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
        print('[%s] 扫描 %s 完成：累计 %d 个候选文件' % (time.strftime('%H:%M:%S'), folder, len(candidates)), flush=True)
    print('[%s] 扫描耗时 %.1fs' % (time.strftime('%H:%M:%S'), time.time() - t_scan), flush=True)

    todo = [(p, ext, size, mtime) for (p, ext, size, mtime) in candidates
            if force or p not in existing or existing[p][1] != size
            or abs((existing[p][2] or 0) - mtime) > 1]
    print('[%s] 候选 %d 个，需要处理 %d 个，跳过 %d 个，进程数 %d'
          % (time.strftime('%H:%M:%S'), len(candidates), len(todo),
             len(candidates) - len(todo), workers), flush=True)

    stats = {'added': 0, 'updated': 0, 'skipped': len(candidates) - len(todo),
             'errors': 0, 'deleted': 0}
    pending = 0
    last_commit = time.time()
    t0 = time.time()
    done = 0
    n_todo = len(todo)

    if todo:
        pool = mp.Pool(workers)
        try:
            for res in pool.imap_unordered(_work, todo, chunksize=4):
                (p, name, ext, size, mtime, chars, status, err,
                 body, name_py, body_py) = res
                old = existing.get(p)
                now = time.time()
                if old is None:
                    cur = con.execute('''
                        INSERT INTO files
                        (path,name,ext,size,mtime,indexed_at,chars,status,error)
                        VALUES (?,?,?,?,?,?,?,?,?)
                    ''', (p, name, ext, size, mtime, now, chars, status, err))
                    rowid = cur.lastrowid
                    stats['added'] += 1
                else:
                    rowid = old[0]
                    con.execute('''
                        UPDATE files SET name=?,ext=?,size=?,mtime=?,indexed_at=?,
                        chars=?,status=?,error=? WHERE rowid=?
                    ''', (name, ext, size, mtime, now, chars, status, err, rowid))
                    con.execute('DELETE FROM files_fts WHERE rowid=?', (rowid,))
                    con.execute('DELETE FROM files_pinyin WHERE rowid=?', (rowid,))
                    stats['updated'] += 1
                if status == 'error':
                    stats['errors'] += 1
                con.execute(
                    'INSERT INTO files_fts(rowid, path, name, body) VALUES (?,?,?,?)',
                    (rowid, p, name, body))
                if name_py or body_py:
                    con.execute(
                        'INSERT INTO files_pinyin(rowid, path, name_py, body_py) VALUES (?,?,?,?)',
                        (rowid, p, name_py, body_py))

                pending += 1
                if pending >= COMMIT_EVERY or time.time() - last_commit > COMMIT_SECONDS:
                    con.commit()
                    pending = 0
                    last_commit = time.time()

                done += 1
                if done % 10 == 0 or done == n_todo:
                    el = time.time() - t0
                    rate = done / el if el > 0 else 0
                    eta = (n_todo - done) / rate / 60 if rate > 0 else 0
                    print('[%s] %d/%d 新增%d 更新%d 失败%d 跳过%d 速度%.1f/s 剩余约%.1f分钟 | %s'
                          % (time.strftime('%H:%M:%S'), done, n_todo,
                             stats['added'], stats['updated'], stats['errors'],
                             stats['skipped'], rate, eta, name), flush=True)
        finally:
            pool.close()
            pool.join()

    # 删除磁盘上已不存在的文件
    for p, (rowid, _, _) in existing.items():
        if p not in seen:
            for tbl in ('files', 'files_fts', 'files_pinyin'):
                con.execute('DELETE FROM %s WHERE rowid=?' % tbl, (rowid,))
            stats['deleted'] += 1
    con.commit()
    print('[%s] FINISHED 新增%d 更新%d 跳过%d 失败%d 移除%d 用时%.1f分钟'
          % (time.strftime('%H:%M:%S'), stats['added'], stats['updated'],
             stats['skipped'], stats['errors'], stats['deleted'],
             (time.time() - t0) / 60), flush=True)


if __name__ == '__main__':
    main()
