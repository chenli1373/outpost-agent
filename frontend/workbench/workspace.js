'use strict';
const $ = selector => document.querySelector(selector);
const live = document.documentElement.dataset.live === 'true' && location.hostname === '127.0.0.1';
const desktop = live && document.documentElement.dataset.desktop === 'true';
const key = location.hash.slice(1);
const initialTask = new URLSearchParams(location.search).get('task');
const editor = $('textarea');
const prediction = $('#prediction');
let predictionTimer = null;
let predictionController = null;
let predictionRevision = 0;
let predictionRequest = 0;
const attachmentTray = $('#attachmentTray');
const imagePicker = $('#imagePicker');
const feed = $('.main-content');
const jumpLatest = $('#jumpLatest');
const thread = $('.conversation');
const mainConversationLabel = '主会话';
const workProgressLabel = '工作进展';
const panel = $('#details');
const pageOverlay = $('#pageOverlay');
const workspace = $('.workspace');
const sidebarResizer = $('#sidebarResizer');
const inspectorResizer = $('#inspectorResizer');
const layoutPreferenceKey = 'outpost.workbench.layout.v5';
const defaultLayout = {sidebarRatio:0.14, inspectorRatio:0.22, documentsRatio:0.40, userSized:false};
let layoutPreferences = {...defaultLayout};
try {
  const saved = JSON.parse(localStorage.getItem(layoutPreferenceKey) || '{}');
  layoutPreferences = {...layoutPreferences, ...saved};
} catch {}
function clampLayout(value, min, max) { return Math.max(min, Math.min(max, value)); }
function responsiveLayoutDefaults(width=innerWidth) {
  const sidebarRatio = clampLayout(0.16 - width * 0.000014, 0.11, 0.16);
  const inspectorRatio = clampLayout(0.255 - width * 0.000011, 0.20, 0.25);
  return {sidebarRatio, inspectorRatio, documentsRatio:0.40};
}
if (!layoutPreferences.userSized) Object.assign(layoutPreferences, responsiveLayoutDefaults());
const dialog = $('dialog');
const search = $('dialog input');
const system = matchMedia('(prefers-color-scheme: dark)');
let attachments = [];
let drawerReturnFocus = null;
let attachmentBusy = 0;
const workspaceCache = {pendingTrees:new Map()};
let workspaceContractState = null;
let panelCloseTimer = null;
function theme() {
  const value = $('#theme').value;
  document.documentElement.dataset.theme = value === 'system' ? (system.matches ? 'dark' : 'light') : value;
  syncDesktopWindowState();
}
system.onchange = theme;
$('#theme').onchange = () => { theme(); saveDesktop(true); };
// Linux desktop opens in a calm dark workbench by default. The user can still
// choose Light or System, and a saved desktop preference is restored below.
if (desktop) $('#theme').value = 'dark';
const moreIcon = '<svg viewBox="0 0 18 18" aria-hidden="true"><circle cx="3.5" cy="9" r="1.55"></circle><circle cx="9" cy="9" r="1.55"></circle><circle cx="14.5" cy="9" r="1.55"></circle></svg>';
function element(parent, tag, text='', className='') {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  parent.append(node);
  return node;
}
function button(parent, label, action, style='quiet-button') {
  const node = element(parent, 'button', label, style);
  node.onclick = action;
  return node;
}
function stateCard(parent, title, detail, actionLabel='', action, kind='empty') {
  const card = element(parent, 'section', '', `state-card ${kind}`);
  element(card, 'strong', title);
  if (detail) element(card, 'p', detail);
  if (actionLabel && action) {
    const actions = element(card, 'div', '', 'button-row');
    button(actions, actionLabel, action, kind === 'error' ? 'secondary' : 'quiet-button');
  }
  return card;
}
function timestampValue(value) {
  if (value == null || value === '') return NaN;
  if (typeof value === 'object') {
    for (const key of ['timestamp', 'unix', 'epoch', 'due', 'value', 'date']) {
      if (value[key] != null && value[key] !== value) return timestampValue(value[key]);
    }
    return NaN;
  }
  const number = Number(value);
  if (Number.isFinite(number)) return number < 100000000000 ? number * 1000 : number;
  const parsed = Date.parse(String(value));
  return Number.isFinite(parsed) ? parsed : NaN;
}
function shortTime(value) {
  const timestamp = timestampValue(value);
  if (!Number.isFinite(timestamp)) return value == null || value === '' ? '' : '时间待核实';
  return new Date(timestamp).toLocaleString('zh-CN', {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit'});
}
function interactive(parent, action, className='') {
  const node = element(parent, 'div', '', className);
  node.tabIndex = 0;
  node.setAttribute('role', 'button');
  node.onclick = action;
  node.onkeydown = event => {
    if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); action(); }
  };
  return node;
}
const sessions = live ? [{id:0,title:'主会话', work:false, messages:[]}] : [
  {title:'整理调研报告', work:true, messages:[{role:'user', content:'把这次调研的变化整理一下，先给我看结论。'},
    {role:'assistant', content:'第二版已经保存在本机。多数人希望先看到结论，再按需查看原始记录。\n\n还有一份扫描件需要核对。你可以先读报告，再决定是否上传。'}]},
  {title:'下周安排', work:true, messages:[{role:'assistant',content:'周一上午留给资料整理，周三下午再一起回顾。'}]},
  {title:'主会话', work:false, messages:[]}
];
const workThreads = [];
function touchSession(session) {
  if (session) session.updated_at = new Date().toISOString();
}
function newThread() {
  const now = new Date().toISOString();
  const thread = {id:`work-${crypto.randomUUID()}`, title:workProgressLabel, work:true, created_at:now, updated_at:now, messages:[]};
  workThreads.unshift(thread);
  return thread;
}
let hub = newThread();
hub.title = workProgressLabel;
let current = sessions.find(session => !session.work) || sessions[0];
let dailySession = current;
let dailyPinnedId = current.id;
// Keep startup and every foreground refresh bounded; older messages load on demand
// when the user scrolls to the top.
const historyHeaders = {'X-History-Limit':'20'};
function applyConversationPage(session, data) {
  const rows = data.messages;
  const prior = session.messages || [];
  // Only retain a contiguous prefix. After a long disconnect reload gaps via the cursor.
  const start = data.history_has_more && rows.length ? prior.findIndex(m => m.id === rows[0].id) : -1;
  const next = start > 0 ? prior.slice(0, start) : [];
  if (start <= 0) session.historyHasMore = Boolean(data.history_has_more);
  for (const row of rows) {
    const old = prior[next.length];
    if (old && old.id === row.id && old.role === row.role && old.content === row.content && old.image_count === row.image_count && JSON.stringify(old.reference_names)===JSON.stringify(row.reference_names) && old.source===row.source && JSON.stringify(old.blocks)===JSON.stringify(row.blocks)) {
      next.push(old);
    } else next.push(row);
  }
  if (session.messages && next.length === prior.length && next.every((m,i)=>m === prior[i])) return false;
  session.messages = next;
  return true;
}
let renderedOwner;
const messageNodes = new Map();
let decision = '';
let version = 2;
let opened = '';
let busy = false;
// Main, Worker workspace, and Companion have independent foreground lifecycles.
// `busy` remains the render-facing value for the currently visible space; the
// scoped map prevents a hidden Main request from disabling Companion input.
const busyScopes = {daily:false, work:false, proactive:false};
function busyFor(scope=area) { return Boolean(busyScopes[scope]); }
function setBusy(scope, value) {
  if(desktop && value)workStore.turns.set(scope,performance.now());
  busyScopes[scope] = Boolean(value);
  busy = busyFor(area);
  if(desktop && scope===area){sessionStatusBar();if(!value)workStore.readUsage();}
}
let model = '';
let returnTo = null;
let livePendingCount = 0;
let proactiveUnread = false;
let wechatState = null;
let wechatStateError = false;
let wechatSessionSnapshot = null;
let wechatBinding = null;
let navigationSummary = {main_conversation:{unread:false,unread_count:0},proactive_messages:{unread:false,unread_count:0},work_tasks:{running:0,pending_approval:0,needs_attention:0,total:0}};
let area = 'daily';
const emptyChat = {title:'主动聊天', messages:[]};
let chatSelection = 0, proactiveNavigationEpoch = 0, chatRevision = 0;
let dailyTrace = null;
theme();
let proactiveSessions = [];
let proactiveCurrent = null;
let proactivePinnedId = null;
let proactiveLoading = false;
let activityFingerprint = null;
let connectionState = live ? 'connecting' : 'connected';
let lastActivityTasks = [];
let retryRequest = null;
let activeRequestId = null;
let liveTraceTimer = null;
let sessionQuery = '';
const navigationDisclosureState = {mainHistory:false, workTasks:false, proactiveHistory:false};
const chapters = ['受访者希望缩短查找资料的时间。下一步需要梳理目录结构。',
  '先展示一句话结论，把来源放到旁边。这样读者可以直接判断是否值得深入阅读。'];
const dailyPages = live ? ['对话详情','提醒设置'] : ['对话详情'];
const workPages = live ? ['工作环境','待我处理','产物','长期记忆','活动'] : ['目标与工作','活动','待我处理','产物'];
const pageTitle = name => live ? ({工作总览:'工作总览',后台任务:'工作总览',产物:'工作成果',活动:'活动记录'}[name] || name) : name;
const pagesForArea = () => area === 'work' ? workPages : dailyPages;
const pages = live ? [...dailyPages, ...workPages] : workPages;
function syncDesktopWindowState() {
  if (!desktop || !window.webkit?.messageHandlers?.windowState) return;
  window.webkit.messageHandlers.windowState.postMessage(JSON.stringify({
    title: 'Outpost', theme: document.documentElement.dataset.theme, area
  }));
}
function updateDesktopChrome() {
  const context = $('#workspaceContext');
  const detail = $('#workspaceContextDetail');
  context.textContent = area === 'work' ? '工作任务' : area === 'proactive' ? '主动聊天' : '总会话';
  detail.textContent = area === 'work' ? navigationLabel('work_tasks') : area === 'proactive' ? '独立上下文' : '';
  if (!pageOverlay.hidden) {
    context.textContent = pageOverlay.dataset.page;
    detail.textContent = '';
  }
  detail.hidden = !detail.textContent;
  if (!desktop) return;
  const state = $('#desktopState');
  const next = $('#desktopNext');
  const binding = $('#desktopBinding');
  if (binding) {
    if (area === 'proactive') binding.textContent = '';
    else if (wechatState?.bound) binding.textContent = `微信绑定 · ${wechatSessionSnapshot?.current_title || '当前会话待核对'}`;
    else binding.textContent = '';
  }
  state.removeAttribute('data-tone');
  if (next) next.textContent = '';
  syncDesktopWindowState();
  if (area !== 'proactive' && connectionState === 'offline') {
    state.textContent = '连接暂时中断'; state.dataset.tone = 'error'; if (next) next.textContent = '重新连接后继续'; return;
  }
  if (area !== 'proactive' && connectionState === 'stale') {
    state.textContent = '状态待核对'; state.dataset.tone = 'waiting'; if (next) next.textContent = '先重新读取'; return;
  }
  if (busy) {
    state.textContent = area === 'work' ? '正在处理' : '正在回复'; if (next) next.textContent = '可以继续补充要求'; return;
  }
  if (area === 'work' && navigationSummary.work_tasks?.pending_approval) {
    state.textContent = `${navigationSummary.work_tasks.pending_approval} 个待确认`;
    state.dataset.tone = 'waiting'; if (next) next.textContent = '打开待我处理'; return;
  }
  state.textContent = area === 'proactive' ? '不会读取工作内容' : area === 'work' ? '当前目录' : '可直接聊天或交办工作';
}
const mode = $('#mode');
if (mode) mode.textContent = live ? (document.documentElement.dataset.mode === 'daily' ? '主会话' : '开发会话') : '离线演示';
function attachmentLabel(index) { return `[Image #${index + 1}]`; }
function renderAttachments() {
  attachmentTray.replaceChildren();
  let imageIndex = 0;
  attachments.forEach((item, index) => {
    const chip = element(attachmentTray, 'div', '', 'attachment-chip');
    const label = item.kind === 'image' ? attachmentLabel(imageIndex++) : item.name;
    chip.title = label;
    if (item.kind === 'image') {
      const image = element(chip, 'img'); image.src = item.preview; image.alt = label;
    } else {
      fileLabel(chip,label);
    }
    const remove = button(chip, '×', () => { if (item.preview) URL.revokeObjectURL(item.preview); attachments.splice(index, 1); renderAttachments(); }, 'quiet-button');
    remove.setAttribute('aria-label', `删除${label}`);
    remove.title = `删除${label}`;
  });
  $('#attachImage').hidden = area === 'proactive';
  const queue = area === 'work' && acceptingQueue;
  $('#sendButton').disabled = (area === 'proactive' ? current === emptyChat : !stamp) || (busy && !queue) || attachmentBusy > 0;
  $('#sendButton').textContent = queue ? '排队' : '发送';

}
async function addImage(file) {
  if (area === 'proactive') { $('#notice').textContent = '主动聊天不发送工作材料。'; return; }
  if (!file?.type?.startsWith('image/')) { $('#notice').textContent = '这里只能添加 PNG、JPEG、WebP 或 BMP 图片。'; return; }
  if (file.size > 10 * 1024 * 1024) { $('#notice').textContent = '图片不能超过 10 MB。'; return; }
  attachmentBusy++;
  renderAttachments();
  try {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = ''; for (const byte of bytes) binary += String.fromCharCode(byte);
    const response = await fetch('/clipboard-image', {method:'POST', headers:{'X-Preview':key,'Origin':location.origin,'Content-Type':'application/json'},
      body:JSON.stringify({mime_type:file.type, data:btoa(binary)})});
    if (!response.ok) throw Error();
    const stored = await response.json();
    attachments.push({kind:'image', path:stored.path, mime_type:stored.mime_type, preview:URL.createObjectURL(file)});
    $('#notice').textContent = '';
    renderAttachments();
  } catch { $('#notice').textContent = '图片暂时无法添加，请重新复制或选择。'; }
  finally { attachmentBusy--; renderAttachments(); }
}
function fileLabel(host,name){
  const {icon,color}=deliveryInfo({name});
  const mark=element(host,'span','','reference-icon');
  deliveryIcon(mark,icon,color);
  const ext=name.match(/\.[a-z0-9]{1,12}$/i)?.[0]||'';
  const label=element(host,'span','','reference-name');
  label.title=name;
  element(label,'bdi',name.slice(0,name.length-ext.length));
  if(ext)element(label,'span',ext);
}
function acceptDesktopFiles(files,point){
  setDropTarget(false);
  if(point){
    const bounds=editor.closest('.composer').getBoundingClientRect();
    const [x,y]=point;
    if(x<bounds.left||x>bounds.right||y<bounds.top||y>bounds.bottom)return;
  }
  if(area==='proactive'||editor.readOnly){
    $('#notice').textContent=area==='proactive'?'主动聊天不发送工作材料。':'正在切换会话，请稍后重新选择文件。';
    return;
  }
  // send() 已取走上一条消息的附件；等待回复时，引用仍属于当前可编辑的下一条草稿。
  const additions=files.filter(item=>!attachments.some(existing=>existing.path===item.path));
  if(attachments.filter(item=>item.kind==='file').length+additions.length>16){
    $('#notice').textContent='一次最多引用 16 份文件。';return;
  }
  attachments.push(...additions.map(item=>({...item,kind:'file'})));
  $('#notice').textContent='';renderAttachments();editor.focus({preventScroll:true});
}
function fileReferences(items){
  return items.filter(item=>item.kind==='file').map(({path,expires,proof})=>({path,expires,proof}));
}
function addFile(file){
  if(file?.type?.startsWith('image/'))return addImage(file);
  $('#notice').textContent='请在 Linux 桌面版用系统选择器引用原文件。';
}
function droppedFiles(event) {
  return [...(event.dataTransfer?.files || [])].filter(file => file && file.size >= 0);
}
function setDropTarget(active) {
  editor.closest('.composer')?.classList.toggle('is-drop-target', active && area !== 'proactive');
}
function handleImageDrop(event) {
  event.preventDefault();
  setDropTarget(false);
  const files = droppedFiles(event);
  if (!files.length) {
    $('#notice').textContent = '请拖入文档或图片文件。';
    return;
  }
  if (area === 'proactive') {
    $('#notice').textContent = '主动聊天不发送工作材料。';
    return;
  }
  files.forEach(addFile);
}
function clipboardImageItems(event) {
  const items = [...(event.clipboardData?.items || [])];
  return items.filter(item => item.kind === 'file' && item.type?.startsWith('image/'))
    .map(item => item.getAsFile()).filter(Boolean);
}
async function readClipboardImages() {
  if (!navigator.clipboard?.read) return [];
  try {
    const entries = await navigator.clipboard.read();
    const files = [];
    for (const entry of entries) {
      const type = entry.types.find(item => item.startsWith('image/'));
      if (!type) continue;
      const blob = await entry.getType(type);
      files.push(new File([blob], `粘贴图片-${Date.now()}-${files.length + 1}.${type.split('/')[1] || 'png'}`, {type}));
    }
    return files;
  } catch { return []; }
}
editor.addEventListener('paste', async event => {
  const direct = clipboardImageItems(event);
  const clipboardTypes = [...(event.clipboardData?.types || [])];
  const hasImage = direct.length || clipboardTypes.some(type => type.startsWith('image/'));
  const mayContainFile = clipboardTypes.includes('Files') || Boolean(event.clipboardData?.files?.length);
  if (!hasImage && !mayContainFile) return;
  event.preventDefault();
  const files = direct.length ? direct : [...(event.clipboardData?.files || [])].filter(file => file.type?.startsWith('image/'));
  const images = files.length ? files : await readClipboardImages();
  if (!images.length) {
    $('#notice').textContent = '剪贴板中没有可用的图片，请重新复制截图后再粘贴。';
    return;
  }
  images.forEach(addImage);
});
editor.addEventListener('dragenter', event => {
  if (droppedFiles(event).length || event.dataTransfer?.types?.includes('Files')) {
    event.preventDefault(); setDropTarget(true);
  }
});
editor.addEventListener('dragover', event => {
  if (event.dataTransfer?.types?.includes('Files')) { event.preventDefault(); event.dataTransfer.dropEffect = 'copy'; setDropTarget(true); }
});
editor.addEventListener('dragleave', event => {
  if (!editor.contains(event.relatedTarget)) setDropTarget(false);
});
editor.addEventListener('drop', handleImageDrop);
$('#attachImage').onclick = () => {
  const picker=window.webkit?.messageHandlers?.pickFiles;
  if(picker)picker.postMessage('pick');else imagePicker.click();
};
imagePicker.onchange = () => { [...imagePicker.files].forEach(addFile); imagePicker.value = ''; };

// Local navigation commands never enter the conversation. Skill selections do:
// the alias stays visible and the selected version travels with the normal Main request.
const suggestions=element(editor.closest('.composer'),'div','','composer-options');
suggestions.id='composerOptions';suggestions.hidden=true;suggestions.setAttribute('role','listbox');
editor.setAttribute('aria-controls',suggestions.id);editor.setAttribute('aria-autocomplete','list');
const skillDrafts=new Map();
let optionIndex=0, optionRequest=0, skillLookup;
function closeSuggestions(){
  optionRequest++;suggestions.hidden=true;suggestions.replaceChildren();
  editor.removeAttribute('aria-activedescendant');
}
function commandItems(){
  const common=[['search','搜索会话',openSearch],['settings','设置',()=>show('设置')]];
  if(area!=='daily')return common;
  return [
    ['tasks','任务与成果',()=>openWorkTab('动态')],['notices','任务通知',()=>openWorkTab('通知')],
    ['schedule','管理定时任务',()=>show('定时任务')],['reports','定时成果',()=>openWorkTab('定时')],
    ['memory','记忆与偏好',()=>openWorkTab('记忆')],['inbox','收件箱',()=>show('收件箱')],
    ['skills','引用 Skill',()=>{editor.value='$';editor.focus();editor.dispatchEvent(new Event('input'));}],...common
  ];
}
function composerToken(){
  if(!desktop||editor.readOnly||editor.selectionStart!==editor.selectionEnd)return;
  const before=editor.value.slice(0,editor.selectionStart);
  if(/^\/[\p{L}-]*$/u.test(before)&&before===editor.value)return before;
  if(area==='daily')return before.match(/(?:^|[\s\p{Script=Han}])(\$[^\s$]*)$/u)?.[1];
}
function highlightOption(i){
  const items=suggestions.querySelectorAll('button');if(!items.length)return;
  optionIndex=(i+items.length)%items.length;
  items.forEach((item,n)=>item.setAttribute('aria-selected',String(n===optionIndex)));
  editor.setAttribute('aria-activedescendant',items[optionIndex].id);
  items[optionIndex].scrollIntoView({block:'nearest'});
}
function skillGroup(row){
  if(row.scope!=='installed')return '当前项目';
  if(!row.name.includes('::'))return '内置';
  const [source]=row.name.split('::');
  return source==='personal'?'个人':source;
}
function groupedSkills(rows){
  const groups=new Map();
  for(const row of rows){
    const label=skillGroup(row);
    if(!groups.has(label))groups.set(label,[]);
    groups.get(label).push(row);
  }
  return [...groups.values()].flat();
}
async function suggest(){
  closeSuggestions();const token=composerToken();
  if(!token||document.activeElement!==editor)return;
  clearPrediction();
  const revision=optionRequest,owner=current.id,skill=token.startsWith('$'),end=editor.selectionStart;
  const query=token.slice(1).toLowerCase();
  suggestions.hidden=false;
  const title=element(suggestions,'small',skill?'正在读取可用 Skill…':'快捷命令');
  let choices;
  if(skill){
    try{
      skillLookup??=desktopRequest('/console/skills',null,AbortSignal.timeout(10000)).finally(()=>skillLookup=null);
      const rows=await skillLookup;
      if(revision!==optionRequest||owner!==current.id||area!=='daily')return;
      title.textContent='引用 Skill';
      choices=groupedSkills(rows).filter(row=>row.scope==='installed'&&row.version&&!/\s/.test(row.name)).map(row=>[
        row.name,row.bound?'项目绑定':'已安装',()=>{
          const rest=(editor.value.slice(0,end-token.length)+editor.value.slice(end)).trimStart();
          const prefix=`$${row.name} `;
          editor.value=prefix+rest;editor.selectionStart=editor.selectionEnd=editor.value.length;
          skillDrafts.set(owner,row);editor.dispatchEvent(new Event('input'));
        },skillGroup(row)
      ]);
    }catch{title.textContent='Skill 列表暂时不可用，请重新输入 $';return;}
  }else choices=commandItems();
  const matches=choices.filter(([name,label])=>`${name} ${label}`.toLowerCase().includes(query));
  if(!matches.length){title.textContent=skill?'没有匹配的可调用 Skill':'没有匹配的命令';return;}
  let group;
  matches.forEach(([name,label,run,source],i)=>{
    if(skill&&source!==group){
      if(!i)title.textContent=`引用 Skill · ${source}`;
      else element(suggestions,'small',source);
      group=source;
    }
    const item=button(suggestions,'',()=>{
      if(revision!==optionRequest||owner!==current.id||token!==composerToken())return;
      closeSuggestions();
      if(!skill){editor.value='';editor.dispatchEvent(new Event('input'));saveDesktop(true);}
      run();
    });
    item.id=`composerOption${i}`;item.tabIndex=-1;item.setAttribute('role','option');
    element(item,'strong',token[0]+name);element(item,'span',label);
  });
  highlightOption(0);
}
suggestions.onmousedown=e=>e.preventDefault();
editor.addEventListener('blur',closeSuggestions);
editor.addEventListener('click',suggest);
editor.addEventListener('compositionend',suggest);
editor.addEventListener('input',event=>{
  const row=area==='daily'&&skillDrafts.get(current.id);
  if(row&&editor.value.split(/\s/,1)[0]!==`$${row.name}`)skillDrafts.delete(current.id);
  if(!event.isComposing)suggest();else closeSuggestions();
});
function navigateSuggestions(event){
  if(suggestions.hidden||event.ctrlKey||event.metaKey||event.altKey||event.shiftKey)return false;
  const key=event.key;
  if(key==='Escape')closeSuggestions();
  else if(key==='ArrowDown'||key==='ArrowUp')highlightOption(optionIndex+(key==='ArrowDown'?1:-1));
  else if(key==='Enter'||key==='Tab'){
    const item=suggestions.querySelector('[aria-selected=true]');
    if(!item&&key==='Tab'){closeSuggestions();return false;}
    if(!event.repeat)item?.click();
  }else{if(['ArrowLeft','ArrowRight','Home','End'].includes(key))closeSuggestions();return false;}
  event.preventDefault();return true;
}
function predictionAllowed() {
  return live && (area === 'daily' || area === 'work') && !busy && !attachmentBusy && !editor.readOnly;
}
function clearPrediction() {
  if (predictionTimer) clearTimeout(predictionTimer);
  predictionTimer = null;
  predictionController?.abort();
  predictionController = null;
  predictionRevision++;
  if (prediction) { prediction.hidden = true; prediction.textContent = ''; prediction.removeAttribute('tabindex'); delete prediction.dataset.suffix; }
}
function acceptPrediction() {
  const suffix = prediction?.dataset.suffix || '';
  if (!suffix || !predictionAllowed()) return false;
  const end = editor.selectionStart === editor.value.length && editor.selectionEnd === editor.value.length;
  if (!end) return false;
  editor.value += suffix;
  editor.selectionStart = editor.selectionEnd = editor.value.length;
  clearPrediction();
  editor.dispatchEvent(new Event('input', {bubbles:true}));
  return true;
}
function schedulePrediction() {
  clearPrediction();
  if (!predictionAllowed()||composerToken()||(area==='daily'&&skillDrafts.has(current.id))) return;
  const draft = editor.value.trim();
  if (!draft) return;
  const revision = predictionRevision;
  const request = ++predictionRequest;
  predictionTimer = setTimeout(async () => {
    const sessionId = area === 'work' ? current?.threadId : current?.id;
    if (area === 'work' && !sessionId) return;
    predictionController = new AbortController();
    try {
      const response = await fetch('/conversation-prediction', {
        method:'POST', cache:'no-store', signal:predictionController.signal,
        headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin,'Content-Type':'application/json'},
        body:JSON.stringify({space:area === 'work' ? 'work' : 'main', session_id:sessionId && Number(sessionId) > 0 ? Number(sessionId) : null, draft, draft_revision:revision})
      });
      if (!response.ok) return;
      const data = await response.json();
      if (request !== predictionRequest || revision !== predictionRevision || area === 'proactive' || editor.value.trim() !== draft) return;
      const suffix = String(data.prediction || '');
      if (!suffix) return;
      prediction.dataset.suffix = suffix;
      prediction.textContent = suffix;
      prediction.hidden = false;
      prediction.tabIndex = 0;
      prediction.title = '点击接受预测';
    } catch (error) {
      if (error?.name !== 'AbortError') clearPrediction();
    } finally { predictionController = null; }
  }, 820);
}
editor.addEventListener('input', schedulePrediction);
prediction?.addEventListener('click', acceptPrediction);
prediction?.addEventListener('keydown', event => {
  if (event.key === 'Enter' || event.key === ' ' || event.key === 'Tab') { event.preventDefault(); acceptPrediction(); }
  if (event.key === 'Escape') clearPrediction();
});

function setConnectionState(state) {
  connectionState = state;
  const retry = $('#connectionRetry');
  if (retry) {
    retry.hidden = area === 'proactive' || (state !== 'offline' && state !== 'stale');
    retry.textContent = state === 'stale' ? '重新读取' : '重新连接';
  }
  updateDesktopChrome();
}

