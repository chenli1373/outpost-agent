"""电脑和微信共用的收件箱口语识别。只解析用户消息，不读取材料正文。"""

from datetime import datetime, time, timedelta
from pathlib import Path
import re

from .constraints import extract as extract_constraints


_ACTION = re.compile(r'总结下|总结|概括|归纳|提重点|划重点|提个要点|整理|提炼|提取|分析|汇总|合并|翻译|对比|比较|比对|比一比|比一下|看看.{0,6}差别|核对|转换|生成|写成|导出|找出.{0,8}(?:问题|风险)|按.{0,12}(?:任务单|要求|步骤|说明).*做')
_PROGRESS = re.compile(
    r'(?:(?:处理|做|弄|整理|分析|汇总|总结|翻译|核对|合并|对比|比较|提取|生成|导出|转换|写|交办)'
    r'(?:好(?:了没(?:有)?|了吗|没(?:有)?)|完(?:了没(?:有)?|了吗|没(?:有)?)|了没(?:有)?|过吗|了吗|'
    r'到哪(?:一?步|里|儿)?了?|得怎么样了?|(?:进度|结果|记录|状态)(?=呢|在哪|如何|怎么样|[？?。！!\s]|$))|进度怎么样了?|进展如何|有结果了吗|结果出来了吗)')
_PROGRESS_REPLY = re.compile(r'(?:请问|帮我看看|看看|查一下)?(?:这份|那份|这个|它|文件|材料|报告|现在|的|都|[，, ])*'
                             + _PROGRESS.pattern + r'[了呢吗呀？?。！! ]*')
_HOLD = re.compile(r'先留着|先放着|先存起来|先不管|先放一边|改天再看|留到以后|先存着|先放一放|暂不处理|暂时不处理|先不(?:用)?处理|先别处理|回头再(?:说|看|处理)')
_MATERIAL = r'文件|材料|附件|文档|表格|论文|报告|数据|资料|图片|收件箱|[Ii]nbox'
_KINDS = {'表格': {'.xlsx', '.xls', '.csv'}, '图片': {'.png', '.jpg', '.jpeg', '.webp'},
          '幻灯片': {'.pptx'}, 'PPT': {'.pptx'}, 'PDF': {'.pdf'}, 'Word': {'.docx'}}


def upload_label(request):
    labels = {'waiting': '等待电脑确认上传', 'approved': '已批准，等待处理', 'running': '文档处理中',
              'denied': '电脑已拒绝上传', 'failed': '文档处理失败', 'unknown': '上传结果待核实'}
    labels.update(planning='等待判断处理方式', routing='正在判断处理方式')
    if request.get('purpose') == 'office':
        labels.update(waiting='等待电脑确认本机处理', denied='电脑已拒绝本机处理')
    return f"微信申请 #{request['input_id']} · {labels.get(request['status'], '状态待核实')}"


def pending_material(item):
    return not item.get('tasks') and not item.get('deferred') and not item.get('upload_request')


def action(text):
    # 保留收件箱已有的细粒度历史匹配。共享结果只在确实识别出限制时
    # 改变入口判断，避免把“帮我处理一下”这类需要继续追问的说法直接执行。
    if re.match(r'\s*(?:先别|不要|别|不用|不需要|禁止|不准)', text) and not re.search(
            r'(?:然后|但是|不过|只要|改为|告诉我|算一下|统计|总数)', text):
        return 'show'
    if _HOLD.search(text):
        return 'hold'
    if _PROGRESS.search(text) and not re.search(r'(?:请|帮我|麻烦你)(?:分析|整理|总结|提取|对比|汇总|核对)(?:结果|记录)[。！! ]*$', text):
        return 'history'
    if re.search(r'总结好了吗|总结了吗|处理完了吗|处理了吗|处理过吗|结果(?:在哪|呢|怎么样)|处理结果|历史记录|做过什么|还在吗|还没处理|放哪了|生成的.{0,10}在哪', text):
        return 'history'
    interpreted = extract_constraints(text)
    if interpreted.prohibitions or interpreted.output_exclusions:
        return 'show'
    return 'work' if _ACTION.search(text) else 'show'


