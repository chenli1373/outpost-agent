"""Build task context and bounded prompts for model-facing workflows."""

import json

from ...personalization.memory import canonical_memory_kind
from ...personalization.retrieval import search_terms
from .limits import ContextLimit
from .provenance import context_digest, context_provenance


def fit_context(source, packet, selected, budget, renders, stage, *, trim=True):
    preferences, knowledge, provenance = selected
    provenance = {**provenance, 'memory_ids': list(provenance['memory_ids'])}
    while True:
        data = json.dumps({'source': source, 'packet': packet, 'confirmed_context': preferences,
                           'wiki_context': knowledge}, ensure_ascii=False)
        prompts = [render(data) for render in renders]
        if budget is None or all(budget.fits(prompt) for prompt in prompts):
            return prompts, (preferences, knowledge, context_provenance(preferences, knowledge, provenance))
        if trim and knowledge:
            knowledge = knowledge[:-1]
        elif trim and preferences:
            topic_indices = [index for index, row in enumerate(preferences)
                             if canonical_memory_kind(row['kind']) not in ('user', 'feedback')]
            # Topic matches give way first; remove the largest preference only if still over budget.
            index = topic_indices[-1] if topic_indices else max(
                range(len(preferences)), key=lambda index: len(
                    json.dumps(preferences[index], ensure_ascii=False).encode('utf-8')))
            preferences = preferences[:index] + preferences[index + 1:]
            provenance['memory_ids'].pop(index)
        else:
            raise ContextLimit(stage)


def select_context(packet, memories, wiki, *, task_terms=('research', 'brief')):
    query = packet[:2000]

    # Callers pass only applicable, confirmed and authorized memories.
    packet_terms = search_terms(query)
    query_terms = packet_terms | search_terms(' '.join(task_terms))
    stable = []
    ranked = []
    for row in memories:
        kind = canonical_memory_kind(row['kind'])
        if kind in ('user', 'feedback'):
            stable.append(row)
            continue
        overlap = query_terms & search_terms(f"{row['key']} {row['value']}")
        if overlap and kind in ('project', 'reference'):
            ranked.append((-len(overlap), row['id'], row))
    stable.sort(key=lambda row: row['id'])
    selected = (stable + [row for _, _, row in sorted(ranked)])[:5]
    pages = wiki.search(query, pending=False)[:3] if packet_terms else []
    preferences = [{key: row[key] for key in ('key', 'value', 'kind')} for row in selected]
    knowledge = [{key: page[key] for key in ('title', 'summary', 'ticket', 'version')} for page in pages]
    provenance = {
        'memory_ids': [row['id'] for row in selected],
        'wiki_versions': [{key: page[key] for key in ('slug', 'version', 'ticket')} for page in pages],
        'context_digest': context_digest(preferences, knowledge),
    }
    return preferences, knowledge, provenance


__all__ = ['fit_context', 'select_context']
