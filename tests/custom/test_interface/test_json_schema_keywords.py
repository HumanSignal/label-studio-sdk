"""Which JSON schemas `json_schema_to_pydantic` accepts, and the models it generates from them."""
import ast
import json
from xml.sax.saxutils import quoteattr

import pytest
from label_studio_sdk._extensions.label_studio_tools.core.utils.json_schema import (
    UnsupportedJSONSchemaError,
    _generate_model_code,
    json_schema_to_pydantic,
)
from label_studio_sdk.label_interface import control_tags
from label_studio_sdk.label_interface.interface import LabelInterface

TEXT = {"type": "string"}


def model_code(schema):
    return _generate_model_code(json.dumps(schema))


def with_field(schema, **root):
    return {"type": "object", "properties": {"field": schema}, **root}


@pytest.mark.parametrize("wrap", [
    pytest.param(lambda s: {"type": "object", "properties": {"other": TEXT}, **s}, id="root"),
    pytest.param(lambda s: with_field({**TEXT, **s}), id="property"),
    pytest.param(lambda s: with_field({"type": "object", "properties": {"inner": {**TEXT, **s}}}), id="nested_property"),
    pytest.param(lambda s: with_field({"type": "array", "items": {**TEXT, **s}}), id="items"),
    pytest.param(lambda s: with_field({"type": "array", "items": [TEXT, {**TEXT, **s}]}), id="items_list"),
    pytest.param(lambda s: with_field({"oneOf": [TEXT, {"type": "number", **s}]}), id="one_of"),
    pytest.param(lambda s: with_field({"anyOf": [TEXT, {"type": "number", **s}]}), id="any_of"),
    pytest.param(lambda s: with_field({"allOf": [{**TEXT, **s}]}), id="all_of"),
    pytest.param(lambda s: with_field({"type": "object", "additionalProperties": {**TEXT, **s}}), id="additional_properties"),
    pytest.param(lambda s: with_field({"type": "object", "unevaluatedProperties": {**TEXT, **s}}), id="unevaluated_properties"),
    pytest.param(lambda s: with_field({"type": "object", "patternProperties": {"^a": {**TEXT, **s}}}), id="pattern_properties"),
    pytest.param(lambda s: with_field({"type": "object", "propertyNames": {"pattern": "^a", **s}}), id="property_names"),
    pytest.param(lambda s: with_field({"$ref": "#/$defs/d"}, **{"$defs": {"d": {**TEXT, **s}}}), id="defs"),
    pytest.param(lambda s: with_field({"$ref": "#/definitions/d"}, definitions={"d": {**TEXT, **s}}), id="definitions"),
    pytest.param(lambda s: with_field({"$ref": "#/$defs/d", **s}, **{"$defs": {"d": TEXT}}), id="next_to_ref"),
])
@pytest.mark.parametrize("keyword", ["madeUpKeyword", "x-made-up", "Type", "__made_up__", ""])
def test_unknown_keyword_is_refused_at_every_level(wrap, keyword):
    with json_schema_to_pydantic(wrap({})):
        pass  # the schema is fine without the keyword
    with pytest.raises(UnsupportedJSONSchemaError, match=f'unknown keyword "{keyword}"'):
        with json_schema_to_pydantic(wrap({keyword: "some value"})):
            pass


def test_error_names_the_keyword_and_the_field_but_not_the_value():
    schema = with_field({"type": "object", "properties": {"score": {"type": "number", "madeUpKeyword": "some value"}}})
    with pytest.raises(UnsupportedJSONSchemaError) as error:
        model_code(schema)
    assert str(error.value) == (
        'The output schema is not supported: unknown keyword "madeUpKeyword" at "field > score".'
    )


def test_error_can_be_stored_and_sent():
    with pytest.raises(UnsupportedJSONSchemaError) as error:
        model_code({"type": "object", "properties": {"a\u0000": {**TEXT, "made\ud800up": 1}}})
    assert str(error.value) == 'The output schema is not supported: unknown keyword "made?up" at "a?".'


def test_keywords_are_checked_before_code_is_generated():
    with pytest.raises(UnsupportedJSONSchemaError):
        _generate_model_code('{"type": "object", "properties": {}, "madeUpKeyword": 1}')