function requireRefresh(stale, message) {
  stamp = '';
  $('#sendButton').disabled = true;
  $('#stopButton').hidden = true;
  setConnectionState(stale ? 'stale' : 'offline');
  $('#notice').textContent = message;
  renderRecovery();
}
function stopLiveTracePolling() {
  if (liveTraceTimer) clearInterval(liveTraceTimer);
  liveTraceTimer = null;
}
function renderLiveTrace(trace, done=false) {
  const host = $('#runStatus');
  if (!host) return;
  host.replaceChildren();
  if (area !== 'daily'||desktop) { host.hidden = true; if(desktop&&!done)refreshPendingRun(); return; }
  if (!trace || !Array.isArray(trace.operations) || !trace.operations.length) {
    host.hidden = !busy;
    if (busy) {
      const row = element(host, 'div', '', 'live-run');
      element(row, 'span', '', 'live-run-dot');
      element(row, 'div', '正在建立本轮运行记录…', 'live-run-copy');
    }
    return;
  }
  host.hidden = false;
  const operations = trace.operations;
  const latest = operations.at(-1);
  const failed = operations.some(item => ['failed','error'].includes(item.status));
  const row = element(host, 'div', '', `live-run${failed ? ' failed' : ''}`);
  element(row, 'span', '', 'live-run-dot');
  const copy = element(row, 'div', '', 'live-run-copy');
  const label = failed ? '本轮处理失败' : done ? '本轮处理完成' : '正在处理';
  element(copy, 'strong', `${label} · ${operations.length} 步`);
  element(copy, 'span', latest?.summary || trace.status || '等待下一步记录');
}
async function pollLiveTrace(requestId) {
  try {
    const response = await fetch(`/trace-request/${encodeURIComponent(requestId)}`, {headers:{'X-Preview':key,'X-Session':stamp}, cache:'no-store'});
    if (!response.ok) return;
    const rows = await response.json();
    const trace = Array.isArray(rows) ? rows[0] : null;
    if (trace && requestId === activeRequestId) {
      dailyTrace = trace;
      traceUnavailable=false;
      if (area === 'daily') renderLiveTrace(trace);
    }
  } catch {
    if(requestId===activeRequestId){traceUnavailable=true;refreshPendingRun();}
  }
}
function clearRecovery(message='') {
  retryRequest = null;
  const recovery = $('#recovery');
  if (recovery) recovery.replaceChildren();
  if (message) $('#notice').textContent = message;
}
function renderRecovery() {
  const recovery = $('#recovery');
  if (!recovery) return;
  recovery.replaceChildren();
  if (area !== 'daily' || !retryRequest) return;
  const unknown = retryRequest.state === 'unknown';
  const card = element(recovery, 'section', '', `recovery-card ${unknown ? 'unknown' : 'failed'}`);
  element(card, 'strong', unknown ? '消息状态待核实' : '消息发送失败');
  element(card, 'p', unknown ? '本机没有确认这条消息是否送达。请先重新读取；不要直接重复发送。' : '原消息已保留在输入框，没有自动重复发送。');
  const actions = element(card, 'div', '', 'button-row');
  if (unknown) {
    button(actions, '重新读取状态', () => {
      if (busy) return;
      retryRequest = null;
      renderRecovery();
      sync();
    }, 'primary');
  } else {
    button(actions, '重试原发送', () => {
      if (busy) return;
      const text = editor.value.trim();
      if (!text && !attachments.length) { $('#notice').textContent = '输入框里没有可重试的内容。'; return; }
      retryRequest = null;
      renderRecovery();
      send();
    }, 'primary');
  }
  button(actions, '保留草稿', () => clearRecovery('原消息已保留在输入框。'), 'secondary');
  button(actions, '关闭', () => clearRecovery(), 'quiet-button');
}
function setNavigationToggle(expanded) {
  const toggle = $('#menu');
  if (!toggle) return;
  const open = Boolean(expanded);
  const label = open ? '收起导航栏' : '打开导航栏';
  toggle.setAttribute('aria-expanded', String(open));
  toggle.setAttribute('aria-label', label);
  toggle.title = label;
}
function focusNavigation() {
  const first = $('nav button');
  if (first) first.focus();
}
function revealNavigation() {
  if (desktop && innerWidth > 1020) {
    const hidden = document.body.classList.contains('hide-nav');
    if (hidden) {
      document.body.classList.remove('hide-nav');
      setNavigationToggle(true);
      saveDesktop();
    }
    focusNavigation();
    return;
  }
  drawer(true);
}
function drawer(show) {
  const wasOpen = document.body.classList.contains('drawer');
  if (show && !wasOpen) drawerReturnFocus = document.activeElement;
  document.body.classList.toggle('drawer',show);
  setNavigationToggle(show || (innerWidth > 1020 && !document.body.classList.contains('hide-nav')));
  if (show) focusNavigation();
  if (!show && wasOpen && drawerReturnFocus?.isConnected) {
    drawerReturnFocus.focus();
    drawerReturnFocus = null;
  }
}
$('#connectionRetry').onclick = () => { if (area !== 'daily') setArea('daily'); sync(); };
$('#menu').onclick = () => {
  if (live && matchMedia('(min-width:1021px)').matches) {
    const hidden = document.body.classList.toggle('hide-nav');
    setNavigationToggle(!hidden);
    saveDesktop();
  } else drawer(!document.body.classList.contains('drawer'));
};
function navigationLabel(kind) {
  const summary = navigationSummary[kind] || (kind === 'main_conversation' ? (navigationSummary.main_conversation || {}) : {});
  if (kind === 'main_conversation') {
    const count = Number(summary.unread_count || 0);
    return count ? `${count} 条新消息` : '没有新消息';
  }
  const parts = [];
  if (summary.running) parts.push(`${summary.running} 个运行中`);
  if (summary.pending_approval) parts.push(`${summary.pending_approval} 个待审批`);
  if (summary.needs_attention) parts.push(`${summary.needs_attention} 个待处理`);
  return parts.join(' · ') || '暂无待处理事项';
}
function displaySession(next, session) {
  closeSuggestions();
  if(desktop && area==='daily')current.workbenchOpen=opened==='工作环境';
  rememberVisibleSession();
  clearPrediction();
  proactiveNavigationEpoch++;
  area = next;
  current = session;
  if (next === 'daily') dailySession = session;
  if (next === 'proactive' && session.proactive) proactiveCurrent = session;
  $('#connectionRetry').hidden = next === 'proactive' || !['offline','stale'].includes(connectionState);
  busy = busyFor();
  editor.value = session.draft || '';
  editor.readOnly = session === emptyChat || (busy && (next === 'proactive' || (next === 'daily' ? !activeRequestId : !acceptingQueue)));
  attachments = session.attachments || [];
  $('#notice').textContent = session.notice || '';
  $('#stopButton').hidden = next !== 'daily' || !activeRequestId;
  renderLiveTrace(dailyTrace, !activeRequestId);
  renderRecovery(); showQueue(); renderAttachments();
  drawer(false);show('',false);render();
  if(desktop && next==='daily' && session.workbenchOpen)show('工作环境',false);
  if(next==='daily'&&session.reading)restoreReading(session.reading);
  else feed.scrollTop = session.scroll ?? feed.scrollHeight;
  editor.focus();
}
function setArea(next) {
  if (modelSaving || attachmentBusy) return;
  if(!pageOverlay.hidden&&next===area){closeWorkspacePage();return;}
  jumpLatest.hidden = true;
  if (live) {
    if (next !== area) displaySession(next, next === 'proactive' ? proactiveCurrent || emptyChat : next === 'work' ? hub : dailySession);
    else { drawer(false); show(''); updateDesktopChrome(); }
    if (next === 'proactive' && !proactiveCurrent) loadProactiveSessions(null, true);
    return;
  }
  area = next;
  const available = sessions.filter(session => next === 'daily' ? !session.work : session.work);
  if (available.length && !available.includes(current)) current = available[0];
  const target = pagesForArea()[0];
  show(target, false);
  updateDesktopChrome();
}
function sessionMatches(session) {
  const query = sessionQuery.trim().toLocaleLowerCase();
  if (!query) return true;
  const haystack = [session.title, session.id, ...(session.messages || []).map(message => message.content)]
    .filter(Boolean).join(' ').toLocaleLowerCase();
  return haystack.includes(query);
}
function sessionSearch(parent) {
  const wrap = element(parent, 'div', '', 'session-search-wrap');
  const input = element(wrap, 'input', '', 'session-search');
  input.type = 'search';
  input.placeholder = '搜索会话';
  input.setAttribute('aria-label', '搜索会话标题和内容');
  input.value = sessionQuery;
  input.oninput = () => {
    const cursor = input.selectionStart;
    sessionQuery = input.value;
    navigate();
    const next = $('.session-search');
    if (next) { next.focus(); next.setSelectionRange(cursor, cursor); }
  };
  if (sessionQuery) {
    const clear = button(wrap, '×', () => { sessionQuery = ''; navigate(); $('.session-search')?.focus(); }, 'session-search-clear');
    clear.type = 'button'; clear.setAttribute('aria-label', '清除会话搜索');
  }
  return wrap;
}
function sessionList(parent, className='') {
  return element(parent, 'div', '', `session-list ${className}`.trim());
}
function sessionDate(session) {
  const values = [session.updated_at, session.created_at, ...((session.messages || []).map(message => message.created_at).filter(Boolean))];
  const value = values.find(Boolean);
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime()) ? date : null;
}
function sessionGroup(date) {
  if (!date) return '更早';
  const now = new Date();
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const yesterday = new Date(start); yesterday.setDate(start.getDate() - 1);
  if (date >= start) return '今天';
  if (date >= yesterday) return '昨天';
  return '更早';
}
function sessionTime(session) {
  const date = sessionDate(session);
  if (!date) return '暂无记录';
  const now = new Date();
  if (date.toDateString() === now.toDateString()) return date.toLocaleTimeString('zh-CN', {hour:'2-digit', minute:'2-digit'});
  return date.toLocaleDateString('zh-CN', {month:'numeric', day:'numeric'});
}
function sessionStatus(session, active=false) {
  if (session.needs_attention || session.pending_approval || session.awaiting_user) return '待处理';
  const unread = Number(session.unread_count || 0);
  if (session.unread === true || unread > 0) return unread > 0 ? `${unread} 条新消息` : '有新消息';
  if (active && busy) return '处理中';
  if (active) return '当前';
  return '';
}
function closeSessionMenus(except=null) {
  document.querySelectorAll('.session-actions-menu[open]').forEach(menu => {
    if (menu !== except) {
      menu.removeAttribute('open');
      menu.parentElement?.querySelector('.session-more')?.setAttribute('aria-expanded', 'false');
      menu.style.left = '';
      menu.style.top = '';
    }
  });
}
function desktopErrorMessage(data,status) {
  if (typeof data?.error === 'string' && data.error.trim()) return data.error.trim();
  if (typeof data?.detail === 'string' && data.detail.trim()) return data.detail.trim();
  if (Array.isArray(data?.detail)) {
    const messages=data.detail.map(item=>typeof item?.msg==='string'?item.msg.trim():'').filter(Boolean);
    if (messages.length) return messages.join('；');
  }
  return `本机服务返回 HTTP ${status}`;
}
async function desktopRequest(path, payload, signal) {
  const response = await fetch(path, {method:payload ? 'POST' : 'GET', cache:'no-store',signal,
    headers:{'X-Preview':key, 'X-Session':stamp, 'Content-Type':'application/json'},
    body:payload ? JSON.stringify(payload) : undefined});
  const data = await response.json();
  if (!response.ok) throw Error(desktopErrorMessage(data,response.status));
  return data;
}
async function ensureThread(thread) {
  if (thread.threadId) return thread.threadId;
  if (!thread.creating) thread.creating = desktopRequest('/conversations/work', {
    title:thread.title === workProgressLabel ? null : thread.title?.slice(0,80)
  }).then(result => {
    thread.threadId = result.id;
    saveDesktop(true);
    return result.id;
  }).finally(() => { delete thread.creating; });
  return thread.creating;
}
const archivedSessions = new Map();
async function reconcileThreads() {
  try {
    const {sessions:rows} = await desktopRequest('/conversations/work', null, AbortSignal.timeout(10000));
    for (const key of archivedSessions.keys()) if (key.startsWith('work:')) archivedSessions.delete(key);
    const active = new Set(rows.filter(row=>!row.archived).map(row=>row.id));
    for (const item of [...workThreads]) {
      if (item.threadId && !active.has(item.threadId)) workThreads.splice(workThreads.indexOf(item),1);
    }
    for (const row of rows) {
      let item = workThreads.find(t=>t.threadId===row.id);
      if (row.archived) { archivedSessions.set(`work:${row.id}`, {...row,threadId:row.id}); continue; }
      if (!item) {
        item = {id:`thread-${row.id}`,threadId:row.id,work:true,messages:[],needsHistory:true};
        workThreads.push(item);
      }
      item.title = row.title;
      item.updated_at = row.updated_at;
    }
    if (active.size && area!=='work' && !hub.threadId && !hub.creating && !hub.messages.length && !hub.draft && !hub.attachments?.length && workThreads.includes(hub)) {
      workThreads.splice(workThreads.indexOf(hub),1);
    }
    if (!workThreads.includes(hub)) {
      hub = workThreads[0] || newThread();
      if (area==='work') current=hub;
    }
    if (hub.needsHistory) await loadThreadHistory(hub);
    navigate(); render();
  } catch { $('#notice').textContent='无法核对工作会话，已保留本机记录。'; }
}
async function sessionAction(session, kind, isProactive=false) {
  if (!live || modelSaving || busyFor(isProactive ? 'proactive' : 'work') || session.saving) return;
  closeSessionMenus();
  let title;
  if (kind==='rename') {
    title=window.prompt('重命名会话',session.title || '')?.trim();
    if (!title) return;
    title=title.slice(0,80);
  }
  if (kind==='delete' && !confirm(`删除“${session.title}”后无法恢复，确定继续吗？`)) return;
  session.saving=true;
  try {
    const id = isProactive ? session.id : await ensureThread(session);
    const space = isProactive ? 'proactive' : 'work';
    await desktopRequest(`/conversations/${space}/${id}/manage`,{action:kind,title});
    if (kind==='rename') session.title=title;
    else if (kind==='restore') {
      archivedSessions.delete(`${space}:${id}`);
      if (isProactive) await loadProactiveSessions();
      else await reconcileThreads();
      show('已归档');
    } else {
      if (kind==='archive') archivedSessions.set(`${space}:${id}`,session);
      const collection=isProactive ? proactiveSessions : workThreads;
      const index=collection.indexOf(session);
      if (index>=0) collection.splice(index,1);
      if (session===hub) hub=workThreads[0] || newThread();
      if (session===proactiveCurrent) proactiveCurrent=null;
      if (current===session) {
        if (isProactive) area='daily';
        current=isProactive ? dailySession : hub;
        editor.value=current.draft || '';
        attachments=current.attachments || [];
        renderAttachments(); render();
        if (current.needsHistory) await switchSession(current);
      }
    }
    navigate(); saveDesktop(true);
    $('#notice').textContent=({rename:'已重命名',archive:'已归档，可在设置中恢复',restore:'已恢复',delete:'已删除'})[kind];
  } catch(error) { $('#notice').textContent=error.message || '未完成会话操作，请刷新核对。'; }
  finally { session.saving=false; }
}
function archivePage() {
  if (!archivedSessions.size) element(panel,'p','暂无已归档的会话。');
  for (const session of archivedSessions.values()) {
    const card=element(panel,'section','','detail-card');
    element(card,'strong',session.title);
    element(card,'small',session.main ? '总会话 · 恢复后可继续使用' : session.proactive ? '主动聊天 · 恢复后可查看历史' : '工作任务');
    button(card,'恢复',()=>session.main ? mainSessionAction(session,'restore') : sessionAction(session,'restore',session.proactive),'secondary');
  }
}
function sessionRow(parent, session, label, action, active=false, detail='', status='') {
  const item = element(parent, 'div', '', 'project-row');
  item.classList.toggle('active', active);
  item.setAttribute('aria-current', String(active));
  item.tabIndex = 0;
  item.setAttribute('role', 'button');
  const accessible = [label, detail, status, sessionTime(session)].filter(Boolean).join('，');
  item.setAttribute('aria-label', accessible);
  const title = element(item, 'div', '', 'project-row-title');
  element(title, 'strong', label);
  element(title, 'time', sessionTime(session));
  item.title = accessible;
  item.onclick = event => {
    if (event.target.closest('.session-more, .session-actions-menu')) return;
    closeSessionMenus();
    action();
  };
  item.onkeydown = event => {
    if ((event.key === 'Enter' || event.key === ' ') && !event.target.closest('.session-more, .session-actions-menu')) {
      event.preventDefault(); action();
    }
  };
  if (!live) return;
  const more = element(item, 'button', '', 'session-more');
  more.innerHTML = moreIcon;
  more.type = 'button';
  more.setAttribute('aria-label', `打开${label}的会话操作`);
  more.setAttribute('aria-expanded', 'false');
  more.title = '会话操作';
  const menu = element(document.body, 'div', '', 'session-actions-menu');
  menu.id = `session-actions-${Math.random().toString(36).slice(2, 9)}`;
  menu.setAttribute('role', 'menu');
  more.setAttribute('aria-controls', menu.id);
  more.onclick = event => {
    event.stopPropagation();
    const open = menu.hasAttribute('open');
    closeSessionMenus();
    more.setAttribute('aria-expanded', String(!open));
    if (!open) {
      menu.setAttribute('open', '');
      const rect = more.getBoundingClientRect();
      const width = Math.max(menu.offsetWidth, 148);
      const left = Math.min(Math.max(8, rect.right - width), window.innerWidth - width - 8);
      let top = rect.bottom + 5;
      if (top + menu.offsetHeight > window.innerHeight - 8) top = Math.max(8, rect.top - menu.offsetHeight - 5);
      menu.style.left = `${left}px`;
      menu.style.top = `${top}px`;
      menu.querySelector('button')?.focus();
    }
  };
  for (const [kind, text] of [['rename','重命名'], ['archive','归档'], ['delete','删除']]) {
    const option = element(menu, 'button', text, `session-action ${kind}`);
    option.type = 'button';
    option.setAttribute('role', 'menuitem');
    option.onclick = event => { event.stopPropagation(); sessionAction(session, kind, Boolean(session.proactive)); };
  }
  return item;
}
function renderSessionGroups(parent, list, rowFactory, emptyText='还没有对话') {
  if (!list.length) {
    element(parent, 'p', sessionQuery ? '没有匹配的会话' : emptyText, 'session-empty');
    return;
  }
  const history = element(parent, 'div', '', 'session-history');
  const groups = new Map([['今天', []], ['昨天', []], ['更早', []]]);
  list.forEach(session => groups.get(sessionGroup(sessionDate(session))).push(session));
  for (const [name, entries] of groups) {
    if (!entries.length) continue;
    const group = element(history, 'section', '', 'session-group');
    // Date labels only help when there is more than one time group. A lone
    // item should read like a navigation row, not like a report table.
    if (groups.size > 1 && [...groups.values()].filter(items => items.length).length > 1) {
      element(group, 'h3', name, 'session-group-label');
    }
    entries.forEach(session => rowFactory(group, session));
  }
}
function navIcon(parent, path) {
  const icon = element(parent, 'span', '', 'nav-heading-icon');
  icon.setAttribute('aria-hidden', 'true');
  icon.innerHTML = `<svg viewBox="0 0 24 24"><path d="${path}"/></svg>`;
  return icon;
}
function rememberNavigationDisclosureState() {
  for (const disclosure of document.querySelectorAll('nav details[data-nav-key]')) {
    navigationDisclosureState[disclosure.dataset.navKey] = disclosure.open;
  }
}
function wireDisclosureState(disclosure, key) {
  disclosure.dataset.navKey = key;
  disclosure.open = Boolean(navigationDisclosureState[key]);
  disclosure.addEventListener('toggle', () => { navigationDisclosureState[key] = disclosure.open; });
  return disclosure;
}
function historyDisclosure(parent, label, list, rowFactory, {emptyText='还没有对话', className='', countText='', open=false, iconPath='', stateKey=''}={}) {
  const disclosure = element(parent, 'details', '', `nav-history-disclosure ${className}`.trim());
  if (stateKey) wireDisclosureState(disclosure, stateKey);
  else if (open) disclosure.open = true;
  const summary = element(disclosure, 'summary', '', 'nav-disclosure-summary');
  summary.setAttribute('aria-label', label);
  if (iconPath) navIcon(summary, iconPath);
  element(summary, 'span', label, 'nav-disclosure-label');
  if (countText) element(summary, 'span', countText, 'nav-disclosure-count');
  const content = element(disclosure, 'div', '', 'nav-history-content');
  renderSessionGroups(content, list, rowFactory, emptyText);
  return disclosure;
}
function attachMainSessionMenu(item, session, active) {
  if (!live) return;
  const more = element(item, 'button', '', 'session-more');
  more.innerHTML = moreIcon;
  more.type = 'button';
  more.setAttribute('aria-label', `打开${session.title || '总会话'}的会话操作`);
  more.setAttribute('aria-expanded', 'false');
  more.title = '会话操作';
  const menu = element(document.body, 'div', '', 'session-actions-menu');
  menu.id = `main-session-actions-${Math.random().toString(36).slice(2, 9)}`;
  menu.setAttribute('role', 'menu');
  more.setAttribute('aria-controls', menu.id);
  more.onclick = event => {
    event.stopPropagation();
    const open = menu.hasAttribute('open');
    closeSessionMenus();
    more.setAttribute('aria-expanded', String(!open));
    if (!open) {
      menu.setAttribute('open', '');
      const rect = more.getBoundingClientRect();
      const width = Math.max(menu.offsetWidth, 148);
      const left = Math.min(Math.max(8, rect.right - width), window.innerWidth - width - 8);
      let top = rect.bottom + 5;
      if (top + menu.offsetHeight > window.innerHeight - 8) top = Math.max(8, rect.top - menu.offsetHeight - 5);
      menu.style.left = `${left}px`;
      menu.style.top = `${top}px`;
      menu.querySelector('button')?.focus();
    }
  };
  const actions = active ? [['rename', '重命名']] : [['rename', '重命名'], ['archive', '归档'], ['delete', '删除']];
  for (const [kind, text] of actions) {
    const option = element(menu, 'button', text, `session-action ${kind}`);
    option.type = 'button';
    option.setAttribute('role', 'menuitem');
    option.onclick = event => { event.stopPropagation(); mainSessionAction(session, kind); };
  }
}
function mainSessionRow(parent, session, action, active=false) {
  const item = element(parent, 'div', '', 'project-row main-session-row');
  item.classList.toggle('active', active);
  item.setAttribute('aria-current', String(active));
  item.tabIndex = 0;
  item.setAttribute('role', 'button');
  const label = session.title || '当前会话';
  const accessible = [label, '总会话 Session', sessionTime(session)].filter(Boolean).join('，');
  item.setAttribute('aria-label', accessible);
  const title = element(item, 'div', '', 'project-row-title');
  element(title, 'strong', label);
  element(title, 'time', sessionTime(session));
  if(desktop && area==='daily'){const badge=element(title,'small','','badge');badge.dataset.unreadSession=session.id;updateUnread(badge);}
  item.title = accessible;
  item.onclick = event => { if (!event.target.closest('.session-more, .session-actions-menu')) { closeSessionMenus(); action(); } };
  item.onkeydown = event => {
    if ((event.key === 'Enter' || event.key === ' ') && !event.target.closest('.session-more, .session-actions-menu')) { event.preventDefault(); action(); }
  };
  attachMainSessionMenu(item, session, active);
  return item;
}

function conversationHeading(parent, label, path, action, actionLabel) {
  const row = element(parent, 'div', '', 'nav-heading-row');
  const heading = button(row, '', action, 'nav-heading-action');
  heading.setAttribute('aria-label', `打开${label}`);
  navIcon(heading, path);
  element(heading, 'strong', label);
  const add = button(row, '＋', action, 'nav-add-button');
  add.setAttribute('aria-label', actionLabel);
  add.title = actionLabel;
  return {row, heading, add};
}
function navigate() {
  closeSessionMenus();
  document.querySelectorAll('.session-actions-menu').forEach(menu => menu.remove());
  const nav = $('nav');
  rememberNavigationDisclosureState();
  nav.replaceChildren();

  const conversations = element(nav, 'div', '', 'nav-conversations');
  sessionSearch(conversations);

  const main = element(conversations, 'section', '', 'nav-primary-group nav-main-group');
  conversationHeading(main, '总会话', 'M4 5.5h11a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2H8l-3 2.5V13H4a2 2 0 0 1-2-2V7.5a2 2 0 0 1 2-2ZM9 3.5h10a2 2 0 0 1 2 2v5', () => setArea('daily'), '新建总会话').add.onclick = () => createMainSession();
  const mainPinned = sessions.find(session => String(session.id) === String(dailyPinnedId)) || dailySession;
  if (mainPinned) {
    mainSessionRow(main, mainPinned, () => switchMainSession(mainPinned.id), pageOverlay.hidden && area === 'daily' && current === mainPinned);
  }
  const mainHistory = sessions.filter(session => String(session.id) !== String(mainPinned?.id) && sessionMatches(session));
  historyDisclosure(main, '历史会话', mainHistory, (parent, session) => {
    mainSessionRow(parent, session, () => switchMainSession(session.id), pageOverlay.hidden && area === 'daily' && current === session);
  }, {emptyText:'还没有其他总会话', stateKey:'mainHistory'});

  const chat = element(conversations, 'section', '', 'nav-primary-group nav-chat-group');
  const chatHeading = conversationHeading(chat, '主动聊天', 'M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16ZM8 12h.01M12 12h.01M16 12h.01', () => setArea('proactive'), '新建聊天');
  chatHeading.add.onclick = () => createProactiveChat();
  if (proactiveUnread) element(chatHeading.heading, 'span', '新', 'badge');
  const proactivePinned = proactiveSessions.find(session => String(session.id) === String(proactivePinnedId)) || proactiveCurrent;
  if (proactivePinned) {
    const active = pageOverlay.hidden && area === 'proactive' && current === proactivePinned;
    sessionRow(chat, proactivePinned, proactivePinned.title || '当前聊天', () => switchProactiveSession(proactivePinned.id), active, '当前主动聊天', sessionStatus(proactivePinned, active));
  }
  const proactiveHistory = proactiveSessions.filter(session => String(session.id) !== String(proactivePinned?.id) && sessionMatches(session));
  historyDisclosure(chat, '聊天历史', proactiveHistory, (parent, session) => {
    sessionRow(parent, session, session.title || '聊天 Session', () => switchProactiveSession(session.id), pageOverlay.hidden && area === 'proactive' && current === session, '独立聊天 Session', sessionStatus(session, current === session));
  }, {emptyText:'还没有其他聊天', stateKey:'proactiveHistory'});

  const lowFrequency = element(nav, 'section', '', 'nav-tools');
  const tools = [
    ['微信连接', '', 'wechat'],
    ['定时任务', '查看计划中的工作', ''],
    ['设置', '连接与提醒', '']
  ];
  const toolIcons = {
    '工作总览':'M4 3.5h16a1 1 0 0 1 1 1v15a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1ZM7 9l1.5 1.5L11 7.7M14 9h3M7 15h10',
    '微信连接':'M15 9c0-3.3-3-5.5-6.5-5.5S2 6 2 9c0 1.8.9 3.3 2.4 4.3L4 16l3-1.6 1.4.1M22 14.6c0-3-2.7-5.1-6-5.1s-6 2.1-6 5.1 2.7 5 6 5l1.9-.3 2.8 1.4-.5-2.6a4.6 4.6 0 0 0 1.8-3.5ZM14 14h.1m3.6 0h.1',
    '定时任务':'M21 12a9 9 0 1 1-18 0 9 9 0 0 1-18 0ZM12 7v5l3.5 2',
    '设置':'M3 7h4m5 0h9M3 17h9m5 0h4M12 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0ZM17 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0Z'
  };
  for (const [name, detail, kind] of tools) {
    const item = button(lowFrequency, pageTitle(name), () => show(name), 'side-item');
    if ((pageOverlay.hidden ? opened : pageOverlay.dataset.page) === name) item.classList.add('active');
    item.insertAdjacentHTML('afterbegin', `<svg class="nav-symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="${toolIcons[name]}"/></svg>`);
    item.setAttribute('aria-label', [name, detail].filter(Boolean).join('，'));
    if (kind === 'wechat') {
      item.classList.add('wechat-nav-item');
      const connection = wechatState?.bound ? 'connected' : wechatStateError ? 'unknown' : 'disconnected';
      item.dataset.connected = String(connection === 'connected');
      item.dataset.connectionState = connection;
      const status = element(item, 'span', '', 'wechat-nav-connection');
      element(status, 'span', '', 'wechat-status-dot');
      element(status, 'span', connection === 'connected' ? '已连接' : connection === 'unknown' ? '无法确认' : '未连接');
    }
  }

  updateDesktopChrome();
}

function rememberVisibleSession() {
  if (!current) return;
  current.draft = editor.value;
  current.scroll = feed.scrollTop;
  current.attachments = attachments;
  if (area === 'daily') {
    dailySession = current;
    current.reading = readingPosition();
  }
  if (area === 'proactive' && current.proactive) proactiveCurrent = current;
  if (area === 'work') hub = current;
}
async function mainSessionAction(session, kind) {
  if (!live || modelSaving || busyFor('daily') || session.saving) return;
  closeSessionMenus();
  let title;
  if (kind === 'rename') {
    title = window.prompt('重命名总会话', session.title || '')?.trim();
    if (!title) return;
    title = title.slice(0, 80);
  }
  if (kind === 'delete' && !window.confirm(`删除“${session.title || '总会话'}”后无法恢复，确定继续吗？`)) return;
  session.saving = true;
  try {
    await desktopRequest(`/main-conversation/sessions/${session.id}/manage`, {action:kind, ...(title ? {title} : {})});
    if (kind === 'rename') {
      session.title = title;
    } else if (kind === 'restore') {
      session.archived = false;
      session.main = true;
      archivedSessions.delete(`main:${session.id}`);
      await sync();
    } else {
      const index = sessions.indexOf(session);
      if (index >= 0) sessions.splice(index, 1);
      dailyPositions.delete(session.id);
      if (kind === 'archive') archivedSessions.set(`main:${session.id}`, {...session, main:true, archived:true});
      await sync();
    }
    navigate();
    $('#notice').textContent = ({rename:'已重命名', archive:'已归档，可在设置中恢复', restore:'已恢复', delete:'已删除'})[kind];
  } catch (error) {
    $('#notice').textContent = error.message || '未完成总会话操作，请刷新核对。';
  } finally { session.saving = false; }
}
async function switchMainSession(sessionId) {
  if (!live || modelSaving || attachmentBusy || sessionId == null) return;
  if (area !== 'daily') setArea('daily');
  if (!busyFor('daily') && String(current.id) !== String(sessionId)) await sync(null, String(sessionId));
  if (area === 'daily') editor.focus();
}
async function createMainSession() {
  if (!live || modelSaving || busyFor('daily') || attachmentBusy) return;
  if (area !== 'daily') setArea('daily');
  await sync(null, 'new');
  if (area === 'daily' && stamp) editor.focus();
}
async function loadProactiveSessions(selectId=null, activate=false) {
  if (!live || proactiveLoading) return;
  proactiveLoading = true;
  const origin = current;
  const navigationEpoch = proactiveNavigationEpoch;
  try {
    const response = await fetch('/proactive-sessions', {headers:{'X-Preview':key}, signal:AbortSignal.timeout(10000), cache:'no-store'});
    if (!response.ok) throw Error();
    const data = await response.json();
    if (navigationEpoch !== proactiveNavigationEpoch && current !== emptyChat) return;
    for (const key of archivedSessions.keys()) if (key.startsWith('proactive:')) archivedSessions.delete(key);
    for (const item of data.sessions || []) if (item.archived) archivedSessions.set(`proactive:${item.id}`,{...item,proactive:true});
    const previous = new Map(proactiveSessions.map(item => [item.id,item]));
    const pinnedEntry = proactiveSessions.find(item => String(item.id) === String(proactivePinnedId));
    proactiveSessions = (data.sessions || []).filter(item=>!item.archived).map(item =>
      Object.assign(previous.get(item.id) || {messages:[]}, item, {work:false, proactive:true}));
    if (pinnedEntry && !proactiveSessions.some(item => String(item.id) === String(pinnedEntry.id))) {
      proactiveSessions.push(pinnedEntry);
    }
    const selected = selectId || data.current_session_id || proactiveCurrent?.id || proactiveSessions[0]?.id;
    // The pinned companion entry is a navigation home, not the last session the
    // user merely opened. A historical session becomes pinned only after a
    // confirmed new message (or when a new chat is explicitly created).
    if (!proactivePinnedId || !proactiveSessions.some(item => String(item.id) === String(proactivePinnedId))) {
      proactivePinnedId = proactiveSessions.find(item => String(item.id) === String(selected))?.id || proactiveSessions[0]?.id || null;
    }
    if (selected && !busyFor('proactive') && (current === emptyChat || (origin === current && (area === 'proactive' || activate)))) await switchProactiveSession(selected, activate);
    else { navigate(); render(); }
  } catch {
    $('#notice').textContent = '主动聊天列表暂时无法读取，稍后可以重试。';
  } finally { proactiveLoading = false; }
}
async function switchProactiveSession(sessionId, focus=true) {
  if (!live || modelSaving || busyFor('proactive') || attachmentBusy || !sessionId) return;
  const session = proactiveSessions.find(item => String(item.id) === String(sessionId));
  if (!session) return;
  const selection = ++chatSelection, origin = current;
  try {
    const response = await fetch(`/proactive-session/${session.id}`, {headers:{'X-Preview':key}, signal:AbortSignal.timeout(10000), cache:'no-store'});
    if (!response.ok) throw Error();
    const data = await response.json();
    if (selection !== chatSelection || current !== origin || busyFor('proactive') || attachmentBusy) return;
    session.messages = data.messages || [];
    session.title = data.session?.title || session.title || '聊天 Session';
    displaySession('proactive', session);
    // 打开当前主动聊天就代表用户已经看到消息。必须通过正式的已读接口
    // 清除服务端 unread，否则导航栏会在每次刷新后继续显示“新”。
    // 已读接口会在后端校验会话归属；历史会话请求会被安全拒绝。
    const through = session.messages.reduce((max, item) => Math.max(max, Number(item.id) || 0), 0);
    if (through > 0) {
      try {
        const read = await fetch('/proactive-read', {
          method: 'POST',
          headers: {'X-Preview': key, 'X-Session': stamp, 'Origin': location.origin, 'Content-Type': 'application/json'},
          body: JSON.stringify({session_id: session.id, through})
        });
        if (read.ok) {
          session.unread = false;
          proactiveUnread = false;
          navigate();
        }
      } catch { /* 已读失败不伪造本地状态，下一次打开继续核对。 */ }
    }
  } catch { $('#notice').textContent = '聊天记录暂时无法读取，请重试。'; }
}
async function createProactiveChat() {
  if (!live || modelSaving || busyFor('proactive')) return;
  try {
    const response = await fetch('/proactive-create', {method:'POST', headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin,'Content-Type':'application/json'}, body:'{}'});
    if (!response.ok) throw Error();
    const session = await response.json();
    await loadProactiveSessions(session.id, true);
    $('#notice').textContent = '已新建独立聊天。这里不会读取工作上下文。';
  } catch { $('#notice').textContent = '新建聊天失败，请稍后重试。'; }
}

