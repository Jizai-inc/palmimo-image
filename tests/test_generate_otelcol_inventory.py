"""Normalization of a `weaver registry infer` registry into the committed Collector inventory."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "generate_otelcol_inventory", REPO_ROOT / "tools/generate_otelcol_inventory.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


inventory = _load_module()


def _registry(*, device: list[str], host: str, unit: str = "By", brief: str = "") -> dict:
    return yaml.safe_load(
        f"""
file_format: definition/2
attributes:
- key: device
  type: string
  examples: {device}
  brief: "{brief}"
  stability: development
- key: state
  type: string
  examples: [used, free]
  brief: ""
  stability: development
- key: host.name
  type: string
  examples: {host}
  brief: ""
  stability: development
metrics:
- name: system.network.io
  instrument: counter
  unit: {unit}
  attributes:
  - ref: device
  brief: ""
  stability: development
- name: system.memory.usage
  instrument: updowncounter
  unit: By
  attributes:
  - ref: state
  brief: ""
  stability: development
"""
    )


BASE = _registry(device=["lo", "eth0"], host="a1b2c3")


@pytest.mark.parametrize(
    ("other", "same"),
    [
        (_registry(device=["wlan0"], host="d4e5f6", brief="seen on another run"), True),
        (_registry(device=["lo", "eth0"], host="a1b2c3", unit="{packets}"), False),
    ],
    ids=["observed-values-differ", "unit-differs"],
)
def test_inventory_depends_on_names_and_units_but_not_observed_values(other: dict, same: bool) -> None:
    assert (inventory.render_inventory(BASE) == inventory.render_inventory(other)) is same