@pytest.mark.parametrize("name", ["madeUpKeyword", "type", "properties", "$ref", "$defs", "items", "required", "title"])
def test_field_and_definition_names_are_not_keywords(name):
    schema = {
        "type": "object",
        "properties": {name: TEXT, "other": {"$ref": f"#/$defs/{name}"}},
        "required": [name],
        "$defs": {name: {"type": "object", "properties": {name: {"type": "integer"}}, "required": [name]}},
    }
    with json_schema_to_pydantic(schema) as Model:
        value = {name: "text", "other": {name: 3}}
        assert Model.model_validate(value).model_dump(by_alias=True) == value


@pytest.mark.parametrize("ignored", [
    {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "https://example.com/s", "$comment": "note"},
    {"readOnly": True, "writeOnly": False, "externalDocs": {"url": "https://example.com"}},
    {"dependsOn": {"field": "other", "paramKey": "a"}, "$param": "labels", "x-ls-type": "choices"},
    {"if": {"madeUpKeyword": 1}, "then": {"madeUpKeyword": 1}, "else": {}, "not": {"enum": ["a"]}},
    {"description": None, "maxLength": None, "oneOf": None},
], ids=["identity", "annotations", "label_studio", "conditions", "null_values"])
def test_ignored_keywords_do_not_change_the_model(ignored):
    assert model_code(with_field({**TEXT, **ignored})) == model_code(with_field(TEXT))


def test_supported_keywords_still_validate():
    schema = {
        "type": "object",
        "properties": {
            "score": {"type": "number", "minimum": 0, "exclusiveMaximum": 10, "multipleOf": 0.5},
            "code": {"type": ["string", "null"], "pattern": "^[a-z]+$", "maxLength": "5"},
            "kind": {"const": "a"},
            "tags": {"type": "array", "items": {"enum": ["x", "y", 1]}, "minItems": 1, "maxItems": 2},
            "extra": {"type": "object", "additionalProperties": {"type": "integer"}},
            "either": {"oneOf": [{"type": "integer"}, {"type": "array", "items": TEXT}]},
            "closed": {"type": "object", "properties": {"a": TEXT}, "additionalProperties": False},
        },
        "required": ["score", "tags"],
    }
    good = {"score": 9.5, "code": "abc", "kind": "a", "tags": ["x", 1], "extra": {"n": 1}, "either": ["t"], "closed": {"a": "b"}}
    with json_schema_to_pydantic(schema) as Model:
        assert Model.model_validate(good).model_dump() == good
        for bad in (
            {"score": 10}, {"score": 1.2}, {"code": "ABC"}, {"code": "abcdef"}, {"kind": "b"}, {"tags": []},
            {"tags": ["z"]}, {"extra": {"n": "text"}}, {"either": "text"}, {"closed": {"b": "c"}}, {"score": None},
        ):
            with pytest.raises(ValueError):
                Model.model_validate({**good, **bad})


@pytest.mark.parametrize("schema", [
    with_field("string"),
    with_field(None),
    with_field({**TEXT, "required": True}),
    with_field({**TEXT, "description": 5}),
    with_field({**TEXT, "enum": "a"}),
    with_field({**TEXT, "maxLength": "long"}),
    with_field({**TEXT, "type": {"a": 1}}),
    with_field({**TEXT, "$ref": {"a": 1}}),
    with_field({"type": "object", "properties": ["a"]}),
    with_field({"oneOf": TEXT}),
    with_field(TEXT, required=[{"allOf": ["field"]}]),
    ["not a schema"],
    True,
])
def test_wrong_shapes_are_refused_with_a_message(schema):
    with pytest.raises(UnsupportedJSONSchemaError, match="The output schema is not supported"):
        model_code(schema)


def test_nesting_is_limited():
    def nested(levels):
        schema = TEXT
        for _ in range(levels):
            schema = {"type": "array", "items": schema}
        return with_field(schema)

    model_code(nested(20))
    with pytest.raises(UnsupportedJSONSchemaError, match="nested levels"):
        model_code(nested(200))


NODE = {"type": "object", "properties": {"name": TEXT, "children": {"type": "array", "items": {"$ref": "#/$defs/node"}}}}