async function loadThreadHistory(session) {
  const {messages}=await desktopRequest(`/conversations/work/${session.threadId}`, null, AbortSignal.timeout(10000));
  if (!session.messages.length) session.messages=messages;
  session.needsHistory=false;
}
async function switchSession(session) {
  if (modelSaving) return;
  if (live && area === 'work' && (!session || session.work)) {
    if (busy || attachmentBusy || (session===hub && !session.needsHistory)) return;
    if (!session && !hub.messages.length && !editor.value && !attachments.length) {editor.focus(); return;}
    if (session?.needsHistory) {
      try {
        await loadThreadHistory(session);
      } catch { $('#notice').textContent='无法读取工作任务，请重试。'; return; }
      if (area!=='work' || busy) return;
    }
    Object.assign(hub,{draft:editor.value,scroll:feed.scrollTop,attachments});
    for (const message of hub.messages) if (message.plan) message.plan.closed=true;
    hub = current = session || newThread();
    editor.value = hub.draft || '';
    attachments = hub.attachments || [];
    $('#notice').textContent = desktop ? '可在左侧找回工作任务。' : '各段对话共用当前工作。对话只在本窗口保留。';
    show('',false); renderAttachments(); render();
    feed.scrollTop = hub.scroll ?? feed.scrollHeight;
    editor.focus(); return;
  }
  if (live && area === 'work') { setArea('daily'); if (area !== 'daily') return; }
  current.scroll = feed.scrollTop;
  current.draft = editor.value;
  if (live) {
    if (!busyFor('daily') && stamp && current.id !== session.id) sync(null, session.id || 'new');
    return;
  }
  current = session;
  editor.value = current.draft || '';
  drawer(false);
  show(document.body.dataset.layout === 'a' ? pagesForArea()[0] : '',false);
  render();
  feed.scrollTop = current.scroll || 0;
  editor.focus();
}
function approval(parent) {
  const card = element(parent,'section','','detail-card approval');
  if (decision) {
    element(card,'strong',decision);
    element(card,'p','演示文件仍在本机，没有上传。');
    return;
  }
  element(card,'strong','允许上传扫描件吗？','approval-title');
  element(card,'p','调研记录.pdf · 3 页 · 1.2 MB');
  element(card,'p','交给 DeepSeek 识别扫描文字，可能产生解析费用。仅限这份文件，不修改原件。');
  const buttons = element(card,'div','','button-row');
  for (const label of ['不上传','允许这次','允许本任务']) {
    button(buttons,label,()=>{
      if (decision) return;
      decision = label === '不上传' ? '已拒绝上传' : `模拟提交 · ${label} · 等待确认`;
      render();
      show(opened);
    },'secondary');
  }
  element(card,'small','本任务允许重复解析这份文件，任务结束后失效。');
}
// Treat the reply as text throughout. Never load media or execute markup from the model.
function copyText(parent, text, label) {
  const copy = button(parent,label,async()=>{
    try {
      await navigator.clipboard.writeText(text);
      copy.textContent = '已复制';
    } catch {copy.textContent = '请选中文字复制'}
    setTimeout(()=>{copy.textContent=label},2400);
  },'quiet-button copy');
  copy.setAttribute('aria-live','polite');
}
function traceLabel(kind) {
  return ({run:'任务执行',artifact:'生成产物',runtime_event:'运行事件',sandbox:'沙箱',dispatch:'分派任务',model:'模型处理', tool:'工具调用', agent_tool:'工具调用', conversation_run:'Agent Loop', model_call:'模型请求', runtime_preparation:'运行环境', approval:'等待确认', delivery:'交付', system:'系统处理'}[kind] || kind || '运行步骤');
}
function renderTrace(parent, trace) {
  if (!trace || !Array.isArray(trace.operations) || !trace.operations.length) return;
  const details = element(parent, 'details', '', 'run-trace');
  element(details, 'summary', `本轮过程 · ${trace.operations.length} 步`);
  const list = element(details, 'div', '', 'run-trace-list');
  for (const operation of trace.operations) {
    const row = element(list, 'div', '', `run-trace-row ${operation.status || ''}`);
    const dot = element(row, 'span', '', 'run-trace-dot');
    dot.setAttribute('aria-hidden', 'true');
    const copy = element(row, 'div', '', 'run-trace-copy');
    element(copy, 'strong', traceLabel(operation.kind));
    if (operation.summary) element(copy, 'span', operation.summary);
    if (operation.error_category) element(copy, 'small', operation.error_category);
  }
}
function setPanelToggle(opened, label='工作环境') {
  const toggle = $('#panelButton');
  if (!toggle) return;
  const action = opened ? `收起${label}` : `打开${label}`;
  toggle.setAttribute('aria-expanded', String(!!opened));
  toggle.setAttribute('aria-label', action);
  toggle.title = action;
}
function panelMotionDuration() {
  return barPreferences.reduceMotion || matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 240;
}
const picker = $('#modelPicker');
const modelMenu = $('#modelMenu');
const levelLabels = {off:'关闭',low:'低',high:'高',max:'最高'};
let modelTarget, modelSaving=false, modelRequest=0;
function modelPath(session,space) {
  if (space==='work' && !session.threadId) return '/conversation-models';
  return `/conversation-models/${space==='daily'?'main':space}/${space==='work'?session.threadId:session.id}`;
}
function showModelLabel(data) {
  const selected=data.models.find(m=>m.alias===data.current);
  const level=data.level || selected?.level;
  model=data.name || '默认模型';
  picker.textContent=`${model}${levelLabels[level] ? ' · '+levelLabels[level] : ''}`;
  picker.title=`当前模型：${model}`;
  picker.setAttribute('aria-label',`切换模型，当前为 ${model}`);
  picker.disabled=busy || modelSaving || (!data.models.some(m=>m.available && m.alias!==data.current) && !selected?.levels.length);
}
async function refreshPicker(open=false) {
  if (!live) return;
  syncPermissionPicker();
  const session=current,space=area;
  const readonly=space==='proactive' && (!session.proactive || session.status==='superseded');
  if (session!==modelTarget && !modelMenu.hidden) closeModelMenu();
  picker.hidden=readonly || !stamp;
  if (readonly || !stamp) { modelTarget=null; return; }
  if (!open && session===modelTarget) {
    if (session.catalog) showModelLabel(session.catalog);
    return;
  }
  modelTarget=session;
  const seq=++modelRequest;
  picker.disabled=true;
  if (!open) picker.textContent='读取模型…';
  try {
    const data=await desktopRequest(modelPath(session,space));
    if (session!==current || seq!==modelRequest || area!==space) return;
    session.catalog=data;
    if(desktop)sessionStatusBar();
    showModelLabel(data);
    if (open && !picker.disabled) openModelMenu(data,session,space);
  } catch {
    if (seq!==modelRequest) return;
    picker.textContent='重新读取模型'; picker.disabled=false; modelTarget=null;
  }
}
async function changeModel(item,level,session,space) {
  if (busy || modelSaving || current!==session || area!==space) return;
  if (attachments.some(a=>a.kind==='image') && !item.images) {
    $('#notice').textContent='此模型不支持图片，请先移除图片或选择其他模型。'; return;
  }
  modelSaving=true; picker.disabled=true; closeModelMenu();
  try {
    if (space==='work') await ensureThread(session);
    const data=await desktopRequest(modelPath(session,space),{alias:item.alias,level});
    if (current!==session || area!==space) return;
    if (space==='daily' && !session.id) {
      session.id=data.session_id;
      stamp=`${session.id}:0`;
    }
    session.catalog=data;
    if(desktop)sessionStatusBar();
    $('#notice').textContent=`当前会话已切换至 ${data.name}。`;
  } catch(error) { $('#notice').textContent=error.message || '切换未确认，请重试。'; }
  finally {
    modelSaving=false;
    modelTarget=null; refreshPicker();
    if (session===current) editor.focus();
  }
}
function openModelMenu(data,session,space) {
  modelMenu.replaceChildren();
  element(modelMenu,'strong','当前会话模型');
  const list=element(modelMenu,'div','','model-options');
  list.setAttribute('role','radiogroup'); list.setAttribute('aria-label','选择模型');
  const info=element(modelMenu,'small');
  const describe=item=>{
    info.textContent=item.reason || [`${item.context.toLocaleString()} 上下文`,item.images?'支持图片':'仅文本'].join(' · ');
  };
  const selected=data.models.find(item=>item.alias===data.current);
  for (const item of data.models) {
    const active=item.alias===data.current;
    const option=button(list,'',()=>active ? closeModelMenu() : changeModel(item,null,session,space),'model-choice');
    option.disabled=!item.available;
    option.setAttribute('role','radio'); option.setAttribute('aria-checked',String(active));
    element(option,'span',active?'✓':'');
    element(option,'span',item.model);
    if (item.reason) element(option,'small',item.reason);
    option.onmouseenter=option.onfocus=()=>describe(item);
  }
  if (selected) describe(selected);
  if (selected?.levels.length && selected.available) {
    element(modelMenu,'strong','思考强度');
    const levels=element(modelMenu,'div','','model-levels');
    for (const value of selected.levels) {
      const option=button(levels,levelLabels[value],()=>changeModel(selected,value,session,space),'model-choice');
      option.setAttribute('aria-pressed',String(value===(data.level || selected.level)));
    }
  }
  placeComposerMenu(picker,modelMenu);
  (list.querySelector('[aria-checked=true]:enabled') || list.querySelector(':enabled'))?.focus();
}
function placeComposerMenu(anchor,menu) {
  const rect=anchor.getBoundingClientRect();
  const top=rect.top;
  menu.style.left=`${Math.max(8,Math.min(innerWidth-316,rect.left))}px`;
  menu.style.bottom=`${innerHeight-top+6}px`;
  menu.style.maxHeight=`${top-16}px`;
  menu.hidden=false;
  anchor.setAttribute('aria-expanded','true');
}
function bindComposerMenu(anchor,menu) {
  document.body.append(menu);
  const close=()=>{
    menu.hidden=true;
    anchor.setAttribute('aria-expanded','false');
  };
  const dismiss=event=>{
    if (!menu.hidden && !menu.contains(event.target) && !anchor.contains(event.target)) close();
  };
  document.addEventListener('pointerdown',dismiss);
  document.addEventListener('focusin',dismiss);
  window.addEventListener('resize',close);
  menu.onkeydown=event=>{
    if (event.key==='Escape') { event.stopPropagation(); close(); anchor.focus(); }
    if (!['ArrowDown','ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    const items=[...menu.querySelectorAll('button:enabled')];
    items[(items.indexOf(document.activeElement)+(event.key==='ArrowUp'?-1:1)+items.length)%items.length]?.focus();
  };
  return close;
}
const closeModelMenu=bindComposerMenu(picker,modelMenu);
picker.onclick=()=>{
  if (!modelMenu.hidden) closeModelMenu();
  else if (!busy && !modelSaving) refreshPicker(true);
};
const permissionPicker=$('#permissionPicker'),permissionMenu=$('#permissionMenu');
const closePermissions=bindComposerMenu(permissionPicker,permissionMenu);
const permissionPath='/runtime/project-permissions';
const permissionModes={
  ask:['询问我','需要新增权限时，先征求你的同意。'],
  auto:['替我审批','仅本次服务。自动处理产物，已信任项目可由模型代审，计入用量。'],
  full:['完全访问','重启后保留。直接处理产物和已授权项目，不再逐次代审。']
};
function permissionChoice(data) {
  const mode=data.desktop_mode || (data.mode==='interactive'?'ask':null);
  if(mode && Object.hasOwn(permissionModes,mode))return {mode,label:permissionModes[mode][0]};
  // Earlier CLI policies are not a grant for either desktop automation mode.
  const legacy={smart:data.delegated?'命令行代审':data.project_checks?'智能审批':'办公审批',unattended:'无人值守'};
  if(!Object.hasOwn(legacy,data.mode))throw Error('无法识别当前权限');
  return {mode:null,label:legacy[data.mode]};
}
const permissionFeedback=element(document.body,'div','','permission-feedback');
permissionFeedback.hidden=true;
permissionFeedback.setAttribute('role','status');
let permissionSession,permissionRead=0,permissionSaving=false,feedbackTimer;
function hidePermissionFeedback() {
  clearTimeout(feedbackTimer);
  permissionFeedback.hidden=true;
}
function showPermissionFeedback(label,restore) {
  hidePermissionFeedback();
  permissionFeedback.replaceChildren();
  element(permissionFeedback,'span',`已切换为${label}`);
  if(restore)button(permissionFeedback,'恢复询问我',()=>savePermission({mode:'ask'}));
  const rect=permissionPicker.getBoundingClientRect();
  permissionFeedback.style.left=`${Math.max(8,Math.min(innerWidth-284,rect.left))}px`;
  permissionFeedback.style.bottom=`${innerHeight-permissionPicker.closest('.composer').getBoundingClientRect().top+6}px`;
  permissionFeedback.hidden=false;
  feedbackTimer=setTimeout(hidePermissionFeedback,restore?6500:2400);
}
window.addEventListener('resize',hidePermissionFeedback);
function syncPermissionPicker(force=false) {
  permissionPicker.hidden=!desktop || !['daily','proactive'].includes(area) || !stamp;
  const session=permissionPicker.hidden ? null : current;
  if (!force && session===permissionSession) return;
  permissionSession=session;
  hidePermissionFeedback();
  closePermissions();
  if (session && !permissionSaving) readPermissions();
}
function displayPermission(mode,label) {
  permissionPicker.dataset.mode=mode||'legacy';
  permissionPicker.textContent=label;
  permissionPicker.title=`当前会话权限：${label}`;
  permissionPicker.setAttribute('aria-label',`选择工作权限，当前为${label}`);
}
async function readPermissions(open=false) {
  const read=++permissionRead;
  const companion=area==='proactive';
  const session=current;
  const sessionId=session?.id ? Number(session.id) : null;
  try {
    if (!sessionId) throw Error('当前会话尚未准备好');
    const query=`?session_id=${encodeURIComponent(sessionId)}`;
    const data=await desktopRequest(companion?`/proactive-access${query}`:permissionPath+query,undefined,AbortSignal.timeout(10000));
    if (read!==permissionRead || current!==session || (area==='proactive')!==companion) return;
    const {mode,label}=companion ? companionPermissionChoice(data) : permissionChoice(data);
    displayPermission(mode,label);
    if (open && !permissionMenu.hidden) showPermissionModes(mode,data);
  } catch {
    if (read!==permissionRead) return;
    permissionPicker.textContent='核对权限';
    permissionPicker.title='未能读取权限，点击重试';
    permissionPicker.setAttribute('aria-label',permissionPicker.title);
    closePermissions();
  }
}
function companionPermissionChoice(data) {
  const mode=data?.mode || data?.network_mode;
  const labels={autonomous:'自主陪伴',on_request:'仅提问时联网',offline:'离线陪伴'};
  if (!Object.hasOwn(labels,mode)) throw Error('无法读取当前主动聊天权限');
  return {mode,label:labels[mode]};
}
const companionPermissionModes={
  autonomous:['自主陪伴','聊天时可自主查询公开信息，也可在后台发现值得分享的内容。'],
  on_request:['仅提问时联网','只在你明确询问实时或公开信息时查询，后台不会主动搜索。'],
  offline:['离线陪伴','不使用公开网络，只使用主动聊天允许的会话和记忆。']
};
function showPermissionModes(selected,data) {
  const companion=area==='proactive';
  permissionMenu.replaceChildren();
  element(permissionMenu,'strong',companion?'主动聊天 · 联网权限':'工作权限 · 当前会话');
  if (!selected) element(permissionMenu,'small',`当前沿用旧设置：${permissionPicker.textContent}。选择后替换。`);
  if (companion) {
    const details=element(permissionMenu,'details');
    element(details,'summary','主动聊天可以做什么');
    element(details,'p','公开联网仅用于读取公开资料；不会读取工作区、执行命令、创建任务或向第三方发送信息。搜索词不携带工作内容和私人身份信息。');
    for (const [mode,[label,summary]] of Object.entries(companionPermissionModes)) {
      const active=selected===mode;
      const choice=button(permissionMenu,'',()=>active?closePermissions():savePermission({mode}),'model-choice');
      choice.setAttribute('aria-pressed',String(active)); choice.dataset.mode=mode;
      element(choice,'span',active?'✓':''); element(choice,'span',label); element(choice,'small',summary);
    }
    permissionMenu.append(details);
    (permissionMenu.querySelector('[aria-pressed=true]') || permissionMenu.querySelector('button'))?.focus({preventScroll:true});
    return;
  }
  if (data.review_expired) element(permissionMenu,'small','本次服务的代审未开启，已恢复询问。');
  const details=element(permissionMenu,'details');
  element(details,'summary','权限范围与模型用量');
  element(details,'p','自动处理仅限本任务的产物目录，每轮 30 分钟。不会新增目录信任、开放任意命令或批准覆盖原件。切换仅绑定当前总会话；新会话会单独记住自己的权限，不影响主动聊天。');
  element(details,'p','替我审批：始终信任的项目可复核局部编辑、单测及公开网页请求。最多 3 次模型审批。发送短指令及相对文件名、改动长度、依赖名或网址、搜索词，不附文件正文。明确指定的公开搜索词可交给 DeepSeek。');
  for (const [mode,[label,summary]] of Object.entries(permissionModes)) {
    const active=selected===mode;
    const payload={mode};
    const choice=button(permissionMenu,'',()=>active?closePermissions():savePermission(payload),'model-choice');
    choice.setAttribute('aria-pressed',String(active));
    choice.dataset.mode=mode;
    element(choice,'span',active?'✓':'');element(choice,'span',label);
    const description=element(choice,'small',summary);
    if (!active && mode!=='ask') {
      choice.disabled=true;
      desktopRequest(`/runtime/smart-trust?desktop_mode=${mode}`,undefined,AbortSignal.timeout(10000)).then(profile=>{
        if (!choice.isConnected || permissionMenu.hidden) return;
        if (profile.desktop_mode!==mode || !/^[a-f0-9]{64}$/.test(profile.fingerprint)) throw Error('权限范围未核实。');
        payload.fingerprint=profile.fingerprint;
        if (profile.node_image && !details.querySelector('.check-images')) {
          const images=[profile.node_image,profile.image].filter(Boolean).map(image=>image.slice(0,19));
          element(details,'p',`始终信任的项目可在断网沙箱运行选定代码和测试，输出会返回模型。镜像：${images.join('、')}`,'check-images');
        }
        choice.disabled=false;
      }).catch(()=>{description.textContent='暂时无法核对权限，请重新打开。';});
    }
  }
  permissionMenu.append(details);
  (permissionMenu.querySelector('[aria-pressed=true]') || permissionMenu.querySelector('button'))?.focus({preventScroll:true});
}
async function savePermission(payload) {
  if (permissionSaving || permissionPicker.hidden || (permissionMenu.hidden && payload.mode!=='ask')) return;
  const session=current;
  const sessionId=session?.id ? Number(session.id) : null;
  const companion=area==='proactive';
  if (!sessionId) return;
  hidePermissionFeedback();
  permissionSaving=true;permissionPicker.disabled=true;closePermissions();
  ++permissionRead;
  permissionPicker.textContent='核对权限…';
  try {
    const data=await desktopRequest(companion?'/proactive-access':permissionPath, companion?{session_id:sessionId,mode:payload.mode}:{...payload,session_id:sessionId},AbortSignal.timeout(15000));
    if (current!==session || (area==='proactive')!==companion) return;
    const {mode,label}=companion ? companionPermissionChoice(data) : permissionChoice(data);
    if (mode!==payload.mode) throw Error('权限设置已变化，请重新核对。');
    displayPermission(mode,label);
    if (!permissionPicker.hidden) showPermissionFeedback(label,!companion && mode!=='ask');
  } catch (error) {
    if (current!==session || (area==='proactive')!==companion) return;
    if (!permissionPicker.hidden) $('#notice').textContent=error.message || '切换未确认，请核对权限。';
    if (!permissionPicker.hidden) readPermissions();
  } finally {
    permissionSaving=false;permissionPicker.disabled=false;
  }
}
permissionPicker.onclick=()=>{
  hidePermissionFeedback();
  if (!permissionMenu.hidden) return closePermissions();
  permissionMenu.replaceChildren();
  element(permissionMenu,'strong','正在核对权限…');
  placeComposerMenu(permissionPicker,permissionMenu);
  readPermissions(true);
};
window.addEventListener('focus',()=>{if (desktop && permissionMenu.hidden) syncPermissionPicker(true);});
function render() {
  updateWorkSpace();
  if (area === 'proactive') clearPrediction();
  if (live) editor.disabled = current === emptyChat;
  refreshPicker();
  if (opened === '工作环境' && panel.dataset.environmentArea !== (area === 'proactive' ? 'chat' : 'work')) show('工作环境', false);
  saveDesktop();
  if (live) {
    editor.placeholder = area === 'proactive' ? '随便聊聊，不会读取工作内容' : (current === hub ? '描述要做的事情、查看进度，或继续一项工作' : '直接提问、讨论，或交代一件事情');
  }
  $('h1').title = $('h1').textContent = current.title;
  const environmentLabel = area === 'proactive' ? '聊天环境' : '工作台';
  setPanelToggle(!!opened, environmentLabel);
  $('#details').setAttribute('aria-label', environmentLabel);
  $('#context').hidden = desktop;
  if (!desktop) $('#context').textContent = live ? (area === 'work' ? '工作 Session · 当前目录 · '+navigationLabel('work_tasks') : (area === 'proactive' ? '聊天 Session · 独立上下文' : '总会话 · 可以继续聊天')) : current === sessions[0] ? '研究项目 · '+(decision || '等待你的决定') : (current?.work ? '工作 Session · 当前目录' : '总会话');
  const owner = live && area === 'daily' ? current.id : null;
  if (!owner || renderedOwner !== owner || !current.messages.length) {
    thread.replaceChildren();
    messageNodes.clear();
    renderedOwner = owner;
  } else thread.querySelector('#empty')?.remove();
  let cursor = thread.firstElementChild;
  let lastUser;
  const retained = new Set();
  if (!current.messages.length && !busy) {
    const empty = element(thread,'div');
    empty.id = 'empty';
    element(empty,'span',area === 'proactive' ? '主动聊天' : (current === hub ? '工作进展' : '主会话'),'empty-kicker');
    element(empty,'h2',area === 'proactive' ? '想聊点什么？' : (current === hub ? '接下来处理什么？' : '有什么想聊的？'));
    element(empty,'p',area === 'proactive' ? '这是独立的聊天空间，不会读取工作目录或任务。' : (current === hub ? '直接交代一件工作，或先查看需要你决定的事项。' : live ? '可以直接提问，也可以交代一件事情。' : '输入一句话开始，也可以从左侧切换会话。'));
    if (current === emptyChat) button(empty,'新建独立聊天',createProactiveChat,'secondary');
    if (current === hub) {
      const actions = element(empty, 'div', '', 'hub-shortcuts button-row');
      button(actions,'查看未完成的工作',()=>submitWorkProgressDialogue('现在有哪些工作？'),'secondary');
      button(actions,'查看最近结果',()=>submitWorkProgressDialogue('查看最近的结果'),'secondary');
      button(actions,'待我处理',()=>show('待我处理'));
    }
  }
  for (const message of current.messages) {
    const user = message.role === 'user';
    const previousUser = lastUser;
    if (user) lastUser = message;
    const cached = owner && message.id && messageNodes.get(message.id);
    if (cached && cached.message === message && cached.trace === message.trace && (user || cached.prompt === previousUser?.content)) {
      retained.add(message.id);
      if (cached.article !== cursor) thread.insertBefore(cached.article, cursor);
      cursor = cached.article.nextElementSibling;
      continue;
    }
    const article = document.createElement('article');
    article.className = user ? 'message user' : 'message assistant';
    if (cached?.article === cursor) cursor = cursor.nextElementSibling;
    if (cached) cached.article.remove();
    thread.insertBefore(article, cursor);
    if (owner && message.id) {
      article.dataset.messageId=message.id;
      retained.add(message.id);
      messageNodes.set(message.id,{article,message,trace:message.trace,prompt:previousUser?.content});
    }
    if (!user) element(article,'span','O','avatar');
    const content = element(article,'div','','message-body');
    if (user) {
      if(message.image_count||message.reference_names?.length){
        const files=element(content,'div','','message-images');
        for(const name of message.reference_names||[])fileLabel(element(files,'div','','message-file'),name);
        for(let i=0;i<(message.image_count||0);i++)element(files,'span',attachmentLabel(i),'message-image');
      }
      element(content,'div',message.content,'message-text');
      if (live && area === 'daily') {
        const actions = element(content,'div','','message-actions');
        const edit = button(actions,'编辑为新消息',()=>{
          if (busy) return;
          editor.value = message.content || '';
          attachments = [];
          renderAttachments();
          $('#notice').textContent = '已带回输入框。确认内容后点击发送，原消息不会被覆盖。';
          editor.focus();
          editor.selectionStart = editor.selectionEnd = editor.value.length;
        },'message-edit-button');
        edit.title = '将这条消息带回输入框，作为新消息发送';
      }
    } else if(!workMessage(content,message)) {
      readReply(element(content,'div','','message-text'),message.content);
      if(!desktop)renderTrace(content, message.trace);
      else if(message.elapsed!=null)finishedRun(content,message);
      if (message.plan) hubChoices(content, message.plan);
      const actions = element(content,'div','','message-actions');
      copyText(actions,message.content,'复制回复');
      if (live && area === 'daily' && message.id) {
        if (previousUser?.content) {
          const regenerate = button(actions,'重新生成',()=>forkAndSend(message.id, previousUser.content),'message-edit-button');
          regenerate.title = '保留当前会话，从这条回复前创建新会话并重新发送原问题';
        }
      }
    }
    if (!live && current === sessions[0] && message === current.messages[1]) {
      const file = button(content,'',()=>show('产物'),'result-card');
      element(file,'strong','调研报告　›');
      element(file,'span','第 2 版 · 已保存 · 未接受 · 尚未发送','meta');
      approval(content);
    }
  }
  while (cursor) {
    const stale = cursor;
    cursor = cursor.nextElementSibling;
    stale.remove();
  }
  for (const id of messageNodes.keys()) if (!retained.has(id)) messageNodes.delete(id);
  if(desktop && area==='daily')updateTaskCards();
  if(desktop && current.messages.at(-1)?.pending)pendingRun();
  $('#hint').textContent = live ? '' : '仅演示，不会外发';
  navigate();
}
const sandboxStates = {
  standby:['已释放','released'], warming:['准备中','waiting'], running:['执行中','active'], warm:['空闲','ready'],
  releasing:['释放中','waiting'], unavailable:['不可用','error'], disabled:['未启用','released']
};
let sandboxPollTimer = null;
let sandboxPollTarget = null;
let sandboxPollRequest = 0;
async function updateSandbox(status) {
  if (!status?.isConnected) return;
  const request = ++sandboxPollRequest;
  let data;
  try { data = await desktopRequest('/console/sandbox', null, AbortSignal.timeout(5000)); }
  catch { data = {status:'unavailable'}; }
  // 旧请求不能覆盖较新的状态；任务执行期间也要显示 warming/running/warm，
  // 不能因为工作台的活动刷新被 busy 短路而一直停留在初始“已释放”。
  if (!status.isConnected || request !== sandboxPollRequest) return;
  const [label,tone]=sandboxStates[data?.status] || ['待核对','waiting'];
  status.lastChild.textContent=label;
  status.className=`environment-header-status ${tone}`;
}
function watchSandbox(status) {
  sandboxPollTarget = status;
  if (sandboxPollTimer) clearInterval(sandboxPollTimer);
  updateSandbox(status);
  sandboxPollTimer = setInterval(() => {
    if (!sandboxPollTarget?.isConnected) {
      clearInterval(sandboxPollTimer);
      sandboxPollTimer = null;
      sandboxPollTarget = null;
      return;
    }
    if (!document.hidden) updateSandbox(sandboxPollTarget);
  }, 1500);
}
async function taskRecords(host,task) {
  host.replaceChildren();
  try {
    const {operations}=await desktopRequest(`/console/trace/${task.id}`);
    if (!operations.length) element(host,'p','暂无关联执行记录。');
    for (const op of operations) {
      const status=({started:'开始',running:'进行中',completed:'完成',succeeded:'完成',failed:'失败',denied:'已拒绝',
        ready:'已就绪',sent:'完成',recorded:'已记录',cancelled:'已取消',blocked:'受阻',unknown:'结果未知',retrying:'重试中'})[op.status] || '已记录';
      const line=element(host,'div','','console-line');
      element(line,'span',`${traceLabel(op.kind)} · ${status}`);
      element(line,'small',shortTime(op.finished_at || op.created_at));
      if (op.error_category) element(host,'small',scheduleReasonText(op.error_category));
    }
  } catch { button(host,'暂时无法读取，重试',()=>taskRecords(host,task)); }
}
function taskControls(host,task,data,refresh) {
  host.replaceChildren();
  const labels={pause:'暂停',resume:'继续',cancel:'停止任务',retry:'重新执行',recover:'恢复任务',review:'待我处理',save:'重新保存产物'};
  for (const kind of data.actions || []) {
    if (!labels[kind]) continue;
    const control=button(host,labels[kind],async()=>{
      if (kind==='review') return show('待我处理');
      control.disabled=true;
      try {
        if (kind==='save') {
          if (!confirm('只重试本机文件保存，不重新运行任务或发送微信。继续吗？')) return;
          const result=await desktopRequest(`/console/save/${task.id}`,{});
          $('#notice').textContent=result.saved?'已重新保存。':'仍有文件未保存，请核对目录。';
          await refresh();
        } else await lifecycle(task,kind);
      } catch { $('#notice').textContent='结果待核对，请刷新任务。'; }
      finally { control.disabled=false; }
    },kind==='cancel'?'quiet-button':'secondary');
  }
}
function deliveryHistory(body,items) {
  if (!items?.length) return;
  const history=element(body,'details');
  element(history,'summary',`保存与发送记录（${items.length}）`);
  for (const row of items) {
    const channel=({local:'本机',wechat:'微信'})[row.channel] || '其他渠道';
    const labels=row.channel==='local' ? {sent:'已保存',failed:'保存失败',unknown:'保存结果未知',pending:'待保存',sending:'保存中'} : deliveryLabels;
    const state=({succeeded:'成功',completed:'完成',saved:'已保存',...labels})[row.status] || '待核对';
    element(history,'p',`${shortTime(row.finished_at || row.started_at)} · ${channel} · ${state}`);
  }
  if (items.some(item=>item.status==='unknown')) element(history,'small','请先核对接收端，不会自动重复发送。');
}
function renderWorkspaceEnvironment(parent) {
  const activeChat = area === 'proactive';
  parent.dataset.environmentArea = activeChat ? 'chat' : 'work';
  const session = activeChat ? (proactiveCurrent || current) : current;
  const sessionType = activeChat ? '主动聊天' : area === 'work' ? '工作 Session' : '总会话';
  const sessionLabel = session?.title || (activeChat ? '聊天 Session' : area === 'work' ? '工作 Session' : '主会话');
  const messageCount = Array.isArray(session?.messages) ? session.messages.length : 0;
  const updatedAt = session?.updated_at || session?.messages?.at?.(-1)?.created_at;
  const updatedLabel = updatedAt ? shortTime(updatedAt) : messageCount ? '最近更新' : '尚未开始';

  if(activeChat || !desktop){
  const sessionCard = element(parent, 'section', '', 'environment-card environment-session-card');
  const sessionHeading = element(sessionCard, 'div', '', 'environment-card-heading');
  element(sessionHeading, 'strong', '当前会话');
  element(sessionHeading, 'span', sessionType, 'environment-badge');
  button(sessionHeading, '查看详情', () => show('对话详情'), 'quiet-button session-detail-action');

  const identity = element(sessionCard, 'div', '', 'environment-session-identity');
  element(identity, 'strong', sessionLabel);
  element(identity, 'span', `${session?.historyHasMore ? '已加载 ' : ''}${messageCount} 条消息 · ${updatedLabel}`);

  const status = element(sessionCard, 'div', '', 'environment-session-status');
  const taskLabel = activeChat ? '上下文' : '任务状态';
  const taskValue = activeChat
    ? '工作内容已隔离'
    : navigationSummary.work_tasks?.running
      ? `${navigationSummary.work_tasks.running} 个运行中`
      : '暂无运行中的任务';
  element(status, 'span', taskLabel);
  element(status, 'strong', taskValue);
  if (activeChat) {
    const note = element(sessionCard, 'p', '仅保留主动聊天历史，不读取工作目录和工作任务。', 'environment-session-note');
    note.setAttribute('role', 'note');
    const companionFocus = element(parent, 'section', '', 'environment-card companion-focus-card');
    const focusHeading = element(companionFocus, 'div', '', 'environment-card-heading');
    element(focusHeading, 'strong', '聊天空间');
    element(focusHeading, 'span', '轻量 · 私密', 'environment-badge');
    element(companionFocus, 'p', '这里关注的是对话本身，而不是把它变成工作台。你可以随时聊天、放松或整理想法。');
    const focusGrid = element(companionFocus, 'div', '', 'companion-focus-grid');
    for (const [label, value] of [['工作任务', '不可见'], ['工作目录', '不可见'], ['通用偏好', '按共享范围使用']]) {
      const item = element(focusGrid, 'div', '', 'companion-focus-item');
      element(item, 'small', label); element(item, 'strong', value);
    }
    const privacy = element(parent, 'section', '', 'environment-card companion-privacy-card');
    element(privacy, 'strong', '当前边界');
    element(privacy, 'p', '主动聊天拥有独立上下文。工作任务、执行历史和文件不会进入这里；你仍可在总会话中继续工作。');
    return;
  }

  }
  const documentSplit = element(parent, 'section', '', 'environment-document-split');
  const directoryPane = element(documentSplit, 'section', '', 'environment-pane');
  const directoryHeading = element(directoryPane, 'div', '', 'file-pane-heading');
  let toggleRootDirectory = () => {};
  const directoryToggle = button(directoryHeading, '▸', () => toggleRootDirectory(), 'file-tree-root-toggle');
  directoryToggle.setAttribute('aria-label', '展开工作目录');
  directoryToggle.title = '展开工作目录';
  const directoryTitle = element(directoryHeading, 'strong', '工作目录', 'file-pane-title');
  const directoryTools = element(directoryHeading, 'div', '', 'file-pane-tools');
  const selectedParent = () => tree.dataset.selectedKind === 'directory'
    ? (tree.dataset.selected || '') : (tree.dataset.selectedParent || '');
  const refreshWorkspace = () => {
    workspaceContractState = null;
    workspaceCache.pendingTrees.clear();
    show('工作环境', false);
  };
  const performWorkspaceAction = async (payload, successMessage) => {
    try {
      const result = await workspaceAction(payload);
      $('#notice').textContent = successMessage || '已完成。';
      refreshWorkspace();
      return result;
    } catch (error) {
      $('#notice').textContent = error.message || '操作失败，请重试。';
      throw error;
    }
  };
  const workspaceIconButton = (parent, icon, label, action) => {
    const node = button(parent, '', action, `icon-button workspace-action workspace-action-${icon}`);
    node.setAttribute('aria-label', label);
    node.title = label;
    const paths = {
      file: '<path d=\"M5.5 2.75h6l3 3v11.5h-9z\"/><path d=\"M11.5 2.75v3h3\"/><path d=\"M8 11.25h4\"/><path d=\"M10 9.25v4\"/>',
      folder: '<path d=\"M2.75 5.75h5l1.5 1.75h8v8.75h-14.5z\"/><path d=\"M9.5 12v4\"/><path d=\"M7.5 14h4\"/>',
      search: '<circle cx=\"8.25\" cy=\"8.25\" r=\"4.75\"/><path d=\"m11.75 11.75 4 4\"/>',
      refresh: '<path d=\"M16.5 8a6.25 6.25 0 0 0-10.9-3.1L4 6.5\"/><path d=\"M4 3.25v3.25h3.25\"/><path d=\"M3.5 10a6.25 6.25 0 0 0 10.9 3.1L16 11.5\"/><path d=\"M16 14.75V11.5h-3.25\"/>'
    };
    node.innerHTML = `<svg viewBox=\"0 0 20 20\" aria-hidden=\"true\" focusable=\"false\">${paths[icon]}</svg>`;
    return node;
  };
  workspaceIconButton(directoryTools, 'file', '创建文件', async () => {
    const name = window.prompt('新建文件名称（可带后缀，例如 a.md、a.txt、a.pdf）');
    if (name?.trim()) await performWorkspaceAction({action:'create-file', path:selectedParent(), name:name.trim()}, '文件已创建。');
  });
  workspaceIconButton(directoryTools, 'folder', '创建文件夹', async () => {
    const name = window.prompt('新建文件夹名称');
    if (name?.trim()) await performWorkspaceAction({action:'create-folder', path:selectedParent(), name:name.trim()}, '文件夹已创建。');
  });
  workspaceIconButton(directoryTools, 'search', '搜索工作目录', () => {
    directorySearch.classList.toggle('is-visible');
    if (directorySearch.classList.contains('is-visible')) directorySearch.focus();
  });
  workspaceIconButton(directoryTools, 'refresh', '刷新工作目录', refreshWorkspace);
  const directorySearch = element(directoryPane, 'input', '', 'file-tree-search');
  directorySearch.type = 'search';
  directorySearch.placeholder = '搜索文件和文件夹';
  directorySearch.setAttribute('aria-label', '搜索工作目录');
  const tree = element(directoryPane, 'div', '', 'file-tree');
  const scheduleSection=desktop?null:element(directoryPane,'section','','schedule-artifacts-section');
  if(scheduleSection) {
    const scheduleHeading = element(scheduleSection, 'div', '', 'file-pane-heading schedule-artifacts-heading');
    element(scheduleHeading, 'strong', '定时任务产物', 'file-pane-title');
    const scheduleRefresh = button(scheduleHeading, '↻', () => loadScheduleArtifacts(scheduleSection, openPreview), 'icon-button workspace-action schedule-artifacts-refresh');
    scheduleRefresh.setAttribute('aria-label', '刷新定时任务产物');
    scheduleRefresh.title = '刷新定时任务产物';
  }
  const documentResizer = element(documentSplit, 'div', '', 'inner-pane-resizer');
  documentResizer.setAttribute('role', 'separator');
  documentResizer.setAttribute('aria-orientation', 'vertical');
  documentResizer.setAttribute('aria-label', '调整工作目录和文档预览宽度');
  documentResizer.tabIndex = 0;
  const previewPane = element(documentSplit, 'section', '', 'environment-pane');
  // The tabs are the preview area's primary navigation; keep the pane free of
  // a second title so the document starts immediately below the divider.
  const previewTabs = element(previewPane, 'div', '', 'file-preview-tabs');
  previewTabs.setAttribute('role', 'tablist');
  previewTabs.setAttribute('aria-label', '已打开的文件');
  const previewHost = element(previewPane, 'div', '', 'file-preview-host');
  const files=current.files??={tabs:new Map(),active:''};
  tree.saved=files.tree;
  const previewTabsState=files.tabs;
  let activePreviewPath=files.active;

  const mountPreview = path => {
    files.active=path;
    const current = previewTabsState.get(path);
    previewHost.replaceChildren();
    if (!current) {
      element(previewHost, 'p', '选择文件以预览', 'environment-empty');
      return;
    }
    previewHost.append(current.view);
    if (!current.records && !current.view.unsaved) {
      previewWorkspaceFile(path, current.name, current.view).then(() => {
        if (current.view.parentNode === previewHost) current.view.scrollTop = current.scrollTop || 0;
      });
    } else current.view.scrollTop = current.scrollTop || 0;
  };
  const renderPreviewTabs = () => {
    previewTabs.replaceChildren();
    for (const [path, tab] of previewTabsState) {
      const item = element(previewTabs, 'div', '', `file-preview-tab${path === activePreviewPath ? ' active' : ''}`);
      const select = button(item, tab.name, () => {
        if (activePreviewPath && activePreviewPath !== path) {
          const previous = previewTabsState.get(activePreviewPath);
          if (previous) previous.scrollTop = previous.view.scrollTop;
        }
        activePreviewPath = path;
        renderPreviewTabs();
        mountPreview(path);
      }, 'file-preview-tab-select');
      select.setAttribute('role', 'tab');
      select.setAttribute('aria-selected', String(path === activePreviewPath));
      select.title = tab.name;
      const close = button(item, '×', event => {
        event.stopPropagation();
        const paths = [...previewTabsState.keys()];
        const index = paths.indexOf(path);
        const closed = previewTabsState.get(path);
        if (closed.view.unsaved) {
          $('#notice').textContent = '文件尚未保存，请保存后再关闭。';
          return;
        }
        closed.view.readController?.abort();
        if (closed?.view?.dataset.previewObjectUrl) {
          URL.revokeObjectURL(closed.view.dataset.previewObjectUrl);
          delete closed.view.dataset.previewObjectUrl;
        }
        previewTabsState.delete(path);
        if (activePreviewPath === path) {
          activePreviewPath = paths[index + 1] || paths[index - 1] || '';
          mountPreview(activePreviewPath);
        }
        renderPreviewTabs();
      }, 'file-preview-tab-close');
      close.setAttribute('aria-label', `关闭 ${tab.name}`);
      close.title = `关闭 ${tab.name}`;
    }
  };
  const refreshMemories = async () => {
    try {
      const groups = await tree.reloadMemories();
      for (const tab of previewTabsState.values()) {
        if (!tab.records) continue;
        tab.records = groups.find(group => group.path === tab.path)?.records || [];
        renderMemoryTab(tab, refreshMemories);
      }
    } catch {
      for (const tab of previewTabsState.values()) {
        if (!tab.records) continue;
        tab.view.replaceChildren();
        stateCard(tab.view, '记忆已更新，暂时无法刷新', '', '重试', refreshMemories, 'error');
      }
    }
  };
  const openPreview = (path, name, item) => {
    const key = String(path || name || '');
    if (!key) return;
    if (activePreviewPath && activePreviewPath !== key) {
      const previous = previewTabsState.get(activePreviewPath);
      if (previous) previous.scrollTop = previous.view.scrollTop;
    }
    let tab = previewTabsState.get(key);
    if (!tab) {
      tab = {path:key, name:name || key.split(/[\\/]/).pop() || key, view:document.createElement('div'), scrollTop:0};
      tab.view.className = 'file-preview file-preview-tab-view';
      previewTabsState.set(key, tab);
      if (item?.kind === 'memory') {
        tab.records = item.records;
        renderMemoryTab(tab, refreshMemories);
      }
    }
    activePreviewPath = key;
    renderPreviewTabs();
    mountPreview(key);
  };
  parent.openDocument = openPreview;
  parent.saveView=()=>{
    const tab=previewTabsState.get(activePreviewPath);
    if(tab)tab.scrollTop=tab.view.scrollTop;
    files.tree={selected:tree.dataset.selected,expanded:tree.dataset.expanded,query:directorySearch.value,scroll:tree.scrollTop};
    parent.saveView=null;parent.openDocument=null;
  };
  renderPreviewTabs();mountPreview(activePreviewPath);
  bindResizer(documentResizer, 'documents');
  if (live) loadEnvironmentData(tree, previewHost, directorySearch, directoryToggle, directoryTitle, action => { toggleRootDirectory = action; }, openPreview, scheduleSection);
  else {
    directoryTitle.textContent = '工作目录';
    tree.replaceChildren();
  }
}
function environmentRelativePath(value, directory) {
  let path = String(value || '').replaceAll('\\', '/').replace(/^\.\//, '').replace(/^\/+/, '');
  const root = String(directory || '').replaceAll('\\', '/').replace(/^\/+|\/+$/g, '');
  if (root && (path === root || path.startsWith(`${root}/`))) path = path.slice(root.length).replace(/^\/+/, '');
  return path || String(value || '').split(/[\\/]/).pop() || '';
}
function environmentType(item) {
  if (item.kind === 'directory') return '文件夹';
  const name = String(item.name || item.path || '');
  const suffix = name.includes('.') ? name.slice(name.lastIndexOf('.') + 1).toUpperCase() : '文件';
  return suffix.length > 8 ? '文件' : suffix;
}
function environmentStatus(item) {
  if (item?.status) return String(item.status);
  if (item?.authorized === false || item?.allowed === false) return '未授权';
  if (item?.loaded === true) return '已加载';
  return item?.kind === 'directory' ? '已授权' : '只读';
}
function environmentEntryMeta(node) {
  if (node.kind === 'memory') return `${node.item.records.length} 条`;
  if (node.kind === 'directory') return `文件夹 · ${environmentStatus(node.item)}`;
  const item = node.item || node;
  return `${environmentType(item)} · ${environmentStatus(item)}`;
}
function environmentTreeModel(items, rules, directory) {
  const root = {name: String(directory || '当前工作目录').split(/[\\/]/).pop(), path:'', kind:'directory', rawPath:directory, children:new Map(), item:null, loaded:false};
  appendEnvironmentItems(root, items, directory);
  if (rules?.present) appendEnvironmentItems(root, [{name:'AGENTS.md', path:'AGENTS.md', kind:'file', loaded:rules.loaded === true, status:rules.loaded ? '已加载' : '规则文件'}], directory);
  return root;
}
function appendEnvironmentItems(root, items, directory) {
  const add = item => {
    const rawPath = item.path || item.name;
    const relative = environmentRelativePath(rawPath, directory);
    if (!relative) return;
    const parts = relative.split('/').filter(Boolean);
    let parent = root;
    parts.forEach((part, index) => {
      const path = parent.path ? `${parent.path}/${part}` : part;
      let node = parent.children.get(part);
      if (!node) {
        node = {name:part, path, kind:index === parts.length - 1 ? (item.kind || 'file') : 'directory', rawPath:index === parts.length - 1 ? rawPath : path, children:new Map(), item:null, loaded:false};
        parent.children.set(part, node);
      }
      if (index === parts.length - 1) {
        node.kind = item.kind || node.kind;
        node.rawPath = rawPath;
        node.item = item;
        node.name = item.name || part;
        if (node.kind === 'file') node.loaded = true;
      }
      parent = node;
    });
  };
  for (const item of Array.isArray(items) ? items : []) add(item);
}
function renderEnvironmentTree(tree, root, preview, directorySearch, loadDirectory, rootExpanded, openPreview) {
  const query = String(tree.dataset.query || '').trim();
  const expanded = new Set(JSON.parse(tree.dataset.expanded || '[]'));

  const hasVisible = node => {
    if (!query) return true;
    if (node.name.toLocaleLowerCase().includes(query) || node.path.toLocaleLowerCase().includes(query)) return true;
    return [...node.children.values()].some(hasVisible);
  };
  const sortNodes = node => !node.path || node.path === 'knowledge' ? node.children.values() : [...node.children.values()].sort((a, b) => {
    if (a.kind !== b.kind) return a.kind === 'directory' ? -1 : 1;
    return a.name.localeCompare(b.name, 'zh-CN', {numeric:true, sensitivity:'base'});
  });
  const persistExpanded = () => { tree.dataset.expanded = JSON.stringify([...expanded]); };
  const draw = (parent, node, depth) => {
    for (const child of sortNodes(node)) {
      if (!hasVisible(child)) continue;
      const isDirectory = child.kind === 'directory';
      const row = button(parent, '', async () => {
        tree.dataset.selected = child.path;
        tree.dataset.selectedKind = child.kind;
        for (const control of tree.parentElement.querySelectorAll('.workspace-action-file, .workspace-action-folder')) {
          control.disabled = child.path.split('/')[0] === 'knowledge';
        }
        tree.dataset.selectedParent = isDirectory ? child.path : child.path.split('/').slice(0, -1).join('/');
        if (isDirectory) {
          if (!child.loaded && !child.loading) {
            child.loading = true;
            drawTree();
            try {
              await loadDirectory(child);
              child.loadError = false;
              child.loaded = true;
              expanded.add(child.path);
            } catch {
              child.loadError = true;
            } finally {
              child.loading = false;
              persistExpanded();
              drawTree();
            }
          } else if (expanded.has(child.path)) expanded.delete(child.path);
          else expanded.add(child.path);
          persistExpanded();
          drawTree();
        } else {
          tree.dataset.selected = child.path;
          drawTree();
          (openPreview || ((filePath, fileName) => previewWorkspaceFile(filePath, fileName, preview)))(child.rawPath, child.name, child.item);
        }
      }, `file-tree-entry${tree.dataset.selected === child.path ? ' selected' : ''}`);
      row.style.paddingInlineStart = `${8 + depth * 14}px`;
      row.setAttribute('aria-label', `${child.name}，${environmentEntryMeta(child)}`);
      if (isDirectory) row.setAttribute('aria-expanded', String(expanded.has(child.path)));
      element(row, 'span', isDirectory ? (child.loading ? '…' : (expanded.has(child.path) ? '▾' : '▸')) : '', 'file-tree-caret');
      if (child.kind !== 'memory') element(row, 'span', '', `file-tree-kind ${isDirectory ? 'folder' : 'file'}`);
      element(row, 'span', child.name, 'file-tree-name');
      row.title = `${child.name} · ${environmentEntryMeta(child)}`;
      if (child.loading || child.loadError || child.kind === 'memory') {
        element(row, 'span', child.loading ? '读取中' : child.loadError ? '读取失败' : environmentEntryMeta(child), 'file-status');
      }
      if (isDirectory && (expanded.has(child.path) || query)) draw(parent, child, depth + 1);
    }
  };
  const drawTree = () => { tree.replaceChildren(); if (rootExpanded()) draw(tree, root, 0); };
  drawTree();
}

async function workspaceContract() {
  if (workspaceContractState) return workspaceContractState;
  const response = await fetch('/workspace-contract', {headers:{'X-Preview':key}, cache:'no-store'});
  let data = {};
  try { data = await response.json(); } catch {}
  if (!response.ok || data.contract !== 'workspace.v1') {
    throw Error(data.error?.message || '工作区协议不可用。');
  }
  workspaceContractState = data;
  return data;
}

async function workspaceTree(path='') {
  const normalized = String(path || '').replaceAll('\\', '/').replace(/^\/+|\/+$/g, '');
  if (workspaceCache.pendingTrees.has(normalized)) return workspaceCache.pendingTrees.get(normalized);
  const request = (async () => {
    let lastError;
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const response = await fetch(`/workspace-tree?path=${encodeURIComponent(normalized)}`, {headers:{'X-Preview':key}, cache:'no-store'});
        if (!response.ok) throw Error(`工作目录读取失败（${response.status}）`);
        const data = await response.json();
        return data;
      } catch (error) {
        lastError = error;
        if (attempt === 0) await new Promise(resolve => setTimeout(resolve, 120));
      }
    }
    throw lastError || Error('工作目录读取失败');
  })().finally(() => {if(workspaceCache.pendingTrees.get(normalized)===request)workspaceCache.pendingTrees.delete(normalized);});
  workspaceCache.pendingTrees.set(normalized, request);
  return request;
}

async function workspaceFile(path, signal) {
  const response = await fetch(`/workspace-file?path=${encodeURIComponent(path)}`, {
    headers:{'X-Preview':key}, cache:'no-store', signal
  });
  if (!response.ok) throw Error();
  return response.json();
}
async function workspaceAction(payload) {
  const response = await fetch('/workspace-action', {
    method:'POST',
    headers:{'X-Preview':key, 'Origin':location.origin, 'Content-Type':'application/json'},
    body:JSON.stringify(payload)
  });
  let data = {};
  try { data = await response.json(); } catch {}
  if (!response.ok || data.ok === false) {
    const error = Error(data.error || '工作区操作失败。');
    error.code = data.error_code || data.code || (response.status === 409 ? 'revision_conflict' : 'workspace_action_failed');
    throw error;
  }
  return data;
}
async function loadEnvironmentData(tree, preview, directorySearch, directoryToggle, directoryTitle, setRootToggle, openPreview, scheduleSection) {
  let contract = null;
  try { contract = await workspaceContract(); } catch (error) {
    tree.dataset.workspaceError = error.message || '工作区协议不可用。';
  }
  const model = environmentTreeModel(contract?.roots || [], {}, contract?.display_name || '当前工作目录');
  model.loaded = Boolean(contract);
  tree.replaceChildren();
  tree.dataset.selected = tree.saved?.selected||'';
  // 工作目录默认展开；首次进入工作台就读取根目录，避免用户先点击再等待。
  let rootExpanded = true;
  let rootLoading = false;
  const render = () => renderEnvironmentTree(tree, model, preview, directorySearch, fetchDirectory, () => rootExpanded, openPreview);
  const fetchDirectory = async node => {
    const data = await workspaceTree(node.path);
    const directory = data.directory || model.rawPath || '当前工作目录';
    model.rawPath = directory;
    directoryTitle.title = '工作目录';
    node.children.clear();
    appendEnvironmentItems(model, data.items || [], directory);
    node.loaded = true;
    return data.items;
  };
  tree.reloadMemories = async () => {
    const groups = await fetchDirectory(model.children.get('knowledge'));
    render();
    return groups;
  };
  const toggleRoot = async () => {
    if (rootExpanded) {
      rootExpanded = false;
      directoryToggle.textContent = '▸';
      directoryToggle.setAttribute('aria-label', '展开工作目录');
      directoryToggle.title = '展开工作目录';
      render();
      return;
    }
    rootExpanded = true;
    directoryToggle.textContent = '▾';
    directoryToggle.setAttribute('aria-label', '收起工作目录');
    directoryToggle.title = '收起工作目录';
    render();
    if (!model.loaded && !rootLoading) {
      rootLoading = true;
      directoryToggle.textContent = '…';
      directoryToggle.title = '正在读取工作目录';
      render();
      try { await fetchDirectory(model); } catch { /* 保持入口可见，下一次展开时重试 */ }
      rootLoading = false;
      directoryToggle.textContent = rootExpanded ? '▾' : '▸';
      directoryToggle.setAttribute('aria-label', rootExpanded ? '收起工作目录' : '展开工作目录');
      directoryToggle.title = rootExpanded ? '收起工作目录' : '展开工作目录';
      render();
    }
  };
  setRootToggle(toggleRoot);
  directorySearch.addEventListener('input', () => {
    tree.dataset.query = directorySearch.value.trim().toLocaleLowerCase();
    render();
  });
  render();
  if(tree.saved?.expanded) {
    const expanded=[];
    for(const path of JSON.parse(tree.saved.expanded).sort((a,b)=>a.length-b.length)) {
      if(!tree.isConnected)return;
      const node=path.split('/').reduce((n,part)=>n?.children.get(part),model);
      if(!node||node.kind!=='directory')continue;
      try {await fetchDirectory(node);expanded.push(path);} catch {node.loadError=true;}
    }
    tree.dataset.expanded=JSON.stringify(expanded);
    if(tree.saved.query){directorySearch.value=tree.saved.query;directorySearch.classList.add('is-visible');tree.dataset.query=tree.saved.query.trim().toLocaleLowerCase();}
    render();tree.scrollTop=tree.saved.scroll;
  }
  loadScheduleArtifacts(scheduleSection, openPreview);
  // 根节点默认展开，并在工作台初始化时预取真实内容。
  if (!model.loaded && !rootLoading) {
    rootLoading = true;
    directoryToggle.textContent = '…';
    directoryToggle.setAttribute('aria-label', '正在读取工作目录');
    directoryToggle.title = '正在读取工作目录';
    render();
    fetchDirectory(model).catch(() => {
      // 保留展开状态，用户可以通过刷新重试；不显示演示数据。
    }).finally(() => {
      rootLoading = false;
      directoryToggle.textContent = rootExpanded ? '▾' : '▸';
      directoryToggle.setAttribute('aria-label', rootExpanded ? '收起工作目录' : '展开工作目录');
      directoryToggle.title = rootExpanded ? '收起工作目录' : '展开工作目录';
      render();
    });
  }
}

function scheduleArtifactTime(value) {
  if (value == null || value === '') return '未知时间';
  const date = new Date(Number(value) * 1000);
  if (Number.isNaN(date.getTime())) return '未知时间';
  const now = new Date();
  const sameDay = date.toDateString() === now.toDateString();
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  const hhmm = date.toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', hour12:false});
  if (sameDay) return `今天 ${hhmm}`;
  if (date.toDateString() === yesterday.toDateString()) return `昨天 ${hhmm}`;
  return `${date.toLocaleDateString([], {month:'numeric', day:'numeric'})} ${hhmm}`;
}

function renderScheduleArtifactTree(section, groups, openPreview) {
  section.querySelector('.schedule-artifacts-tree')?.remove();
  const tree = element(section, 'div', '', 'file-tree schedule-artifacts-tree');
  if (!groups.length) {
    element(tree, 'p', '暂无已生成的定时任务产物', 'schedule-artifacts-empty');
    return;
  }
  const addDocument = (parent, document) => {
    const row = button(parent, '', () => {
      // Runtime returns paths relative to the configured output root. The
      // workspace bridge exposes that root as the virtual `artifacts/` node.
      openPreview(`artifacts/${document.path}`, document.name);
    }, 'file-tree-entry schedule-artifact-file');
    row.setAttribute('aria-label', `${document.name}，定时任务产物`);
    element(row, 'span', '', 'file-tree-caret');
    element(row, 'span', '', 'file-tree-kind file');
    element(row, 'span', document.name, 'file-tree-name');
    row.title = document.name;
  };
  for (const group of groups) {
    const groupDetails = element(tree, 'details', '', 'schedule-artifact-group');
    groupDetails.open = false;
    const summary = element(groupDetails, 'summary', '', 'schedule-artifact-summary');
    element(summary, 'span', '', 'file-tree-kind folder');
    element(summary, 'strong', group.title, 'file-tree-name');
    for (const run of group.runs || []) {
      const runDetails = element(groupDetails, 'details', '', 'schedule-artifact-run');
      runDetails.open = false;
      const runSummary = element(runDetails, 'summary', '', 'schedule-artifact-summary');
      element(runSummary, 'span', '', 'file-tree-kind folder');
      element(runSummary, 'span', scheduleArtifactTime(run.due), 'file-tree-name');
      for (const document of run.documents || []) addDocument(runDetails, document);
    }
  }
}

async function loadScheduleArtifacts(section, openPreview, renderResults=renderScheduleArtifactTree) {
  if (!section||section.loading) return;
  section.loading=true;
  section.querySelector('[data-error=\"true\"]')?.remove();
  const current = section.querySelector('.schedule-artifacts-tree');
  if (!current) element(section, 'p', '正在读取…', 'schedule-artifacts-loading');
  try {
    const response = await fetch('/schedule-artifacts', {headers:{'X-Preview':key},cache:'no-store',signal:AbortSignal.timeout(15000)});
    if (!response.ok) throw Error('定时任务产物暂时无法读取');
    const data = await response.json();
    section.querySelector('.schedule-artifacts-loading')?.remove();
    if(!Array.isArray(data.groups))throw Error('定时成果格式异常');
    if(section.isConnected)renderResults(section,data.groups,openPreview);
  } catch (error) {
    section.querySelector('.schedule-artifacts-loading')?.remove();
    section.querySelector('.schedule-artifacts-tree')?.remove();
    const empty = element(section, 'p', error.message || '定时任务产物暂时无法读取', 'schedule-artifacts-empty');
    empty.dataset.error = 'true';
  } finally {section.loading=false;}
}

function appendMarkdownInline(parent, value) {
  const pattern = /(!?\[[^\]]+\]\([^\)]+\)|\*\*[^*]+\*\*|__[^_]+__|~~[^~]+~~|`[^`]+`|\*[^*]+\*|_[^_]+_)/g;
  let cursor = 0;
  for (const match of String(value || '').matchAll(pattern)) {
    if (match.index > cursor) parent.append(document.createTextNode(value.slice(cursor, match.index)));
    const token = match[0];
    const link = token.match(/^(!?)\[([^\]]+)\]\((\S+?)(?:\s+["']([^"']*)["'])?\)$/);
    if (link) {
      const href = safeMarkdownHref(link[3]);
      if(!href||link[1]){parent.append(document.createTextNode(token));cursor=match.index+token.length;continue;}
      {
        const anchor = element(parent, 'a', link[2], 'markdown-link');
        anchor.href = href || '#'; anchor.dataset.markdownHref = href;
        anchor.target = '_blank'; anchor.rel = 'noopener noreferrer';
        if (link[4]) anchor.title = link[4];
        anchor.addEventListener('click', event => {
          if (!event.metaKey && !event.ctrlKey) event.preventDefault();
        });
      }
    } else if (token.startsWith('**') || token.startsWith('__')) {
      element(parent, 'strong', token.slice(2, -2));
    } else if (token.startsWith('~~')) {
      element(parent, 'del', token.slice(2, -2));
    } else if (token.startsWith('`')) {
      element(parent, 'code', token.slice(1, -1), 'markdown-inline-code');
    } else {
      element(parent, 'em', token.slice(1, -1));
    }
    cursor = match.index + token.length;
  }
  if (cursor < String(value || '').length) parent.append(document.createTextNode(String(value || '').slice(cursor)));
}
function appendMarkdownInlineLines(parent, lines) {
  lines.forEach((line, index) => {
    if (index) parent.append(document.createElement('br'));
    appendMarkdownInline(parent, line);
  });
}
function parseMarkdownBlocks(source) {
  const lines = String(source || '').replaceAll('\r', '').split('\n');
  const blocks = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) { index++; continue; }
    const fence = line.match(/^\s*```\s*([^`]*)$/);
    if (fence) {
      const code = []; index++;
      while (index < lines.length && !/^\s*```/.test(lines[index])) code.push(lines[index++]);
      if (index < lines.length) index++;
      blocks.push({type:'code', language:fence[1].trim(), value:code.join('\n')});
      continue;
    }
    const heading = line.match(/^\s*(#{1,6})\s+(.+?)\s*#*\s*$/);
    if (heading) { blocks.push({type:'heading', level:heading[1].length, lines:[heading[2]]}); index++; continue; }
    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) { blocks.push({type:'hr'}); index++; continue; }
    if (/^\s*>\s?/.test(line)) {
      const quote = [];
      while (index < lines.length && /^\s*>\s?/.test(lines[index])) quote.push(lines[index++].replace(/^\s*>\s?/, ''));
      blocks.push({type:'quote', lines:quote}); continue;
    }
    const unordered = line.match(/^\s*[-*+]\s+(.*)$/);
    const ordered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (unordered || ordered) {
      const orderedList = Boolean(ordered); const items = [];
      while (index < lines.length) {
        const match = lines[index].match(orderedList ? /^\s*\d+[.)]\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/);
        if (!match) break; items.push(match[1]); index++;
      }
      blocks.push({type:orderedList ? 'ol' : 'ul', items}); continue;
    }
    const table=markdownTableAt(lines,index);
    if(table) {
      const start=index;index+=2;
      while(index<lines.length&&markdownCells(lines[index]).length===table.headers.length)index++;
      blocks.push({type:'table',value:lines.slice(start,index).join('\n')});continue;
    }
    const paragraph = [line]; index++;
    while (index < lines.length && lines[index].trim() && !markdownTableAt(lines,index)
      && !/^\s*(?:```|#{1,6}\s|>|[-*+]\s+|\d+[.)]\s+|(?:-{3,}|\*{3,}|_{3,})\s*$)/.test(lines[index])) paragraph.push(lines[index++]);
    blocks.push({type:'paragraph', lines:paragraph});
  }
  return blocks;
}
function renderMarkdownEditable(parent, source) {
  const blocks = parseMarkdownBlocks(source);
  blocks.forEach(block => {
    if(block.type==='table') {
      const wrap=element(parent,'section','','markdown-editable-block');wrap.dataset.mdType='table';
      const view=element(wrap,'div','','message-text');readReply(view,block.value);
      const edit=element(wrap,'details');element(edit,'summary','编辑表格');
      const raw=element(edit,'textarea','','table-editor');raw.value=block.value;raw.rows=5;raw.setAttribute('aria-label','Markdown 表格');
      raw.oninput=()=>{view.replaceChildren();readReply(view,raw.value);};
      view.oninput=e=>e.stopPropagation();
      return;
    }
    if (block.type === 'code') {
      const pre = element(parent, 'pre', '', 'markdown-code markdown-editable-block');
      pre.dataset.mdType = 'code'; pre.dataset.language = block.language;
      const code = element(pre, 'code', block.value); code.contentEditable = 'true'; code.spellcheck = false;
      return;
    }
    if (block.type === 'hr') {
      const rule = element(parent, 'hr', '', 'markdown-editable-block'); rule.dataset.mdType = 'hr'; return;
    }
    if (block.type === 'ul' || block.type === 'ol') {
      const list = element(parent, block.type, '', 'markdown-list markdown-editable-block'); list.dataset.mdType = block.type;
      block.items.forEach(value => { const item = element(list, 'li', '', 'markdown-list-item'); item.contentEditable = 'true'; item.spellcheck = true; appendMarkdownInline(item, value); });
      return;
    }
    const tag = block.type === 'heading' ? `h${block.level}` : block.type === 'quote' ? 'blockquote' : 'p';
    const node = element(parent, tag, '', `markdown-${block.type} markdown-editable-block`);
    node.dataset.mdType = block.type; if (block.level) node.dataset.level = String(block.level);
    node.contentEditable = 'true'; node.spellcheck = true; appendMarkdownInlineLines(node, block.lines);
  });
  if (!blocks.length) {
    const empty = element(parent, 'p', '', 'markdown-empty markdown-editable-block');
    empty.dataset.mdType = 'paragraph'; empty.contentEditable = 'true'; empty.spellcheck = true;
  }
}
function serializeInline(node) {
  if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
  if (node.nodeType !== Node.ELEMENT_NODE) return '';
  const children = [...node.childNodes].map(serializeInline).join('');
  const tag = node.tagName.toLowerCase();
  if (tag === 'br') return '\n';
  if (tag === 'strong' || tag === 'b') return `**${children}**`;
  if (tag === 'em' || tag === 'i') return `*${children}*`;
  if (tag === 'del' || tag === 's') return `~~${children}~~`;
  if (tag === 'code') return `\`${children.replaceAll('`', '\\`')}\``;
  if (tag === 'a') return `[${children}](${safeMarkdownHref(node.dataset.markdownHref || node.getAttribute('href') || '')})`;
  if (tag === 'img') return `![${node.dataset.markdownAlt || node.alt || ''}](${safeMarkdownHref(node.dataset.markdownSrc || node.getAttribute('src') || '')})`;
  if (tag === 'div' || tag === 'p') return children;
  return children;
}
function serializeMarkdownDocument(editor) {
  const lines = [];
  for (const node of [...editor.children]) {
    const type = node.dataset.mdType;
    if(type==='table'){lines.push(node.querySelector('.table-editor').value);continue;}
    if (type === 'code') { lines.push(`\`\`\`${node.dataset.language || ''}`.trimEnd(), node.textContent || '', '\`\`\`'); continue; }
    if (type === 'hr') { lines.push('---'); continue; }
    if (type === 'ul' || type === 'ol') {
      [...node.children].forEach((item, index) => {
        const value = serializeInline(item).replace(/\n+/g, ' ').trimEnd();
        lines.push(type === 'ol' ? `${index + 1}. ${value}` : `- ${value}`);
      });
      continue;
    }
    const value = serializeInline(node).replace(/\n/g, '\n').trimEnd();
    if (type === 'heading') lines.push(`${'#'.repeat(Number(node.dataset.level) || 1)} ${value}`);
    else if (type === 'quote') lines.push(...value.split('\n').map(line => `> ${line}`));
    else lines.push(value);
  }
  const result = lines.join('\n\n');
  return editor.dataset.trailingNewline === 'true' && result ? `${result}\n` : result;
}
function placeCaretAtStart(node) {
  const selection = window.getSelection();
  const range = document.createRange();
  range.selectNodeContents(node); range.collapse(true);
  selection.removeAllRanges(); selection.addRange(range);
}
function splitMarkdownBlock(event, editor) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
  const block = event.target.closest?.('[contenteditable="true"]');
  if (!block || block.closest('pre')) return;
  const selection = window.getSelection();
  if (!selection?.rangeCount || !block.contains(selection.anchorNode)) return;
  event.preventDefault();
  const range = selection.getRangeAt(0);
  const beforeRange = range.cloneRange();
  beforeRange.selectNodeContents(block); beforeRange.setEnd(range.startContainer, range.startOffset);
  const afterRange = range.cloneRange();
  afterRange.selectNodeContents(block); afterRange.setStart(range.endContainer, range.endOffset);
  const before = beforeRange.cloneContents();
  const after = afterRange.cloneContents();
  block.replaceChildren(before);
  const next = block.cloneNode(false);
  next.removeAttribute('id'); next.replaceChildren(after); next.contentEditable = 'true'; next.spellcheck = block.spellcheck;
  block.parentNode.insertBefore(next, block.nextSibling);
  placeCaretAtStart(next);
  editor.dispatchEvent(new Event('input', {bubbles:true}));
}
function bindMarkdownEditing(editor) {
  editor.addEventListener('keydown', event => splitMarkdownBlock(event, editor));
  editor.addEventListener('dblclick', event => {
    const link = event.target.closest?.('a.markdown-link');
    if (!link) return;
    const next = window.prompt('修改链接地址', link.dataset.markdownHref || link.getAttribute('href') || '');
    if (next === null) return;
    const href = safeMarkdownHref(next);
    link.dataset.markdownHref = href; link.href = href || '#';
    editor.dispatchEvent(new Event('input', {bubbles:true}));
  });
}
function createDocumentSaveController(preview, data, path, name, editor, initialContent, status) {
  let content = initialContent;
  let timer = null;
  let saving = false;
  let editVersion = 0;
  const setStatus = (text, state='') => { status.textContent = text; status.dataset.state = state; };
  const saveNow = async () => {
    if (saving || !preview.unsaved) return;
    const version = editVersion;
    saving = true; setStatus('正在保存…', 'saving');
    try {
      const next = editor.classList.contains('markdown-document') ? serializeMarkdownDocument(editor) : editor.value;
      const result = await workspaceAction({action:'save', path:data.path || path, content:next, revision:data.revision});
      content = next; data.content = next; data.revision = result.revision || data.revision;
      if (version !== editVersion) {
        clearTimeout(timer);
        timer = setTimeout(saveNow, 0);
        return;
      }
      preview.unsaved = false;
      setStatus('已保存', 'saved'); $('#notice').textContent = '文件已保存。';
    } catch (error) {
      setStatus(error.code === 'revision_conflict' ? '文件已被其他窗口修改' : '保存失败', 'error');
      $('#notice').textContent = error.message || '文件保存失败。';
    } finally { saving = false; }
  };
  const markDirty = () => {
    editVersion++; preview.unsaved = true; setStatus('有未保存修改', 'dirty');
    clearTimeout(timer); timer = setTimeout(saveNow, 850);
  };
  editor.addEventListener('input', markDirty);
  editor.addEventListener('keydown', event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); saveNow(); }
  });
  return {saveNow, markDirty, get content() { return content; }};
}
function renderTextDocument(preview, data, name, path) {
  const content = data.content || '';
  const markdown = data.preview_type === 'text' && /\.(?:md|markdown)$/i.test(data.name || name);
  const statusBar = element(preview, 'div', '', 'document-status-bar');
  const status = element(statusBar, 'span', '编辑原件 · 自动保存', 'file-editor-status');
  statusBar.setAttribute('aria-live', 'polite');
  let editor;
  if (markdown) {
    editor = element(preview, 'div', '', 'file-rendered-document markdown-document document-editor');
    editor.setAttribute('role', 'textbox'); editor.setAttribute('aria-multiline', 'true');
    editor.setAttribute('aria-label', `编辑 ${data.name || name}`);
    editor.dataset.trailingNewline = content.endsWith('\n') ? 'true' : 'false';
    renderMarkdownEditable(editor, content);
    bindMarkdownEditing(editor);
  } else {
    editor = element(preview, 'textarea', '', 'file-editor direct-text-editor');
    editor.value = content; editor.setAttribute('aria-label', `编辑 ${data.name || name}`); editor.spellcheck = false;
  }
  createDocumentSaveController(preview, data, path, name, editor, content, status);
}
function previewBase64ObjectUrl(value, mimeType) {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index);
  return URL.createObjectURL(new Blob([bytes], {type: mimeType || 'application/octet-stream'}));
}
function previewTextObjectUrl(value) {
  return URL.createObjectURL(new Blob([value], {type: 'text/html;charset=utf-8'}));
}

