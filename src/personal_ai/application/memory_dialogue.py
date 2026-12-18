"""识别电脑端用户明确提出的记忆操作，歧义交给本地选择界面。"""
from datetime import datetime, timedelta, timezone
import re

from ..domain.preference import history_matches, natural_key, one_off_feedback

_EXPLICIT = re.compile(r'(?:请你?|麻烦你?|能不能|可以)?(?:帮我)?(?:以后|从现在开始)?(?:记住|记一下|记下来)\s*[:：，,]?\s*(.*)')
_CHANNEL = re.compile(r'^(以后|今后|从现在开始)?(?:只在|仅在|仅限|只对|在)?微信(?:聊天里|聊天中|里面|里|中|端|上|回复时|聊天时|(?=都|只|用|叫我))')
_PROJECT = re.compile(r'(?:只在|仅在|在|只对|仅对)?(?:这个|当前|本|该)项目(?:里面(?!向)|里|中|下)?')
_TEMP = re.compile(r'这次|本次|这一轮|临时|这轮|这段对话|本会话|这次会话')
_DAY = r'今天|明天|后天|本周末?|(?:本|这|下)?周[一二三四五六日天]|\d{4}-\d{1,2}-\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日'
_END = re.compile(rf'(?:[，,；; ]*(?:有效期?[至到]|使用到|用到|保留到|截至|截止到)|[，,；; ]+到)\s*({_DAY})$')
_START = re.compile(r'^(?:仅限|只在|仅在)?(今天|本周|这周)[，, ]*')


def _duration(value, now):
    day = None
    if match := _END.search(value):
        value, day = value[:match.start()].strip(), match[1]
    elif match := _START.match(value):
        value, day = value[match.end():], match[1]
    if re.search(r'今天|明天|后天|本周|这周|下周|这几天|近期|最近|暂时|有效期|有效[至到]|截止|截至|保留到|用到|到周[一二三四五六日天]|接下来.{0,6}[天周月]|未来.{0,5}[天周月]', value):
        raise ValueError('没有保存。请只写一个明确的截止日期，例如“请记住，回答简短一点，有效到本周末”。')
    if not day:
        return value, None
    today = now.date()
    if day[0].isdigit():
        try:
            end = datetime.strptime(day, '%Y-%m-%d' if '-' in day else '%Y年%m月%d日').date()
        except ValueError:
            raise ValueError('日期无效，没有保存。请核对年月日。') from None
    elif '周' in day:
        target = 6 if day[-1] in '周末天' else '一二三四五六日'.index(day[-1])
        days = target - today.weekday()
        if day.startswith('下') or (day.startswith('周') and days < 0):
            days += 7
        end = today + timedelta(days=days)
    else:
        end = today + timedelta(days={'今天': 0, '明天': 1, '后天': 2}[day])
    if end < today or end == datetime.max.date():
        raise ValueError('截止日期已过或超出范围，没有保存。请重新指定日期。')
    # 使用下一天本地零点作为排他上限，覆盖截止日最后一秒。
    midnight = datetime.combine(end + timedelta(days=1), datetime.min.time()).astimezone()
    return value, midnight.astimezone(timezone.utc).isoformat()