@pytest.mark.parametrize("schema, value", [
    (with_field({"$ref": "#/$defs/node"}, **{"$defs": {"node": NODE}}), {"name": "a", "children": [{"name": "b", "children": []}]}),
    (with_field({"$ref": "#/definitions/n"}, definitions={"n": {"type": "integer"}}), 3),
    ({"type": "object", "properties": {"first": TEXT, "field": {"$ref": "#/properties/first"}}}, "text"),
    ({"type": "object", "properties": {"field": {"oneOf": [{"type": "integer"}, TEXT]}, "b": {"$ref": "#/properties/field/oneOf/0"}}}, "a"),
    (with_field({"$ref": "#/$defs/a~1b~0c"}, **{"$defs": {"a/b~c": {"type": "integer"}, "a": TEXT}}), 3),
    # A reference to something that is not there is read as any value.
    (with_field({"type": "object", "properties": {"a": {"$ref": "#/$defs/n"}}, "$defs": {"n": {"type": "integer"}}}), {"a": "any"}),
    (with_field({"type": "object", "properties": {"a": {"$ref": "#/properties/b"}, "b": TEXT}}), {"a": 1.5, "b": "text"}),
    (with_field({"$ref": "#/$defs/MyModel", "description": "text"}), [1, "any"]),
], ids=["recursive", "definitions", "property", "list_member", "escaped", "missing_definition", "missing_field", "missing_reserved"])
def test_references_inside_the_schema(schema, value):
    with json_schema_to_pydantic(schema) as Model:
        assert Model.model_validate({"field": value}).model_dump(exclude_unset=True, mode="json") == {"field": value}


@pytest.mark.parametrize("reference", [
    "other.json", "./other.json#/$defs/a", "/tmp/other.json", "file:///tmp/other.json", "http://example.com/other.json",
    "https://example.com/other.json#/$defs/a", "//example.com/other.json", "", "#a", "#/", "#/$defs", "#/$defs/",
    "#//$defs/a", "#/$defs//a", "#/%24defs/a", "#/$defs/~2a", "#/$defs/a?b", "#/$defs/a#b",
    # places that hold data, not schemas
    "#/$defs/a/default", "#/$defs/a/default/properties/n", "#/$defs/a/const", "#/$defs/a/enum/0", "#/$defs/a/examples/0",
    "#/$defs/a/%64efault", "#/$defs/slashed/default",
    # a schema that is left out of the model
    "#/$defs/a/if",
])
def test_references_elsewhere_are_refused(reference):
    data = {"type": "object", "properties": {"n": TEXT}}
    schema = with_field({"$ref": reference}, **{"$defs": {
        "a": {"if": TEXT, "default": data, "const": data, "enum": [data], "examples": [data]},
        "slashed": {"default": data},
        "slashed/default": TEXT,
    }})
    with pytest.raises(UnsupportedJSONSchemaError, match=r'"\$ref" must point to a definition in the same schema'):
        model_code(schema)


def test_references_start_from_the_closest_schema_with_an_identifier():
    control = {
        "$id": "https://example.com/form.json",
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/n"}},
        "$defs": {"n": {"type": "integer"}},
    }
    with json_schema_to_pydantic(with_field(control)) as Model:
        assert Model.model_validate({"field": {"a": 1}}).model_dump() == {"field": {"a": 1}}
        with pytest.raises(ValueError):
            Model.model_validate({"field": {"a": "text"}})


@pytest.mark.parametrize("identifier, starts_at", [
    ("form.json", "field"), ("https://example.com/form", "field"), ("#form", "root"), ("", "root"),
    ("urn:form", "root"), ("URN:form", "root"), ("tag:example.com,2020:form", "root"),
])
def test_identifier_decides_where_references_start(identifier, starts_at):
    schema = {
        "type": "object",
        "properties": {
            "value": {"type": "integer"},
            "field": {
                "$id": identifier, "type": "object", "properties": {"value": TEXT, "a": {"$ref": "#/properties/value"}},
            },
        },
    }
    with json_schema_to_pydantic(schema) as Model:
        assert Model.model_validate({"field": {"a": "text" if starts_at == "field" else 1}})
        with pytest.raises(ValueError):
            Model.model_validate({"field": {"a": 1 if starts_at == "field" else "text"}})
    del schema["properties"]["field"]["properties"]["value"]
    if starts_at == "field":  # nothing there, even if the root has a field with that name
        with json_schema_to_pydantic(schema) as Model:
            assert Model.model_validate({"field": {"a": "text"}})


