from personal_ai.domain.work_dialogue import uses_current_directory
from personal_ai.domain.session import directory_reference_preview

def test_directory_scope(tmp_path):
    for name in ['.env','credentials.json','private.key','换\n行','数据.txt']:
        (tmp_path/name).touch()
    (tmp_path/'链接').symlink_to(tmp_path/'数据.txt')
    assert directory_reference_preview(tmp_path).endswith('：数据.txt')
    assert uses_current_directory('合并这个文件夹里的材料，原件别动')
    assert not uses_current_directory('不要读取当前目录里的文件')
    assert not uses_current_directory('只看本目录下的第一个文件')
    assert not uses_current_directory('帮我把结果存到当前目录')
    assert not uses_current_directory('把结果存到当前目录里')
    assert uses_current_directory('汇总当前目录下的材料，不要改原件')
    assert uses_current_directory('把这个文件夹里上次交付的材料合起来')
