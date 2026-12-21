"""Validate a dashboard API response against contract v1's JSON Schemas.

    curl -s -H "Authorization: Bearer $QSE_ADMIN_TOKEN" localhost:8000/v1/dashboard/summary \\
        | python tools/contract_check.py summary
    python tools/contract_check.py usage response.json

The schemas are `contracts/dashboard-v1/<name>.schema.json` in TandemApp's tree
(`app/contracts/dashboard-v1/` for a copy of this file in the repository root's tools/), the
single source of truth the dashboard's mocks and this server are both held to. The validator is
the subset of JSON Schema those files use -- `type` (one or a list, `integer` excluding booleans),
`properties`, `required`, `additionalProperties` (false or a schema), `items`, `enum`, `const`,
`anyOf`/`oneOf`, numeric bounds, string length/pattern, array size/uniqueness, object size, and
`$ref` within a file or to a sibling file -- in the standard library, because the box has no pip.
Exit 1
and one line per violation, with its JSON path, when the document does not validate.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys

_TOP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: <tree>/contracts/dashboard-v1 (TandemApp's own tree), else <tree>/app/contracts/dashboard-v1 (a
#: copy of this file in the repository root's tools/)
ROOT = next((p for p in (os.path.join(_TOP, "contracts", "dashboard-v1"),
                         os.path.join(_TOP, "app", "contracts", "dashboard-v1")) if os.path.isdir(p)),
            os.path.join(_TOP, "contracts", "dashboard-v1"))

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def load(name: str, root: str = ROOT) -> dict:
    with open(os.path.join(root, name if name.endswith(".json") else f"{name}.schema.json")) as f:
        return json.load(f)


def _resolve(ref: str, doc: dict, root: str) -> tuple[dict, dict]:
    file, _, frag = ref.partition("#")
    base = load(file, root) if file else doc
    node = base
    for part in [p for p in frag.split("/") if p]:
        node = node[part]
    return node, base


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same_json(a, b) -> bool:
    """JSON equality: booleans are not numbers, and object key order is irrelevant."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if _number(a) and _number(b):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_json(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_json(x, y) for x, y in zip(a, b))
    return a == b


def validate(value, schema: dict, *, root: str = ROOT, doc: dict | None = None,
             path: str = "$") -> list[str]:
    doc = doc if doc is not None else schema
    if "$ref" in schema:
        node, base = _resolve(schema["$ref"], doc, root)
        return validate(value, node, root=root, doc=base, path=path)
    errs = []
    if "anyOf" in schema:
        tried = [validate(value, b, root=root, doc=doc, path=path) for b in schema["anyOf"]]
        if not schema["anyOf"] or all(tried):
            best = min(tried, key=len) if tried else []
            errs.append(f"{path}: matches no branch of anyOf" +
                        (f" ({best[0]})" if best else ""))
    if "oneOf" in schema:
        tried = [validate(value, b, root=root, doc=doc, path=path) for b in schema["oneOf"]]
        matches = sum(not e for e in tried)
        if matches != 1:
            if matches == 0 and tried:
                best = min(tried, key=len)
                errs.append(f"{path}: matches no branch of oneOf ({best[0]})")
            else:
                errs.append(f"{path}: matches {matches} branches of oneOf (expected one)")
    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_TYPES[x](value) for x in types):
            return [f"{path}: expected {'/'.join(types)}, got {type(value).__name__} {value!r:.60}"]
    if "const" in schema and not _same_json(value, schema["const"]):
        errs.append(f"{path}: expected {schema['const']!r}, got {value!r:.60}")
    if "enum" in schema and not any(_same_json(value, x) for x in schema["enum"]):
        errs.append(f"{path}: {value!r:.60} is not one of {schema['enum']}")
    if _number(value):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{path}: {value!r} is below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{path}: {value!r} is above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema:
            limit = schema["exclusiveMinimum"]
            if isinstance(limit, bool):
                if limit and "minimum" in schema and value <= schema["minimum"]:
                    errs.append(f"{path}: {value!r} is not above {schema['minimum']}")
            elif value <= limit:
                errs.append(f"{path}: {value!r} is not above {limit}")
        if "exclusiveMaximum" in schema:
            limit = schema["exclusiveMaximum"]
            if isinstance(limit, bool):
                if limit and "maximum" in schema and value >= schema["maximum"]:
                    errs.append(f"{path}: {value!r} is not below {schema['maximum']}")
            elif value >= limit:
                errs.append(f"{path}: {value!r} is not below {limit}")
        if schema.get("multipleOf"):
            mult = schema["multipleOf"]
            if not math.isfinite(value) or not math.isfinite(mult):
                errs.append(f"{path}: {value!r} is not a multiple of {mult}")
            else:
                quotient = value / mult
                if not math.isfinite(quotient) or \
                        not math.isclose(quotient, round(quotient), rel_tol=1e-9, abs_tol=1e-9):
                    errs.append(f"{path}: {value!r} is not a multiple of {mult}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{path}: string is shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path}: string is longer than {schema['maxLength']}")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errs.append(f"{path}: {value!r} does not match {schema['pattern']!r}")
    if isinstance(value, dict):
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            errs.append(f"{path}: object has fewer than {schema['minProperties']} properties")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errs.append(f"{path}: object has more than {schema['maxProperties']} properties")
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}: missing {k!r}")
        additional = schema.get("additionalProperties", True)
        patterns = schema.get("patternProperties", {})
        for k, v in value.items():
            matched = False
            if k in props:
                errs += validate(v, props[k], root=root, doc=doc, path=f"{path}.{k}")
                matched = True
            for pattern, subschema in patterns.items():
                if re.search(pattern, k):
                    errs += validate(v, subschema, root=root, doc=doc, path=f"{path}.{k}")
                    matched = True
            if not matched:
                if additional is False:
                    errs.append(f"{path}: unexpected {k!r}")
                elif isinstance(additional, dict):
                    errs += validate(v, additional, root=root, doc=doc, path=f"{path}.{k}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"{path}: array has fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{path}: array has more than {schema['maxItems']} items")
        if schema.get("uniqueItems"):
            for i, item in enumerate(value):
                if any(_same_json(item, earlier) for earlier in value[:i]):
                    errs.append(f"{path}[{i}]: duplicate array item")
                    break
        items = schema.get("items")
        if isinstance(items, list):
            for i, subschema in enumerate(items):
                if i < len(value):
                    errs += validate(value[i], subschema, root=root, doc=doc, path=f"{path}[{i}]")
            if schema.get("additionalItems") is False and len(value) > len(items):
                errs.append(f"{path}: additional array items are not allowed")
        elif isinstance(items, dict):
            for i, v in enumerate(value):
                errs += validate(v, items, root=root, doc=doc, path=f"{path}[{i}]")
    return errs


def check(value, name: str, root: str = ROOT) -> list[str]:
    return validate(value, load(name, root), root=root)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    name = sys.argv[1]
    raw = open(sys.argv[2]).read() if len(sys.argv) > 2 else sys.stdin.read()
    errs = check(json.loads(raw), name)
    for e in errs:
        print(e)
    print(f"{name}: {'valid' if not errs else f'{len(errs)} violations'}")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
