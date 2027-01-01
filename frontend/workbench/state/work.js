'use strict';
// One in-flight snapshot per visible owner. Fingerprints are equality keys, not version numbers.
class WorkStore {
  constructor(request, changed) {
    this.request=request;
    this.changed=changed;
    this.tasks=new Map();
    this.turns=new Map();
    this.epoch=0;
  }
  select(space,id) {
    const key=`${space}:${id}`;
    if(this.key===key) return false;
    this.controller?.abort();
    this.controller=new AbortController();
    this.epoch++;
    this.key=key; this.space=space; this.owner=id;
    this.tasks.clear(); this.order=[]; this.notices=null; this.suggestions=[]; this.usage=null;
    this.error=null; this.loading=false; this.again=false; this.usageSeq=0;
    this.watermark=null;this.paging=false;this.ready=false;this.highlight=null;
    this.observedReceipt=0;this.checkedReceipt=0;
    if(id !== null && id !== undefined && id !== '') {this.initial=this.refresh(); this.readUsage();}
    return true;
  }
  async readUsage() {
    if(this.owner === null || this.owner === undefined || this.owner === '') return;
    const epoch=this.epoch, seq=++this.usageSeq;
    const path=this.space==='daily'?'main-conversation':'proactive-chat/session';
    try {
      const data=await this.request(`/${path}/${this.owner}/usage`,null,this.controller.signal);
      if(epoch!==this.epoch || seq!==this.usageSeq || data.session_id!==this.owner) return;
      this.usage=data;
    } catch {
      if(epoch!==this.epoch || seq!==this.usageSeq) return;
      this.usage=null;
    }
    this.changed('usage');
  }
  // A snapshot already in flight when a receipt appears cannot prove absence.
  // Only a successful request started after observation can settle that gap.
  observeReceipt(id) {
    if(this.space!=='daily'||!Number.isSafeInteger(id)||id<=this.observedReceipt)return;
    this.observedReceipt=id;
    void this.refresh();
  }
  pendingReceipt(id) {
    return !this.error&&id>this.checkedReceipt&&id<=this.observedReceipt;
  }
  async refresh() {
    if(this.space!=='daily'||this.owner === null || this.owner === undefined || this.owner === '') return;
    if(this.loading) {this.again=true;return;}
    const epoch=this.epoch, receipt=this.observedReceipt;
    this.loading=true;
    try {
      const limit=256, path=`/main-conversation/${this.owner}/work-snapshot`;
      const page=async(offset,cursor,watermark)=>{
        // Hints are local to the expected page. Moved rows without a hint are returned in full.
        const ids=this.error?[]:this.order.slice(Math.max(0,offset-16),offset+limit+16);
        const known=Object.fromEntries(ids.map(id=>[id,this.tasks.get(id).revision]));
        const body={limit,known};
        if(watermark)body.watermark=watermark;
        if(cursor)Object.assign(body,{before_updated_at:cursor.updated_at,before_task_id:cursor.task_id});
        const result=await this.request(path,body,this.controller.signal);
        if(epoch!==this.epoch)return null;
        if(result.version!==1||result.session_id!==this.owner||result.scope&&result.scope!=='global')throw Error('任务归属待核对');
        return result;
      };
      let data,next;
      for(let attempt=0;attempt<2;attempt++) {
        data=await page(0,null,!attempt&&!this.error&&this.watermark);
        if(!data)return;
        if(data.unchanged){
          if(!this.watermark||data.watermark!==this.watermark||this.error||attempt)throw Error('任务版本待核对');
          if(receipt!==this.checkedReceipt){this.checkedReceipt=receipt;this.changed('tasks');}
          return;
        }
        next=new Map();
        const order=[],cursors=new Set();
        let part=data,modified=false;
        while(!part.reset){
          if(part.watermark!==data.watermark||part.unchanged)throw Error('任务版本待核对');
          const delta=new Map(part.changed.map(row=>[row.id,{...row,received:performance.now()}]));
          modified ||= delta.size>0;
          for(const id of part.order){
            const row=delta.get(id)||(!this.error&&this.tasks.get(id));
            if(!row||next.has(id))throw Error('任务列表待核对');
            next.set(id,row);order.push(id);
          }
          if(!part.has_more)break;
          const cursor=part.next_before;
          if(!data.watermark||!cursor||!part.order.length||cursor.task_id!==part.order.at(-1)||cursors.has(cursor.task_id))throw Error('任务分页待核对');
          cursors.add(cursor.task_id);
          // First paint can show recent work, but absence is not final until the last page.
          if(!this.ready){
            this.tasks=new Map(next);this.order=order.slice();this.notices=data.notices;
            this.ready=true;this.paging=true;this.changed('tasks');
            if(epoch!==this.epoch)return;
          }
          part=await page(order.length,cursor,data.watermark);
          if(!part)return;
        }
        if(!part.reset){data={...data,order,modified};break;}
        if(attempt)throw Error('任务列表有更新');
      }
      this.watermark=data.watermark||null;
      const dirty=receipt!==this.checkedReceipt || !this.ready || this.error || this.paging || data.modified || next.size!==this.tasks.size ||
        data.order.some((id,i)=>this.order[i]!==id) ||
        JSON.stringify(data.notices)!==JSON.stringify(this.notices) ||
        JSON.stringify(data.suggestions)!==JSON.stringify(this.suggestions);
      if(this.ready) {
        const watermark=this.notices?.items?.[0]?.id||0;
        const latest=data.notices?.items?.find(i=>i.session_id===this.owner&&i.status==='completed'&&!i.read_at&&i.accessible);
        this.highlight=latest&&(latest.id>watermark||latest.id===this.highlight)?latest.id:null;
      }
      if(this.error)this.readUsage();
      this.tasks=next; this.order=data.order; this.notices=data.notices; this.suggestions=Array.isArray(data.suggestions)?data.suggestions:[];
      this.checkedReceipt=receipt;
      this.error=null; this.paging=false; this.ready=true;
      if(dirty) this.changed('tasks');
    } catch(error) {
      if(epoch!==this.epoch) return;
      this.watermark=null;this.paging=false;
      this.error=error.name==='AbortError'?'读取工作超时，连接恢复后会自动核对。':'暂时无法读取工作状态，稍后自动重试。';
      this.changed('offline');
    } finally {
      if(epoch===this.epoch) {
        this.loading=false;
        if(this.again) {this.again=false;void this.refresh();}
      }
    }
  }
}
function workDuration(value) {
  if(!Number.isFinite(value)) return '未记录';
  const seconds=Math.max(0,Math.floor(value));
  return seconds<60 ? `${seconds} 秒` : seconds<3600 ? `${Math.floor(seconds/60)} 分 ${seconds%60} 秒` : `${Math.floor(seconds/3600)} 小时 ${Math.floor(seconds/60)%60} 分`;
}
function workTokens(usage) {
  const n=usage?.reported_tokens;
  return n==null ? (usage?.token_status==='pending'?'统计中':'未上报') : `${n.toLocaleString('zh-CN')} Token${usage.tokens==null?'（部分）':''}`;
}
const phaseNames={queued:'排队',executing:'执行',approval:'等授权',waiting:'等处理',paused:'暂停',dependency:'等前置',idle:'间隔',unknown:'未标记'};
function workClock(task,compact=false) {
  const clock=task.timing;
  if(!clock) return '';
  const phase=clock.phase==='finished'?'executing':clock.phase;
  const seconds=clock.seconds[phase];
  if(seconds==null) return '';
  const delta=clock.phase==='finished'?0:(performance.now()-task.received)/1000;
  if(compact){
    const duration=Math.floor(Math.max(0,seconds+delta));
    const parts=[Math.floor(duration/60)%60,duration%60];
    if(duration>=3600)parts.unshift(Math.floor(duration/3600));
    return parts.map(n=>String(n).padStart(2,'0')).join(':');
  }
  return `${phaseNames[phase]} ${workDuration(seconds+delta)}`;
}
function workTotals(rows,now=performance.now()) {
  const unique=[...new Map(rows.map(t=>[t.id,t])).values()];
  const starts=unique.map(t=>Date.parse(t.created_at));
  const ends=unique.map((t,i)=>starts[i]+1000*t.timing?.elapsed_seconds+(t.timing?.phase==='finished'?0:now-t.received));
  const known=unique.filter(t=>t.usage?.reported_tokens!=null);
  const reported=known.length?known.reduce((sum,t)=>sum+t.usage.reported_tokens,0):null;
  return {elapsed:(Math.max(...ends)-Math.min(...starts))/1000,reported_tokens:reported,
    tokens:unique.every(t=>t.usage?.tokens!=null)?reported:null,
    completed:unique.filter(t=>t.status==='completed').length,count:unique.length};
}

