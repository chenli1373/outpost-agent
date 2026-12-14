"""本机审核计数。只统计保存的判断，不推断误判率或用户实际返工。"""
from .review import review_decision


def review_quality(store, *, recent=False):
    groups = {'recent': recent}
    # 旧版审查记录没有时间戳。用产物生成时间划定范围，复核跟随原稿。
    window = ("WHERE artifact_id IN (SELECT id FROM runtime_artifacts WHERE "
              "julianday(created_at) BETWEEN julianday('now','-7 days') AND julianday('now'))" if recent else '')
    with store.session() as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        sources = {
            'runtime_reply_reviews': ('reply', 'verdict', 'suggestions'),
            'runtime_file_reviews': ('file', "json_extract(result,'$.verdict')", "json_extract(result,'$.suggestions')"),
        }
        for table, (name, verdict, suggestions) in sources.items():
            if table not in tables:
                continue
            counts = dict(total=0, passed=0, advice=0, revise=0, missing=0, unknown=0)
            query = f'''SELECT {verdict} decision, coalesce(json_array_length({suggestions}),0)>0 advice,
                               count(*) samples FROM {table} {window} GROUP BY 1,2'''
            for row in db.execute(query):
                decision = review_decision(row['decision'], suggestions=row['advice'])
                key = {'PASS': 'passed', 'SUGGESTION': 'advice', 'REVISE': 'revise',
                       'INSUFFICIENT_EVIDENCE': 'missing'}.get(decision, 'unknown')
                counts['total'] += row['samples']
                counts[key] += row['samples']
            groups[name] = counts
        if 'runtime_file_review_comparisons' in tables:
            pairs = db.execute(f'''SELECT json_extract(r.result,'$.verdict'), json_extract(c.result,'$.verdict')
                FROM runtime_file_review_comparisons c JOIN runtime_file_reviews r USING(artifact_id) {window}''')
            comparison = dict(total=0, disagreements=0, unknown=0)
            for before, after in pairs:
                comparison['total'] += 1
                if not review_decision(before) or not review_decision(after):
                    comparison['unknown'] += 1
                elif before != after:
                    comparison['disagreements'] += 1
            groups['comparison'] = comparison
    return groups
