import ast
import builtins
import json
import types
import sys
import functools
import logging
import re
from typing import Type, Dict, Any, List, Set, Tuple, Generator
from pathlib import Path
from tempfile import TemporaryDirectory
from datamodel_code_generator import DataModelType, PythonVersion, LiteralType
from datamodel_code_generator.model import get_data_model_types
from datamodel_code_generator.parser.jsonschema import JsonSchemaParser
from pydantic import BaseModel
from contextlib import contextmanager
from urllib.parse import urljoin

logger = logging.getLogger(__name__)

# Keywords passed to the model generator, by the shape of their value.
_SUPPORTED_KEYWORDS = {
    **dict.fromkeys(
        (
            "additionalItems", "additionalProperties", "contains", "items", "propertyNames", "unevaluatedItems",
            "unevaluatedProperties",
        ),
        "schema",
    ),
    **dict.fromkeys(("allOf", "anyOf", "oneOf", "prefixItems"), "schema list"),
    **dict.fromkeys(("$defs", "definitions", "patternProperties", "properties"), "named schemas"),
    **dict.fromkeys(("contentEncoding", "contentMediaType", "description", "format", "pattern", "title"), "text"),
    **dict.fromkeys(
        (
            "exclusiveMaximum", "exclusiveMinimum", "maxContains", "maxItems", "maxLength", "maxProperties",
            "maximum", "minContains", "minItems", "minLength", "minProperties", "minimum", "multipleOf",
        ),
        "number",
    ),
    **dict.fromkeys(("deprecated", "nullable", "uniqueItems"), "flag"),
    **dict.fromkeys(("const", "default", "example", "examples"), "data"),
    "$ref": "reference",
    "discriminator": "discriminator",
    "enum": "data list",
    "required": "names",
    "type": "type",
}

# Keywords left out of the generated model: annotations, rules the generator does not apply, and Label Studio's own.
_IGNORED_KEYWORDS = frozenset({
    "$anchor", "$comment", "$id", "$schema", "$vocabulary", "contentSchema", "externalDocs", "readOnly", "writeOnly",
    "xml",
    "dependencies", "dependentRequired", "dependentSchemas", "else", "if", "not", "then",
    "$param", "dependsOn", "x-conditionalFields",
})
_IGNORED_PREFIX = "x-ls-"

_MAX_SCHEMA_DEPTH = 100  # keywords and names between the top level and a schema
_WRONG_REFERENCE = '"$ref" must point to a definition in the same schema'
_NOT_CONVERTED = "The output schema is not supported: it could not be converted to a response model."
# Percent-encoded and empty names are not accepted, so a reference reads the same here and in the generator.
_REFERENCE = re.compile(r"#(?:/(?:[^/%~#?]|~[01])+)*")


class UnsupportedJSONSchemaError(ValueError):
    """A JSON schema uses something `json_schema_to_pydantic` does not support. The message is meant for its author."""


