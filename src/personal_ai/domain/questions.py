"""同一份可读的提问既是聊天历史，也是终端和微信的显示依据。"""

from dataclasses import dataclass
import re


# 两者都保留原问题和交付约束；主动搁置不会自动弹出。
QUESTION_BLOCKERS = frozenset({'user_input_required', 'question_deferred'})

QUESTION_GUIDE = (
    '需要用户回答时，一次只问一个关键问题。提问放在回复末尾，先单独一行写“请确认：问题？”；'
    '可给出明确选择时，必须在问题之后紧接着逐行写“1. 短名称｜简短说明”，给2到4项，不列其他项，不再加结语。选项差异写在各项说明中，不在问题前重复列举。'
    '开放问题不列选项。用户回复第几项对应上一问。选择不授予工具权限。普通回答不追加提问。\n'
)


@dataclass(frozen=True)
class Question:
    title: str
    choices: tuple[tuple[str, str], ...]

    context: str = ''

    def answer(self, index, note):
        # 不把模型生成的选项内容拼成用户命令或文件引用。
        if index == len(self.choices):
            return note
        return f'我选第{index + 1}项' + (f'，补充要求：{note}' if note else '')


_OPTION = re.compile(r'([1-8])[.、．)）]\s*(.{1,160})')


def model_question(text, *, marked_only=False):
    """只解析最终答复末尾的独立问题，不在文档、代码或流式片段中搜索选项。"""
    lines = [line.strip().replace('**', '') for line in text.splitlines() if line.strip()]
    if not lines or text.count('```') % 2 or text.count('~~~') % 2:
        return None
    # Earlier workers were also instructed to end with the question itself.
    # Accept an immediately preceding numbered block only with explicit option
    # separators; ordinary numbered prose must never become clickable answers.
    raw = text.rstrip().splitlines()
    trailing = lines[-1].startswith(('请确认：', '请确认:'))
    if trailing:
        last = lines.pop()
    options = []
    while lines and (match := _OPTION.fullmatch(lines[-1])):
        lines.pop()
        name, _, detail = match[2].replace('|', '｜').partition('｜')
        options.append((int(match[1]), name.strip(), detail.strip()))
    options.reverse()
    valid = len(options) != 1 and all(n == i and name for i, (n, name, _) in enumerate(options, 1))
    if trailing:
        if not valid or not all(detail for _, _, detail in options):
            options = []
        title = last
    elif lines and valid:
        title = lines[-1]
    else:
        return None
    marked = title.startswith(('请确认：', '请确认:'))
    if marked_only and not marked:
        return None
    if marked:
        title = title[4:].strip()
    elif not title.endswith(('？', '?')):
        return None
    if not title or len(title) > 180 or title.startswith(('>', '#', '-', '`')) or _OPTION.match(title):
        return None
    # Retain the original formatting in the optional explanation.
    start = [i for i, line in enumerate(raw) if line.strip()][-1 - len(options)]
    context = '\n'.join(raw[:start]).strip()
    if options and options[-1][1] in ('其他', '其它', '都不是', '以上都不是'):
        options.pop()
    return Question(title, tuple((name, detail) for _, name, detail in options), context)
