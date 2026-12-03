"""A small JSON Schema validator for PaperPlane's data files (schema/*.schema.json).

Only the subset of JSON Schema 2020-12 the schemas use (KEYWORDS; $ref within a file or to another file of the same
folder). A schema with any other keyword is refused when it is loaded, so an unknown keyword never passes silently;
annotations (ANNOTATIONS) are skipped. A pattern written ^...$ must match the whole value (re.fullmatch of the part
between), since JSON Schema's $ has no "before a final newline" as Python's has; any other pattern is searched.

Not a script. Host only; standard library.
"""

from __future__ import annotations

import json
import os
import re

ANNOTATIONS = {"$schema", "$id", "$defs", "title", "description", "$comment"}
KEYWORDS = {"type", "const", "enum", "pattern", "minLength", "maxLength", "minimum", "maximum", "items", "minItems",
            "maxItems", "uniqueItems", "properties", "required", "additionalProperties", "propertyNames", "anyOf",
            "allOf", "$ref"}
TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


class SchemaError(ValueError):
    """The schema itself is wrong (an unknown keyword, a bad $ref)."""


class Schemas:
    """The schema files of one folder, loaded once each."""

    def __init__(self, folder: str):
        self.folder = folder
        self.files = {}

    def file(self, name: str) -> dict:
        if name not in self.files:
            if os.path.basename(name) != name or not name.endswith(".schema.json"):
                raise SchemaError(f"$ref to {name!r}: only a .schema.json file of {self.folder}")
            with open(os.path.join(self.folder, name), encoding="utf-8") as fh:
                self.files[name] = json.load(fh)
            self.walk(self.files[name], name, "")
        return self.files[name]

    def walk(self, node, base: str, at: str) -> None:
        """Every subschema of a file (at: its place, for the message): only known keywords and types, and every
        $ref resolves. Raises SchemaError."""
        if isinstance(node, bool):
            return
        if not isinstance(node, dict):
            raise SchemaError(f"{base}{at or ' (top)'}: a schema is an object or a boolean")
        check_keywords(node, f"{base}{at}")
        if "type" in node:
            kinds = node["type"] if isinstance(node["type"], list) else [node["type"]]
            unknown = [k for k in kinds if k not in TYPES]
            if unknown:
                raise SchemaError(f"{base}{at}: types this validator does not know: {unknown}")
        if "$ref" in node:
            self.resolve(node["$ref"], base)
        for key in ("$defs", "properties"):
            for name, sub in node.get(key, {}).items():
                self.walk(sub, base, f"{at}/{key}/{name}")
        for key in ("items", "additionalProperties", "propertyNames"):
            if key in node:
                self.walk(node[key], base, f"{at}/{key}")
        for key in ("anyOf", "allOf"):
            for i, sub in enumerate(node.get(key, ())):
                self.walk(sub, base, f"{at}/{key}/{i}")

    def resolve(self, ref: str, base: str) -> tuple:
        """(schema, its file) for a $ref seen in base."""
        name, _, pointer = ref.partition("#")
        name = name or base
        node = self.file(name)
        for part in [p for p in pointer.split("/") if p]:
            if not isinstance(node, dict) or part not in node:
                raise SchemaError(f"$ref {ref!r} in {base}: no {part!r}")
            node = node[part]
        return node, name


def check_keywords(schema: dict, where: str) -> None:
    unknown = set(schema) - KEYWORDS - ANNOTATIONS
    if unknown:
        raise SchemaError(f"{where}: keywords this validator does not know: {sorted(unknown)}")


def _match(pattern: str, value: str) -> bool:
    if len(pattern) >= 2 and pattern[0] == "^" and pattern[-1] == "$" and not pattern.endswith("\\$"):
        return re.fullmatch(pattern[1:-1], value) is not None
    return re.search(pattern, value) is not None


def _equal(a, b) -> bool:
    """JSON equality: true is not 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def errors(instance, schema, schemas: Schemas, base: str, path: str = "", partial: bool = False) -> list:
    """Every way instance fails schema (a list of "path: why" texts; empty: it passes). partial: required keys may be
    missing (a part that is merged with others before it is used whole), below the top as well."""
    if schema is True or schema == {}:
        return []
    if schema is False:
        return [f"{path or '(top)'}: not allowed here"]
    check_keywords(schema, base)
    where = path or "(top)"
    out = []
    if "$ref" in schema:
        target, file = schemas.resolve(schema["$ref"], base)
        out += errors(instance, target, schemas, file, path, partial)
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if any(k not in TYPES for k in kinds):
            raise SchemaError(f"{base}: types this validator does not know: {[k for k in kinds if k not in TYPES]}")
        if not any(TYPES[k](instance) for k in kinds):
            return out + [f"{where}: {json.dumps(instance)[:60]} is not {' or '.join(kinds)}"]
    if "const" in schema and not _equal(instance, schema["const"]):
        out.append(f"{where}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and not any(_equal(instance, e) for e in schema["enum"]):
        out.append(f"{where}: {json.dumps(instance)[:60]} is not one of {json.dumps(schema['enum'])}")
    if isinstance(instance, str):
        if "pattern" in schema and not _match(schema["pattern"], instance):
            out.append(f"{where}: {instance[:60]!r} does not match {schema['pattern']}")
        if len(instance) < schema.get("minLength", 0) or len(instance) > schema.get("maxLength", len(instance)):
            out.append(f"{where}: {len(instance)} characters, out of range")
    if TYPES["integer"](instance):
        if instance < schema.get("minimum", instance) or instance > schema.get("maximum", instance):
            out.append(f"{where}: {instance} is out of range {schema.get('minimum', '')}..{schema.get('maximum', '')}")
    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0) or len(instance) > schema.get("maxItems", len(instance)):
            out.append(f"{where}: {len(instance)} items, out of range")
        if schema.get("uniqueItems") and any(_equal(a, b) for i, a in enumerate(instance) for b in instance[i + 1:]):
            out.append(f"{where}: an item is given twice")
        if "items" in schema:
            for i, item in enumerate(instance):
                out += errors(item, schema["items"], schemas, base, f"{path}[{i}]", partial)
    if isinstance(instance, dict):
        for key in () if partial else schema.get("required", ()):
            if key not in instance:
                out.append(f"{where}: {key} is missing")
        props = schema.get("properties", {})
        for key, value in instance.items():
            at = f"{path}.{key}" if path else key
            if "propertyNames" in schema:
                out += [e.replace(f"{at}:", f"{at} (the name):", 1)
                        for e in errors(key, schema["propertyNames"], schemas, base, at, partial)]
            if key in props:
                out += errors(value, props[key], schemas, base, at, partial)
            elif "additionalProperties" in schema:
                extra = schema["additionalProperties"]
                if extra is False:
                    out.append(f"{where}: {key} is not a key of this object")
                else:
                    out += errors(value, extra, schemas, base, at, partial)
    if "allOf" in schema:
        for sub in schema["allOf"]:
            out += errors(instance, sub, schemas, base, path, partial)
    if "anyOf" in schema:
        tries = [errors(instance, sub, schemas, base, path, partial) for sub in schema["anyOf"]]
        if all(tries):
            out.append(f"{where}: matches none of its forms ({'; or '.join(t[0] for t in tries)})")
    return out


def check(instance, schemas: Schemas, ref: str, partial: bool = False) -> list:
    """errors(instance) against the schema ref names ("device.schema.json" or "device.schema.json#/$defs/x")."""
    schema, file = schemas.resolve(ref, ref.partition("#")[0])
    return errors(instance, schema, schemas, file, partial=partial)
