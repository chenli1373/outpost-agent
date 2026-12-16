"""本机与微信共用的完整查询句识别，不授予任何读取权限。"""
import re

from ..domain.preference import one_off_feedback


def task_version_query(text):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    return bool(re.fullmatch(r'(?:请问|帮我看看|查一下)?(?:这个任务|这次任务|当前任务|这个会话|这次)(?:的)?'
                             r'(?:新方法|新做法|技能改进|技能优化|新版本|改进)(?:现在|已经)?'
                             r'(?:生效了吗|启用了吗|在用吗|发布了吗|用上了吗|还是试用吗)(?:呢)?', text))


def status_followup(text):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    return bool(re.fullmatch(
        r'(?:(?:怎么|为什么|为啥)(?:还)?没(?:改完|弄好|改好|完成|动静|进展)|'
        r'(?:现在|目前|这次|当前)?(?:(?:进行|做|进展|完成)到(?:哪(?:一步|里|儿)?|什么程度)了?|'
        r'(?:进展|状态)(?:怎么样|如何|到哪了?))|'
        r'(?:还有哪些(?:事情|部分|步骤)?|哪些(?:事情|部分|步骤)还?)(?:没做完|未完成|没完成|没处理)|'
        r'卡在(?:哪一步|哪儿|哪里)了?|还在等我吗|还(?:需要|要)我(?:确认吗|(?:做什么|做点什么|补充什么)吗?))'
        r'(?:呢|呀|啊)?', text))


def progress_query(text):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    if re.fullmatch(r'(?:你)?(?:最近|这几天|现在)?(?:又|都)?(?:学会了?|学到了?|改进了?|优化了?)(?:哪些新东西|哪些地方|什么|啥)(?:了|啊|吗|呢)?', text) and text.startswith(('你', '最近', '这几天')):
        return 'all'
    if text in ('/rsi', '/rsi待确认'):
        return 'pending' if text.endswith('待确认') else 'all'
    text = re.sub(r'^(?:请问|请|麻烦你)?(?:帮我)?(?:看看|查一下|看一下|查看|查询|说说)?', '', text)
    if re.fullmatch(r'(?:本周|这周|上周|上个星期|上星期|最近一周|近七天|近7天)(?:这个项目|本项目)?(?:的)?(?:哪些问题反复出现|有哪些重复反馈|哪些问题重复出现了?|有哪些反复出现的问题|我反复提了什么|我(?:反复提|提过好几次)的(?:问题|建议)(?:都)?(?:改了吗|处理了吗|处理得怎么样了?)|重复反馈的处理进度|自我优化总结|技能改进情况)(?:了|吗|呢)?', text):
        if text.startswith('上'):
            return 'previous_week'
        return 'week' if text.startswith(('本周', '这周')) else 'recent_week'
    if re.fullmatch(r'(?:(?:你在|你)?(?:这个项目|本项目|当前项目|这里)(?:里|中)?的?)?(?:之前的|现在|目前)?'
                    r'(?:(?:有)?哪些(?:技能)?(?:改进|优化)(?:已经|还)?(?:在用|在使用|生效了?)|'
                    r'(?:技能)?(?:改进|优化)哪些(?:还在用|生效了))(?:呢)?', text):
        return 'active_experience'
    if text == '/rsi经验' or re.fullmatch(
            r'(?:你|你在)?(?:这个项目|本项目|当前项目|这里)(?:里|中)?(?:最近)?(?:学到了?什么|积累了什么经验|有哪些经验|的优化经验)', text):
        return 'experience'
    if text == '/rsi审核' or re.fullmatch(
            r'(?:你的|你|最近|近七天|近7天|这几天|目前|本机)?(?:自我优化的?)?(?:审核|审查)(?:结果统计|统计|质量|情况|通过了多少|有多少分歧)(?:怎么样|如何|呢)?', text):
        return 'recent_quality' if text.startswith(('最近', '近七天', '近7天', '这几天')) else 'quality'
    if re.fullmatch(r'(?:最近)?(?:哪些|有没有|有什么)(?:自我)?(?:改进|优化)(?:还)?(?:在等我|需要我|要我|等我|待)(?:确认|处理|决定)(?:的|吗|呢)?', text):
        return 'pending'
    subject = re.match(r'(?:这次|当前|这个|刚才)(?:任务|会话)?的?(?:技能)?(?:改进|优化)的?', text)
    if subject and status_followup(text[subject.end():]):
        return 'task'
    if re.fullmatch(r'(?:这次|当前|这个)(?:任务|会话)?的?(?:技能)?(?:改进|优化)的?'
                    r'(?:进度|状态|情况|怎么样了?|进行到哪(?:了|一步了?|里了?)|到哪了?)(?:呢|呀|啊)?', text):
        return 'task'
    if re.fullmatch(r'(?:你|你自己|系统)?(?:最近|这几天|现在|目前)?(?:自我优化|自我改进|自动优化)(?:的)?(?:进度|记录|状态|怎么样了?|进行到哪(?:了|一步了?|里了?)|到哪了)?(?:呢|呀|啊)?', text) or re.fullmatch(
            r'你(?:最近|这几天)(?:自己)?(?:学到了?|优化了|改进了)(?:什么|啥|哪些地方)', text):
        return 'all'
    return None