function previewFrameReady(frame,signal) {
  return new Promise(resolve=>{
    frame.onload=()=>resolve(!signal.aborted);
    frame.onerror=()=>resolve(false);
    signal.addEventListener('abort',()=>resolve(false),{once:true});
  });
}
async function previewWorkspaceFile(path, name, preview, {readOnly=false,heading=null}={}) {
  // Reopening a path must recheck the file and its permissions, not reuse old bytes.
  preview.readController?.abort();
  const controller = new AbortController();
  preview.readController = controller;
  if (preview.dataset.previewObjectUrl) {
    URL.revokeObjectURL(preview.dataset.previewObjectUrl);
    delete preview.dataset.previewObjectUrl;
  }
  preview.replaceChildren();
  element(preview, 'p', `正在读取 ${name}…`, 'environment-empty');
  try {
    const data = await workspaceFile(path, controller.signal);
    if (controller.signal.aborted) return;
    preview.replaceChildren();
    if (data.preview_type === 'pdf' && data.content_base64) {
      const frame = element(preview, 'iframe', '', 'file-preview-pdf');
      const objectUrl = previewBase64ObjectUrl(data.content_base64, data.mime_type || 'application/pdf');
      const loaded=previewFrameReady(frame,controller.signal);
      frame.src = objectUrl;
      preview.dataset.previewObjectUrl = objectUrl;
      frame.title = data.name || name;
      frame.name = 'outpost-preview-pdf';
      return loaded;
    }
    if (data.preview_type === 'image' && data.content_base64) {
      const image = element(preview, 'img', '', 'file-preview-image');
      const objectUrl = previewBase64ObjectUrl(data.content_base64, data.mime_type || 'image/*');
      image.src = objectUrl;
      preview.dataset.previewObjectUrl = objectUrl;
      image.alt = data.name || name;
      await image.decode();return !controller.signal.aborted;
    }
    // HTML must be rendered in an isolated document, never injected into the
    // workbench DOM.  The empty sandbox blocks scripts, forms, popups and
    // top-level navigation while keeping the preview useful for static reports.
    if (data.preview_type === 'html') {
      const frame = element(preview, 'iframe', '', 'file-preview-html');
      frame.title = `预览 ${data.name || name}`;
      frame.name = 'outpost-preview-html';
      frame.setAttribute('sandbox', '');
      frame.setAttribute('referrerpolicy', 'no-referrer');
      const csp = '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data: blob:; style-src \'unsafe-inline\'; font-src data:;">';
      const source = String(data.content || '');
      let rendered;
      if (/<head\b[^>]*>/i.test(source)) {
        rendered = source.replace(/<head\b([^>]*)>/i, `<head$1>${csp}`);
      } else if (/<html\b[^>]*>/i.test(source)) {
        rendered = source.replace(/<html\b([^>]*)>/i, `<html$1><head>${csp}</head>`);
      } else {
        rendered = `<!doctype html><html><head>${csp}</head><body>${source}</body></html>`;
      }
      const objectUrl = previewTextObjectUrl(rendered);
      const loaded=previewFrameReady(frame,controller.signal);
      frame.src = objectUrl;
      preview.dataset.previewObjectUrl = objectUrl;
      return loaded;
    }
    if (data.preview_type === 'binary') {
      element(preview,'strong',data.name||name);
      element(preview,'p',`${data.mime_type||'二进制文件'} · 暂不支持直接预览。`,'environment-empty');
      copyText(preview,path,'复制文件路径');
      return;
    }
    const bar=element(preview,'div','','document-status-bar');
    element(bar,'span','只读预览','file-editor-status');
    if(data.editable&&!readOnly)button(bar,'编辑原件',()=>{
      preview.replaceChildren();renderTextDocument(preview,data,name,path);
    });
    if(readOnly)copyText(bar,data.content||'','复制正文');
    copyText(bar,path,'复制路径');
    const body=element(preview,'div','','file-rendered-document message-text');
    if(/\.(md|markdown)$/i.test(data.name||name))readReply(body,heading?issueBody(data.content,heading):data.content);
    else codeBlock(body,data.content||'',(data.name||name).split('.').pop());
    return Boolean(data.content?.trim());
  } catch {
    if (controller.signal.aborted) return;
    preview.replaceChildren();
    element(preview, 'p', `无法打开 ${name}。`, 'environment-empty');
    element(preview, 'small', '文件可能已被移动、删除，或当前工作区授权已失效。', 'environment-empty');
  }
}

