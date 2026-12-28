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
  const board=current.workView?.['动态'];
  const showingLive=visible==='动态'&&!board?.query&&(!board||board.filter==='概览');
  if(workStore.error){button(island,'重新核对工作',()=>workStore.refresh());return;}
  if((running.length||queued.length) && !showingLive) {
    const summary=[running.length&&`${running.length} 项进行中`,queued.length&&`${queued.length} 项排队中`].filter(Boolean);
    button(island,`${summary.join(' · ')} · ${(running[0]||queued[0]).title}`,()=>{workTab='动态';if(board)Object.assign(board,{filter:'概览',query:'',scroll:0});show('工作环境');});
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
function openWorkTab(tab){
  workTab=tab;show('工作环境',false);
}
async function memoryBoard(host,query=''){
  host.replaceChildren();
  element(host,'p','正在读取记忆…');
  try{
    const {items}=await workspaceTree('knowledge');
    if(!host.isConnected)return;
    host.replaceChildren();
    const tab={view:host,name:'记忆',query,records:items.flatMap(group=>group.records.map(item=>({...item,group:group.name})))};
    if(!tab.records.length){
      stateCard(host,'还没有已确认的记忆','确认保存后，你的偏好、个人信息和项目记忆会出现在这里。','刷新',()=>memoryBoard(host));return;
    }
    renderMemoryTab(tab,()=>memoryBoard(host,tab.query));
  }catch{
    host.replaceChildren();stateCard(host,'记忆暂时无法读取','','重试',()=>memoryBoard(host),'error');
  }
}
function workPanel(parent) {
  parent.dataset.environmentArea='work';
  const tabs=element(parent,'div','','work-tabs');
  tabs.setAttribute('role','group');tabs.setAttribute('aria-label','工作台视图');
  const active=workTab==='通知'?'动态':workTab;
  for(const [key,name] of Object.entries({动态:'任务与成果',定时:'定时成果',记忆:'记忆'})) {
    const item=button(tabs,name,()=>{workTab=key;show('工作环境',false);});
    item.setAttribute('aria-pressed',String(active===key));
  }
  if(workTab==='定时'){
    scheduleLibrary(parent);refreshIsland();return;
  }
  if(workTab==='记忆'){
    memoryBoard(element(parent,'section','','memory-board'));refreshIsland();return;
  }
  element(parent,'section','','work-list');refreshWorkPanel();
}
// Scheduled deliveries come only from the occurrence ledger, not the workspace tree.
function scheduleLibrary(parent) {
  const library=element(parent,'section','','schedule-library');
  const tools=element(library,'div','','library-tools');
  const list=element(library,'div','','library-list');
  const reader=element(parent,'section','','schedule-reader');reader.hidden=true;
  const head=element(reader,'div','','library-tools');
  const preview=element(reader,'div','','file-preview-tab-view');
  const dispose=()=>{
    preview.readController?.abort();
    if(preview.dataset.previewObjectUrl)URL.revokeObjectURL(preview.dataset.previewObjectUrl);
    delete preview.dataset.previewObjectUrl;preview.replaceChildren();
  };
  let origin,position=0;
  button(head,'‹ 定时成果',()=>{
    dispose();reader.hidden=true;library.hidden=false;list.scrollTop=position;
    if(origin?.isConnected)origin.focus({preventScroll:true});else refresh.focus();
  },'result-link');
  const title=element(head,'strong');
  const open=(path,name,source)=>{
    origin=source;position=list.scrollTop;
    library.hidden=true;reader.hidden=false;title.textContent=name;title.title=name;
    preview.scrollTop=0;previewWorkspaceFile(path,name,preview,{readOnly:true});
    head.querySelector('button').focus({preventScroll:true});
  };
  parent.openDocument=open;
  parent.saveView=()=>{dispose();parent.openDocument=parent.saveView=null;};
  element(tools,'strong','按计划查看');
  const load=()=>loadScheduleArtifacts(list,open,renderScheduleLibrary);
  const refresh=button(tools,'刷新',load,'result-link');
  button(tools,'管理计划',()=>show('定时任务'),'result-link');
  load();
}
function renderScheduleLibrary(list,groups,open) {
  const archive=document.createElement('div');archive.className='schedule-artifacts-tree';
  if(!groups.length)element(archive,'p','还没有定时成果。计划生成文件后，会按期次保存在这里。','environment-empty');
  for(const plan of groups){
    const group=element(archive,'section','','library-plan');
    element(group,'h3',plan.title);
    const issue=(host,run)=>{
      const row=element(host,'div','','library-issue');
      const date=element(row,'time',scheduleArtifactTime(run.due));
      if(run.due)date.title=new Date(Number(run.due)*1000).toLocaleString();
      for(const doc of run.documents){
        const item=button(row,'',()=>open(`artifacts/${doc.path}`,doc.name,item),'library-file');
        navIcon(item,'M6 2h8l5 5v15H5V2zM14 2v6h5M9 12h6M9 16h6');
        element(item,'span',doc.name);item.title=doc.name;
      }
    };
    const [latest,...older]=plan.runs;
    if(latest)issue(group,latest);
    if(older.length){
      const more=element(group,'details');element(more,'summary',`往期成果 · ${older.length} 期`);
      more.ontoggle=()=>{
        if(!more.open)return;
        more.ontoggle=null;for(const run of older)issue(more,run);
      };
    }
  }
  list.replaceChildren(archive);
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
  const view=current.workView??={};
  const state=view[tab]??={filter:'概览',query:'',limit:12,scroll:0};
  const controls=element(host,'div','','board-tools');
  const caption=element(controls,'div','','board-caption task-caption');
  const picker=element(caption,'div','','scope-picker');
  const trigger=button(picker,'',()=>toggleScope(scope.hidden),'task-scope');
  navIcon(trigger,'M3 5h18M6 12h12M9 19h6');
  const selectedScope=element(trigger,'strong');
  const scope=element(picker,'div','','scope-menu');scope.hidden=true;
  scope.setAttribute('role','menu');scope.setAttribute('aria-label','任务与成果筛选');
  trigger.setAttribute('aria-haspopup','menu');trigger.setAttribute('aria-expanded','false');
  const options=new Map();
  function toggleScope(open,focus=true){
    scope.hidden=!open;trigger.setAttribute('aria-expanded',String(open));
    if(focus)(open?options.get(state.filter):trigger).focus({preventScroll:true});
    if(open)options.get(state.filter).scrollIntoView({block:'nearest'});
  }
  for(const keys of [['概览','全部'],['进行中','排队中','等你处理','异常','已结束','已收起'],['有文件','有回复']]) {
    const group=element(scope,'div','','scope-group');group.setAttribute('role','group');
    for(const key of keys){
      const option=button(group,key,()=>{select(key);toggleScope(false);},'scope-item');
      option.setAttribute('role','menuitemradio');option.tabIndex=-1;
      options.set(key,option);
    }
  }
  // WebKit can blur the focused item on mouse down, hiding the menu before click.
  picker.onmousedown=e=>{if(e.button===0)e.preventDefault();};
  picker.onfocusout=e=>{if(!picker.contains(e.relatedTarget))toggleScope(false,false);};
  picker.onkeydown=e=>{
    const keys=['ArrowDown','ArrowUp','Home','End','Escape'];
    if(!keys.includes(e.key)||scope.hidden&&e.key==='Escape')return;
    e.preventDefault();e.stopPropagation();
    if(e.key==='Escape'){toggleScope(false);return;}
    if(scope.hidden){toggleScope(true);return;}
    const items=[...options.values()],i=items.indexOf(e.target),last=items.length-1;
    const next={Home:0,End:last,ArrowDown:(i+1)%items.length,ArrowUp:(i+last)%items.length};
    items[next[e.key]].focus();
  };
  const attention=button(caption,'',()=>select('等你处理'),'result-link');
  const back=button(caption,'返回概览',()=>select('概览'),'result-link');
  const notices=button(caption,'',()=>openWorkTab('通知'),'quiet-button task-notices');
  navIcon(notices,'M5 10a7 7 0 0 1 14 0v5l2 3H3l2-3zM10 21h4');
  const noticeLabel=element(notices,'strong');
  const search=button(caption,'',()=>{
    filter.hidden=!filter.hidden;
    if(filter.hidden){filter.value='';filter.oninput();}else filter.focus();
    search.setAttribute('aria-expanded',String(!filter.hidden));
  },'quiet-button task-search');
  navIcon(search,'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0m-2 5 6 6');
  search.title='搜索任务与成果';search.setAttribute('aria-label',search.title);
  const filter=element(controls,'input','','work-search');filter.type='search';filter.hidden=!state.query;
  search.setAttribute('aria-expanded',String(!filter.hidden));
  const bulk=element(host,'button','','result-link');
  filter.placeholder='搜索任务、文件或项目';
  filter.setAttribute('aria-label',filter.placeholder);filter.value=state.query;
  const list=element(host,'div','','board-content');
  list.tabIndex=0;list.setAttribute('role','region');list.setAttribute('aria-label','任务列表');
  const footer=element(host,'footer','','board-footer');
  boardUtilities(footer);
  let records=[];
  const inboxGroups=['等你处理','异常','已收起'];
  const draw=()=>{
    const unread=workStore.notices?.unread||0;
    noticeLabel.textContent=unread?`通知 ${unread}`:'通知';
    notices.classList.toggle('has-unread',unread>0);
    const selected=list.querySelector(':focus')?.dataset.boardKey;
    list.replaceChildren();
    const inbox=inboxGroups.includes(state.filter);
    for(const [key,option] of options)option.setAttribute('aria-checked',String(state.filter===key));
    back.hidden=state.filter==='概览';
    const counts=new Map(inboxGroups.map(key=>[key,visibleBoardRows(records,key,state.query).length]));
    for(const [key,n] of counts)options.get(key).textContent=`${key} (${n})`;
    selectedScope.textContent=options.get(state.filter).textContent;
    trigger.setAttribute('aria-label',`任务与成果筛选：${selectedScope.textContent}`);
    const waiting=counts.get('等你处理'),errors=counts.get('异常');
    attention.hidden=!back.hidden||!(waiting||errors);
    attention.textContent=waiting?`${waiting} 件等你处理`:`${errors} 件异常`;
    attention.onclick=()=>select(waiting?'等你处理':'异常');
    const rows=visibleBoardRows(records,state.filter,state.query);
    const restore=state.filter==='已收起';
    bulk.hidden=!inbox||!rows.length;
    bulk.textContent=`${restore?'恢复':'收起'} ${rows.length} 项`;
    bulk.onclick=()=>tuck(rows,!restore);
    if(inbox&&rows.length)element(list,'p',restore?'恢复后会回到待处理或异常。':'收起仅隐藏提醒，不会批准或取消任务。','task-hint');
    const overview=state.filter==='概览'&&!state.query;
    const live=overview?rows.filter(row=>row.group!=='已结束'):[];
    if(live.length) {
      const section=boardSection(list,'正在处理',live.length,'active');
      for(const row of live)boardTask(section,row,tuck);
    }
    const history=live.length?rows.filter(row=>row.group==='已结束'):rows;
    for(const [day,items] of datedGroups(history.slice(0,state.limit),row=>row.task.updated_at)) {
      const section=boardSection(list,day,null,'queued');
      for(const {item,time} of items)boardTask(section,item,tuck,time);
    }
    if(!rows.length)element(list,'p',overview?'暂无执行中或已结束的任务。':inbox&&!state.query?'这里暂时没有任务。':'没有匹配的任务。');
    boardMore(list,state,history.length,draw);
    if(state.selected)list.querySelector(`[data-board-key="${state.selected}"]`)?.setAttribute('aria-current','true');
    if(selected)list.querySelector(`[data-board-key="${selected}"]`)?.focus({preventScroll:true});
    list.scrollTop=state.scroll;
  };
  const tuck=(rows,hide)=>{
    for(const {key,task} of rows) {
      if(hide)tuckedTasks.set(key,task.revision);
      else tuckedTasks.delete(key);
    }
    saveDesktop(true);draw();
  };
  const select=value=>{state.filter=value;state.limit=12;state.scroll=0;draw();refreshIsland();};
  filter.oninput=()=>{state.query=filter.value;select(state.filter);};
  list.addEventListener('click',event=>{
    const item=event.target.closest('[data-board-key]');
    if(item){state.selected=item.dataset.boardKey;state.scroll=list.scrollTop;}
  },true);
  list.onscroll=()=>{if(list.isConnected&&host.board)state.scroll=list.scrollTop;};
  return rows=>{records=boardRows(rows,current.id);draw();};
}
function boardMore(host,state,total,draw) {
  if(total<=state.limit)return;
  button(host,`再看 ${Math.min(12,total-state.limit)} 项`,()=>{state.limit+=12;draw();},'quiet-button board-more');
}
function boardSection(host,title,total,tone) {
  const section=element(host,'section','','board-section');section.dataset.tone=tone;
  const heading=element(section,'h3',title);if(total!=null)element(heading,'span',String(total));
  return section;
}
const boardIcons={
  completed:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M7.5 12l3 3 6-6',
  '进行中':'M12 2a10 10 0 1 0 10 10M12 6v6l4 2M17 3l1 .6M21 7l.5 1',
  '排队中':'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2',
  '等你处理':'M12 2 4 5v6c0 5 4 9 8 11 4-2 8-6 8-11V5zM12 8v5m0 3v.2',
  '异常':'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 7v6m0 3v.2',
  other:'M4 5h16v14H4zM8 10h8m-8 4h5'
};
function boardTask(host,row,tuck,time) {
  const {task,activity,group,artifacts,canTuck,tucked}=row;
  const entry=element(host,'div','','task-entry');
  const done=task.status==='completed'&&!canTuck;
  const reply=done&&artifacts.length===1&&artifacts[0].kind==='runtime_response'&&artifacts[0].revision===task.desired_revision?artifacts[0]:null;
  const details=()=>workDetail(task,task.initial_authorization?'approval':'overview');
  const open=button(entry,'',reply?()=>workArtifact(task,reply):details,'work-option board-row');
  const tone={'等你处理':'warn','异常':'error','进行中':'active','排队中':'queued'}[group];
  const label=tucked?'已收起':activity.label||states[task.status]||'待核对';
  const icon=navIcon(open,done?boardIcons.completed:boardIcons[group]||boardIcons.other);
  icon.dataset.tone=done?'ok':tone||'quiet';
  open.dataset.boardKey=`task-${task.id}`;open.title=task.title;
  if(done)open.setAttribute('aria-label',`${task.title}，已完成，${reply?'查看回复':'查看详情'}`);
  const body=element(open,'span','','task-copy');
  element(body,'strong',task.title);
  const step=group==='进行中'&&task.steps?.find(s=>s.status==='running');
  const detail=activity.reason||step?.title;
  if(!done)element(body,'span',[label,detail].filter(Boolean).join(' · '),'task-status').dataset.tone=tone||'queued';
  const meta=element(body,'span','','task-info');
  const stamp=element(meta,'time',time??workClock(task));stamp.title=shortTime(task.updated_at);
  if(time==null&&task.timing)stamp.dataset.workClock=task.id;
  if(done&&time&&Number.isFinite(task.timing?.elapsed_seconds))element(meta,'span',`用时 ${workDuration(task.timing.elapsed_seconds)}`);
  if(done&&task.result_revision>1)element(meta,'span',`第 ${task.result_revision} 版`);
  if(reply){
    open.title=`查看回复：${task.title}`;
    const more=button(entry,'⋯',details,'quiet-button task-more');
    more.title='任务详情';more.setAttribute('aria-label',`任务详情：${task.title}`);
    return;
  }
  const line=element(entry,'div','','task-links');
  for(const asset of artifacts)boardAsset(line,task,asset);
  if(canTuck) {
    button(line,task.initial_authorization?'核对授权':group==='异常'?'查看原因':'查看详情',open.onclick,'result-link');
    const action=button(line,tucked?'恢复显示':'收起',()=>tuck([row],!tucked),'result-link task-tuck');
    action.title=tucked?'在最近任务中显示':'从最近任务中收起，不取消工作。有新进展时重新显示。';
    action.setAttribute('aria-label',`${action.textContent}：${task.title}`);
  }
}
function boardAsset(entry,task,asset) {
  const labels={runtime_response:'查看回复',runtime_script_bundle:'脚本压缩包',runtime_edit_snapshot:'修改快照'};
  const name=asset.name||labels[asset.kind]||'查看交付记录';
  const open=button(entry,'',()=>workArtifact(task,asset),'board-asset');
  open.dataset.boardKey=`asset-${asset.id}`;
  open.title=`${name} · ${shortTime(asset.created_at)} · 第 ${asset.revision} 版要求`;
  element(open,'span',name);
  const version=asset.revision!==task.desired_revision?'旧版':asset.version>1?`v${asset.version}`:'';
  element(open,'small',`${version} ↗`);
}
function boardUtilities(host) {
  const actions=element(host,'div','','button-row');
  button(actions,'全部待办',()=>show('待我处理'));button(actions,'执行历史',()=>show('活动'));
  button(actions,'交付记录',()=>show('产物'));
  button(actions,'会话详情',()=>show('对话详情'));
  const sandbox=element(host,'details');const heading=element(sandbox,'summary','运行环境');
  const badge=element(heading,'span','','environment-header-status');
  element(badge,'span','核对中');
  const info=element(sandbox,'p');
  const inspect=async()=>{
    await updateSandbox(badge);
    info.textContent=`沙箱状态：${badge.textContent}`;
    if(badge.isConnected&&badge.classList.contains('error')) {
      sandbox.open=true;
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
    button(caption,'‹ 任务与成果',()=>openWorkTab('动态'),'result-link');
    element(caption,'strong',latest.unread?`全部会话 · ${latest.unread} 条未读`:'全部会话 · 已读完');
    const first=latest.items.find(n=>n.session_id===current.id);
    if(first&&latest.by_session[current.id])button(caption,'本会话全部标已读',()=>markNotice(first,'read_through'),'result-link');
    load(state.cursors);
  };
}
function noticeEntry(host,{item,time}) {
  const attention=['等你处理','异常'].includes(workActivity(item).group);
  const tone=attention?'warn':['completed','succeeded'].includes(item.status)?'ok':'queued';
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
