import asyncio

from personal_ai.interfaces.wechat import WeChatConnector
from personal_ai.persistence.database import Store
from personal_ai.runtime import RuntimeService, RuntimeStore
from personal_ai.runtime.contracts import ModelTurn


class Echo:
    async def send(self, messages, tools):
        return ModelTurn(text='完成')


class Transport:
    async def send_text(self, *args, **kwargs):
        return 'provider'


def test_legacy_wechat_outbox_is_reconciled_idempotently(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
        service = RuntimeService(runtime, Echo)
        connector = WeChatConnector(service, Transport())
        task, session = runtime.create_submission('目标', '问题', system_messages=lambda _: ())
        artifact = runtime.complete_reply(task, session, '结果', turn_detail={'stop_reason': 'stop'})
        with runtime.store.session() as db:
            db.execute("INSERT INTO wechat_private_binding(singleton,generation,chat_id,account_id,active,selection,task_id,cursor) VALUES (1,'g','chat','account',1,'main',NULL,'')")
            db.execute("INSERT INTO wechat_private_inputs(id,generation,source_id,selection,task_id,session_id,input_id,text,context_token,status) VALUES (1,'g','s','main',?,?,?,?,?,'accepted')",
                       (task, session, 1, '问题', 'ctx'))
            db.execute("INSERT INTO wechat_private_outbox VALUES (1,'sent','p1')")
        assert connector.reconcile_unified_deliveries() == 1
        assert connector.reconcile_unified_deliveries() == 1
        rows = runtime.deliveries(task, artifact_id=artifact['id'])
        assert len(rows) == 2  # 本机交付和一次幂等的旧微信记录
        assert [row['channel'] for row in rows].count('wechat') == 1
        await service.shutdown()
    asyncio.run(run())
