'use strict';
function readReply(node,text) {
  const lines = text.replaceAll('\r\n','\n').split('\n');
  const cells = line=>line.trim().slice(1,-1).split('|').map(value=>value.trim());
  const row = line=>/^\s*\|.+\|\s*$/.test(line);
  let group;
  for (let i=0;i<lines.length;i++) {
    const line = lines[i];
    const bullet = line.match(/^[-*+]\s+(.+)/);
    if (bullet) {
      group ||= element(node,'ul');
      inlineText(element(group,'li'),bullet[1]);
      continue;
    }
    group = null;
    if (!line.trim()) continue;
    const title = line.match(/^(#{1,6})\s+(.+)/);
    const code = line.match(/^```([\w.+-]*)\s*$/);
    if (code) {
      const start = ++i;
      while (i<lines.length && lines[i].trim()!=='```') i++;
      const source = lines.slice(start,i).join('\n');
      const block = element(node,'div','','snippet');
      const bar = element(block,'div',code[1] || '代码','code-bar');
      copyText(bar,source,'复制代码');
      const pre = element(block,'pre',source);
      pre.tabIndex = 0;
    } else if (title) {
      inlineText(element(node,title[1].length>2?'h3':'h2'),title[2]);
    } else if (row(line) && row(lines[i+1]) && cells(lines[i+1]).every(c=>/^:?-{3,}:?$/.test(c))
               && cells(line).length===cells(lines[i+1]).length) {
      const viewport = element(node,'div','','table-scroll');
      viewport.tabIndex = 0;
      const table = element(viewport,'table');
      const header = element(element(table,'thead'),'tr');
      for (const cell of cells(line)) inlineText(element(header,'th'),cell);
      const body = element(table,'tbody');
      i++;
      while (row(lines[i+1])) {
        const tr = element(body,'tr');
        for (const cell of cells(lines[++i])) inlineText(element(tr,'td'),cell);
      }
    } else inlineText(element(node,'p'),line);
  }
}