def _supported_schema(json_schema: Any) -> Dict[str, Any]:
    """
    Copy a JSON schema keeping only supported keywords.

    Values of `enum`, `const`, `default` and `examples` are data and are copied as they are, which is why a reference
    may only point at a place visited here as a schema.

    Raises:
        UnsupportedJSONSchemaError: for an unknown keyword, a value of the wrong shape, or a reference that does not
            point at a schema in the same document.
    """
    schema_paths: Set[Tuple[str, ...]] = set()
    # each reference: the container and key holding it, the schema it is in, and the path it starts from,
    # and whether it is in the mapping of a discriminator
    references: List[Tuple[dict, str, Tuple[str, ...], Tuple[str, ...], bool]] = []

    def fail(problem: str, path: Tuple[str, ...]):
        names = " > ".join(name for name in path if name != "properties")
        place = f'at "{names[:200]}"' if names else "at the top level"
        message = f"The output schema is not supported: {problem} {place}."
        # The message is sent as JSON and stored as text: a null or an unpaired surrogate would break either.
        raise UnsupportedJSONSchemaError("".join(c if c.isprintable() else "?" for c in message))

    def copy_schema(schema: Any, path: Tuple[str, ...], base: Tuple[str, ...]) -> Any:
        if isinstance(schema, bool) and path:
            schema_paths.add(path)
            return schema
        if not isinstance(schema, dict):
            fail("expected a JSON object", path)
        if len(path) > _MAX_SCHEMA_DEPTH:
            fail("too many nested levels", path[:6])
        schema_paths.add(path)
        identifier = schema.get("$id")
        if isinstance(identifier, str) and identifier and not identifier.startswith("#"):
            # References in a schema with its own address start from that schema. As in the generator, an address
            # nothing can be joined to ("urn:form") sends them back to the top level.
            base = path if urljoin(identifier, "#a") != "#a" else ()

        copy = {}
        for keyword, value in schema.items():
            kind = _SUPPORTED_KEYWORDS.get(keyword)
            if kind is None:
                if keyword in _IGNORED_KEYWORDS or keyword.startswith(_IGNORED_PREFIX):
                    continue
                fail(f'unknown keyword "{keyword[:100]}"', path)
            if value is None and kind not in ("data", "type"):
                continue
            copy[keyword] = copy_value(keyword, kind, value, path, base)
            if kind == "reference":
                references.append((copy, keyword, path, base, False))
        return copy

    def copy_value(keyword: str, kind: str, value: Any, path: Tuple[str, ...], base: Tuple[str, ...]) -> Any:
        here = (*path, keyword)
        if kind == "data":
            return value
        if isinstance(value, list) and (kind == "schema list" or keyword == "items"):
            return [copy_schema(item, (*here, str(index)), base) for index, item in enumerate(value)]
        if kind == "schema":
            return copy_schema(value, here, base)
        if kind == "named schemas" and isinstance(value, dict):
            return {name: copy_schema(item, (*here, name), base) for name, item in value.items()}
        if kind == "data list" and isinstance(value, list):
            return value
        if kind == "names" and isinstance(value, list) and not any(isinstance(name, dict) for name in value):
            return [name for name in value if isinstance(name, str)]
        if kind in ("text", "reference") and isinstance(value, str):
            return value
        if kind == "number" and _is_number(value):
            return value
        if kind == "flag" and isinstance(value, (bool, int, str)):
            return value
        if kind == "type" and all(
            name is None or isinstance(name, str) for name in (value if isinstance(value, list) else [value])
        ):
            return value
        if kind == "discriminator" and isinstance(value, str):
            return value
        if kind == "discriminator" and isinstance(value, dict) and isinstance(value.get("propertyName"), str):
            mapping = value.get("mapping") or {}
            if isinstance(mapping, dict) and all(isinstance(target, str) for target in mapping.values()):
                mapping = dict(mapping)
                references.extend((mapping, tag, path, base, True) for tag in mapping)
                return {"propertyName": value["propertyName"], **({"mapping": mapping} if mapping else {})}
        return fail(f'wrong value for "{keyword}"', path)

    copy = copy_schema(json_schema, (), ())

    for container, key, path, base, in_mapping in references:
        reference = container[key]
        if not _REFERENCE.fullmatch(reference):
            fail(_WRONG_REFERENCE, path)
        names = (*base, *(name.replace("~1", "/").replace("~0", "~") for name in reference.split("/")[1:]))
        if names in schema_paths:
            container[key] = "#" + "".join("/" + name.replace("~", "~0").replace("/", "~1") for name in names)
            if not _REFERENCE.fullmatch(container[key]):
                fail(_WRONG_REFERENCE, path)
        elif not in_mapping and not _exists(json_schema, names):
            del container[key]  # nothing there: any value is accepted, as the generator does
        else:
            fail(_WRONG_REFERENCE, path)
    return copy


def _exists(document: Any, names: Tuple[str, ...]) -> bool:
    for name in names:
        if isinstance(document, list) and name.isdecimal() and int(name) < len(document):
            document = document[int(name)]
        elif isinstance(document, dict) and name in document:
            document = document[name]
        else:
            return False
    return True


def _is_number(value: Any) -> bool:
    if isinstance(value, (int, float)):
        return True
    try:
        float(value)
        return isinstance(value, str)
    except (TypeError, ValueError):
        return False


