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
function sessionStatusBar() {
  const bar=$('#sessionBar');
  if(!bar || !desktop) return;
  bar.hidden=false;
  const usage=workStore.usage, start=workStore.turns.get(area);
  const failure=area==='daily'&&['offline','stale'].includes(connectionState);
  const state=failure?'连接待恢复':busy?`${area==='daily'&&!activeRequestId?'读取会话':'处理中'} · ${workDuration((performance.now()-start)/1000)}`:'就绪';
  bar.dataset.tone=failure?'warn':busy?'active':'ok';
  $('#sessionPulse').textContent=state;
  $('#usageButton').textContent=`上轮 ${workTokens(usage?.latest)}`;
  const box=$('#usageBox');
  if(box.hidden)return;
  box.replaceChildren();
  element(box,'strong',area==='proactive'?'主动聊天 · 用量':'总会话 · 前台用量');
  usageRow(box,'上轮',usage?.latest);usageRow(box,'本会话',usage?.session);usageRow(box,'本会话今日',usage?.today);
  const breakdown=usage?.latest?.token_breakdown;
  for(const [key,label] of Object.entries({input:'输入',output:'输出',cache_read:'缓存命中',cache_write:'缓存写入',reasoning:'推理'})) {
    const item=breakdown?.[key];
    if(item?.tokens!=null)element(box,'small',`${label} ${item.tokens.toLocaleString()}${item.status==='partial'?'（部分）':''}`);
  }
  if(usage?.latest?.elapsed_call_seconds!=null)element(box,'small',`上轮调用耗时 ${workDuration(usage.latest.elapsed_call_seconds)}`);
  element(box,'p','上下文占用暂无可靠快照，不用累计 Token 推算。');
}
function initWorkUI() {
  const box=$('#usageBox');
  const toggle=()=>{box.hidden=!box.hidden;sessionStatusBar();if(!box.hidden)workStore.readUsage();};
  $('#usageButton').onclick=toggle;$('#contextButton').onclick=toggle;
  document.addEventListener('pointerdown',e=>{if(!e.target.closest('#sessionBar,#usageBox'))box.hidden=true;});
  setInterval(()=>{
    if(document.hidden)return;
    if(busy)sessionStatusBar();
    for(const node of document.querySelectorAll('[data-work-clock]')) {
      const task=workStore.tasks.get(Number(node.dataset.workClock));
      if(task && !workStore.error && task.timing?.phase!=='finished')node.textContent=workClock(task);
    }
  },1000);
  setInterval(()=>{if(!document.hidden)workStore.refresh();},2500);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){workStore.refresh();workStore.readUsage();}});
}
function workMessage(host,message) {
  if(!desktop || area!=='daily' || message.blocks_version!==1 || message.session_id!==current.id)return false;
  const block=message.blocks?.[0];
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
function updateTaskCards() {
  for(const node of thread.querySelectorAll('.work-card[data-task]'))paintTaskCard(node);
  for(const notice of workStore.notices?.items||[]) {
    if(notice.session_id!==current.id)continue;
    const article=messageNodes.get(notice.id)?.article;
    if(!article)continue;
    const available=messageNodes.get(notice.receipt)?.article.querySelector('[data-task]');
    article.hidden=!!available;
    if(!available) {
      article.replaceChildren();
      const task=workStore.tasks.get(notice.task_id);
      if(task&&!task.restricted)button(article,`${notice.title||task.title} · ${states[notice.status]||'进展更新'}　›`,()=>workDetail(task,'history'),'work-output');
      else element(article,'small','工作状态已变更');
    }
  }
}
function paintTaskCard(card) {
  const message=card.receipt,[ref,...assets]=message.blocks;
  const task=workStore.tasks.get(ref.task_id);
  const mark=[task?.revision,workStore.ready,workStore.error].join(':');
  if(card.dataset.mark===mark)return;
  card.dataset.mark=mark;card.replaceChildren();
  if(!task||task.restricted){
    element(card,'strong',workStore.ready?'原工作暂不可用':ref.title||'正在读取工作');
    if(workStore.error) button(card,'重新连接',()=>workStore.refresh());
    return;
  }
  if(task.latest_receipt!==message.id) {
    card.classList.add('previous');
    button(card,`${task.title} · 第 ${ref.revision} 版要求`,()=>workDetail(task,'history'));
    for(const asset of assets)button(card,'查看当时成果',()=>workArtifact(task,asset));
    return;
  }
  card.classList.remove('previous');
  const title=element(card,'div','','work-heading');
  const phase=task.timing?.phase;
  const pending=task.desired_revision>task.applied_revision && ['running','completed'].includes(task.status);
  const label=workStore.error?'连接中断':pending?'要求待采用':task.initial_authorization?'等你授权':(phaseNames[phase]||states[task.status]||'待核对');
  card.dataset.tone=task.initial_authorization||task.status==='blocked'||workStore.error?'warn':pending||task.status==='running'?'active':task.status==='completed'?'ok':'quiet';
  element(title,'strong',task.title||ref.title||'工作任务');
  element(title,'span',label,'work-chip');
  const steps=task.steps||[],done=steps.filter(s=>['completed','succeeded'].includes(s.status)).length;
  const active=steps.find(s=>s.status==='running');
  if(active)element(card,'p',active.title);
  if(steps.length>1) {
    const rail=element(card,'div','','stage-rail');rail.title=`完成 ${done} / ${steps.length} 步`;
    for(const s of steps){const dot=element(rail,'span');dot.dataset.stage=s.status;dot.title=s.title;}
  }
  const status=element(card,'div','','work-meta');
  if(task.applied_revision)element(status,'span',`已采用第 ${task.applied_revision} 版`);
  if(pending)element(status,'span',`第 ${task.desired_revision} 版尚未生效`);
  const metrics=button(card,'',()=>workDetail(task,'usage'),'work-metrics');
  if(task.timing)element(metrics,'span',workClock(task)).dataset.workClock=task.id;
  element(metrics,'span',workTokens(task.usage));
  if(task.tool_calls)element(metrics,'span',`工具 ${task.tool_calls} 次`);
  element(metrics,'span','›');
  for(const asset of task.artifacts||[]) {
    const older=asset.revision!==task.desired_revision;
    button(card,`${older?'旧结果 · ':''}${asset.name||'查看回复'}　·　第 ${asset.revision} 版要求　↗`,()=>workArtifact(task,asset),'work-output');
  }
  const actions=element(card,'div','','button-row');
  if(task.initial_authorization)button(actions,'核对授权',()=>workDetail(task,'approval'),'primary');
  if(['completed','running'].includes(task.status))button(actions,'补充要求',()=>requirementEditor(card,task),'secondary');
  button(actions,'要求历史',()=>workDetail(task,'history'));
  button(actions,'详情',()=>workDetail(task));
  const draft=editDrafts.get(`${current.id}:${task.id}`);
  if(draft?.open)card.append(draft.node);
}
async function requirementEditor(card,task) {
  const key=`${current.id}:${task.id}`, prior=editDrafts.get(key);
  if(prior?.open){prior.node.querySelector('textarea')?.focus();return;}
  const node=element(card,'section','','requirement-edit');
  const draft={node,open:true};editDrafts.set(key,draft);
  const url=`${workURL(task.id)}/requirements`,epoch=workStore.epoch;
  const hint=element(node,'small','正在核对当前要求…');
  const close=()=>{draft.open=false;node.remove();};
  button(node,'收起',close);
  try {
    const data=await desktopRequest(url,null,AbortSignal.timeout(10000));
    if(epoch!==workStore.epoch || !draft.open){close();return;}
    if(!data.edit_base)throw Error('当前无法修改，请先处理任务待办。');
    const applied=data.requirements.filter(row=>row.applied_at);
    const latest=applied.at(-1)||data.requirements[0];
    hint.textContent=`原始要求 · ${data.requirements[0].text}`;
    if(applied.length>1)for(const item of applied.slice(1))element(node,'small',`第 ${item.revision} 版 · ${item.text}`);
    if(latest.revision!==data.edit_base.revision)element(node,'small',`已收到第 ${data.edit_base.revision} 版，仍在等待采用。`);
    const mode=element(node,'select');mode.setAttribute('aria-label','修改方式');
    for(const [key,name] of [['replace','替换当前要求'],['append','追加要求']])element(mode,'option',name).value=key;
    const input=element(node,'textarea');input.rows=4;input.setAttribute('aria-label','任务要求');
    const impact=element(node,'small');
    const values=prior?.values||{replace:latest.text,append:''};draft.values=values;
    const select=()=>{
      input.value=values[mode.value];input.placeholder='填写新增要求';
      impact.textContent=(mode.value==='replace'?'冲突处以本次为准，其余保留。':'在本轮完成后追加处理。')+' 已发出的操作不会撤销。材料范围变更请在总会话另行确认。';
    };
    input.oninput=()=>{values[mode.value]=input.value;draft.request=null;};
    mode.onchange=()=>{draft.request=null;select();};select();input.focus();
    const feedback=element(node,'small');
    const submit=button(node,'提交修改',async()=>{
      if(!input.value.trim()||epoch!==workStore.epoch)return;
      draft.request??=crypto.randomUUID();
      input.disabled=mode.disabled=submit.disabled=true;
      feedback.textContent='正在提交，等待核对…';
      try {
        const response=await desktopRequest(url,{request_id:draft.request,base:data.edit_base,mode:mode.value,prompt:input.value});
        if(response.work_task?.started===false)throw Error(response.work_task.message);
        close();editDrafts.delete(key);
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
