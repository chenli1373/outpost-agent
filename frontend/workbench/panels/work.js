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
  card.classList.remove('receipt-located');
  requestAnimationFrame(()=>card.classList.add('receipt-located'));
  card.tabIndex=-1;card.focus({preventScroll:true});card.scrollIntoView({block:'center'});
}
function openWorkTab(tab){
  workTab=tab;show('工作环境',false);
}
async function memoryBoard(host,state={filter:'首页',query:'',page:0}) {
  host.replaceChildren();element(host,'p','正在读取记忆…');
  try {
    const profile=await desktopRequest('/memory-profile',null,AbortSignal.timeout(15000));
    const {items,agent_access:agentAccess}=profile;
    if(!host.isConnected)return;
    host.replaceChildren();
    if(!items.length){stateCard(host,'还没有记忆','确认保存后，你的偏好和个人信息会出现在这里。','刷新',()=>memoryBoard(host));return;}
    profileView(host,items,state,agentAccess);
  } catch {
    host.replaceChildren();stateCard(host,'记忆暂时无法读取','','重试',()=>memoryBoard(host,state),'error');
  }
}
function profileView(host,items,state,agentAccess) {
  const active=item=>item.state==='已确认'&&item.group!=='临时要求';
  const groups=['关于你','沟通偏好','工作习惯','兴趣与生活','项目记忆','参考信息'];
  const filters=new Map([['全部',()=>true],['待核对',item=>item.conflict],
    ...groups.map(group=>[group,item=>active(item)&&item.group===group]),
    ['临时要求',item=>item.group==='临时要求'],
    ...['已暂停','已过期','临时覆盖中'].map(status=>[status,item=>item.state===status])]);
  const {field:bar,input:search}=panelSearch(host,'搜索记忆',state.query);
  const body=element(host,'div','','profile-body');
  const refresh=()=>memoryBoard(host,state);
  const go=(filter,page=0)=>{Object.assign(state,{filter,page,query:''});search.value='';draw();host.scrollTop=0;};
  const link=(box,label,meta,action)=>{
    const line=button(box,'',action,'profile-link');element(line,'span',label);element(line,'small',meta);element(line,'span','›');
  };
  function home() {
    const confirmed=items.filter(active);
    const fields=confirmed.filter(i=>i.field&&!i.conflict&&i.scope==='global'&&!i.expires_at).slice(0,4);
    const heading=element(body,'div','','memory-hero');
    const heroText=element(heading,'div'); element(heroText,'span','个人档案','memory-kicker');
    element(heroText,'strong','让 Outpost 更懂你');
    element(heroText,'small','只展示已确认、仍在生效的个人信息；临时要求和项目记忆不会混在这里。');
    const count=element(heading,'div','','memory-hero-count');element(count,'strong',String(confirmed.length));element(count,'small','条已确认');
    if(agentAccess?.agents){
      const access=element(body,'div','','memory-access-card');
      element(access,'strong','记忆会去哪儿');
      element(access,'small','不同 Agent 只会看到与其职责和授权匹配的记忆，不共享私聊原文。');
      const grid=element(access,'div','','memory-access-grid');
      for(const [agent,label] of [['main','总会话'],['companion','主动聊天'],['worker','后台任务']]){
        const item=agentAccess.agents[agent]||{};const card=element(grid,'div','','memory-access-item');
        element(card,'span',label);element(card,'strong',agent==='worker'?'任务快照':item.can_read?'已授权':'未共享');
        element(card,'small',item.summary||'按当前授权和任务范围读取');
      }
    }
    const controls=element(body,'div','','memory-toolbar');
    button(controls,`管理全部 · ${items.length}`,()=>go('全部'),'result-link');
    button(controls,'刷新',refresh,'result-link');
    const sections=element(body,'div','','profile-groups');
    for(const [name,test] of filters){
      if(name==='全部')continue;
      const count=items.filter(test).length;
      if(count)link(sections,name,`${count} 条`,()=>go(name));
    }
    const recent=confirmed.filter(i=>!fields.includes(i)).slice(0,3);
    if(recent.length)element(body,'h3','最近更新');
    for(const item of recent)link(body,item.text,shortTime(item.created_at),()=>inspect(item));
    if(!recent.length&&fields.length)element(body,'small',`最近更新　${shortTime(fields[0].created_at)}`);
  }
  function inspect(item) {
    const pos=host.scrollTop;
    bar.hidden=true;body.replaceChildren();host.scrollTop=0;
    button(body,'‹ 返回',()=>{bar.hidden=false;draw();host.scrollTop=pos;},'result-link');
    element(body,'h3',item.group);element(body,'p',item.text);
    const source={user:'用户记录',ticket:'任务反馈',observation:'观察后确认'}[item.source];
    for(const [name,value] of [['状态',item.state],['范围',item.scope_label],['来源',item.history.length?'用户修改':source],
        ['记录时间',shortTime(item.created_at)],['有效期',memoryExpiry(item.expires_at)]]){
      const row=element(body,'div','','profile-bar');element(row,'small',name);element(row,'span',value||'未记录');
    }
    if(item.history.length){
      const history=element(body,'details');element(history,'summary',`修改历史 · ${item.history.length}`);
      for(const old of item.history){element(history,'small',shortTime(old.created_at));element(history,'p',old.text);}
    }
    const explanation=element(body,'div','','memory-explanation');
    element(explanation,'strong','使用情况');element(explanation,'small','正在核对最近的召回记录…');
    desktopRequest(`/memory-explanation/${item.id}`,null,AbortSignal.timeout(10000)).then(data=>{
      if(!explanation.isConnected)return;explanation.replaceChildren();element(explanation,'strong','使用情况');
      const last=data.last_usage;
      if(last)element(explanation,'small',`${last.scene} · ${shortTime(last.created_at)} · ${last.reason||'已进入上下文'}`);
      else element(explanation,'small',data.not_used_reason||'最近没有使用这条记忆');
      if(data.recent_omissions?.length)element(explanation,'small',`最近有 ${data.recent_omissions.length} 次相关但未使用，通常是预算或上下文空间限制。`);
    }).catch(()=>{if(explanation.isConnected){explanation.replaceChildren();element(explanation,'strong','使用情况');element(explanation,'small','暂时无法核对最近的使用记录');}});
    if(item.conflict_reason){
      const warning=element(body,'div','','memory-conflict');element(warning,'strong','需要核对');element(warning,'small',item.conflict_reason);
    }
    const actions=element(body,'div','','button-row');
    const submit=(op,text)=>memoryAction(item.id,op,actions,{key:item.key,scope:item.scope,kind:item.kind,expires_at:item.expires_at,text},refresh);
    if(item.status==='confirmed'){
      button(actions,'修改',()=>{
        actions.replaceChildren();const input=element(actions,'textarea');input.value=item.text;input.maxLength=2000;input.rows=4;
        input.setAttribute('aria-label','修改记忆内容');input.focus();
        button(actions,'保存',()=>input.value.trim()&&submit('correct',input.value.trim()),'primary');
        button(actions,'取消',()=>inspect(item));
      });
      button(actions,'暂停使用',()=>{if(confirm('暂停后将不再使用这条记忆。继续吗？'))submit('disable');});
    }
    button(actions,'删除',()=>submit('delete'));
  }
  function draw() {
    body.replaceChildren();const q=state.query.trim().toLocaleLowerCase();
    if(!q&&state.filter==='首页'){home();return;}
    const name=state.filter==='首页'?'全部':state.filter;
    const rows=items.filter(filters.get(name)).filter(i=>[i.text,i.group,i.scope_label,i.field?.[0]].join(' ').toLocaleLowerCase().includes(q));
    const head=element(body,'div','','profile-bar');button(head,'‹ 档案',()=>go('首页'),'result-link');
    element(head,'strong',`${name} · ${rows.length}`);
    const size=12,last=Math.max(0,Math.ceil(rows.length/size)-1);state.page=Math.min(state.page,last);
    const selected=new Set();const batch=element(body,'div','','button-row');
    const controls=[];
    async function apply(operation){
      const targets=[...selected];
      if(!confirm(`确定${operation==='delete'?'删除':'暂停使用'}选中的 ${targets.length} 条记忆？`))return;
      host.inert=true;let done=0;
      try {
        for(const id of targets){await desktopRequest('/memory/action',{id,operation});done++;}
      }catch{alert(`已完成 ${done} 条，其余状态请重新核对。`);}
      finally{host.inert=false;if(host.isConnected)refresh();}
    }
    const pause=button(batch,'暂停',()=>apply('disable')),remove=button(batch,'删除',()=>apply('delete'));
    const update=()=>{batch.hidden=!selected.size;pause.disabled=controls.some(([i,c])=>c.checked&&i.status!=='confirmed');remove.textContent=`删除 (${selected.size})`;};
    for(const item of rows.slice(state.page*size,(state.page+1)*size)){
      const row=element(body,'div','','profile-record');
      const check=element(row,'input');check.type='checkbox';check.setAttribute('aria-label',`选择：${item.text}`);controls.push([item,check]);
      check.onchange=()=>{if(check.checked)selected.add(item.id);else selected.delete(item.id);update();};
      const open=button(row,'',()=>inspect(item),'profile-open');element(open,'span',item.text);
      element(open,'small',[item.scope_label,item.group,item.conflict?'待核对':item.state].join(' · '));
    }
    update();
    if(!rows.length)element(body,'p','没有符合条件的记忆');
    if(last){
      const pager=element(body,'div','','profile-bar');const page=n=>{state.page=n;draw();host.scrollTop=0;};
      button(pager,'上一页',()=>page(state.page-1)).disabled=!state.page;
      element(pager,'small',`${state.page+1} / ${last+1}`);button(pager,'下一页',()=>page(state.page+1)).disabled=state.page===last;
    }
  }
  search.oninput=()=>{state.query=search.value;state.page=0;draw();};
  draw();
}
function workPanel(parent) {
  parent.dataset.environmentArea='work';
  const tabs=element(parent,'div','','work-tabs');
  tabs.setAttribute('role','group');tabs.setAttribute('aria-label','工作台视图');
  const active=workTab==='通知'?'动态':workTab;
  for(const [key,name] of Object.entries({动态:'任务与成果',定时:'定时成果',记忆:'记忆'})) {
    const item=button(tabs,name,()=>{workTab=key;show('工作环境',false);});
    item.setAttribute('aria-pressed',String(active===key));
    if(key==='定时'){
      item.dataset.libraryTab='';
      if(active!==key)refreshLibraryBadge();
    }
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
const libraryQuery=payload=>desktopRequest('/runtime/schedules/library/query',payload);
async function refreshLibraryBadge(){
  const tab=panel.querySelector('[data-library-tab]');
  if(!tab||document.hidden||area!=='daily'||tab.pending)return;
  const revision=tab.revision;
  tab.pending=true;
  try{
    const data=await libraryQuery({summary:true});
    if(tab.isConnected&&revision===tab.revision){libraryBadge(tab,data.unread);tab.onSummary?.(data);}
  }catch{/* Keep the last known count until the next refresh. */}
  finally{tab.pending=false;}
}
function libraryBadge(tab,count){
  tab.revision=(tab.revision||0)+1;
  tab.textContent=count?`定时成果 ${count>99?'99+':count}`:'定时成果';
  tab.setAttribute('aria-label',`定时成果，${count} 期未读`);
}
function issueBody(content,heading){
  const first=(content||'').split('\n',1)[0];
  const title=first.trim().replace(/^#{1,6}\s+/,'').replace(/^\*\*(.+)\*\*$/,'$1');
  return title===heading?content.slice(first.length).trimStart():content;
}
function issueDay(seconds,month=false){
  const date=new Date(seconds*1000),today=new Date();
  if(!month){
    if(date.toDateString()===today.toDateString())return '今天';
    today.setDate(today.getDate()-1);
    if(date.toDateString()===today.toDateString())return '昨天';
  }
  return date.toLocaleDateString('zh-CN',{year:'numeric',month:'long',day:month?undefined:'numeric'});
}
function issueStamp(issue){return issue.finished??issue.due;}
function issueLabel(issue){return issue.title||issue.plan_title||issue.documents[0]?.name||'未命名定时成果';}
function issueKey(issue){return `${issue.plan_id}:${issue.due}:${issue.attempt}`;}
function scheduleLibrary(parent){
  const tab=parent.querySelector('[data-library-tab]');
  const library=element(parent,'section','','schedule-library');
  const tools=element(library,'div','','library-tools');
  const filters=element(library,'div','','library-filters');filters.hidden=true;
  const list=element(library,'div','','library-list');
  const footer=element(library,'div','','library-footer');
  const reader=element(parent,'section','','schedule-reader');reader.hidden=true;
  const status=element(parent,'div','','library-note');status.setAttribute('role','status');
  const alive=()=>library.isConnected&&parent.saveView===dispose;
  let view='recent',plan=null,plans=[],counts=[],issues=[],cursor=null,version=0,reading=0,timer;
  let selected=null,origin=null,position=0,preview=null,backToPlans=0,write=Promise.resolve();
  const offsets=new Map();
  const badge=count=>libraryBadge(tab,count);
  const note=text=>{status.textContent=text;};
  const updates=button(library,'有新成果，点击刷新',()=>load(),'result-link');updates.hidden=true;
  tab.onSummary=data=>{
    markAll.disabled=!data.unread;
    const latest=new Map(counts.map(c=>[c.plan_id,c.latest]));
    updates.hidden=!data.plans.some(p=>p.latest>(latest.get(p.plan_id)??-Infinity));
  };
  const segments=element(tools,'div','','library-segments');
  const recent=button(segments,'最近更新',()=>switchView('recent'));
  const grouped=button(segments,'按计划',()=>switchView('plans'));
  const back=button(tools,'‹ 按计划',()=>switchView('plans',null,backToPlans),'result-link');
  const heading=element(tools,'strong');
  const search=button(tools,'',()=>{
    filters.hidden=!filters.hidden;search.setAttribute('aria-expanded',String(!filters.hidden));
    if(!filters.hidden)query.focus();
  });
  search.setAttribute('aria-label','搜索和筛选');search.title='搜索和筛选';
  const lens='M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M15 15l6 6';
  navIcon(search,lens);
  const more=element(tools,'details','','library-more');
  element(more,'summary','•••').setAttribute('aria-label','更多操作');
  const menu=element(more,'div');
  button(menu,'刷新',()=>{more.open=false;load();});
  const markAll=button(menu,'全部标为已读',()=>{more.open=false;mark(null,'all');});
  more.ontoggle=()=>{if(more.open)more.firstChild.focus();};
  more.onfocusout=e=>{if(!more.contains(e.relatedTarget))more.open=false;};
  more.onkeydown=e=>{if(more.open&&e.key==='Escape'){e.stopPropagation();more.open=false;more.firstChild.focus();}};
  const field=element(filters,'div','','library-search');
  navIcon(field,lens);
  const query=element(field,'input');query.type='search';query.maxLength=160;query.setAttribute('aria-label','搜索定时成果');
  const clear=button(field,'',()=>{query.value='';query.focus();load();},'library-clear');
  clear.setAttribute('aria-label','清除关键词');navIcon(clear,'M6 6l12 12M18 6L6 18');
  const scope=element(filters,'div','','library-scope');
  let onlyUnread=false;
  const unread=button(scope,'只看未读',()=>{onlyUnread=!onlyUnread;load();},'library-chip');
  const refine=button(scope,'',()=>setAdvanced(advanced.hidden),'library-chip');
  navIcon(refine,'M3 7h3m5 0h10M3 17h10m5 0h3M11 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0M18 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0');
  const refineTitle=element(refine,'span','筛选');
  const resetFilters=button(scope,'重置',()=>{reset();load();query.focus();},'result-link');
  const advanced=element(filters,'div','','library-advanced');
  function setAdvanced(open){advanced.hidden=!open;refine.setAttribute('aria-expanded',String(open));}
  setAdvanced(false);
  const picker=element(advanced,'select');picker.setAttribute('aria-label','筛选计划');
  const date=label=>{
    const group=element(advanced,'label','','library-date');
    const input=element(group,'input');input.type='date';input.setAttribute('aria-label',label);input.title=label;
    element(group,'span',label);return input;
  };
  const from=date('开始日期'),to=date('结束日期');
  function reset(){query.value=from.value=to.value=picker.value='';onlyUnread=false;setAdvanced(false);}
  query.oninput=e=>{
    clear.hidden=!query.value;clearTimeout(timer);
    if(!e.isComposing)timer=setTimeout(()=>load(),220);
  };
  query.oncompositionend=()=>{clearTimeout(timer);timer=setTimeout(()=>load(),220);};
  filters.onkeydown=e=>{
    if(e.isComposing||e.key!=='Escape')return;
    e.stopPropagation();e.preventDefault();
    if(query.value)clear.click();
    else if(!advanced.hidden){setAdvanced(false);refine.focus();}
    else{search.click();search.focus();}
  };
  for(const input of [picker,from,to])input.onchange=()=>load();
  const manage=button(footer,'管理定时任务',()=>openSchedulePage(true,plan?.id),'result-link');
  const hint=element(footer,'span');
  function switchView(next,target=null,scroll=0){
    if(target)backToPlans=list.scrollTop;
    view=next;plan=target;reset();filters.hidden=true;search.setAttribute('aria-expanded','false');load(false,scroll);
  }
  function criteria(){
    const params={query:query.value.trim(),unread:onlyUnread};
    if(plan||picker.value)params.plan_id=plan?.id||Number(picker.value);
    if(from.value)params.start=new Date(from.value+'T00:00:00').getTime()/1000;
    if(to.value){const end=new Date(to.value+'T00:00:00');end.setDate(end.getDate()+1);params.end=end.getTime()/1000;}
    return params;
  }
  async function load(append=false,scroll=0){
    clearTimeout(timer);const ticket=++version;
    const byPlan=view==='plans';
    segments.hidden=!!plan;heading.hidden=back.hidden=!plan;heading.textContent=plan?scheduleTitle(plan):'';
    recent.setAttribute('aria-pressed',String(view==='recent'));grouped.setAttribute('aria-pressed',String(byPlan));
    picker.hidden=!!plan||byPlan;refine.hidden=byPlan;clear.hidden=!query.value;
    unread.setAttribute('aria-pressed',String(onlyUnread));
    for(const input of [from,to])input.classList.toggle('empty',!input.value);
    query.placeholder=byPlan?'搜索计划':'搜索计划、标题、文件名';
    manage.textContent=plan?'查看计划设置 ›':'管理定时任务 ›';
    const params=criteria();note('');
    const n=Number(Boolean(picker.value))+Number(Boolean(from.value||to.value));
    refineTitle.textContent=n?`筛选 · ${n}`:'筛选';
    refine.classList.toggle('filtered',n>0);
    resetFilters.hidden=!n&&!onlyUnread;
    search.classList.toggle('filtered',Boolean(params.query||onlyUnread||n));
    if(params.start>=params.end){setAdvanced(true);list.replaceChildren();note('开始日期不能晚于结束日期。');return;}
    if(!append){issues=[];cursor=null;list.replaceChildren();hint.textContent='';}
    const busy=element(list,'p','正在读取…','environment-empty');
    try{
      await write;
      if(!alive()||ticket!==version)return;
      const data=await libraryQuery(byPlan?{summary:true}:{...params,cursor});
      if(!alive()||ticket!==version)return;
      const known=new Set(plans.map(p=>p.id));
      const reuse=!filters.hidden&&!byPlan&&data.plans.every(c=>known.has(c.plan_id));
      const available=append||reuse?plans:await readSchedules();
      if(!alive()||ticket!==version)return;
      updates.hidden=true;counts=data.plans;
      const delivered=new Set(counts.map(c=>c.plan_id));
      plans=available.filter(p=>delivered.has(p.id));badge(data.unread);markAll.disabled=!data.unread;
      if(!append){
        const prior=picker.value;picker.replaceChildren(new Option('全部计划',''));
        for(const p of plans)picker.add(new Option(scheduleTitle(p),p.id));picker.value=prior;
      }
      cursor=data.cursor;issues.push(...(data.issues||[]));draw(scroll);
    }catch{
      if(!alive()||ticket!==version)return;
      busy.textContent='暂时无法读取定时成果。';button(busy,'重试',()=>{busy.remove();load(append,scroll);});
    }
  }
  function draw(scroll=0){
    list.replaceChildren();
    if(view==='plans'){
      const byId=new Map(counts.map(c=>[c.plan_id,c]));
      const visible=plans.filter(p=>scheduleTitle(p).toLowerCase().includes(query.value.trim().toLowerCase())&&(!onlyUnread||byId.get(p.id)?.unread));
      visible.sort((a,b)=>(byId.get(b.id)?.latest||0)-(byId.get(a.id)?.latest||0));
      if (visible.length) {
        const active=visible.filter(p=>p.state==='active').length;
        const unread=visible.reduce((sum,p)=>sum+(byId.get(p.id)?.unread||0),0);
        const hero=element(list,'section','','schedule-hero');
        const copy=element(hero,'div','','schedule-hero-copy');
        element(copy,'span','定时成果','memory-kicker');
        element(copy,'strong',active?`${active} 个计划正在运行`:'计划已暂停');
        element(copy,'small',unread?`${unread} 项新成果待查看 · 可按计划继续浏览`:'所有成果都已查看 · 可按计划浏览历史');
        const count=element(hero,'div','','schedule-hero-count');
        element(count,'strong',String(unread));
        element(count,'small','未读成果');
      }
      for(const [label,items] of [['我的计划',visible.filter(p=>p.state==='active')],['已暂停和已取消',visible.filter(p=>p.state!=='active')]]){
        if(!items.length)continue;
        const section=element(list,label==='我的计划'?'section':'details','','library-group');
        element(section,label==='我的计划'?'h4':'summary',label);
        if(section.tagName==='DETAILS')section.open=Boolean(query.value||onlyUnread||!list.querySelector('section'));
        for(const p of items){
          const count=byId.get(p.id);
          const row=button(section,'',()=>switchView('archive',p),'library-plan');
          element(row,'strong',scheduleTitle(p));
          element(row,'span',count?.unread?`${count.unread} 未读`:'›');
          element(row,'small',`${scheduleFrequency(p)} · ${count?`${count.total} 期 · 最近 ${scheduleArtifactTime(count.latest)}`:'还没有成果'}`);
        }
      }
    }else{
      let group='';
      for(const [index,issue] of issues.entries()){
        const stamp=issueStamp(issue),date=issueDay(stamp,!!plan);
        if(date!==group){element(list,'h4',date);group=date;}
        const featured=index<(plan?1:2);
        const row=button(list,'',()=>open(issue,row),`issue-row${featured?' featured':''}`);
        row.dataset.issue=issueKey(issue);
        const info=element(row,'span','','issue-info');
        if(issue.unread)element(info,'span','未读','issue-unread');
        if(issue.title&&!plan)element(info,'span',issue.plan_title);
        element(info,'time',plan?scheduleArtifactTime(stamp):new Date(stamp*1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'}));
        element(row,'strong',issueLabel(issue));
        if(issue.excerpt)element(row,'span',issue.excerpt,'issue-excerpt');
        const files=issue.documents.map(file=>file.name.split('.').pop().toUpperCase());
        const meta=element(row,'span','','issue-info');
        element(meta,'span',[issue.status==='partial'?'部分交付':'',files.slice(0,3).join(' · '),files.length>3?`共 ${files.length} 项`:'',issue.missing?'有文件不可用':''].filter(Boolean).join(' · '));
        element(meta,'span','阅读 ›');
      }
      if(cursor)button(list,'加载更多',e=>{e.currentTarget.remove();load(true,list.scrollTop);},'result-link');
    }
    if(!list.childElementCount){
      const filtered=query.value||from.value||to.value||picker.value;
      const empty=onlyUnread?'没有未读成果。':'暂无定时成果。计划生成文件后，会按期次收录在这里。';
      element(list,'p',filtered?'没有符合条件的成果。':empty,'environment-empty');
    }
    hint.textContent=plan?scheduleFrequency(plan):'';
    list.scrollTop=scroll;
  }
  function mark(issue,action){
    const body=issue?{action,plan_id:issue.plan_id,due:issue.due,attempt:issue.attempt}:{action};
    write=write.then(async()=>{
      const data=await desktopRequest('/runtime/schedules/library/read',body);
      if(!alive())return;
      badge(data.unread);markAll.disabled=!data.unread;
      if(!issue){load();return;}
      issue.unread=action==='unread';
      for(const item of issues)if(issueKey(item)===issueKey(issue))item.unread=issue.unread;
      if(selected&&issueKey(selected)===issueKey(issue)){
        selected.unread=issue.unread;toggle.textContent=issue.unread?'标为已读':'标为未读';
      }
      if(!library.hidden){
        if(onlyUnread)issues=issues.filter(x=>x.unread);
        draw(list.scrollTop);
      }
    }).catch(()=>{if(alive())note('未能同步阅读状态，请刷新后重试。');});
    return write;
  }
  const header=element(reader,'div','','library-tools');
  const close=button(header,'‹ 返回',()=>{
    if(pageOverlay.leaveReader)closeWorkspacePage();
    remember();disposePreview();reading++;selected=null;reader.hidden=true;library.hidden=false;note('');
    if(onlyUnread)issues=issues.filter(x=>x.unread);
    draw(position);
    const source=Array.from(list.querySelectorAll('[data-issue]')).find(row=>row.dataset.issue===origin);
    (source||search).focus({preventScroll:true});
  },'result-link');
  const toggle=button(header,'',()=>mark(selected,selected.unread?'read':'unread'),'result-link');
  const expand=button(header,'专注阅读',()=>{
    if(pageOverlay.leaveReader){closeWorkspacePage();expand.focus();return;}
    const scroll=progress();reader.remove();
    setWorkspacePage('专注阅读');pageOverlay.append(reader);reader.classList.add('reading-wide');
    expand.textContent='退出专注';expand.focus();restore(scroll);
    pageOverlay.leaveReader=()=>{
      const offset=progress();pageOverlay.leaveReader=null;
      parent.insertBefore(reader,status);reader.classList.remove('reading-wide');expand.textContent='专注阅读';restore(offset);
    };
  },'result-link');
  const body=element(reader,'div','','issue-body');
  const paging=element(reader,'div','','library-footer');
  const older=button(paging,'‹ 上一期',()=>navigateIssue(selected,'older'),'result-link');
  const newer=button(paging,'下一期 ›',()=>navigateIssue(selected,'newer'),'result-link');
  const progress=()=>body.scrollTop/Math.max(1,body.scrollHeight-body.clientHeight);
  const restore=fraction=>{body.scrollTop=fraction*(body.scrollHeight-body.clientHeight);};
  function remember(){if(selected&&preview?.dataset.loaded)offsets.set(preview.dataset.loaded,progress());}
  function disposePreview(){
    if(!preview)return;
    preview.readController?.abort();
    if(preview.dataset.previewObjectUrl)URL.revokeObjectURL(preview.dataset.previewObjectUrl);
    preview=null;
  }
  function dispose(){
    ++reading;++version;clearTimeout(timer);disposePreview();parent.openIssue=parent.saveView=null;
  }
  async function navigateIssue(issue,direction,path){
    const token=++reading;
    try{
      const data=await libraryQuery({plan_id:issue.plan_id,due:issue.due,direction});
      if(!alive()||token!==reading)return;
      if(!data.issues.length){note('未找到这一期，请刷新后重试。');return;}
      open(data.issues[0],null,path);
    }catch{if(alive()&&token===reading)note('暂时无法读取这期成果。');}
  }
  parent.saveView=dispose;
  parent.openIssue=(plan_id,due,path)=>navigateIssue({plan_id,due},'exact',path);
  function open(issue,source,path){
    if(source){position=list.scrollTop;origin=source.dataset.issue;}
    remember();++reading;
    disposePreview();selected=issue;note('');
    library.hidden=true;reader.hidden=false;body.replaceChildren();close.focus({preventScroll:true});
    older.disabled=!issue.older;newer.disabled=!issue.newer;
    toggle.textContent=issue.unread?'标为已读':'标为未读';
    const article=element(body,'article');
    if(issue.title)element(article,'small',issue.plan_title);
    element(article,'h2',issueLabel(issue));
    element(article,'time',scheduleArtifactTime(issueStamp(issue))+(issue.status==='partial'?' · 部分交付':''));
    preview=element(article,'div','','file-preview-tab-view');
    const files=element(article,'section','','issue-files');
    const docs=issue.documents;
    let firstRead=true;
    const loadFile=async doc=>{
      remember();delete preview.dataset.loaded;
      const token=++reading;
      for(const item of files.querySelectorAll('button[data-kind]'))item.setAttribute('aria-pressed',String(item.dataset.kind===doc.kind));
      body.scrollTop=0;
      const ok=await previewWorkspaceFile('artifacts/'+doc.path,doc.name,preview,{readOnly:true,heading:issueLabel(issue)});
      if(!alive()||token!==reading||!preview?.isConnected)return;
      if(ok){
        preview.dataset.loaded=issueKey(issue)+':'+doc.kind;
        restore(offsets.get(preview.dataset.loaded)||0);
        if(firstRead&&issue.unread)mark(issue,'read');
        firstRead=false;
      }else button(preview,'重新读取',()=>navigateIssue(issue,'exact',doc.path),'result-link');
    };
    if(docs.length){
      element(files,'h4','本期文件');
      for(const doc of docs){
        const file=button(files,doc.name,()=>loadFile(doc),'issue-file');file.dataset.kind=doc.kind;
      }
      loadFile(docs.find(d=>d.path===path)||docs.find(d=>d.kind==='markdown')||docs[0]);
    }
    if(issue.missing){element(files,'p',`${issue.missing} 个文件已移动或暂不可用。`);button(files,'重试',()=>navigateIssue(issue,'exact'),'result-link');}
    const record=element(article,'details','','issue-record');element(record,'summary','本期执行记录');
    for(const [label,time] of [['计划时间',issue.due],['开始时间',issue.started],['完成时间',issue.finished]])if(time)element(record,'p',`${label}　${new Date(time*1000).toLocaleString('zh-CN')}`);
    element(record,'p',runLabels[issue.status]||'状态待核对');
    if(issue.reason)element(record,'p',scheduleReasonText(issue.reason));
    button(record,'查看计划',()=>openSchedulePage(true,issue.plan_id),'result-link');
  }
  load();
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
    if(String(task.revision)!==detail.dataset.revision && !detail.querySelector('.work-decision:focus-within')) {
      workDetail(task,'overview',detail);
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
  for(const keys of [['概览'],['进行中','排队中','等你处理','已完成','异常','已暂停','已取消'],['有文件','有回复','已收起']]) {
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
  const back=button(caption,'返回',()=>select('概览'),'result-link');
  const notices=button(caption,'',()=>openWorkTab('通知'),'quiet-button task-notices');
  navIcon(notices,'M5 10a7 7 0 0 1 14 0v5l2 3H3l2-3zM10 21h4');
  const noticeLabel=element(notices,'strong');
  const search=button(caption,'',()=>toggleSearch(field.hidden),'quiet-button task-search');
  navIcon(search,'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M15 15l6 6');
  search.title='搜索任务与成果';search.setAttribute('aria-label',search.title);
  const {field,input:filter,reset}=panelSearch(controls,'搜索任务、文件或项目',state.query,()=>toggleSearch(false));
  field.hidden=!state.query;
  search.setAttribute('aria-expanded',String(!field.hidden));
  function toggleSearch(open){
    if(!open&&filter.value)reset();
    field.hidden=!open;
    search.setAttribute('aria-expanded',String(open));
    (open?filter:search).focus();
  }
  const bulk=element(host,'button','','result-link');
  const list=element(host,'div','','board-content task-timeline');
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
    const expanded=list.querySelector('.task-more[open] summary')?.dataset.boardKey;
    list.replaceChildren();
    const inbox=inboxGroups.includes(state.filter);
    const choices=state.query?[]:current.messages.filter(taskChoice);
    list.choiceIds=choices.map(m=>m.id).join(',');
    const waiting=visibleBoardRows(records,'等你处理',state.query).length+choices.length;
    for(const [key,option] of options){
      option.setAttribute('aria-checked',String(state.filter===key));
      const title=key==='概览'?'全部任务':key;
      if(state.filter===key)selectedScope.textContent=title;
      option.textContent=title;
      if(key!=='概览')element(option,'span',String(key==='等你处理'?waiting:visibleBoardRows(records,key,state.query).length));
    }
    back.hidden=state.filter==='概览';
    trigger.setAttribute('aria-label',`任务与成果筛选：${selectedScope.textContent}`);
    const rows=visibleBoardRows(records,state.filter,state.query);
    const restore=state.filter==='已收起';
    bulk.hidden=!inbox||!rows.length;
    bulk.textContent=`${restore?'恢复':'收起'} ${rows.length} 项`;
    bulk.onclick=()=>tuck(rows,!restore);
    if(inbox&&rows.length)element(list,'p',restore?'恢复后会回到待处理或异常。':'收起仅隐藏提醒，不会批准或取消任务。','task-hint');
    const overview=state.filter==='概览'&&!state.query;
    const live=[],history=[];
    for(const row of rows){
      const running=overview&&['进行中','排队中'].includes(row.group);
      (running?live:history).push(row);
    }
    const observations=boardSuggestions(records,workStore.suggestions||[]);
    const render=(section,row,time)=>boardTask(section,row,tuck,time,
      observations.filter(item=>item.task_ids?.some(id=>Number(id)===row.task.id)));
    if(live.length){
      const section=boardSection(list,'正在进行',live.length,'active');
      for(const row of live)render(section,row);
    }
    if(overview&&waiting){
      const pending=button(list,'',()=>select('等你处理'),'board-pending');
      navIcon(pending,boardIcons['排队中']);
      element(pending,'strong','等你处理');element(pending,'span',String(waiting));
    }
    const choosing=state.filter==='等你处理'&&choices.length;
    if(choosing){
      const section=boardSection(list,'待选择任务',null,'attention');
      for(const message of choices){
        const names=message.blocks[0].items.map(item=>item.title).join(' / ');
        button(section,names,()=>openTaskChoice(message),'work-option pending-choice');
      }
    }
    for(const [day,items] of datedGroups(history.slice(0,state.limit),row=>row.task.updated_at)) {
      const section=boardSection(list,day,null,'queued');
      for(const {item,time} of items)render(section,item,time);
    }
    if(!rows.length&&!choosing&&!(overview&&waiting)) {
      const empty=records.some(row=>row.tucked)?'可在「已收起」查看之前的提醒。':'暂无任务。';
      element(list,'p',overview?empty:inbox&&!state.query?'这里暂时没有任务。':'没有匹配的任务。');
    }
    boardMore(list,state,history.length,draw);
    if(expanded){
      const toggle=list.querySelector(`[data-board-key="${expanded}"]`);
      if(toggle)toggle.parentElement.open=true;
    }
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
  list.syncChoices=()=>{
    if(!state.query&&list.choiceIds!==current.messages.filter(taskChoice).map(m=>m.id).join(','))draw();
  };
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
async function controlObservation(item,action){
  const epoch=workStore.epoch;
  try {
    await workStore.request('/runtime/work-observations/control',{
      suggestion_id:item.id,revision:item.revision,action,
      ...(action==='snooze'?{snooze_minutes:60}:{}),
    },workStore.controller.signal);
    if(epoch!==workStore.epoch)return;
    $('#notice').textContent=action==='snooze'?'将在一小时后提醒。':'已忽略提醒，未取消任务。';
    await workStore.refresh();
  } catch {if(epoch===workStore.epoch)$('#notice').textContent='提醒暂时无法更新，请稍后重试。';}
}
function boardActions(entry,row,tuck,observations,details){
  const {task,canTuck,tucked}=row;
  const more=element(entry,'details','','task-more');
  const toggle=element(more,'summary','…');
  toggle.setAttribute('aria-label',`${task.title}，更多操作`);
  toggle.dataset.boardKey=`more-${task.id}`;
  const actions=element(more,'div','','task-actions');
  const add=(name,action)=>button(actions,name,()=>{more.open=false;action();},'quiet-button');
  add('查看详情',details);
  if(task.can_edit_requirements)add(task.block_reason==='user_input_required'?'回答问题':'补充要求',()=>requirementEditor(task));
  if(['failed','interrupted'].includes(task.status)&&task.source_session_id===current.id){
    add('重新执行',async()=>{
      const epoch=workStore.epoch;
      try{
        const data=await readActivity('/'+task.id);
        if(epoch!==workStore.epoch||!entry.isConnected)return;
        if(data.status===task.status&&data.actions?.includes('retry'))await lifecycle(task,'retry');
        else details();
      }catch{if(epoch===workStore.epoch)$('#notice').textContent='无法核对任务状态，请稍后再试。';}
      finally{if(epoch===workStore.epoch)workStore.refresh();}
    });
  }
  if(canTuck)add(tucked?'恢复显示':'收起任务',()=>tuck([row],!tucked));
  for(const item of observations){
    const related=item.task_ids.map(id=>workStore.tasks.get(Number(id))).filter(t=>t&&!t.restricted&&t.id!==task.id);
    if(related.length||observations.length>1||!row.activity.reason)element(actions,'small',[item.label,item.reason].filter(Boolean).join(' · '));
    for(const other of related)add(`关联任务：${other.title}`,()=>workDetail(other));
    add('一小时后提醒',()=>controlObservation(item,'snooze'));
    add('忽略提醒',()=>controlObservation(item,'dismiss'));
  }
  more.onkeydown=e=>{if(e.key==='Escape'&&more.open){e.stopPropagation();more.open=false;toggle.focus();}};
  more.onfocusout=e=>{if(e.relatedTarget&&!more.contains(e.relatedTarget))more.open=false;};
  more.ontoggle=()=>{
    if(!more.open||!more.isConnected)return;
    const list=entry.closest('.board-content');
    for(const other of list.querySelectorAll('.task-more[open]'))if(other!==more)other.open=false;
    if(more.contains(document.activeElement))more.scrollIntoView({block:'nearest'});
  };
}
function boardTask(host,row,tuck,time,observations){
  const {task,activity,group,artifacts,tucked}=row;
  const done=task.status==='completed',live=['进行中','排队中'].includes(group);
  const label=activity.label||states[task.status]||'待核对';
  const details=()=>workDetail(task,task.initial_authorization?'approval':'overview');
  const entry=element(host,'div','','task-entry');
  const open=button(entry,'',details,'board-row');
  open.dataset.boardKey=`task-${task.id}`;
  open.title=[task.title,task.source_session_id&&task.source_session_id!==current.id?'来自其他会话':''].filter(Boolean).join(' · ');
  open.setAttribute('aria-label',`${open.title}，${label}，查看详情`);
  const icon=navIcon(open,done?boardIcons.completed:boardIcons[group]||boardIcons.other);
  icon.dataset.tone=done?'ok':({'等你处理':'warn','异常':'error','进行中':'active'})[group]||'quiet';
  element(open,'strong',task.title);
  const stamp=element(open,'time',live?workClock(task,true)||label:time);stamp.title=shortTime(task.updated_at);
  if(live&&task.timing)stamp.dataset.workClock=task.id;
  const line=element(entry,'div','','task-result');
  const {files,replies}=splitDeliveries({...task,artifacts});
  if(done&&files.length){
    const first=files[0];
    const file=button(line,'',()=>workArtifact(task,first),'task-file');
    navIcon(file,'M6 2h8l5 5v15H6zM14 2v6h5M9 12h7M9 16h5');
    element(file,'span',first.name||'查看文件');file.title=first.name||'查看文件';
    file.dataset.boardKey=`asset-${first.id}`;
    if(files.length>1)button(line,`另有 ${files.length-1} 份`,details,'result-link');
  }else if(done){
    const reply=replies[0];
    button(line,reply?'查看回复':'查看交付记录',reply?()=>workArtifact(task,reply):details,'result-link');
  }else{
    const active=live&&task.recent_tools?.findLast(t=>t.status==='dispatched');
    const step=live&&task.steps?.find(s=>s.status==='running');
    const reason=task.question_title||activity.reason||step?.title||task.failure_reason_text||observations[0]?.reason;
    const text=active?`正在${toolLabel(active.tool)}`:[tucked?'已收起':label,reason?.split(/[。\n]/)[0]].filter(Boolean).join(' · ');
    const info=button(line,text,details,'task-note');info.title=reason||text;
    if(group==='等你处理'&&task.source_session_id&&task.source_session_id!==current.id)
      button(line,'回来源会话',()=>{if(!busyFor('daily'))switchMainSession(task.source_session_id);},'result-link');
    else if(task.initial_authorization)button(line,'核对授权',details,'result-link');
    else if(group==='等你处理'&&task.status==='running')button(line,'查看待办',()=>show('待我处理'),'result-link');
    else if(task.block_reason==='user_input_required'&&task.can_edit_requirements)button(line,'回答',()=>requirementEditor(task),'result-link');
  }
  boardActions(entry,row,tuck,observations,details);
}
function boardAsset(entry,task,asset) {
  const labels={runtime_response:'查看回复',runtime_script_bundle:'脚本压缩包',runtime_edit_snapshot:'修改快照'};
  const name=asset.name||labels[asset.kind]||'查看交付记录';
  const open=button(entry,'',()=>workArtifact(task,asset),'board-asset');
  open.dataset.boardKey=`asset-${asset.id}`;
  open.title=`${name} · ${shortTime(asset.created_at)} · 第 ${asset.revision} 版要求`;
  element(open,'span',name);
  const version=asset.before_question?'补充前':asset.revision!==task.desired_revision?'旧版':asset.version>1?`v${asset.version}`:'';
  element(open,'small',`${version} ↗`);
}
function boardUtilities(host) {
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
function workPage(title,back=null) {
  show('工作环境',false);panel.replaceChildren();
  const head=element(panel,'header');button(head,back?'‹ 任务详情':workTab==='通知'?'‹ 通知':'‹ 任务与成果',back||(()=>show('工作环境',false)));button(head,'关闭',()=>show(''));
  element(panel,'h3',title);
  panel.scrollTop=0;refreshIsland();
  return element(panel,'section','','work-view');
}
function initialDecision(host,task) {
  const binding=task.initial_authorization&&task.status==='blocked'?task.initial_authorization:null;
  if(!binding)return;
  if(task.source_session_id&&current.id!==task.source_session_id){
    button(host,'回来源会话核对授权',()=>{if(!busyFor('daily'))switchMainSession(task.source_session_id);},'result-link');
    return;
  }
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
async function readDelivery(task,asset) {
  const path=`/${task.id}/${asset.artifact_id||asset.id}`;
  if(asset.kind==='runtime_file') {
    const response=await fetch('/artifact-file'+path,{headers:{'X-Preview':key,'X-Session':stamp},signal:AbortSignal.timeout(15000)});
    if(!response.ok)throw Error('文件暂不可用');
    return response.text();
  }
  const {content}=await readActivity(path);
  if(typeof content!=='string')throw Error('原始内容不可用');
  return content;
}
function renderDelivery(host,asset,content) {
  if(asset.kind!=='runtime_file'||/\.(md|markdown)$/i.test(asset.name||''))readReply(element(host,'div','','message-text'),content);
  else if(deliveryInfo(asset).icon==='</>')codeBlock(host,content,asset.name.split('.').pop());
  else element(host,'pre',content,'file-original');
}
function detailState(host) {
  return {scroll:host.scrollTop,selected:host.dataset.selected,back:host.returnTo,
    open:new Set(Array.from(host.querySelectorAll('details[open]'),n=>n.dataset.section))};
}
function detailReturn(host,task) {
  if(host?.dataset.detail!==String(task.id))return null;
  const saved=detailState(host),epoch=workStore.epoch;
  return ()=>{
    const latest=workStore.tasks.get(task.id);
    if(epoch!==workStore.epoch||workStore.error||!latest||latest.restricted)return show('工作环境',false);
    workDetail(latest,'overview',null,saved);
  };
}
function splitDeliveries(task) {
  const files=[],replies=[],older=[];
  for(const asset of task.artifacts){
    const group=asset.revision!==task.desired_revision?older:asset.kind==='runtime_response'?replies:files;
    group.push(asset);
  }
  return {files,replies,older};
}
function deliveryExcerpt(text,withFiles){
  const limit=withFiles?160:540;
  if(text.length<=limit)return text;
  const head=text.slice(0,limit);
  const end=head.lastIndexOf('\n\n');
  if(end>limit/3)return head.slice(0,end);
  return taskExcerpt(text)||head+'…';
}
function acceptResult(host,task,asset,status) {
  const action=button(host,'接受这份结果',async()=>{
    action.disabled=true;
    try {
      const result=await desktopRequest('/artifact-action',{task_id:task.id,artifact_id:asset.id});
      if(result.accepted!==true||result.task_id!==task.id||result.artifact_id!==asset.id)throw Error();
      status.textContent='已接受';
      action.remove();
    } catch {
      status.textContent='接受状态待核实，请刷新';
      action.disabled=false;
    }
    await workStore.refresh();
  },'secondary');
}
async function deliveryReply(host,task,asset,withFiles,saved) {
  const box=element(host,'section','','delivery-reading');
  const hint=element(box,'small','正在读取回复…');
  try {
    const text=await readDelivery(task,asset);
    if(!box.isConnected)return;
    hint.remove();
    const tools=element(box,'div','','reading-tools');
    if(withFiles)element(tools,'strong','交付说明');
    if(asset.status==='accepted')element(tools,'span','✓ 已接受','delivery-accepted');
    else if(asset.status==='ready'&&!task.restricted){
      const status=element(tools,'small');status.setAttribute('role','status');
      acceptResult(tools,task,asset,status);
    }
    copyText(tools,text,'复制全文');
    const full=parent=>{
      const content=element(parent,'div');renderDelivery(content,asset,text);
      for(const table of content.querySelectorAll('table')){
        const tsv=Array.from(table.rows,row=>Array.from(row.cells,cell=>cell.textContent).join('\t')).join('\n');
        copyText(table.parentElement,tsv,'复制表格');
      }
    };
    const short=deliveryExcerpt(text,withFiles);
    if(short===text){full(box);return;}
    const fold=element(box,'details','','reading-fold');fold.dataset.section=`reply-${asset.id}`;
    const toggle=element(fold,'summary');
    const body=element(box,'div','','reading-body');
    renderDelivery(body,asset,short);
    const update=()=>{
      toggle.textContent=fold.open?'收起全文':'展开全文';
      body.hidden=fold.open;
      if(fold.open&&fold.childElementCount===1)full(fold);
    };
    fold.open=saved?.open.has(fold.dataset.section)||false;update();fold.ontoggle=update;
  }catch{
    box.replaceChildren();button(box,'回复暂不可用，打开原始回复',()=>workArtifact(task,asset));
  }
}
function deliveryBrowser(host,task,files,saved) {
  const browser=element(host,'section','','delivery-browser');
  const choices=[];
  const title=element(browser,'div','','delivery-select');
  const stage=element(browser,'div','','delivery-stage');
  const list=element(browser,'div','','delivery-list');
  let index=Math.max(0,files.findIndex(a=>String(a.id)===saved?.selected));
  const select=async i=>{
    index=i;const asset=files[i],info=deliveryInfo(asset);
    host.dataset.selected=asset.id;
    choices.forEach((choice,k)=>choice.setAttribute('aria-pressed',String(k===i)));
    if(choices.length){title.firstChild.textContent=`${i+1} / ${files.length} 项成果`;if(i>=3)list.querySelector('details').open=true;}
    stage.replaceChildren();
    const open=()=>info.preview?workArtifact(task,asset):detail(task);
    const frame=element(stage,'div','','delivery-frame');
    const infoRow=element(stage,'div','','delivery-info');deliveryIcon(infoRow,info.icon,info.color);
    const label=element(infoRow,'div');element(label,'strong',info.name);
    element(label,'small',info.type+(asset.version>1?` · v${asset.version}`:''));
    const actions=element(stage,'div','','delivery-actions');
    button(actions,info.preview?'打开预览':'查看交付记录',open,'secondary');
    if(!info.preview){frame.remove();element(label,'small','此格式暂不支持预览');return;}
    const more=element(actions,'details','','delivery-more');
    element(more,'summary','···').setAttribute('aria-label','更多文件操作');
    const menu=element(more,'div');button(menu,'交付与另存为',()=>detail(task));
    more.onfocusout=e=>{if(!more.contains(e.relatedTarget))more.open=false;};
    more.ontoggle=()=>{if(more.open)more.firstChild.focus({preventScroll:true});};
    more.onkeydown=e=>{
      if(e.key!=='Escape'||!more.open)return;
      e.stopPropagation();more.open=false;more.firstChild.focus();
    };
    frame.textContent='正在读取文件…';
    try {
      const content=await readDelivery(task,asset);
      if(!frame.isConnected)return;
      frame.replaceChildren();
      const paper=element(frame,'div','','delivery-paper');paper.inert=true;paper.setAttribute('aria-hidden','true');
      if(content)renderDelivery(paper,asset,content.slice(0,1600));else paper.textContent='空文件';
      button(frame,'',open,'delivery-cover').setAttribute('aria-label',`预览 ${info.name}`);
      copyText(menu,content,'复制正文');
    }catch{frame.textContent='文件暂不可用';button(frame,'重试',()=>select(i));}
  };
  if(files.length>1){
    element(title,'span').setAttribute('aria-live','polite');
    for(const [delta,label] of [[-1,'上一个文件'],[1,'下一个文件']])button(title,delta<0?'‹':'›',()=>select((index+delta+files.length)%files.length)).setAttribute('aria-label',label);
    let target=list;
    files.forEach((asset,i)=>{
      if(i===3){target=element(list,'details');target.dataset.section='more-files';element(target,'summary',`其他 ${files.length-3} 项`);target.open=saved?.open.has('more-files')||false;}
      choices.push(button(target,deliveryInfo(asset).name,()=>select(i),'delivery-choice'));
    });
  }
  return select(index);
}
const recordIcons={
  steps:'M5 5h14M5 12h14M5 19h14M2 5h.1M2 12h.1M2 19h.1',
  usage:'M12 3a9 9 0 1 0 9 9h-9zM15 2v7h7a8 8 0 0 0-7-7z',
  history:'M3 5v5h5M3 10a9 9 0 1 1 2 8M12 7v5l4 2',
  sources:'M10 14l4-4M7 11l-2 2a4 4 0 0 0 6 6l2-2M17 13l2-2a4 4 0 0 0-6-6l-2 2',
  technical:'M7 6l-5 6 5 6M17 6l5 6-5 6M14 4l-4 16'
};
function workDetail(task,tab='overview',previous=null,saved=null,back=null) {
  if(previous)saved=detailState(previous);
  const pending=[];
  const host=previous||workPage(task.title,back||saved?.back);
  host.returnTo=back||saved?.back;
  if(previous){host.replaceChildren();host.previousElementSibling.textContent=task.title;}
  Object.assign(host.dataset,{detail:task.id,revision:task.revision});
  const hasInitialAuthorization=task.initial_authorization&&task.status==='blocked';
  const needsInput=task.status==='blocked'&&(task.block_reason||task.attempts?.at(-1)?.reason)==='user_input_required';
  const activity=workActivity(task),live=['进行中','排队中'].includes(activity.group);
  const completed=task.status==='completed'&&!hasInitialAuthorization;
  const meta=element(host,'div','','work-meta task-summary');
  const waiting=completed&&task.desired_revision>1&&task.desired_revision>task.applied_revision;
  host.classList.toggle('delivery',completed);
  host.previousElementSibling.classList.toggle('delivery-heading',completed);
  meta.dataset.tone=completed&&!waiting?'ok':live?'active':'warn';
  element(meta,'span',waiting?'上一版已完成':activity.label||states[task.status]||'待核对','work-chip');
  if(task.source_session_id&&task.source_session_id!==current.id)
    element(meta,'span','来自其他会话','task-origin');
  element(meta,'time',shortTime(task.updated_at));
  if(task.timing?.phase==='finished')element(meta,'span',`用时 ${workDuration(task.timing.elapsed_seconds)}`);
  else if(task.timing)element(meta,'span',workClock(task)).dataset.workClock=task.id;
  if(task.desired_revision>1||waiting)element(host,'small',`要求第 ${task.desired_revision} 版 · ${task.applied_revision===task.desired_revision?'已采用':'尚未采用'}`);
  if(activity.reason)element(host,'p',activity.reason);
  if(completed&&activity.outcome)element(meta,'span',activity.outcome);
  if(task.partial_files?.length){
    element(host,'small','本版已保留的文件 · 尚未完成全部交付');
    const partial=element(host,'div','','task-links');
    for(const asset of task.partial_files)boardAsset(partial,task,asset);
  }
  if(needsInput&&task.pending_question)readReply(element(host,'div','','work-question message-text'),task.pending_question);
  initialDecision(host,task);
  if(!hasInitialAuthorization){
    if(activity.group==='异常'||task.status==='paused')button(host,'查看执行记录与可用操作',()=>detail(task),'result-link');
    else if(activity.group==='等你处理')button(host,'查看待办',()=>show('待我处理'),'result-link');
  }
  let records=host;
  function section(id,label,render,opened=false,summary='') {
    const fold=element(records,'details','','task-section');fold.dataset.section=id;
    const header=element(fold,'summary');
    if(completed)navIcon(header,recordIcons[id]);
    element(header,'span',label);
    if(summary)element(header,'span',summary,'record-value');
    const content=element(fold,'div');
    const load=()=>{
      if(!fold.open||content.hasChildNodes()||fold.loading)return;
      fold.loading=true;
      pending.push(render(content));
    };
    fold.ontoggle=load;
    fold.open=saved?saved.open.has(id):opened||tab===id;
    load();

  }
  const steps=task.steps||[];
  const progress=()=>{
    if(!steps.length)return;
    const done=steps.filter(s=>['completed','succeeded'].includes(s.status)).length;
    section('steps','执行过程',box=>{
      for(const step of steps){
        const finished=['completed','succeeded'].includes(step.status);
        const label=finished?'已完成':step.status==='running'?(activity.label||'待核对'):step.status==='pending'?'等待中':states[step.status]||'待核对';
        const row=element(box,'div','','step-line');element(row,'span',step.title);element(row,'small',finished?'✓ 已完成':label);
        if(finished)row.dataset.tone='ok';
      }
    },live,`${done} / ${steps.length} 步`);
  };
  if(live)progress();
  if(completed){
    const {files,replies,older}=splitDeliveries(task);
    if(files.length)pending.push(deliveryBrowser(host,task,files,saved));
    for(const asset of replies)pending.push(deliveryReply(host,task,asset,files.length>0,saved));
    if(older.some(asset=>asset.before_question)){
      const savedFiles=element(host,'section','','task-results');
      element(savedFiles,'strong','补充前已保存');
      for(const asset of older.filter(a=>a.before_question))boardAsset(savedFiles,task,asset);
    }
    const history=older.filter(a=>!a.before_question);
    if(history.length){
      const old=element(host,'details','','delivery-old');old.dataset.section='older';
      element(old,'summary',`历史成果 · ${history.length} 项`);
      for(const asset of history)boardAsset(old,task,asset);
      old.open=saved?.open.has('older')||false;
    }
    if(!task.artifacts.length)element(host,'p','没有可预览的交付记录。');
    element(host,'h4','任务记录','record-title');
    records=element(host,'div','','delivery-records');
  }else if(task.artifacts.length){
    const results=element(host,'section','','task-results');
    element(results,'strong','已有成果');
    for(const asset of task.artifacts.filter(a=>a.kind!=='runtime_response'))boardAsset(results,task,asset);
    for(const asset of task.artifacts.filter(a=>a.kind==='runtime_response')){
      const old=asset.revision!==task.desired_revision;
      if(!old)replyExcerpt(element(results,'div','','message-text'),task,asset);
      button(results,old?`旧版回复 · 第 ${asset.revision} 版 ↗`:'查看完整回复 ↗',()=>workArtifact(task,asset),'result-link');
    }
  }
  if(!live)progress();
  section('usage','时间与用量',box=>loadWorkDetailSection(box,task,'usage'),false,workTokens(task.usage));
  section('history','任务要求与修改历史',box=>loadWorkDetailSection(box,task,'history'),false,task.desired_revision?`第 ${task.desired_revision} 版`:'');
  if(task.depends_on?.length)section('sources','前置任务',box=>{
    for(const id of task.depends_on){
      const source=workStore.tasks.get(id);
      if(source&&!source.restricted)button(box,source.title,()=>workDetail(source,'overview',null,null,detailReturn(host,task)),'result-link');
      else element(box,'small','前置任务不可查看');
    }
  });
  section('technical','技术记录',box=>{
    button(box,'执行记录与交付操作',()=>detail(task),'result-link');
  },false,task.tool_calls!=null?`${task.tool_calls} 次工具调用`:'');
  const footer=previous?host.nextElementSibling:element(panel,'div','','task-footer');footer.replaceChildren();
  if(!hasInitialAuthorization)requirementAction(footer,task,'primary');
  if(task.latest_receipt)button(footer,'回到对话',()=>locateReceipt(task));
  if(tab!=='overview'){
    const target=records.querySelector(`[data-section="${tab}"]`);
    if(target)Promise.allSettled(pending).then(()=>{
      if(target.isConnected&&target.open)target.querySelector('summary').scrollIntoView({block:'start'});
    });
  }
  if(saved?.scroll){
    host.scrollTop=saved.scroll;
    const start=host.scrollTop;
    Promise.allSettled(pending).then(()=>{if(host.isConnected&&host.scrollTop===start)host.scrollTop=saved.scroll;});
  }
}
function taskExcerpt(content){
  const lines=content.slice(0,1600).replaceAll('\r\n','\n').split('\n',12);
  const table=lines.findIndex((_,i)=>markdownTableAt(lines,i));
  if(table>=0)return lines.slice(table,table+5).join('\n');
  const list=lines.findIndex(line=>/^\s*(?:[-*+] |\d+[.)、]\s*)/.test(line));
  if(list>=0)return lines.slice(list,list+4).join('\n').slice(0,220);
  const text=lines.join('\n').trim().replace(/^(?:#{1,6}\s+[^\n]+|\*\*[^\n]+\*\*)\s*\n+/, '').trim();
  const paragraphs=(text||lines[0]).split(/\n\s*\n/);
  return paragraphs.slice(0,paragraphs[0].length<28&&!/[。！？.!?]$/.test(paragraphs[0])?2:1).join('\n\n').slice(0,130);
}
async function replyExcerpt(box,task,asset){
  try {
    const {content}=await readActivity(`/${task.id}/${asset.id}`);
    if(!box.isConnected)return;
    if(typeof content!=='string')throw Error();
    const excerpt=taskExcerpt(content);
    readReply(box,excerpt);
    if(excerpt.length<content.length)element(box,'small','仅显示原文节选');
  }catch{box.textContent='暂时无法读取回复节选';}
}
function inputShare(usage){
  // Reasoning may overlap output. Chart only the reconciled Pi categories.
  const parts=['input','cache_read','cache_write','output'].map(key=>usage.token_breakdown?.[key]);
  if(!(usage.tokens>0)||parts.some(part=>part?.status!=='known'||!Number.isFinite(part.tokens)))return null;
  const input=parts.slice(0,3).reduce((sum,part)=>sum+part.tokens,0);
  return input+parts[3].tokens===usage.tokens?input/usage.tokens:null;
}
function usageComposition(host,usage){
  const fields=usage.token_breakdown||{};
  const share=inputShare(usage);
  if(share!=null){
    const track=element(host,'div','','token-split');
    element(track,'div').style.width=`${100*share}%`;
    const legend=element(host,'div','','token-legend');
    element(legend,'span',`输入含缓存 ${Math.round(100*share)}%`);
    element(legend,'span',`输出 ${100-Math.round(100*share)}%`);
  }
  for(const [key,label] of Object.entries({input:'输入',output:'输出',cache_read:'缓存命中',cache_write:'缓存写入',reasoning:'推理'})){
    const field=fields[key];if(field?.tokens==null)continue;
    const row=element(host,'div','','usage-line token-part');element(row,'span',label);
    element(row,'span',field.tokens.toLocaleString('zh-CN')+(field.status==='partial'?'（部分）':''));
  }
}
async function loadWorkDetailSection(host,task,tab) {
  try {
    if(tab==='usage') {
      const data=await desktopRequest(`/runtime/tasks/${task.id}/usage`);
      if(!host.isConnected)return;
      usageRow(host,'累计',data.total);usageComposition(host,data.total);
      usageRow(host,'本次',data.current);
      if(data.summaries.attempted_dispatches)usageRow(host,'其中整理',data.summaries);
      if(data.approvals.attempted_dispatches)usageRow(host,'另计审批',data.approvals);
      if(data.timeline){
        element(host,'h3',`总历时 ${workDuration(data.timeline.elapsed_seconds)}`);
        for(const row of data.timeline.segments)element(host,'p',`${shortTime(row.start)}　${phaseNames[row.phase]} · ${workDuration((Date.parse(row.end)-Date.parse(row.start))/1000)}`);
      }
      for(const call of data.calls)element(host,'small',`${call.model||'未记录模型'} · ${call.tokens?.toLocaleString('zh-CN')??'未上报'} Token`);
    } else if(tab==='history') {
      const data=await desktopRequest(`${workURL(task.id)}/requirements`);
      if(!host.isConnected)return;
      const versions=data.requirements.flatMap(row=>row.artifacts);
      for(const row of [...data.requirements].reverse()) {
        const block=element(host,'section','','requirement-row');
        const state=({applied:'已采用',queued:'排队中',accepted:'已接收',superseded:`已被第 ${row.replaced_by} 版替代`,draft:'未生效',withdrawn:'已撤回'})[row.status]||'待核对';
        element(block,'strong',`第 ${row.revision} 版 · ${row.revision===task.applied_revision?'当前采用':state}`);
        element(block,'small',shortTime(row.submitted_at));element(block,'p',row.text);
        if(row.completed_tools)element(block,'p',`${row.completed_tools} 次工具操作已完成，未撤销。`);
        for(const asset of row.artifacts) {
          button(block,'查看对应成果',()=>workArtifact(task,asset));
          const before=versions[versions.indexOf(asset)-1];
          if(before && before.artifact_id!==asset.artifact_id)button(block,`与第 ${before.revision} 版对比`,()=>compareOutputs(task,before,asset));
        }
      }
    }
  } catch(e){element(host,'p',e.message||'读取失败，请重试。');}
}
async function compareOutputs(task,before,after) {
  const back=detailReturn(panel.querySelector('[data-detail]'),task);
  const host=workPage(task.title,back);host.dataset.previewTask=task.id;
  element(host,'strong',`回复快照 · 第 ${before.revision} 版 → 第 ${after.revision} 版要求`);
  button(host,'返回要求历史',back||(()=>workDetail(task,'history')));
  try {
    const texts=await Promise.all([before,after].map(async a=>(await readActivity(`/${task.id}/${a.artifact_id}`)).content));
    if(!host.isConnected)return;
    if(texts.some(t=>typeof t!=='string'))throw Error();
    const diff=changedLines(...texts);
    if(diff)codeBlock(host,diff,'diff');else element(host,'p','两份回复内容相同。');
  } catch {element(host,'p','无法读取两份原始回复，暂不能对比。');}
}
async function workArtifact(task,asset,notice=null) {
  const back=detailReturn(panel.querySelector('[data-detail]'),task);
  const host=workPage(asset.name||task.title,back);
  host.dataset.previewTask=task.id;
  element(host,'small',`只读快照 · 第 ${asset.revision||task.result_revision} 版要求 · 成果 v${asset.version}`);
  try {
    if(asset.kind && !['runtime_file','runtime_response'].includes(asset.kind)){button(host,'在交付记录中查看',()=>detail(task));return;}
    const content=await readDelivery(task,asset);
    if(!host.isConnected)return;
    renderDelivery(host,asset,content);
    copyText(host,content,'复制正文');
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
    const newest=latest.items[0];
    if(newest&&latest.unread)button(caption,'全部已读',()=>markNotice(newest,'read_all'),'result-link');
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
  if(item.accessible&&item.failure_reason_text)element(open,'span',item.failure_reason_text,'notice-reason');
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