CAT_OR_DOG = {
    "Cat": {"type": "object", "properties": {"kind": TEXT, "name": TEXT}},
    "Dog": {"type": "object", "properties": {"kind": TEXT, "size": {"type": "integer"}}},
}


def test_discriminator_and_its_references():
    def schema(mapping):
        choice = {"oneOf": [{"$ref": "#/$defs/Cat"}, {"$ref": "#/$defs/Dog"}]}
        return with_field({**choice, "discriminator": {"propertyName": "kind", "mapping": mapping}}, **{"$defs": CAT_OR_DOG})

    with json_schema_to_pydantic(schema({"cat": "#/$defs/Cat", "dog": "#/$defs/Dog"})) as Model:
        assert Model.model_validate({"field": {"kind": "dog", "size": 2}}).field.size == 2
        for wrong in ({"size": 2}, {"kind": "bird"}):
            with pytest.raises(ValueError):
                Model.model_validate({"field": wrong})
    for target in ("other.json", "#/$defs", "#/$defs/missing"):
        for tag in ("cat", "$ref"):
            with pytest.raises(UnsupportedJSONSchemaError):
                model_code(schema({tag: target}))


def test_discriminator_can_be_only_a_name():
    cat, dog = (
        {"type": "object", "properties": {"kind": {"enum": kinds}}, "required": ["kind"]}
        for kinds in (["cat", "kitten"], ["dog", "puppy"])
    )
    with json_schema_to_pydantic(with_field({"oneOf": [cat, dog], "discriminator": "kind"})) as Model:
        for kind in ("cat", "kitten", "dog", "puppy"):
            assert Model.model_validate({"field": {"kind": kind}}).field.kind == kind
        with pytest.raises(ValueError):
            Model.model_validate({"field": {"kind": "bird"}})


@pytest.mark.parametrize("pairs", [
    {"items": False, "prefixItems": [TEXT, {"type": "integer"}], "minItems": 2, "maxItems": 2},
    {"items": [TEXT, {"type": "integer"}], "additionalItems": False, "minItems": 2},
])
def test_arrays_with_one_schema_per_position(pairs):
    with json_schema_to_pydantic(with_field({"type": "array", **pairs})) as Model:
        assert list(Model.model_validate({"field": ["a", 1]}).field) == ["a", 1]
        with pytest.raises(ValueError):
            Model.model_validate({"field": ["a", 1, 2]})


def test_definition_with_the_name_of_the_response_model_is_refused():
    control = {"type": "object", "properties": {"a": {"$ref": "#/properties/field/$defs/my_model"}}, "$defs": {"my_model": CAT_OR_DOG["Cat"]}}
    with pytest.raises(UnsupportedJSONSchemaError, match='reserved name "MyModel"'):
        model_code(with_field(control))
    # A field may have that name.
    with json_schema_to_pydantic({"type": "object", "properties": {"MyModel": CAT_OR_DOG["Cat"], "b": TEXT}}) as Model:
        assert set(Model.model_fields) == {"MyModel", "b"}


@pytest.mark.parametrize("names", [
    ["\uff4dodel_config"], ["\uff4dodel_fields"], ["\uff43opy"], ["Key", "\uff2bey"],
], ids=ascii)
def test_field_names_python_would_normalize_to_reserved_ones_are_refused(names):
    with pytest.raises(UnsupportedJSONSchemaError, match="reserved or used twice"):
        model_code({"type": "object", "properties": {name: {"type": "object", "default": {}} for name in names}})


@pytest.mark.parametrize("name", ["\uff2dyModel", "\uff22aseModel", "\uff21ny", "\U0001d422nt"], ids=ascii)
def test_definition_names_python_would_normalize_to_other_ones_are_refused(name):
    definition = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
    schema = with_field({"$ref": f"#/$defs/{name}"}, **{"$defs": {name: definition}})
    schema["properties"]["any"] = {}
    with pytest.raises(UnsupportedJSONSchemaError, match="reserved or used twice"):
        model_code(schema)


@pytest.mark.parametrize("name", ["int", "Warning", "Exception", "list", "BaseModel", "Any", "\u540d\u524d"], ids=ascii)
def test_other_definition_names_keep_working(name):
    definition = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
    schema = with_field({"$ref": f"#/$defs/{name}"}, **{"$defs": {name: definition}})
    schema["properties"]["any"] = {}
    with json_schema_to_pydantic(schema) as Model:
        assert Model.model_validate({"field": {"value": 1}, "any": "a"}).field.value == 1


