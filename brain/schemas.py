import inspect
import types
from typing import Any, Callable, Union, get_args, get_origin


def _python_type_to_schema(ann: Any, uppercase: bool) -> dict:
    origin = get_origin(ann)
    if origin is Union or isinstance(ann, types.UnionType):
        non_none = [a for a in get_args(ann) if a is not type(None)]
        ann = non_none[0] if non_none else str
        origin = get_origin(ann)

    def _t(name: str) -> str:
        return name.upper() if uppercase else name.lower()

    if origin is list:
        args = get_args(ann)
        item_schema = _python_type_to_schema(args[0], uppercase) if args else {"type": _t("string")}
        return {"type": _t("array"), "items": item_schema}
    if ann is int:
        return {"type": _t("integer")}
    if ann is float:
        return {"type": _t("number")}
    if ann is bool:
        return {"type": _t("boolean")}
    return {"type": _t("string")}


def _extract_params_schema(fn: Callable, uppercase: bool) -> dict[str, Any]:
    sig = inspect.signature(fn)
    props: dict[str, dict] = {}
    required: list[str] = []
    for param_name, param in sig.parameters.items():
        props[param_name] = _python_type_to_schema(param.annotation, uppercase)
        if param.default is inspect.Parameter.empty:
            required.append(param_name)
    schema: dict[str, Any] = {
        "type": "OBJECT" if uppercase else "object",
        "properties": props,
    }
    if required:
        schema["required"] = required
    return schema


def build_gemini_tools(funcs: list[Callable]) -> list[dict]:
    declarations = [
        {
            "name": fn.__name__,
            "description": (fn.__doc__ or "").strip(),
            "parameters": _extract_params_schema(fn, uppercase=True),
        }
        for fn in funcs
    ]
    return [{"functionDeclarations": declarations}]


def build_openai_tools(funcs: list[Callable]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": fn.__name__,
                "description": (fn.__doc__ or "").strip(),
                "parameters": _extract_params_schema(fn, uppercase=False),
            },
        }
        for fn in funcs
    ]
