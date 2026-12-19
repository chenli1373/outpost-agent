from pathlib import Path
from types import SimpleNamespace
import runpy
import pytest

script = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'src/personal_ai/runtime/office_runner.py'))
parse = script['report_blocks']
verify = script['verify_report']


def test_report_table():
    blocks = list(parse('# 月报\n## 数据\n地区 | 金额\n:--- | ---:\n华北 | **+20.0%**\n\n- 结论', True))
    assert blocks == [(1,'月报'), (2,'数据'), ('table',[['地区','金额'],['华北','+20.0%']]), ('bullet','结论')]
    verify(blocks, [SimpleNamespace(extract_text=lambda: '月报 数据 地区 金额 华北 +20.0% • 结论')])
    with pytest.raises(ValueError, match='不一致'):
        verify(blocks, [SimpleNamespace(extract_text=lambda: '月报 数据 地区 金额 华北 -20.0% • 结论')])


def test_bad_table():
    with pytest.raises(ValueError, match='列数'):
        list(parse('| a | b |\n| --- | --- |\n| a | 2 | 3 |', True))


def test_literal_text():
    assert list(parse('# 1\n- **2**', False)) == [(0, '# 1'), (0, '- **2**')]
