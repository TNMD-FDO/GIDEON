"""Load the Legal frontend Functions by path, with a model API stand-in for the Pipe."""

import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType


class BaseModel:
    def __init__(self, **values: object) -> None:
        for name in type(self).__annotations__:
            setattr(self, name, values[name] if name in values else getattr(type(self), name))


def Field(*, default: object, description: str) -> object:
    return default


def load_pipe(path: Path) -> ModuleType:
    spec = spec_from_file_location("legal_pipe", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    stand_in = ModuleType("pydantic")
    vars(stand_in).update(BaseModel=BaseModel, Field=Field)
    # Swap the one entry alone, so modules the Pipe imports for the first time stay loaded.
    previous = sys.modules.get("pydantic")
    sys.modules["pydantic"] = stand_in
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is None:
            del sys.modules["pydantic"]
        else:
            sys.modules["pydantic"] = previous
    return module


def load_action(path: Path) -> ModuleType:
    spec = spec_from_file_location("legal_copy", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
