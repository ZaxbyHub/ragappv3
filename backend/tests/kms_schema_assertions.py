"""Assertions for the JSON Schema subset emitted by KMS response models."""

_JSON_TYPES = {
    "null": (type(None),),
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
}
_SUPPORTED = {
    "type",
    "title",
    "description",
    "properties",
    "required",
    "items",
    "anyOf",
    "additionalProperties",
}


def resolve_kms_schema(schema, document):
    while "$ref" in schema:
        if schema.keys() != {"$ref"}:
            raise RuntimeError("schema reference has unsupported sibling keywords")
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            raise RuntimeError(f"unsupported schema reference: {ref!r}")
        schema = document
        for part in ref[2:].split("/"):
            schema = schema[part.replace("~1", "/").replace("~0", "~")]
    return schema


def assert_kms_schema(value, schema, document):
    schema = resolve_kms_schema(schema, document)
    unsupported = schema.keys() - _SUPPORTED
    if unsupported:
        raise RuntimeError(f"unsupported schema keywords: {sorted(unsupported)}")
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            try:
                assert_kms_schema(value, option, document)
            except AssertionError:
                continue
            break
        else:
            raise AssertionError(f"{value!r} does not match any allowed schema")

    type_name = schema.get("type")
    if type_name is None:
        return
    if type_name not in _JSON_TYPES:
        raise RuntimeError(f"unsupported schema type: {type_name!r}")
    assert type(value) in _JSON_TYPES[type_name], f"{value!r} is not a {type_name}"

    if type_name == "array":
        for item in value:
            assert_kms_schema(item, schema["items"], document)
    elif type_name == "object":
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            assert key in value, f"required field {key} missing"
        for key, item in value.items():
            if key in properties:
                assert_kms_schema(item, properties[key], document)
                continue
            additional = schema.get("additionalProperties", True)
            assert additional is not False, f"unexpected field {key}"
            if additional is not True:
                assert_kms_schema(item, additional, document)
