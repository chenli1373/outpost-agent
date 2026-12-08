"""回放输入来自冻结字节，不从原路径补读；不是供应商业务验收。"""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

import pytest

from personal_ai.artifacts.script_inputs import capture_script_inputs
from personal_ai.evaluation.script_inputs import frozen_script_inputs


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / 'source.bin'
    path.write_bytes(bytes([0,255,13,10]))
    raw, manifest, failure = capture_script_inputs([path])
    path.unlink()
    return {'content':raw,'manifest':[item | {'mount_source':'snapshot'} for item in manifest],
            'sha256':sha256(raw).hexdigest(),'failure':failure}, {str(path):'inputs/data.bin'}


def test_frozen_binary_survives_source_deletion_without_reencoding(snapshot):
    value, paths = snapshot
    before = deepcopy(value)
    assert frozen_script_inputs(value,paths)=={'inputs/data.bin':bytes([0,255,13,10])}
    assert value==before


@pytest.mark.parametrize('change', ['digest','failure','source_mount','member_digest','size','missing_map','extra_map',
                                    'absolute','traversal','skill','workspace','duplicate_member','link','compression','extra_member'])
def test_invalid_input_contract_fails_before_restore(snapshot,change):
    value,paths=snapshot
    item=value['manifest'][0]
    if change=='digest': value['sha256']='bad'
    elif change=='failure':value['failure']='capture_failed'
    elif change=='source_mount':item.pop('mount_source')
    elif change=='member_digest':item['sha256']='bad'
    elif change=='size':item['bytes']+=1
    elif change=='missing_map':paths.clear()
    elif change=='extra_map':paths['/unrelated']='other'
    elif change in {'absolute','traversal','skill','workspace'}:
        paths[item['path']]={'absolute':'/outside','traversal':'../outside','skill':'.skill/file','workspace':'.skill-work/file'}[change]
    else:
        stream=BytesIO()
        with ZipFile(stream,'w') as archive:
            info=ZipInfo('input-0001')
            info.external_attr=(0o120777 if change=='link' else 0o100600)<<16
            info.compress_type=ZIP_DEFLATED if change=='compression' else 0
            archive.writestr(info,bytes([0,255,13,10]))
            if change=='duplicate_member':
                with pytest.warns(UserWarning, match='Duplicate name'):
                    archive.writestr('input-0001',b'bad')
            elif change=='extra_member':
                archive.writestr('extra',b'bad')
        value['content']=stream.getvalue()
        value['sha256']=sha256(value['content']).hexdigest()
    with pytest.raises(ValueError):frozen_script_inputs(value,paths)


def test_empty_snapshot_is_distinct_from_missing_snapshot():
    raw, manifest, failure=capture_script_inputs([])
    assert frozen_script_inputs({'content':raw,'sha256':sha256(raw).hexdigest(),
                                 'manifest':manifest,'failure':failure},{})=={}
    with pytest.raises(ValueError):frozen_script_inputs(None,{})


@pytest.mark.parametrize('case', ['no_environment','missing_snapshot','collision','parent_collision'])
def test_replay_rejects_ambiguous_input_sources_before_dispatch(snapshot,tmp_path,case):
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.skills.package import PackageFile, SkillPackage
    value,paths=snapshot
    options={'input_snapshot':value,'input_paths':paths,'script_environment':{},
             'skill_package':SkillPackage((PackageFile('SKILL.md',b'# Fixture'),)), 'tool_names':('read','bash')}
    files={}
    if case=='no_environment':options['script_environment']=None
    elif case=='missing_snapshot':options.pop('input_snapshot')
    elif case=='collision':files['inputs/data.bin']='other'
    else:files['inputs']='conflicting file'
    with pytest.raises(ValueError):
        ReadReplay(PiRunner(tmp_path,'fixture','fixture',None),files,[],**options)
    assert not list(tmp_path.glob('skill-read-*'))