def remember_request(text, *, project_key=None, now=None):
    text = text.strip().rstrip('。！!')
    if re.fullmatch(r'(?:以后|今后)(?:只在|仅在|在)?微信(?:里|上|端|中)(?:都|请|只).+', text):
        text = '记住' + text
    if re.fullmatch(r'(?:以后|今后|从现在开始)(?:请你?|麻烦你?)?(?:给我)?(?:回答|回复|解释|称呼我|叫我|跟我交流|和我说话)(?:时|问题时)?(?:尽量|请|都|先|要|用|叫|直接|简短).+', text) and not re.search(r'[？?]|能不能|可以吗|不要记|不用记', text):
        text = '记住' + text
    if suffix := re.fullmatch(r'(.+?)[，,。](?:请你?|麻烦你?)?帮我记住', text):
        text = '记住' + suffix[1]
    match = _EXPLICIT.fullmatch(text)
    if not match:
        return None
    value = match[1].strip(' \t，,。；;！!')
    if re.search(r'密码|密钥|口令|私钥|cookie|api[ _-]?key|token|password|secret', value, re.I):
        raise ValueError('为保护隐私，不保存可能含有凭据的内容。')
    if _TEMP.search(value) or one_off_feedback(value):
        raise ValueError('这条要求有临时限制，没有写入长期记忆。可以直接说这次怎么做。')
    value, expires_at = _duration(value, now or datetime.now().astimezone())
    if not value or len(value) > 2000 or value in ('这个', '这点', '这件事', '了吗', '了') or value.endswith(('吗','?','？')):
        raise ValueError('没有保存。请直接告诉我要记住的具体内容。')
    scope = 'global'
    channel = _CHANNEL.search(value)
    if channel:
        scope = 'channel:wechat'
        value = ((channel[1] or '') + value[channel.end():].lstrip(' ，,：:')).strip()
        if _PROJECT.search(value) or '微信' in value or value in ('以后', '今后', '从现在开始'):
            raise ValueError('没有保存。请把微信和项目的要求分开说。')
    elif re.search('微信里|微信端|微信上|微信中|在微信|微信聊天时', value):
        raise ValueError('没有保存。请把适用范围放在前面，例如“记住，只在微信里用短句”。')
    if _PROJECT.search(value):
        scope = str(project_key) if project_key else None
        value = _PROJECT.sub('', value, count=1).strip(' ，,：:')
    if not value or re.search('项目|电脑端|桌面端|手机端|仅限|只在|只对|只限|仅在|仅对|不要记|别记|自动批准|无需审批|跳过审批', value):
        raise ValueError('没有保存。请说明具体内容与范围，例如“请记住，只在当前项目里使用短标题”。记忆不能授予操作权限。')
    return {'key': natural_key(value), 'text': value, 'scope': scope, 'kind': 'user', 'expires_at': expires_at}


