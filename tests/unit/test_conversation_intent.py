from personal_ai.application.conversation_intent import best_safe_control, candidates


def test_wechat_status_variants_are_candidates_not_fixed_phrases():
    for text in ('检查微信连接状态', '你帮我看下微信现在是不是还连着', '微信能正常收消息吗'):
        assert best_safe_control(text, domain='wechat', action='connection_status')


def test_negation_and_how_to_never_become_safe_control():
    assert not best_safe_control('不要解绑微信，我只是想知道怎么解绑', domain='wechat', action='connection_status')
    found = candidates('不要解绑微信，我只是想知道怎么解绑')
    assert not any(item.action == 'unbind' for item in found)


def test_unbind_is_marked_for_confirmation_not_execution():
    found = candidates('微信不用了，帮我断开')
    assert found and found[0].action == 'unbind'
    assert found[0].requires_confirmation


def test_work_routing_hint_requires_explicit_execution_and_preserves_discussion_limits():
    from personal_ai.application.conversation_intent import should_enable_work_routing

    assert should_enable_work_routing('开始按这个方案做')
    assert should_enable_work_routing('请创建一项工作，整理这批资料')
    assert not should_enable_work_routing('你好，最近有点累')
    assert not should_enable_work_routing('先讨论网站方案，不要创建工作，也不要修改文件')
    assert not should_enable_work_routing('怎么开始按这个方案做？')