function contextSnapshot(usage,catalog) {
  const view=usage?.context_view;
  const selected=catalog?.models?.find(item=>item.alias===catalog.current) || catalog?.models?.[0];
  const name=catalog?.name || selected?.model;
  if(!name)return null;
  if(!view) {
    const capacity=Number(catalog?.context ?? selected?.context);
    if(!Number.isSafeInteger(capacity)||capacity<=0)return null;
    return {model:name,capacity,input_tokens:0,utf8_bytes:0,components:{},observed_at:null,percent:0,empty:true};
  }
  if(!(view.model===name||view.model?.endsWith('/'+name)))return null;
  const used=view.input_tokens, capacity=view.capacity;
  const measurable=Number.isSafeInteger(used)&&used>=0&&Number.isSafeInteger(capacity)&&capacity>0&&used<=capacity;
  return {...view,percent:measurable?Math.round(1000*used/capacity)/10:null};
}
// The runtime keeps a live task running while it waits for an execution slot.
const deferredQuestion=task=>task.status==='blocked'&&task.block_reason==='question_deferred';
const workQuestion=task=>task.status==='blocked'&&['user_input_required','question_deferred'].includes(task.block_reason||task.attempts?.at(-1)?.reason);
const requirementLabel=task=>deferredQuestion(task)?'继续回答':workQuestion(task)?'回答问题':'补充要求';
const workPhases={
  deferred:['最近更新','已暂停'],cancelled:['最近更新','已取消'],
  queued:['排队中','排队中'],dependency:['排队中','等待前置工作'],approval:['等你处理','等待授权'],
  waiting:['等你处理','等待处理'],paused:['等你处理','已暂停'],blocked:['等你处理','需要处理'],
  awaiting_user:['等你处理','等待确认'],failed:['异常','执行失败'],interrupted:['异常','执行中断'],
  context_limit:['异常','上下文已达上限'],output_limit:['异常','模型输出已达上限'],
  iteration_limit:['异常','已达到执行上限'],running:['进行中','正在处理'],executing:['进行中','执行中'],
  pending:['排队中','排队中'],scheduled:['排队中','等待计划时间'],
  stopped:['异常','执行受阻'],undelivered:['异常','本次未交付'],rejected:['异常','已拒绝授权 · 未重试'],authorization:['等你处理','等你授权'],input_required:['等你处理','等待补充信息']
};
function workActivity(task) {
  const phase=task.timing?.phase;
  const blockReason=task.block_reason||task.attempts?.at(-1)?.reason;
  const key=task.initial_authorization&&task.status==='blocked'?'authorization':
    deferredQuestion(task)?'deferred':workQuestion(task)?'input_required':task.authorization_rejected?'rejected':
    task.status==='blocked'&&blockReason==='file_delivery_missing'?'undelivered':
    task.status==='blocked'&&blockReason?'stopped':
    task.status==='running'&&workPhases[phase]?phase:task.status;
  const [group,label]=workPhases[key]||['最近更新',null];
  const reason=key==='queued'?task.wait_reason||'等待开始执行':
    key==='dependency'?'等待前置工作交付':
    group==='异常'&&key!=='rejected'
      ? task.failure_reason_text || '本轮执行未正常完成，请打开任务详情核对。'
      : null;
  const progress={correct:'正在核对读取位置',replan:'正在调整读取方式',ask:'正在核对缺失材料',
    tool_correct:'正在修正工具参数',tool_replan:'正在调整执行方式',backoff:'暂时无法连接，等待重试'}[task.tool_recovery];
  const outcome={verify:'操作结果待核实',stop:'已停止重复尝试',corrected:'已重新读取原文件',
    read_progress:'已读到部分原文件',sibling_read:'已读取同目录的其他文件',
    resumed:'已重新读取原文件并交付',replanned:'原文件未读到，已查阅同目录资料',
    partially_recovered:'仅部分原文件恢复读取'}[task.tool_recovery];
  const recovery=outcome||(group==='进行中'?progress:progress&&'本轮曾调整执行方式');
  return {group,label:group==='进行中'&&progress?progress:label,reason,recovery,outcome};
}
function workGroups(tasks) {
  const buckets=new Map(['等你处理','异常','进行中','排队中','最近更新'].map(label=>[label,[]]));
  for(const task of tasks)buckets.get(workActivity(task).group).push(task);
  return buckets;
}

