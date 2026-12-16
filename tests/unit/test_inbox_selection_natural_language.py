from personal_ai.application import inbox_dialogue as talk


def test_choices_accepts_natural_language_prefix_selection():
    assert talk.choices('前两个') == ([0, 1], '')
    assert talk.choices('请选前三份') == ([0, 1, 2], '')
    assert talk.choices('前两个，先留着') == ([0, 1], '先留着')
    assert talk.choices('前十七个') is None
