"""比较冻结材料上的两次独审。结论供复核，不替换首审。"""


def _locations(review):
    locations = set()
    evidence = review.get('evidence', ())
    if len(evidence) != len(review.get('findings', ())):
        return None
    for item in evidence:
        draft, basis = item['draft'], item['basis']
        locations.add((draft['start_line'], draft['end_line'], basis['source'],
                       basis['start_line'], basis['end_line'], item['kind']))
    return locations


def compare_reviews(first, second):
    """调用前须核对稿件、规则与材料的摘要，不能根据行号推断语义相同。"""
    before, after = first['verdict'], second['verdict']
    original, repeated = _locations(first), _locations(second)
    summary = {'advisory_only': True}
    if original is not None and repeated is not None:
        summary.update(shared_locations=len(original & repeated), first_only=len(original - repeated),
                       second_only=len(repeated - original))
    if before != after:
        kind = 'verdict_conflict'
        if 'missing_evidence' in (before, after):
            action = '两次审核对材料是否足够有分歧。先核对缺少的原始依据，再决定是否改稿。'
        else:
            action = '两次判断不同。请对照原要求核实被指出的问题，暂时保留首审结论。'
    elif before == 'pass':
        kind, action = 'both_passed', '两次审核都通过了，无需因可选建议返工。'
    elif original is None or repeated is None or not original:
        kind, action = 'unverified', '两次审核都提出了问题，但缺少可比较的引用位置。请核对原文。'
    elif original != repeated:
        kind, action = 'locations_changed', '两次指出的位置不同。请分别核对新增和未再次出现的意见。'
    elif before == 'missing_evidence':
        kind, action = 'needs_sources', '两次都指出同一处缺少依据。先补充材料，再核对结论。'
    else:
        kind, action = 'same_locations', '两次都指出了相同位置。请核对原文和具体意见，只修改确有问题的部分。'
    return summary | {'kind': kind, 'explanation': action}