def lookup(text):
    if len(text) > 320 or '\n' in text or text.startswith(('/', '$')):
        return False
    if re.search(r'开发|实现|优化|修复|如何使用|怎么用|是什么意思|帮我搜索|联网搜', text):
        return False
    # “不再写文件”是输出约束，不是查找材料的请求。
    text = re.sub(r'(?:不要|不再|不用|无需|别|不必)(?:再)?(?:另)?(?:写|生成|保存|导出|新建|创建)(?:成|新的?)?文件', '', text)
    # 修改上一轮交付物时沿用当前任务，避免把“刚才的报告”当成新入箱的原件。
    if (re.search(r'刚才|刚刚|上次|上一份', text) and re.search(r'改|补充|加上|续写|另写|另存|重写|导出|转成|转换成|转为|保存为', text)
            and not re.search(r'收件箱|inbox|收到|发给|放进|上传|传给|发的|放的|传的', text, re.I)):
        return False
    return bool(re.search(r'收件箱|inbox|(?:微信|电脑)(?:上|里|端)?(?:刚才|刚刚|刚|昨天|今天|上周|的)?(?:发|传|放|收到|投放).{0,36}(?:' + _MATERIAL + r'|[.][a-z]{2,5}|那份|那几个|那张|那篇)', text, re.I)
                or re.fullmatch(r'(?:帮我|请|把|看一下|看看|找一下|总结一下)*(?:我)?(?:刚才|刚刚|刚发|刚放)(?:的|发的|发你的|发给你的)?(?:那个|那份|那几个|那张|那篇)(?:呢|吧|，?总结一下|，?先留着|，?分析一下)?[。？?]?', text)
                or re.search(r'(?:刚才|刚刚|最近|上周|今天|昨天|前天|之前|刚发|刚放).{0,32}(?:' + _MATERIAL + r')', text)
                and re.search(r'收到|发给|放进|上传|传给|还在|找|刚才|刚发|刚放|刚刚|放的|传的|发的|结果', text)
                or re.search(r'(?:有|看|找|列出|查).{0,8}(?:没处理|待处理|待交办|没整理|刚收到)的?(?:文件|附件|材料)', text))


def filters(text):
    result = {}
    sources = set(re.findall(r'微信|电脑', text))
    if len(sources) == 1:
        result['source'] = sources.pop()
    today = datetime.now().astimezone().date()
    for word, days in [('上周', today.weekday() + 7), ('昨天', 1), ('前天', 2), ('今天', 0)]:
        if word in text:
            start = today - timedelta(days=days)
            result['start'] = datetime.combine(start, time.min).astimezone().isoformat()
            result['end'] = datetime.combine(start + timedelta(days=7 if word == '上周' else 1), time.min).astimezone().isoformat()
            break
    if 'start' not in result and re.search('刚才|刚刚|刚发|刚放', text):
        result['start'] = (datetime.now().astimezone() - timedelta(minutes=15)).isoformat()
    return result


def narrow(text, items):
    # 只用交办前指定的材料类型筛选，避免把输出格式当输入。
    subject = re.split(r'生成|写成|整理成|转换成|转成|转为|导出|另存|做成|制作', text)[0]
    if re.search('没处理|未处理|待处理|待交办|还没交办', subject):
        items = [row for row in items if pending_material(row)]
    suffixes = set().union(*(extensions for word, extensions in _KINDS.items() if word.lower() in subject.lower()))
    if suffixes:
        items = [row for row in items if Path(row['name']).suffix.lower() in suffixes]
    subject = _PROGRESS.split(subject, maxsplit=1)[0]
    keyword = re.search(r'(?:叫|名字里有|文件名含|有关|关于|那份|那个|那篇|那张|那批|发给你的|收到的|放进去的|收件箱里的)([^，。？！?、 ]{2,32})', subject)
    if keyword:
        term = _ACTION.split(keyword[1], maxsplit=1)[0]
        term = re.split(r'还在|在哪|找出来|帮我|处理|结果|发给我|了吗|先留着|先放着|先存起来|先不管|先放一边|改天再看|一起', term)[0].strip('的「」“”')
        term = re.sub(r'^(?:那个|那张|那篇|那份|那批|[这那]?[几两二三][个份张]|一些)', '', term)
        term = re.sub(r'(?:文件|材料|附件|文档|表格|论文|报告|数据|资料|图片|PDF|Word|PPT)$', '', term, flags=re.I).strip('的')
        if len(term) >= 2 and term not in {'几个','所有','全部','哪些','什么','这些','几份'}:
            items = [row for row in items if term.casefold() in row['name'].casefold()]
    return items


