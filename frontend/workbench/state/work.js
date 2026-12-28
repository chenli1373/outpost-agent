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
    this.tasks.clear(); this.order=[]; this.notices=null; this.usage=null;
    this.error=null; this.loading=false; this.again=false; this.usageSeq=0;
    this.ready=false;this.highlight=null;
    if(id) {this.initial=this.refresh(); this.readUsage();}
    return true;
  }
  async readUsage() {
    if(!this.owner) return;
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
  async refresh() {
    if(this.space!=='daily'||!this.owner) return;
    if(this.loading) {this.again=true;return;}
    const epoch=this.epoch;
    this.loading=true;
    try {
      const known=this.error?{}:Object.fromEntries(this.order.slice(0,4096).map(id=>[id,this.tasks.get(id).revision]));
      const data=await this.request(`/main-conversation/${this.owner}/work-snapshot`,{known},this.controller.signal);
      if(epoch!==this.epoch) return;
      if(data.version!==1 || data.session_id!==this.owner) throw Error('任务归属待核对');
      const next=new Map(this.tasks), visible=new Set(data.order);
      for(const row of data.changed) next.set(row.id,{...row,received:performance.now()});
      for(const id of next.keys()) if(!visible.has(id)) next.delete(id);
      if(data.order.some(id=>!next.has(id))) {this.tasks.clear();this.order=[];throw Error('正在重新核对任务');}
      const dirty=!this.ready || this.error || data.changed.length || next.size!==this.tasks.size ||
        data.order.some((id,i)=>this.order[i]!==id) ||
        JSON.stringify(data.notices)!==JSON.stringify(this.notices);
      if(this.ready) {
        const watermark=this.notices?.items?.[0]?.id||0;
        const latest=data.notices?.items?.find(i=>i.session_id===this.owner&&i.status==='completed'&&!i.read_at&&i.accessible);
        this.highlight=latest&&(latest.id>watermark||latest.id===this.highlight)?latest.id:null;
      }
      if(this.error)this.readUsage();
      this.tasks=next; this.order=data.order; this.notices=data.notices;
      this.error=null; this.ready=true;
      if(dirty) this.changed('tasks');
    } catch(error) {
      if(epoch!==this.epoch) return;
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
  return n==null ? (usage?.token_status==='pending'?'统计中':'未上报') : `${n.toLocaleString()} Token${usage.tokens==null?'（部分）':''}`;
}
const phaseNames={queued:'排队',executing:'执行',approval:'等授权',waiting:'等处理',paused:'暂停',dependency:'等前置',idle:'间隔',unknown:'未标记'};
function workClock(task) {
  const clock=task.timing;
  if(!clock) return '';
  const phase=clock.phase==='finished'?'executing':clock.phase;
  const seconds=clock.seconds[phase];
  if(seconds==null) return '';
  const delta=clock.phase==='finished'?0:(performance.now()-task.received)/1000;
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
  const view=usage?.context_view, name=catalog?.name;
  if(!view||!name||!(view.model===name||view.model?.endsWith('/'+name)))return null;
  const used=view.input_tokens, capacity=view.capacity;
  const measurable=Number.isSafeInteger(used)&&used>=0&&Number.isSafeInteger(capacity)&&capacity>0&&used<=capacity;
  return {...view,percent:measurable?Math.round(1000*used/capacity)/10:null};
}
// The runtime keeps a live task running while it waits for an execution slot.
const workPhases={
  queued:['排队中','排队中'],dependency:['排队中','等待前置工作'],approval:['等你处理','等待授权'],
  waiting:['等你处理','等待处理'],paused:['等你处理','已暂停'],blocked:['等你处理','需要处理'],
  awaiting_user:['等你处理','等待确认'],failed:['异常','执行失败'],interrupted:['异常','执行中断'],
  iteration_limit:['异常','已达到执行上限'],running:['进行中','正在处理'],executing:['进行中','执行中'],
  pending:['排队中','排队中'],scheduled:['排队中','等待计划时间'],
  rejected:['异常','已拒绝授权 · 未重试'],authorization:['等你处理','等你授权']
};
function workActivity(task) {
  const phase=task.timing?.phase;
  const key=task.initial_authorization?'authorization':task.authorization_rejected?'rejected':
    task.status==='running'&&workPhases[phase]?phase:task.status;
  const [group,label]=workPhases[key]||['最近更新',null];
  const reason=key==='queued'?task.wait_reason||'等待开始执行':key==='dependency'?'等待前置工作交付':null;
  return {group,label,reason};
}
function workGroups(tasks) {
  const buckets=new Map(['等你处理','异常','进行中','排队中','最近更新'].map(label=>[label,[]]));
  for(const task of tasks)buckets.get(workActivity(task).group).push(task);
  return buckets;
}

// A single task may deliver a reply and several files. Filter the assets, not
// just the parent: a file-only view must never open the accompanying reply.
function resultGroups(tasks,kind='全部',query='') {
  const needle=query.trim().toLowerCase();
  const groups=[];
  for(const task of tasks) {
    if(task.restricted)continue;
    const assets=(task.artifacts||[]).filter(asset=>{
      const type=asset.kind==='runtime_response'?'回复':'文件';
      return (kind==='全部'||type===kind)&&[task.title,task.project,asset.name].join(' ').toLowerCase().includes(needle);
    });
    if(!assets.length)continue;
    const created=Math.max(...assets.map(a=>Date.parse(a.created_at)||0));
    assets.sort((a,b)=>Number(a.kind==='runtime_response')-Number(b.kind==='runtime_response'));
    groups.push({task,assets,created});
  }
  return groups.sort((a,b)=>b.created-a.created);
}

function noticeGroups(items,filter,now=new Date()) {
  const yesterday=new Date(now.getFullYear(),now.getMonth(),now.getDate()-1);
  const groups=new Map();
  for(const item of items) {
    const {group}=workActivity(item);
    const attention=['等你处理','异常'].includes(group);
    if((filter==='未读'&&item.read_at)||(filter==='需关注'&&!attention))continue;
    const date=new Date(timestampValue(item.created_at));
    const valid=Number.isFinite(date.getTime());
    const day=!valid?'时间待核实':date.toDateString()===now.toDateString()?'今天':
      date.toDateString()===yesterday.toDateString()?'昨天':date.toLocaleDateString('zh-CN',{dateStyle:'long'});
    const time=valid?date.toTimeString().slice(0,5):'';
    const tone=attention?'warn':['completed','succeeded'].includes(item.status)?'ok':'queued';
    if(!groups.has(day))groups.set(day,[]);
    groups.get(day).push({item,time,tone});
  }
  return groups;
}
function receiptReplies(task,message) {
  const ref=message.blocks[0];
  if(!task||task.restricted||ref.task_id!==task.id)return [];
  if(task.latest_receipt!==message.id)return message.blocks.slice(1).filter(a=>
    a.type==='artifact'&&a.task_id===task.id&&a.revision===ref.revision&&a.artifact_id);
  return task.artifacts.filter(a=>a.kind==='runtime_response'&&a.revision===ref.revision);
}
