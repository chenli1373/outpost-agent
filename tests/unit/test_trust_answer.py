from personal_ai.interfaces.cli.chat import _trust_answer

def test_only_explicit_trust():
    for answer in ['确认','好的','','3','取消','一直都不要信任','不始终信任','2次','信任']:
        assert _trust_answer(answer) is None
    for answer in ['只允许这次','只这次','仅此一次','2']:
        assert _trust_answer(answer)==1
    assert _trust_answer('始终信任')==0
