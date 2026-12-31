"""只读核对 SQLite 源结构。仅输出元数据，不输出原文或建表语句。"""
from hashlib import sha256
import json

from .database import StateConflict
from .chat_schema import chat_version
from .memory_schema import memory_version, verify_memory_schema


# 迁移时保留原编号与秒级时间。JSON 保持文本编码，便于保留原始版本。
_FIELDS = {
    'memory_source_exclusions': {'memory_id': 'BIGINT', 'signature': 'TEXT', 'through': 'BIGINT', 'ticket_through': 'BIGINT'},
    'memory_deletion_audit': {'id': 'BIGINT', 'memory_id': 'BIGINT', 'key_digest': 'TEXT', 'scope_digest': 'TEXT'},
    'main_conversation_messages': {'id': 'BIGINT', 'session_id': 'BIGINT', 'source': 'TEXT'},
    'main_work_sources': {'owner': 'BIGINT', 'origin': 'BIGINT', 'through': 'BIGINT'},
    'main_dream_queue': {'owner': 'BIGINT', 'number': 'BIGINT', 'stamp': 'TEXT', 'status': 'TEXT',
                          'updated': 'DOUBLE PRECISION', 'progress': 'TEXT'},
    'runtime_tasks': {'id': 'BIGINT', 'previous_task_id': 'BIGINT', 'status': 'TEXT'},
    'runtime_sessions': {'id': 'BIGINT', 'task_id': 'BIGINT', 'attempt_id': 'BIGINT', 'status': 'TEXT'},
    'runtime_input_queue': {'id': 'BIGINT', 'task_id': 'BIGINT', 'session_id': 'BIGINT',
                            'source': 'TEXT', 'request_id': 'TEXT', 'status': 'TEXT'},
    'wechat_private_inputs': {'id': 'BIGINT', 'generation': 'TEXT', 'source_id': 'TEXT', 'task_id': 'BIGINT',
                              'session_id': 'BIGINT', 'input_id': 'BIGINT', 'status': 'TEXT'},
    'wechat_web_approvals': {'id': 'BIGINT', 'input_id': 'BIGINT', 'request_id': 'TEXT', 'delivery_status': 'TEXT'},
    'memories': {'id': 'BIGINT', 'recorded_at': 'BIGINT', 'expires_at': 'BIGINT',
                 'source_ticket': 'BIGINT', 'source_batch': 'BIGINT', 'replaced_id': 'BIGINT'},
    'main_conversation_memory_recall': {'message': 'BIGINT', 'available': 'INTEGER', 'selected': 'INTEGER',
                            'estimated_tokens': 'INTEGER', 'memory_ids': 'TEXT', 'diagnostics': 'TEXT'},
    'main_learning_exclusions': {'owner': 'BIGINT'},
    'main_dream_versions': {'owner': 'BIGINT', 'number': 'BIGINT', 'version': 'BIGINT',
                             'through': 'BIGINT', 'facts': 'TEXT', 'created': 'TEXT'},
}
_OPTIONAL = {'runtime_': ('runtime_tasks', 'runtime_sessions', 'runtime_input_queue'),
             'wechat_': ('wechat_private_inputs', 'wechat_web_approvals')}
_UNIQUE = {'runtime_input_queue': ['source', 'request_id'], 'wechat_private_inputs': ['generation', 'source_id'],
           'wechat_web_approvals': ['request_id']}
_NULLABLE = {'memories': {'recorded_at', 'expires_at', 'source_ticket', 'source_batch', 'replaced_id'},
             'main_conversation_memory_recall': {'diagnostics'}, 'main_conversation_messages': {'session_id'},
             'runtime_tasks': {'previous_task_id'}, 'runtime_sessions': {'attempt_id'},
             'wechat_private_inputs': {'task_id', 'session_id', 'input_id'}}
_KEYS = {'memory_source_exclusions': ['memory_id'], 'main_dream_queue': ['owner', 'number'], 'main_work_sources': ['owner', 'origin'],
         'main_conversation_memory_recall': ['message'], 'main_learning_exclusions': ['owner'],
         'main_dream_versions': ['owner', 'number', 'version']}
