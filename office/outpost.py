"""固定办公脚本入口。只在办公镜像中运行，接收数据，不解释模型代码。"""

import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_package(source):
    with ZipFile(source) as archive:
        names = archive.namelist()
        require(not any(name.lower().startswith(('_xmlsignatures/', 'xl/externallinks/', 'word/embeddings/',
                                                  'xl/embeddings/')) or name.lower().endswith('vbaproject.bin')
                        for name in names), '检测到签名、外部工作簿、嵌入对象或宏，停止改写')
        require(archive.testzip() is None, '压缩包校验失败')


def report_blocks(text, markdown):
    """解析常见报告结构。未识别的标记按普通文字保留，不加载外部资源。"""
    def plain(value):
        return re.sub(r'\*\*([^*]+)\*\*|`([^`]+)`', lambda m: m[1] or m[2], value.strip())

    def cells(line):
        return [plain(part) for part in re.split(r'(?<!\\)\|', line.removeprefix('|').removesuffix('|'))]

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line:
            continue
        if not markdown:
            yield 0, line
            continue
        if '|' in line and i < len(lines) and '|' in lines[i] and all(
                re.fullmatch(r':?-{2,}:?', part.strip()) for part in lines[i].strip().strip('|').split('|')):
            rows = [cells(line)]
            require(1 <= len(rows[0]) <= 12 and len(rows[0]) == len(cells(lines[i].strip())), '表头列数不匹配或过宽')
            i += 1
            while i < len(lines) and '|' in lines[i]:
                row = cells(lines[i].strip())
                require(len(row) == len(rows[0]), '表格列数不一致，请先检查原报告')
                rows.append(row)
                i += 1
            yield 'table', rows
        elif heading := re.fullmatch(r'(#{1,6})\s+(.+)', line):
            yield len(heading[1]), plain(heading[2])
        elif line.startswith(('- ', '* ', '+ ')):
            yield 'bullet', plain(line[2:])
        else:
            yield 0, plain(line)


def layout_report(doc, blocks):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor

    section = doc.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin = section.right_margin = Mm(21)
    section.top_margin = section.bottom_margin = Mm(18)
    normal = doc.styles['Normal']
    normal.paragraph_format.space_after = Pt(5)
    normal.paragraph_format.line_spacing = 1.12
    normal.paragraph_format.widow_control = True
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor.from_string('24374A')
    previous = None
    for index, (kind, value) in enumerate(blocks):
        if kind == 'table':
            table = doc.add_table(rows=0, cols=len(value[0]))
            table.autofit = False
            for number, values in enumerate(value):
                row = table.add_row()
                row._tr.get_or_add_trPr().append(OxmlElement('w:cantSplit'))
                total = any(label.rstrip('：:') in ('合计', '总计', '总额') for label in values)
                for col, (cell, label) in enumerate(zip(row.cells, values)):
                    shade = OxmlElement('w:shd')
                    fill = '174568' if not number else 'D5EAEF' if total else ('EEF4F8' if number % 2 else 'F8FAFC')
                    shade.set(qn('w:fill'), fill)
                    cell._tc.get_or_add_tcPr().append(shade)
                    p = cell.paragraphs[0]
                    p.paragraph_format.space_before = p.paragraph_format.space_after = Pt(4)
                    p.paragraph_format.keep_with_next = number == 0
                    if col:
                        p.alignment = 2
                    run = p.add_run(label)
                    run.font.size = Pt(10)
                    run.bold = not number or total
                    if not number:
                        run.font.color.rgb = RGBColor.from_string('FFFFFF')
            previous = None
        elif kind == 'bullet' or kind == 0:
            p = doc.add_paragraph(value, style='List Bullet' if kind else None)
            if index == len(blocks) - 1 and previous is not None and len(value) < 70:
                previous.paragraph_format.keep_with_next = True
            previous = p
        else:
            p = doc.add_heading(value, 0 if kind == 1 and not index else max(1, kind - 1))
            p.paragraph_format.keep_with_next = True
            p.paragraph_format.space_before = Pt(10 if index else 0)
            p.paragraph_format.space_after = Pt(6)
            previous = None


def verify_report(blocks, pages):
    expected = ''.join(''.join(cell for row in value for cell in row) if kind == 'table' else value
                       for kind, value in blocks)
    actual = ''.join(page.extract_text() for page in pages)
    def normalized(text):
        return re.sub(r'[\s•\uf0b7]', '', text)
    require(normalized(actual) == normalized(expected), '导出文件与原稿文字或数字不一致，请检查字体和表格')


