from personal_ai.agents.executor import runtime_skill_reference_prompt


def test_index_uses_raw_line_numbers_and_excludes_frontmatter_and_code():
    raw = '---\nname: test\n# 元数据注释\n---\n# 全局规则\n正文\n```md\n# 示例标题\n```\n## 执行\n步骤\n'
    prompt = runtime_skill_reference_prompt('v1', {'name': 'test'}, raw_document=raw)
    assert '第 5 行：全局规则' in prompt
    assert '第 10 行：执行' in prompt
    assert '元数据注释' not in prompt and '示例标题' not in prompt
    assert '共 11 行' in prompt
    assert '全局约束' in prompt and '验收要求' in prompt


def test_index_is_bounded_and_marks_incomplete_navigation():
    raw = '\n'.join(f'## 第{i}节 ' + '文' * 200 for i in range(2000))
    prompt = runtime_skill_reference_prompt('v1', {}, raw_document=raw)
    assert len(prompt) < 3200
    assert '索引仅列前部章节' in prompt
    assert '第1999节' not in prompt


def test_legacy_prompt_is_kept_and_headingless_documents_have_reading_guidance():
    assert '每段建议不超过 40 行' in runtime_skill_reference_prompt('v1', {})
    prompt = runtime_skill_reference_prompt('v1', {}, raw_document='正文\n' * 1000)
    assert '未识别到章节标题' in prompt
    assert '共 1000 行' in prompt


def test_longer_fences_and_tilde_fences_do_not_create_false_headings():
    raw = '````md\n```\n# 代码\n````\n~~~\n# 还是代码\n~~~\n# 真标题'
    prompt = runtime_skill_reference_prompt('v1', {}, raw_document=raw)
    assert '代码' not in prompt
    assert '第 8 行：真标题' in prompt


def test_runtime_skill_arguments_expand_full_indexed_and_named_values_without_recursion():
    from personal_ai.agents.executor import runtime_skill_arguments

    values = runtime_skill_arguments(
        '处理 $0（$ARGUMENTS[0]）到 $target。全部参数：$ARGUMENTS。字面值不会递归：$1。',
        {'arguments': ['source', 'target']},
        '"项目 A" "$0"',
    )
    assert values == {
        '$0': '项目 A', '$ARGUMENTS[0]': '项目 A', '$target': '$0', '$ARGUMENTS': '"项目 A" "$0"', '$1': '$0',
    }


def test_runtime_skill_arguments_keep_unknown_variables_literal():
    from personal_ai.agents.executor import runtime_skill_arguments

    values = runtime_skill_arguments('使用 $HOME 和 $UNKNOWN。', {}, '任务')
    assert values == {}


def test_runtime_skill_arguments_include_only_supplied_values():
    from personal_ai.agents.executor import runtime_skill_arguments

    values = runtime_skill_arguments(
        '源 $0，位置 $1 和 $ARGUMENTS[1]，目标 $target。',
        {'arguments': 'source target'}, '甲',
    )

    assert values == {'$0': '甲'}



def test_runtime_skill_rendering_expands_context_variables_after_inserting_arguments():
    from personal_ai.agents.executor import render_runtime_skill

    assert render_runtime_skill(
        r'${CLAUDE_SKILL_DIR} | \$0 | \\$0 | $0 | $1 | $HOME', {},
        '"${CLAUDE_SKILL_DIR}/$1"', resource_root='/frozen', max_bytes=240,
    ).body == r'/frozen | $0 | \\/frozen/$1 | /frozen/$1 | $1 | $HOME'


def test_runtime_skill_rendering_appends_unbound_arguments_and_checks_utf8_budget():
    from personal_ai.agents.executor import render_runtime_skill

    expected = '目标 $1\n\nARGUMENTS: 甲'
    assert render_runtime_skill('目标 $1', {}, '甲', max_bytes=len(expected.encode())).body == expected
    assert render_runtime_skill('目标 $1', {}, '甲', max_bytes=len(expected.encode()) - 1) is None


def test_missing_named_placeholder_suppresses_appended_arguments():
    from personal_ai.agents.executor import render_runtime_skill

    metadata = {'arguments': ['issue', 'branch']}
    assert render_runtime_skill('分支 [$branch]', metadata, '议题甲', max_bytes=200).body == '分支 []'
    assert render_runtime_skill('分支 [$branch]', metadata, '议题甲 ""', max_bytes=200).body == '分支 []'
    assert render_runtime_skill(r'分支 \$branch', metadata, '议题甲', max_bytes=200).body == (
        '分支 $branch\n\nARGUMENTS: 议题甲')


def test_runtime_skill_rendering_expands_project_directory_in_appended_arguments():
    from personal_ai.agents.executor import render_runtime_skill

    expected = '会话 7\n\nARGUMENTS: /项目目录/$1'
    byte_limit = len(expected.encode('utf-8'))
    for limit in (byte_limit, byte_limit - 1):
        rendered = render_runtime_skill(
            '会话 ${CLAUDE_SESSION_ID}', {}, '${CLAUDE_PROJECT_DIR}/$1',
            project_root='/项目目录', session_id=7, max_bytes=limit,
        )
        if limit == byte_limit:
            assert rendered.body == expected
        else:
            assert rendered is None