_REFERENCES = {
    'memory_deletion_audit': [], 'memory_source_exclusions': [],
    'main_conversation_messages': [('session_id', 'main_conversation_sessions', 'id', 'NO ACTION')],
    'main_work_sources': [('owner', 'main_conversation_sessions', 'id', 'CASCADE'),
                           ('origin', 'main_conversation_sessions', 'id', 'CASCADE')],
    'main_dream_queue': [('owner', 'main_work_items', 'owner', 'CASCADE'),
                          ('number', 'main_work_items', 'number', 'CASCADE')],
    'runtime_tasks': [('previous_task_id', 'runtime_tasks', 'id', 'NO ACTION')],
    'runtime_sessions': [('task_id', 'runtime_tasks', 'id', 'NO ACTION'),
                         ('attempt_id', 'runtime_attempts', 'id', 'NO ACTION')],
    'runtime_input_queue': [('task_id', 'runtime_tasks', 'id', 'CASCADE'),
                            ('session_id', 'runtime_sessions', 'id', 'CASCADE')],
    'wechat_private_inputs': [('input_id', 'runtime_messages', 'id', 'SET NULL')],
    'wechat_web_approvals': [('input_id', 'wechat_private_inputs', 'id', 'NO ACTION')],
    'memories': [('source_ticket', 'tickets', 'id', 'NO ACTION'),
                 ('source_batch', 'skill_observation_batches', 'id', 'NO ACTION'),
                 ('replaced_id', 'memories', 'id', 'NO ACTION')],
    'main_conversation_memory_recall': [('message', 'main_conversation_messages', 'id', 'CASCADE')],
    'main_learning_exclusions': [('owner', 'main_conversation_sessions', 'id', 'CASCADE')],
    'main_dream_versions': [('owner', 'main_work_items', 'owner', 'CASCADE'),
                             ('number', 'main_work_items', 'number', 'CASCADE')],
}
_JSON = {'main_dream_queue': {'progress': 'object'},
         'main_conversation_memory_recall': {'memory_ids': 'array', 'diagnostics': 'object'},
         'main_dream_versions': {'facts': 'array'}}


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
    issues = [] if pk == _KEYS.get(table, ['id']) else ['主键不匹配']
    links = [fk for fk in schema['foreign_keys'] if fk['owner'] == table]
    actual = [(fk['from'], fk['table'], fk['to'], fk['on_delete']) for fk in links]
    if (sorted(actual, key=str) != sorted(_REFERENCES[table], key=str)
            or any(fk['table'] not in schema['tables'] or fk['on_update'] != 'NO ACTION' for fk in links)):
        issues.append('外键或级联规则不匹配')
    elif table in ('main_dream_versions', 'main_dream_queue') and len({fk['id'] for fk in links}) != 1:
        issues.append('工作编号需要组合外键')
    if unique := _UNIQUE.get(table):
        if not any([part['name'] for part in index['parts'] if part['key']] == unique
                   for index in schema['indexes']
                   if index['table'] == table and index['unique'] and not index['partial']):
            issues.append('缺少完整去重约束 ' + ', '.join(unique))
    checks = []
    for field, target in fields.items():
        if field not in columns:
            issues.append(f'缺少字段 {field}')
            continue
        expected = {'BIGINT': 'INTEGER', 'DOUBLE PRECISION': 'REAL'}.get(target, target)
        if columns[field]['type'].upper() != expected:
            issues.append(f'{field} 声明类型不匹配')
        nullable = field in _NULLABLE.get(table, ())
        if nullable and columns[field]['notnull']:
            issues.append(f'{field} 应允许空值')
        if not nullable and not columns[field]['notnull'] and not columns[field]['pk']:
            issues.append(f'{field} 应禁止空值')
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
    skipped = [table for prefix, group in _OPTIONAL.items()
               if not any(name in group for name in schema['tables']) for table in group]
    checked = {table: fields for table, fields in _FIELDS.items() if table not in skipped}
    findings = {table: issues for table, fields in checked.items()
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
        findings['main_conversation_schema_versions'] = [str(error)]
    return dict(chat_version=daily, memory_version=version, status='needs_review' if findings else 'source_checks_passed',
                source_engine='sqlite', target_engine='postgresql', postgresql_instance_tested=False,
                schema_digest=sha256(payload).hexdigest(), table_count=len(schema['tables']),
                foreign_key_count=len(schema['foreign_keys']), index_count=len(schema['indexes']),
                trigger_count=sum(kind == 'trigger' for kind, *_ in schema['objects']),
                checked_fields=checked, skipped_tables=skipped, issues=findings,
                note='只检查列出的源库字段和约束，本次未连接 PostgreSQL 或执行迁移。')


def backup_dispatch_upgrade(path, *, upgrade_runtime=True):
    """服务独占锁内、任何写入前备份旧库；校验失败不得继续升级。"""
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    from tempfile import NamedTemporaryFile

    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as original:
        tables = {r[0] for r in original.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        memory_upgrade = 'memories' in tables and 'memory_source_exclusions' not in tables
        if not memory_upgrade and not tables.intersection({'main_work_tasks', 'runtime_tasks'}):
            return None
        # 派发回执、序号回填与 Runtime 输入版本在不同版本引入。不能仅凭有回执表
        # 就跳过后续升级；未启用 Runtime 的服务本次不迁移任务和队列。
        dispatch_tables = {'work_sync_clock', 'work_dispatch_operations', 'work_dispatch_sequences', 'work_dispatch_counters',
                           'work_receipt_queue', 'work_notice_outcomes', 'work_notice_state', 'work_presentations'}
        required_columns = {
            'runtime_tasks': {'input_revision', 'applied_revision', 'result_revision', 'execution_priority'},
            'runtime_input_queue': {'task_revision', 'runtime_message_id'},
        }
        runtime_upgrade = upgrade_runtime and any(
            table in tables and not columns.issubset(row[1] for row in original.execute(f'PRAGMA table_info({table})'))
            for table, columns in required_columns.items())
        chat_upgrade = 'main_conversation_generations' in tables and not {
            'main_session_id', 'opportunity_id', 'decision_reason', 'review_at', 'desktop_notice',
        }.issubset(row[1] for row in original.execute('PRAGMA table_info(main_conversation_generations)'))
        if 'proactive_chat_state' in tables:
            chat_upgrade |= not any(row[1] == 'companion_revision' for row in original.execute('PRAGMA table_info(proactive_chat_state)'))
        if 'main_conversation_messages' in tables:
            chat_upgrade |= not {'main_work_index', 'main_conversation_memory_recall'} <= tables
        if 'main_dream_queue' in tables:
            chat_upgrade |= not any(row[1] == 'progress' for row in original.execute('PRAGMA table_info(main_dream_queue)'))
        if dispatch_tables <= tables and not (runtime_upgrade or chat_upgrade or memory_upgrade):
            return None
        # SQLite backup 包括已提交的 WAL，不复制运行锁或外部配置。
        with NamedTemporaryFile(dir=path.parent, prefix='before-dispatch-', suffix='.sqlite3', delete=False) as f:
            backup = Path(f.name)
        with closing(sqlite3.connect(backup)) as copy:
            original.backup(copy)
        with closing(sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True)) as check:
            if check.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                raise StateConflict('任务升级前备份未通过完整性检查，未升级。')
            for table in tables.intersection(dispatch_tables | {'main_work_tasks', 'runtime_tasks', 'runtime_sessions',
                                              'runtime_messages', 'runtime_events', 'runtime_model_calls',
                                              'runtime_attempts', 'runtime_input_queue', 'runtime_artifacts',
                                              'runtime_delivery_attempts', 'main_conversation_messages',
                                              'main_conversation_generations', 'main_conversation_tool_events', 'proactive_opportunities',
                                              'main_dream_queue', 'main_dream_versions'}):
                count = f'SELECT count(*) FROM {table}'
                if original.execute(count).fetchone() != check.execute(count).fetchone():
                    raise StateConflict('备份期间工作记录已变化，未升级。')
        return backup
