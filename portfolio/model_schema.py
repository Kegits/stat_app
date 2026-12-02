import math
import re


class InputSchemaError(ValueError):
    pass


def normalize_input_schema(artifact):
    schema = artifact.input_schema
    defaults = artifact.default_inputs
    if not isinstance(defaults, dict):
        raise InputSchemaError('Default model inputs must be an object.')

    fields = []
    if isinstance(schema, list):
        if not schema or len(schema) > 100:
            raise InputSchemaError('The model input schema is invalid.')
        definitions = []
        for definition in schema:
            if not isinstance(definition, dict):
                raise InputSchemaError('The model input schema is invalid.')
            name = definition.get('name')
            definitions.append((name, definition))
    elif isinstance(schema, dict) and schema:
        if len(schema) > 100:
            raise InputSchemaError('The model input schema is invalid.')
        definitions = list(schema.items())
    else:
        raise InputSchemaError('The model input schema is invalid.')

    seen_names = set()
    for name, definition in definitions:
        if (
            not isinstance(name, str)
            or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', name)
        ):
            raise InputSchemaError('The model input schema has an invalid feature name.')
        if name in seen_names:
            raise InputSchemaError('The model input schema has duplicate feature names.')
        seen_names.add(name)
        if not isinstance(definition, dict):
            raise InputSchemaError(f'The schema for "{name}" is invalid.')

        value_type = definition.get('type')
        if value_type in ('numeric', 'integer', 'float'):
            value_type = 'number'
        if value_type not in ('number', 'categorical'):
            raise InputSchemaError(f'The input type for "{name}" is unsupported.')

        minimum = definition.get('min', definition.get('minimum'))
        maximum = definition.get('max', definition.get('maximum'))
        if value_type == 'number':
            for bound in (minimum, maximum):
                if (
                    bound is not None
                    and (
                        isinstance(bound, bool)
                        or not isinstance(bound, (int, float))
                        or not math.isfinite(bound)
                    )
                ):
                    raise InputSchemaError(f'The numeric bounds for "{name}" are invalid.')
            if minimum is not None and maximum is not None and minimum > maximum:
                raise InputSchemaError(f'The numeric bounds for "{name}" are invalid.')

        choices = definition.get('choices', [])
        if value_type == 'categorical' and (
            not isinstance(choices, list)
            or not choices
            or len(choices) > 100
            or any(not isinstance(choice, str) for choice in choices)
        ):
            raise InputSchemaError(f'The categories for "{name}" are invalid.')

        default = defaults.get(name, definition.get('default'))
        fields.append({
            'name': name,
            'label': definition.get('label') or name,
            'type': value_type,
            'minimum': minimum,
            'maximum': maximum,
            'has_minimum': minimum is not None,
            'has_maximum': maximum is not None,
            'choices': choices if value_type == 'categorical' else [],
            'value': default,
        })

    if set(defaults) - {field['name'] for field in fields}:
        raise InputSchemaError('Default inputs contain unknown features.')
    return fields