function saveLayoutPreferences() {
  if(desktop)saveDesktop();
  else try { localStorage.setItem(layoutPreferenceKey, JSON.stringify(layoutPreferences)); } catch {}
}
function syncResponsiveLayout() {
  if (layoutPreferences.userSized) {
    applyLayoutPreferences();
    return;
  }
  Object.assign(layoutPreferences, responsiveLayoutDefaults(workspace?.getBoundingClientRect().width || innerWidth));
  applyLayoutPreferences();
}
function layoutMetrics() {
  const width = workspace?.getBoundingClientRect().width || innerWidth;
  const expanded = Boolean(workspace?.classList.contains('expanded'));
  const divider = 12;
  const mainMin = clampLayout(width * 0.34, 560, 900);
  const sidebarMin = clampLayout(width * 0.17, 220, 280);
  const inspectorMin = clampLayout(width * 0.25, 360, 460);
  const sidebarMax = Math.max(sidebarMin, width - divider - mainMin - (expanded ? inspectorMin : 0));
  const sidebarWidth = clampLayout(width * Number(layoutPreferences.sidebarRatio || defaultLayout.sidebarRatio), sidebarMin, Math.min(width * .22, sidebarMax));
  const inspectorMax = Math.max(inspectorMin, width - divider - mainMin - sidebarWidth);
  const inspectorWidth = clampLayout(width * Number(layoutPreferences.inspectorRatio || defaultLayout.inspectorRatio), inspectorMin, Math.min(width * .28, inspectorMax));
  return {width, expanded, divider, mainMin, sidebarMin, sidebarMax, inspectorMin, inspectorMax, sidebarWidth, inspectorWidth};
}
function applyLayoutPreferences() {
  if (!workspace) return;
  const metrics = layoutMetrics();
  workspace.style.setProperty('--sidebar-width', `${Math.round(metrics.sidebarWidth)}px`);
  workspace.style.setProperty('--inspector-width', `${Math.round(metrics.inspectorWidth)}px`);
  document.querySelectorAll('.environment-document-split').forEach(split => {
    split.style.setProperty('--document-pane-width', `${Math.round(Number(layoutPreferences.documentsRatio || defaultLayout.documentsRatio) * 100)}%`);
  });
  if (sidebarResizer) sidebarResizer.setAttribute('aria-valuenow', String(Math.round(metrics.sidebarWidth)));
  if (inspectorResizer) inspectorResizer.setAttribute('aria-valuenow', String(Math.round(metrics.inspectorWidth)));
}
function resetLayout(kind) {
  if (kind === 'sidebar' || kind === 'inspector') {
    layoutPreferences.userSized = false;
    Object.assign(layoutPreferences, responsiveLayoutDefaults(workspace?.getBoundingClientRect().width || innerWidth));
  } else layoutPreferences.documentsRatio = defaultLayout.documentsRatio;
  applyLayoutPreferences();
  saveLayoutPreferences();
}
function bindResizer(node, kind) {
  if (!node || node.dataset.bound === 'true') return;
  node.dataset.bound = 'true';
  const adjust = (clientX, rect) => {
    const metrics = layoutMetrics();
    if (kind === 'sidebar') {
      layoutPreferences.userSized = true;
      layoutPreferences.sidebarRatio = clampLayout((clientX - rect.left) / rect.width, metrics.sidebarMin / rect.width, metrics.sidebarMax / rect.width);
    } else if (kind === 'inspector') {
      layoutPreferences.userSized = true;
      layoutPreferences.inspectorRatio = clampLayout((rect.right - clientX) / rect.width, metrics.inspectorMin / rect.width, metrics.inspectorMax / rect.width);
    } else {
      layoutPreferences.userSized = true;
      const ratio = clampLayout((clientX - rect.left) / rect.width, .28, .62);
      layoutPreferences.documentsRatio = ratio;
    }
    applyLayoutPreferences();
  };
  const start = event => {
    event.preventDefault();
    node.classList.add('is-dragging');
    const rect = (kind === 'documents' ? node.closest('.environment-document-split') : workspace).getBoundingClientRect();
    const move = next => adjust(next.clientX, rect);
    const end = () => {
      node.classList.remove('is-dragging');
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', end);
      window.removeEventListener('pointercancel', end);
      saveLayoutPreferences();
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', end, {once:true});
    window.addEventListener('pointercancel', end, {once:true});
  };
  node.addEventListener('pointerdown', start);
  node.addEventListener('dblclick', () => resetLayout(kind));
  node.addEventListener('keydown', event => {
    if (!['ArrowLeft','ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const delta = event.shiftKey ? .03 : .01;
    const direction = event.key === 'ArrowLeft' ? -1 : 1;
    if (kind === 'sidebar') layoutPreferences.sidebarRatio = clampLayout(Number(layoutPreferences.sidebarRatio) + direction * delta, .10, .22);
    else if (kind === 'inspector') layoutPreferences.inspectorRatio = clampLayout(Number(layoutPreferences.inspectorRatio) - direction * delta, .18, .30);
    else layoutPreferences.documentsRatio = clampLayout(Number(layoutPreferences.documentsRatio) + direction * delta, .28, .62);
    layoutPreferences.userSized = true;
    applyLayoutPreferences();
    saveLayoutPreferences();
  });
}

function bindPaneResizers() {
  bindResizer(sidebarResizer, 'sidebar');
  bindResizer(inspectorResizer, 'inspector');
  document.querySelectorAll('.inner-pane-resizer').forEach(node => bindResizer(node, 'documents'));
  applyLayoutPreferences();
}

function show(name,focus=true) {
  if (name === '定时任务') { openSchedulePage(focus); return; }
  if (name === '设置' && desktop) { openSettingsPage(focus); return; }
  if (pageOverlay && !pageOverlay.hidden) closeWorkspacePage();
  panel.saveView?.();
  drawer(false);
  if (opened) current.positions = {...current.positions,[opened]:panel.scrollTop};
  const wasOpen = Boolean(opened);
  opened = name;
  if(desktop)requestAnimationFrame(refreshIsland);
  if(desktop&&area==='daily'&&name==='工作环境')current.workView={...current.workView,tab:workTab};
  const environmentLabel = area === 'proactive' ? '聊天环境' : '工作台';
  if (panelCloseTimer) { clearTimeout(panelCloseTimer); panelCloseTimer = null; }
  if (!name) {
    setPanelToggle(false, environmentLabel);
    panel.setAttribute('aria-hidden', 'true');
    panel.classList.add('is-closing');
    $('.workspace').classList.remove('expanded');
    applyLayoutPreferences();
    navigate();
    const finish = () => {
      if (opened) return;
      panel.hidden = true;
      panel.classList.remove('is-closing');
      panel.replaceChildren();
    };
    if (panelMotionDuration()) panelCloseTimer = setTimeout(finish, panelMotionDuration());
    else finish();
    if (focus) editor.focus();
    return;
  }
  panel.hidden = false;
  panel.setAttribute('aria-hidden', 'false');
  panel.classList.remove('is-closing');
  if (!wasOpen) {
    panel.classList.add('is-entering');
    requestAnimationFrame(() => panel.classList.remove('is-entering'));
  }
  setPanelToggle(true, name === '工作环境' ? environmentLabel : '详情');
  $('.workspace').classList.add('expanded');
  applyLayoutPreferences();
  navigate();
  panel.replaceChildren();
  const header = element(panel,'header');
  header.className = name === '工作环境' ? 'environment-header' : 'inspector-title';
  const heading = element(header, 'div', '', 'inspector-heading');
  if (name === '工作环境') {
    const activeChat = area === 'proactive';
    heading.classList.toggle('chat-heading', activeChat);
    const icon = element(heading, 'span', '', `environment-header-icon${activeChat ? ' chat' : ''}`);
    icon.setAttribute('aria-label', activeChat ? '主动聊天空间' : '沙箱工作区');
    element(heading,'h2',activeChat ? '聊天环境' : '工作台');
    const [runtimeState, runtimeTone] = activeChat ? ['独立上下文','ready'] : ['核对中','waiting'];
    const status = element(heading, 'span', '', `environment-header-status ${runtimeTone}`);
    element(status, 'span', '', 'environment-status-dot');
    element(status, 'span', runtimeState);
    if (!activeChat) status.remove();
  } else {
    if(desktop&&area==='daily'&&['待我处理','活动','产物','对话详情','收件箱'].includes(name))
      button(heading,'‹ 任务与成果',()=>openWorkTab('动态'),'result-link');
    element(heading,'h2',pageTitle(name));
  }
  // Qube-style chrome: collapse is always the first control in the workspace header.
  const close = button(header, '', ()=>show(''), 'panel-toggle-button panel-close-button');
  close.setAttribute('aria-label', name === '工作环境' ? `收起${environmentLabel}` : '关闭详情');
  close.title = name === '工作环境' ? `收起${environmentLabel}` : '关闭详情';
  const closeIcon = element(close, 'span', '', 'panel-toggle-icon');
  closeIcon.setAttribute('aria-hidden', 'true');
  close.setAttribute('aria-expanded', 'true');
  header.insertBefore(close, heading);
  if (name === '工作环境') {
    const expand = button(header, '', () => {
      const currentRatio = Number(layoutPreferences.inspectorRatio || defaultLayout.inspectorRatio);
      layoutPreferences.inspectorRatio = currentRatio < .24 ? .24 : responsiveLayoutDefaults(workspace?.getBoundingClientRect().width || innerWidth).inspectorRatio;
      layoutPreferences.userSized = true;
      applyLayoutPreferences();
      saveLayoutPreferences();
    }, 'panel-toggle-button environment-header-action');
    expand.setAttribute('aria-label', '调整工作区宽度');
    expand.title = '调整工作区宽度';
    const expandIcon = element(expand, 'span', '', 'panel-expand-icon');
    expandIcon.setAttribute('aria-hidden', 'true');
  }
  if (name === '工作环境') {
    if(desktop && area==='daily')workPanel(panel);else renderWorkspaceEnvironment(panel);
  } else if (name === '对话详情') {
    element(panel,'p',model || '模型信息待核实');
    element(panel,'p',`会话记录 ${current.messages.length} 条`);
    element(panel,'p',document.documentElement.dataset.mode === 'daily' ? '正在使用本机日常记录。' : '本轮开发记录与日常记录分开保存。');
    button(panel,'重新核对会话记录',()=>area==='proactive'?switchProactiveSession(current.id):sync()).disabled = busy;
  } else if (live) {
    if (name==='已归档') archivePage(); else if (name==='微信连接') wechatPage(); else if (name==='长期记忆') memoryPage(); else if (name==='设置') settingsPage(panel); else if (name==='收件箱') inboxPage(); else activity(name);
  } else if (name === '待我处理') {
    approval(panel);
  } else if (name === '产物') {
    element(panel,'h2','调研报告');
    for (const n of [1,2]) {
      const option = button(panel,`第 ${n} 版`,()=>{version=n;show(name,false);panel.querySelector('[aria-pressed=true]').focus()});
      option.setAttribute('aria-pressed',String(n===version));
    }
    element(panel,'p',version===1 ? '初稿 · 已接受 · 微信送达待核实' : '修订稿 · 未接受 · 尚未发送','eyebrow');
    element(panel,'h3','主要发现');
    element(panel,'p',chapters[version-1]);
    element(panel,'p','来源 · 访谈记录与问卷汇总');
    button(panel,'按这一版修改',()=>{
      if (current!==sessions[0]) switchSession(sessions[0]);
      editor.value += (editor.value ? '\n' : '')+`请基于《调研报告》第 ${version} 版修改：`;
      if (matchMedia('(max-width:1020px)').matches || document.body.dataset.layout==='b') show('');
      editor.focus();
    },'primary');
  } else {
    element(panel,'h3','整理调研报告');
    element(panel,'p','09:20　整理访谈与问卷');
    element(panel,'p','09:28　第二版已保存到本机');
    element(panel,'p','09:30　'+(decision || '扫描件等待授权'));
    button(panel,'查看报告',()=>show('产物'));
    if (!decision) button(panel,'核对上传请求',()=>show('待我处理'));
    if (name === '目标与工作') {
      element(panel,'h3','下周安排');
      button(panel,'回到排期讨论',()=>switchSession(sessions[1]));
    }
  }
  panel.scrollTop = current.positions?.[name] || 0;
  if (focus) close.focus({preventScroll:true});
}
$('#panelButton').onclick = ()=>show(opened ? '' : '工作环境');
function openTask(task) {
  if(desktop && area==='daily'){
    const owned=workStore.tasks.get(task.id);
    if(owned?.restricted){$('#notice').textContent='授权已失效，暂不可查看。';return;}
    return owned?workDetail(owned):detail(task);
  }
  if(desktop)return;
  if (live && area !== 'work') { setArea('work'); if (area !== 'work') return; }
  drawer(false);
  if (opened) current.positions = {...current.positions,[opened]:panel.scrollTop};
  opened = '工作总览';
  panel.hidden = false;
  panel.classList.remove('is-closing');
  panel.setAttribute('aria-hidden', 'false');
  $('.workspace').classList.add('expanded');
  setPanelToggle(true, '详情');
  navigate();
  detail(task);
}
function layout(mode) {
  document.body.dataset.layout = mode;
  for (const item of document.querySelectorAll('button[data-layout]')) {
    const selected = item.dataset.layout===mode;
    item.classList.toggle('active',selected);
    item.setAttribute('aria-pressed',String(selected));
    item.onclick = ()=>layout(item.dataset.layout);
  }
  show(mode==='a' ? pagesForArea()[0] : '');
}
const actions = () => area==='proactive' ? proactiveSessions.map(s=>[s.title||'主动聊天',()=>switchProactiveSession(s.id)]) : [...pages.map(name=>[pageTitle(name),()=>{ const next = desktop || dailyPages.includes(name) ? 'daily' : 'work'; setArea(next); if (area === next) show(name); }]),
  ...sessions.map(session=>[session.title,()=>switchSession(session)]),
  ...(area==='proactive'?[]:desktop?[...workStore.tasks.values()].filter(t=>!t.restricted):lastActivityTasks).map(task=>[`任务 · ${task.title}`,()=>openTask(task)]),
  ['微信连接',()=>show('微信连接')]];
let filtered = [], index = 0;
function select(next) {
  search.removeAttribute('aria-activedescendant');
  if (!filtered.length) return;
  index = (next+filtered.length)%filtered.length;
  [...$('#options').children].forEach((item,i)=>{
    item.setAttribute('aria-selected',String(index===i));
    item.classList.toggle('selected',index===i);
    if (index===i) {
      search.setAttribute('aria-activedescendant',item.id);
      item.scrollIntoView({block:'nearest'});
    }
  });
}
function choose(i) {
  if (!filtered[i]) return;
  dialog.close();
  filtered[i][1]();
}
function filter() {
  filtered = actions().filter(([name])=>name.includes(search.value.trim()));
  $('#options').replaceChildren();
  filtered.forEach(([name],i)=>{
    const option = element($('#options'),'div',name,'palette-option');
    option.id = 'item'+i;
    option.setAttribute('role','option');
    option.onclick = ()=>choose(i);
  });
  if (!filtered.length) element($('#options'),'p','没有匹配项，换个关键词试试。');
  select(0);
}
function openSearch() {
  returnTo = document.activeElement;
  search.value = '';
  dialog.showModal();
  filter();
  search.focus();
}
$('#searchButton').onclick = openSearch;
jumpLatest.onclick = () => {
  scrollToLatest();
  jumpLatest.hidden = true;
  editor.focus();
};
$('#close').onclick = ()=>{dialog.close();returnTo?.focus()};
search.oninput = filter;
document.addEventListener('click', event => {
  if (!event.target.closest('.project-row') && !event.target.closest('.session-actions-menu')) closeSessionMenus();
});
document.onkeydown = event=>{
  if (event.isComposing || event.keyCode===229) return;
  const key = event.key;
  if(event.target===editor&&navigateSuggestions(event))return;
  if(key==='Escape'&&!$('#usageBox').hidden){$('#usageBox').hidden=true;return;}
  if (key==='Escape' && (!permissionMenu.hidden || !modelMenu.hidden)) {closePermissions();closeModelMenu();return;}
  if (key === 'Escape' && document.querySelector('.session-actions-menu[open]')) {
    closeSessionMenus();
    event.preventDefault();
    return;
  }
  if (dialog.open) {
    if (key==='Escape') {event.preventDefault();$('#close').click()}
    else if (key==='Tab') {
      const focusable = [$('#close'), search].filter(node => node && !node.disabled);
      if (focusable.length) {
        const next = event.shiftKey ? focusable[0] : focusable[focusable.length - 1];
        if (event.target === next || !focusable.includes(event.target)) {
          event.preventDefault();
          (event.shiftKey ? focusable[focusable.length - 1] : focusable[0]).focus();
        }
      }
    } else if (event.target===search && ['ArrowDown','ArrowUp','Enter'].includes(key)) {
      event.preventDefault();
      if (key==='Enter') choose(index);
      else select(index+(key==='ArrowDown'?1:-1));
    }
  } else if (event.target === editor && (key === 'Tab' || key === 'ArrowRight') && !event.altKey && !event.ctrlKey && !event.metaKey) {
    if (key === 'Tab' || (editor.selectionStart === editor.value.length && editor.selectionEnd === editor.value.length)) {
      if (acceptPrediction()) { event.preventDefault(); return; }
    }
  } else if (event.target === editor && key === 'Escape') {
    clearPrediction();
  } else if (key === 'ArrowLeft' && event.target === editor && !event.altKey && !event.ctrlKey && !event.metaKey && editor.selectionStart === 0 && editor.selectionEnd === 0) {
    event.preventDefault();
    revealNavigation();
  } else if (((event.ctrlKey||event.metaKey)&&key.toLowerCase()==='k') || (!desktop && key==='/' && !editor.value && event.target===editor)) {
    event.preventDefault();openSearch();
  } else if (key==='Escape') {
    if (document.body.classList.contains('drawer')) {drawer(false);$('#menu').focus()}
    else if (!pageOverlay.hidden && !pageOverlay.querySelector('dialog[open]')) closeWorkspacePage();
    else if (opened && pageOverlay.hidden) show('');
  } else if (event.target===editor && key==='Enter' && !event.shiftKey && !event.repeat) {
    event.preventDefault();send();
  }
};
let stamp = '';
const drafts = new Map();
const proactiveDrafts = new Map();
const sendingProactive = new Set();
const dailyPositions = new Map();
// Only persist display text. Never replay a pending operation or reattach a file.
let desktopReady = false, saveTimer;
function saveDesktop(immediate=false) {
  if (!desktopReady || (!stamp && !retryRequest)) return;
  clearTimeout(saveTimer);
  if (!immediate) {saveTimer = setTimeout(()=>saveDesktop(true), 160); return;}
  const daily = new Map([...drafts].map(([id,item])=>[id,item.text]));
  const owner = area==='daily' ? current : dailySession;
  daily.set(owner.id, owner===current ? editor.value : owner.draft || '');
  const threads = workThreads.map(t=>({id:t.id, threadId:t.threadId, needsHistory:t.needsHistory, title:t.title,
    draft:t===current ? editor.value : t.draft || '', scroll:t===current ? feed.scrollTop : t.scroll,
    messages:t.messages.map(({role,content,inline})=>({role,content,inline}))}));
  window.webkit.messageHandlers.sessionState.postMessage(JSON.stringify({schema:1,area,barPreferences,layoutPreferences,tuckedTasks:Object.fromEntries(tuckedTasks),
    skillDrafts:[...skillDrafts].filter(([id,row])=>daily.get(id)?.startsWith(`$${row.name} `)),
    selected:hub.id, mainId:dailyPinnedId, opened, threads,main:[...daily],theme:$('#theme').value, sidebarHidden:document.body.classList.contains('hide-nav')}));
}
function restoreDesktop(saved) {
  if (!desktop || !window.webkit?.messageHandlers?.sessionState || !stamp) return;
  if (desktopReady) return;
  if (saved?.schema === 1 && saved.threads?.length) {
    for(const [key,revision] of Object.entries(saved.tuckedTasks||{})) {
      if(/^\d+:\d+$/.test(key)&&typeof revision==='string')tuckedTasks.set(key,revision);
    }
    for(const [id,row] of saved.skillDrafts||[]){
      if(typeof row?.name==='string'&&typeof row.version==='string'&&sessions.some(s=>s.id===id))skillDrafts.set(id,row);
    }
    restoreBarPreferences(saved.barPreferences);
    if(saved.layoutPreferences?.userSized) {
      for(const field of ['sidebarRatio','inspectorRatio','documentsRatio']) {
        const n=saved.layoutPreferences[field];if(Number.isFinite(n)&&n>0&&n<1)layoutPreferences[field]=n;
      }
      layoutPreferences.userSized=true;
    }
    workThreads.splice(0,workThreads.length,...saved.threads.map(t=>({...t,work:true})));
    hub = workThreads.find(t=>t.id===saved.selected) || workThreads[0];
    // The active owner and timestamp come from the same server snapshot, not a stale saved selection.
    current = dailySession;
    opened = saved.opened ? '工作环境' : '';
    for (const [id,text] of saved.main ?? saved.daily ?? []) if (sessions.some(s=>s.id===id)) drafts.set(id,{text});
    editor.value = current.draft || drafts.get(current.id)?.text || '';
    $('#theme').value = saved.theme || 'system'; theme();
    if (saved.sidebarHidden) { document.body.classList.add('hide-nav'); setNavigationToggle(false); }
    area='daily';render();
    if (opened) show(opened, false);
    else if (!panel.hidden) show('', false);
  }
  desktopReady = true;
  reconcileThreads();
  editor.addEventListener('input',()=>saveDesktop());
  feed.addEventListener('scroll',()=>{
    const atLatest = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 60;
    jumpLatest.hidden = atLatest;
    saveDesktop();
  },{passive:true});
  window.addEventListener('pagehide',()=>saveDesktop(true));
}
// WebKit can finish wrapping text after the first scroll, or as the inspector opens.
// Keep the last bottom position only until the reader has moved away from it.
// A pixel offset cannot survive history pagination, lazy replies or line wrapping.
// Keep only a message cursor, never another session's rendered content.
let readingAnchor=null, restoringHistory=null;
function readingPosition() {
  if(area!=='daily'||current.id!==renderedOwner||feed.scrollHeight-feed.clientHeight-feed.scrollTop<2)return null;
  const top=feed.getBoundingClientRect().top;
  const messages=current.messages;
  // Skip hidden receipts; avoid measuring every article on each scroll event.
  let low=0,high=messages.length,visible=null;
  while(low<high) {
    const middle=(low+high)>>>1;
    let i=middle,rect;
    while(i<high) {
      rect=messageNodes.get(messages[i].id)?.article.getBoundingClientRect();
      if(rect?.height)break;
      i++;
    }
    if(i===high){high=middle;continue;}
    if(rect.bottom<=top){low=i+1;continue;}
    visible={owner:current.id,id:messages[i].id,offset:rect.top-top,depth:messages.length-i};
    high=middle;
  }
  return visible;
}
function alignReading(anchor) {
  if(!anchor||area!=='daily'||anchor.owner!==current.id||anchor.owner!==renderedOwner)return false;
  const article=messageNodes.get(anchor.id)?.article;
  if(!article||article.hidden)return false;
  const delta=article.getBoundingClientRect().top-feed.getBoundingClientRect().top-anchor.offset;
  if(Math.abs(delta)>1)feed.scrollTop+=delta;
  pinnedBottom=null;
  readingAnchor=anchor;
  return true;
}
function historyLimit(position) {
  return String(Math.min(100,Math.max(20,(position?.depth||0)+10)));
}
async function restoreReading(anchor) {
  const session=current;
  restoringHistory=anchor;
  try {
    while(restoringHistory===anchor&&current===session&&area==='daily'&&session.id===anchor.owner) {
      if(alignReading(anchor))return;
      if(!session.historyHasMore||session.messages[0]?.id<=anchor.id||!await loadOlderConversationMessages(100))break;
    }
    if(restoringHistory===anchor&&current===session&&area==='daily')scrollToLatest();
  } finally {if(restoringHistory===anchor)restoringHistory=null;}
}
for(const type of ['wheel','pointerdown','touchstart','keydown'])feed.addEventListener(type,()=>{restoringHistory=null;},{passive:true});
let pinnedBottom = null;
function scrollToLatest() {
  readingAnchor=restoringHistory=null;
  feed.scrollTop = feed.scrollHeight;
  pinnedBottom = feed.scrollTop;
}
// An explicit inline edit takes precedence over following the latest reply.
function revealInlineEditor(node,input) {
  if(!node.isConnected)return;
  if(feed.contains(node))pinnedBottom=readingAnchor=restoringHistory=null;
  input.focus({preventScroll:true});
  node.scrollIntoView({block:'nearest'});
  if(feed.contains(node))readingAnchor=readingPosition();
}
function trackConversationPosition() {
  const atLatest = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 2;
  if (atLatest) pinnedBottom = feed.scrollTop;
  else if (pinnedBottom !== null && Math.abs(feed.scrollTop - pinnedBottom) > 1) pinnedBottom = null;
}
feed.addEventListener('scroll', () => {
  trackConversationPosition();
  if(!restoringHistory) {
    readingAnchor=pinnedBottom===null?readingPosition():null;
    if (feed.scrollTop < 180) loadOlderConversationMessages();
  }
}, {passive:true});
if (desktop && 'ResizeObserver' in window) {
  const conversationObserver = new ResizeObserver(() => {
    if (!['daily','proactive'].includes(area) || !stamp || !current.messages.length) return;
    if(alignReading(readingAnchor))return;
    trackConversationPosition();
    if (pinnedBottom !== null && feed.scrollHeight - feed.clientHeight - feed.scrollTop > 1) scrollToLatest();
  });
  conversationObserver.observe(feed);
  conversationObserver.observe(thread);
}
async function loadOlderConversationMessages(limit=20) {
  const session = current;
  if (!live || !stamp || area !== 'daily' || busy || session.loading || !session.historyHasMore) return;
  const oldest = session.messages[0]?.id;
  if (!oldest) return;
  session.loading = true;
  try {
    const response = await fetch(`/chat?before_id=${oldest}`, {
      headers:{'X-History-Limit':String(limit),'X-Preview':key,'X-Session':stamp}, cache:'no-store', signal:AbortSignal.timeout(10000)
    });
    if (!response.ok) throw Error();
    const data = await response.json();
    if (current !== session || area !== 'daily' || busy || data.owner !== session.id || session.messages[0]?.id !== oldest) return;
    session.historyHasMore = Boolean(data.history_has_more);
    if (!data.messages.length||data.messages[0].id>=oldest) return;
    const anchor = readingPosition();
    session.messages.unshift(...data.messages);
    render();
    alignReading(anchor);
    return true;
  } catch {
    if (current === session) $('#notice').textContent = '历史记录读取失败，请重新向上滚动。';
  } finally { session.loading = false; }
}
async function refreshNavigationSummary() {
  if (!live || !stamp) return;
  try {
    const response = await fetch('/navigation-summary', {signal:AbortSignal.timeout(5000), headers:{'X-Preview':key,'X-Session':stamp}});
    if (!response.ok) return;
    navigationSummary = await response.json();
    proactiveUnread = Boolean((navigationSummary.proactive_messages || navigationSummary.main_conversation)?.unread);
    navigate();
  } catch {}
}
async function forkAndSend(messageId, prompt) {
  if (!live || busyFor('daily') || area !== 'daily' || !messageId || !prompt) return;
  try {
    const response = await fetch('/conversation-fork', {
      method:'POST', headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin,'Content-Type':'application/json'},
      body:JSON.stringify({message_id:messageId, prompt})
    });
    if (!response.ok) throw Error((await response.json().catch(() => ({}))).error || '会话分支创建失败');
    const data = await response.json();
    await sync();
    if (!stamp) return;
    dailySession.draft = data.prompt || prompt;
    dailySession.attachments = [];
    if (area !== 'daily') { saveDesktop(true); return; }
    editor.value = dailySession.draft;
    attachments = [];
    renderAttachments();
    $('#notice').textContent = '已从这里创建新会话，确认后重新发送。';
    editor.focus();
  } catch (error) {
    $('#notice').textContent = error.message || '会话分支创建失败，请稍后重试。';
  }
}
async function stopCurrentChat() {
  if (!busy || area !== 'daily' || !activeRequestId) return;
  const request = activeRequestId;
  const stop = $('#stopButton');
  stop.disabled = true;
  $('#notice').textContent = '正在中断…';
  try {
    const response = await fetch('/chat/stop', {method:'POST', headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin,'Content-Type':'application/json'}, body:JSON.stringify({request_id:activeRequestId})});
    if (!response.ok) throw Error((await response.json().catch(() => ({}))).error || '中断状态暂时无法确认');
  } catch (error) {
    if (request !== activeRequestId) return;
    if (area === 'daily') $('#notice').textContent = error.message || '中断状态暂时无法确认';
    stop.disabled = false;
  }
}
async function sync(text, target, sentImages=[], requestId=null, skillVersion=null) {
  const scope = 'daily';
  if (busyFor(scope)) return;
  const origin = dailySession;
  dailyTrace = null;
  traceUnavailable=false;
  setBusy(scope, true);
  activeRequestId = text ? requestId : null;
  stopLiveTracePolling();
  if (activeRequestId) {
    $('#stopButton').disabled = false;
    renderLiveTrace(null);
    pollLiveTrace(activeRequestId);
    liveTraceTimer = setInterval(() => pollLiveTrace(activeRequestId), 700);
  } else {
    renderLiveTrace(null);
  }
  $('#stopButton').hidden = !(area === 'daily' && text);
  if (!stamp) setConnectionState('connecting');
  let stale = false;
  origin.notice = text ? '等待回复…' : '正在读取会话…';
  if (area === scope) {
    $('#sendButton').disabled = true;
    if (target || !text) editor.readOnly = true;
    $('#notice').textContent = origin.notice;
  }
  try {
    const response = await fetch(target ? '/switch' : '/chat', {
      method:target || text ? 'POST' : 'GET',
      signal:text ? undefined : AbortSignal.timeout(15000),
      headers:{...(target?{'X-History-Limit':historyLimit(dailyPositions.get(Number(target)))}:historyHeaders),'X-Preview':key,'X-Session':stamp,...(requestId ? {'X-Request-ID':requestId} : {}),...(!target && text ? {'Content-Type':'application/json'} : {})},
      body:target || (text ? JSON.stringify({request_id:requestId, prompt:text, ...(skillVersion?{skill_version:skillVersion}:{}), images:sentImages.filter(item => item.kind === 'image').map(({path,mime_type}) => ({path,mime_type})), references:fileReferences(sentImages)}) : undefined)
    });
    stale = response.status === 409;
    if (!response.ok) {
      let detail = '';
      try { detail = (await response.json()).error || ''; } catch {}
      if(response.status===422&&sentImages.some(item=>item.kind==='file')){
        throw Object.assign(Error(detail||'请检查文件引用后重新发送。'),{invalidReference:true});
      }
      throw Error(detail || `本机服务返回 HTTP ${response.status}`);
    }
    const data = await response.json();
    if (text && (data.owner !== origin.id || !data.messages.some(m=>m.id===data.reply && m.role==='assistant'))) throw Error();
    if (area === scope) rememberVisibleSession();
    if (origin.id !== data.owner && (origin.id || target)) {
      drafts.set(origin.id,{text:origin.draft, attachments:origin.attachments, files:origin.files,workView:origin.workView,workbenchOpen:area===scope?opened==='工作环境':origin.workbenchOpen});
      if(origin.reading&&data.sessions.some(s=>s.id===origin.id))dailyPositions.set(origin.id,origin.reading);
      else dailyPositions.delete(origin.id);
    }
    if (text && sentImages.length) {
      const latestUser = [...(data.messages || [])].reverse().find(message => message.role === 'user');
      if (latestUser) {
        latestUser.image_count = sentImages.filter(item => item.kind === 'image').length || undefined;
      }
    }
    const saved = drafts.get(data.owner);
    const owner = origin.id === data.owner ? origin : {id:data.owner, title:'主会话',
      draft:saved?.text, attachments:saved?.attachments, files:saved?.files,workView:saved?.workView, workbenchOpen:saved?.workbenchOpen, reading:dailyPositions.get(data.owner)};
    // The first bootstrap uses a local placeholder (id 0), while later
    // history reads must preserve the already pinned session even though the
    // viewed owner changes. Capture that distinction before replacing rows.
    const pinnedEntry = sessions.find(item => String(item.id) === String(dailyPinnedId));
    const pinnedWasKnown = Number(dailyPinnedId) > 0 && Boolean(pinnedEntry);
    const existingSessions = new Map(sessions.map(item => [String(item.id), item]));
    sessions.length = 0;
    for (const item of data.sessions) {
      const retained = item.id === owner.id ? owner : (existingSessions.get(String(item.id)) || {});
      sessions.push(Object.assign(retained, item, {work:false}));
    }
    if (!sessions.includes(owner)) sessions.unshift(owner);
    // Keep the pinned row available even if a bounded server session list
    // omits it while returning the newly opened history session.
    if (pinnedWasKnown && pinnedEntry && !sessions.some(item => String(item.id) === String(pinnedEntry.id))) {
      sessions.push(pinnedEntry);
    }
    applyConversationPage(owner, data);
    dailySession = owner;
    // Opening history changes the viewed session, but never the pinned entry.
    // Bootstrap/new-session recovery and a confirmed new message are the only
    // paths allowed to establish or promote the pinned entry.
    if (text || target === 'new' || !pinnedWasKnown) dailyPinnedId = owner.id;
    stamp = `${owner.id}:${data.messages.at(-1)?.id || 0}`;
    owner.notice = !desktop && data.tokens ? `本轮 ${data.tokens.toLocaleString()} Token` : '';
    if (area === scope) {
      current = owner;
      if (origin !== owner) {
        editor.value = owner.draft || '';
        attachments = owner.attachments || [];
      }
      drawer(false);
      $('#notice').textContent = owner.notice;
    } else if (text) owner.scroll = null;
    model = data.model || model;
    retryRequest = null;
    drafts.delete(owner.id);
    saveDesktop(true);
    setConnectionState('connected');
    void refreshNavigationSummary();
    const answer=owner.messages.find(message=>message.id===data.reply);
    if(desktop&&text&&answer)answer.elapsed=performance.now()-workStore.turns.get(scope);
    if (data.trace_id) {
      try {
        const traceResponse = await fetch(`/trace/${encodeURIComponent(data.trace_id)}`, {headers:{'X-Preview':key,'X-Session':stamp}, cache:'no-store',signal:AbortSignal.timeout(5000)});
        if (traceResponse.ok) {
          dailyTrace = await traceResponse.json();
          const reply = owner.messages.find(message => message.id === data.reply);
          if (reply) reply.trace = dailyTrace;
        }
      } catch {}
    }
  } catch (error) {
    if(!error.invalidReference)stamp = '';
    if (text) {
      if (area === scope) rememberVisibleSession();
      if (origin.messages.at(-1)?.pending) origin.messages.pop();
      origin.draft = [text,origin.draft].filter(Boolean).join('\n');
      if(skillVersion)skillDrafts.set(origin.id,{name:text.split(/\s/,1)[0].slice(1),version:skillVersion});
      retryRequest = error.invalidReference?null:{id:requestId, text, state: stale ? 'unknown' : 'failed'};
      origin.attachments = [...sentImages, ...(origin.attachments || [])];
      if (area === scope) {
        editor.value = origin.draft;
        attachments = origin.attachments;
      }
      saveDesktop(true);
    }
    origin.notice = stale ? '会话状态待核实。请重新读取记录，再核对草稿。' : (error?.message || '暂时无法连接本机服务。草稿已保留，重新连接不会自动发送。');
    setConnectionState(error.invalidReference?'connected':stale ? 'stale' : 'offline');
    if (area === scope) $('#notice').textContent = origin.notice;
  } finally {
    setBusy(scope, false);
    stopLiveTracePolling();
    activeRequestId = null;
    if (area === scope) {
      $('#stopButton').hidden = true;
      renderLiveTrace(dailyTrace, true);
      editor.readOnly = false;
      renderRecovery(); renderAttachments();
      const follow = target || pinnedBottom === feed.scrollTop || feed.scrollHeight-feed.scrollTop-feed.clientHeight<60;
      render();
      if (target) show(current.workbenchOpen?'工作环境':'',false);
      else if (opened && opened!=='工作环境') show(opened,false);
      jumpLatest.hidden = Boolean(follow);
      if (target && current!==origin && current.reading) void restoreReading(current.reading);
      else if (follow) scrollToLatest();
    }
  }
}
async function hubRequest(path, data) {
  const response = await fetch(path, {method:'POST', headers:{'X-Preview':key,'X-Session':stamp,'Content-Type':'application/json'}, body:JSON.stringify(data)});
  if (!response.ok) throw Error(response.status === 409 ? '工作状态有变化，请重新核对。' : '暂时无法连接工作进展。');
  return response.json();
}
function hubChoices(content, plan) {
  const labels = {pause:'暂停',resume:'继续',retry:'重试',cancel:'取消工作',update:'补充要求',focus:'设为当前工作'};
  const label = labels[plan.intent];
  const active = !plan.closed && !busy;
  if (active && ['create','route'].includes(plan.intent)) {
    element(content,'p','创建后会在后台处理，方便查看进度和找回成果。仅使用本次要求，不授予额外权限。','inspector-intro');
  }
  for (const row of plan.candidates) {
    const card = element(content,'section','',`hub-work${row.focused ? ' focused' : ''}`);
    card.setAttribute('aria-label', row.title);
    const status = [row.focused ? '当前工作' : '', row.project_label, states[row.status] || '待处理', shortTime(row.updated_at)];
    element(card,'div',status.filter(Boolean).join(' · '),'hub-status');
    element(card,'strong',row.title);
    if (row.result_summary) element(card,'p',row.result_summary,'message-text');
    if (row.needs_decision?.length) {
      element(card,'p',row.needs_decision.join('。'));
      button(card,'核对待处理事项',()=>show('待我处理'),'secondary');
    } else if (row.blocker) {
      element(card,'p',row.blocker_text || '这一步遇到了问题，请查看任务详情。','hub-failure');
    }
    if (row.next_step) element(card,'p',`已完成 ${row.steps_done} 步，下一步是${row.next_step}`);
    if (row.artifacts?.length || row.deliveries.length || row.sources?.length || row.completed_steps?.length) {
      const details = element(card,'details');
      element(details,'summary','查看步骤、成果和来源');
      for (const step of row.completed_steps || []) element(details,'p',`已完成 · ${step}`);
      for (const artifact of row.artifacts || []) {
        element(details,'p',`成果 #${artifact.id} · 第 ${artifact.version} 版 · ${shortTime(artifact.created_at)}`);
        for (const d of row.deliveries.filter(d=>d.artifact_id===artifact.id)) {
          element(details,'div',`${d.channel} · ${d.status}`,'hub-status');
          if (d.target && d.target!==d.channel && d.target!=='runtime-message') {
            const location = element(details,'details');
            element(location,'summary','查看保存位置');
            element(location,'small',d.target);
          }
        }
      }
      for (const source of row.sources || []) {
        element(details,'p',`来自主会话 · ${source.goal}`);
        if (source.confirmed_requirements?.length) element(details,'p','已确认 · '+source.confirmed_requirements.join('、'));
        if (source.open_questions?.length) element(details,'p','待确认 · '+source.open_questions.join('、'));
        if (source.excluded_content.length) element(details,'small','不包含 · '+source.excluded_content.join('、'));
      }
    }
    const actions = element(card,'div','','button-row');
    if (label && active) {
      button(actions,`确认${label}`,()=>runHub(plan,row),'secondary');
      button(actions,'暂不操作',()=>{plan.closed=true;render();editor.focus();});
    } else if (active && !row.focused && ['paused','running','pending','blocked','failed','interrupted'].includes(row.status)) {
      button(actions,'设为当前工作',()=>runHub(plan,row,'focus'),'secondary');
    }
    button(actions,'查看详情',()=>openTask(row));
  }
  if (plan.intent === 'inspect' && !plan.candidates.length && plan.message.includes('工作成果')) button(content,'查看工作成果',()=>show('产物'));
  if (plan.intent === 'approve') button(content,'核对待处理事项',()=>show('待我处理'),'secondary');
}
async function runHub(plan, row, action=plan.intent) {
  if (busyFor('work') || plan.closed || current !== hub) return;
  setBusy('work', true); editor.readOnly = true;
  renderAttachments(); render();
  try { await executeHubPlan(hub, plan, row, action); }
  finally {
    setBusy('work', false);
    if (current === hub) { editor.readOnly = false; renderAttachments(); render(); feed.scrollTop = feed.scrollHeight; }
    else { hub.scroll = null; saveDesktop(true); }
    pollActivity();
  }
}
async function executeHubPlan(owner, plan, row, action=plan.intent) {
  plan.closed = true;
  try {
    const result = row ? await hubRequest('/runtime/work-progress/confirm', {thread_id:owner.threadId,message_id:plan.message_id,prompt:action==='focus' ? `设为当前工作 #${row.id}` : plan.prompt, task_id:row.id, action, revision:row.updated_at, confirmed:true}) : await hubRequest('/task',{prompt:plan.prompt,thread_id:owner.threadId});
    owner.messages.push({role:'assistant',content:row ? `${row.title} · ${result.message}` : `已创建工作 #${result.id}。可以随时问我进度。`});
  } catch (error) {
    owner.messages.push({role:'assistant',content:error.message.includes('工作状态') ? '这项工作已变化，请重新查看进度。原要求已保留在对话中。' : '操作结果待核实，请先查看当前工作，避免重复提交。'});
  }
}
const outbox = [];
let acceptingQueue = false;
function showQueue() {
  const list = $('#outbox'); list.replaceChildren();
  if (area !== 'work') return;
  for (const [i,text] of outbox.entries()) {
    const row = element(list,'div');
    element(row,'span',`待发送 ${i+1} · ${text}`);
    button(row,'取回',()=>{
      editor.value = [editor.value,...outbox.splice(i,1)].filter(Boolean).join('\n');
      showQueue(); editor.focus();
    });
  }
}
async function submitWorkProgressDialogue(text, queued=false) {
  if (busyFor('work') || current !== hub) return;
  setBusy('work', true); acceptingQueue = true;
  if (!queued && editor.value.trim() === text.trim()) editor.value = '';
  const previous = hub.messages.at(-1)?.inline;
  hub.messages.push({role:'user',content:text});
  const scroll = !queued || feed.scrollHeight-feed.scrollTop-feed.clientHeight<60;
  renderAttachments(); render();
  if (scroll) feed.scrollTop = feed.scrollHeight;
  $('#notice').textContent = '正在处理…';
  let advance = false;
  try {
    const plan = await hubRequest('/runtime/work-progress/dialogue',{prompt:text,previous,thread_id:await ensureThread(hub),request_id:crypto.randomUUID()});
    for (const m of hub.messages) if (m.plan) m.plan.closed = true;
    const inline = plan.intent==='reply' && plan.message.length<=8000 ? {original:plan.original,draft:plan.message} : undefined;
    if (hub.title===workProgressLabel) hub.title=text.slice(0,60);
    hub.messages.push({role:'assistant',content:plan.message,plan,inline});
    const directCreate = plan.requires_confirmation && ['create','route'].includes(plan.intent);
    advance = !plan.requires_confirmation || directCreate;
    if (current === hub) $('#notice').textContent = '';
    if (directCreate) await executeHubPlan(hub, plan);
    await refreshNavigationSummary();
  } catch (error) {
    if (hub.messages.at(-1)?.role==='user') {
      hub.messages.pop();
      hub.draft = [text,current === hub ? editor.value : hub.draft].filter(Boolean).join('\n');
      if (current === hub) editor.value = hub.draft;
    }
    hub.notice = error.message + ' 原要求已保留。';
    if (current === hub) $('#notice').textContent = hub.notice;
  } finally {
    const follow = feed.scrollHeight-feed.scrollTop-feed.clientHeight<60;
    setBusy('work', false); acceptingQueue = false;
    if (current !== hub) {
      hub.scroll = null;
      if (outbox.length) {
        hub.draft = [...outbox.splice(0),hub.draft].filter(Boolean).join('\n');
        hub.notice = '后续消息已退回输入框，请核对后发送。';
      }
      saveDesktop(true);
      return;
    }
    renderAttachments(); render();
    jumpLatest.hidden = follow;
    if (follow) feed.scrollTop = feed.scrollHeight;
    if (advance && outbox.length) {
      const next = outbox.shift(); showQueue(); submitWorkProgressDialogue(next,true);
    } else if (outbox.length) {
      editor.value = [...outbox.splice(0), editor.value].filter(Boolean).join('\n'); showQueue();
      $('#notice').textContent += ' 后续消息已退回输入框，请核对后发送。';
    }
  }
}
async function submitMaterialTask(text, sentImages) {
  const owner = current;
  setBusy('work', true);
  editor.readOnly = $('#sendButton').disabled = true;
  $('#notice').textContent = '正在提交材料任务…';
  try {
    const response = await fetch('/task', {method:'POST', headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin,'Content-Type':'application/json'},
      body:JSON.stringify({prompt:text, thread_id:await ensureThread(hub), images:sentImages.filter(item => item.kind === 'image').map(({path,mime_type}) => ({path,mime_type})),
        references:fileReferences(sentImages)})});
    if (!response.ok) {
      let detail = ''; try { detail = (await response.json()).error || ''; } catch {}
      throw Error(detail || `本机服务返回 HTTP ${response.status}`);
    }
    const task = await response.json();
    owner.draft = '';
    owner.messages.push({role:'user', content:text});
    owner.messages.push({role:'assistant', content:'材料已交给后台处理。处理过程和结果会显示在「当前工作」中。'});
    touchSession(owner);
    owner.notice = '已交给后台，可以继续聊天。';
    if (current === owner) editor.value = '';
    await pollActivity();
    if (current === owner) {
      show('工作总览', false);
      detail({id:task.id,title:text.slice(0,100)});
    }
  } catch (error) {
    owner.attachments = [...sentImages, ...(current === owner ? attachments : owner.attachments || [])];
    if (current === owner) attachments = owner.attachments;
    owner.notice = error.message || '材料任务提交失败，附件已保留。';
  } finally {
    setBusy('work', false);
    if (current === owner) {
      editor.readOnly = false;
      $('#notice').textContent = owner.notice;
      renderAttachments(); render();
    } else { owner.scroll = null; saveDesktop(true); }
  }
}
async function sendProactive(text) {
  if (!live || !proactiveCurrent || current !== proactiveCurrent || busyFor('proactive')) return;
  const session = proactiveCurrent;
  const epoch = ++chatRevision;
  const requestStamp = stamp;
  const isVisible = () => area === 'proactive' && current === session && chatRevision === epoch;
  setBusy('proactive', true);
  const prompt = text || '继续聊聊';
  session.draft = session.notice = '';
  session.messages.push({role:'user', content:prompt, pending:true,started:performance.now()});
  if (isVisible()) {
    editor.readOnly = true;
    $('#sendButton').disabled = true;
    editor.value = '';
    render();
    scrollToLatest();
  }
  try {
    const response = await fetch(`/proactive-session/${session.id}/send`, {method:'POST', headers:{'X-Preview':key,'X-Session':requestStamp,'Origin':location.origin,'Content-Type':'application/json'}, body:JSON.stringify({prompt})});
    if (!response.ok) throw Error();
    const data = await response.json();
    session.messages = data.messages || session.messages.filter(item => !item.pending);
    session.unread = false;
    // Promotion is tied to a confirmed conversation, never to opening a row.
    proactivePinnedId = session.id;
    if (!isVisible()) session.scroll = null;
    navigate();
    if (isVisible()) $('#notice').textContent = data.tokens ? `本轮 ${data.tokens.toLocaleString()} Token` : '';
  } catch {
    session.messages = session.messages.filter(item => !item.pending);
    session.notice = '消息暂时未确认送达，草稿已保留。';
    if (isVisible()) {
      editor.value = [prompt, editor.value].filter(Boolean).join('\n');
      $('#notice').textContent = '消息暂时未确认送达，草稿已保留。';
    } else {
      session.draft = [prompt, session.draft || ''].filter(Boolean).join('\n');
    }
  } finally {
    setBusy('proactive', false);
    if (isVisible()) {
      const follow=feed.scrollHeight-feed.scrollTop-feed.clientHeight<60;
      editor.readOnly = false;
      renderAttachments();
      render();
      if(follow)scrollToLatest();else jumpLatest.hidden=false;
      if(!document.querySelector('dialog[open]')&&[editor,document.body].includes(document.activeElement))editor.focus({preventScroll:true});
    }
  }
}
function send() {
  if (modelSaving) return;
  if(requirementTarget){requirementTarget.submit();return;}
  clearPrediction();
  const text = editor.value.trim();
  const skill=area==='daily'&&skillDrafts.get(current.id);
  const selected=skill&&text.split(/\s/,1)[0]===`$${skill.name}`;
  if(selected&&(!/^\S+\s+\S/.test(text)||attachments.some(item=>item.kind!=='file'))){
    $('#notice').textContent=attachments.some(item=>item.kind!=='file')?'引用 Skill 时请附加文档，不要附加图片。':'请填写任务说明。';return;
  }
  if(desktop&&/^\/[a-z]+$/i.test(text)){
    const command=commandItems().find(([name])=>`/${name}`===text);
    if(command){editor.value='';editor.dispatchEvent(new Event('input'));command[2]();return;}
  }
  if (area === 'work' && acceptingQueue && text && !attachments.length) {
    outbox.push(text); editor.value=''; showQueue(); return;
  }
  if ((!text && !attachments.length) || busy || $('#sendButton').disabled || attachmentBusy) return;
  if (live && area === 'proactive') { if (attachments.length) { $('#notice').textContent = '主动聊天不发送工作材料。'; return; } sendProactive(text); return; }
  if (live && area === 'work') {
    const workImages = attachments.splice(0).map(item => ({...item}));
    if (workImages.length) submitMaterialTask(text || '请处理这些材料。', workImages);
    else submitWorkProgressDialogue(text);
    return;
  }
  const sentImages = attachments.splice(0).map(item => ({...item}));
  // Failed requests cannot reuse their idempotency key. A retry is a new
  // admission with the same visible draft, so the Runtime can execute it
  // without colliding with the failed ledger row.
  const requestId = crypto.randomUUID();
  const imageCount = sentImages.filter(item => item.kind === 'image').length;
  const referenceNames = sentImages.filter(item => item.kind === 'file').map(item=>item.name);
  current.messages.push({role:'user',content:text || '请看看这些材料。',image_count:imageCount || undefined,reference_names:referenceNames,pending:live,started:performance.now()});
  editor.value = '';
  if (live) {
    current.draft = '';
    drafts.delete(current.id);
    saveDesktop(true);
  }
  renderAttachments();
  render();
  scrollToLatest();
  jumpLatest.hidden = true;
  editor.focus();
  if (live) {
    closeSuggestions();skillDrafts.delete(current.id);
    sync(text || '请看看这些材料。', null, sentImages, requestId,selected?skill.version:null);
  }
}
$('#sendButton').onclick = send;
$('#stopButton').onclick = stopCurrentChat;
layout('c');
setConnectionState(connectionState);
render();
bindPaneResizers();
let responsiveResizeTimer;
let responsiveResizeFrame = 0;
let lastResponsiveSize = '';
const observeWorkbenchResize = () => {
  clearTimeout(responsiveResizeTimer);
  responsiveResizeTimer = setTimeout(() => {
    cancelAnimationFrame(responsiveResizeFrame);
    responsiveResizeFrame = requestAnimationFrame(() => {
      const size = `${Math.round(workspace?.clientWidth || innerWidth)}x${Math.round(workspace?.clientHeight || innerHeight)}`;
      if (size === lastResponsiveSize) return;
      lastResponsiveSize = size;
      syncResponsiveLayout();
    });
  }, 80);
};
window.addEventListener('resize', observeWorkbenchResize);
if (desktop && 'ResizeObserver' in window && workspace) {
  const workbenchObserver = new ResizeObserver(observeWorkbenchResize);
  workbenchObserver.observe(workspace);
}
setNavigationToggle(innerWidth > 1020 && !document.body.classList.contains('hide-nav'));
if (desktop) {initWorkUI();show('工作环境',false);}

