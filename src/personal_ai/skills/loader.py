from dataclasses import dataclass
import json
from pathlib import Path

import yaml


class SkillFormatError(ValueError):
    pass


@dataclass(frozen=True)
class SkillDocument:
    path: Path
    markdown: str
    metadata: dict
    dependencies: dict


def load(path: Path) -> SkillDocument:
    path = path.resolve()
    markdown = path.read_text(encoding='utf-8')
    return parse(markdown, path=path)


def parse(markdown: str, *, path=Path('<memory>')) -> SkillDocument:
    metadata, body = _front_matter(markdown)
    return SkillDocument(Path(path), body, metadata, dependency_snapshot(metadata))


def dependency_snapshot(metadata: dict) -> dict:
    """Normalize declared dependencies without turning them into permissions."""
    raw = metadata.get('dependencies', {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise SkillFormatError('Skill dependencies must be an object')
    capabilities = raw.get('capabilities', [])
    if capabilities is None:
        capabilities = []
    if not isinstance(capabilities, list) or any(
            not isinstance(value, str) or not value.strip() for value in capabilities):
        raise SkillFormatError('Skill capability dependencies must be a list of non-empty strings')
    return {'capabilities': sorted(set(capabilities))}


def validate_dependency_snapshot(snapshot: dict, registry) -> None:
    """Check that declared capabilities are known, without granting access."""
    for capability in snapshot.get('capabilities', ()):
        try:
            registry.get(capability)
        except KeyError as error:
            raise SkillFormatError(f'Unknown Skill capability dependency: {capability}') from error


def _front_matter(markdown: str):
    if not markdown.startswith(('---\n', '---\r\n')):
        return {}, markdown
    lines = markdown.splitlines(keepends=True)
    for end, line in enumerate(lines[1:], 1):
        if line in ('---\n', '---\r\n', '---'):
            return _parse_metadata(''.join(lines[1:end])), ''.join(lines[end + 1:])
    raise SkillFormatError('Skill metadata front matter is not closed')


class _UniqueLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise SkillFormatError('Skill 元数据不支持 YAML 别名')
        return super().compose_node(parent, index)


def _unique_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise SkillFormatError('Skill 元数据的键必须是字符串')
        if key in mapping:
            raise SkillFormatError(f'Duplicate Skill metadata key: {key}')
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)
# YAML timestamps are metadata strings unless the author explicitly encodes another type.
_UniqueLoader.yaml_implicit_resolvers = {
    key: [item for item in resolvers if item[0] != 'tag:yaml.org,2002:timestamp']
    for key, resolvers in _UniqueLoader.yaml_implicit_resolvers.items()
}


def _parse_metadata(raw: str):
    first = next((line for line in raw.splitlines() if line.strip()), '')
    if first[:1].isspace():
        raise SkillFormatError('Skill metadata root indentation is not allowed')
    try:
        if raw.lstrip().startswith(('{', '[')):
            value = json.loads(raw, object_pairs_hook=_metadata_object)
        else:
            value = yaml.load(raw, Loader=_UniqueLoader)
    except SkillFormatError:
        raise
    except (ValueError, yaml.YAMLError, RecursionError) as error:
        raise SkillFormatError('Invalid Skill metadata') from error
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise SkillFormatError('Skill metadata must be an object')
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise SkillFormatError('Skill metadata must be JSON-compatible') from error
    return value


def _metadata_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise SkillFormatError(f'Duplicate Skill metadata key: {key}')
        value[key] = item
    return value
