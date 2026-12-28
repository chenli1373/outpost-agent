'use strict';
let workTab='动态';
function refreshIsland() {
  const island=$('#workIsland');island.replaceChildren();
  if(area!=='daily')return;
  const groups=workGroups(workStore.order.map(id=>workStore.tasks.get(id)).filter(t=>t&&!t.restricted));
  const running=groups.get('进行中'),queued=groups.get('排队中');
  const unread=workStore.notices?.unread||0;
  const latest=workStore.notices?.items.find(i=>i.id===workStore.highlight);
  const visible=opened && panel.querySelector('.work-list')?workTab:null;
  if(workStore.error){button(island,'重新核对工作',()=>workStore.refresh());return;}
  if((running.length||queued.length) && visible!=='动态') {
    const summary=[running.length&&`${running.length} 项进行中`,queued.length&&`${queued.length} 项排队中`].filter(Boolean);
    button(island,`${summary.join(' · ')} · ${(running[0]||queued[0]).title}`,()=>{workTab='动态';show('工作环境');});
  }
  if(!running.length&&latest&&visible!=='通知'&&!workStore.error&&feed.scrollHeight-feed.scrollTop-feed.clientHeight>60)button(island,`已完成 · ${latest.title||'查看结果'}`,()=>openNotice(latest));
  if(unread && visible!=='通知')button(island,`${unread} 条新进展`,()=>{workTab='通知';show('工作环境');});
  for(const badge of document.querySelectorAll('[data-unread-session]'))updateUnread(badge);
}
function updateUnread(badge) {
  const count=area==='daily'&&workStore.notices?.by_session?.[badge.dataset.unreadSession];
  badge.hidden=!count;badge.textContent=count?`${count} 未读`:'';
}
async function locateReceipt(task,receipt=task.latest_receipt) {
  const epoch=workStore.epoch;
  while(current.historyHasMore&&!messageNodes.has(receipt)&&current.messages[0]?.id>receipt) {
    const first=current.messages[0];await loadOlderConversationMessages();
    if(epoch!==workStore.epoch)return;
    if(first===current.messages[0])break;
  }
  const card=messageNodes.get(receipt)?.article.querySelector(`[data-task="${task.id}"]`);
  if(!card){$('#notice').textContent='原卡片暂不可见，可在要求历史查看。';return;}
  card.tabIndex=-1;card.focus({preventScroll:true});card.scrollIntoView({block:'center'});
}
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
  refreshIsland();
  const preview=panel.querySelector('[data-preview-task]');
  if(store.error&&opened&&(preview||panel.querySelector('[data-detail]'))){show('工作环境',false);return;}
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
  if(store.error||!store.ready) {
    host.replaceChildren();host.board=null;
    if(store.error)stateCard(host,'工作状态待核对',store.error,'重试',()=>store.refresh(),'error');
    else if(!store.ready)element(host,'p','正在读取工作…');
    return;
  }
  if(!host.board){host.replaceChildren();host.board=workTab==='通知'?createNoticeBoard(host):createWorkBoard(host,workTab);}
  host.board(workTab==='通知'?store.notices:tasks);
}
function createWorkBoard(host,tab) {
  const results=tab==='成果';
  const view=current.workView??={};
  const state=view[tab]??={filter:results?'全部':'重点',query:'',limit:12,scroll:0,expanded:{}};
  const controls=element(host,'div','','board-tools');
  const caption=element(controls,'div','','board-caption');
  element(caption,'strong',results?'本会话成果':'本会话动态');
  const count=element(caption,'span');
  const chips=element(controls,'div','','board-filters');
  const filter=element(controls,'input','','work-search');filter.type='search';
  filter.placeholder=results?'搜索文件名、任务或项目':'搜索任务或项目';
  filter.setAttribute('aria-label',filter.placeholder);filter.value=state.query;
  const list=element(host,'div','','board-content');
  const footer=element(host,'div','','board-footer');
  if(results)button(footer,'全部交付记录',()=>show('产物'));
  else boardUtilities(footer);
  let tasks=[];
  const draw=()=>{
    const selected=list.querySelector(':focus')?.dataset.boardKey;
    list.replaceChildren();
    for(const chip of chips.children)chip.setAttribute('aria-pressed',String(chip.value===state.filter));
    if(results)resultBoard(list,tasks,state,count,draw);
    else activityBoard(list,tasks,state,count,draw);
    if(state.selected)list.querySelector(`[data-board-key="${state.selected}"]`)?.setAttribute('aria-current','true');
    if(selected)list.querySelector(`[data-board-key="${selected}"]`)?.focus({preventScroll:true});
    host.scrollTop=state.scroll;
  };
  const select=value=>{state.filter=value;state.limit=12;state.scroll=0;draw();};
  for(const key of results?['全部','文件','回复']:['重点','等你处理','异常','全部']) {
    const item=button(chips,key,()=>select(key),'board-filter');item.value=key;
  }
  filter.oninput=()=>{state.query=filter.value;select(state.filter);};
  list.addEventListener('click',event=>{
    const item=event.target.closest('[data-board-key]');
    if(item){state.selected=item.dataset.boardKey;state.scroll=host.scrollTop;}
  },true);
  host.onscroll=()=>{if(host.isConnected&&host.board)state.scroll=host.scrollTop;};
  return rows=>{tasks=rows;draw();};
}
function boardMore(host,state,total,draw) {
  if(total<=state.limit)return;
  button(host,`再看 ${Math.min(12,total-state.limit)} 项`,()=>{state.limit+=12;draw();},'quiet-button board-more');
}
function boardSection(host,title,total,tone) {
  const section=element(host,'section','','board-section');section.dataset.tone=tone;
  const heading=element(section,'h3',title);if(title!=='最近更新')element(heading,'span',String(total));
  return section;
}
function activityBoard(host,tasks,state,count,draw) {
  const needle=state.query.trim().toLowerCase();
  const matches=tasks.filter(t=>[t.title,t.project,t.summary].join(' ').toLowerCase().includes(needle));
  const groups=workGroups(matches),focus=state.filter==='重点'&&!needle;
  const live=groups.get('进行中').length,queued=groups.get('排队中').length;
  count.textContent=groups.has(state.filter)?`${groups.get(state.filter).length} 项${state.filter}`:needle?`匹配 ${matches.length} 项`:live||queued?`${live} 项进行中 · ${queued} 项排队`:'暂无执行中的工作';
  const tones={'等你处理':'warn','异常':'error','进行中':'active','排队中':'queued','最近更新':'ok'};
  let shown=0,total=0;
  for(const [label,rows] of groups) {
    if(!rows.length||!['全部','重点',label].includes(state.filter))continue;
    total+=rows.length;
    const size=focus?(state.expanded[label]||{'等你处理':2,'异常':1,'最近更新':4}[label]||5):state.limit-shown;
    if(size<=0)continue;
    const section=boardSection(host,label,rows.length,tones[label]);
    for(const task of rows.slice(0,size)) {
      shown++;
      const row=button(section,'',()=>workDetail(task,task.initial_authorization?'approval':'overview'),'work-option board-row');
      row.dataset.boardKey=`task-${task.id}`;row.title=task.title;
      const info=element(row,'div');element(info,'strong',task.title);
      const activity=workActivity(task),step=task.steps?.find(s=>s.status==='running');
      const text=activity.reason||(label==='进行中'&&step?.title)||activity.label||states[task.status]||'待核对';
      element(info,'small',`${text} · ${shortTime(task.updated_at)}`);
      const action=task.initial_authorization?'核对授权':label==='异常'?'查看原因':'›';
      element(row,'span',action,'board-action');
    }
    if(focus&&rows.length>size) {
      button(section,`再看 ${Math.min(rows.length-size,8)} 项`,()=>{state.expanded[label]=size+8;draw();},'quiet-button board-more');
    }
  }
  if(!shown)stateCard(host,tasks.length?'没有匹配的工作':'目前没有工作',tasks.length?'换个关键词或筛选条件。':'在总会话交代一件事，进度和成果会出现在这里。');
  if(!focus)boardMore(host,state,total,draw);
}
function resultBoard(host,tasks,state,count,draw) {
  const groups=resultGroups(tasks,state.filter,state.query);
  count.textContent=`${groups.length} 项工作 · ${groups.reduce((n,g)=>n+g.assets.length,0)} 份成果`;
  if(!groups.length){element(host,'p',state.query||state.filter!=='全部'?'没有匹配的成果。':'本会话还没有成果。');return;}
  for(const {task,assets,created} of groups.slice(0,state.limit)) {
    const card=element(host,'section','','result-group');
    const single=assets.length===1&&assets[0].kind==='runtime_response';
    const head=button(card,'',()=>single?workArtifact(task,assets[0]):workDetail(task),'result-source');
    head.dataset.boardKey=`task-${task.id}`;
    head.title=`${single?'查看回复':'查看任务'}：${task.title}`;
    if(single){head.dataset.tone='active';element(head,'span','回复','result-kind');}
    element(head,'strong',task.title);element(head,'span',single?'↗':'›');
    const meta=[created&&shortTime(created),task.result_revision>1&&`第 ${task.result_revision} 版要求`,task.result_revision!==task.desired_revision&&'旧版成果'];
    const line=element(card,'small',meta.filter(Boolean).join(' · '));
    if(single) {
      card.classList.add('result-single');
      const source=button(line,'来源任务',()=>workDetail(task),'result-link');
      source.dataset.boardKey=`source-${task.id}`;
      continue;
    }
    for(const asset of assets) {
      const reply=asset.kind==='runtime_response';
      const entry=button(card,'',()=>workArtifact(task,asset),'result-entry');
      entry.dataset.boardKey=`asset-${asset.id}`;entry.dataset.tone=reply?'active':'ok';
      element(entry,'span',reply?'回复':'文件','result-kind');
      const typeNames={runtime_response:'查看正文',runtime_script_bundle:'脚本压缩包',runtime_edit_snapshot:'修改快照'};
      element(entry,'span',asset.name||typeNames[asset.kind]||'查看交付记录');
      element(entry,'span',asset.version>1?`v${asset.version}  ↗`:'↗');
    }
  }
  boardMore(host,state,groups.length,draw);
}
function boardUtilities(host) {
  const actions=element(host,'div','','button-row');
  button(actions,'全部待办',()=>show('待我处理'));button(actions,'执行历史',()=>show('活动'));
  button(actions,'会话详情',()=>show('对话详情'));
  const sandbox=element(host,'details');const heading=element(sandbox,'summary','运行环境');
  const badge=element(heading,'span','','environment-header-status');
  element(badge,'span','核对中');
  const info=element(sandbox,'p');
  const inspect=async()=>{
    await updateSandbox(badge);
    info.textContent=`沙箱状态：${badge.textContent}`;
    if(badge.isConnected&&badge.classList.contains('error')) {
      sandbox.open=true;host.parentElement.prepend(sandbox);
      info.textContent='沙箱不可用，依赖沙箱的工具可能无法执行。';
    }
  };
  sandbox.ontoggle=()=>{if(sandbox.open&&!badge.classList.contains('error'))inspect();};
  inspect();
}
function workPage(title) {
  show('工作环境',false);panel.replaceChildren();
  const head=element(panel,'header');button(head,'‹ 工作台',()=>show('工作环境',false));button(head,'关闭',()=>show(''));
  element(panel,'h3',title);
  panel.scrollTop=0;refreshIsland();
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
  button(actions,'定位原卡',()=>locateReceipt(task));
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
      const versions=data.requirements.flatMap(row=>row.artifacts);
      for(const row of [...data.requirements].reverse()) {
        const block=element(host,'section','','requirement-row');
        const state=({applied:'已采用',queued:'排队中',accepted:'已接收',superseded:`已被第 ${row.replaced_by} 版替代`,draft:'未生效',withdrawn:'已撤回'})[row.status]||'待核对';
        element(block,'strong',`第 ${row.revision} 版 · ${state}`);
        element(block,'small',shortTime(row.submitted_at));element(block,'p',row.text);
        if(row.completed_tools)element(block,'p',`${row.completed_tools} 次工具操作已完成，未撤销。`);
        for(const asset of row.artifacts) {
          button(block,'查看对应成果',()=>workArtifact(task,asset));
          const before=versions[versions.indexOf(asset)-1];
          if(before && before.artifact_id!==asset.artifact_id)button(block,`与第 ${before.revision} 版对比`,()=>compareOutputs(task,before,asset));
        }
      }
    } else {
      initialDecision(host,task);
      const activity=workActivity(task);
      element(host,'p',activity.reason||activity.label||states[task.status]||'状态待核对');
      if(task.summary)element(host,'p',task.summary);
      for(const step of task.steps)element(host,'p',`${step.title} · ${step.status==='running'&&activity.group!=='进行中'?(activity.label||'待核对'):states[step.status]||'待核对'}`);
      for(const asset of task.artifacts)button(host,asset.name||'查看回复',()=>workArtifact(task,asset),'work-output');
      if(['running','completed'].includes(task.status))button(host,'补充要求',()=>requirementEditor(host,task),'secondary');
      if(task.authorization_rejected||['failed','interrupted','paused','iteration_limit'].includes(task.status))
        button(host,'查看执行记录与可用操作',()=>detail(task));
      else if(task.status==='blocked'&&!task.initial_authorization)button(host,'查看待办',()=>show('待我处理'));
    }
  } catch(e){element(host,'p',e.message||'读取失败，请重试。');}
}
async function compareOutputs(task,before,after) {
  const host=workPage(task.title);host.dataset.previewTask=task.id;
  element(host,'strong',`回复快照 · 第 ${before.revision} 版 → 第 ${after.revision} 版要求`);
  button(host,'返回要求历史',()=>workDetail(task,'history'));
  try {
    const texts=await Promise.all([before,after].map(async a=>(await readActivity(`/${task.id}/${a.artifact_id}`)).content));
    if(!host.isConnected)return;
    if(texts.some(t=>typeof t!=='string'))throw Error();
    const diff=changedLines(...texts);
    if(diff)codeBlock(host,diff,'diff');else element(host,'p','两份回复内容相同。');
  } catch {element(host,'p','无法读取两份原始回复，暂不能对比。');}
}
async function workArtifact(task,asset,notice=null) {
  const host=workPage(asset.name||task.title);
  host.dataset.previewTask=task.id;
  const id=asset.artifact_id||asset.id;
  element(host,'small',`只读快照 · 第 ${asset.revision||task.result_revision} 版要求 · 成果 v${asset.version}`);
  try {
    if(asset.kind && !['runtime_file','runtime_response'].includes(asset.kind)){button(host,'在交付记录中查看',()=>detail(task));return;}
    let content;
    if(asset.kind==='runtime_file') {
      const response=await fetch(`/artifact-file/${task.id}/${id}`,{headers:{'X-Preview':key,'X-Session':stamp},signal:AbortSignal.timeout(15000)});
      if(!response.ok)throw Error('文件暂不可用');
      content=await response.text();
    } else content=(await readActivity(`/${task.id}/${id}`)).content;
    if(!host.isConnected)return;
    if(typeof content!=='string')throw Error('原始内容不可用');
    readReply(element(host,'div','','message-text'),content);copyText(host,content,'复制正文');
    if(notice)markNotice(notice,'opened');
    if(notice)button(host,'定位原卡',()=>locateReceipt(task,notice.receipt));
    button(host,'交付与另存为',()=>detail(task),'secondary');
  } catch(e){element(host,'p',e.message||'无法查看该版本。');}
}
async function markNotice(item,action='read') {
  const body={session_id:item.session_id,through:item.id,action};
  if(action==='opened')body.artifact_id=item.artifact_id;
  try {await desktopRequest('/runtime/work-notices/read',body);workStore.refresh();}
  catch {if(area==='daily')$('#notice').textContent='阅读状态未同步，请稍后重试。';}
}
async function openNotice(item) {
  if(item.session_id!==current.id) {
    if(busyFor('daily')){$('#notice').textContent='总会话正在回复，请稍后切换。';return;}
    await switchMainSession(item.session_id);
  }
  if(area!=='daily'||current.id!==item.session_id)return;
  const epoch=workStore.epoch;
  try {
    await workStore.initial;
    if(epoch!==workStore.epoch)return;
    const task=workStore.tasks.get(item.task_id);
    if(!task||task.restricted||!item.accessible){markNotice(item);$('#notice').textContent='原工作已不可访问。';return;}
    let asset=task.artifacts.find(a=>a.id===item.artifact_id);
    if(!asset&&item.artifact_id){
      const history=await desktopRequest(`${workURL(task.id)}/requirements`);
      if(epoch!==workStore.epoch)return;
      asset=history.requirements.find(r=>r.receipt===item.receipt)?.artifacts.find(a=>a.artifact_id===item.artifact_id);
    }
    if(asset)workArtifact(task,asset,item);
    else {markNotice(item);workDetail(task,'history');}
  } catch {if(epoch===workStore.epoch)$('#notice').textContent='暂时无法打开原通知，请重试。';}
}
function createNoticeBoard(host) {
  const view=current.workView??={};
  const state=view['通知']??={filter:'全部',scroll:0,cursors:[]};
  const controls=element(host,'div','','board-tools');
  const caption=element(controls,'div','','board-caption');
  const chips=element(controls,'div','','board-filters');
  const list=element(host,'div','','board-content');
  let page,request=0;
  function draw() {
    const focused=list.querySelector(':focus')?.dataset.notice;
    list.replaceChildren();
    for(const chip of chips.children)chip.setAttribute('aria-pressed',String(chip.value===state.filter));
    if(state.cursors.length)button(list,'‹ 较新通知',()=>navigate(null),'result-link');
    const groups=noticeGroups(page.items,state.filter);
    if(!groups.size)element(list,'p',page.next_before||state.cursors.length?'本页没有符合条件的通知':
      ({全部:'还没有通知',未读:'通知都已读完',需关注:'暂无需要关注的通知'})[state.filter]);
    for(const [day,rows] of groups) {
      const section=boardSection(list,day,rows.length,'active');
      for(const row of rows)noticeEntry(section,row);
    }
    if(page.next_before)button(list,'更早的通知 ›',()=>navigate(page.next_before),'quiet-button board-more');
    if(focused)list.querySelector(`[data-notice="${focused}"]`)?.focus({preventScroll:true});
    host.scrollTop=state.scroll;
  }
  async function load(cursors) {
    const seq=++request,epoch=workStore.epoch;
    const valid=()=>host.isConnected&&host.board&&request===seq&&epoch===workStore.epoch;
    page=null;list.replaceChildren();element(list,'p','正在读取通知…');
    try {
      const before=cursors.at(-1);
      const data=before?await workStore.request(`/runtime/work-notices?before=${before}`,null,workStore.controller.signal):workStore.notices;
      if(!valid())return;
      state.cursors=cursors;page=data;draw();
    } catch {
      if(!valid())return;
      list.replaceChildren();stateCard(list,'通知暂不可用','请稍后重试','重试',()=>load(cursors),'error');
      button(list,'返回最新通知',()=>load([]));
    }
  }
  function navigate(before) {
    state.scroll=0;
    load(before?[...state.cursors,before]:state.cursors.slice(0,-1));
  }
  for(const key of ['全部','未读','需关注']) {
    const chip=button(chips,key,()=>{state.filter=key;state.scroll=0;load([]);},'board-filter');chip.value=key;
  }
  host.onscroll=()=>{if(page&&host.isConnected&&host.board)state.scroll=host.scrollTop;};
  return latest=>{
    caption.replaceChildren();
    element(caption,'strong',latest.unread?`全部会话 · ${latest.unread} 条未读`:'全部会话 · 已读完');
    const first=latest.items.find(n=>n.session_id===current.id);
    if(first&&latest.by_session[current.id])button(caption,'本会话全部标已读',()=>markNotice(first,'read_through'),'result-link');
    load(state.cursors);
  };
}
function noticeEntry(host,{item,time,tone}) {
  const row=element(host,'div','','notice-entry');
  const open=button(row,'',()=>openNotice(item),'notice-open');open.dataset.notice=item.id;
  const title=item.accessible?item.title||'任务状态更新':'原工作不可访问';
  element(open,'strong',title).title=title;
  element(open,'time',time);
  const meta=element(open,'span','','notice-meta');
  element(meta,'span',states[item.status]||'状态更新','result-kind').dataset.tone=tone;
  if(item.session_id!==current.id)element(meta,'span','其他会话');
  if(item.opened_at)element(meta,'span','已打开成果');
  if(item.desktop_delivery==='sent')element(meta,'span','已发系统通知');
  if(!item.read_at) {
    row.classList.add('unread');open.setAttribute('aria-label',`未读，${open.textContent}`);
    button(row,'标为已读',()=>markNotice(item),'result-link');
  }
}
async function notificationPreferences(host) {
  const box=element(host,'section','','detail-card');element(box,'strong','后台工作通知');
  const choices=element(box,'div','','button-row'),hint=element(box,'small','正在核对…');
  const path='/runtime/work-notices/preferences';
  const load=async mode=>{
    choices.inert=true;
    try {
      const data=await desktopRequest(path,mode?{mode}:null,AbortSignal.timeout(10000));
      for(const choice of choices.children)choice.setAttribute('aria-pressed',String(choice.value===data.mode));
      hint.textContent=!data.available?'当前运行环境未启用系统通知，仍可在应用内查看。':data.mode==='system'?'窗口隐藏或最小化时提醒，遵守系统免打扰。':'不弹出系统通知，仍可在工作台查看。';
    } catch {hint.textContent='设置暂未核实，请重试。';}
    finally {choices.inert=false;}
  };
  for(const [key,text] of Object.entries({system:'跟随系统',quiet:'免打扰',off:'关闭'}))button(choices,text,()=>load(key)).value=key;
  await load();
}
async function openDesktopWork(value) {
  const [id,outcome]=value.split(':').map(Number);
  if(!Number.isSafeInteger(id)||id<1)return;
  setArea('daily');
  if(area!=='daily')return;
  const epoch=workStore.epoch;
  try {
    if(outcome) {
      let before;
      do {
        const page=await desktopRequest('/runtime/work-notices'+(before?`?before=${before}`:''),null,workStore.controller.signal);
        if(epoch!==workStore.epoch)return;
        const notice=page.items.find(i=>i.task_id===id&&i.outcome===outcome);
        if(notice)return openNotice(notice);
        if(before&&page.next_before>=before)break;
        before=page.next_before;
      }while(before);
      throw Error();
    }
    await workStore.initial;
    if(epoch!==workStore.epoch)return;
    const task=workStore.tasks.get(id);
    if(task&&!task.restricted)return workDetail(task);
    show('待我处理');
  } catch {if(epoch===workStore.epoch)$('#notice').textContent='原通知不可用，请在工作台核对最新状态。';}
}