def document(spec, sources, target, *, blocks=None):
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt
    from pypdf import PdfReader

    require(len(sources) <= 1, '仅支持一份 DOCX 模板')
    doc = Document(sources[0]) if sources else Document()
    if not target:
        return {'paragraphs': [p.text for p in doc.paragraphs],
                'tables': [[[c.text for c in r.cells] for r in t.rows] for t in doc.tables]}
    if not sources:
        normal = doc.styles['Normal']
        normal.font.name = 'Liberation Serif'
        normal.font.size = Pt(11)
        normal.element.rPr.rFonts.set(qn('w:eastAsia'), 'Noto Sans CJK SC')
    if blocks:
        layout_report(doc, blocks)
    paragraphs = list(doc.paragraphs)
    for table in doc.tables:
        paragraphs.extend(p for row in table.rows for cell in row.cells for p in cell.paragraphs)
    for old, new in spec.get('replace', {}).items():
        require(old, '替换目标不能为空')
        matches = 0
        for paragraph in paragraphs:
            if old not in paragraph.text:
                continue
            require(sum(run.text.count(old) for run in paragraph.runs) == paragraph.text.count(old),
                    '替换跨越多个格式片段，请先检查原件')
            for run in paragraph.runs:
                if old in run.text:
                    require(not run._r.xpath('.//w:drawing|.//w:object|.//w:fldChar'), '请单独检查带对象的文字')
                    matches += run.text.count(old)
                    run.text = run.text.replace(old, new)
        require(matches, f'未找到指定文字 {old}')
    if spec.get('title'):
        doc.add_heading(spec['title'], 0)
    for text in spec.get('paragraphs', []):
        doc.add_paragraph(text)
    rows = spec.get('table')
    if rows:
        table = doc.add_table(rows=0, cols=len(rows[0]), style='Table Grid')
        for values in rows:
            require(len(values) == len(rows[0]), '表格列数不一致')
            for cell, value in zip(table.add_row().cells, values):
                cell.text = str(value)
    doc.save(target)
    check_package(target)
    reopened = Document(target)
    require([p.text for p in reopened.paragraphs] == [p.text for p in doc.paragraphs], '正文回读不一致')
    def table_content(document):
        return [[[cell.text for cell in row.cells] for row in table.rows] for table in document.tables]

    require(table_content(reopened) == table_content(doc), '表格回读不一致')
    preview = target.with_name(target.stem + '-预览.pdf')
    with TemporaryDirectory() as profile:
        subprocess.run(['soffice', '-env:UserInstallation=' + Path(profile).as_uri(), '--headless',
                        '--convert-to', 'pdf', '--outdir', str(target.parent), str(target)], check=True, timeout=45)
    target.with_suffix('.pdf').rename(preview)
    reader = PdfReader(preview)
    if blocks:
        verify_report(blocks, reader.pages)
    pages = len(reader.pages)
    require(pages, '预览为空')
    return {'verified': '正文与表格已回读一致', 'paragraphs': len(reopened.paragraphs),
            'tables': len(reopened.tables), 'pages': pages, 'preview': preview.name, 'note': '排版尚未完成视觉检查'}


def chart_last_row(sheet):
    last = sheet.max_row
    while last > 1:
        label = str(sheet.cell(last, 1).value or '').strip().casefold().rstrip('：:')
        if label in {'总计', '合计', '小计', '汇总', '总额', 'total', 'grand total', 'subtotal'}:
            last -= 1
        elif not label and all(cell.value is None or (cell.data_type == 'f' and re.match(
                r'^=(?:sum|subtotal)\(', cell.value, re.I)) for cell in sheet[last][1:]):
            last -= 1
        else:
            break
    require(last >= 2, '图表缺少明细行')
    return last


