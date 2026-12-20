"""电脑和微信共用的材料筛选。仅在明确收件箱提案后筛选元数据。"""

from datetime import datetime, time, timedelta
from pathlib import Path
import re

_ACTION = re.compile(r'总结下|总结|概括|归纳|提重点|划重点|提个要点|整理|提炼|提取|分析|汇总|合并|翻译|对比|比较|比对|比一比|比一下|看看.{0,6}差别|核对|转换|生成|写成|导出|找出.{0,8}(?:问题|风险)|按.{0,12}(?:任务单|要求|步骤|说明).*做')
_PROGRESS = re.compile(
    r'(?:(?:处理|做|弄|整理|分析|汇总|总结|翻译|核对|合并|对比|比较|提取|生成|导出|转换|写|交办)'
    r'(?:好(?:了没(?:有)?|了吗|没(?:有)?)|完(?:了没(?:有)?|了吗|没(?:有)?)|了没(?:有)?|过吗|了吗|'
    r'到哪(?:一?步|里|儿)?了?|得怎么样了?|(?:进度|结果|记录|状态)(?=呢|在哪|如何|怎么样|[？?。！!\s]|$))|进度怎么样了?|进展如何|有结果了吗|结果出来了吗)')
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


def pending_only(text):
    return bool(re.search('没处理|未处理|待处理|待交办|没整理|还没交办', text))


def narrow(text, items, *, pending_checked=False):
    # 只用交办前指定的材料类型筛选，避免把输出格式当输入。
    subject = re.split(r'生成|写成|整理成|转换成|转成|转为|导出|另存|做成|制作', text)[0]
    if not pending_checked and pending_only(subject):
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