def approval_request(text, viewed):
    text = text.strip().rstrip('。！!')
    match = re.fullmatch(r'请?(?:帮我)?(?:审核|确认|启用|采用|发布)技能(?:修订|改进|优化)\s*#?\s*([1-9][0-9]{0,17})', text)
    if match:
        return [match[1]]
    if viewed and re.fullmatch(r'请?(?:帮我)?(?:审核|确认|启用|采用|使用|换成|改用|用上)(?:这次|刚才|这个|这项|上次)?的?'
                               r'(?:技能修订|技能改进|改进|新方法|新方案|新版|新版本|新做法)吧?', text):
        return viewed
    return None


def change_request(text, *, revision_context=False):
    resume = re.fullmatch(r'请?(?:帮我)?(?:继续|接着|恢复)(?:刚才|上次|之前|这次|中断)?的?(技能修订|技能优化|优化|改进)\s*#?([1-9][0-9]{0,17})?吧?[。！!]*', text.strip())
    if resume and (resume[2] or resume[1].startswith('技能') or any(word in text for word in ('刚才', '上次', '之前', '中断'))):
        return 'resume', resume[2]
    compact = re.sub(r'[\s，,]', '', text).rstrip('。！!')
    text = compact.rstrip('？?')
    if re.fullmatch(r'(?:我想|我要|开始|继续|接着|现在)?(?:给|为)?(?:这个|本次|这次|这轮)?(?:正式)?盲评(?:结果)?(?:打分|评分|打个分|核对结果|看结果)(?:吧)?', text):
        return 'score', None
    if re.fullmatch(r'(?:我想|我要|请|帮我)?(?:核对|查看|看看)(?:这轮|本次|这次)?(?:正式)?盲评结果(?:吧|一下)?', text):
        return 'score', None
    if re.fullmatch(r'(?:两份结果都出来了|结果已经出来了|现在)?(?:开始|继续|接着|帮我)?(?:核对|查看|看看|评审|评分)(?:这轮|本次|这次)?(?:正式)?盲评(?:结果|评分)?(?:吧|一下)?', text):
        return 'score', None
    if re.fullmatch(r'(?:两份结果都出来了|结果已经出来了)(?:开始|继续|接着)(?:打分|评分)(?:吧|一下)?', text):
        return 'score', None
    if re.fullmatch(r'(?:请|帮我)?(?:开始|继续|接着)?(?:看|查看|核对)(?:这轮|本次|这次)?(?:正式)?盲评(?:结果)?(?:吧|一下)?', text):
        return 'score', None
    if match := re.fullmatch(r'(?:请|麻烦你)?(?:帮我)?(?:现在|那就)?(?:开始|启动|进行|做一次|跑一次|做|跑)'
                             r'(?:给|对)?(?:技能修订#?([1-9][0-9]{0,17})的?)?(?:正式)?(盲评|独立验证)(?:吧)?', text):
        if match[2] == '独立验证' and not (revision_context or match[1]):
            return None
        return 'blind', match[1]
    if compact != text:
        return None
    if revision_context and re.fullmatch(
            r'(?:请|帮我|试着)?(?:把|将)?(?:这|那|前)?两(?:种|个|套|轮)(?:方案|做法|方法)(?:的)?(?:优点|长处)?'
            r'(?:合并|结合|组合|合到一起|合起来|取长补短)(?:一下|起来)?(?:试试|试一下)?(?:吧)?', text):
        return 'combine', None
    if revision_context and (alternative := re.fullmatch(
            r'(?:请|麻烦你)?(?:帮我)?(?:再|另外)?(?:试试|试一下|试|换|想)(?:一?个|一种)?(?:更|比较)?'
            r'(省|省用量|省点用量|省资源|快|省时间|快一点)的?(?:方案|做法|方法)(?:吧)?', text)):
        return ('time' if alternative[1] in ('快', '省时间', '快一点') else 'tokens'), None
    if revision_context and re.fullmatch(
            r'(?:请|帮我|那就|现在)?(?:按(?:这个|刚才的|保存的)?(?:验证计划|计划)|开始|继续)(?:生成|制定|写出|做出)(?:方案|改法|新方法|草稿)(?:吧|一下|试试)?',
            text):
        return 'generate', None
    if match := re.fullmatch(r'(?:请|麻烦你)?(?:帮我)?(?:开始|试着)?(?:验证|检查|试试|试一下)(?:一下)?(?:上次|刚才|这次|这条|这个)?(?:的)?(技能修订|技能(?:改进|优化)?建议|改进建议|优化建议|建议)#?([1-9][0-9]{0,17})?(?:吧)?', text):
        if not revision_context and not match[1].startswith('技能'):
            return None
        return 'verify', match[2]
    match = re.fullmatch(r'(?:请|麻烦你)?(?:帮我)?(?:先)?(暂停|停止|停下|取消|撤销|撤回|回退|恢复到之前的)'
                         r'(?:一下)?(这次|刚才|上次|刚刚|这个|最近一次)?(?:的)?(?:整套)?(?:技能|自我|自动)?'
                         r'(优化|改进|修订)(?:#?([1-9][0-9]{0,17}))?(?:吧)?', text)
    if not match or not (match[2] or match[4] or '技能' in text or '自我' in text or '自动' in text):
        return None
    action = 'stop' if match[1] in ('暂停', '停止', '停下', '取消') else 'rollback'
    return action, match[4]