def workbook(spec, sources, target):
    from openpyxl import Workbook, load_workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Font, PatternFill
    from recalc import recalc

    data = None
    if sources and (len(sources) > 1 or spec.get('clean') or sources[0].suffix != '.xlsx'):
        import pandas as pd
        frames = []
        for path in sources:
            require(path.suffix in {'.xlsx', '.csv', '.tsv'}, '仅合并表格输入')
            frames.append(pd.read_excel(path) if path.suffix == '.xlsx' else
                          pd.read_csv(path, sep='\t' if path.suffix == '.tsv' else ','))
        data = pd.concat(frames, ignore_index=True).dropna(how='all')
        if spec.get('clean'):
            data = data.drop_duplicates()
        if group := spec.get('group'):
            data = data.groupby(group, as_index=False)[spec['sum']].sum()
        book = Workbook()
    else:
        book = load_workbook(sources[0]) if sources else Workbook()
    sheet = book[spec['sheet']] if sources and data is None and spec.get('sheet') else book.active
    if spec.get('sheet') and (not sources or data is not None):
        sheet.title = spec['sheet']
    if data is not None:
        sheet.append(list(data.columns))
        for row in data.astype(object).where(data.notna(), None).itertuples(index=False, name=None):
            sheet.append(row)
        for row in sheet:
            for cell in row:
                if cell.data_type == 'f':
                    cell.data_type = 's'
    if not target:
        return {'sheet': sheet.title, 'rows': list(sheet.iter_rows(max_row=min(sheet.max_row, 100), values_only=True))}
    for row in spec.get('rows', []):
        sheet.append(row)
    for address, value in spec.get('cells', {}).items():
        sheet[address] = value
    if not sources or data is not None:
        for row in sheet:
            for cell in row:
                header = cell.row == 1
                cell.font = Font(name='Arial', bold=header, color='FFFFFF' if header else '202935')
                if header:
                    cell.fill = PatternFill('solid', fgColor='214865')
                sheet.column_dimensions[cell.column_letter].width = 20
        sheet.freeze_panes = 'A2'
    if spec.get('chart'):
        require(sheet.max_row >= 2 and sheet.max_column >= 2, '图表需要表头、类别和数值')
        last = chart_last_row(sheet)
        previous_charts = len(sheet._charts)
        chart = BarChart()
        chart.type = 'col'
        chart.title = spec['chart']
        chart.add_data(Reference(sheet, min_col=2, max_col=sheet.max_column, min_row=1,
                                 max_row=last), titles_from_data=True)
        chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=last))
        sheet.add_chart(chart, f'A{sheet.max_row + 3}')
    formulas = [(ws.title, c.coordinate) for ws in book for row in ws for c in row if c.data_type == 'f']
    book.save(target)
    if formulas:
        result = recalc(str(target))
        require(result.get('status') == 'success' and result.get('total_errors') == 0, str(result))
    check_package(target)
    values = load_workbook(target, data_only=True)
    reopened = load_workbook(target)
    for title, address in formulas:
        require(reopened[title][address].data_type == 'f' and values[title][address].data_type != 'e',
                f'公式丢失或计算失败 {title}!{address}')
    for address, expected in spec.get('expect', {}).items():
        require(values[sheet.title][address].value == expected, f'关键数值不匹配 {address}')
    charts = reopened[sheet.title]._charts
    result = {'verified': '工作簿、公式与指定预期值已回读核对', 'charts': len(charts),
              'expected_cells': len(spec.get('expect', {}))}
    if spec.get('chart'):
        require(len(charts) > previous_charts, '新增图表丢失')
        from openpyxl.utils import get_column_letter
        from openpyxl.utils.cell import range_boundaries
        def matches(ref, col):
            return range_boundaries(ref.rsplit('!', 1)[-1]) == (col, 2, col, last)
        def correct_range(chart):
            if len(chart.series) != sheet.max_column - 1:
                return False
            for col, series in enumerate(chart.series, 2):
                category = series.cat and (series.cat.strRef or series.cat.numRef)
                value = series.val and series.val.numRef
                if not (category and value and matches(category.f, 1) and matches(value.f, col)):
                    return False
            return True
        require(any(isinstance(chart, BarChart) and chart.type == 'col' and correct_range(chart)
                    for chart in charts), '柱状图类型或数据范围回读不一致')
        result['chart_type'] = '纵向柱状图'
        result['chart_range'] = f'A2:{get_column_letter(sheet.max_column)}{last}'
    return result | {'sheet': sheet.title, 'rows': sheet.max_row, 'formulas': len(formulas),
            'values': {f'{t}!{a}': values[t][a].value for t, a in formulas[:50]}}


