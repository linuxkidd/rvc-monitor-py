import importlib.util
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True


def load_script():
    path = ROOT / "usr" / "bin" / "rvc2mqtt.py"
    module_spec = importlib.util.spec_from_file_location("rvc2mqtt", path)
    module = importlib.util.module_from_spec(module_spec)
    sys.modules["rvc2mqtt"] = module
    module_spec.loader.exec_module(module)
    return module


rvc2mqtt = load_script()


@pytest.fixture(scope="session")
def spec():
    return rvc2mqtt.load_spec(ROOT / "etc" / "rvc" / "rvc-spec.yml")
