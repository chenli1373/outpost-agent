import pytest
from personal_ai.skills.scheduled.declarations import declaration

def doc(raw):
 return {'category':'personal','metadata':{'schedule':raw}}

def test_valid_declaration_is_data_only():
 result=declaration(doc({'title':'开源数据库观察','phrases':['开源数据库','数据库周报'],'source':'web','sections':{'updates':{'title':'本周变化','min':1,'max':3,'primary':True}}}))
 assert result['title']=='开源数据库观察' and result['sections']['updates']['max']==3

@pytest.mark.parametrize('raw',[{'title':'x','phrases':['x'],'source':'shell'}, {'title':'x','phrases':[],'source':'web'}, {'title':'x','phrases':['xxx'],'source':'web','sections':{'bad-key':{}}}])
def test_invalid_declaration_rejected(raw):
 with pytest.raises(ValueError): declaration(doc(raw))

def test_non_personal_document_is_ignored():
 assert declaration({'category':'builtin','metadata':{'schedule':{'title':'x','phrases':['xxx']}}}) is None
