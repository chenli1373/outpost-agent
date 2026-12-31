from math import isfinite
from typing import Any


def validate_tool_call(arguments: Any, binding) -> str | None:
    if not isinstance(arguments, dict):
        return 'arguments_must_be_an_object'
    required = {
        'read': {'path': str},
        'bash': {'command': str},
        'project_check': {'runner': str, 'entry': str},
        'edit': {'path': str, 'old_text': str, 'new_text': str},
        'write': {'path': str, 'content': str},
    }.get(binding.pi_name)
    if required is None:
        return validate_mcp_arguments(arguments, binding.input_schema)
    for name, expected in required.items():
        value = arguments.get(name)
        if not isinstance(value, expected) or (expected is str and not value.strip()):
            return f'{name}_required'
    optional = {
        'read': {'offset': int, 'limit': int, 'query': str, 'depth': int, 'glob': str, 'view': str, 'compareTo': str},
        'bash': {'cwd': str, 'timeout': int},
        'project_check': {'inputs': list, 'writes': list, 'timeout': int},
        'edit': {'overwrite': bool},
        'write': {'overwrite': bool},
    }[binding.pi_name]
    for name, expected in optional.items():
        if name in arguments and not isinstance(arguments[name], expected):
            return f'{name}_has_invalid_type'
    if binding.pi_name == 'read':
        view = arguments.get('view')
        if view not in {None, 'search', 'batch', 'stat', 'diff'}:
            return 'invalid_read_view'
        if (view == 'diff') != ('compareTo' in arguments) or (view == 'diff' and not arguments['compareTo'].strip()):
            return 'invalid_comparison_target'
        if view == 'search' and 'query' not in arguments:
            return 'search_requires_query'
        if view in {'diff', 'stat'} and arguments.keys() & {'query', 'depth', 'glob'}:
            return 'invalid_file_view_filter'
        if 'depth' in arguments and (type(arguments['depth']) is not int or not 1 <= arguments['depth'] <= 6):
            return 'invalid_read_depth'
        if 'glob' in arguments:
            pattern = arguments['glob']
            if not 1 <= len(pattern) <= 128 or not pattern.strip() or not pattern.isprintable() or '/' in pattern or '\\' in pattern:
                return 'invalid_read_glob'
        if 'query' in arguments and not 1 <= len(arguments['query'].strip()) <= 128:
            return 'invalid_read_query'
        if any(type(arguments[k]) is not int or arguments[k] < 1 for k in ('offset', 'limit') if k in arguments):
            return 'invalid_read_range'
    if binding.pi_name == 'project_check':
        from ..policy.project_checks import ProjectCheck
        if ProjectCheck.from_plan(arguments) is None:
            return 'project_check_plan_invalid'
    if binding.pi_name in {'bash', 'project_check'} and 'timeout' in arguments:
        timeout = arguments['timeout']
        if type(timeout) is not int or timeout <= 0:
            return 'timeout_must_be_positive_integer'
    return None


_MCP_TYPES = {'string': str, 'integer': (int, float), 'number': (int, float), 'boolean': bool,
              'object': dict, 'array': list, 'null': type(None)}
_MCP_KEYWORDS = {'type', 'required', 'properties', 'items', 'additionalProperties',
                 'title', 'description', 'default', 'examples', '$comment', '$schema'}


def validate_mcp_arguments(arguments, schema):
    if not isinstance(arguments, dict):
        return 'arguments_must_be_an_object'
    if not isinstance(schema, dict) or schema.get('type') != 'object':
        return 'tool_schema_missing'
    return _check_mcp_value(arguments, schema, '')


def _check_mcp_value(value, schema, path):
    if schema is True:
        return None
    if schema is False:
        return f'{path}_not_allowed'
    if not isinstance(schema, dict) or schema.keys() - _MCP_KEYWORDS:
        return 'tool_schema_unsupported'
    kind = schema.get('type')
    if 'type' in schema and (not isinstance(kind, str) or kind not in _MCP_TYPES):
        return 'tool_schema_unsupported'
    if kind is not None and not isinstance(value, _MCP_TYPES[kind]):
        return f'{path}_has_invalid_type'
    if kind in {'integer', 'number'} and (isinstance(value, bool) or (
            isinstance(value, float) and (not isfinite(value) or (kind == 'integer' and not value.is_integer())))):
        return f'{path}_has_invalid_type'
    if isinstance(value, dict):
        required, properties = schema.get('required', []), schema.get('properties', {})
        if (not isinstance(required, list) or not all(isinstance(key, str) for key in required)
                or not isinstance(properties, dict)):
            return 'tool_schema_unsupported'
        for key in required:
            if key not in value:
                return f'{path + "." if path else ""}{key}_required'
        for key, item in value.items():
            child = f'{path}.{key}' if path else key
            error = _check_mcp_value(item, properties.get(key, schema.get('additionalProperties', True)), child)
            if error:
                return error
    if isinstance(value, list) and 'items' in schema:
        for index, item in enumerate(value):
            if error := _check_mcp_value(item, schema['items'], f'{path}[{index}]'):
                return error
    return None