// Keep each task as the navigation unit, even when matching a single file.
const tuckedTasks=new Map();
function boardRows(tasks,owner) {
  return tasks.filter(task=>!task.restricted).map(task=>{
    const activity=workActivity(task);
    const group=task.status==='paused'||deferredQuestion(task)?'已暂停':activity.group==='最近更新'?'已结束':activity.group;
    const canTuck=['等你处理','异常'].includes(group);
    const key=`${owner}:${task.id}`;
    const artifacts=[...(task.artifacts||[])].sort((a,b)=>Number(a.kind==='runtime_response')-Number(b.kind==='runtime_response'));
    // A local hide/restore redraws the same rows without fetching a new snapshot.
    return {task,activity,group,artifacts,key,canTuck,
      get tucked(){return canTuck&&Boolean(task.revision)&&tuckedTasks.get(key)===task.revision;}
    };
  });
}
function boardSuggestions(records,suggestions) {
  const hidden=new Set(records.filter(row=>row.tucked).map(row=>String(row.task.id)));
  return suggestions.filter(item=>!(item.task_ids||[]).some(id=>hidden.has(String(id))));
}
function visibleBoardRows(rows,filter,query) {
  const needle=query.trim().toLowerCase();
  return rows.filter(({group,artifacts,tucked,task})=>{
    const names=filter==='有回复'?[]:artifacts.map(a=>a.name);
    if(needle&&![task.title,task.project,task.summary,...names].join(' ').toLowerCase().includes(needle))return false;
    if(filter==='概览')return Boolean(needle)||(!tucked&&group!=='等你处理');
    if(filter==='全部')return true;
    if(filter==='已收起')return tucked;
    if(tucked)return false;
    if(filter==='已完成')return task.status==='completed';
    if(filter==='已取消')return task.status==='cancelled';
    if(filter==='有文件')return artifacts.some(a=>a.kind!=='runtime_response');
    if(filter==='有回复')return artifacts.some(a=>a.kind==='runtime_response');
    return group===filter;
  });
}
function datedGroups(items,timestamp,now=new Date()) {
  const yesterday=new Date(now.getFullYear(),now.getMonth(),now.getDate()-1);
  const groups=new Map();
  for(const item of items) {
    const date=new Date(timestampValue(timestamp(item)));
    const valid=Number.isFinite(date.getTime());
    const day=!valid?'时间待核实':date.toDateString()===now.toDateString()?'今天':
      date.toDateString()===yesterday.toDateString()?'昨天':date.toLocaleDateString('zh-CN',{dateStyle:'long'});
    const time=valid?date.toTimeString().slice(0,5):'';
    if(!groups.has(day))groups.set(day,[]);
    groups.get(day).push({item,time});
  }
  return groups;
}
function noticeGroups(items,filter,now) {
  const visible=items.filter(item=>{
    if(filter==='未读')return !item.read_at;
    if(filter==='需关注')return ['等你处理','异常'].includes(workActivity(item).group);
    return true;
  });
  return datedGroups(visible,item=>item.created_at,now);
}
function receiptReplies(task,message) {
  const ref=message.blocks[0];
  if(!task||task.restricted||ref.task_id!==task.id)return [];
  if(task.latest_receipt!==message.id)return message.blocks.slice(1).filter(a=>
    a.type==='artifact'&&a.task_id===task.id&&a.revision===ref.revision&&a.artifact_id);
  return task.artifacts.filter(a=>a.kind==='runtime_response'&&a.revision===ref.revision);
}
