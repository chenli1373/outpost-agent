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
    closeRequirement(false);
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
    const timeline=panel.querySelector('.task-timeline');
    if(timeline?.choiceIds)timeline.syncChoices();
    for(const timer of thread.querySelectorAll('.turn-time'))timer.tick();
    for(const row of thread.querySelectorAll('.work-confirmation[data-expires]')) {
      if(Date.now()>=Number(row.dataset.expires))row.expire();
    }
    if(!workStore.error)thread.querySelectorAll('.group-stats').forEach(paintGroup);
    for(const node of document.querySelectorAll('[data-work-clock]')) {
      const task=workStore.tasks.get(Number(node.dataset.workClock));
      if(!task || workStore.error || task.timing?.phase==='finished')continue;
      const value=workClock(task,node.matches('.board-row time'));
      if(value && value!==node.textContent)node.textContent=value;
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
    group.receiptId=message.id;
    if(block.items.some(item=>!workStore.tasks.has(item.task_id)))workStore.observeReceipt(message.id);
    paintLookup(group);
    const original=element(host,'details','','lookup-source');element(original,'summary','查看原始查询记录');
    readReply(element(original,'div','','message-text'),message.content);
    return true;
  }
  if(taskChoice(message)) {
    // A deferred choice needs a way back, not a second list in the transcript.
    button(host,'继续选择任务',()=>openTaskChoice(message),'choice-return');
    return true;
  }
  if(block?.type!=='task')return false;
  const card=element(host,'section','','work-card');
  card.dataset.task=block.task_id;card.receipt=message;
  const known=workStore.tasks.get(block.task_id);
  if(!known||known.latest_receipt<message.id)workStore.observeReceipt(message.id);
  paintTaskCard(card);
  return true;
}
function paintLookup(group) {
  const pending=workStore.pendingReceipt(group.receiptId);
  const mark=JSON.stringify([pending,workStore.ready,workStore.error,...group.items.map(i=>workStore.tasks.get(i.task_id)?.revision)]);
  if(group.dataset.mark===mark)return;
  group.dataset.mark=mark;group.replaceChildren();
  // 只汇总本次查询里仍可见的历史状态，不用今天的重试结果改写当时的结论。
  const labels={...states,blocked:'受阻',context_limit:'上下文已满',output_limit:'输出未完'};
  const lookupLabel=item=>item.needs_input?'等待补充':labels[item.status]||'状态待核对';
  const counts=new Map();
  if(!workStore.error&&group.items.length>1) {
    for(const item of group.items) {
      const task=workStore.tasks.get(item.task_id);
      if(!task||task.restricted)continue;
      const label=lookupLabel(item);
      counts.set(label,(counts.get(label)||0)+1);
    }
    if(counts.size) {
      const summary=Array.from(counts,([label,n])=>`${n} 项${label}`).join('，');
      element(group,'p',`${summary}。`,'lookup-summary');
    }
  }
  for(const item of group.items) {
    const task=workStore.tasks.get(item.task_id);
    const row=element(group,'div','','lookup-result');
    if(!task||task.restricted||workStore.error) {
      element(row,'strong',workStore.error?'工作状态待核对':!workStore.ready||(!task&&pending)?'正在核对工作…':task?.permission_state==='expired'?'授权已到期，无法查看成果':'原工作暂不可用');continue;
    }
    const changed=item.revision!==task.result_revision;
    const done=['completed','succeeded'].includes(item.status);
    const waiting=item.needs_input||item.status==='awaiting_user';
    const tone=done?'done':waiting?'waiting':item.failure_reason_text?'failed':'neutral';
    const open=button(row,'',()=>workDetail(task),`lookup-open ${tone}`);
    open.title='查看当前进度';
    const symbol=done?'completed':waiting?'等你处理':item.failure_reason_text?'异常':'排队中';
    navIcon(open,boardIcons[symbol]);
    element(open,'strong',task.title);
    element(open,'span',lookupLabel(item),'lookup-state');
    navIcon(open,'M9 6l6 6-6 6');
    // 查询展示当时的原因。同版重试也可能失败，不能借用当前任务的错误。
    if(item.failure_reason_text)readReply(element(row,'div','','task-failure message-text'),item.failure_reason_text);
    if(changed)button(row,'结果有更新，查看要求历史',()=>workDetail(task,'history'),'lookup-history');
    else if(task.artifacts.length) {
      const links=element(row,'div','','lookup-links');
      for(const asset of task.artifacts) {
        const link=button(links,'',()=>workArtifact(task,asset),'lookup-asset');
        navIcon(link,asset.name?'M6 2h8l5 5v15H6zM14 2v6h5M9 12h7M9 16h5':'M4 4h16v13H9l-5 4zM8 9h8M8 13h5');
        element(link,'span',asset.name||'查看回复');
      }
    }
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
function resultPresentation(task,message) {
  if(!task||task.restricted||workStore.error)return null;
  const view=task.latest_receipt===message.id?task.presentation:message.blocks[0].presentation;
  return view?.receipt===message.id?view:null;
}
function renderReceiptReplies(card,task) {
  const host=card.parentElement;
  for(const node of host.querySelectorAll('.work-reply'))node.remove();
  if(workStore.error)return;
  const epoch=workStore.epoch;
  const view=resultPresentation(task,card.receipt);
  for(const asset of receiptReplies(task,card.receipt)) {
    const current=view?.artifact===(asset.artifact_id||asset.id)?view:null;
    if(current?.state==='card')continue;
    const node=element(host,'div','','work-reply');
    const show=content=>paintReply(node,()=>{
      readReply(element(node,'div','','message-text'),content);
      copyText(element(node,'div','','message-actions'),content,'复制回复');
    });
    if(current?.state==='pending') {
      element(node,'small','正在整理回复…').setAttribute('role','status');
      continue;
    }
    if(current?.state==='ready'&&current.reply){show(current.reply);continue;}
    const load=async()=>{
      node.pending=null;paintReply(node,()=>element(node,'small','正在读取回复…'));
      const valid=()=>node.isConnected&&epoch===workStore.epoch&&!workStore.error;
      try {
        const {content}=await readActivity(`/${task.id}/${asset.artifact_id||asset.id}`);
        if(!valid())return;
        if(typeof content!=='string'||!content.trim())throw Error();
        show(content);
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
  syncQuestionSheet();
  panel.querySelector('.task-timeline')?.syncChoices?.();
  annotateFollowups();
  observeReplies();
  taskGroups();
  for(const notice of workStore.notices?.items||[]) {
    if(notice.session_id!==current.id)continue;
    const article=messageNodes.get(notice.id)?.article;
    if(!article)continue;
    const available=messageNodes.get(notice.receipt)?.article.querySelector(`.work-card[data-task="${notice.task_id}"]`);
    // 原卡可能已滚出视野；失败通知是本次执行的独立回复，不随原卡折叠。
    const failure=notice.accessible&&notice.failure_reason_text;
    const currentFailure=available?.parentElement.querySelector('.task-failure');
    article.hidden=!!available&&(!failure||currentFailure?.rawCause===failure);
    if(article.hidden)continue;
    if(failure) {
      article.replaceChildren();
      const reply=element(article,'div','','message-text');
      element(reply,'div',`「${notice.title||'后台任务'}」未完成`);
      readReply(element(reply,'div'),failure);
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
  const [icon,type,color]=(asset.name&&deliveryTypes.get(ext))||kinds[asset.kind]||['FILE','文件'];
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
    const row=task.restricted?element(list,'div','','receipt-file'):
      button(list,'',()=>preview?workArtifact(task,asset):detail(task),'receipt-file');
    row.hidden=index>=3;
    deliveryIcon(row,icon,color);
    const copy=element(row,'span','','receipt-name');element(copy,'strong',name);
    const version=asset.before_question?'补充前已保存':asset.revision!==task.desired_revision?`旧结果 · 第 ${asset.revision} 版要求`:asset.version>1?`v${asset.version}`:'';
    element(copy,'span',[type,version].filter(Boolean).join(' · '));
    if(!task.restricted)element(row,'span',preview?'预览':'交付记录','receipt-link');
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
  const syncing=workStore.pendingReceipt(message.id)&&(!task||(!task.restricted&&task.latest_receipt<message.id));
  const mark=[syncing,task?.revision,workStore.ready,workStore.error].join(':');
  if(card.dataset.mark===mark)return;
  const priorRun=card.parentElement.querySelector('.turn-run');
  const expanded=priorRun?.open;
  priorRun?.remove();
  card.parentElement.querySelector('.task-failure')?.remove();
  card.replaceChildren();
  card.closest('article').hidden=false;
  const wasLive=card.dataset.phase==='live';
  card.classList.remove('settled','previous','just-delivered');
  delete card.dataset.phase;delete card.dataset.tone;card.removeAttribute('aria-label');
  card.dataset.mark=mark;
  if(syncing){element(card,'strong','正在同步任务进度…');return;}
  renderReceiptReplies(card,task);
  const expired=task?.restricted&&task.permission_state==='expired'&&task.latest_receipt===message.id;
  if(!task||(task.restricted&&!expired)){
    element(card,'strong',workStore.error?'工作状态待核对':task?.permission_state==='expired'?'授权已到期，无法查看成果':workStore.ready?'原工作暂不可用':'正在读取工作');
    if(workStore.error) button(card,'重新连接',()=>workStore.refresh());
    return;
  }
  if(workStore.error){element(card,'strong','工作状态待核对');button(card,'重新连接',()=>workStore.refresh());return;}
  if(task.latest_receipt!==message.id) {
    card.classList.add('previous');
    const question=ref.question;
    button(card,task.title||'查看任务记录',()=>workDetail(task,'history'),'receipt-details');
    if(question)readReply(element(card,'div','','past-question message-text'),question.title||question.text);
    else if(!receiptReplies(task,message).length)card.closest('article').hidden=true;
    return;
  }
  const activity=workActivity(task);
  const needsInput=workQuestion(task);
  const pending=task.desired_revision>1 && task.desired_revision>task.applied_revision && ['running','completed'].includes(task.status);
  const hasInitialAuthorization=task.initial_authorization&&task.status==='blocked';
  const settled=task.status==='completed'&&!pending&&!hasInitialAuthorization;
  const label=pending&&activity.group==='进行中'?'要求待采用':(activity.label||states[task.status]||'待核对');
  const name=task.title||ref.title||'工作任务';
  // Older deliveries remain accessible in details, not as the result of a failed turn.
  const assets=expired?(ref.receipt_files||[]).map(name=>({name,kind:'runtime_file',revision:ref.revision})):
    (task.artifacts||[]).filter(a=>(a.kind!=='runtime_response'||a.revision!==ref.revision)&&
    (activity.group!=='异常'||a.revision===ref.revision));
  const single=settled&&assets.length===1&&assets[0].kind==='runtime_file'&&assets[0].revision===task.desired_revision&&assets[0].name;
  card.dataset.tone=settled?'ok':({'等你处理':'warn','异常':'error','进行中':'active','排队中':'active'})[activity.group]||'quiet';
  card.dataset.phase=settled?'done':task.status==='running'?'live':'other';
  card.classList.toggle('settled',settled);card.classList.toggle('just-delivered',wasLive&&settled);
  card.setAttribute('aria-label',`${name}，${label}`);
  const heading=element(card,'div','','work-heading');
  const badge=element(heading,'span','','receipt-status');
  const icon=element(badge,'span',settled?'✓':card.dataset.tone==='error'?'!':'','receipt-symbol');
  icon.setAttribute('aria-hidden','true');element(badge,'span',label);
  const inspect=tab=>{if(expired)run.open=!run.open;else workDetail(task,tab);};
  const details=button(heading,expired?'执行记录':'任务详情',()=>inspect('overview'),'receipt-details');details.title=name;
  if(!single)element(card,'strong',name,'receipt-title');
  const steps=task.steps||[],done=steps.filter(s=>['completed','succeeded'].includes(s.status)).length;
  const active=steps.find(s=>s.status==='running');
  const run=taskRun(card,task,activity,active);
  if(expanded)run.open=true;
  const blocked=task.status==='blocked'&&!needsInput&&!hasInitialAuthorization;
  // 过期后仍用原卡片，仅展示本会话已有回执；绝不请求受限成果或恢复执行权。
  const historyBody=expired&&!ref.card_only&&task.block_reason!=='cancelled'
    ?message.content.split('\n\n').slice(1).join('\n\n').split(/(?:^|\n\n)产物：\n- /u,1)[0]:null;
  const cause=expired?historyBody:
    (blocked||task.status==='awaiting_user'||task.block_reason==='cancelled_unverified')?task.failure_reason_text:
    activity.group==='异常'?activity.reason:null;
  if(cause) {
    const failure=element(card.parentElement,'div','','task-failure message-text');
    failure.rawCause=cause;
    card.after(failure);
    const view=resultPresentation(task,message);
    readReply(failure,view?.state==='ready'&&!view.artifact&&view.reply||cause);
  } else if(needsInput&&!task.can_edit_requirements)element(card,'p',task.question?.title||task.pending_question);
  else if(activity.reason&&activity.group!=='排队中')element(card,'p',activity.reason);
  if(task.depends_on?.length) {
    const sources=task.depends_on.map(id=>workStore.tasks.get(id)?.title).filter(Boolean);
    if(sources.length)element(card,'small',`前置工作：${sources.join('、')}`);
  }
  if(steps.length>1&&!settled&&activity.group!=='异常') {
    const rail=element(card,'div','','stage-rail');rail.title=`完成 ${done} / ${steps.length} 步`;
    for(const s of steps){const dot=element(rail,'span');dot.dataset.stage=s.status;dot.title=s.title;}
  }
  const status=element(card,'div','','work-meta');
  const skill=task.skill_route;
  if(skill?.alias){
    const note=element(status,'span',`${skill.explicit?'指定':'自动选用'} ${skill.alias}`);
    note.title=skill.reason||'';
  }
  if(steps.length>1&&task.status==='running')element(status,'span',`已完成 ${done} / ${steps.length} 步`);
  if(ref.queue_status==='draft')element(status,'span','补充未采用，已保留为草稿');
  if(hasInitialAuthorization)button(card,'核对授权',()=>workDetail(task,'approval'),'primary');
  if(task.partial_files?.length){
    element(card,'small','已保留部分文件 · 任务尚未完成');
    receiptDeliveries(card,task,task.partial_files);
  }
  if(assets.length)receiptDeliveries(card,task,assets);
  const footer=element(card,'div','','receipt-footer');
  const metrics=button(footer,'',()=>inspect('usage'),'work-metrics');
  element(metrics,'span',workTokens(task.usage));
  if(task.tool_calls)element(metrics,'span',`${task.tool_calls} 次工具调用`);
  metrics.title='查看耗时与用量明细';
  const actions=element(footer,'div','','button-row');
  if(expired){element(actions,'small','文件授权已到期');return;}
  if(!hasInitialAuthorization)requirementAction(actions,task,'receipt-link receipt-update');
  const operation={running:['cancel','停止任务'],failed:['retry','重新执行'],interrupted:['retry','重新执行']}[task.status];
  if(operation&&task.source_session_id===current.id){
    const [kind,text]=operation;
    const control=button(actions,text,async()=>{
      control.disabled=true;
      try{
        const data=await readActivity('/'+task.id);
        if(!control.isConnected)return;
        if(data.actions?.includes(kind)&&data.status===task.status)await lifecycle(task,kind);
        else workDetail(task);
      }catch{$('#notice').textContent='无法核对任务状态，请稍后再试。';}
      finally{control.disabled=false;workStore.refresh();}
    },'receipt-details');
  }
}

// Group by the persisted user message, never by title, directory or arrival order.
function taskGroups() {
  const groups=new Map();
  for(const node of thread.querySelectorAll('.work-card[data-task]')) {
    const task=workStore.tasks.get(Number(node.dataset.task));
    const origin=node.receipt.blocks[0].origin;
    if(!origin||!task||(task.restricted&&task.permission_state!=='expired')||node.receipt.id!==task.latest_receipt)continue;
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

// The foreground request and each dispatched job have independent clocks.
let traceUnavailable=false;
const toolLabels={read:'读取文件',write:'写入文件',edit:'编辑文件',bash:'执行命令',project_check:'检查项目',
  web_search:'搜索网络',web_fetch:'读取网页',manage_work:'管理任务',list_files:'浏览目录',grep:'搜索内容',find:'查找文件'};
function toolLabel(name){return toolLabels[name]||name||'调用工具';}
function clockText(seconds){
  const n=Math.max(0,Math.floor(seconds));
  return [Math.floor(n/60),n%60].map(value=>String(value).padStart(2,'0')).join(':');
}
function runLine(host,seconds){
  const run=element(host,'details','','turn-run');
  const line=element(run,'summary');
  run.label=element(line,'strong');
  const timer=element(line,'span','','turn-time');
  timer.tick=()=>{const value=seconds();timer.textContent=value==null?'':clockText(value);};
  timer.tick();
  run.action=element(line,'span','','turn-action');
  run.log=element(run,'div','','turn-log');
  return run;
}
function showOperations(run,title,action,rows,spinning){
  const key=JSON.stringify([title,action,rows,spinning]);
  if(key===run.key)return;
  run.key=key;run.label.textContent=title;run.action.textContent=action;
  run.classList.toggle('working',spinning);
  run.log.replaceChildren();
  for(const text of rows)element(run.log,'div',text);
  if(!rows.length)element(run.log,'div','暂无工具调用记录');
}
function taskRun(card,task,activity,step){
  const running=activity.group==='进行中';
  const queued=activity.group==='排队中';
  const run=runLine(card.parentElement,()=>{
    const clock=task.timing;
    if(!clock)return null;
    const phase=queued?clock.phase:'executing';
    const ticking=queued||(running&&clock.phase==='executing');
    return (clock.seconds[phase]||0)+(ticking?(performance.now()-task.received)/1000:0);
  });
  card.before(run);
  const tools=task.recent_tools||[];
  const active=tools.findLast(t=>t.status==='dispatched');
  const latest=tools.at(-1);
  const lastAction=latest?`最近调用：${toolLabel(latest.tool)}`:step?.title||'正在处理任务';
  const action=active?`正在${toolLabel(active.tool)}`:activity.recovery||lastAction;
  const labels={dispatched:'执行中',ok:'完成',failed:'失败',cancelled:'已取消'};
  const rows=tools.map(t=>`${toolLabel(t.tool)} (${t.tool}) · ${labels[t.status]||t.status}`);
  if(activity.recovery)rows.push(activity.recovery);
  const status=activity.label||states[task.status]||'已停止';
  const summary=queued?activity.reason:status;
  showOperations(run,running?'Working':queued?'等待执行':'已执行',running?action:summary,rows,running);
  if(task.restricted)element(run.log,'div',`${shortTime(task.created_at)} · ${workTokens(task.usage)} · 任务 #${task.id}`);
  else button(run.log,'查看任务记录',()=>workDetail(task,'technical'),'receipt-link');
  return run;
}
function traceRows(trace){
  return (trace?.operations||[]).filter(op=>op.kind!=='request'&&op.kind!=='dispatch').map(op=>{
    const tool=['tool','agent_tool'].includes(op.kind);
    const name=tool?op.summary?.split(' · ')[0]:null;
    return name?`${toolLabel(name)} · ${op.summary}`:op.summary||traceLabel(op.kind);
  });
}
function pendingRun(){
  const message=current.messages.at(-1);
  const host=element(thread,'article','','message assistant pending-turn');
  const run=runLine(host,()=>(performance.now()-message.started)/1000);
  run.refresh=()=>{
    const main=area==='daily';
    const trace=main?dailyTrace:null;
    const rows=traceRows(trace);
    const offline=main&&traceUnavailable;
    const sending=main&&!activeRequestId;
    const action=offline?'暂时无法读取进度':sending?'':rows.at(-1)||'等待回复';
    showOperations(run,offline?'正在核对状态':sending?'正在发送':'Working',action,rows,!offline);
  };
  run.refresh();
}
function refreshPendingRun(){thread.querySelector('.pending-turn .turn-run')?.refresh();}
function finishedRun(host,message){
  const run=runLine(host,()=>message.elapsed/1000);host.prepend(run);
  showOperations(run,'已执行','',traceRows(message.trace),false);
}

// Link answers only through persisted dispatch origins and adjacent revisions.
function annotateFollowups(){
  const previous=new Map(),annotations=new Map();
  for(const message of current.messages){
    const ref=message.blocks?.[0];
    if(ref?.type!=='task'||message.session_id!==current.id)continue;
    const task=workStore.tasks.get(ref.task_id);
    if(!task||task.restricted||workStore.error)continue;
    const prior=previous.get(task.id);previous.set(task.id,ref);
    if(!ref.origin||ref.revision<=1)continue;
    const question=prior?.revision===ref.revision-1?prior.question:null;
    const applied=task.applied_revision===ref.revision;
    const note=ref.queue_status==='draft'?'未采用':applied?'已采用':ref.queue_status==='queued'?'等待采用':'';
    const label=`${question?'回复':'补充给'} · ${task.title||'工作任务'}`;
    annotations.set(ref.origin,annotations.has(ref.origin)?{label:'补充给多个任务'}:{label,question,note});
  }
  for(const [id,{article,message}] of messageNodes){
    if(message.role!=='user')continue;
    const note=annotations.get(id);
    const key=JSON.stringify(note)||'';
    if((article.annotation||'')===key)continue;
    article.annotation=key;
    const bubble=article.querySelector('.message-text');
    bubble.removeAttribute('title');bubble.textContent=message.content;
    if(!note)continue;
    const match=/^(?:我选第)?([1-8])(?:项)?$/.exec(message.content.trim());
    const choice=match&&note.question?.choices?.[Number(match[1])-1];
    if(choice){bubble.textContent=choice.filter(Boolean).join(' · ');bubble.title=`原文：${message.content}`;}
    const quote=element(bubble,'span',note.label,'task-reference');
    bubble.prepend(quote);
    if(note.note)element(quote,'span',note.note);
  }
}
// Offer only fresh questions from this conversation. Never take over a draft
// or reopen a deferred question on the next snapshot refresh.
const offeredQuestions=new Set();
function questionKey(task){
  if(!task?.can_edit_requirements||!workQuestion(task)||
     task.source_session_id!==current.id||!task.pending_question)return null;
  return `${current.id}:${task.id}:${task.latest_receipt}:${task.desired_revision}`;
}
function syncQuestionSheet(){
  if(area!=='daily'||current.id!==workStore.owner||workStore.error)return;
  const active=requirementTarget;
  if(active?.choice&&!active.saving&&!current.messages.some(m=>m.id===active.choice&&taskChoice(m)))closeRequirement(false);
  if(active?.question&&!active.saving&&questionKey(workStore.tasks.get(active.id))!==active.question)closeRequirement(false);
  if(requirementTarget||busyFor('daily')||editor.value||attachments.length||attachmentBusy||document.hidden)return;
  const receipt=current.messages.findLast(m=>m.role==='user'||m.blocks?.[0]?.type==='task'||taskChoice(m));
  if(!receipt||receipt.role==='user')return;
  if(taskChoice(receipt)){
    if(!offeredQuestions.has(choiceKey(receipt)))openTaskChoice(receipt);
    return;
  }
  const task=workStore.tasks.get(receipt.blocks[0].task_id);
  const key=questionKey(task);
  if(key&&!deferredQuestion(task)&&task.latest_receipt===receipt.id&&!offeredQuestions.has(key))requirementEditor(task);
}
function taskChoice(message){
  const block=message.blocks?.[0];
  if(message.session_id!==current.id||message.blocks_version!==1||message.source!=='reply'||
     block?.type!=='task_choice'||block.receipt!==message.id||!Array.isArray(block.items)||!block.items.length)return null;
  const expiry=Date.parse(block.expires_at?.replace(' ','T')+'Z');
  return expiry>Date.now()?block:null;
}
const choiceKey=message=>`choice:${message.session_id}:${message.id}`;
function composerPanel(question){
  closeRequirement(false);clearPrediction();closeSuggestions();
  const composer=editor.closest('.composer');composer.classList.add('editing-task');
  const slot=element(composer,'div','',question?'question-slot':'task-slot');editor.before(slot);
  const node=element(slot,'section','',question?'task-composer question-sheet':'task-composer');
  const bar=element(node,'div','','task-target');
  return {slot,node,bar};
}
function openTaskChoice(message){
  if(area!=='daily'||current.id!==workStore.owner||requirementTarget?.saving||busyFor('daily'))return;
  const receipt=message.id,epoch=workStore.epoch;
  const latest=()=>current.messages.find(m=>m.id===receipt);
  const block=taskChoice(latest()||{});
  if(!block){pollConversation();return;}
  offeredQuestions.add(choiceKey(message));
  const {slot,node,bar}=composerPanel(true);
  const target=requirementTarget={node:slot,choice:receipt,submit:()=>{},saving:false};
  const valid=()=>target===requirementTarget&&workStore.epoch===epoch&&current.id===message.session_id&&area==='daily';
  const defer=()=>{if(valid()&&!target.saving)closeRequirement();};
  const article=messageNodes.get(receipt)?.article;
  article?.classList.add('choice-presented');
  target.onClose=()=>article?.classList.remove('choice-presented');
  element(bar,'strong','选择任务');
  button(bar,'稍后',defer).setAttribute('aria-label','稍后选择任务');
  node.onkeydown=e=>{if(!e.isComposing&&e.key==='Escape'){e.preventDefault();defer();}};
  const feedback=element(node,'div','','task-feedback');feedback.setAttribute('role','status');
  const requests=new Map();
  async function select(index){
    if(!valid()||target.saving||busyFor('daily'))return;
    const id=block.items[index].task_id;
    if(!taskChoice(latest()||{})?.items.some(item=>item.task_id===id)){
      feedback.textContent='候选已更新，请重新核对。';pollConversation();return;
    }
    target.saving=true;
    for(const pick of node.querySelectorAll('button'))pick.disabled=true;
    feedback.textContent='正在核对所选任务…';
    if(!requests.has(id))requests.set(id,crypto.randomUUID());
    try{
      const response=await desktopRequest(`${workURL(id)}/choice`,{receipt,request_id:requests.get(id)},AbortSignal.timeout(30000));
      if(!valid())return;
      if(response.work_task?.started===false&&response.work_task.status!=='invalidated')throw Error(response.work_task.message);
      closeRequirement();
      await Promise.all([workStore.refresh(),pollConversation()]);
      if(epoch===workStore.epoch)scrollToLatest();
    }catch(error){
      if(!valid())return;
      feedback.textContent=error.message||'选择结果待核对，请查看最新进度。';
      target.saving=false;
      for(const pick of node.querySelectorAll('button'))pick.disabled=false;
      workStore.refresh();pollConversation();
    }
  }
  const choices=block.items.map(item=>[workStore.tasks.get(item.task_id)?.title||item.title,
    [item.project,states[item.status]||'待核对',shortTime(item.updated_at)].filter(Boolean).join(' · ')]);
  const {option,heading}=questionOptions(node,feedback,'要继续哪项工作？',choices,select);
  option('✎','都不是，重新描述','返回输入框，不修改任何任务',defer);
  heading.tabIndex=-1;heading.focus({preventScroll:true});
}
function questionOptions(node,anchor,title,choices,select,contextText){
  node.setAttribute('role','region');node.setAttribute('aria-label',title);
  const heading=element(node,'h3',title);anchor.before(heading);
  if(contextText){
    const context=element(node,'div','','question-context message-text');anchor.before(context);
    readReply(context,contextText);
  }
  const options=element(node,'div','','question-options');anchor.before(options);
  const described=choices.some(([,detail])=>detail);
  options.classList.toggle('described',described);
  function option(index,name,detail,action){
    const pick=button(options,'',action,'question-pick');
    element(pick,'span',index,'question-index').setAttribute('aria-hidden','true');
    const label=element(pick,'span',name);if(detail)element(label,'small',detail);
    element(pick,'span','›','question-arrow').setAttribute('aria-hidden','true');
    return pick;
  }
  choices.forEach(([name,detail],i)=>option(String(i+1),name,detail,()=>select(i)));
  return {options,option,heading,described};
}
function questionSheet(node,task,input,submit){
  const question=task.question||{text:task.pending_question};
  const choices=question.choices||[];
  // 普通选择题不重复列举选项；执行受阻时保留 Worker 给出的诊断，不展示工具原始输出。
  const failed=task.recent_tools?.some(call=>call.status==='failed'||call.status==='invalid');
  const explanation=(!choices.length||failed)?question.context:null;
  const {options,option,heading,described}=questionOptions(node,input,question.title||question.text,choices,
    i=>submit(`我选第${i+1}项`),explanation);
  const custom=option('✎','自己输入',described?'用自己的话补充要求':'',()=>edit(true));
  const row=element(options,'div','','question-answer');
  row.append(input);input.rows=1;input.placeholder='输入你的回答…';input.setAttribute('aria-label','回答问题');
  const send=button(row,'提交',()=>submit(),'question-send');send.setAttribute('aria-label','提交回答');
  function edit(open){
    custom.hidden=open;row.hidden=input.hidden=!open;
    (open?input:custom).focus();
  }
  if(!choices.length){edit(true);return;}
  row.hidden=true;
  row.addEventListener('keydown',e=>{
    if(e.key==='Escape'&&!e.isComposing&&!input.readOnly){e.preventDefault();e.stopPropagation();edit(false);}
  },true);
  heading.tabIndex=-1;heading.focus({preventScroll:true});
}
function requirementAction(host,task,style){
  if(task.can_edit_requirements){
    const label=requirementLabel(task);
    button(host,label,()=>requirementEditor(task),style);
  }else if(task.source_session_id&&task.source_session_id!==current.id){
    button(host,'回来源会话补充',()=>{if(!busyFor('daily'))switchMainSession(task.source_session_id);},style);
  }else if(['paused','cancelled','blocked'].includes(task.status)){
    button(host,'查看处理方式',()=>{if(!opened)show('工作环境',false);detail(task);},'receipt-details');
  }
}

// A scoped input inside the composer keeps ordinary text, attachments and skill
// selection intact. Never route an unconfirmed edit through normal chat.
let requirementTarget=null;
function closeRequirement(focus=true){
  if(!requirementTarget)return;
  const {node,onClose}=requirementTarget;onClose?.();
  node.remove();requirementTarget=null;
  editor.closest('.composer').classList.remove('editing-task');
  if(focus)editor.focus({preventScroll:true});
}
async function requirementEditor(task){
  if(area!=='daily'||!task.can_edit_requirements)return;
  const question=questionKey(task);
  const key=question||`${current.id}:${task.id}`;
  if(requirementTarget?.saving)return;
  const {slot,node,bar}=composerPanel(question);
  const epoch=workStore.epoch,url=`${workURL(task.id)}/requirements`;
  const title=element(bar,'strong',`补充要求 · ${task.title}`);
  const mode=element(bar,'select');mode.setAttribute('aria-label','修改方式');
  mode.add(new Option('追加要求','append'));mode.add(new Option('修改要求','replace'));
  const cancel=button(bar,'×',()=>closeRequirement());cancel.setAttribute('aria-label','取消补充');
  const input=element(node,'textarea');input.rows=2;input.placeholder='输入补充内容…';input.setAttribute('aria-label','任务要求');
  const feedback=element(node,'div','正在核对当前要求…','task-feedback');feedback.setAttribute('role','status');
  const draft=editDrafts.get(key)||{append:'',replace:''};editDrafts.set(key,draft);
  const target=requirementTarget={node:slot,id:task.id,question,submit:()=>{},saving:false};
  const valid=()=>epoch===workStore.epoch&&target===requirementTarget;
  mode.value=question?'append':draft.mode||'append';
  input.value=draft[mode.value];
  if(question){
    offeredQuestions.add(question);input.hidden=true;
    mode.hidden=true;title.textContent='需要你补充 · '+task.title;
    cancel.textContent='稍后';cancel.setAttribute('aria-label','稍后回答');
    node.onkeydown=e=>{if(!e.isComposing&&e.key==='Escape'&&!target.saving){e.preventDefault();closeRequirement();}};
    cancel.focus({preventScroll:true});
  }else input.focus();
  input.oninput=()=>{draft[mode.value]=input.value;draft.identity=null;};
  input.onkeydown=e=>{
    if(e.isComposing)return;
    if(e.key==='Escape'&&!target.saving){e.preventDefault();closeRequirement();}
    if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();target.submit();}
  };
  input.ondrop=input.onpaste=e=>{
    if((e.dataTransfer||e.clipboardData)?.files?.length){e.preventDefault();feedback.textContent='补充仅支持文字。新增材料请回到总会话确认。';}
  };
  mode.disabled=true;
  try{
    const data=await desktopRequest(url,null,AbortSignal.timeout(10000));
    if(!valid())return;
    const base=data.edit_base;
    if(!base||base.receipt!==task.latest_receipt||base.revision!==task.desired_revision)
      throw Error('任务已更新，请核对最新要求后重新打开。');
    mode.disabled=false;
    const hint=()=>{feedback.textContent=question?'':mode.value==='replace'?'冲突处以本次修改为准，已执行的操作不会撤销。':'追加到原任务 · 仅支持文字';};
    hint();
    mode.onchange=()=>{draft.mode=mode.value;draft.identity=null;input.value=draft[mode.value];hint();input.focus();};
    if(question&&!deferredQuestion(task)){
      const pause=button(bar,'暂停任务',()=>target.submit('',true));
      pause.title='保留原问题，等你主动继续回答';cancel.before(pause);
    }
    target.submit=async(answer=input.hidden?'':input.value,defer=false)=>{
      if(!valid()||target.saving||(!defer&&!answer.trim()))return;
      if(busyFor('daily')){feedback.textContent='当前消息正在发送，请稍后再试。';return;}
      for(const pick of node.querySelectorAll('.question-pick,.question-send,.task-target button'))pick.disabled=true;
      target.saving=true;input.readOnly=mode.disabled=cancel.disabled=true;
      feedback.textContent=defer?'正在暂停任务…':'正在提交补充内容…';
      const identity=JSON.stringify([base,mode.value,answer]);
      if(draft.identity!==identity){draft.identity=identity;draft.request=crypto.randomUUID();}
      try{
        const response=defer?await desktopRequest(url,{mode:"defer",base},AbortSignal.timeout(10000)):
          await desktopRequest(url,{request_id:draft.request,base,mode:mode.value,prompt:answer},AbortSignal.timeout(30000));
        if(response.work_task?.started===false)throw Error(response.work_task.message);
        if(!defer&&editDrafts.get(key)===draft)editDrafts.delete(key);
        if(!valid())return;
        feedback.textContent=defer?'已暂停':'已收到，正在更新任务…';
        await Promise.all([workStore.refresh(),pollConversation()]);
        if(valid()){closeRequirement();scrollToLatest();syncQuestionSheet();}
      }catch(error){
        if(!valid())return;
        feedback.textContent=error.message||'提交状态待核对，请查看要求历史。';
        input.readOnly=mode.disabled=cancel.disabled=target.saving=false;
        for(const pick of node.querySelectorAll('.question-pick,.question-send,.task-target button'))pick.disabled=false;
        workStore.refresh();pollConversation();
      }
    };
    if(question)questionSheet(node,task,input,target.submit);
  }catch(error){if(valid())feedback.textContent=error.message||'暂时无法读取要求';}
}