def _check_names(model_code: str) -> None:
    """
    Refuse names that Python would read as another name of the generated module or of the model class.

    The generator renames conflicting names, but it compares them before Python normalizes them: letters that only
    look different to the generator can still end up as the same name.
    """
    module = ast.parse(model_code)
    module_names = [alias.asname or alias.name for node in module.body if isinstance(node, ast.ImportFrom)
                    for alias in node.names]
    class_names = [node.name for node in module.body if isinstance(node, ast.ClassDef)]
    module_names += class_names
    problems = [name for name in module_names if module_names.count(name) > 1]
    problems += [name for name in class_names if name.islower() and hasattr(builtins, name)]  # types such as "int"
    for model in module.body:
        if isinstance(model, ast.ClassDef):
            names = [node.target.id for node in model.body if isinstance(node, ast.AnnAssign)]
            problems += [
                name for name in names if hasattr(BaseModel, name) or name.startswith("_") or names.count(name) > 1
            ]
    if problems:
        raise UnsupportedJSONSchemaError(
            f'The output schema is not supported: the name "{problems[0][:100]}" is reserved or used twice.'
        )


@functools.lru_cache(maxsize=128)
def _generate_model_code(json_schema_str: str, class_name: str = 'MyModel') -> str:
    # The parser only ever gets a schema that went through _supported_schema.
    json_schema_str = json.dumps(_supported_schema(json.loads(json_schema_str)))

    data_model_types = get_data_model_types(
        DataModelType.PydanticV2BaseModel,
        target_python_version=PythonVersion.PY_311
    )

    parser = JsonSchemaParser(
        json_schema_str,
        data_model_type=data_model_types.data_model,
        data_model_root_type=data_model_types.root_model,
        data_model_field_type=data_model_types.field_model,
        data_type_manager_type=data_model_types.data_type_manager,
        dump_resolve_reference_action=data_model_types.dump_resolve_reference_action,
        enum_field_as_literal=LiteralType.All,
        class_name=class_name,
        allow_remote_refs=False,
    )

    model_code = parser.parse()
    if not isinstance(model_code, str):  # several modules, for definition names with dots
        raise UnsupportedJSONSchemaError(_NOT_CONVERTED)
    if parser.model_resolver.references["#"].name != class_name:
        raise UnsupportedJSONSchemaError(
            f'The output schema is not supported: a definition has the reserved name "{class_name}" '
            'or is only a reference to itself.'
        )
    _check_names(model_code)
    return model_code

@contextmanager
def json_schema_to_pydantic(json_schema: dict, class_name: str = 'MyModel') -> Generator[Type[BaseModel], None, None]:
    """
    Convert a JSON schema to a Pydantic model and provide it as a context manager.

    Args:
        json_schema (dict): The JSON schema to convert.
        class_name (str, optional): The name of the generated Pydantic class. Defaults to 'MyModel'.

    Raises:
        UnsupportedJSONSchemaError: if the schema uses an unsupported keyword or reference.

    Example:
        ```python
        example_schema = {
            "type": "object",
            "properties": {
                "sentiment": {
                    "type": "string",
                    "description": "Sentiment of the text",
                    "enum": ["Positive", "Negative", "Neutral"],
                }
            },
            "required": ["sentiment"]
        }
        with json_schema_to_pydantic(example_schema) as ResponseModel:
            instance = ResponseModel(sentiment='Positive')
            print(instance.model_dump())
        ```
    """
    # Convert the JSON schema dictionary to a JSON string
    json_schema_str = json.dumps(json_schema)
    
    # Generate Pydantic model code from the JSON schema string
    logger.debug(f"Generating Pydantic model code from json schema: {json_schema_str}")
    # Create a unique module name using the id of the JSON schema string
    module_name = f'dynamic_module_{id(json_schema_str)}'
    
    # Create a new module object with the unique name and execute the generated model code in the context of the new module
    mod = types.ModuleType(module_name)

    try:
        # Register the module before executing the code: Pydantic (>= 2.14) looks the defining module up in
        # sys.modules while parametrized generics such as RootModel[List[...]] are created at import time.
        sys.modules[module_name] = mod
        try:
            exec(_generate_model_code(json_schema_str, class_name), mod.__dict__)
            model_class = getattr(mod, class_name)
        except UnsupportedJSONSchemaError:
            raise
        except Exception as e:
            raise UnsupportedJSONSchemaError(_NOT_CONVERTED) from e
        logger.debug(f"Generated Pydantic model: {model_class}")
        yield model_class
    finally:
        if module_name in sys.modules:
            del sys.modules[module_name]
        