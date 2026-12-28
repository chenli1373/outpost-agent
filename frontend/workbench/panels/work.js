'use strict';
let workTab='动态';
function workPanel(parent) {
  parent.dataset.environmentArea='work';
  const tabs=element(parent,'div','','work-tabs');
  for(const name of ['动态','成果','文件','通知']) {
    const item=button(tabs,name,()=>{workTab=name;show('工作环境',false);});
    item.setAttribute('aria-pressed',String(workTab===name));
  }
  if(workTab==='文件'){renderWorkspaceEnvironment(parent);refreshWorkPanel();return;}
  element(parent,'section','','work-list');refreshWorkPanel();
}
function refreshWorkPanel() {
  if(area!=='daily')return;
  const store=workStore, host=panel.querySelector('.work-list');
  const tasks=store.order.map(id=>store.tasks.get(id)).filter(t=>t&&!t.restricted);
  const running=tasks.filter(t=>t.status==='running');
  const unread=store.notices?.unread||0;
  const island=$('#workIsland');island.replaceChildren();
  if(running.length && !(host&&workTab==='动态'))button(island,`${running.length} 项进行中 · ${running[0].title}`,()=>{workTab='动态';show('工作环境');});
  if(unread)button(island,`${unread} 条新进展`,()=>{workTab='通知';show('工作环境');});
  const preview=panel.querySelector('[data-preview-task]');
  if(preview && (!store.tasks.has(Number(preview.dataset.previewTask))||store.tasks.get(Number(preview.dataset.previewTask)).restricted))show('工作环境',false);
  const detail=panel.querySelector('[data-detail]');
  if(detail) {
    const task=store.tasks.get(Number(detail.dataset.detail));
    if(!task || task.restricted) {show('工作环境',false);return;}
    if(task.revision!==detail.dataset.revision && !detail.querySelector('.requirement-edit')) {
      const pos=panel.scrollTop;
      workDetail(task,detail.dataset.tab).then(()=>{if(panel.querySelector('[data-detail]')?.dataset.detail===String(task.id))panel.scrollTop=pos;});
    }
  }
  if(!host)return;
  host.replaceChildren();
  if(store.error){stateCard(host,'工作状态待核对',store.error,'重试',()=>store.refresh(),'error');return;}
  if(!store.ready){element(host,'p','正在读取工作…');return;}
  if(workTab==='通知'){noticeList(host,store.notices);return;}
  if(workTab==='成果') {
    const items=tasks.flatMap(t=>t.artifacts.map(a=>[t,a]));
    if(!items.length)element(host,'p','本会话还没有成果。');
    const filter=element(host,'input','','work-search');filter.type='search';filter.placeholder='搜索成果或来源任务';
    const list=element(host,'div');
    const draw=()=>{
      list.replaceChildren();
      const needle=filter.value.trim().toLowerCase();
      const matched=items.filter(([t,a])=>[a.name,t.title,t.project].join(' ').toLowerCase().includes(needle));
      if(!matched.length)element(list,'p','未找到匹配的成果。');
      for(const [t,a] of matched.slice(0,40)) {
      const row=button(list,'',()=>workArtifact(t,a),'work-option');
      element(row,'strong',a.name||t.title);element(row,'small',`第 ${a.revision} 版要求 · ${shortTime(t.updated_at)}`);
      }
    };
    filter.oninput=draw;draw();
    button(host,'全部交付记录',()=>show('产物'));return;
  }
  const waiting=tasks.filter(t=>t.initial_authorization||['blocked','awaiting_user','paused'].includes(t.status));
  const rest=tasks.filter(t=>!waiting.includes(t)&&t.status!=='running');
  const groups=[['进行中',running],['等你处理',waiting],['最近更新',rest]];
  for(const [label,rows] of groups) {
    if(!rows.length)continue;
    const section=element(host,'section');
    element(section,'h3',`${label}　${rows.length}`);
    const more=()=>{
      section.querySelector('.work-more')?.remove();
      const offset=section.querySelectorAll('.work-option').length;
      for(const task of rows.slice(offset,offset+(offset?20:label==='等你处理'?3:7))) {
        const row=button(section,'',()=>workDetail(task,task.initial_authorization?'approval':'overview'),'work-option');
        element(row,'strong',task.title);
        element(row,'small',`${task.initial_authorization?'需要文件或工具授权':states[task.status]||'待核对'} · ${shortTime(task.updated_at)}`);
      }
      if(section.querySelectorAll('.work-option').length<rows.length)button(section,'显示更多',more,'quiet-button work-more');
    };more();
  }
  if(!tasks.length)stateCard(host,'目前没有工作','在总会话交代一件事，进度和成果会出现在这里。');
  const actions=element(host,'div','','button-row');
  button(actions,'全部待办',()=>show('待我处理'));button(actions,'执行历史',()=>show('活动'));
  button(actions,'会话详情',()=>show('对话详情'));
  const sandbox=element(host,'details');element(sandbox,'summary','运行环境');
  const badge=element(sandbox,'div','','environment-header-status');
  element(badge,'span','核对中');
  sandbox.ontoggle=()=>{if(sandbox.open)updateSandbox(badge);};
}
function workPage(title) {
  show('工作环境',false);panel.replaceChildren();
  const head=element(panel,'header');button(head,'‹ 工作台',()=>show('工作环境',false));button(head,'关闭',()=>show(''));
  element(panel,'h3',title);
  panel.scrollTop=0;
  return element(panel,'section','','work-view');
}
function initialDecision(host,task) {
  const binding=task.initial_authorization;
  if(!binding)return;
  const box=element(host,'section','','work-decision');
  const reading=binding.tool==='read';
  const writing=['write','edit'].includes(binding.tool);
  element(box,'strong',({read:'读取文件',edit:'编辑文件',write:'写入文件',web_fetch:'联网读取',bash:'执行命令'})[binding.tool]+' · 等待首次授权');
  element(box,'p',writing?'仅此任务的独立产物目录，10 分钟内有效。不授予项目目录或命令权限。':reading?'仅允许读取下方指定的文件，有效期 10 分钟。':'此操作需要另行核对范围，不能在这里直接放行。');
  const file=reading?element(box,'input'):null;
  if(file)file.placeholder='允许读取的文件绝对路径';
  const info=element(box,'small');
  const actions=element(box,'div','','button-row');
  const decide=async action=>{
    const data={binding,action};
    if(reading&&action!=='reject')data.read_file=file.value.trim();
    for(const b of actions.children)b.disabled=true;
    try {
      await desktopRequest(`${workURL(task.id)}/initial-authorization`,data);
      if(!box.isConnected)return;
      info.textContent=action==='reject'?'已拒绝，未重试':'已授权，正在继续执行';actions.remove();
      workStore.refresh();pollConversation();
    } catch(e){info.textContent=e.message;for(const b of actions.children)b.disabled=false;}
  };
  if(writing||reading)button(actions,'允许并继续',()=>decide(reading?'allow_read_file_10m':'allow_delivery_10m'),'primary');
  button(actions,'拒绝',()=>decide('reject'),'secondary');
}
async function workDetail(task,tab='overview') {
  const host=workPage(task.title);
  Object.assign(host.dataset,{detail:task.id,revision:task.revision,tab});
  const actions=element(host,'div','','button-row');
  button(actions,'概览',()=>workDetail(task));button(actions,'要求',()=>workDetail(task,'history'));
  button(actions,'用量',()=>workDetail(task,'usage'));button(actions,'执行记录',()=>detail(task));
  try {
    if(tab==='usage') {
      const data=await desktopRequest(`/runtime/tasks/${task.id}/usage`);
      if(!host.isConnected)return;
      usageRow(host,'累计',data.total);usageRow(host,'本次',data.current);
      if(data.summaries.attempted_dispatches)usageRow(host,'其中整理',data.summaries);
      if(data.approvals.attempted_dispatches)usageRow(host,'另计审批',data.approvals);
      if(data.timeline){
        element(host,'h3',`总历时 ${workDuration(data.timeline.elapsed_seconds)}`);
        for(const row of data.timeline.segments)element(host,'p',`${shortTime(row.start)}　${phaseNames[row.phase]} · ${workDuration((Date.parse(row.end)-Date.parse(row.start))/1000)}`);
      }
      for(const call of data.calls)element(host,'small',`${call.model||'未记录模型'} · ${call.tokens??'未上报'} Token`);
    } else if(tab==='history') {
      const data=await desktopRequest(`${workURL(task.id)}/requirements`);
      if(!host.isConnected)return;
      for(const row of [...data.requirements].reverse()) {
        const block=element(host,'section','','requirement-row');
        const state=({applied:'已采用',queued:'排队中',accepted:'已接收',superseded:`已被第 ${row.replaced_by} 版替代`,draft:'未生效',withdrawn:'已撤回'})[row.status]||'待核对';
        element(block,'strong',`第 ${row.revision} 版 · ${state}`);
        element(block,'small',shortTime(row.submitted_at));element(block,'p',row.text);
        if(row.completed_tools)element(block,'p',`${row.completed_tools} 次工具操作已完成，未撤销。`);
        for(const asset of row.artifacts)button(block,'查看对应成果',()=>workArtifact(task,asset));
      }
    } else {
      initialDecision(host,task);
      element(host,'p',states[task.status]||'状态待核对');
      if(task.summary)element(host,'p',task.summary);
      for(const step of task.steps)element(host,'p',`${step.title} · ${states[step.status]||'待核对'}`);
      for(const asset of task.artifacts)button(host,asset.name||'查看回复',()=>workArtifact(task,asset),'work-output');
      if(['running','completed'].includes(task.status))button(host,'补充要求',()=>requirementEditor(host,task),'secondary');
      if(task.status==='blocked'&&!task.initial_authorization)button(host,'查看待办',()=>show('待我处理'));
    }
  } catch(e){element(host,'p',e.message||'读取失败，请重试。');}
}
async function workArtifact(task,asset,notice=null) {
  const host=workPage(asset.name||task.title);
  host.dataset.previewTask=task.id;
  const id=asset.artifact_id||asset.id;
  element(host,'small',`第 ${asset.revision||task.result_revision} 版要求 · 成果 v${asset.version}`);
  try {
    let content;
    if(asset.kind==='runtime_file') {
      const response=await fetch(`/artifact-file/${task.id}/${id}`,{headers:{'X-Preview':key,'X-Session':stamp},signal:AbortSignal.timeout(15000)});
      if(!response.ok)throw Error('文件暂不可用');
      content=await response.text();
    } else content=(await readActivity(`/${task.id}/${id}`)).content;
    if(!host.isConnected||typeof content!=='string')return;
    readReply(element(host,'div','','message-text'),content);copyText(host,content,'复制正文');
    if(notice)markNotice(notice,'opened');
    button(host,'交付与另存为',()=>detail(task),'secondary');
  } catch(e){element(host,'p',e.message||'无法查看该版本。');}
}
async function markNotice(item,action='read') {
  const body={session_id:item.session_id,through:item.id,action};
  if(action==='opened')body.artifact_id=item.artifact_id;
  try {await desktopRequest('/runtime/work-notices/read',body);workStore.refresh();}
  catch {if(area==='daily')$('#notice').textContent='阅读状态未同步，请稍后重试。';}
}
function noticeList(host,page) {
  if(!page?.items.length){element(host,'p','还没有新通知');return;}
  const first=page.items.find(n=>n.session_id===current.id);
  if(first)button(host,'本会话全部已读',()=>markNotice(first,'read_through'));
  for(const item of page.items) {
    const row=button(host,'',async()=>{
      if(item.session_id!==current.id){await switchMainSession(item.session_id);return;}
      const task=workStore.tasks.get(item.task_id);
      if(!task||task.restricted)return;
      const asset=task.artifacts.find(a=>a.id===item.artifact_id);
      if(asset)workArtifact(task,asset,item);
      else {markNotice(item);workDetail(task,'history');}
    },'work-option');
    element(row,'strong',`${item.read_at?'':'● '}${item.title||'任务状态更新'}`);
    element(row,'small',`${item.session_id===current.id?'当前会话':'其他会话'} · ${states[item.status]||'状态更新'} · ${shortTime(item.created_at)}`);
  }
  if(page.next_before)button(host,'更早的通知',async e=>{
    const result=await desktopRequest(`/runtime/work-notices?before=${page.next_before}`);
    e.target.remove();noticeList(host,result);
  });
}
