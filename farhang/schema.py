"""The JSON Schema keywords that schema/item.schema.json uses, compiled to plain functions.

Finds the same errors as the ``jsonschema`` package, in the same words and order, without needing it installed, and
fast enough to check every item in about a second. A keyword it doesn't know is a KeyError, never ignored.
"""

import re

_ANNOTATIONS = {"$schema", "$id", "title", "description", "format", "then"}  # "then" is read by "if"
_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "number": (int, float),
          "integer": (int, float)}


def _is(kind, value):
    if kind in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[kind]) and (kind != "integer" or float(value).is_integer())


def _rule(kind, broken, message):
    """A keyword that applies to values of one type: ``broken(value, argument)`` says whether the value violates it."""
    def compile_rule(argument, _):
        return lambda v: [((), message.format(v, argument))] if _is(kind, v) and broken(v, argument) else ()
    return compile_rule


def _type(kind, _):
    return lambda v: () if _is(kind, v) else [((), f"{v!r} is not of type {kind!r}")]


def _required(names, _):
    return lambda v: [((), f"{n!r} is a required property") for n in names if n not in v] if isinstance(v, dict) else ()


def _properties(schemas, _):
    checks = [(name, compile_schema(schema)) for name, schema in schemas.items()]
    return lambda v: [((name, *path), text) for name, check in checks if name in v
                      for path, text in check(v[name])] if isinstance(v, dict) else ()


def _no_additional_properties(allowed, schema):
    if allowed is not False:
        raise ValueError("additionalProperties can only be false here")
    known = schema["properties"].keys()

    def check(v):
        extra = [repr(k) for k in sorted(v, key=str) if k not in known] if isinstance(v, dict) else ()
        return [((), f"Additional properties are not allowed ({', '.join(extra)} "
                     f"{'was' if len(extra) == 1 else 'were'} unexpected)")] if extra else ()
    return check


def _items(schema, _):
    check = compile_schema(schema)
    return lambda v: [((k, *path), text) for k, x in enumerate(v) for path, text in check(x)] \
        if isinstance(v, list) else ()


def _all_of(schemas, _):
    checks = [compile_schema(s) for s in schemas]
    return lambda v: [error for check in checks for error in check(v)]


def _if(condition, schema):
    test, then = compile_schema(condition), compile_schema(schema["then"])
    return lambda v: () if test(v) else then(v)


_KEYWORDS = {
    "type": _type, "required": _required, "properties": _properties, "additionalProperties": _no_additional_properties,
    "items": _items, "allOf": _all_of, "if": _if,
    "enum": lambda values, _: lambda v: () if v in values else [((), f"{v!r} is not one of {values!r}")],
    "const": lambda value, _: lambda v: () if v == value else [((), f"{value!r} was expected")],
    "pattern": _rule("string", lambda v, pattern: not re.search(pattern, v), "{!r} does not match {!r}"),
    "minLength": _rule("string", lambda v, least: len(v) < least, "{!r} is too short"),
    "minItems": _rule("array", lambda v, least: len(v) < least, "{!r} is too short"),
    "maxItems": _rule("array", lambda v, most: len(v) > most, "{!r} is too long"),
    "minimum": _rule("number", lambda v, least: v < least, "{!r} is less than the minimum of {!r}"),
    "maximum": _rule("number", lambda v, most: v > most, "{!r} is greater than the maximum of {!r}"),
    "exclusiveMinimum": _rule("number", lambda v, least: v <= least, "{!r} is less than or equal to the minimum of {!r}"),
}


def compile_schema(schema):
    """``check(value)`` for one schema: a list of (path, message), empty when the value is valid."""
    checks = [_KEYWORDS[word](argument, schema) for word, argument in schema.items() if word not in _ANNOTATIONS]
    return lambda v: [error for check in checks for error in check(v)]