@pytest.mark.parametrize("name", ["model_config", "copy", "_private", "\u540d\u524d", "\uff11\u756a", "a b"], ids=ascii)
def test_other_field_names_keep_working(name):
    with json_schema_to_pydantic({"type": "object", "properties": {name: TEXT}, "required": [name]}) as Model:
        assert Model.model_validate({name: "text"}).model_dump(by_alias=True) == {name: "text"}


def nested_list(levels):
    return [nested_list(levels - 1)] if levels else []


@pytest.mark.parametrize("schema", [
    with_field({**TEXT, "pattern": "("}),
    with_field({**TEXT, "examples": nested_list(250)}),
    with_field({"$ref": "#/properties/field", "minItems": 1}),
    with_field({"$ref": "#/$defs/v1.label"}, **{"$defs": {"v1.label": {"type": "object", "properties": {"a": TEXT}}}}),
], ids=["invalid_pattern", "nested_data", "reference_to_itself", "dotted_definition"])
def test_schema_that_cannot_be_converted_has_a_readable_error(schema):
    with pytest.raises(UnsupportedJSONSchemaError, match="could not be converted to a response model"):
        with json_schema_to_pydantic(schema):
            pass


def test_errors_of_the_caller_are_not_changed():
    with pytest.raises(KeyError):
        with json_schema_to_pydantic(with_field(TEXT)):
            raise KeyError("from the caller")


def test_reference_in_a_default_value_is_only_a_value():
    schema = with_field({"type": "object", "default": {"$ref": "other.json"}})
    with json_schema_to_pydantic(schema) as Model:
        assert Model().model_dump() == {"field": {"$ref": "other.json"}}


MARKER = "AUTHOR_TEXT"
QUOTES = ["'", '"', "'''", '"""', "\\", "\\'", '\\"', "\n", "\r", "\u2028", "\\N{DASH}", "{{ x }}", "{% x %}", "#", ")", "]"]
AUTHOR_TEXTS = [
    *[f"a{q}{MARKER}" for q in QUOTES],
    *[f"{q}+{MARKER}+{q}" for q in QUOTES],
    *[f"{q}\n    {MARKER} = 1\n{q}" for q in QUOTES],
    f"{MARKER}\\", "__class__", "class", "BaseModel", "",
]

TEXT_PLACES = {
    "title": lambda t: with_field({**TEXT, "title": t}, title=t),
    "description": lambda t: with_field({"type": "object", "description": t, "properties": {"a": {**TEXT, "description": t}}}, description=t),
    "property_name": lambda t: {"type": "object", "properties": {t: {"type": "object", "properties": {t: TEXT}}}, "required": [t]},
    "definition_name": lambda t: with_field({"$ref": "#/$defs/d"}, **{"$defs": {"d": TEXT, t: {"type": "object", "title": t, "properties": {t: TEXT}}}}),
    "referenced_name": lambda t: with_field({"$ref": f"#/$defs/{t}"}, **{"$defs": {t: {"type": "object", "properties": {"a": TEXT}}}}),
    "discriminator": lambda t: with_field({"oneOf": [{"$ref": "#/$defs/Cat"}, {"$ref": "#/$defs/Dog"}], "discriminator": {"propertyName": t, "mapping": {t: "#/$defs/Cat"}}}, **{"$defs": CAT_OR_DOG}),
    "discriminator_name": lambda t: with_field({"oneOf": [CAT_OR_DOG["Cat"], CAT_OR_DOG["Dog"]], "discriminator": t}),
    "content_encoding": lambda t: with_field({**TEXT, "contentEncoding": t, "contentMediaType": t}),
    "enum": lambda t: with_field({"type": "string", "enum": [t, "b"]}),
    "enum_object": lambda t: with_field({"enum": [{t: t}, "b"]}),
    "const": lambda t: with_field({"const": t}),
    "default": lambda t: with_field({**TEXT, "default": t}),
    "default_object": lambda t: with_field({"type": "object", "properties": {"a": TEXT}, "default": {t: [t]}}),
    "default_date": lambda t: with_field({**TEXT, "format": "date-time", "default": t}),
    "examples": lambda t: with_field({**TEXT, "examples": [t, {t: t}], "example": t}),
    "pattern": lambda t: with_field({"type": "array", "items": {**TEXT, "pattern": t}}),
    "pattern_property": lambda t: with_field({"type": "object", "patternProperties": {t: TEXT}}),
    "property_names": lambda t: with_field({"type": "object", "propertyNames": {"enum": [t]}}),
    "format": lambda t: with_field({**TEXT, "format": t}),
    "type": lambda t: with_field({"type": [t, "null"]}),
    "required": lambda t: with_field({"type": "object", "required": [t]}, required=[t]),
}