def long_term_feedback(text):
    """只识别对同类工作的持续要求，保留原始反馈交给经验 Agent。"""
    text = text.strip().rstrip('。！!')
    if len(text) > 2000 or re.search(r'[?？\n]|能不能|可不可以', text) or one_off_feedback(text):
        return None
    if re.fullmatch(r'(?:请你?|麻烦你?)?(?:帮我)?(?:记住|记一下|记下来)[，,：: ]*'
                    r'(?:刚才的?|这个|这种|上面的?|这样的?)(?:方法|方式|做法|格式|习惯|流程)吧?', text):
        return True
    if re.fullmatch(r'(?:刚才|这次|这个|刚刚)?(?:的)?(?:方法|方式|做法|格式|处理)?(?:很不错|很好|不错|挺好|很好用|可以)?[，, ]*'
                    r'(?:以后|今后|下次|往后)(?:也|都|就|还|照样)*(?:这样|这么|照这样|按这个|照这个|按刚才的)(?:做|来|处理|写|格式|方法|方式)?(?:吧|了)?', text):
        return True
    if re.fullmatch(r'(?:请|麻烦你)?(?:以后|今后|往后)(?:遇到|处理)?(?:同类|这类|类似|这种|这样的|所有此类).{2,}(?:都|统一|请|记得|不要|必须|改成|按|用|先).+', text):
        return False
    return None


def approval_query(text):
    """识别只读的审批解释请求，不授予或改变任何权限。"""
    compact = re.sub(r'[\s，,]', '', text).rstrip('。！？!?')
    if compact in ('为什么要确认', '为什么还要确认', '为什么每次都要问我', '怎么每次还要问我', '为什么又要我确认', '怎么又要确认', '这次为什么要问我',
                   '这次审批怎么样', '这次审批情况', '审批情况怎么样', '审批记录', '确认记录', '查看审批记录', '查看确认记录'):
        return True
    return bool(re.fullmatch(r'(?:这次|刚才|本次)?(?:为什么|怎么)(?:还)?要(?:我)?(?:确认|审批|决定)', compact))


def timing_query(text):
    compact = re.sub(r'[\s，,]', '', text).rstrip('。！？!?')
    return bool(re.fullmatch(r'(?:刚才|这次|刚刚|这个任务|这次任务)?(?:太慢了|有点慢)?(?:帮我)?(?:看看|查一下)?'
                             r'(?:为什么这么慢|怎么这么慢|哪里费时间|时间花在哪了|耗时多久|用了多少时间|哪一步最慢)(?:呢|了)?', compact))