const states = {running:'正在处理',completed:'已完成',awaiting_user:'等待确认',pending:'排队中',scheduled:'等待开始',
  failed:'执行失败',paused:'已暂停',cancelled:'已取消',interrupted:'执行中断',
  blocked:'需要处理',succeeded:'已完成',skipped:'已跳过',iteration_limit:'已达到执行上限'};
function taskStage(task) {
  if (task.needs_attention) return '等待你的决定';
  if (task.status === 'running') return task.has_artifacts ? '整理结果' : '执行中';
  if (task.status === 'completed') return task.has_artifacts ? '结果待核对' : '整理执行记录';
  if (task.status === 'failed' || task.status === 'interrupted') return '需要查看原因';
  if (task.status === 'paused') return '等待继续';
  if (task.status === 'blocked') return '等待解除阻塞';
  if (task.status === 'scheduled') return '等待计划时间';
  return '等待开始';
}
function taskNextStep(task) {
  if (task.needs_attention) return '打开待我处理';
  if (task.status === 'completed') return task.has_artifacts ? '核对结果' : '查看记录';
  if (task.status === 'failed' || task.status === 'interrupted') return '查看失败说明';
  if (task.status === 'paused') return '确认后继续';
  if (task.status === 'blocked') return '处理阻塞事项';
  if (task.status === 'scheduled') return '等待自动开始';
  return '查看当前进度';
}
function taskBlocker(task) {
  if (task.recovery_message) return task.recovery_message;
  if (task.needs_attention) return '有一项决定需要你处理';
  if (task.status === 'failed' || task.status === 'interrupted') return '执行记录中有需要核对的情况';
  if (task.status === 'blocked') return '当前工作暂时无法继续';
  return '没有需要处理的阻塞';
}
function artifactListCard(parent, task, action) {
  const card = button(parent, '', action, 'result-card artifact-list-card');
  element(card, 'span', '文', 'file-icon');
  const copy = element(card, 'span');
  const title = element(copy, 'span', '', 'artifact-title');
  element(title, 'strong', task.title || '未命名结果');
  element(title, 'span', states[task.status] || '状态待核实');
  if (task.project_label) element(copy, 'span', `项目 · ${task.project_label}`, 'artifact-project');
  const meta = element(copy, 'span', '', 'artifact-meta');
  element(meta, 'span', '已有结果可查看');
  element(meta, 'span', '打开查看版本和发送状态');
  if (task.updated_at) element(meta, 'span', `最近更新 · ${shortTime(task.updated_at)}`);
  return card;
}
function approvalFacts(parent, item) {
  const facts = [];
  const targets = item.urls?.length ? item.urls.join('、') : item.url;
  if (targets) facts.push(['目标', targets]);
  if (item.scope) facts.push(['授权范围', item.scope]);
  if (item.expires_at) facts.push(['有效期', shortTime(item.expires_at)]);
  if (item.capability) facts.push(['能力', item.capability]);
  if (item.side_effect) facts.push(['外部影响', item.side_effect === 'none' ? '不会产生外部影响' : item.side_effect]);
  if (item.otherwise) facts.push(['暂不处理', item.otherwise]);
  if (!facts.length) return;
  const box = element(parent, 'div', '', 'approval-facts');
  for (const [label, value] of facts) {
    const row = element(box, 'div', '', 'approval-fact');
    element(row, 'span', label);
    element(row, 'span', value);
  }
}
function watchState(watch) {
  if (watch.reason) return {label:'检查受阻', detail:watch.reason, failed:true};
  if (!watch.last_check) return {label:'尚未检查', detail:'已安排跟进，等待第一次检查。', waiting:true};
  if (watch.last_check.type === 'project_schedule_skipped') return {label:'检查已跳过', detail:'这一轮没有执行，后续会按计划继续。', waiting:true};
  if (watch.last_check.type === 'project_watch_started') return {label:'最近检查完成', detail:'已完成最近一次项目检查。'};
  return {label:'状态待核实', detail:'最近一次检查记录需要进一步核对。', waiting:true};
}
function watchCard(parent, watch) {
  const state=watchState(watch);
  const card=element(parent,'section','','detail-card watch-card');
  const title=element(card,'div','','watch-state');
  element(title,'strong',watch.topic || `任务 ${watch.task_id}`); element(title,'span',state.label);
  element(card,'p',state.detail,'watch-detail');
  const meta=element(card,'div','','watch-meta');
  if (watch.last_check?.created_at) element(meta,'span',`最近检查 · ${shortTime(watch.last_check.created_at)}`);
  if (watch.due_at) element(meta,'span',`下次检查 · ${shortTime(watch.due_at)}`);
  return card;
}
function watchItem(parent, watch) {
  const state=watchState(watch);
  const item=element(parent,'div','','overview-item');
  element(item,'span','','status-dot'+(state.failed?' failed':state.waiting?' waiting':''));
  const copy=element(item,'span'); element(copy,'strong',watch.topic || `任务 ${watch.task_id}`); element(copy,'span',state.label);
  element(copy,'small',state.detail);
  if (watch.due_at) element(copy,'small',`下次检查 · ${shortTime(watch.due_at)}`);
  return item;
}
function activityCard(parent, task, action) {
  const item = interactive(parent, action, 'overview-item activity-card');
  const dot = element(item, 'span', '', 'status-dot');
  if (task.status === 'completed') dot.classList.add('done');
  if (['pending','scheduled','paused','blocked'].includes(task.status) || task.needs_attention) dot.classList.add('waiting');
  if (['failed','interrupted'].includes(task.status)) dot.classList.add('failed');
  const content = element(item, 'span');
  const head = element(content, 'span', '', 'activity-head');
  const copy = element(head, 'span');
  const title = element(copy, 'span', '', 'activity-title');
  element(title, 'strong', task.title || '未命名工作');
  element(title, 'span', states[task.status] || '状态待核实');
  if (task.project_label) element(copy, 'span', `项目 · ${task.project_label}`, 'activity-project');
  const summary = element(content, 'span', '', 'activity-summary');
  element(summary, 'strong', '下一步 · ');
  summary.append(taskNextStep(task));
  const footer = element(content, 'span', '', 'activity-footer');
  element(footer, 'span', task.has_artifacts ? '已有结果可查看' : '尚未生成结果');
  element(footer, 'span', task.needs_attention ? '需要你处理' : '打开任务详情查看依据');
  if (task.updated_at) element(footer, 'span', `发生时间 · ${shortTime(task.updated_at)}`);
  return item;
}
function goalCard(parent, task, action) {
  const item = interactive(parent, action, 'overview-item goal-card');
  const dot = element(item, 'span', '', 'status-dot');
  if (task.status === 'completed') dot.classList.add('done');
  if (['pending','scheduled','paused','blocked'].includes(task.status) || task.needs_attention) dot.classList.add('waiting');
  if (['failed','interrupted'].includes(task.status)) dot.classList.add('failed');
  const content = element(item, 'span');
  const head = element(content, 'span', '', 'goal-head');
  const copy = element(head, 'span');
  const title = element(copy, 'span', '', 'goal-title');
  element(title, 'strong', task.title || '未命名工作');
  element(title, 'span', states[task.status] || '状态待核实');
  if (task.project_label) element(copy, 'span', `项目 · ${task.project_label}`, 'goal-project');
  const grid = element(content, 'span', '', 'goal-grid');
  for (const [label, value, muted] of [['当前阶段', taskStage(task)], ['下一步', taskNextStep(task)], ['阻塞情况', taskBlocker(task), true], ['结果', task.has_artifacts ? '已有结果可查看' : '尚未生成结果', !task.has_artifacts]]) {
    const field = element(grid, 'span', '', `goal-field${muted ? ' muted' : ''}`);
    element(field, 'small', label);
    element(field, 'span', value);
  }
  if (task.updated_at) element(content, 'small', `最近更新 · ${shortTime(task.updated_at)}`);
  return item;
}
async function readActivity(path) {
  const response = await fetch('/activity'+path,{signal:AbortSignal.timeout(15000),headers:{'X-Preview':key}});
  if (!response.ok) throw Error();
  return response.json();
}
function activityFingerprintOf(data) {
  return JSON.stringify({
    tasks: (data.tasks || []).map(item => [item.id, item.status, item.updated_at, item.has_artifacts]),
    pending: (data.pending || []).map(item => [item.task_id, item.type, item.request_id, item.tool_record_id]),
    watches: (data.watches || []).map(item => [item.task_id, item.reason, item.last_check?.type, item.last_check?.created_at])
  });
}
async function pollProactiveSession() {
  if (!live || busy || area !== 'proactive' || !proactiveCurrent) return;
  const session = proactiveCurrent, revision = chatRevision;
  try {
    const response = await fetch(`/proactive-session/${session.id}`, {headers:{'X-Preview':key}, signal:AbortSignal.timeout(10000), cache:'no-store'});
    if (!response.ok) return;
    const data = await response.json();
    if (area !== 'proactive' || current !== session || revision !== chatRevision || busy) return;
    const incoming = data.messages || [];
    const previous = session.messages.at(-1)?.id;
    const latest = incoming.at(-1)?.id;
    if (String(previous ?? '') === String(latest ?? '') && incoming.length === session.messages.length) return;
    const following = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 60;
    session.messages = incoming;
    render();
    if (following) scrollToLatest();
    $('#notice').textContent = '主动聊天有新的消息。';
  } catch { /* 主动聊天刷新失败不打断当前输入，下一轮继续读取 */ }
}
async function pollConversation() {
  // 微信与桌面端共享同一 session。后台只读取当前会话，不自动切换
  // 到微信停留的旧 session，避免把别的会话消息混进当前上下文。
  if (!live || busy || !stamp || !current || current.work || area !== 'daily') return;
  const previousStamp = stamp;
  try {
    const response = await fetch('/chat', {
      signal:AbortSignal.timeout(10000), headers:{...historyHeaders,'X-History-Only':'1','X-Preview':key,'X-Session':stamp},
      cache:'no-store'
    });
    if (!response.ok) return;
    const data = await response.json();
    if (busy || area !== 'daily' || String(data.owner) !== String(current.id) || previousStamp !== stamp) return;
    const incoming = data.messages || [];
    const incomingLast = incoming.at(-1);
    if (!applyConversationPage(current,data)) return;
    const following = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 60;
    stamp = `${current.id}:${incomingLast?.id || 0}`;
    render();
    if (following) scrollToLatest();
    if(!following)jumpLatest.hidden=false;
    if(!desktop)$('#notice').textContent = incomingLast?.role === 'assistant' ? '收到新的回复。' : '收到新的消息。';
    await refreshNavigationSummary();
  } catch {
    // 主会话刷新是辅助链路，失败不打断输入；下一轮继续读取。
  }
}