def pdf(spec, sources, target):
    from pypdf import PdfReader, PdfWriter

    if not target:
        import pdfplumber
        pages = []
        for source in sources:
            with pdfplumber.open(source) as reader:
                for index, page in enumerate(reader.pages, 1):
                    text = page.extract_text()
                    if spec.get('ocr') and not text.strip():
                        from pdf2image import convert_from_path
                        import pytesseract
                        image = convert_from_path(source, dpi=200, first_page=index, last_page=index)[0]
                        text = pytesseract.image_to_string(image, lang='chi_sim+eng')
                    pages.append({'page': index, 'text': text or '未识别出文字', 'tables': page.extract_tables()})
        return pages
    if sources:
        writer = PdfWriter()
        for source in sources:
            reader = PdfReader(source)
            for number in spec.get('pages', range(1, len(reader.pages) + 1)):
                require(1 <= number <= len(reader.pages), '页码越界')
                writer.add_page(reader.pages[number - 1]).rotate(spec.get('rotate', 0))
        writer.write(str(target))
        expected = len(writer.pages)
    else:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import SimpleDocTemplate, Paragraph
        from reportlab.lib.styles import ParagraphStyle
        from xml.sax.saxutils import escape
        pdfmetrics.registerFont(TTFont('Chinese', '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc'))
        style = ParagraphStyle('body', fontName='Chinese', fontSize=12, leading=20, wordWrap='CJK')
        blocks = [Paragraph(escape(text), style) for text in spec['paragraphs']]
        SimpleDocTemplate(str(target)).build(blocks)
        expected = None
    pages = PdfReader(target).pages
    require(pages and (expected is None or len(pages) == expected), '页数不符合预期')
    result = {'pages': len(pages), 'rotation': [page.rotation for page in pages]}
    if sources:
        require(result['rotation'] == [page.rotation for page in writer.pages], '旋转角度回读不一致')
        result['verified'] = '已回读页数与旋转角度，未校对页面文字'
    else:
        actual = ''.join(''.join(page.extract_text().split()) for page in pages)
        expected_text = ''.join(''.join(text.split()) for text in spec['paragraphs'])
        require(actual and actual == expected_text, 'PDF 文字回读不一致，请检查字体或字符')
        result.update(verified='已逐字核对生成文字（忽略空白）', characters=len(actual))
    return result


def main():
    kind = (Path(__file__).parents[1] / 'outpost-office-v1').read_text().strip()
    spec = json.loads(sys.argv[1])
    fields = {
        'pdf': {'paragraphs', 'pages', 'rotate', 'ocr'},
        'docx': {'title', 'paragraphs', 'table', 'replace'},
        'xlsx': {'sheet', 'rows', 'cells', 'expect', 'group', 'sum', 'clean', 'chart'},
    }
    unknown = set(spec) - {'inputs', 'output'} - fields[kind]
    require(not unknown, f'无法执行未支持的选项 {sorted(unknown)}')
    sources = [Path(name) for name in spec.get('inputs', [])]
    for path in sources:
        require(path.parent == Path('/inputs') and path.is_file(), '请使用系统提供的输入路径')
        if path.suffix in {'.xlsx', '.docx'}:
            check_package(path)
    name = spec.get('output')
    require(name or sources, '请提供输入或输出文件')
    report = (kind in ('docx', 'pdf') and len(sources) == 1 and sources[0].suffix in {'.md', '.txt'})
    if report:
        require(name and set(spec) == {'inputs', 'output'}, '报告转换仅接受一份原稿和输出文件名')
    elif kind in ('docx', 'pdf'):
        require(all(source.suffix == '.' + kind for source in sources), '输入格式与当前 Skill 不匹配')
    if kind == 'pdf':
        require(not (sources and spec.get('paragraphs')), '暂不支持在原 PDF 中插入段落')
        require(not (name and spec.get('ocr')), 'OCR 提取请省略 output')
    if kind == 'xlsx' and spec.get('group'):
        require(sources and (spec.get('clean') or len(sources) > 1 or sources[0].suffix != '.xlsx'),
                '单表分类汇总请明确使用 clean 模式，或另建公式汇总')
    if name:
        require(re.fullmatch(r'[\w .()-]{1,170}\.' + kind, name), '输出文件名与当前 Skill 不匹配')
    with TemporaryDirectory(dir='/work') as temp:
        target = Path(temp) / name if name else None
        if report:
            source = sources[0]
            require(source.stat().st_size <= 512 * 1024, '报告超过 512 KiB，请分篇导出')
            blocks = list(report_blocks(source.read_text(encoding='utf-8-sig'), source.suffix == '.md'))
            require(blocks, '原稿没有正文')
            word = target.with_suffix('.docx')
            result = document({}, [], word, blocks=blocks)
            if kind == 'pdf':
                (target.parent / result.pop('preview')).rename(target)
                word.unlink()
            result['verified'] = '原稿正文、表格和数字已与渲染结果核对（忽略空白和项目符号）'
        else:
            result = {'docx': document, 'xlsx': workbook, 'pdf': pdf}[kind](spec, sources, target)
        if target:
            import shutil
            for file in Path(temp).iterdir():
                shutil.copyfile(file, Path('/outputs') / file.name)
        print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()
