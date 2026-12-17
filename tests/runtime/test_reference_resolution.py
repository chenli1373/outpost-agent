import json

from personal_ai.runtime import Message, RuntimeStore
from personal_ai.persistence.database import Store


def _fixture(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    first = runtime.create_task('整理季度销售数据并生成总结报告', session_name='销售总结')
    first_session = runtime.create_session(first)
    runtime.append_message(first_session, Message('user', '请处理销售明细.xlsx'))
    with runtime.store.session() as db:
        message_id = db.execute('SELECT max(id) FROM runtime_messages WHERE session_id=?', (first_session,)).fetchone()[0]
        db.execute('INSERT INTO runtime_input_materials(input_id,names) VALUES (?,?)',
                   (message_id, json.dumps(['销售明细.xlsx'], ensure_ascii=False)))
    artifact1 = runtime.record_artifact(first, first_session, kind='runtime_file', format='pdf',
                                        content_ref='file:///tmp/sales-v1.pdf', version=1)
    artifact2 = runtime.record_artifact(first, first_session, kind='runtime_file', format='pdf',
                                        content_ref='file:///tmp/sales-v2.pdf', version=2)
    runtime.record_delivery(first, artifact2['id'], channel='wechat', target='本人',
                            idempotency_key='sales-v2-wechat', status='sent')
    second = runtime.create_task('整理课程阅读清单')
    runtime.create_session(second)
    return runtime, first, second, artifact1, artifact2


def test_reference_resolution_returns_shared_task_and_latest_artifact(tmp_path):
    runtime, first, second, _, artifact2 = _fixture(tmp_path)

    result = runtime.resolve_references('帮我看看销售总结最新结果在哪里')

    assert result['status'] == 'resolved'
    assert result['resolved']['type'] == 'artifact'
    assert result['resolved']['task_id'] == first
    assert result['resolved']['id'] == artifact2['id']
    assert result['resolved']['version'] == 2
    assert result['resolved']['location'] == 'file:///tmp/sales-v2.pdf'
    assert result['resolved']['evidence']


def test_reference_resolution_does_not_guess_between_recent_tasks(tmp_path):
    runtime, first, second, _, _ = _fixture(tmp_path)

    result = runtime.resolve_references('刚才那个结果怎么样了')

    assert result['status'] == 'ambiguous'
    assert result['resolved'] is None
    assert {item['task_id'] for item in result['candidates'] if item['type'] == 'task'} == {first, second}
    assert result['needs']


def test_reference_resolution_honors_explicit_task_number_and_material(tmp_path):
    runtime, first, _, _, _ = _fixture(tmp_path)

    result = runtime.resolve_references(f'任务 #{first} 里的销售明细.xlsx')

    assert result['status'] == 'resolved'
    assert result['resolved']['task_id'] == first
    assert result['resolved']['type'] == 'material'
    assert result['resolved']['title'] == '销售明细.xlsx'


def test_reference_resolution_explains_delivery_status(tmp_path):
    runtime, _, _, _, artifact2 = _fixture(tmp_path)

    result = runtime.resolve_references('销售总结最新结果有没有发到微信')

    assert result['resolved']['id'] == artifact2['id']
    assert result['resolved']['deliveries'][0]['channel_text'] == '微信'
    assert result['resolved']['deliveries'][0]['status_text'] == '已发送'


def test_reference_resolution_uses_current_task_for_natural_followup(tmp_path):
    runtime, first, _, _, artifact2 = _fixture(tmp_path)

    result = runtime.resolve_references('刚才那个结果在哪里', current_task_id=first)

    assert result['status'] == 'resolved'
    assert result['resolved']['type'] == 'artifact'
    assert result['resolved']['id'] == artifact2['id']