def assert_only_declares_models(code):
    """The code holds nothing but imports, model classes, their fields and calls that describe a field."""
    tree = ast.parse(code)
    models = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    calls = {"Field", "ConfigDict", "constr", "conint", "confloat", "conlist", "float", "model_validate", "model_rebuild"}
    for node in tree.body:
        assert isinstance(node, (ast.ImportFrom, ast.ClassDef)) or ast.unparse(node).endswith(".model_rebuild()")
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module in {"__future__", "typing", "pydantic", "enum", "uuid", "datetime", "pathlib"}
        elif isinstance(node, ast.ClassDef):
            assert {ast.unparse(base).split("[")[0] for base in node.bases} <= {"BaseModel", "RootModel", *models}
            assert all(isinstance(item, (ast.AnnAssign, ast.Assign, ast.Expr, ast.Pass)) for item in node.body)
            assert all(isinstance(item.value, ast.Constant) for item in node.body if isinstance(item, ast.Expr))
        elif isinstance(node, ast.Call):
            assert ast.unparse(node.func).split(".")[-1] in calls
        elif isinstance(node, ast.Name):
            assert node.id != MARKER
        assert not isinstance(node, (ast.Import, ast.FunctionDef, ast.Lambda, ast.NamedExpr))


@pytest.mark.parametrize("place", TEXT_PLACES)
def test_author_text_stays_text(place):
    generated = 0
    for text in AUTHOR_TEXTS:
        try:
            code = model_code(TEXT_PLACES[place](text))
        except UnsupportedJSONSchemaError:
            assert place == "referenced_name"  # some names cannot be written in a reference
            continue
        assert_only_declares_models(code)
        generated += 1
    assert generated > len(AUTHOR_TEXTS) / 2


@pytest.mark.parametrize("text", [text for text in AUTHOR_TEXTS if text])
def test_author_text_keeps_its_value(text):
    schema = {
        "type": "object",
        "properties": {
            "choice": {"type": "string", "enum": [text, "b"], "description": text},
            "filled": {"type": "string", "default": text},
        },
    }
    with json_schema_to_pydantic(schema) as Model:
        assert Model(choice=text).model_dump() == {"choice": text, "filled": text}
        assert Model.model_fields["choice"].description == text


@pytest.mark.parametrize("text", [f"a{q}{MARKER}" for q in ("'", '"', "'''", '"""', "\\", ")", "#", "{{ x }}")])
def test_label_values_and_control_names_stay_text(text):
    quoted = quoteattr(text)
    interface = LabelInterface(f"""
        <View>
          <Text name="text" value="$text"/>
          <Choices name={quoted} toName="text" required="true"><Choice value={quoted}/><Choice value="b"/></Choices>
          <Labels name="spans" toName="text"><Label value={quoted}/></Labels>
        </View>
    """)
    schema = interface.to_json_schema()
    assert_only_declares_models(model_code(schema))
    with json_schema_to_pydantic(schema) as Model:
        assert Model.model_validate({text: text}).model_dump(by_alias=True, exclude_unset=True) == {text: text}


@pytest.mark.parametrize("choice", ["single", "multiple"])
@pytest.mark.parametrize("class_name", sorted(set(control_tags._TAG_TO_CLASS.values())))
def test_schema_of_every_control_tag_is_supported(class_name, choice):
    tag = getattr(control_tags, class_name)(
        name="field",
        to_name=["first", "second"],
        tag=class_name.removesuffix("Tag"),
        attr={"choice": choice},
        labels=["a", "b"],
    )
    with json_schema_to_pydantic(with_field(tag.to_json_schema())) as Model:
        assert "field" in Model.model_fields