async function pollActivity() {
  if (area==='proactive'||!live || busy || !stamp) return;
  const previousStamp = stamp;
  try {
    const data = await readActivity('');
    if(area==='proactive'||previousStamp!==stamp)return;
    const completed = (data.tasks || []).filter(item=>item.status==='completed' && lastActivityTasks.some(old=>old.id===item.id && old.status!=='completed'));
    lastActivityTasks = data.tasks || [];
    const sandbox=panel.querySelector('.environment-header-status');
    if (sandbox && area!=='proactive') updateSandbox(sandbox);
    await refreshNavigationSummary();
    let unreadChanged = false;
    try {
      const settings = await fetch('/settings',{headers:{'X-Preview':key}});
      if (settings.ok) {
        const state = await settings.json();
        const unread = Boolean(state.unread);
        unreadChanged = unread !== proactiveUnread;
        proactiveUnread = unread;
      }
    } catch { /* 主动消息状态失败时保留上一次可信状态 */ }
    const fingerprint = activityFingerprintOf(data);
    const pending = data.pending?.length || 0;
    if (!desktop && area !== 'proactive' && activityFingerprint !== null && fingerprint !== activityFingerprint) {
      $('#notice').textContent = pending ? `有新的后台变化，其中 ${pending} 项需要你处理。` : '后台有新的状态变化，打开「当前工作」查看。';
    }
    if (!desktop && area !== 'proactive' && completed.length && !busy) {
      const notice = $('#notice');
      notice.textContent = `${completed.length} 项工作已完成。`;
      button(notice,'查看结果',()=>{ setArea('work'); if (area==='work') openTask(completed[0]); });
    }
    activityFingerprint = fingerprint;
    if (livePendingCount !== pending || unreadChanged) {
      livePendingCount = pending;
      navigate();
    }
  } catch {
    if (busy || previousStamp !== stamp) return;
    try {
      const check = await fetch('/chat',{headers:{...historyHeaders,'X-Preview':key},signal:AbortSignal.timeout(5000)});
      if (check.ok || check.status === 409) return;
    } catch { /* 两个独立读取均失败 */ }
    if (area === 'daily' && !busy && previousStamp === stamp) requireRefresh(false,'暂时无法连接本机服务。可以继续写草稿，重新连接后再发送。');
  }
}
async function readSchedules(path='') {
  const response = await fetch('/schedules' + path, {headers:{'X-Preview':key}, cache:'no-store'});
  let data = {};
  try { data = await response.json(); } catch {}
  if (!response.ok) throw Error(data.error || '定时任务读取失败');
  if (path === '') return Array.isArray(data) ? data : (Array.isArray(data.schedules) ? data.schedules : []);
  return data;
}
function schedulePlanStatus(plan) {
  if (plan.state === 'paused') return ['已暂停', 'paused'];
  if (plan.state === 'cancelled') return ['已取消', 'unknown'];
  const latest = plan.latest?.status;
  if (latest === 'running') return ['执行中', 'running'];
  if (latest === 'failed' || latest === 'missed') return [latest === 'missed' ? '错过执行' : '最近失败', 'failed'];
  if (latest === 'pending') return ['等待执行', 'waiting'];
  if (!plan.due || plan.due >= plan.spec.expires) return ['已结束','completed'];
  return ['已启用', 'active'];
}
function scheduleFrequency(plan) {
  if (plan.spec?.daily_available) return '每天首次在线';
  const mode = plan.spec?.schedule_mode || 'interval';
  if (mode === 'daily') return `每天 ${plan.spec?.schedule_time || '未设置'}`;
  if (mode === 'monthly') return `每月 ${plan.spec.schedule_day} 日 ${plan.spec.schedule_time}`;
  if (mode === 'weekdays') return `周一至周五 ${plan.spec.schedule_time}`;
  if (mode === 'weekly') {
    const days = ['周一','周二','周三','周四','周五','周六','周日'];
    return `每${(plan.spec.schedule_weekdays || [plan.spec.schedule_weekday]).map(i=>days[i]).join('、')} ${plan.spec?.schedule_time || '未设置'}`;
  }
  const seconds = Number(plan.spec?.repeat_seconds || 0);
  if (!seconds) return '一次性任务';
  if (seconds % 604800 === 0) return `每隔 ${seconds / 86400} 天执行`;
  if (seconds % 86400 === 0) return `每隔 ${seconds / 86400} 天执行`;
  if (seconds % 3600 === 0) return `每隔 ${seconds / 3600} 小时执行`;
  return seconds % 60 ? `每隔 ${seconds} 秒执行` : `每隔 ${seconds / 60} 分钟执行`;
}
function schedulePlanNext(plan) {
  if (plan.state === 'paused') return '恢复后按计划执行';
  if (!plan.due || plan.due >= plan.spec?.expires || plan.state === 'cancelled') return '暂无下次执行';
  const zone = plan.spec?.timezone || 'Asia/Shanghai';
  return `下次执行：${scheduleDate(plan.due, zone).replace('T',' ')} · ${zone === 'Asia/Shanghai' ? '北京时间' : zone}`;
}
async function dismissSchedule(plan) {
  const origin=pageOverlay.firstElementChild;
  try {
    const response = await fetch(`/schedules/${plan.id}/hide`, {method:'POST', headers:{'X-Preview':key, 'Content-Type':'application/json'}, body:JSON.stringify({confirmed:true}), cache:'no-store'});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(data.error || '归档失败');
    if(origin?.isConnected)show('定时任务');
  } catch (error) {
    if(!origin?.isConnected)return;
    element(pageOverlay,'p',error.message || '归档失败，请稍后重试。','schedule-history-error');
  }
}
function scheduleDate(seconds, timeZone) {
  if (!seconds) return '';
  const parts = new Intl.DateTimeFormat('sv-SE', {timeZone, year:'numeric', month:'2-digit', day:'2-digit',
    hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'}).formatToParts(seconds * 1000);
  const p = Object.fromEntries(parts.map(({type,value}) => [type,value]));
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}${p.second === '00' ? '' : ':' + p.second}`;
}

async function writeSchedule(path, payload, method='POST') {
  const response = await fetch('/schedules' + path, {method, headers:{'X-Preview':key,'Content-Type':'application/json'},
    body:JSON.stringify(payload), cache:'no-store'});
  const result = await response.json();
  if (!response.ok) throw Error(result.error || '无法保存，请检查设置。');
  return result;
}

async function scheduleSettings(plan=null) {
  const spec = plan?.spec || {};
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai';
  const zone = spec.timezone || (plan ? 'Asia/Shanghai' : local);
  const mode = spec.daily_available ? 'online' : spec.schedule_mode || (plan ? (spec.repeat_seconds ? 'interval' : 'once') : 'daily');
  const anchor = scheduleDate(spec.start_at || plan?.due,zone);
  function today(tz) {
    try { return scheduleDate(Date.now()/1000,tz).slice(0,10); }
    catch { return ''; }
  }
  const page = element(pageOverlay, 'dialog', '', 'schedule-editor');
  page.onkeydown = event => event.stopPropagation();
  page.setAttribute('aria-label',plan ? '编辑任务' : '新建任务');
  page.onclose = () => page.remove();
  page.showModal();
  const header = element(page, 'header', '', 'schedule-page-header');
  const heading = plan ? '定时任务设置' : '新建定时任务';
  element(header, 'h3', heading);
  button(header, '×', () => page.close(), 'quiet-button').setAttribute('aria-label','关闭');
  const form = element(page, 'form', '', 'schedule-settings-form');
  form.inert = true;
  form.setAttribute('aria-label', heading);
  form.noValidate = true;
  const labels = {};
  function field(parent, name, label, value, {type='text', choices, required=true, min, max}={}) {
    const row = element(parent, 'div', '', 'schedule-setting-field');
    labels[name] = label;
    const caption = element(row, 'label', label);
    caption.htmlFor = 'schedule-' + name;
    if (required) element(caption, 'span', ' *', 'schedule-star');
    const input = element(row, choices ? 'select' : type === 'textarea' ? 'textarea' : 'input');
    input.id = caption.htmlFor;
    input.name = name;
    input.required = required;
    if (choices) for (const [key,text] of choices) input.add(new Option(text,key));
    if (input.tagName === 'INPUT') input.type = type;
    if (type === 'datetime-local') input.step = '1';
    if (min != null) input.min = min;
    if (max != null) input.max = max;
    input.value = value ?? '';
    return input;
  }
  function duration(parent, name, label, seconds, units) {
    const size = units.find(([n]) => seconds % n === 0)?.[0] || 1;
    const amount = field(parent, name, label, seconds / size, {type:'number',min:1});
    const row = element(amount.parentNode,'div','','schedule-duration-row');
    row.append(amount);
    const unit = element(row,'select');
    unit.setAttribute('aria-label', label + '单位');
    for (const [n,text] of units) unit.add(new Option(text,n));
    unit.value = size;
    return () => Number(amount.value) * Number(unit.value);
  }
  const pair = parent => element(parent,'div','','schedule-pair');
  const modeControl = element(form,'div','','schedule-segments');
  modeControl.value = spec.job_mode === 'reminder' ? 'reminder' : 'answer';
  labels.job_mode = '任务类型';
  function toggle(parent,label,selected,action) {
    const item = button(parent,label,action);
    item.type = 'button'; item.setAttribute('aria-pressed',String(selected));
    return item;
  }
  for (const [value,label] of [['answer','执行任务'],['reminder','提醒我']]) {
    toggle(modeControl,label,modeControl.value === value,()=>{
      modeControl.value = value;
      for (const item of modeControl.children) item.setAttribute('aria-pressed',String(item.textContent === label));
      modeControl.dispatchEvent(new Event('change',{bubbles:true}));
    });
  }
  const title = field(form,'title','任务名称',spec.title);
  title.maxLength = 120;
  const objectiveInput = field(form,'objective','任务内容',spec.objective,{type:'textarea'});
  objectiveInput.maxLength = 4000;
  objectiveInput.oninput = () => {
    if (!plan && !touched.has(title)) title.value = Array.from(objectiveInput.value.trim().split(/[。！？，\n]/)[0]).slice(0,24).join('');
  };
  const rules = pair(form);
  const methods = [['once','仅一次'],['daily','每天'],['weekdays','周一至周五'],['weekly','每周'],['monthly','每月'],['interval','按间隔']];
  if (spec.daily_available) methods.push(['online','首次在线执行']);
  const method = field(rules,'schedule_mode','重复',mode,{choices:methods});
  const units = [[86400,'天'],[3600,'小时'],[60,'分钟'],[1,'秒']];
  const intervalUnits = [[604800,'周'],...units.slice(0,3)];
  if (spec.repeat_seconds % 60) intervalUnits.push([1,'秒']);
  const interval = duration(rules,'repeat_seconds','执行周期',spec.repeat_seconds || 86400,intervalUnits);
  labels.schedule_weekdays = '重复日期';
  const weekdays = element(rules,'div','','schedule-week');
  weekdays.setAttribute('role','group'); weekdays.setAttribute('aria-label','重复日期');
  const selectedDays = new Set(spec.schedule_weekdays || [spec.schedule_weekday ?? 0]);
  [...'一二三四五六日'].forEach((day,i)=>{
    const item = toggle(weekdays,day,selectedDays.has(i),()=>{
      if (selectedDays.has(i)) selectedDays.delete(i); else selectedDays.add(i);
      item.setAttribute('aria-pressed',String(selectedDays.has(i)));
      item.dispatchEvent(new Event('change',{bubbles:true}));
    });
    item.setAttribute('aria-label','星期'+day);
  });
  const monthDay = field(rules,'schedule_day','每月几号',spec.schedule_day || 1,{choices:Array.from({length:31},(_,i)=>[i+1,`${i+1} 日`])});
  const date = field(rules,'date','触发日期',anchor.slice(0,10),{type:'date'});
  const clock = element(rules,'div','','schedule-setting-field');
  const caption = element(clock,'span','触发时间');
  element(caption,'span',' *','schedule-star');
  const timeRow = element(clock,'div','','schedule-clock');
  const initialTime = spec.schedule_time || anchor.slice(11,16) || '09:00';
  function timePart(name, label, count, value) {
    const select = element(timeRow,'select');
    select.name = name; select.required = true;
    select.setAttribute('aria-label','触发时间 · ' + label);
    for (let i=0; i<count; i++) {
      const digits = String(i).padStart(2,'0');
      select.add(new Option(digits,digits));
    }
    select.value = value;
    return select;
  }
  const hour = timePart('hour','小时',24,initialTime.slice(0,2));
  element(timeRow,'span',':');
  const minute = timePart('minute','分钟',60,initialTime.slice(3));
  labels.schedule_time = labels.start_at = '触发时间';
  const preview = element(form,'output','','schedule-change-summary');
  const notifications = element(form,'div','','schedule-notifications');
  element(notifications,'strong','结果通知');
  element(notifications,'span','✓ Outpost');
  const label = element(notifications,'label');
  const wechat = element(label,'input'); wechat.type='checkbox';
  labels.wechat_generation = '微信通知';
  const advanced = element(form,'details','','schedule-advanced');
  element(advanced,'summary','高级设置');
  const limits = pair(advanced);
  const timezone = field(limits,'timezone','执行时区',zone);
  timezone.setAttribute('list','schedule-zones');
  const zones = element(form,'datalist'); zones.id = 'schedule-zones';
  for (const z of Intl.supportedValuesOf?.('timeZone') || [local,'Asia/Shanghai','UTC']) element(zones,'option').value = z;
  const source = field(limits,'source','资料来源','',{required:false,choices:[['','自动选择']]});
  const expires = field(limits,'expires','授权有效期至（电脑本地时间）',scheduleDate(spec.expires || Math.ceil(Date.now()/60000)*60 + 90*86400,local),{type:'datetime-local'});
  const windowSeconds = duration(limits,'window','补跑窗口',spec.window || 3600,units);
  const timeLimit = duration(limits,'time_limit','单次最长执行时间',spec.time_limit || 300,units);
  const model = field(limits,'model_alias','执行模型','',{choices:[['','默认模型']],required:false});
  const calls = field(limits,'model_calls','模型调用额度',spec.model_calls ?? 4,{type:'number',min:1,max:20});
  const tools = field(limits,'tool_calls','工具调用额度',spec.tool_calls ?? 0,{type:'number',min:0,max:40});
  const network = field(limits,'network','网络访问',String(Boolean(spec.network)),{choices:[['false','不允许'],['true','允许公开联网']]});
  const days = field(limits,'period_days','资料周期',spec.period_days || 7,{choices:[[1,'一天'],[7,'七天']]});
  const limit = field(limits,'limit','资料数量',spec.limit || 5,{type:'number',min:1,max:20});
  const wait = field(limits,'wait_seconds','资料等待时间（秒）',spec.wait_seconds || 0,{type:'number',min:0,max:3600});
  const changes = element(form,'div','','schedule-edits');
  const error = element(form,'div','','schedule-error'); error.setAttribute('role','alert');
  const actions = element(form,'div','','schedule-settings-actions');
  button(actions,'取消',()=>page.close()).type = 'button';
  const save = element(actions,'button',plan ? '保存设置' : '创建任务','primary');
  save.type = 'submit'; save.disabled = true;
  let options;
  try { options = await readSchedules('/options'); }
  catch (e) { form.inert = false; error.textContent = e.message; button(actions,'重试',()=>{page.close();scheduleSettings(plan);}).type='button'; return; }
  form.inert = false;
  if (!page.isConnected) return;
  function populate(input, items, selected) {
    if (selected && !items.some(([value]) => value === selected)) items.push([selected,selected]);
    for (const [value,label] of items) input.add(new Option(label,value));
    input.value = selected || '';
  }
  const connected = options.wechat_generation;
  wechat.checked = !!spec.wechat_generation && (!connected || connected === spec.wechat_generation);
  wechat.disabled = !connected && !wechat.checked;
  element(label,'span',connected ? '微信' : '微信 · 未连接');
  if (spec.wechat_generation && connected && !wechat.checked) element(notifications,'span','绑定已变更，请重新授权');
  populate(source,options.sources.map(s=>[s.key,s.label]),spec.source_auto ? '' : spec.source);
  populate(model,options.models.map(m=>[m,m]),spec.model?.alias);
  function visible(input, show) {
    const row = input.closest('.schedule-setting-field');
    row.hidden = !show;
    for (const control of row.querySelectorAll('input,select')) control.disabled = !show;
  }
  function configuration() {
    const once = method.value === 'once', online = method.value === 'online';
    const weekly = method.value === 'weekly', monthly = method.value === 'monthly';
    const byInterval = method.value === 'interval';
    visible(form.elements.repeat_seconds,byInterval);
    weekdays.hidden = !weekly; visible(monthDay,monthly); visible(hour,!online); visible(date,once || byInterval);
    if (byInterval && !date.value) date.value = today(timezone.value.trim() || zone);
    date.labels[0].firstChild.textContent = byInterval ? '起算日期' : '触发日期';
    visible(timezone,!online); visible(form.elements.window,!online);
    const task = modeControl.value !== 'reminder';
    objectiveInput.labels[0].firstChild.textContent = task ? '你希望 Outpost 做什么？' : '提醒内容';
    visible(form.elements.time_limit,task);
    const scripted = task && spec.skill?.script && objectiveInput.value.trim() === spec.objective;
    visible(source,task && !scripted);
    for (const input of [model,calls,tools,network]) visible(input,task && !scripted);
    const entry = task && !scripted && options.sources.find(s=>s.key === (source.value || (spec.source_auto && spec.source)));
    for (const input of [days,limit,wait]) visible(input,!!entry);
    const rule = online ? {} : {schedule_mode:method.value, timezone:timezone.value.trim()};
    const time = `${hour.value}:${minute.value}`;
    if (!once && !online && !byInterval) rule.schedule_time = time;
    if (weekly) rule.schedule_weekdays = [...selectedDays].sort();
    if (monthly) rule.schedule_day = Number(monthDay.value);
    if (once || byInterval) rule.start_at = `${date.value}T${time}`;
    if (byInterval) rule.repeat_seconds = interval();
    const fields = {title:title.value.trim(), objective:objectiveInput.value.trim(), job_mode:modeControl.value, wechat_generation:wechat.checked ? connected || spec.wechat_generation : null,
      window:online ? 86400 : windowSeconds(), time_limit:timeLimit(), expires:expires.value,
      model_calls:Number(calls.value), tool_calls:task && !scripted ? Number(tools.value) : 0,
      network:task && !scripted && network.value === 'true', model_alias:task && !scripted ? model.value : '',
      source:task && !scripted ? source.value || null : null};
    if (entry) Object.assign(fields,{period_days:Number(days.value),limit:Number(limit.value),wait_seconds:Number(wait.value)});
    return {rule,fields,entry};
  }
  const initial = configuration();
  const initialValues = {...initial.rule,...initial.fields};
  const touched = new Set();
  let upcoming=[], timer, sequence=0, pending=false, lastRule, next, saving=false;
  let creationKey = crypto.randomUUID();
  function validate() {
    const {rule,fields,entry} = configuration();
    const values = {...rule,...fields};
    const changed = Object.keys(values).filter(k => JSON.stringify(initialValues[k]) !== JSON.stringify(values[k]));
    changes.textContent = plan && changed.length ? '将修改：' + [...new Set(changed.map(k=>labels[k]))].join('、') : '';
    const invalid = [...form.elements].find(input=>input.willValidate && (!input.validity.valid || (input.required && !input.value.trim())));
    for (const hint of form.querySelectorAll('.schedule-field-error')) hint.remove();
    for (const input of form.querySelectorAll('[aria-invalid]')) {
      input.removeAttribute('aria-invalid'); input.removeAttribute('aria-describedby');
    }
    if (invalid && touched.has(invalid)) {
      invalid.setAttribute('aria-invalid','true');
      const hint = element(invalid.closest('.schedule-setting-field'),'span','请检查' + (labels[invalid.name] || '必填项'),'schedule-field-error');
      hint.id = invalid.id + '-error';
      invalid.setAttribute('aria-describedby',hint.id);
      if (advanced.contains(invalid)) advanced.open = true;
    }
    let message = '';
    if (fields.window < 60 || fields.window > 604800) message = '补跑窗口应为 1 分钟至 7 天';
    if (fields.time_limit < 30 || fields.time_limit > 3600) message = '执行时长应为 30 秒至 1 小时';
    if (fields.network && !fields.tool_calls) message = '联网任务至少需要 1 次工具调用额度';
    if (entry && fields.source && entry.network !== fields.network) message = '请在高级设置中核对资料来源所需的联网权限';
    if (entry && fields.wait_seconds >= fields.window) message = '资料等待时间须短于补跑窗口';
    if (rule.repeat_seconds != null && (rule.repeat_seconds < 60 || rule.repeat_seconds > 31*86400)) message = '间隔应为 1 分钟至 31 天';
    if (rule.schedule_weekdays?.length === 0) message = '请至少选择一个星期';
    const signature = JSON.stringify(rule);
    if (signature !== lastRule) {
      lastRule = signature; next = null; clearTimeout(timer);
      const version = ++sequence;
      pending = false;
      upcoming = [];
      if (method.value === 'online') next = plan.due;
      else if (rule.schedule_weekdays?.length !== 0 && [...rules.querySelectorAll('input,select')].every(i=>i.disabled || (i.validity.valid && i.value.trim()))) {
        pending = true;
        timer = setTimeout(async () => {
          try {
            const result = await writeSchedule('/preview',rule);
            if (version !== sequence || !page.isConnected) return;
            next = result.due; upcoming = result.upcoming; pending = false; validate();
          } catch (e) {
            if (version !== sequence || !page.isConnected) return;
            pending = false; preview.textContent = e.message; lastRule = null;
          }
        },180);
      }
    }
    if (next && Date.parse(fields.expires) <= next*1000) message = '请在高级设置中延长授权有效期，覆盖下一次执行。';
    if (next) {
      const tz = rule.timezone || zone;
      const when = scheduleDate(next,tz).slice(0,16).replace('T',' ');
      const rhythm = scheduleFrequency({spec:method.value === 'online' ? spec : rule});
      preview.replaceChildren();
      element(preview,'strong',`${rhythm} · ${tz === 'Asia/Shanghai' ? '北京时间' : tz}`);
      element(preview,'span',`下一次执行：${when}`);
      if (rule.schedule_day > 28) element(preview,'span','没有该日期的月份将跳过');
      const more = upcoming.slice(1).filter(t=>t*1000 < Date.parse(fields.expires));
      if (more.length) {
        const details = element(preview,'details');
        element(details,'summary','查看后续执行时间');
        for (const t of more) element(details,'div',scheduleDate(t,tz).slice(0,16).replace('T',' '));
      }
    } else preview.textContent = pending ? '正在计算下一次执行…' : '请补全执行规则';
    error.textContent = message;
    save.disabled = saving || !!invalid || !next || !!message || (plan && !changed.length);
    return {rule,fields,entry};
  }
  form.oninput = form.onchange = event => {
    touched.add(event.target);
    creationKey = crypto.randomUUID();
    validate();
  };
  form.addEventListener('focusout', event => {
    if (event.target.required) { touched.add(event.target); validate(); }
  });
  form.onsubmit = async event => {
    event.preventDefault();
    const {rule,fields} = validate();
    if (save.disabled) return;
    saving = save.disabled = true;
    const submittedKey = creationKey;
    try {
      const {model_alias,...payload} = fields;
      payload.expires = fields.expires === initial.fields.expires && spec.expires ? new Date(spec.expires*1000).toISOString() : new Date(fields.expires).toISOString();
      if (!plan || model_alias !== initial.fields.model_alias) payload.model_alias = model_alias || null;
      const confirm = [];
      const reselect = !plan || fields.job_mode !== (spec.job_mode === 'reminder' ? 'reminder' : 'answer') || fields.objective !== spec.objective || fields.source !== initial.fields.source;
      if (!reselect) {
        delete payload.source;
      } else if (fields.job_mode === 'reminder') {
        Object.assign(payload,{skill:null,processor:null,source:null,source_auto:false});
      } else {
        save.textContent = '正在确认执行方式…';
        const {choice} = await writeSchedule('/suggestions',{objective:fields.objective,source:fields.source});
        if (!page.isConnected || submittedKey !== creationKey) return;
        payload.skill = choice?.skill || null;
        payload.processor = choice?.processor || null;
        payload.source_auto = !fields.source;
        payload.source = fields.source || choice?.source || null;
        const selected = options.sources.find(s=>s.key === payload.source);
        if (selected?.collector && !payload.processor) throw Error('未找到可处理该来源的方式，请检查任务内容或改用自动选择。');
        if (selected?.network && !payload.network) {
          if (touched.has(network)) throw Error('此任务需要公开资料，与当前禁止联网的设置冲突。');
          payload.network = true;
          payload.tool_calls = Math.max(1,payload.tool_calls || 8);
        }
        if (choice && spec.skill?.version !== payload.skill.version) confirm.push(`按「${choice.title}」执行`);
        if (payload.processor && !spec.sampling) confirm.push('允许采集所选资料并在断网沙箱中处理');
      }
      if (reselect && spec.skill && spec.skill.version !== payload.skill?.version) confirm.push('替换原执行方式并清除本任务的脚本状态');
      if (payload.wechat_generation && (reselect || payload.wechat_generation !== spec.wechat_generation)) confirm.push('允许向当前绑定的微信发送提醒内容或执行结果摘要');
      if (plan && rule.schedule_mode !== mode && mode === 'interval') confirm.push('将按新的时间规则执行，不再按原间隔计算');
      if (payload.network && !spec.network) confirm.push(`允许公开联网，每次最多调用 ${payload.tool_calls} 次工具`);
      if (plan && Date.parse(payload.expires) > spec.expires*1000) confirm.push('延长授权至 ' + fields.expires.replace('T',' '));
      if (plan && fields.job_mode !== (spec.job_mode === 'reminder' ? 'reminder' : 'answer')) confirm.push('改为' + (modeControl.value !== 'reminder' ? '执行任务' : '提醒我'));
      if (plan) for (const k of ['window','time_limit','model_calls','tool_calls']) if (fields[k] > spec[k]) confirm.push(`${labels[k]}：${spec[k]} → ${fields[k]}`);
      if (submittedKey !== creationKey || !page.isConnected || (confirm.length && !window.confirm(confirm.join('\n') + '\n确认保存吗？'))) return;
      if (JSON.stringify(rule) !== JSON.stringify(initial.rule) || !plan || !plan.due) Object.assign(payload,rule);
      if (plan) payload.revision = plan.revision; else payload.creation_key = submittedKey;
      form.inert = true;
      await writeSchedule(plan ? '/' + plan.id : '',{...payload,confirmed:true},plan ? 'PATCH' : 'POST');
      if (page.isConnected) { page.close(); openSchedulePage(); }
    } catch (e) { error.textContent = e.message || '未能保存，请重试。'; }
    finally { form.inert = false; saving = false; save.textContent = plan ? '保存设置' : '创建任务'; save.disabled = false; }
  };
  validate();
}

function setWorkspacePage(name) {
  if(pageOverlay.leaveReader){panel.inert=false;pageOverlay.leaveReader();}
  drawer(false);
  pageOverlay.hidden=!name;
  pageOverlay.dataset.page=name;
  pageOverlay.setAttribute('aria-hidden',String(!name));
  pageOverlay.setAttribute('aria-label',name);
  pageOverlay.replaceChildren();pageOverlay.scrollTop=0;
  for(const node of [$('#mainContent'),$('#inspectorResizer'),panel])node.inert=Boolean(name);
  navigate();updateDesktopChrome();
}
function closeWorkspacePage() {
  setWorkspacePage('');
  editor.focus({preventScroll:true});
}
function openSettingsPage(focus) {
  setWorkspacePage('设置');
  const page=element(pageOverlay,'div','','schedule-page settings-page');
  const header=element(page,'header','','schedule-page-header');header.tabIndex=-1;
  element(header,'h3','设置');button(header,'返回对话',closeWorkspacePage);
  settingsPage(page);
  if(focus)header.focus({preventScroll:true});
}
async function openSchedulePage(focus=true,planId=null) {
  setWorkspacePage('定时任务');
  const loading = element(pageOverlay, 'p', '正在读取定时任务…', 'schedule-summary');
  loading.setAttribute('role', 'status');
  try {
    const plans = await readSchedules();
    if (!loading.isConnected) return;
    pageOverlay.replaceChildren();
    renderSchedulePage(pageOverlay, plans);
    const target=planId&&pageOverlay.querySelector(`[data-schedule-id="${planId}"]`);
    if(target){
      const group=target.closest('details');if(group)group.open=true;
      target.tabIndex=-1;target.focus({preventScroll:true});target.scrollIntoView({block:'center'});
    }else if (focus) pageOverlay.querySelector('.schedule-page-header')?.focus({preventScroll:true});
  } catch (error) {
    if (!loading.isConnected) return;
    pageOverlay.replaceChildren();
    const page = element(pageOverlay, 'div', '', 'schedule-page');
    const header = element(page, 'div', '', 'schedule-page-header');
    const copy = element(header, 'div');
    element(copy, 'h3', '定时任务');
    element(copy, 'p', '暂时无法读取定时任务。');
    button(header, '关闭', closeWorkspacePage, 'quiet-button');
    const errorBox = element(page, 'div', '', 'schedule-history-error');
    element(errorBox, 'div', error.message || '定时任务读取失败。');
    button(errorBox, '重试', () => openSchedulePage(focus), 'quiet-button');
  }
}
function scheduleCreatePrompt() {
  scheduleSettings();
}
function scheduleTitle(plan) { return plan.spec?.title || plan.spec?.text || '未命名定时任务'; }
const noticeLabels={pending:'待通知',queued:'正在通知',shown:'已提交通知',suppressed:'未弹窗',failed:'桌面通知失败',unknown:'通知结果未知',unavailable:'桌面通知不可用'};
const runLabels = {...states, partial:'部分完成', reminded:'已记录提醒', missed:'已错过'};
const deliveryLabels = {pending:'待发送',sending:'发送中',sent:'已发送',failed:'发送失败',unknown:'发送结果未知，请先核对微信',revoked:'授权已失效'};
function openReport(path,plan_id,due) {
  if (area === 'proactive') setArea('daily');
  if (area === 'proactive') return;
  workTab='定时';
  show('工作环境');
  if(panel.openIssue)panel.openIssue(plan_id,due,path);
  else panel.openDocument?.('artifacts/'+path,path.split('/').pop());
}
function renderScheduleCard(parent, plan, history) {
  const row = element(parent,'article','','schedule-card');row.dataset.scheduleId=plan.id;
  const main = element(row,'div','','schedule-row-main');
  element(main,'strong',scheduleTitle(plan));
  element(main,'span',scheduleFrequency(plan)+' · Outpost'+(plan.spec.wechat_generation ? '、微信' : ''),'schedule-frequency');
  element(main,'span',schedulePlanNext(plan),'schedule-meta');
  const [label,tone] = schedulePlanStatus(plan);
  const status = element(row,'div','',`schedule-row-status ${tone}`);
  element(status,'span','','schedule-status-dot'); element(status,'span',label);
  const bar = element(row,'div','','schedule-actions');
  const latest = plan.latest;
  if (latest?.reason) element(main,'span',scheduleReasonText(latest.reason),'schedule-meta');
  if (latest) {
    const message = ['unknown','failed','revoked'].includes(latest.wechat_status) ? ' · 微信'+deliveryLabels[latest.wechat_status] : '';
    element(bar,'span',`上次${runLabels[latest.status] || '状态待核对'}${message}`,'schedule-last');
    if (latest.has_files) button(bar,'查看结果',async event=>{
      const item = event.currentTarget;
      try {
        const data = await readSchedules('/history?plan_id='+plan.id);
        const result = data.runs.find(r=>r.due === latest.due)?.documents.markdown;
        if (result && item.isConnected) openReport(result,plan.id,latest.due); else history(plan.id);
      } catch { item.textContent='暂时无法读取，重试'; }
    });
  }
  if (plan.state==='active' && !['pending','running'].includes(latest?.status) && plan.spec.expires*1000>Date.now())
    button(bar,'立即运行',()=>scheduleAction(plan,'run'));
  if (plan.state!=='cancelled') button(bar,'编辑',()=>scheduleSettings(plan));
  button(bar,'执行记录',()=>history(plan.id));
  if (plan.state==='cancelled') button(bar,'从列表移除',()=>dismissSchedule(plan));
  else {
    if (tone!=='completed') button(bar,plan.state==='paused'?'恢复':'暂停',()=>scheduleAction(plan,plan.state==='paused'?'resume':'pause'));
    const more = element(bar,'details','','schedule-more');
    element(more,'summary','•••').setAttribute('aria-label','更多操作');
    button(more,'取消任务',()=>scheduleAction(plan,'cancel'),'danger-button');
    more.onkeydown = e=>{if(e.key==='Escape') more.open=false;};
    more.onfocusout = e=>{if(!more.contains(e.relatedTarget)) more.open=false;};
  }
}
function scheduleReasonText(reason) {
  const labels = {
    offline_occurrences_coalesced:'设备离线期间错过了部分执行时间',
    model_budget:'模型调用额度已用完',
    tool_budget_exhausted:'工具调用额度已用完',
    provider_timeout:'模型服务响应超时',
    provider_connection:'模型服务连接失败',
    permission_denied:'操作未获得授权',
    authorization_expired:'任务授权已过期', delayed:'提醒已延迟', waiting_for_source:'正在等待资料',
    waiting_for_budget:'等待自动调用额度', window_elapsed:'已过补跑时间',window_elapsed_waiting_for_budget:'补跑期间额度不足',
    script_failed:'脚本执行失败，请检查版本和沙箱',source_failed:'资料处理失败',source_unavailable:'资料来源不可用',
    skill_unavailable:'执行能力已变更，请核对授权',report_save_failed:'结果保存失败，请检查输出目录',
    time_limit_or_plan_revoked:'达到时限或计划已停用',interrupted:'执行中断，请先核对已有结果',
    plan_cancelled:'任务已取消',
  };
  return labels[reason] || '请打开执行详情核对原因';
}
function renderScheduleHistory(parent, plans, selected) {
  const bar = element(parent,'div','','schedule-actions');
  const filter = element(bar,'select'); filter.setAttribute('aria-label','按任务筛选');
  filter.add(new Option('全部任务',''));
  for(const plan of plans) filter.add(new Option(scheduleTitle(plan),plan.id));
  filter.value = selected || '';
  const status = element(bar,'select'); status.setAttribute('aria-label','按执行状态筛选');
  status.add(new Option('全部状态',''));
  for(const key of ['completed','partial','reminded','failed','missed','running','pending','cancelled']) status.add(new Option(runLabels[key],key));
  const range = element(bar,'select'); range.setAttribute('aria-label','按日期筛选');
  for(const n of [0,7,30,90]) range.add(new Option(n ? `最近 ${n} 天` : '全部日期',n));
  button(bar,'刷新',()=>load());
  const rows = element(parent,'div');
  let version=0;
  async function load(cursor) {
    const stamp=++version;
    if (!cursor) rows.replaceChildren();
    const info = element(rows,'p','正在读取执行记录…','schedule-summary');
    const params = new URLSearchParams();
    if (filter.value) params.set('plan_id',filter.value);
    if (status.value) params.set('status',status.value);
    if (+range.value) params.set('days',range.value);
    if (cursor) { params.set('before',cursor.due); params.set('cursor_id',cursor.plan_id); }
    try {
      const data = await readSchedules('/history?'+params);
      if (stamp!==version || !rows.isConnected) return;
      info.remove();
      if (!data.runs.length && !cursor) element(rows,'p','没有符合条件的执行记录。','schedule-summary');
      for(const run of data.runs) {
        const row = element(rows,'article','','schedule-card');
        const main = element(row,'div','','schedule-row-main');
        element(main,'strong',run.title);
        const duration = run.finished && run.started ? ` · 用时 ${Math.round(run.finished-run.started)} 秒` : '';
        element(main,'span',new Date(run.due*1000).toLocaleString()+duration,'schedule-meta');
        if (run.reminder || run.excerpt) element(main,'span',run.reminder || run.excerpt,'schedule-excerpt');
        if (run.reason) element(main,'span',scheduleReasonText(run.reason));
        const tone = ['failed','missed'].includes(run.status)?'failed':run.status==='completed'?'active':'';
        element(row,'span',runLabels[run.status] || '待核对',`schedule-row-status ${tone}`);
        const actions = element(row,'div','','schedule-actions');
        const local=run.delivery==='local'?(run.reminder||Object.keys(run.documents).length?'本机已保存':'原文件已移动或不可用'):null;
        const delivery=[local,noticeLabels[run.notice]].filter(Boolean).join(' · ');
        if(delivery)element(actions,'span',delivery,'schedule-last');
        if (deliveryLabels[run.wechat_status]) element(actions,'span','微信 · '+deliveryLabels[run.wechat_status]);
        if (run.wechat_status==='failed') button(actions,'重新发送',async e=>{
          const item=e.currentTarget;item.disabled=true;
          try { await writeSchedule(`/${run.plan_id}/retry`,{confirmed:true,due:run.due}); load(); }
          catch(error){item.disabled=false;item.textContent=error.message;}
        });
        for (const [type,path] of Object.entries(run.documents)) button(actions,type==='markdown'?'查看报告':type.toUpperCase(),()=>openReport(path,run.plan_id,run.due));
        if (run.task_id && run.session_id) button(actions,'打开执行会话',()=>{closeWorkspacePage();openTask({id:run.task_id,title:run.title});});
      }
      if (data.more) button(rows,'加载更多',e=>{e.currentTarget.remove();load(data.runs.at(-1));});
    } catch(error) { info.textContent=error.message;button(info,'重试',()=>{info.remove();load(cursor);}); }
  }
  filter.onchange=status.onchange=range.onchange=()=>load();load();
}
function renderSchedulePage(list, plans) {
  const schedules = plans;
  const page = element(list,'div','','schedule-page');
  const header = element(page,'header','','schedule-page-header');
  header.tabIndex=-1;
  element(header,'h3','定时任务');
  const actions = element(header,'div','','schedule-tools');
  button(actions,'返回对话',closeWorkspacePage);
  button(actions,'＋ 新建',scheduleCreatePrompt,'primary schedule-create');
  const tabs = element(page,'div','','schedule-tabs');
  const tasksTab = button(tabs,'任务列表',()=>openSchedulePage(),'schedule-tab');
  const historyTab = button(tabs,'执行记录',()=>history(),'schedule-tab');
  const content = element(page,'div','','schedule-page-content');
  function history(id) {
    tasksTab.setAttribute('aria-selected','false');historyTab.setAttribute('aria-selected','true');
    content.replaceChildren();renderScheduleHistory(content,schedules,id);
  }
  tasksTab.setAttribute('aria-selected','true');historyTab.setAttribute('aria-selected','false');
  if(!schedules.length) stateCard(content,'还没有定时任务','设置时间，让 Outpost 到时提醒你或完成工作。','新建定时任务',scheduleCreatePrompt);
  const groups = [[],[],[]];
  for(const p of schedules) groups[p.state==='cancelled' || schedulePlanStatus(p)[1]==='completed' ? 2 : p.state==='paused'?1:0].push(p);
  groups.forEach((items,index)=>{
    if(!items.length)return;
    const section = element(content,index?'details':'section','','schedule-group');
    element(section,index?'summary':'h4',['当前任务','已暂停','已结束'][index]+' · '+items.length,'schedule-section-label');
    for(const p of items) renderScheduleCard(section,p,history);
  });
}

async function scheduleAction(plan, action) {
  const labels = {pause: '暂停', resume: '恢复', cancel: '取消', run: '立即运行'};
  const label = labels[action] || '操作';
  const title = plan.spec?.title || plan.spec?.text || '定时任务';
  if (action === 'run' && !window.confirm(`立即运行“${title}”？将沿用原授权与额度，不改变下次执行时间。`)) return;
  if (action === 'cancel' && !window.confirm(`将取消“${title}”的未来调度，历史执行记录会保留。\n\n确认取消吗？`)) return;
  if (action !== 'cancel' && action !== 'run' && !window.confirm(`${label}“${title}”？`)) return;
  const origin=pageOverlay.firstElementChild;
  try {
    const response = await fetch(`/schedules/${plan.id}/${action}`, {
      method: 'POST', headers: {'X-Preview': key, 'Content-Type': 'application/json'},
      body: action === 'run' ? JSON.stringify({confirmed: true, request_key: crypto.randomUUID()}) : JSON.stringify({confirmed: true}),
      cache: 'no-store',
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(data.error || `${label}失败`);
    $('#notice').textContent = action === 'run' ? `已提交运行：${title}` : `${label}成功：${title}`;
    if(origin?.isConnected)show('定时任务');
  } catch (error) {
    if(!origin?.isConnected)return;
    element(pageOverlay.querySelector('.schedule-page-header') || pageOverlay,'span',error.message || `${label}失败，请稍后重试。`,'schedule-history-error');
  }
}
async function activity(name) {
  const list = element(panel,'section');
  element(list,'p', name === '定时任务' ? '正在读取定时任务…' : '正在核对记录…');
  try {
    if (name === '定时任务') {
      openSchedulePage();
      return;
    }
    const {tasks,pending,watches=[]} = await readActivity('');
    lastActivityTasks = tasks || [];
    if (!list.isConnected) return;
    list.replaceChildren();
    button(list,'刷新',()=>show(name));
    if (name==='待我处理') {
      if (!pending.length) stateCard(list,'现在没有需要你处理的事','新的授权、恢复或核对请求会出现在这里。');
      for (const item of pending) {
        const task = tasks.find(t=>t.id===item.task_id);
        const card = element(list,'section','','detail-card approval');
        element(card,'h3',task?.title || `任务 ${item.task_id}`);
        element(card,'strong',item.missing || item.reason || '有一项工作需要你核对');
        const request = item.tool ? `${item.tool}${item.query ? ` · 查询：${item.query}` : ''}${item.url ? ` · 地址：${item.url}` : ''}${item.need_content ? ' · 需要读取页面内容' : ''}` : item.side_effect ? '任务结果可能产生外部影响，请先核对记录。' : '';
        if (request) element(card,'p',request);
        approvalFacts(card, item);
        const impact = item.type==='runtime_web_approval' ? '只允许这一次联网请求，决定不会扩大其他任务的权限。' :
          item.type==='runtime_write_approval' ? '允许后可能覆盖已有文件，拒绝后会保留现有文件。' :
          item.type==='runtime_confirmation' ? '任务会等待你的核对结果，不会自动重放工具。' :
          item.otherwise ? `如果暂不处理：${item.otherwise}` : '';
        if (impact) element(card,'small',impact);
        const decision = element(card,'div','','button-row');
        if (item.type==='runtime_web_approval' && item.request_id && (item.url || item.query) && !item.urls && !item.need_content) { button(decision,'允许这次',()=>decisionAction(item,{kind:'web',approved:true}),'primary'); button(decision,'拒绝',()=>decisionAction(item,{kind:'web',approved:false}),'secondary'); }
        else if (item.type==='runtime_local_approval' && item.request_id && item.title) {
          element(card,'p',item.title);
          button(decision,'仅允许这次',()=>decisionAction(item,{kind:'local',approved:true}),'primary');
          button(decision,'拒绝',()=>decisionAction(item,{kind:'local',approved:false}),'secondary');
        } else if (item.type==='runtime_recovery') button(decision,'重新接管工作',()=>decisionAction(item,{kind:'recover'}),'secondary');
        else if (item.type==='runtime_confirmation' && item.tool_record_id) { button(decision,'成功',()=>decisionAction(item,{kind:'confirmation',resolution:'succeeded'}),'primary'); button(decision,'失败',()=>decisionAction(item,{kind:'confirmation',resolution:'failed'}),'secondary'); }
        else if (item.type==='runtime_write_approval' && item.tool_record_id) {
          button(decision,'保留原文件',()=>decisionAction(item,{kind:'reject-write'}),'secondary');
          button(decision,'核对覆盖内容',async()=>{
            const response=await fetch(`/activity/${item.task_id}`,{headers:{'X-Preview':key}});
            const detail=response.ok ? await response.json() : {};
            const proposal=detail.pending_write_approval;
            if (!proposal || proposal.tool_record_id!==item.tool_record_id) { $('#notice').textContent='覆盖内容已变化，请重新打开待我处理。'; return; }
            element(card,'p',proposal.path); element(card,'pre',proposal.diff);
            button(card,'确认覆盖这个文件',()=>decisionAction(item,{kind:'write'}),'secondary');
          });
        }
        const owned=workStore.tasks.get(item.task_id);
        if(item.type==='runtime_initial_authorization'&&owned?.initial_authorization?.tool_record_id===item.tool_record_id)initialDecision(card,owned);
        if (task) button(card,'查看任务',()=>detail(task));
      }
      if (pending.length) element(list,'p','提交时会再次核对工作状态和授权范围。');
      return;
    }
    const rows = tasks.filter(task=>name!=='产物'||task.has_artifacts);
    if (name==='后台任务' && watches.length) {
      element(list,'h3','项目跟进');
      for (const watch of watches) watchCard(list, watch);
    }
    if (name==='工作总览') {
      const filters = element(list,'div','','work-filters');
      const work = element(list,'div','','overview-list');
      const groups = [['全部',null],['进行中',['running']],['等待中',['pending','scheduled','awaiting_user','blocked','paused']],['已完成',['completed','succeeded']]];
      function selectGroup(label, statuses) {
        for (const choice of filters.children) choice.setAttribute('aria-pressed',String(choice.textContent===label));
        work.replaceChildren();
        const items = statuses ? tasks.filter(t=>statuses.includes(t.status)) : tasks;
        if (!items.length) element(work,'p', tasks.length ? `没有符合「${label}」的工作。` : '当前还没有工作。可以直接在工作进展里交代要求。','empty-note');
        for (const task of items) goalCard(work,task,()=>detail(task));
      }
      for (const [label,statuses] of groups) button(filters,label,()=>selectGroup(label,statuses));
      selectGroup('全部',null);
      if (watches.length) element(list,'h3','项目跟进');
      for (const watch of watches) watchCard(list,watch);
      if (pending.length) button(list,`打开待我处理（${pending.length}）`,()=>show('待我处理'),'primary');
      return;
    }
    if (name==='活动') {
      element(list,'p','这里显示后台工作的当前状态和项目跟进，不会把模型内部思考展示出来。');
      const activityList=element(list,'div','','overview-list');
      const items=[...tasks].sort((a,b)=>a.id-b.id).reverse();
      if (!items.length && !watches.length) stateCard(activityList,'暂时没有新的活动','后台任务或项目跟进有变化后，会显示在这里。');
      for (const task of items) activityCard(activityList, task, ()=>detail(task));
      for (const watch of watches) watchItem(activityList, watch);
      return;
    }
    if (!rows.length && !(name==='后台任务' && watches.length)) {
      stateCard(list, name==='产物' ? '还没有工作成果' : '这里还没有后台任务',
        name==='产物' ? '任务完成并生成结果后，工作成果会保存在这里。' : '在输入框写下完整要求，再点「交给后台」即可单独执行。');
    }
    for (const task of rows) {
      if (name === '产物') artifactListCard(list, task, ()=>detail(task));
      else {
        const card = button(list,'',()=>detail(task),'result-card');
        element(card,'strong',task.title);
        element(card,'span',states[task.status] || '状态待核实','meta');
      }
    }
  } catch {
    list.replaceChildren();
    stateCard(list,'暂时无法读取任务','本地服务或连接可能暂时不可用，已有记录不会因此丢失。','重新读取',()=>show(name),'error');
  }
}
async function detail(task) {
  const back = opened;
  panel.replaceChildren();
  const header = element(panel,'header');
  button(header,'‹ 返回列表',()=>show(back)).focus();
  button(header,'关闭',()=>show(''));
  element(panel,'h3',task.title);
  const controls = element(panel,'div','','button-row');
  const status = element(panel,'p','正在核对进度…');
  status.setAttribute('role','status');
  const body = element(panel,'section');
  const trace=element(panel,'details');
  element(trace,'summary','执行记录');
  const records=element(trace,'div');
  trace.ontoggle=()=>{ if (trace.open) taskRecords(records,task); };
  async function update() {
    if (!body.isConnected) return;
    try {
      const data = await readActivity('/'+task.id);
      if (!body.isConnected) return;
      status.textContent = (states[data.status] || '状态待核实')+(data.tokens ? ` · ${data.tokens} Token` : '');
      body.replaceChildren();
      taskControls(controls,task,data,update);
      if (data.resume?.total) {
        consoleLine(body,'已完成',`${data.resume.done || 0} / ${data.resume.total} 步`);
        if (data.resume.next) element(body,'p',`接下来：${data.resume.next}`);
      }
      deliveryHistory(body,data.deliveries);
      const guidance = {
        running: 'Outpost 正在处理这项工作，页面会保留当前进度。',
        pending: '任务已经记录，等待开始执行。',
        scheduled: '任务已经安排，等待到时间后开始执行。',
        paused: '任务已暂停。确认材料和权限后，可以继续执行。',
        blocked: '这项工作需要你处理一个阻塞事项，请先查看待我处理。',
        completed: data.files.length ? '结果已经生成。先核对内容，再决定接受、反馈或继续修改。' : '任务已完成，正在整理可查看的结果。',
        failed: '任务执行失败。先查看失败说明，再决定是否重新执行。',
        interrupted: '任务执行中断。先查看已保留的进度，再决定是否继续。',
        cancelled: '任务已取消，原始记录仍然保留。'
      }[data.status];
      if (guidance) {
        const next = element(body,'section','','detail-card next-step');
        element(next,'strong','下一步');
        element(next,'p',guidance);
      }
      if (data.failure_reason_text) {
        const failure = element(body,'section','','detail-card task-failure-reason');
        element(failure,'strong','失败原因');
        element(failure,'p',data.failure_reason_text);
        element(failure,'small','这是本轮执行记录中的可读说明，不是泛化的状态提示。');
      }
      if (data.issue) {
        const issue = element(body,'section','','detail-card');
        element(issue,'strong',data.status==='completed'?'需要核对结果':'发生了需要处理的情况');
        element(issue,'p',data.issue);
        if (data.status==='completed') element(issue,'small','任务结果保留在产物和交付记录中，请以记录为准。');
      }
      const service = element(body,'details');
      element(service,'summary','执行环境与权限');
      element(service,'p',`${data.service?.name || '当前模型'}${data.service?.version && data.service.version !== data.service.name ? ` · ${data.service.version}` : ''}`);
      const shared = data.sharing || {};
      element(service,'small',shared.project_label ? `工作项目：${shared.project_label}` : '未绑定工作项目');
      if (shared.references?.length) element(service,'p',`引用材料：${shared.references.length} 项`);
      const perms = data.permissions || {};
      if (perms.capabilities?.length) element(service,'small',`已授权能力：${perms.capabilities.join('、')}`);
      else element(service,'small','本次没有额外工具授权');
      if (data.activity?.length) {
        const timeline = element(body,'details'); timeline.open = data.status==='running';
        element(timeline,'summary','活动记录');
        for (const event of data.activity) {
          const row = element(timeline,'p','', 'activity-line');
          element(row,'strong',event.title); element(row,'span',` · ${event.outcome}`);
          element(row,'small',event.created_at || '');
        }
      }
      const steps = element(body,'details');
      steps.hidden = !data.steps.length;
      steps.open = data.status==='running';
      element(steps,'summary',`执行步骤（${data.steps.length}）`);
      for (const step of data.steps) element(steps,'p',`${step.title || '执行任务'} · ${states[step.status] || '待核实'}`);
      if (!data.actions?.includes('recover') && ['running','scheduled','pending'].includes(data.status)) {
        setTimeout(update,1800);
        return;
      }
      if (!data.files.length) element(body,'p','暂时没有可预览的文字结果。');
      for (const file of data.files.reverse()) {
        const card = element(body,'section','','detail-card');
        element(card,'strong',`${file.name} · 第 ${file.version} 版`);
        const accepted=element(card,'p',file.accepted?'已接受':'未接受');
        if (file.file_url) {
          const fileActions = element(card,'div','','button-row artifact-file-actions');
          const disk = element(card,'div','','message-text');
          const openFile = async (download=false) => {
            if (!download && disk.dataset.open === 'true') {
              disk.replaceChildren();
              disk.dataset.open = 'false';
              view.textContent = viewLabel;
              return;
            }
            view.disabled = save.disabled = true;
            disk.textContent = download ? '' : '正在读取…';
            disk.dataset.open = 'false';
            view.textContent = viewLabel;
            try {
              const response = await fetch(file.file_url + (download ? '?download=1' : ''), {
                headers:{'X-Preview':key,'X-Session':stamp}, cache:'no-store', signal:AbortSignal.timeout(15000)
              });
              if (!response.ok) {
                const data = await response.json().catch(()=>({}));
                disk.textContent = data.error || '文件无法打开，请核对文件位置和版本。';
                return;
              }
              if (download) {
                const objectUrl = URL.createObjectURL(await response.blob());
                const link = document.createElement('a');
                link.href = objectUrl; link.download = file.name || 'Outpost产物';
                document.body.append(link); link.click(); link.remove();
                setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
              } else {
                disk.textContent = (await response.text()) || '文件为空';
                disk.dataset.open = 'true';
                view.textContent = '收起文件';
              }
            } catch {
              disk.textContent = '文件暂时无法读取，请重试。';
            } finally { view.disabled = save.disabled = false; }
          };
          const viewLabel = file.published ? '预览已保存文件' : '预览任务快照';
          const view = button(fileActions,viewLabel,()=>openFile(false),'secondary');
          const save = button(fileActions,file.published ? '另存为…' : '下载快照',()=>openFile(true),'quiet-button');
        }
        const delivery = element(card,'div','','delivery-state');
        element(delivery,'strong','保存与发送');
        if (!file.delivery?.some(item=>item.channel!=='local')) element(delivery,'small','暂无外发记录');
        for (const item of file.delivery || []) {
          const row = element(delivery,'div','','delivery-row');
          element(row,'span',item.channel_text || item.channel || '渠道');
          const state = element(row,'span',item.channel==='local' && item.status==='sent' ? '已保存' : item.status_text || '状态待核实');
          if (item.status==='unknown' || item.status==='failed') state.classList.add('delivery-warning');
          if (item.target && item.channel!=='local') element(row,'small',`接收方 · ${item.target}`);
          if (item.location) {
            const location = element(row,'details');
            element(location,'summary','保存位置'); element(location,'small',item.location);
          }
        }
        if (!file.accepted) acceptResult(card,task,file,accepted);

        if (file.feedback?.length) {
          const notes=element(card,'details');
          element(notes,'summary',`查看 ${file.feedback.length} 条反馈`);
          for (const note of file.feedback) { const item=element(notes,'p','', 'feedback-note'); element(item,'span',note.text || note.content || '已记录反馈'); if (note.created_at) element(item,'small',note.created_at); }
        }
        const preview = element(card,'div','','message-text');
        const label = file.file_url ? '查看交付记录' : '查看正文';
        const open = button(card,label,async()=>{
          if (preview.textContent) {
            preview.hidden = !preview.hidden;
            open.textContent = preview.hidden ? label : '收起正文';
            return;
          }
          open.disabled = true;
          try {
            readReply(preview,(await readActivity(`/${task.id}/${file.id}`)).content || '正文为空');
            open.textContent = '收起正文';
          } catch {open.textContent='读取失败，重新读取'}
          finally {open.disabled=false}
        });
        accepted.after(preview,open);
        if (!file.file_url && file === data.files[0]) open.click();
        if (file.feedback_available !== false) artifactFeedback(card,task,file);
      }
      if (data.files.length) body.append(service,steps);
    } catch {status.textContent='暂时无法核对进度。'}

    button(body,'刷新进度',update);
  }
  update();
}
if (live) {
  loadWechatState();
  sync().finally(async()=>{ await loadProactiveSessions(); if (!window.webkit?.messageHandlers?.loadSession) await reconcileThreads(); window.webkit?.messageHandlers?.loadSession?.postMessage('ready'); await pollActivity(); if (initialTask) { const task = lastActivityTasks.find(item=>String(item.id)===initialTask); if (task) openTask(task); } });
  setInterval(()=>{pollActivity();if(desktop&&!document.hidden)refreshHealth();}, 12000);
  if(desktop)setInterval(refreshLibraryBadge, 45000);
  setInterval(loadWechatSessionSnapshot, 12000);
  setInterval(pollConversation, 1500);
  setInterval(pollProactiveSession, 1500);
}

function artifactFeedback(card, task, file) {
  const box = element(card,'div','','artifact-feedback');
  const input = element(box,'textarea');
  input.rows = 2;
  input.placeholder = `对第 ${file.version} 版有什么修改意见？`;
  input.setAttribute('aria-label','产物反馈');
  const actions = element(box,'div','','button-row');
  const record = button(actions,'提交反馈',()=>save(false));
  const revise = button(actions,`基于第 ${file.version} 版修改`,()=>save(true),'secondary');
  revise.hidden = !!file.file_url;
  const options = element(box,'details');
  element(options,'summary','想调整详略？');
  const choices = ['先说结论，保留必要依据','展开说明，补充推导过程'];
  let selected = false;
  for (const choice of choices) button(options,choice,()=>{
    if (input.value.trim() && !selected) { note.textContent='已保留你的文字。清空后可以改选其他做法。'; input.focus(); return; }
    input.value=choice; selected=true; input.focus();
  });
  button(options,'都不是，我自己写',()=>{if (selected) input.value=''; selected=false; input.focus()});
  input.oninput=()=>{selected=false};
  const note=element(box,'p',file.file_url?'反馈只记录意见。':'反馈只记录意见。修改会保留原稿。','memory-note');
  note.setAttribute('role','status');
  async function save(edit) {
    const text=input.value.trim();
    if (!text) {note.textContent='先写下你的想法。'; input.focus(); return;}
    if (input.disabled) return;
    input.disabled=record.disabled=revise.disabled=true;
    options.hidden=true;
    note.textContent=edit?'正在提交修改要求…':'正在记录…';
    try {
      const payload={task_id:task.id,artifact_id:file.id,text};
      if (!edit && selected) payload.choices=choices;
      const response=await fetch(edit?'/artifact-revise':'/artifact-feedback',{
        method:'POST',headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin},body:JSON.stringify(payload)});
      if (!response.ok) throw Error();
      const receipt=await response.json();
      input.value=''; selected=false; options.open=false;
      if (edit) note.textContent='已开始修改，原稿会保留。可在「当前工作」查看进度。';
      else if (receipt.improvement?.route==='memory' && receipt.project_available)
        note.textContent='已记录。多项工作有相同反馈时，可到长期记忆确认是否沿用。';
      else if (receipt.improvement?.category==='investigate') note.textContent='已记录反复出现的问题，当前做法未变。';
      else note.textContent='已记录在这份结果下，长期偏好保持不变。';
    } catch {note.textContent='未能确认提交结果。请先重新查看任务，输入已保留。'}
    finally {options.hidden=false; input.disabled=record.disabled=revise.disabled=false;}
  }
}

function learningSummary(box, data) {
  if (data.suggestions?.length) {
    element(box,'h3','要沿用这些做法吗？');
    for (const item of data.suggestions) {
      const card=element(box,'section','','detail-card memory-card suggestion');
      element(card,'small',item.project || '当前项目');
      element(card,'strong',item.text);
      const source=element(card,'details');
      element(source,'summary',`来自 ${item.tasks.length} 项已接受的工作`);
      for (const id of item.tasks) {
        const task=lastActivityTasks.find(t=>t.id===id);
        if (task) button(source,`#${id} · ${task.title}`,()=>openTask(task));
        else element(source,'p',`任务 #${id}`);
      }
      element(card,'p','确认后只在这个项目使用。不会改变共享权限。','memory-note');
      const actions=element(card,'div','','button-row');
      button(actions,'仅此项目记住',()=>memoryAction(item.id,'confirm',card),'primary');
      button(actions,'不采用',()=>memoryAction(item.id,'dismiss',card));
    }
  }
  if (data.improvements?.length) {
    const timeline=element(box,'details','','improvements');
    element(timeline,'summary','最近的改进');
    for (const item of data.improvements) {
      const row=element(timeline,'p');element(row,'strong',item.label);element(row,'span',item.message);
    }
  }
}