_REFERENCE = re.compile(r'刚才那个|刚才那份|这个|这份|那个|看看结果|看看|结果呢|处理完了吗|处理了吗|处理过吗|先别总结|不要总结|别处理|处理结果|处理记录|处理|弄一下|怎么弄')
_WORDS = re.compile(r'(?:请|麻烦|能不能|帮我|把|将|就|你|都|给我|一起|这几份|这几个|这些|它们|它|刚才的|文件|材料|吧|呀|一下|一遍|[，。？！!?\s]|'
                    + '|'.join(pattern.pattern for pattern in (_HOLD, _ACTION, _REFERENCE))
                    + r'|先|重点|主要内容|主要结论)++')


def followup(text):
    # “帮我处理一下”只打开可用操作。范围不明或另有主题时交回普通对话。
    if len(text) <= 160 and _PROGRESS_REPLY.fullmatch(text):
        return True
    return bool(len(text) <= 160 and _WORDS.fullmatch(text)
                and any(pattern.search(text) for pattern in (_HOLD, _ACTION, _REFERENCE)))


def selection(text):
    """返回从零开始的展示位置和剩余指令。序号只在刚展示过的菜单有效。"""
    match = re.fullmatch(r'(?:请|帮我|把|就|选|我要|用|看|拿|第|\s)*([0-9]{1,3}|[一二两三四五六七八九十])(?:个|份|张|篇|项|号)?[，,。\s]*(.*)', text)
    if not match or (match[2] and not followup(match[2])):
        return None
    digit = match[1].replace('两', '二')
    number = int(digit) if digit.isdecimal() else '零一二三四五六七八九十'.index(digit)
    return number - 1, match[2]


def choices(text):
    """仅在列表后解析连续编号，保留用户指定的顺序。"""
    range_match = re.fullmatch(r'(?:请选|请|帮我|把|就|选|我要|用|看|拿|先)?\s*前([0-9一二两三四五六七八九十]+)(?:个|份|张|篇|项|号)?[，,。\s]*(.*)', text.strip())
    if range_match:
        token = range_match[1].replace('两', '二')
        if token.isdecimal():
            count = int(token)
        elif token in '零一二三四五六七八九十':
            count = '零一二三四五六七八九十'.index(token)
        elif token.startswith('十'):
            count = 10 + ('零一二三四五六七八九'.index(token[1]) if len(token) == 2 else 0)
        elif token.endswith('十') and token[0] in '一二三四五六七八九':
            count = '一二三四五六七八九'.index(token[0]) * 10
        else:
            return None
        if 1 <= count <= 16 and (not range_match[2] or followup(range_match[2])):
            return list(range(count)), range_match[2]
        return None
    parts = re.split(r'\s*(?:和|跟|还有|以及|、|,|，)\s*(?=第?[0-9一二两三四五六七八九十])', text)
    if len(parts) > 16:
        return None
    positions = []
    for index, part in enumerate(parts):
        choice = selection(part)
        if not choice or (choice[1] and index < len(parts) - 1):
            return None
        if choice[0] not in positions:
            positions.append(choice[0])
    return positions, choice[1]


_EXPORT = re.compile(
    r'(?:请|再|麻烦|帮我|给我|顺便|把|将|就|也|一下|你|刚刚|刚才|上次|上一份|上一个|最新|'
    r'这份|那份|这篇|这个|它|的|生成|写好|写|修改好|改好|改完|改|做|报告|文档|文件|结果|总结|分析|[，,\s])*+'
    r'(?:转(?:换)?成|转为|转|导出(?:成|为)?|另存为|做成|保存为|生成一份|来一份)\s*(?:一份|个)?\s*'
    r'(PDF|Word|DOCX)(?:格式|版|文件|文档|吧|一下|[。！!\s])*', re.I)


def report_export(text):
    """只接管指代当前成果的单一导出请求，保留其他任务的原始语义。"""
    match = _EXPORT.fullmatch(text.strip()) if len(text) <= 120 else None
    return ('pdf' if match[1].lower() == 'pdf' else 'docx') if match else None


def saved_reports(task):
    # 只展示已交付的正文版本。同一路径的多次编辑算一份。
    return list(dict.fromkeys(
        item['archive_path'] for item in reversed(task.get('artifacts', ()))
        if item['kind'] == 'runtime_file' and item.get('archive_path')
        and Path(item['archive_path']).suffix.lower() in {'.md', '.txt'}))
