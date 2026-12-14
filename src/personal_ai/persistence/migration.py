"""只读核对 SQLite 源结构。仅输出元数据，不输出原文或建表语句。"""
from hashlib import sha256
import json

from .database import StateConflict
from .chat_schema import chat_version
from .memory_schema import memory_version, verify_memory_schema


# 迁移时保留原编号与秒级时间。JSON 保持文本编码，便于保留原始版本。
_FIELDS = {
    'memories': {'id': 'BIGINT', 'recorded_at': 'BIGINT', 'expires_at': 'BIGINT',
                 'source_ticket': 'BIGINT', 'source_batch': 'BIGINT', 'replaced_id': 'BIGINT'},
    'daily_memory_recall': {'message': 'BIGINT', 'available': 'INTEGER', 'selected': 'INTEGER',
                            'estimated_tokens': 'INTEGER', 'memory_ids': 'TEXT', 'diagnostics': 'TEXT'},
    'daily_learning_exclusions': {'owner': 'BIGINT'},
    'daily_dream_versions': {'owner': 'BIGINT', 'number': 'BIGINT', 'version': 'BIGINT',
                             'through': 'BIGINT', 'facts': 'TEXT', 'created': 'TEXT'},
}
_KEYS = {'memories': ['id'], 'daily_memory_recall': ['message'], 'daily_learning_exclusions': ['owner'],
         'daily_dream_versions': ['owner', 'number', 'version']}
_REFERENCES = {
    'memories': [('source_ticket', 'tickets', 'id', 'NO ACTION'),
                 ('source_batch', 'skill_observation_batches', 'id', 'NO ACTION'),
                 ('replaced_id', 'memories', 'id', 'NO ACTION')],
    'daily_memory_recall': [('message', 'daily_chat_messages', 'id', 'CASCADE')],
    'daily_learning_exclusions': [('owner', 'daily_chat_sessions', 'id', 'CASCADE')],
    'daily_dream_versions': [('owner', 'daily_work_items', 'owner', 'CASCADE'),
                             ('number', 'daily_work_items', 'number', 'CASCADE')],
}
_JSON = {'daily_memory_recall': {'memory_ids': 'array', 'diagnostics': 'object'},
         'daily_dream_versions': {'facts': 'array'}}


def schema_snapshot(db):
    objects = [tuple(row) for row in db.execute("""SELECT type,name,tbl_name,sql FROM sqlite_schema
               WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name""")]
    tables, indexes, foreign_keys = {}, [], []
    for kind, name, _, sql in objects:
        if kind != 'table':
            continue
        columns = [dict(row) for row in db.execute('SELECT * FROM pragma_table_xinfo(?) ORDER BY cid', (name,))]
        tables[name] = columns
        foreign_keys.extend(dict(row) for row in db.execute(
            'SELECT ? AS owner,* FROM pragma_foreign_key_list(?) ORDER BY id,seq', (name, name)))
        for row in db.execute('SELECT name,"unique",origin,partial FROM pragma_index_list(?) ORDER BY name', (name,)):
            parts = [dict(part) for part in db.execute('SELECT * FROM pragma_index_xinfo(?) ORDER BY seqno', (row['name'],))]
            indexes.append(dict(row, table=name, parts=parts))
    return dict(objects=objects, tables=tables, indexes=indexes, foreign_keys=foreign_keys)


def _check_table(db, schema, table, fields):
    if table not in schema['tables']:
        return ['缺少表']
    columns = {c['name']: c for c in schema['tables'][table]}
    pk = [c['name'] for c in sorted(columns.values(), key=lambda c: c['pk']) if c['pk']]
    issues = [] if pk == _KEYS[table] else ['主键不匹配']
    links = [fk for fk in schema['foreign_keys'] if fk['owner'] == table]
    actual = [(fk['from'], fk['table'], fk['to'], fk['on_delete']) for fk in links]
    if sorted(actual) != sorted(_REFERENCES[table]):
        issues.append('外键或级联规则不匹配')
    elif table == 'daily_dream_versions' and len({fk['id'] for fk in links}) != 1:
        issues.append('工作编号需要组合外键')
    checks = []
    for field, target in fields.items():
        if field not in columns:
            issues.append(f'缺少字段 {field}')
            continue
        expected = 'INTEGER' if target == 'BIGINT' else target
        if columns[field]['type'].upper() != expected:
            issues.append(f'{field} 声明类型不匹配')
        nullable = field in {'recorded_at', 'expires_at', 'source_ticket', 'source_batch', 'replaced_id', 'diagnostics'}
        if nullable and columns[field]['notnull']:
            issues.append(f'{field} 应允许空值')
        # 标识符全部来自静态映射，按表一次扫描，只返回异常计数。
        problem = f"typeof({field}) != '{expected.lower()}'"
        if target == 'INTEGER':
            problem += f' OR {field} NOT BETWEEN 0 AND 2147483647'
        if shape := _JSON.get(table, {}).get(field):
            problem += f" OR CASE WHEN json_valid({field}) THEN json_type({field}) != '{shape}' ELSE 1 END"
        if nullable:
            problem = f'{field} IS NOT NULL AND ({problem})'
        checks.append(f'count(*) FILTER (WHERE {problem}) AS {field}')
    if checks:
        counts = db.execute(f"SELECT {','.join(checks)} FROM {table}").fetchone()
        issues.extend(f'{field} 有 {counts[field]} 条异常数据' for field in counts.keys() if counts[field])
    return issues


def migration_contract(db):
    schema = schema_snapshot(db)
    payload = json.dumps(schema, sort_keys=True, separators=(',', ':')).encode()
    findings = {table: issues for table, fields in _FIELDS.items()
                if (issues := _check_table(db, schema, table, fields))}
    version = None
    try:
        version = memory_version(db)
        if version:
            verify_memory_schema(db, version)
    except StateConflict as error:
        findings['memory_schema_versions'] = [str(error)]
    daily = None
    try:
        daily = chat_version(db)
    except StateConflict as error:
        findings['daily_schema_versions'] = [str(error)]
    return dict(chat_version=daily, memory_version=version, status='needs_review' if findings else 'source_checks_passed',
                source_engine='sqlite', target_engine='postgresql', postgresql_instance_tested=False,
                schema_digest=sha256(payload).hexdigest(), table_count=len(schema['tables']),
                foreign_key_count=len(schema['foreign_keys']), index_count=len(schema['indexes']),
                trigger_count=sum(kind == 'trigger' for kind, *_ in schema['objects']),
                checked_fields=_FIELDS, issues=findings,
                note='只检查列出的源库字段和约束，尚未验证 PostgreSQL 导入与回退。')
