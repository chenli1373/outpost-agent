'use strict';
// Split only delimiters outside inline code. A malformed span remains readable text.
function markdownCells(source='') {
  const line=source.trim();
  if(!line.includes('|'))return [];
  const cells=[];let value='',ticks=0;
  for(let i=0;i<line.length;i++) {
    const c=line[i];
    if(c==='`') {
      let end=i+1;while(line[end]==='`')end++;
      if(!ticks||end-i===ticks)ticks=ticks?0:end-i;
      value+=line.slice(i,end);i=end-1;
    } else if(!ticks && c==='\\' && ['|','\\'].includes(line[i+1]))value+=line[++i];
    else if(c==='|'&&!ticks){if(i)cells.push(value.trim());value='';}
    else value+=c;
  }
  if(value||!line.endsWith('|'))cells.push(value.trim());
  return cells;
}
function safeMarkdownHref(value) {
  if(!/^https?:\/\//i.test(value)||/[\s\\\x00-\x1f]/.test(value))return '';
  try {const url=new URL(value);return url.username||url.password?'':url.href;}catch{return '';}
}
function formula(host,text) {
  const span=element(host,'span','','math-text');
  span.setAttribute('aria-label',text);
  for(const token of text.split(/([_^](?:\{[^{}]+\}|[\w])|\\(?:times|cdot|pm|leq|geq|pi|alpha|beta|sum|infty)\b)/)) {
    if(/^[_^](?:\{[^{}]+\}|[\w])$/.test(token))element(span,token[0]==='^'?'sup':'sub',token.slice(1).replace(/^\{|\}$/g,''));
    else span.append(({times:'×',cdot:'·',pm:'±',leq:'≤',geq:'≥',pi:'π',alpha:'α',beta:'β',sum:'∑',infty:'∞'})[token.startsWith('\\')?token.slice(1):'']||token);
  }
}
function inlineText(host,text) {
  const tokens=/`[^`\n]+`|\*\*[^*\n]+\*\*|~~[^~\n]+~~|!?\[[^\]\n]+\]\([^\s)]+\)|\$[^$\n]+\$/g;
  let offset=0;
  for(const m of text.matchAll(tokens)) {
    const token=m[0];host.append(text.slice(offset,m.index));offset=m.index+token.length;
    const link=token.match(/^(!?)\[([^\]]+)\]\((.+)\)$/);
    if(link) {
      const href=safeMarkdownHref(link[3]);
      if(!href){host.append(link[2]);continue;}
      const anchor=element(host,'a',link[1]?`图片链接 · ${link[2]}`:link[2]);
      anchor.href=href;anchor.title=href;anchor.target='_blank';anchor.rel='noopener noreferrer';
    } else if(token.startsWith('`'))element(host,'code',token.slice(1,-1));
    else if(token.startsWith('$'))formula(host,token.slice(1,-1));
    else element(host,token.startsWith('~')?'del':'strong',token.slice(2,-2));
  }
  host.append(text.slice(offset));
}
function codeBlock(host,source,language) {
  const wrap=element(host,'div','','snippet');
  const bar=element(wrap,'div',language||'代码','code-bar');copyText(bar,source,'复制代码');
  const pre=element(wrap,'pre');pre.tabIndex=0;
  if(!/^(?:js|javascript|ts|typescript|python|py|bash|sh|json|sql|diff)$/i.test(language)||source.length>60000){pre.textContent=source;return;}
  if(language==='diff') {
    for(const line of source.match(/[^\n]*\n|[^\n]+$/g)||[])element(pre,'span',line,line.startsWith('+')?'diff-add':line.startsWith('-')?'diff-cut':'');
    return;
  }
  for(const token of source.split(/(\b(?:function|var|let|const|async|await|class|if|else|for|in|def|from|import|return|while|select|where|try|except|true|false|null|none)\b)/ig).entries()) {
    if(token[0]%2)element(pre,'span',token[1],'code-word');else pre.append(token[1]);
  }
}
function dataChart(host,headers,rows) {
  if(rows.length<2||rows.length>100||!rows.every(r=>r[0]))return;
  const columns=headers.map((_,i)=>i).filter(i=>i>0 && rows.every(r=>/^[+-]?\d+(?:\.\d+)?%?$/.test(r[i])&&Number.isFinite(parseFloat(r[i]))&&r[i].endsWith('%')===rows[0][i].endsWith('%')));
  if(!columns.length)return;
  const view=element(host,'details','','data-chart');element(view,'summary','查看趋势图 · 数据来自上表');
  const select=element(view,'select');select.setAttribute('aria-label','指标');
  for(const i of columns)element(select,'option',headers[i]).value=i;
  const body=element(view,'div');
  const plot=()=>{
    const i=Number(select.value),values=rows.map(r=>parseFloat(r[i]));
    const low=Math.min(0,...values),high=Math.max(0,...values),range=high-low||1;
    body.replaceChildren();element(body,'small',`${headers[0]} · ${headers[i]}（按表格顺序）`);
    rows.forEach((r,j)=>{
      const line=element(body,'div','','data-chart-line');element(line,'span',r[0]);
      const track=element(line,'div');const bar=element(track,'span');
      bar.style.left=`${(Math.min(0,values[j])-low)*100/range}%`;bar.style.width=`${Math.abs(values[j])*100/range}%`;
      element(line,'strong',r[i]);
    });
  };
  select.onchange=plot;view.ontoggle=()=>{if(view.open)plot();};
}
function markdownTableAt(lines,i) {
  const headers=markdownCells(lines[i]);
  if(!headers.length)return null;
  const separators=markdownCells(lines[i+1]);
  if(headers.length!==separators.length||!separators.every(value=>/^:?-+:?$/.test(value)))return null;
  return {headers,separators};
}
function readReply(node,text) {
  const lines=String(text??'').replaceAll('\r\n','\n').split('\n');let group;
  for(let i=0;i<lines.length;i++) {
    const line=lines[i], fence=line.match(/^\s*(`{3,}|~{3,})\s*([\w.+-]*).*$/);
    if(fence) {
      group=null;const start=++i, close=new RegExp(`^\\s*${fence[1][0]}{${fence[1].length},}\\s*$`);
      while(i<lines.length&&!close.test(lines[i]))i++;
      codeBlock(node,lines.slice(start,i).join('\n'),fence[2]);continue;
    }
    const spec=markdownTableAt(lines,i);
    if(spec) {
      const {headers,separators}=spec;
      group=null;i++;
      const viewport=element(node,'div','','table-scroll');viewport.tabIndex=0;
      const table=element(viewport,'table'),head=element(table,'thead'),body=element(table,'tbody'),rows=[];
      const add=(parent,cells,tag)=>{
        const tr=element(parent,'tr');
        cells.forEach((value,k)=>{
          const cell=element(tr,tag),sep=separators[k];
          cell.style.textAlign=sep.endsWith(':')?(sep.startsWith(':')?'center':'right'):'left';inlineText(cell,value);
        });
      };
      add(head,headers,'th');
      while(i+1<lines.length) {
        const cells=markdownCells(lines[i+1]);if(cells.length!==headers.length)break;
        rows.push(cells);add(body,cells,'td');i++;
      }
      dataChart(node,headers,rows);continue;
    }
    const bullet=line.match(/^\s*([-*+]|\d{1,9}\.)\s+(.+)/);
    if(bullet){
      const kind=bullet[1].endsWith('.')?'ol':'ul';
      if(group?.localName!==kind) {
        group=element(node,kind);
        if(kind==='ol')group.start=Number(bullet[1].slice(0,-1));
      }
      inlineText(element(group,'li'),bullet[2]);continue;
    }
    if(!line.trim())continue;
    group=null;
    const title=line.match(/^(#{1,6})\s+(.+)/);
    if(title)inlineText(element(node,title[1].length>2?'h3':'h2'),title[2]);
    else if(/^>\s?/.test(line))inlineText(element(node,'blockquote'),line.replace(/^>\s?/,''));
    else if(/^\$\$.+\$\$$/.test(line))formula(element(node,'p'),line.slice(2,-2));
    else inlineText(element(node,'p'),line);
  }
}
// A single replacement range, bounded linear work even for long drafts.
function changedLines(oldText,newText) {
  if(oldText===newText)return '';
  const a=oldText.split('\n'),b=newText.split('\n');
  let first=0,left=a.length,right=b.length;
  while(first<left && first<right && a[first]===b[first])first++;
  while(left>first && right>first && a[left-1]===b[right-1]){left--;right--;}
  return [`@@ -${first+1},${left-first} +${first+1},${right-first} @@`,
    ...a.slice(first,left).map(x=>'- '+x),...b.slice(first,right).map(x=>'+ '+x)].join('\n');
}