def intent(text):
    text = re.sub(r'^(?:请你?|麻烦你?)?(?:帮我)?', '', text.strip().rstrip('。！？?!'))
    if re.fullmatch(r'(?:重试|再试|再试一次|重新尝试|重新做)(?:一下)?(?:这个|当前|本)?项目(?:的)?(?:任务)?分类'
                    r'|(?:这个|当前|本)?项目(?:的)?(?:任务)?分类(?:失败了?[，, ]*)?(?:再试一次|再试试|重试一下|重新试试)'
                    r'|(?:再给|重新给)(?:这个|当前|本)项目分(?:一下)?类', text):
        return 'classification', 'retry', ''
    if re.fullmatch(r'(?:撤销|取消|清除|重置|撤回)(?:一下)?(?:这个|当前|本)?项目(?:的)?(?:默认)?(?:任务)?分类'
                    r'|(?:这个|当前|本)项目(?:的)?(?:默认)?分类(?:选错了|弄错了|分错了)', text):
        return 'classification', 'reset', ''
    if re.fullmatch(r'(?:查看|看看|看一下|查一下|确认|选择|核对|处理)(?:一下)?(?:这个|当前|本)?项目(?:的)?(?:任务)?(?:分类|类型)(?:建议)?'
                    r'|(?:这个|当前|本)项目(?:应该|该|要)?(?:怎么分类|算哪一类|属于哪一类|属于什么类型)', text):
        return 'classification', '', ''
    if re.fullmatch(r'(?:(?:重复|复述|再说|再发|再显示)(?:一下|一遍)?(?:你)?(?:刚才的回答|上(?:一)?(?:句|条回复|条回答))'
                    r'|(?:把)?(?:你)?(?:刚才的回答|上一句|上一条回复)(?:再说|再发|重复|复述)一遍'
                    r'|你刚才(?:说了什么|怎么说的))(?:[，, ]*(?:只输出原文|只要原文|不要解释))?', text):
        return 'repeat_reply', '', ''
    if re.fullmatch(r'(?:打开|进入|看看|我想)?(?:管理一下|管理|设置)(?:我的|个人|我的个人)?记忆|(?:打开|进入)?记忆(?:中心|管理|设置)|怎么管理我的记忆|/memory manage', text):
        return 'manage', '', ''
    if re.fullmatch(r'(?:看看|查一下)?(?:这个项目|当前项目|本项目)?(?:离|距离|想要|要)?(?:生成|学会|提炼)(?:一个)?技能还(?:差|缺|需要)(?:什么|多少(?:份材料|次验收)?)', text):
        return 'learning', '', ''
    if match := re.fullmatch(r'(开启|打开|允许|关闭|停止|撤销|查看|看看|检查)(?:这个|当前|本)?项目(?:的)?(?:记忆|偏好)共享', text):
        verb = match[1]
        return 'project_sharing', ('on' if verb in ('开启','打开','允许') else
                                   'off' if verb in ('关闭','停止','撤销') else 'status'), ''
    if re.fullmatch(r'(?:允许|让)(?:这个|当前|本)项目(?:使用|读取)(?:我的|已保存的)?偏好', text):
        return 'project_sharing', 'on', ''
    if re.fullmatch(r'(?:为什么|怎么)(?:这个|当前|本)?项目(?:没|没有|没能)(?:用上|用|使用|读取)(?:我的)?(?:偏好|记忆)', text):
        return 'project_sharing', 'status', ''
    if re.fullmatch(r'(?:查看|看看|列出|检查一下|看一下)?(?:这个|当前|本)?项目(?:里|中)?(?:的)?(?:偏好|记忆|习惯|保存的做法)|(?:这个|当前|本)项目(?:里|中)?(?:你)?(?:都)?(?:记住|记得|保存)了?(?:哪些|什么)(?:偏好|记忆|做法|习惯)?', text):
        return 'project_list', '', ''
    if match := re.fullmatch(r'(?:停用|关闭|不再使用|别再使用|不要再使用)(?:这个|当前|本)?项目(?:里|中)?(?:的)?(?:偏好|记忆|习惯|保存的做法)(?:\s*[#＃]?\s*(\d+))?', text):
        return 'project_stop', match[1] or '', ''
    if re.fullmatch(r'(?:查看|看看|显示|说说)?(?:这个项目|当前项目|本项目)(?:里|中)?(?:你)?(?:学到了什么|积累了什么经验|有哪些可复用做法|有哪些经验|的经验候选|的学习进度)|查看项目经验|(?:为什么|为啥)(?:这个项目|当前项目)?(?:还)?(?:没有|没)(?:生成技能|生成候选|学到东西|积累经验)', text):
        return 'learning', '', ''
    if re.fullmatch(r'(?:查看|看看)?(?:你)?(?:刚才|刚刚|上次|上一条回复|这次|刚才的回答)(?:你)?(?:都)?(?:参考|使用|读取|用到|用|发给模型)(?:了)?(?:哪些|什么|哪几条)(?:我的|个人)?记忆|查看上次记忆使用情况|为什么没用我的记忆|刚才为什么没用到我的偏好|上次用了多少记忆|(?:你)?(?:刚才)?为什么(?:会)?(?:这么|这样)(?:排版|回答|回复)', text):
        return 'recall', '', ''
    if re.fullmatch(r'(?:检查一下|检查|整理一下|核对一下)(?:我的|个人|我的个人)?记忆(?:有没有问题)?|(?:我的|个人)?记忆(?:里)?(?:有没有|有)(?:重复|冲突|过期|矛盾|问题)(?:的|吗)?|哪些记忆过期了|看看我的记忆有没有问题', text):
        return 'check', '', ''
    if re.fullmatch(r'(?:你)?(?:都)?记得我哪些习惯|你为什么觉得我喜欢这样|(?:查看|看看|显示|说说)?(?:我的|个人|我的个人|用户)?画像|你(?:现在|目前)?对我(?:有哪?些了解|了解多少|知道些什么)|你都了解我什么', text):
        return 'profile', 'local', ''
    if re.fullmatch(r'(微信|微信端|当前模型|聊天模型|模型|现在的模型)(?:现在|目前)?(?:能|可以)(?:看到|读取|使用)(?:我的|我)?(?:哪些|什么|哪些个人)(?:记忆|偏好|信息)?', text):
        return 'profile', 'wechat' if text.startswith('微信') else 'model', ''
    if text in ('你记得我哪些事情','你记得我什么','你对我了解多少','查看个人记忆','看看我的记忆','查看我的偏好','你记住了什么'):
        return 'list', '', ''
    if text in ('开启微信记忆共享','允许微信使用记忆','允许微信读取记忆'):
        return 'wechat_enable', '', ''
    if text in ('关闭微信记忆共享','停止微信记忆共享','不让微信读取记忆'):
        return 'wechat_disable', '', ''
    if text in ('查看微信记忆','查看微信专用记忆','看看微信偏好'):
        return 'wechat_list', '', ''
    if text in ('开启记忆共享','允许聊天使用我的记忆','开启个人记忆共享'):
        return 'enable', '', ''
    if text in ('关闭记忆共享','关闭个人记忆共享','不要再共享我的记忆'):
        return 'disable', '', ''
    if match := re.fullmatch(r'(?:只看|看看|查看|列出|给我看看|检查一下|看一下)?((?:当前|这个|本)?项目的?)?'
                             r'(周报任务|周报|常规任务|研究任务)(?:来源)?的?(?:有哪些|有什么)?(?:待确认的)?'
                             r'(?:记忆建议|候选记忆|偏好建议)', text):
        return 'suggestions', 'weekly' if match[2].startswith('周报') else 'research', 'project' if match[1] else ''
    if re.fullmatch(r'(?:看看|查看|列出|给我看看|检查一下|看一下)?(?:你)?(?:最近|刚才|新)?(?:整理出|整理|提取出|发现)?(?:了|的)?(?:哪些|有没有|有什么|有哪些)?(?:新的|待确认的|还没确认的)?(?:记忆候选|候选记忆|记忆建议|偏好建议|待确认记忆)', text):
        return 'suggestions', '', ''
    if re.fullmatch(r'(?:我(?:之前|刚才)?(?:说错|记错|弄错)了[，, ]*)?(?:我想|我要)?(?:把|将)?(?:我|我的)?(?:那个|这个|刚才的|之前的|那条|这条)?(?:偏好|记忆|习惯|称呼)(?:记错了|改掉|改一下|改一改|需要修改|不对了?)|(?:修改|更正|调整|改一下)(?:一下)?(?:我的|之前的|刚才的|那条|这条)?(?:记忆|偏好|习惯|称呼)', text):
        return 'edit', '称呼' if '称呼' in text else '', ''
    if re.fullmatch(r'(?:以后|今后)?(?:只在|仅在)(?:当前|这个|本)项目(?:里|中|下)?(?:才)?(?:这样|这么)(?:做|写|处理|回答|回复)', text):
        return 'project_rule', '', ''
    if match := re.fullmatch(r'(?:删除|删掉|清除)(?:我的)?((?:这条|个人|长期)?记忆(?:\s*[#＃]?\s*\d+)?|第\d+条记忆)', text):
        return 'delete', match[1] if re.search(r'\d', match[1]) else '', ''
    if match := re.fullmatch(r'把(?:我的)?((?:这条|个人|长期)?记忆(?:\s*[#＃]?\s*\d+)?)\s*(?:删掉|删除|忘掉|清除)', text):
        return 'delete', match[1] if re.search(r'\d', match[1]) else '', ''
    if match := re.fullmatch(r'(?:忘掉|忘记|停用|别再使用|不要再使用)(?:我的|关于)?(.{1,100})', text):
        target = match[1].strip()
        deleting = text.startswith(('忘掉', '忘记'))
        if deleting or re.search('记忆|偏好|习惯|称呼', target):
            target = re.sub(r'的(?:记忆|偏好|习惯)$', '', target).strip()
            if target in ('这条记忆', '这件事', '那个', '这个', '这条偏好', '那条记忆', '刚才那条', '那件事'):
                target = ''
            return 'delete' if deleting else 'forget', target, ''
    if match := re.fullmatch(r'(?:把|将)(?:我的)?(.{1,80}?)(?:改为|改成|更新为)(.{1,1600})', text):
        if re.search('记忆|偏好|习惯|称呼|昵称|叫法', match[1]):
            return 'correct', match[1].strip(), match[2].strip()
    if text in ('这条记忆是怎么来的', '这条记忆哪来的', '查看记忆来源'):
        return 'source', '', ''
    if re.fullmatch(r'(?:你)?(?:以前|之前|原来)(?:都)?(?:怎么称呼我|叫我什么|喊我什么)(?:的|来着)?', text):
        return 'archive', '称呼', ''
    if match := re.fullmatch(r'(?:查看|看看|找找|查一下|我想看看)(?:我的)?(?:已经|已)?(停用|过期|失效|归档|以前|之前)(?:了)?的(?:个人)?(?:记忆|偏好|习惯)(?:里)?(?:关于(.{1,60})的记录)?', text):
        return 'archive', match[2] or '', match[1]
    if match := re.fullmatch(r'(?:我有|我的)?哪些(?:记忆|偏好|习惯)(?:已经|已)?(停用|失效)了', text):
        return 'archive', '', match[1]
    if re.fullmatch(r'(?:(?:打开|开启|启用|设置)(?:本机|本地)?(?:每天|每日)?自动备份|(?:以后)?(?:每天|每日)(?:都)?(?:自动)?备份(?:一下)?(?:我的)?(?:数据|记忆|聊天记录)?)', text):
        return 'backup_on', '', ''
    if re.fullmatch(r'(?:关闭|停用|停止|取消)(?:本机|本地)?(?:每天|每日)?自动备份|(?:以后)?(?:不要|别)(?:再)?自动备份了?', text):
        return 'backup_off', '', ''
    if re.fullmatch(r'(?:看看|查看|查一下)?自动备份(?:开了吗|开启了吗|状态|情况|在哪里|占了多少空间)?', text):
        return 'storage', '', ''
    if re.fullmatch(r'(?:查看|看看|查一下)?(?:本机|本地|我的|Outpost)?(?:数据存储|备份状态|存储空间|'
                    r'(?:上次|最近|这次|刚才|最后一次)?(?:的)?备份(?:为什么失败了?|失败了?怎么办|怎么失败了?|成功了吗|成功了没)|'
                    r'(?:上次|最近|最后一次)(?:的)?备份(?:成功了吗|成功了没|成功没|是什么时候|时间|情况)|'
                    r'(?:数据|记忆)?(?:能|可以)恢复到什么时候|(?:磁盘|硬盘)?还剩多少空间|(?:数据|记忆|微信图片|附件|缓存|索引|知识库|备份)?(?:占了?|占用)(?:多少|多大)空间)', text, re.I):
        return 'storage', '', ''
    if re.fullmatch(r'(?:检查一下|检查|看看|查看|查一下)?(?:本机|本地)?(?:记忆存储|数据库|记忆库)(?:是否正常|正常吗|有没有问题|健康状况|状态|占用多少空间|占了多少空间)', text):
        return 'storage', '', ''
    if re.fullmatch(r'(?:以后|今后|下次)(?:都)?(?:不要再?|别再?|不用再?)(?:这样|这么)(?:做|回答|说话|说|回复|叫我|称呼我|排版)?了?', text):
        return 'recent_stop', '', ''
    if match := re.fullmatch(r'(?:我的|我)?(.{1,32}?)(?:以前|之前|原来)(?:用的|设置的)?(?:是|用)?(?:什么|哪个|哪种)[，,？? ]*(?:那)?现在(?:又是|用的|是|用)?(?:什么|哪个|哪种|呢)?', text):
        return 'compare_versions', match[1], ''
    if match := re.fullmatch(r'(?:看看|查看|查一下|我想看看)(?:我的)?(?:关于)?(.{1,32}?)(?:的)?(?:偏好变化|偏好修改记录|记忆变化)', text):
        return 'compare_versions', match[1], ''
    if text in ('查看记忆历史', '查看记忆修改历史', '看看记忆怎么改过'):
        return 'history', '', ''
    if match := re.fullmatch(r'(?:查看|看看)?(?:个人)?记忆\s*[#＃]?\s*(\d+)\s*(?:的)?(?:来源|是怎么来的|哪来的)', text):
        return 'source', match[1], ''
    if match := re.fullmatch(r'(?:查看|看看)?(?:个人)?记忆\s*[#＃]?\s*(\d+)\s*(?:的)?(?:历史|修改记录|怎么改过|详情|使用次数|用过几次|用了几次)', text):
        return 'history', match[1], ''


def candidates(rows, target, *, browsing=False):
    if browsing and (matches := history_matches(rows, target)) is not None:
        return matches
    number = re.fullmatch(r'(?:第|(?:个人|长期)?记忆)?\s*[#＃]?\s*(\d+)(?:条记忆)?', target)
    if number:
        return [r for r in rows if str(r['id']) == number[1]]
    if target in ('称呼', '昵称', '叫法'):
        return [r for r in rows if re.search(r'称呼|昵称|叫法|叫我|喊我|称我', r['value'])]
    return [r for r in rows if target in r['value'] or target == r['key']]
