import pytest

from personal_ai.application.intent import parse
from personal_ai.interfaces.wechat_inbox import document_job


@pytest.mark.parametrize('text', [
    '不要做表，告诉我总数',
    '不要上传，只在本机算一下',
    '别动原件，帮我总结一下',
])
def test_shared_intent_keeps_goal_and_constraints(text):
    result = parse(text)
    assert result.action == 'work'
    assert result.prohibitions or result.output_exclusions


def test_shared_intent_does_not_turn_a_pure_negative_into_work():
    result = parse('先别总结')
    assert result.action == 'show'
    assert not result.prohibitions


def test_shared_intent_distinguishes_source_and_output_constraint():
    result = parse('从微信收到的报告不要上传，先告诉我主要结论')
    assert result.source == '微信'
    assert result.local_only
    assert result.action == 'work'


def test_document_entry_keeps_goal_when_upload_is_forbidden():
    assert document_job('不要上传，只在本机统计总数')
    assert not document_job('先别处理')


def test_shared_intent_exposes_structured_context_for_other_entries():
    result = parse('明天把微信发来的报告只在本机统计总数，告诉我结果，原件别动')
    assert result.action == 'work'
    assert result.goal
    assert result.output == 'message'
    assert result.source == '微信'
    assert result.delivery == 'local'
    assert result.time_expression == '明天'
    assert result.confidence == 'high'
    assert 'modify_original' in result.prohibitions


def test_explicit_constraints_do_not_authorize_side_effects():
    result = parse('不要上传，只在本机算一下')
    assert result.action == 'work'
    assert result.local_only
    assert 'upload' in result.prohibitions


def test_shared_intent_classifies_delivery_and_artifact_queries():
    assert parse('结果有没有发出去').delivery_query
    assert parse('报告保存在哪里').artifact_query
    assert not parse('帮我生成报告').delivery_query


def test_shared_intent_classifies_background_status_and_recovery():
    assert parse('后台正常吗').background_query
    assert parse('上午的提醒为什么没来').background_recovery
    assert parse('恢复后台服务').background_restart
    assert not parse('不要恢复后台服务').background_restart
