"""Offline reading layout for verified weekly articles."""
from html import escape


_STYLE = '''
:root{--paper:#fff;--ink:#192a40;--blue:#174dc1;--wash:#edf4ff;--note:#53667e;--rule:#ccd9ea}
body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.87 system-ui,sans-serif;overflow-wrap:anywhere}
main{max-width:43rem;margin:auto;padding:0 5% 4rem}
header{background:#112e58;color:white;padding:2rem max(5%, (100% - 43rem)/2) 1.6rem}
header p{text-wrap:balance;margin:.35rem 0;color:#d4e3ff;font-size:.9rem}h1,h2,h3,h4{line-height:1.4;text-wrap:balance;break-after:avoid}
h1{font-size:clamp(1.9rem,5vw,2.7rem);margin:0 0 .6rem}
nav{padding:1rem 0 0}nav a{display:flex;gap:1rem;align-items:baseline;padding:.45rem 0;font-weight:650;text-decoration:none}
nav span{flex:none;font-size:.8rem;color:var(--note)}a{color:var(--blue);text-underline-offset:.22em}a:hover{text-decoration:underline}
h2{font-size:1rem;margin:2.7rem 0 0;color:var(--blue);padding-bottom:.6rem;border-bottom:2px solid}
h3{font-size:clamp(1.35rem,3vw,1.7rem);margin:1.4rem 0 .8rem;scroll-margin-top:1.2rem}h3:target{text-decoration:underline;text-decoration-color:var(--blue);text-underline-offset:.25em}
h4{font-size:1.15rem;margin:1.8rem 0 .4rem}p{margin:.8rem 0}strong{color:var(--blue)}
.source,footer{color:var(--note);font-size:.88rem;border-bottom:1px solid var(--rule);padding:.3rem 0 1rem}
blockquote{margin:1.2rem 0;border-left:4px solid var(--blue);padding:.5rem 1rem;background:var(--wash)}
.flow{display:flex;align-items:center;margin:1.5rem 0;gap:.6rem;break-inside:avoid}
.flow span{flex:1;text-align:center;background:var(--wash);border-radius:.55rem;padding:.75rem .45rem;font-weight:600;line-height:1.5}
.flow i{color:var(--blue);font:1.4rem/1 system-ui}table,pre{display:block;overflow:auto}table{border-collapse:collapse}
th,td{padding:.6rem;border:1px solid var(--rule);text-align:left}th,code{background:var(--wash)}ul,ol{padding-left:1.4rem}
.flow.long{flex-direction:column;gap:.25rem}.flow.long span{align-self:stretch}.flow.long i{transform:rotate(90deg)}
@media(max-width:680px){body{font-size:16px}.flow{flex-direction:column;gap:.2rem}.flow span{align-self:stretch}.flow i{transform:rotate(90deg)}nav a{gap:.6rem}}
@media screen and (prefers-color-scheme:dark){:root{--paper:#122033;--ink:#e2ebfa;--note:#afc2dc;--blue:#93beff;--wash:#233957;--rule:#435979}}
@media print{nav,footer{display:none}header,header p{background:white;color:black}body{font-size:11pt}main,header{padding:0}pre{white-space:pre-wrap}}
'''


def weekly_reader(renderer, tokens):
    links = []
    section = ''
    start = None
    for pos, token in enumerate(tokens[:-1]):
        inline = tokens[pos + 1]
        if token.type == 'heading_open' and token.tag == 'h2':
            if start is None:
                start = pos
            section = inline.content
        elif token.type == 'heading_open' and token.tag == 'h3':
            anchor = f'article-{len(links)+1}'
            token.attrSet('id', anchor)
            title = ''.join(c.content for c in inline.children if c.type in ('text', 'code_inline'))
            links.append(f'<a href="#{anchor}"><span>{escape(section)}</span>{escape(title)}</a>')
        elif token.type == 'paragraph_open' and inline.type == 'inline':
            if any(c.type == 'link_open' for c in inline.children):
                token.attrSet('class', 'source')
            steps = [s.strip() for s in inline.content.split('→')]
            if (3 <= len(steps) <= 5 and all(0 < len(s) <= 90 for s in steps)
                    and all(c.type == 'text' for c in inline.children)):
                token.attrSet('class', 'flow long' if len(inline.content) > 64 else 'flow')
                inline.children[0].type = 'html_inline'
                inline.children[0].content = '<i>→</i>'.join(f'<span>{escape(s)}</span>' for s in steps)
                inline.children = inline.children[:1]

    def render(parts):
        return renderer.renderer.render(parts, renderer.options, {})

    nav = '<nav aria-label="本期目录">' + ''.join(links) + '</nav>' if links else ''
    header = render(tokens[:start]) if start is not None else ''
    articles = render(tokens[start:])
    return (f'<style>{_STYLE}</style><header id="top">{header}</header><main>{nav}{articles}'
            '<footer><a href="#top">回到本期目录</a></footer></main>')
