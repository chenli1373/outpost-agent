"""Stable references for memory and Wiki material included in a model view."""

from hashlib import sha256
import json


def context_digest(preferences, knowledge):
    return sha256(json.dumps([preferences, knowledge], sort_keys=True).encode()).hexdigest()


def context_provenance(preferences, knowledge, provenance):
    return {
        'memory_ids': provenance['memory_ids'][:len(preferences)],
        'wiki_versions': provenance['wiki_versions'][:len(knowledge)],
        'context_digest': context_digest(preferences, knowledge),
    }


__all__ = ['context_digest', 'context_provenance']
