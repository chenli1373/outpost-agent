'use strict';
async function workRequest(path,body,signal) {
  const request=new AbortController();
  const cancel=()=>request.abort();
  const timer=setTimeout(cancel,15000);
  signal.addEventListener('abort',cancel,{once:true});
  try {return await desktopRequest(path,body,request.signal);}
  finally {clearTimeout(timer);signal.removeEventListener('abort',cancel);}
}
const workStore=new WorkStore(workRequest,kind=>{
  sessionStatusBar();
  if(kind==='usage') return;
  const follow=feed.scrollHeight-feed.scrollTop-feed.clientHeight<60;
  updateTaskCards();
  refreshWorkPanel();
  if(follow)scrollToLatest();
});
const editDrafts=new Map();
const workURL=id=>`/main-conversation/${workStore.owner}/tasks/${id}`;
function updateWorkSpace() {
  if(!desktop) return;
  const changed=workStore.select(area,current.id);
  if(changed) {
    replyObserver?.disconnect();
    document.body.dataset.space=area;
    if(area==='daily')workTab=current.workView?.tab||'动态';
    for(const draft of editDrafts.values())draft.open=false;
    $('#usageBox').hidden=true;
    $('#workIsland').replaceChildren();
    if(opened==='工作环境' && area==='daily') show('工作环境',false);
  }
  const last=current.messages.at(-1)?.id;
  if(!changed && workStore.last!==last && !busy) {workStore.readUsage();workStore.refresh();}
  workStore.last=last;
  sessionStatusBar();
}
function usageRow(host,label,usage) {
  const row=element(host,'div','','usage-line');
  element(row,'span',label);
  element(row,'strong',workTokens(usage));
  if(usage)element(row,'small',`${usage.attempted_dispatches} 次调用`);
}
const barFields={time:'耗时',tokens:'Token',context:'上下文'};
const barPreferences={daily:'standard',proactive:'compact',reduceMotion:false,metrics:true,time:true,tokens:true,context:true};
function contextDetails(box,view) {
  const heading=element(box,'div','','context-heading');
  element(heading,'strong',view.empty?'当前上下文额度':'上轮上下文');
  if(!view){element(box,'p','当前模型暂无可核实的快照。');return;}
  const row=(host,label,value,unit)=>{
    const line=element(host,'div','','usage-line');
    element(line,'span',label);
    element(line,'strong',`${value.toLocaleString('zh-CN')} ${unit}`);
  };
  if(view.percent!=null) {
    element(heading,'strong',`${view.percent}%`);
    const track=element(box,'div','','context-track');
    element(track,'div').style.width=`${view.percent}%`;
    row(box,'已用（含缓存）',view.input_tokens,'Token');
    row(box,'剩余（含输出预留）',view.capacity-view.input_tokens,'Token');
  } else element(box,'small','未单独上报本次输入，无法计算占比。');
  row(box,'窗口容量',view.capacity,'Token');
  const labels={system_bytes:'系统指令',user_bytes:'用户消息与上下文',assistant_text_bytes:'助手消息',assistant_thinking_bytes:'思考',assistant_tool_calls_bytes:'工具调用',tool_result_bytes:'工具结果',other_bytes:'其他',framing_bytes:'结构'};
  const parts=Object.entries(labels).filter(([key])=>view.components?.[key]>0);
  if(parts.length) {
    const details=element(box,'details','','context-parts');
    const summary=element(details,'summary','请求构成');
    element(summary,'span',`${view.utf8_bytes.toLocaleString('zh-CN')} 字节`);
    for(const [key,label] of parts)row(details,label,view.components[key],'字节');
  } else row(box,'请求大小',view.utf8_bytes,'字节');
  const meta=element(box,'small','','context-meta');
  element(meta,'span',view.model.split('/').at(-1)).title=view.model;
  element(meta,'span',view.empty?'尚未调用模型':shortTime(view.observed_at));
}
function setReducedMotion(enabled) {
  barPreferences.reduceMotion=enabled;
  document.body.toggleAttribute('data-reduce-motion',enabled);
}
function statusPreferences(host) {
  const motion=element(host,'label','','motion-option');
  const toggle=element(motion,'input');toggle.type='checkbox';toggle.checked=barPreferences.reduceMotion;
  toggle.onchange=()=>{setReducedMotion(toggle.checked);saveDesktop();};motion.append(' 减少动态效果');
  const box=element(host,'section','','detail-card');
  element(box,'strong',area==='proactive'?'聊天状态栏':'总会话状态栏');
  const choices=element(box,'div','','button-row');
  const save=()=>{
    saveDesktop();
    for(const choice of choices.children)choice.setAttribute('aria-pressed',String(choice.value===barPreferences[area]));
    sessionStatusBar();
  };
  for(const [key,text] of Object.entries({standard:'标准',compact:'精简',errors:'仅异常'})) {
    const choice=button(choices,text,()=>{barPreferences[area]=key;save();});
    choice.value=key;choice.setAttribute('aria-pressed',String(key===barPreferences[area]));
  }
  const fields=element(box,'div','','button-row');
  for(const [key,text] of Object.entries(barFields)) {
    const label=element(fields,'label'),input=element(label,'input');input.type='checkbox';input.checked=barPreferences[key];
    input.onchange=()=>{barPreferences[key]=input.checked;save();};label.append(' '+text);
  }
  if(area==='daily') {
    const label=element(box,'label');const input=element(label,'input');input.type='checkbox';input.checked=barPreferences.metrics;
    input.onchange=()=>{barPreferences.metrics=input.checked;save();};label.append(' 显示任务卡指标');
  }
}
function sessionStatusBar() {
  const bar=$('#sessionBar');
  if(!bar || !desktop) return;
  bar.dataset.density=barPreferences[area]||'standard';
  document.body.classList.toggle('hide-task-metrics',!barPreferences.metrics);
  const usage=workStore.usage, start=workStore.turns.get(area);
  const failure=area==='daily'&&(['offline','stale'].includes(connectionState)||!!workStore.error);
  const state=failure?(workStore.error?'工作状态待核对':'连接待恢复'):busy?`${area==='daily'&&!activeRequestId?'读取会话':'处理中'} · ${workDuration((performance.now()-start)/1000)}`:'就绪';
  bar.hidden=bar.dataset.density==='errors'&&!failure;
  bar.dataset.tone=failure?'warn':busy?'active':'ok';
  const lastTime=usage?.latest?.elapsed_call_seconds;
  $('#sessionPulse').textContent=state+(barPreferences.time&&bar.dataset.density==='standard'&&!busy&&!failure&&lastTime!=null?` · 上轮调用 ${workDuration(lastTime)}`:'');
  const sessionUsage=usage?.session || (usage ? {reported_tokens:0,tokens:0,attempted_dispatches:0} : null);
  $('#usageButton').textContent=`本会话 ${workTokens(sessionUsage)}`;
  const view=contextSnapshot(usage,current.catalog);
  const gauge=$('#contextButton');
  gauge.hidden=!barPreferences.context;$('#usageButton').hidden=!barPreferences.tokens;
  gauge.textContent=view?.percent!=null?`${view.empty?'上下文额度':'上轮上下文'} ${view.percent}%`:'上下文';
  gauge.style.setProperty('--used',`${view?.percent??0}%`);
  const box=$('#usageBox');
  if(box.hidden)return;
  if(box.dataset.mode==='contextButton') {
    const key=JSON.stringify([workStore.key,view]);
    if(box.contextKey===key)return;
    box.contextKey=key;box.replaceChildren();contextDetails(box,view);return;
  }
  box.contextKey=null;box.replaceChildren();
  element(box,'strong',area==='proactive'?'主动聊天 · 用量':'总会话 · 前台用量');
  usageRow(box,'上轮',usage?.latest);usageRow(box,'本会话',sessionUsage);usageRow(box,'本会话今日',usage?.today);
  const breakdown=usage?.latest?.token_breakdown;
  for(const [key,label] of Object.entries({input:'输入',output:'输出',cache_read:'缓存命中',cache_write:'缓存写入',reasoning:'推理'})) {
    const item=breakdown?.[key];
    if(item?.tokens!=null)element(box,'small',`${label} ${item.tokens.toLocaleString()}${item.status==='partial'?'（部分）':''}`);
  }
  if(usage?.latest?.elapsed_call_seconds!=null)element(box,'small',`上轮调用耗时 ${workDuration(usage.latest.elapsed_call_seconds)}`);
  const global=usage?.global_today;
  if(area==='daily'&&global) {
    usageRow(box,'今日全局',global.total);
    for(const [role,title] of Object.entries({main:'总会话',worker:'后台工作',companion:'主动聊天',system:'系统服务'})) {
      const record=global.roles[role];
      if(record?.attempted_dispatches)usageRow(box,title,record);
    }
  }
}
function restoreBarPreferences(saved) {
  if(!saved)return;
  setReducedMotion(saved.reduceMotion===true);
  for(const scope of ['daily','proactive'])if(['standard','compact','errors'].includes(saved[scope]))barPreferences[scope]=saved[scope];
  for(const field of ['metrics',...Object.keys(barFields)])barPreferences[field]=saved[field]!==false;
}
function initWorkUI() {
  const box=$('#usageBox');
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape'&&!box.hidden){e.stopImmediatePropagation();box.hidden=true;document.getElementById(box.dataset.mode)?.focus();}
  },true);
  const toggle=e=>{
    const mode=e.currentTarget.id;
    box.hidden=!box.hidden&&box.dataset.mode===mode;box.dataset.mode=mode;
    box.contextKey=null;sessionStatusBar();box.scrollTop=0;
    if(!box.hidden)workStore.readUsage();
  };
  $('#usageButton').onclick=toggle;$('#contextButton').onclick=toggle;
  document.addEventListener('pointerdown',e=>{if(!e.target.closest('#sessionBar,#usageBox'))box.hidden=true;});
  setInterval(()=>{
    if(document.hidden)return;
    if(busy && box.hidden)sessionStatusBar();
    for(const row of thread.querySelectorAll('.work-confirmation[data-expires]')) {
      if(Date.now()>=Number(row.dataset.expires))row.expire();
    }
    if(!workStore.error)thread.querySelectorAll('.group-stats').forEach(paintGroup);
    for(const node of document.querySelectorAll('[data-work-clock]')) {
      const task=workStore.tasks.get(Number(node.dataset.workClock));
      if(task && !workStore.error && task.timing?.phase!=='finished')node.textContent=workClock(task);
    }
  },1000);
  setInterval(()=>{if(!document.hidden)workStore.refresh();},2500);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){workStore.refresh();workStore.readUsage();}});
}
function workConfirmation(host,message,block) {
  readReply(element(host,'div','','message-text'),block.preview);
  const actions=element(host,'div','','work-confirmation');
  const status=element(actions,'small');
  status.setAttribute('role','status');
  const expiry=Date.parse(block.expires_at.replace(' ','T')+'Z');
  const expired=()=>!Number.isFinite(expiry)||Date.now()>=expiry;
  const unavailable='预览已失效，请重新核对任务。';
  if(block.state!=='active'||!block.items.length||expired()) {
    status.textContent=block.state==='consumed'?'这次确认已处理。':unavailable;
    return;
  }
  actions.dataset.expires=expiry;
  actions.expire=()=>{delete actions.dataset.expires;actions.replaceChildren(status);status.textContent=unavailable;};
  status.textContent=block.items.length>1?'尚未执行 · 请选择一项确认':'尚未执行';
  for(const task of block.items) {
    const pick=button(actions,'',async()=>{
      if(!actions.isConnected||current?.id!==message.session_id||area!=='daily')return;
      if(busy){status.textContent='请等当前回复结束后再确认。';return;}
      const epoch=workStore.epoch;
      actions.querySelectorAll('button').forEach(node=>node.disabled=true);
      if(expired()){actions.expire();return;}
      delete actions.dataset.expires;
      status.textContent='正在核对任务…';
      try {
        await desktopRequest('/runtime/work-progress/confirm',{
          session_id:message.session_id,message_id:message.id,action:block.action,task_id:task,confirmed:true
        },AbortSignal.timeout(30000));
        status.textContent='已处理，正在更新进度。';
      } catch(error) {
        status.textContent=error.name==='Error'&&error.message?error.message:'结果尚未核实，请查看最新进度，不要重复提交。';
      } finally {
        if(epoch===workStore.epoch){workStore.refresh();pollConversation();}
      }
    },'secondary');
    pick.dataset.targetId=task;
    pick.dataset.label=`确认${block.label}`;
    if(block.items.length>1)pick.dataset.label+=` #${task}`;
    pick.textContent=pick.dataset.label;
  }
}
function workMessage(host,message) {
  if(!desktop || area!=='daily' || message.blocks_version!==1 || message.session_id!==current.id)return false;
  const block=message.blocks?.[0];
  if(block?.type==='task_confirmation'&&block.receipt===message.id&&message.source==='reply'&&Array.isArray(block.items)) {
    workConfirmation(host,message,block);
    return true;
  }
  if(block?.type==='task_lookup'&&Array.isArray(block.items)&&block.items.length) {
    const group=element(host,'section','','lookup-results');group.items=block.items;
    paintLookup(group);
    const original=element(host,'details','','lookup-source');element(original,'summary','查看原始查询记录');
    readReply(element(original,'div','','message-text'),message.content);
    return true;
  }
  if(block?.type==='task_choice') {
    const card=element(host,'section','','work-card');
    element(card,'strong','要继续哪项工作？');
    element(card,'small','确认前不会修改任何任务');
    for(const option of block.items) {
      const pick=button(card,'',async()=>{
        const epoch=workStore.epoch;
        card.querySelectorAll('button').forEach(el=>el.disabled=true);
        try {
          const response=await desktopRequest(`${workURL(option.task_id)}/choice`,{receipt:block.receipt,request_id:crypto.randomUUID()});
          if(epoch!==workStore.epoch)return;
          if(response.work_task?.started===false)throw Error(response.work_task.message);
          workStore.refresh();pollConversation();
        } catch(e) {if(card.isConnected)element(card,'p',e.message||'请重新核对目标');}
      },'work-option');
      element(pick,'strong',workStore.tasks.get(option.task_id)?.title||option.title);
      element(pick,'small',`${option.project} · ${states[option.status]||'待核对'} · ${shortTime(option.updated_at)}`);
    }
    return true;
  }
  if(block?.type!=='task')return false;
  const card=element(host,'section','','work-card');
  card.dataset.task=block.task_id;card.receipt=message;
  paintTaskCard(card);
  return true;
}
function paintLookup(group) {
  const mark=JSON.stringify([workStore.ready,workStore.error,...group.items.map(i=>workStore.tasks.get(i.task_id)?.revision)]);
  if(group.dataset.mark===mark)return;
  group.dataset.mark=mark;group.replaceChildren();
  for(const item of group.items) {
    const task=workStore.tasks.get(item.task_id);
    const row=element(group,'div','','lookup-result');
    if(!task||task.restricted||workStore.error) {
      element(row,'strong',workStore.error?'工作状态待核对':!workStore.ready?'正在核对工作…':task?.permission_state==='expired'?'授权已到期，无法查看成果':'原工作暂不可用');continue;
    }
    const changed=item.revision!==task.result_revision;
    element(row,'strong',`${task.title} · ${states[item.status]||'状态待核对'}`);
    // 查询展示当时的原因。同版重试也可能失败，不能借用当前任务的错误。
    if(item.failure_reason_text) {
      const label=['blocked','awaiting_user','paused'].includes(item.status)?'受阻原因':'失败原因';
      element(row,'div',`${label}：${item.failure_reason_text}`);
    }
    if(changed)button(row,'结果有更新，查看要求历史',()=>workDetail(task,'history'));
    else for(const asset of task.artifacts)button(row,`${asset.name||'查看回复'}　↗`,()=>workArtifact(task,asset),'work-output');
    button(row,'查看当前进度',()=>workDetail(task));
  }
}
let replyObserver;
function observeReplies() {
  replyObserver??=new IntersectionObserver(entries=>{
    for(const {target,isIntersecting} of entries) {
      if(!isIntersecting||!target.isConnected||!target.pending)continue;
      replyObserver.unobserve(target);
      target.pending();
    }
  },{root:feed,rootMargin:'320px 0px'});
  replyObserver.disconnect();
  for(const node of thread.querySelectorAll('.work-reply'))if(node.pending)replyObserver.observe(node);
}
// Keep the focused receipt in place as earlier replies grow above it.
function paintReply(node,render) {
  const anchor=document.activeElement?.closest('.work-card[data-task]');
  const track=anchor&&thread.contains(anchor)&&(node.compareDocumentPosition(anchor)&Node.DOCUMENT_POSITION_FOLLOWING);
  const top=track&&anchor.getBoundingClientRect().top;
  node.replaceChildren();render();
  if(track)feed.scrollTop+=anchor.getBoundingClientRect().top-top;
}
function renderReceiptReplies(card,task) {
  const host=card.parentElement;
  for(const node of host.querySelectorAll('.work-reply'))node.remove();
  if(workStore.error)return;
  const epoch=workStore.epoch;
  for(const asset of receiptReplies(task,card.receipt)) {
    const node=element(host,'div','','work-reply');
    const load=async()=>{
      node.pending=null;paintReply(node,()=>element(node,'small','正在读取回复…'));
      const valid=()=>node.isConnected&&epoch===workStore.epoch&&!workStore.error;
      try {
        const {content}=await readActivity(`/${task.id}/${asset.artifact_id||asset.id}`);
        if(!valid())return;
        if(typeof content!=='string'||!content.trim())throw Error();
        paintReply(node,()=>{
          readReply(element(node,'div','','message-text'),content);
          copyText(element(node,'div','','message-actions'),content,'复制回复');
        });
      } catch {
        if(!valid())return;
        paintReply(node,()=>button(node,'回复暂不可用，点击重试',load));
      }
    };
    node.pending=load;
  }
}
function updateTaskCards() {
  for(const pick of thread.querySelectorAll('.work-confirmation button[data-target-id]')) {
    const task=workStore.tasks.get(Number(pick.dataset.targetId));
    const title=task&&!task.restricted&&task.title;
    const text=title?`${pick.dataset.label} · ${title}`:pick.dataset.label;
    if(pick.textContent!==text)pick.textContent=text;
  }
  for(const node of thread.querySelectorAll('.lookup-results'))paintLookup(node);
  for(const node of thread.querySelectorAll('.work-card[data-task]'))paintTaskCard(node);
  observeReplies();
  taskGroups();
  for(const notice of workStore.notices?.items||[]) {
    if(notice.session_id!==current.id)continue;
    const article=messageNodes.get(notice.id)?.article;
    if(!article)continue;
    const available=messageNodes.get(notice.receipt)?.article.querySelector('[data-task]');
    // 原卡可能已滚出视野；失败通知是本次执行的独立回复，不随原卡折叠。
    const failure=notice.accessible&&notice.failure_reason_text;
    article.hidden=!!available&&!failure;
    if(failure) {
      article.replaceChildren();
      const reply=element(article,'div','','message-text');
      element(reply,'div',`「${notice.title||'后台任务'}」未完成`);
      const cause=element(reply,'div');
      element(cause,'strong','失败原因：');
      element(cause,'span',failure);
      button(element(article,'div','','message-actions'),'查看任务详情',()=>openNotice(notice));
    } else if(!available) {
      article.replaceChildren();
      const task=workStore.tasks.get(notice.task_id);
      if(task&&!task.restricted)button(article,`${notice.title||task.title} · ${states[notice.status]||'进展更新'}　›`,()=>openNotice(notice),'work-output');
      else element(article,'small','工作状态已变更');
    }
  }
}
const deliveryTypes=new Map([
  ['md markdown','MD','Markdown 文档'],['txt','TXT','文本文档'],['pdf','PDF','PDF 文档','red'],
  ['doc docx','DOC','Word 文档'],['xls xlsx','XLS','Excel 工作簿','green'],['csv','CSV','CSV 表格','green'],
  ['ppt pptx','PPT','演示文稿','red'],['jpg jpeg png gif webp','IMG','图片'],['zip','ZIP','压缩包'],
  ['py js ts css html json sql sh','</>','代码文件']
].flatMap(([extensions,...info])=>extensions.split(' ').map(ext=>[ext,info])));
function deliveryInfo(asset) {
  const ext=asset.name?.match(/\.([^.]+)$/)?.[1].toLowerCase();
  const kinds={runtime_response:['TXT','回复快照'],runtime_script_bundle:['ZIP','脚本压缩包'],runtime_edit_snapshot:['DIFF','修改快照']};
  const [icon,type,color]=kinds[asset.kind]||deliveryTypes.get(ext)||['FILE','文件'];
  return {icon,type,color,name:asset.name||type,preview:asset.kind==='runtime_response'||
    (asset.kind==='runtime_file'&&!['PDF','DOC','XLS','PPT','IMG','ZIP'].includes(icon))};
}
function deliveryIcon(row,icon,color) {
  const mark=element(row,'span','','receipt-document');mark.setAttribute('aria-hidden','true');
  if(color)mark.dataset.color=color;
  element(mark,'span',icon);
}
function receiptDeliveries(card,task,assets) {
  const list=element(card,'div','','receipt-files');
  for(const [index,asset] of assets.entries()) {
    const {icon,type,color,name,preview}=deliveryInfo(asset);
    const row=button(list,'',()=>preview?workArtifact(task,asset):detail(task),'receipt-file');
    row.hidden=index>=3;
    deliveryIcon(row,icon,color);
    const copy=element(row,'span','','receipt-name');element(copy,'strong',name);
    const version=asset.revision!==task.desired_revision?`旧结果 · 第 ${asset.revision} 版要求`:asset.version>1?`v${asset.version}`:'';
    element(copy,'span',[type,version].filter(Boolean).join(' · '));
    element(row,'span',preview?'预览':'交付记录','receipt-link');
  }
  if(assets.length>3){
    const more=button(list,`查看全部 ${assets.length} 项成果`,()=>{
      for(const row of list.children)row.hidden=false;
      more.remove();list.children[3].focus();
    },'receipt-link');
  }
}
function paintTaskCard(card) {
  const message=card.receipt,[ref]=message.blocks;
  const task=workStore.tasks.get(ref.task_id);
  const mark=[task?.revision,workStore.ready,workStore.error].join(':');
  if(card.dataset.mark===mark)return;
  const editing=card.querySelector('.requirement-edit');
  if(editing && task&&!task.restricted && task.latest_receipt===message.id) {
    for(const child of [...card.children])if(child!==editing)child.remove();
  } else card.replaceChildren();
  const wasLive=card.dataset.phase==='live';
  card.classList.remove('settled','previous','just-delivered');
  delete card.dataset.phase;delete card.dataset.tone;card.removeAttribute('aria-label');
  card.dataset.mark=mark;
  renderReceiptReplies(card,task);
  if(!task||task.restricted){
    element(card,'strong',task?.permission_state==='expired'?'授权已到期，无法查看成果':workStore.ready?'原工作暂不可用':ref.title||'正在读取工作');
    if(workStore.error) button(card,'重新连接',()=>workStore.refresh());
    return;
  }
  if(workStore.error){element(card,'strong','工作状态待核对');button(card,'重新连接',()=>workStore.refresh());return;}
  if(task.latest_receipt!==message.id) {
    card.classList.add('previous');
    button(card,`${task.title} · 第 ${ref.revision} 版要求`,()=>workDetail(task,'history'));
    return;
  }
  const activity=workActivity(task);
  const needsInput=task.status==='blocked'&&(task.block_reason||task.attempts?.at(-1)?.reason)==='user_input_required';
  const pending=task.desired_revision>1 && task.desired_revision>task.applied_revision && ['running','completed'].includes(task.status);
  const hasInitialAuthorization=task.initial_authorization&&task.status==='blocked';
  const settled=task.status==='completed'&&!pending&&!hasInitialAuthorization;
  const label=pending&&activity.group==='进行中'?'要求待采用':(activity.label||states[task.status]||'待核对');
  const name=task.title||ref.title||'工作任务';
  const assets=(task.artifacts||[]).filter(a=>a.kind!=='runtime_response'||a.revision!==ref.revision);
  const single=settled&&assets.length===1&&assets[0].kind==='runtime_file'&&assets[0].revision===task.desired_revision&&assets[0].name;
  card.dataset.tone=settled?'ok':({'等你处理':'warn','异常':'error','进行中':'active','排队中':'active'})[activity.group]||'quiet';
  card.dataset.phase=settled?'done':task.status==='running'?'live':'other';
  card.classList.toggle('settled',settled);card.classList.toggle('just-delivered',wasLive&&settled);
  card.setAttribute('aria-label',`${name}，${label}`);
  const heading=element(card,'div','','work-heading');
  const badge=element(heading,'span','','receipt-status');
  const icon=element(badge,'span',settled?'✓':card.dataset.tone==='error'?'!':'','receipt-symbol');
  icon.setAttribute('aria-hidden','true');element(badge,'span',label);
  const details=button(heading,'任务详情',()=>workDetail(task),'receipt-details');details.title=name;
  if(!single)element(card,'strong',name,'receipt-title');
  const steps=task.steps||[],done=steps.filter(s=>['completed','succeeded'].includes(s.status)).length;
  const active=steps.find(s=>s.status==='running');
  if(activity.reason)element(card,'p',activity.reason);
  else if(needsInput&&task.pending_question)readReply(element(card,'div','','work-question message-text'),task.pending_question);
  else if(active && activity.group==='进行中')element(card,'p',active.title);
  if(task.depends_on?.length) {
    const sources=task.depends_on.map(id=>workStore.tasks.get(id)?.title).filter(Boolean);
    if(sources.length)element(card,'small',`前置工作：${sources.join('、')}`);
  }
  if(steps.length>1&&!settled) {
    const rail=element(card,'div','','stage-rail');rail.title=`完成 ${done} / ${steps.length} 步`;
    for(const s of steps){const dot=element(rail,'span');dot.dataset.stage=s.status;dot.title=s.title;}
  }
  const status=element(card,'div','','work-meta');
  if(steps.length>1&&task.status==='running')element(status,'span',`已完成 ${done} / ${steps.length} 步`);
  if(task.applied_revision&&task.desired_revision>1)element(status,'span',`已采用第 ${task.applied_revision} 版`);
  if(pending)element(status,'span',`第 ${task.desired_revision} 版尚未生效`);
  if(hasInitialAuthorization)button(card,'核对授权',()=>workDetail(task,'approval'),'primary');
  if(assets.length)receiptDeliveries(card,task,assets);
  const footer=element(card,'div','','receipt-footer');
  const metrics=button(footer,'',()=>workDetail(task,'usage'),'work-metrics');
  if(task.timing)element(metrics,'span',workClock(task)).dataset.workClock=task.id;
  element(metrics,'span',workTokens(task.usage));
  if(task.tool_calls)element(metrics,'span',`${task.tool_calls} 次工具调用`);
  metrics.title='查看耗时与用量明细';
  const actions=element(footer,'div','','button-row');
  if(!settled||task.desired_revision>1)button(actions,'要求历史',()=>workDetail(task,'history'),'receipt-details');
  if(!hasInitialAuthorization&&(['completed','running'].includes(task.status)||needsInput)) {
    if(task.can_edit_requirements) button(actions,needsInput?'补充信息':'补充要求',()=>requirementEditor(card,task),'receipt-link receipt-update');
    else if(task.source_session_id&&task.source_session_id!==current.id) {
      button(actions,'回来源会话补充',async()=>{
        if(busyFor('daily')) return;
        await switchMainSession(task.source_session_id);
      },'receipt-link receipt-update');
    }
  }
  const draft=editDrafts.get(`${current.id}:${task.id}`);
  if(draft?.open && !draft.node.isConnected)card.append(draft.node);
}
async function requirementEditor(card,task) {
  const key=`${current.id}:${task.id}`, prior=editDrafts.get(key);
  if(prior?.open&&prior.node.isConnected){prior.node.querySelector('textarea')?.focus();return;}
  const node=element(card,'section','','requirement-edit');
  const draft={node,open:true};editDrafts.set(key,draft);
  const url=`${workURL(task.id)}/requirements`,epoch=workStore.epoch;
  const hint=element(node,'small','正在核对当前要求…');
  const close=()=>{draft.open=false;node.remove();};
  const toolbar=element(node,'div','','requirement-toolbar');
  const collapse=button(toolbar,'收起',close);
  try {
    const data=await desktopRequest(url,null,AbortSignal.timeout(10000));
    if(epoch!==workStore.epoch || !draft.open){close();return;}
    if(!data.edit_base)throw Error('当前无法修改，请先处理任务待办。');
    const applied=data.requirements.filter(row=>row.applied_at);
    const latest=applied.at(-1)||data.requirements[0];
    hint.textContent=`原始要求 · ${data.requirements[0].text}`;
    if(applied.length>1)for(const item of applied.slice(1))element(node,'small',`第 ${item.revision} 版 · ${item.text}`);
    if(latest.revision!==data.edit_base.revision)element(node,'small',`已收到第 ${data.edit_base.revision} 版，仍在等待采用。`);
    const mode=element(toolbar,'fieldset','','requirement-mode');
    mode.setAttribute('aria-label','修改方式');toolbar.append(collapse);
    const group=crypto.randomUUID();
    draft.mode=prior?.mode||'replace';
    for(const [key,name] of [['replace','替换当前要求'],['append','追加要求']]) {
      const label=element(mode,'label');
      const choice=element(label,'input');choice.type='radio';choice.name=group;choice.value=key;
      choice.checked=key===draft.mode;
      element(label,'span',name);
    }
    const input=element(node,'textarea');input.rows=4;input.setAttribute('aria-label','任务要求');
    const impact=element(node,'small');
    const values=prior?.values||{replace:latest.text,append:''};draft.values=values;
    if(prior?.base && prior.base!==data.edit_base.revision)element(node,'small','要求已有更新，请对照上方记录核实草稿。');
    draft.base=data.edit_base.revision;
    const select=()=>{
      input.value=values[draft.mode];input.placeholder=draft.mode==='replace'?'填写修改后的要求':'填写新增要求';
      impact.textContent=(draft.mode==='replace'?'冲突处以本次为准，其余保留。':'在本轮完成后追加处理。')+' 已发出的操作不会撤销。材料范围变更请在总会话另行确认。';
    };
    input.oninput=()=>{values[draft.mode]=input.value;draft.request=null;};
    mode.onchange=event=>{draft.mode=event.target.value;draft.request=null;select();};
    node.insertBefore(toolbar,input);select();
    requestAnimationFrame(()=>revealInlineEditor(node,input));
    const feedback=element(node,'small');
    const submit=button(node,'提交修改',async()=>{
      if(!input.value.trim()||epoch!==workStore.epoch)return;
      draft.request??=crypto.randomUUID();
      input.disabled=mode.disabled=submit.disabled=true;
      feedback.textContent='正在提交，等待核对…';
      try {
        const response=await desktopRequest(url,{request_id:draft.request,base:data.edit_base,mode:draft.mode,prompt:input.value});
        if(response.work_task?.started===false)throw Error(response.work_task.message);
        close();if(editDrafts.get(key)===draft)editDrafts.delete(key);
        if(epoch!==workStore.epoch)return;
        element(card,'small',response.work_task?.queued?'已排队，尚未生效':'已接收，等待确认采用');
        workStore.refresh();pollConversation();
      } catch(e) {
        feedback.textContent=e.message||'提交结果待核对，请查看要求历史。';
        input.disabled=mode.disabled=submit.disabled=false;
      }
    },'primary');
  } catch(e){hint.textContent=e.message||'暂时无法读取要求';}
}
// Group by the persisted user message, never by title, directory or arrival order.
function taskGroups() {
  const groups=new Map();
  for(const node of thread.querySelectorAll('.work-card[data-task]')) {
    const task=workStore.tasks.get(Number(node.dataset.task));
    const origin=node.receipt.blocks[0].origin;
    if(!origin||!task||task.restricted||node.receipt.id!==task.latest_receipt)continue;
    if(!groups.has(origin))groups.set(origin,[]);
    groups.get(origin).push({task,node});
  }
  const used=new Set();
  for(const rows of groups.values()) {
    if(rows.length<2)continue;
    const first=rows[0].node;
    let summary=first.parentElement.querySelector('.group-stats');
    if(!summary){summary=document.createElement('div');summary.className='group-stats';first.before(summary);}
    summary.tasks=rows.map(r=>r.task);paintGroup(summary);used.add(summary);
    for(const {node} of rows) {const article=node.closest('article');article.classList.add('group-member');used.add(article);}
  }
  for(const node of thread.querySelectorAll('.group-stats,.group-member')) {
    if(!used.has(node)){if(node.matches('article'))node.classList.remove('group-member');else node.remove();}
  }
}
function paintGroup(node) {
  const totals=workTotals(node.tasks);
  const time=Number.isFinite(totals.elapsed)?` · 历时 ${workDuration(totals.elapsed)}`:'';
  const label=`共同交办　${totals.completed} / ${totals.count} 项完成${time} · ${workTokens(totals)}`;
  if(node.textContent!==label)node.textContent=label;
}