const memoryKinds = {
  user: '用户信息', feedback: '反馈偏好', project: '项目决定', reference: '参考信息',
  preference: '稳定偏好', project_fact: '项目事实', temporary_constraint: '临时约束'
};
function memoryScope(scope) {
  if (!scope) return '范围待核实';
  return scope === 'global' ? '全局使用' : '限定范围';
}
function memoryExpiry(value) {
  return value ? shortTime(value) : '长期有效';
}
function panelSearch(host, label, initial = '', close = null) {
  const field = element(host, 'div', '', 'panel-search');
  field.setAttribute('role', 'search');
  navIcon(field, 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M15 15l6 6');
  const input = element(field, 'input');
  input.type = 'search';
  input.placeholder = label;
  input.setAttribute('aria-label', label);
  input.autocomplete = 'off';
  input.value = initial;
  function reset() {
    input.value = '';
    input.dispatchEvent(new Event('input', {bubbles: true}));
    input.focus();
  }
  const clear = button(field, '', reset, 'panel-search-clear');
  clear.type = 'button';
  clear.setAttribute('aria-label', '清除搜索');
  navIcon(clear, 'M6 6l12 12M18 6L6 18');
  field.onclick = event => { if (!clear.contains(event.target)) input.focus(); };
  field.onkeydown = event => {
    if (event.key !== 'Escape' || event.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    if (input.value) reset();
    else if (close) close();
    else input.blur();
  };
  return {field, input, reset};
}
function renderMemoryTab(tab, refresh) {
  const view = tab.view;
  view.replaceChildren();
  const box = element(view, 'section', '', 'memory-shelf');
  const {input: search} = panelSearch(box, `搜索${tab.name}`, tab.query);
  const summary = element(box, 'small', '', 'memory-search-summary');
  summary.setAttribute('role', 'status');
  const list = element(box, 'div');
  const draw = () => {
    list.replaceChildren();
    tab.query = search.value;
    const query = tab.query.trim().toLocaleLowerCase();
    const matches = tab.records.filter(item => item.text.toLocaleLowerCase().includes(query));
    summary.textContent = query ? `找到 ${matches.length} 条` : `已记住 ${matches.length} 条`;
    let groupName;
    for (const item of matches) {
      if(item.group&&groupName!==item.group){groupName=item.group;element(list,'h3',groupName);}
      const row = element(list, 'article', '', 'memory-line');
      element(row, 'div', item.text, 'memory-text');
      const expiry = item.expires_at ? ` · 有效至 ${memoryExpiry(item.expires_at)}` : '';
      element(row, 'small', [item.scope_label, shortTime(item.updated_at || item.created_at)].filter(Boolean).join(' · ') + expiry);
      const actions = element(row, 'div', '', 'memory-options');
      const toggle=open=>{
        actions.hidden=!open;more.setAttribute('aria-expanded',String(open));
        if(!open)return;
        const rect=more.getBoundingClientRect();
        const bounds=view.getBoundingClientRect();
        const above=rect.bottom+actions.offsetHeight>Math.min(innerHeight,bounds.bottom)&&rect.top-bounds.top>actions.offsetHeight;
        actions.style.top=`${more.offsetTop+(above?-actions.offsetHeight:more.offsetHeight)}px`;
        actions.querySelector('button').focus({preventScroll:true});
      };
      const more=button(row,'',()=>toggle(actions.hidden),'memory-more');
      more.innerHTML=moreIcon;more.setAttribute('aria-label','记忆操作');toggle(false);
      more.onmousedown=actions.onmousedown=e=>e.preventDefault();
      actions.onfocusout=e=>{if(!actions.contains(e.relatedTarget))toggle(false);};
      actions.onkeydown=e=>{if(e.key==='Escape'){e.stopPropagation();toggle(false);more.focus();}};
      const detail = element(row, 'div', '', 'memory-detail');
      const option = (name, run) => button(actions, name, () => {
        toggle(false);more.focus({preventScroll:true});
        detail.replaceChildren();
        run();
      });
      option('查看详情', () => {
        element(detail, 'div', `${memoryKinds[item.kind]} · ${item.scope_label} · ${memoryExpiry(item.expires_at)}`);
        if (item.created_at) element(detail, 'div', `记录时间：${new Date(item.created_at).toLocaleString('zh-CN')}`);
        if (item.tasks?.length) element(detail, 'div', `来源任务：${item.tasks.join('、')}`);
        button(detail, '收起', () => detail.replaceChildren());
      });
      const submit = (operation, text) => memoryAction(item.id, operation, row, {...item, text}, refresh);
      option('修改', () => {
        const input = element(detail, 'textarea');
        input.value = item.text;
        input.maxLength = 2000;
        input.setAttribute('aria-label', '修改记忆内容');
        button(detail, '保存', () => input.value.trim() && submit('correct', input.value.trim()), 'primary');
        button(detail, '取消', () => detail.replaceChildren());
        input.focus();
      });
      option('暂停使用', () => {
        if (confirm('暂停后，这条记忆将不再使用，也会从记忆库中移除。继续吗？')) submit('disable');
      });
      option('删除', () => submit('delete'));
    }
  };
  search.oninput = draw;
  draw();
}

async function memoryPage() {
  const box=element(panel,'section'); element(box,'p','正在读取已确认的记忆…');
  try {
    const response=await fetch('/memory',{headers:{'X-Preview':key}}); if(!response.ok) throw Error();
    const data=await response.json(); box.replaceChildren();
    learningSummary(box,data);
    element(box,'h3','已记住的内容');
    if(!data.items.length) stateCard(box,'还没有已确认的长期记忆','当你明确确认一项长期信息后，它会出现在这里。');
    for (const item of data.items) {
      const card=element(box,'section','','detail-card memory-card');
      element(card,'strong',item.text);
      const status=element(card,'div','','memory-status');
      element(status,'span',item.status==='confirmed'?'已确认':'状态待核实');
      if(item.tasks?.length) element(status,'span',`来自任务 #${item.tasks.join('、#')}`);
      element(status,'span',memoryKinds[item.kind] || item.kind || '类型待核实');
      const facts=element(card,'div','','memory-facts');
      for (const [label,value] of [['适用范围',item.project || memoryScope(item.scope)],['记录时间',item.created_at && shortTime(item.created_at)],['最近修改',item.updated_at && shortTime(item.updated_at)],['有效期',memoryExpiry(item.expires_at)]]) {
        if (!value) continue;
        const fact=element(facts,'div','','memory-fact'); element(fact,'small',label); element(fact,'span',value);
      }
      element(card,'p','修改会产生新的确认版本，历史会话和任务证据仍会保留。','memory-note');
      const editor=element(card,'div','','memory-editor'); editor.hidden=true;
      const input=element(editor,'input'); input.value=item.text; input.setAttribute('aria-label','修改记忆内容');
      button(editor,'保存修改',()=>memoryAction(item.id,'correct',card,{...item,text:input.value,expires_at:item.expires_at || null}),'primary');
      button(editor,'取消',()=>editor.hidden=true,'quiet-button');
      const actions=element(card,'div','','button-row');
      button(actions,'修改',()=>{editor.hidden=false;input.focus();input.select()},'secondary');
      button(actions,'暂停使用',()=>memoryAction(item.id,'disable',card),'secondary');
      button(actions,'删除',()=>memoryAction(item.id,'delete',card),'quiet-button');
    }
  } catch {
    box.replaceChildren();
    stateCard(box,'暂时无法读取长期记忆','本地服务或连接可能暂时不可用，原有记忆不会因此被删除。','重新读取',()=>show('长期记忆'),'error');
  }
}
async function memoryAction(id,operation,card,extra={},refresh=()=>show('长期记忆')) {
  if (operation==='delete' && !confirm('删除后将停止使用这条记忆，但历史会话仍会保留。继续吗？')) return;
  if (card.getAttribute('aria-busy')==='true') return;
  card.setAttribute('aria-busy','true');
  try {
    const response = await fetch('/memory/action', {
      method:'POST', headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin},
      body:JSON.stringify({id, operation, ...extra})
    });
    if (!response.ok) throw Error();
    card.replaceWith(element(document.createDocumentFragment(),'span','已更新'));
    await refresh();
  }
  catch {card.removeAttribute('aria-busy');element(card,'p','这条记录可能已变化，请重新打开长期记忆核对。').setAttribute('role','alert')}
}

async function decisionAction(item, extra) {
  const buttons=panel.querySelectorAll('button'); buttons.forEach(b=>b.disabled=true);
  try { const r=await fetch('/decision',{method:'POST',headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin},body:JSON.stringify({...extra,task_id:item.task_id,request_id:item.request_id,tool_record_id:item.tool_record_id})}); if(!r.ok) throw Error(); $('#notice').textContent='已提交，正在重新核对状态。'; show('待我处理'); }
  catch { $('#notice').textContent='这项处理状态待核实，请重新打开「待我处理」。'; buttons.forEach(b=>b.disabled=false); }
}

async function lifecycle(task,kind) {
  const text=kind==='recover'?'确认从已保存的进度恢复任务吗？':kind==='cancel'?'停止后任务不会继续执行。确定停止吗？':kind==='retry'?'将按当前任务记录重新执行。确定继续吗？':kind==='pause'?'暂停后会保留当前进度。确定暂停吗？':'继续执行这项任务吗？';
  const owner=current;
  if (!confirm(text)) return;
  try { const r=await fetch('/decision',{method:'POST',headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin},body:JSON.stringify({kind,task_id:task.id})}); if(!r.ok) throw Error();
    if(current!==owner)return;
    if(desktop&&area==='daily')await workStore.refresh();
    else show('工作总览'); }
  catch { $('#notice').textContent='任务状态待核实，请重新打开任务详情。'; }
}

async function wechatRequest(path, method='GET', body) {
  const options = {method, headers:{'X-Preview':key, 'X-Session':stamp}};
  if (method !== 'GET') {
    options.headers.Origin = location.origin;
    options.headers['Content-Type'] = 'application/json';
    if (body !== undefined) options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let data = {};
  try { data = await response.json(); } catch {}
  if (!response.ok) throw Error(data.error || `微信服务返回 HTTP ${response.status}`);
  return data;
}
function renderWechatQr(parent, content) {
  if (!content) return;
  if (/^(data:image|blob:)/i.test(content)) {
    const image = element(parent, 'img', '', 'wechat-qr');
    image.src = content; image.alt = '微信绑定二维码';
  } else {
    element(parent, 'p', '二维码内容已生成，但当前桌面环境没有返回图片预览。可以复制下面内容交给支持二维码的工具。', 'memory-note');
    element(parent, 'code', content, 'wechat-code');
    button(parent, '复制二维码内容', async () => {
      try { await navigator.clipboard.writeText(content); $('#notice').textContent = '已复制二维码内容。'; }
      catch { $('#notice').textContent = '复制失败，请手动选择二维码内容。'; }
    }, 'secondary');
  }
}
async function startWechatBinding(box) {
  if (wechatBinding) return;
  wechatBinding = {cancelled:false};
  box.replaceChildren();
  element(box, 'p', '正在生成微信绑定二维码…');
  try {
    const start = await wechatRequest('/integrations/wechat/binding', 'POST');
    if (wechatBinding.cancelled) return;
    box.replaceChildren();
    const card = element(box, 'section', '', 'detail-card');
    element(card, 'strong', '用本人微信扫一扫');
    element(card, 'p', '扫码后按手机提示确认。二维码有效期约 5 分钟。');
    renderWechatQr(card, start.qr_content);
    const status = element(card, 'p', '等待扫码…', 'wechat-binding-status');
    const cancel = button(card, '取消绑定', () => { wechatBinding.cancelled = true; wechatBinding = null; wechatPage(box); }, 'secondary');
    let pin = null;
    while (wechatBinding && !wechatBinding.cancelled) {
      const result = await wechatRequest('/integrations/wechat/binding/poll', 'POST', {pin});
      if (!wechatBinding || wechatBinding.cancelled) return;
      if (result.status === 'need_verifycode') {
        const value = prompt('请输入微信显示的验证码');
        if (!value?.trim()) { wechatBinding.cancelled = true; break; }
        pin = value.trim(); status.textContent = '正在核对验证码…'; continue;
      }
      pin = null;
      if (result.status === 'wait') status.textContent = '等待扫码…';
      else if (result.status === 'scaned') status.textContent = '已扫码，等待手机确认…';
      else if (result.status === 'confirmed') {
        wechatBinding = null; $('#notice').textContent = '微信已连接。'; await loadWechatState(); wechatPage(box); return;
      } else {
        wechatBinding = null; status.textContent = result.status === 'expired' ? '二维码已过期，请重新生成。' : '本次绑定未完成。';
        cancel.textContent = '重新生成二维码'; cancel.onclick = () => startWechatBinding(box); return;
      }
    }
  } catch (error) {
    wechatBinding = null; box.replaceChildren(); stateCard(box, '暂时无法绑定微信', '二维码暂时没有生成，请稍后重新尝试。', '重新尝试', () => startWechatBinding(box), 'error');
  }
}
async function loadWechatSessionSnapshot() {
  if (!live || !wechatState?.bound) { wechatSessionSnapshot = null; updateDesktopChrome(); return null; }
  try {
    wechatSessionSnapshot = await wechatRequest('/integrations/wechat/sessions');
  } catch { wechatSessionSnapshot = null; }
  updateDesktopChrome();
  return wechatSessionSnapshot;
}
async function loadWechatState() {
  wechatStateError = false;
  try { wechatState = await wechatRequest('/integrations/wechat'); }
  catch { wechatState = null; wechatStateError = true; }
  await loadWechatSessionSnapshot();
  if (live) navigate();
  return wechatState;
}
async function wechatPage(existingBox = null) {
  const box = existingBox || element(panel, 'section');
  if (wechatBinding) { startWechatBinding(box); return; }
  element(box, 'p', '电脑和 CLI 共用同一微信连接。', 'inspector-intro');
  try {
    const state = await loadWechatState();
    box.replaceChildren();
    const statusCard = element(box, 'section', '', 'detail-card');
    const statusLine = element(statusCard, 'div', '', 'wechat-status');
    const unknown = !state && wechatStateError;
    element(statusLine, 'span', '', `status-dot${state?.bound ? '' : unknown ? ' stale' : ' waiting'}`);
    element(statusLine, 'strong', state?.bound ? '微信已连接' : unknown ? '暂时无法确认' : '微信未连接');
    element(statusCard, 'p', state?.summary || (state?.bound ? '微信消息可以正常收发。' : unknown ? '连接状态暂时无法读取，请稍后重试。' : '绑定后可以在微信中继续使用 Outpost。'));
    if (unknown) {
      button(statusCard, '重新检查', () => wechatPage(box), 'primary');
      return;
    }
    if (!state?.bound) {
      button(statusCard, '绑定微信', () => startWechatBinding(box), 'primary');
      return;
    }
    button(statusCard, '解绑微信', async () => {
      if (!confirm('解绑后，微信端将不能继续使用 Outpost。确定解绑吗？')) return;
      try {
        await wechatRequest('/integrations/wechat/binding', 'DELETE');
        $('#notice').textContent = '微信已解绑。';
        await loadWechatState();
        wechatPage(box);
      } catch {
        $('#notice').textContent = '解绑暂时没有完成，请稍后重试。';
      }
    }, 'secondary');
    const sessions = await loadWechatSessionSnapshot() || await wechatRequest('/integrations/wechat/sessions');
    const sessionCard = element(box, 'section', '', 'detail-card');
    element(sessionCard, 'strong', '微信可用会话');
    const rows = Array.isArray(sessions) ? sessions : (sessions.items || sessions.sessions || []);
    const currentSelection = Array.isArray(sessions) ? null : sessions.current_selection;
    if (!rows.length) element(sessionCard, 'p', '还没有共享会话。');
    for (const row of rows) {
      const title = row.title || row.name || `会话 #${row.id || row.session_id}`;
      const current = currentSelection && row.selection === currentSelection;
      element(sessionCard, 'p', `${title} · ${current ? '当前绑定' : row.shared === false ? '未共享' : '可用'}`);
    }
    if (currentSelection) element(sessionCard, 'small', `微信当前绑定：${sessions.current_title || '会话待核对'}`, 'environment-empty');
    if (state?.bound) button(sessionCard, '共享主会话', async () => { try { await wechatRequest('/integrations/wechat/sessions/main', 'POST'); $('#notice').textContent='主会话已共享。'; wechatPage(); } catch(error) { $('#notice').textContent=error.message; } }, 'secondary');
    const files = await wechatRequest('/integrations/wechat/files');
    const fileRows = Array.isArray(files) ? files : (files.items || files.requests || []);
    const fileCard = element(box, 'section', '', 'detail-card');
    element(fileCard, 'strong', '微信文件申请');
    if (!fileRows.length) element(fileCard, 'p', '目前没有待处理的文件申请。');
    for (const row of fileRows) {
      const item = element(fileCard, 'div', '', 'wechat-file-row');
      element(item, 'p', `#${row.input_id || row.id} · ${row.name || '未命名文件'}`);
      if (row.question) element(item, 'small', row.question);
      const actions = element(item, 'div', '', 'button-row');
      button(actions, '允许', async () => { try { await wechatRequest(`/integrations/wechat/files/${row.input_id || row.id}`, 'POST', {approved:true, digest:row.digest}); wechatPage(); } catch(error) { $('#notice').textContent=error.message; } }, 'secondary');
      button(actions, '拒绝', async () => { try { await wechatRequest(`/integrations/wechat/files/${row.input_id || row.id}`, 'POST', {approved:false}); wechatPage(); } catch(error) { $('#notice').textContent=error.message; } }, 'quiet-button');
    }
  } catch (error) {
    box.replaceChildren(); stateCard(box, '暂时无法读取微信状态', error.message || '本机服务暂时不可用。', '重新读取', () => show('微信连接'), 'error');
  }
}
function inboxPage() {
  const box=element(panel,'section','','inbox-materials');
  async function browse(path='inbox'){
    box.replaceChildren();element(box,'p','正在读取材料…');
    try{
      const {items}=await workspaceTree(path);
      if(!box.isConnected)return;
      box.replaceChildren();
      if(path!=='inbox')button(box,'‹ 上一级',()=>browse(path.slice(0,path.lastIndexOf('/'))),'result-link');
      if(!items.length)element(box,'p','这里还没有材料。');
      for(const item of items)button(box,item.name,()=>{
        if(item.kind==='directory')return browse(item.path);
        box.replaceChildren();button(box,'‹ 返回材料列表',()=>{panel.saveView?.();browse(path);},'result-link');
        const view=element(box,'div','','file-preview-tab-view');
        previewWorkspaceFile(item.path,item.name,view,{readOnly:true});
        panel.saveView=()=>{
          view.readController?.abort();
          if(view.dataset.previewObjectUrl)URL.revokeObjectURL(view.dataset.previewObjectUrl);
          panel.saveView=null;
        };
      },'library-file');
    }catch{box.replaceChildren();stateCard(box,'收件箱暂时无法读取','','重试',()=>browse(path),'error');}
  }
  browse();
}
const consoleSections = {system:'系统状态',recovery:'中断与恢复',budget:'模型与额度',connections:'外部连接',skills:'能力与版本',quality:'质量与反馈'};
function consoleLine(host,label,value) {
  const line=element(host,'div','','console-line');
  element(line,'span',label);
  element(line,'small',value ?? '待核对');
  return line;
}
async function editAutomaticBudget(host,budget) {
  const raw=prompt('每日自动调用上限（所有自动功能共享，不重置已使用次数）',budget.limit ?? '');
  if(raw===null)return;
  const value=Number(raw);
  if(!Number.isSafeInteger(value)||value<=0)return alert('请输入正整数。');
  try {
    await desktopRequest('/console/budget',{daily_model_limit:value});
    if(host.isConnected)show('设置');
  } catch {element(host,'p','未能确认额度，请刷新核对。');}
}
const channelNames={scheduler:'任务派发',calendar:'定时任务',companion:'主动聊天',memory:'记忆整理',
  'memory-maintenance':'记忆维护',backup:'本机备份','work-observer':'工作观察','desktop-notices':'桌面通知',
  'system-maintenance':'系统维护','wechat-typing':'微信输入状态','wechat-proactive':'微信主动消息',
  'wechat-poll':'微信接收','wechat-dispatch':'微信发送','wechat-documents':'微信文件处理'};
const channelStates={registered:'待启动',starting:'启动中',running:'运行中',waiting:'等待下次检查',paused:'已暂停',
  recovering:'恢复中',circuit_open:'等待重试',probing:'核对中',isolated:'已隔离',cancelling:'停止中',
  previously_interrupted:'上次中断',cancelled:'已取消',disabled:'未启用',stopped:'已停止'};
const restartingChannels=new Set();
let healthRequest;
async function refreshHealth() {
  const hosts=()=>[...document.querySelectorAll('[data-health]')].filter(node=>!node.closest('details:not([open])'));
  if(healthRequest||!hosts().length)return;
  healthRequest=desktopRequest('/runtime/background',null,AbortSignal.timeout(8000));
  try {
    const data=await healthRequest;
    for(const host of hosts())renderHealth(host,data);
  } catch {
    for(const host of hosts())if(host.dataset.health==='summary'){
      host.lastHealth=null;
      host.textContent='后台状态暂时无法核对，稍后自动刷新。';
    }
  } finally {healthRequest=null;}
}
function renderHealth(host,data) {
  const summary=host.dataset.health==='summary';
  const issues=data.issues||[];
  const signature=JSON.stringify([data.alive,data.summary,data.storage,issues]);
  let details=host.querySelector('details');
  if(host.lastHealth!==signature){
    host.lastHealth=signature;
    host.replaceChildren();
    if(summary){
      consoleLine(host,'后台服务',data.alive?data.summary:'待核对');
      consoleLine(host,'本机存储',({normal:'正常',warning:'空间偏低',maintenance:'备份空间不足',danger:'空间不足'})[data.storage]);
    }
    renderHealthIssues(host,issues);
    if(details)host.append(details);
  }
  if(!summary)return;
  if(!data.workers?.length){details?.remove();return;}
  if(!details){
    details=element(host,'details');
    element(details,'summary');
    element(details,'div');
  }
  details.firstElementChild.textContent=`后台运行详情 · ${data.workers.length} 项`;
  const rows=details.lastElementChild;
  rows.replaceChildren();
  for(const worker of data.workers){
    const result=worker.business||{};
    const info=[channelStates[worker.status]||'待核对'];
    if(result.queued)info.push(`排队 ${result.queued}`);
    if(result.overdue)info.push(`逾期 ${result.overdue}`);
    if(result.success_at)info.push('最近成功 '+shortTime(result.success_at));
    const failure=Math.max(result.failure_at||0,worker.last_failure_at||0);
    if(failure)info.push('最近异常 '+shortTime(failure));
    const delay=worker.retry_in??worker.next_check_in;
    if(delay!=null)info.push(`约 ${Math.ceil(delay)} 秒后${worker.retry_in!=null?'重试':'检查'}`);
    consoleLine(rows,channelNames[worker.name]||'后台服务',info.join(' · '));
  }
}
function renderHealthIssues(host,issues) {
  for(const issue of issues){
    const text=element(host,'p',`${channelNames[issue.name]||issue.title} · ${issue.message}${issue.suggestion}`);
    if(!issue.requires_action||!['paused','cancelled','previously_interrupted'].includes(issue.status)||!Object.hasOwn(channelNames,issue.name))continue;
    const action=button(text,'恢复服务',async()=>{
      if(restartingChannels.has(issue.name))return;
      restartingChannels.add(issue.name);action.disabled=true;
      try {
        await desktopRequest(`/runtime/background/${issue.name}/restart`,{},AbortSignal.timeout(8000));
      } catch {action.textContent='状态待核对';}
      finally {
        restartingChannels.delete(issue.name);
        action.disabled=false;
        if(healthRequest)await healthRequest.catch(()=>{});
        await refreshHealth();
      }
    });
    action.disabled=restartingChannels.has(issue.name);
  }
}
async function consoleSection(host,section) {
  host.replaceChildren();
  const content=element(host,'div','读取中…','console-content');
  const refresh=()=>consoleSection(host,section);
  try {
    const data=await desktopRequest('/console/'+section);
    content.replaceChildren();
    const line=(label,value)=>consoleLine(content,label,value);
    if (section==='system') {
      const health=element(content,'section','核对后台服务…','health-summary');
      health.dataset.health='summary';
      refreshHealth();
      line('沙箱',sandboxStates[data.sandbox]?.[0]);
      line('数据库',data.database==='readable'?'可读取':'待核对');
      line('自动备份',data.automatic==null?null:data.automatic?'已开启':'已关闭');
      if (data.backup) line('上次备份',shortTime(data.backup));
      if (data.failure) line('上次备份失败',shortTime(data.failure));
      line('配置模型数',data.models);
    } else if (section==='recovery') {
      if (!data.items.length) element(content,'p',data.summary);
      for (const item of data.items) {
        line(item.title,item.kind);
        element(content,'p',item.message);
        if (item.kind==='后台任务' && item.id) button(content,'核对任务',()=>detail(item));
        else if (item.kind==='定时任务') button(content,'查看执行历史',()=>openSchedulePage());
      }
    } else if (section==='budget') {
      line('今日自动调用',`${data.used} 次 / ${data.limit==null?'未设置额度':data.limit+' 次'}`);
      button(content,'调整每日上限',()=>editAutomaticBudget(content,data));
      const catalog=await desktopRequest('/conversation-models');
      line('默认模型',catalog.default);
      for (const item of catalog.models) line(item.model,item.available?'已配置':item.reason);
    } else if (section==='connections') {
      if (!data.tools.length && !data.servers.length) element(content,'p','还没有配置外部连接。');
      for (const tool of data.tools) line(tool.name,`${tool.tools.length} 项工具`);
      for (const server of data.servers) {
        const active=server.status==='active';
        line(server.name,active?'事件已授权':'已撤销');
        const events=data.events.filter(event=>event.server===server.name);
        if (events.length) line('最近事件',shortTime(events[0].created_at));
        line('近期待核对',events.filter(e=>['candidate','awaiting_approval'].includes(e.status)).length+' 项');
        if (active) button(content,'撤销事件授权',async()=>{
          if (!confirm(`撤销 ${server.name} 的事件授权并撤回未执行事件？不会卸载工具。`)) return;
          try { await desktopRequest('/console/revoke',{name:server.name}); refresh(); }
          catch { element(content,'p','未能确认撤销，请刷新核对。'); }
        });
      }
    } else if (section==='skills') {
      if (!data.length) element(content,'p','当前目录没有发现可用能力。');
      let group;
      for (const row of groupedSkills(data)) {
        if(group!==skillGroup(row))element(content,'h3',group=skillGroup(row));
        const version=String(row.version ?? '').replace(/^installed-([a-f0-9]{10}).+$/, '$1');
        const entry=line(row.name,[row.bound?'项目绑定':row.scope==='installed'?'已安装':'已发现', version && `版本 ${version}`].filter(Boolean).join(' · '));
        if (version) entry.title=String(row.version);
      }
    } else if (section==='quality') {
      for (const [type,label] of [['reply','回复'],['file','文件']]) {
        const stats=data.quality[type];
        if (stats) line(`近七天${label}审查`,`${stats.total} 次 · ${stats.revise} 次需修改`);
      }
      line('最近问题记录',`${data.cases.length} 条 · ${data.cases.filter(s=>s==='in_fix').length} 条修复中`);
      line('最近观察记录',`${data.feedback.length} 条`);
      button(content,'提交本机反馈',async()=>{
        const text=prompt('哪里不符合预期？仅记录在本机，不会自动修改程序。请勿填写敏感信息。')?.trim();
        if (!text) return;
        try { await desktopRequest('/console/feedback',{text,request_id:crypto.randomUUID()}); refresh(); }
        catch { element(content,'p','反馈未确认，请检查是否含有敏感信息或超过 1000 字。'); }
      });
    }
    button(content,'刷新',refresh);
  } catch { content.replaceChildren(); button(content,'暂时无法读取，点此重试',refresh); }
}
function consoleSettings(parent) {
  const list=element(parent,'section','','console-settings');
  for (const [key,label] of Object.entries(consoleSections)) {
    const section=element(list,'details');
    element(section,'summary',label);
    const host=element(section,'div');
    section.ontoggle=()=>{ if (section.open) consoleSection(host,key); };
  }
}
function companionReminderState(state) {
  if(!state.enabled)return {title:'主动聊天已关闭'};
  if(state.paused){
    const count=state.unanswered_count;
    const detail=state.pause_reason==='unanswered'
      ? `${count>1?`连续 ${count} 条主动消息未回复`:'上一条主动消息未回复'}。在主动聊天里回复一句，或手动恢复即可。`
      : '你已手动暂停，正常聊天不会自动恢复提醒。';
    return {title:'主动聊天已暂停',detail,resume:true};
  }
  if(state.quiet_until)return {title:'临时免打扰',detail:`${shortTime(state.quiet_until)} 后恢复检查。这段时间你仍可以主动聊天。`,resume:true};
  if(state.max_unanswered===0||state.daily_limit===0)return {title:'主动消息受限',
    detail:state.daily_limit===0?'每日主动检查上限为 0。':'连续未回复上限为 0，暂不发送主动消息。'};
  const budget=state.shared_budget;
  if(budget&&(budget.limit==null||budget.used>=budget.limit))return {title:'主动聊天等待额度',waiting:true,
    detail:budget.limit==null?'尚未设置每日自动调用额度，暂时不会主动发消息。':'今日自动调用额度已用完，调整额度后可继续检查。'};
  if(state.daily_limit>0&&state.generated_count>=state.daily_limit)return {title:'今天的主动检查已结束',detail:'明天再检查是否适合聊天。'};
  return {title:'主动聊天已开启',scheduled:true};
}
async function settingsPage(host) {
  const layout=desktop?element(host,'div','','settings-columns'):host;
  const general=desktop?element(layout,'section'):host;
  const reminders=desktop?element(layout,'section'):host;
  if(desktop){
    element(general,'h4','显示与交互');statusPreferences(general);
    element(general,'h4','系统与数据');
    element(reminders,'h4','消息与提醒');
    if(area==='daily')notificationPreferences(reminders);
  }
  consoleSettings(general);
  button(general,'已归档会话',()=>show('已归档'),'secondary');
  const box=element(reminders,'section');element(box,'p','正在读取设置…');
  try { const r=await fetch('/settings',{headers:{'X-Preview':key}}); if(!r.ok) throw Error(); const state=await r.json(); if(!box.isConnected)return; proactiveUnread=Boolean(state.unread); navigate(); box.replaceChildren();
    element(box,'p','主动聊天会在合适的时候发来轻松的话题，不必先发消息。工作通知不受这个开关影响。');
    const budget=state.shared_budget;
    const reminder=companionReminderState(state);
    const status=element(box,'section','','detail-card');
    element(status,'strong',reminder.title);
    if(reminder.detail)element(status,'small',reminder.detail);
    const actions=element(status,'div','','button-row');
    if(reminder.waiting&&desktop)button(actions,budget.limit==null?'设置每日额度':'调整每日额度',()=>editAutomaticBudget(status,budget),'secondary');
    button(actions,state.enabled?'关闭主动消息':'开启主动消息',()=>settingsAction(box,state.enabled?'off':'on'),'secondary');
    if(state.enabled)button(actions,reminder.resume?'恢复提醒':'暂时暂停',()=>settingsAction(box,reminder.resume?'resume':'pause'),'quiet-button');
    const schedule=element(box,'section','','detail-card'); element(schedule,'strong','检查节奏');
    if(state.min_idle_minutes>0)element(schedule,'p',`聊天后至少间隔 ${state.min_idle_minutes} 分钟再考虑主动开口。`);
    if(state.generation_status==='generating')element(schedule,'small','正在判断是否适合聊天');
    else if(reminder.scheduled)element(schedule,'small',state.earliest_check_at ? `最早检查时间：${shortTime(state.earliest_check_at)}` : '下次检查时间待核实');
    element(box,'p',state.unread?'有未读主动消息，请打开「主动聊天」查看。':'目前没有未读主动消息。');
    const links = element(box, 'div', '', 'button-row');
    button(links, '微信连接', () => show('微信连接'), 'secondary');
    button(links, '查看主动聊天', () => setArea('proactive'), 'quiet-button');
  } catch {
    box.replaceChildren();
    stateCard(box,'暂时无法读取设置','提醒状态还没有被核实，稍后可以重新读取。','重新读取',()=>show('设置'),'error');
  }
}
async function settingsAction(box,operation) {
  try { const r=await fetch('/settings/action',{method:'POST',headers:{'X-Preview':key,'X-Session':stamp,'Origin':location.origin},body:JSON.stringify({operation})}); if(!r.ok) throw Error(); if(box.isConnected)show('设置'); }
  catch {if(box.isConnected)element(box,'p','设置状态待核实，请重新打开设置。','schedule-history-error');}
}
