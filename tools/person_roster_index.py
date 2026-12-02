"""已有名册的可重建姓名/编号索引；不采集、不推断同名者为同一人。"""
from __future__ import annotations

from contextlib import closing
import csv
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

SCHEMA = 'ustc-person-roster-index-v1'
MANIFEST = '查人索引.json'
FIELDS = ('organization', 'grade', 'account_type', 'status', 'deletion_flag')
CSV_FIELDS = ('学院/单位', '年级', '类型', '状态', '删除标记')


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def build(source, output_root):
    source, root = Path(source).resolve(), Path(output_root).resolve()
    if source.suffix.lower() != '.csv' or not source.is_relative_to(root):
        raise ValueError('索引来源须为登记目录内已有CSV原件')
    sha = digest(source)
    root.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.person-index-', suffix='.sqlite', dir=root)
    os.close(fd)
    temp = Path(name)
    count = 0
    try:
        with closing(sqlite3.connect(temp)) as db:
            with db:
                db.execute('CREATE TABLE people (student_id TEXT NOT NULL, name TEXT NOT NULL, name_key TEXT NOT NULL, id_key TEXT NOT NULL, csv_row INTEGER PRIMARY KEY, name_cell TEXT NOT NULL, id_cell TEXT NOT NULL, organization TEXT, grade TEXT, account_type TEXT, status TEXT, deletion_flag TEXT)')
                with source.open(encoding='utf-8-sig', newline='') as stream:
                    reader = csv.DictReader(stream)
                    headers = reader.fieldnames or []
                    if len(headers) != len(set(headers)) or not {'姓名', '学号'}.issubset(headers):
                        raise ValueError('名册须有唯一姓名和学号表头')
                    from search_spreadsheets import column_name
                    name_col = column_name(headers.index('姓名') + 1)
                    id_col = column_name(headers.index('学号') + 1)
                    for number, row in enumerate(reader, 2):
                        if None in row or any(v is None for v in row.values()):
                            raise ValueError('CSV列数与表头不符')
                        db.execute('INSERT INTO people VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                                   (row['学号'], row['姓名'], row['姓名'].strip(), row['学号'].strip(), number,
                                    name_col + str(number), id_col + str(number), *(row.get(k, '') for k in CSV_FIELDS)))
                        count += 1
                db.execute('CREATE INDEX by_name ON people(name_key)')
                db.execute('CREATE INDEX by_id ON people(id_key)')
                unique_ids = db.execute('SELECT count(DISTINCT student_id) FROM people').fetchone()[0]
                if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('名册索引完整性检查未通过')
        if digest(source) != sha:
            raise ValueError('索引过程中来源改变，不发布')
        # 用内容指纹命名已关闭的快照，旧索引不被覆盖或当活库同步。
        index = root / ('姓名学号索引_' + sha[:16] + '.sqlite')
        if index.exists():
            if digest(index) != digest(temp):
                raise ValueError('同版本已有不同索引，不覆盖')
            temp.unlink()
        else:
            os.replace(temp, index)
        manifest = {'schema': SCHEMA, 'source': str(source.relative_to(root)), 'source_sha256': sha,
                    'index': index.name, 'index_sha256': digest(index), 'rows': count,
                    'unique_identifiers': unique_ids, 'source_fields': ['学号', '姓名', *CSV_FIELDS],
                    'source_only': True, 'identity_auto_merge': False, 'live_database': False}
        pending = root / ('.' + MANIFEST + '.tmp')
        pending.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(pending, root / MANIFEST)
        return manifest
    finally:
        temp.unlink(missing_ok=True)


def lookup(source, source_sha, query, *, person_lookup, exact, limit):
    """仅查询明确传入原件的索引；坏或过期索引显式失败，不返回假零。"""
    source = Path(source).resolve()
    manifest_path = None
    manifest = None
    for parent in list(source.parents)[:4]:
        candidate = parent / MANIFEST
        if candidate.is_file():
            value = json.loads(candidate.read_text(encoding='utf-8'))
            if value.get('schema') != SCHEMA:
                raise ValueError('名册索引格式未知')
            relative = Path(value['source'])
            if relative.is_absolute() or '..' in relative.parts:
                raise ValueError('名册来源越出登记目录')
            if (parent / relative).resolve() == source:
                manifest_path, manifest = candidate, value
                break
    if manifest is None or not (person_lookup or exact):
        return None
    if manifest['source_sha256'] != source_sha:
        raise ValueError('名册原件已改变，须显式重建索引')
    relative = Path(manifest['index'])
    if relative.name != str(relative) or relative.suffix != '.sqlite':
        raise ValueError('索引文件必须在登记目录内')
    index = manifest_path.parent / relative
    if index.is_symlink() or not index.is_file() or index.stat().st_size > 100 * 1024 * 1024 or digest(index) != manifest['index_sha256']:
        raise ValueError('名册索引SHA或文件身份不符')
    column = 'name_key' if person_lookup else 'id_key'
    with closing(sqlite3.connect(index.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.row_factory = sqlite3.Row
        total = db.execute(f'SELECT count(*) FROM people WHERE {column}=?', (query.strip(),)).fetchone()[0]
        # 普通exact也可以查到姓名；其他列仍交原表搜索，不改变原检索含义。
        if not person_lookup and total == 0:
            return None
        rows = db.execute(f'SELECT * FROM people WHERE {column}=? ORDER BY csv_row LIMIT ?', (query.strip(), limit)).fetchall()
    hits = []
    for row in rows:
        hit = {'path': str(source), 'sha256': source_sha, 'sheet': source.stem,
               'cell': row['name_cell' if person_lookup else 'id_cell'],
               'value': row['name' if person_lookup else 'student_id'], 'cached_formula_value': False,
               'source_metadata': {k: row[k] for k in FIELDS}}
        if person_lookup:
            hit.update(student_id=row['student_id'], student_id_cell=row['id_cell'])
        hits.append(hit)
    return {'total': total, 'matches': hits, 'index_manifest': str(manifest_path),
            'index_sha256': manifest['index_sha256'], 'identity_auto_merge': False}
