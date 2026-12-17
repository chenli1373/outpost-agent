from personal_ai.interfaces.cli.chat import _delivered_files

def test_only_latest_published_copies():
    response={'kind':'runtime_response','archive_path':'回复.txt'}
    a={'kind':'runtime_file','archive_path':'旧文件'}
    b={'kind':'runtime_file','archive_path':'汇总'}
    c={'kind':'runtime_script_bundle','archive_path':'附件'}
    artifacts=[a,response,b,b,{'kind':'runtime_file'},c,response]
    assert _delivered_files(artifacts)==('汇总','附件')
    assert not _delivered_files(artifacts+[response])

def test_conversation_followup():
    from personal_ai.domain.work_dialogue import answer_from_history
    from personal_ai.application.inbox_dialogue import lookup
    text='刚才下午一共多少箱？只回复数字，不再写文件。'
    assert not lookup(text) and answer_from_history(text)
    assert not answer_from_history('刚才的内容再联网搜一下，只回复结果')
    assert lookup('帮我总结刚才发的文件，不用再写文件')
