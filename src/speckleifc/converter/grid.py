"""Grid axes: an ``IfcGridAxis`` has no GlobalId, so it is no object of its own. Its
name is a property of the grid, and a label on the line that draws it."""

from __future__ import annotations

from typing import NamedTuple, TypeGuard

from ifcopenshell.entity_instance import entity_instance


class _Axis(NamedTuple):
    direction: str
    position: int
    name: str
    curve: int | None
    """step id, or None in a malformed file"""


def _is_a(value: object, ifc_class: str) -> TypeGuard[entity_instance]:
    """A malformed file can have any value in the place of an entity."""
    return isinstance(value, entity_instance) and value.is_a(ifc_class)


def _read(entity: entity_instance, attribute: str) -> object:
    """None for a value that a cut-off record does not have"""
    try:
        return getattr(entity, attribute)
    except RuntimeError:
        return None


def _axes(grid: entity_instance) -> list[_Axis]:
    axes: dict[tuple[str, int], _Axis] = {}
    for direction in ("U", "V", "W"):
        listed = _read(grid, f"{direction}Axes")
        if not isinstance(listed, tuple):
            continue
        for position, axis in enumerate(listed, start=1):
            if not _is_a(axis, "IfcGridAxis"):
                continue
            tag, curve = _read(axis, "AxisTag"), _read(axis, "AxisCurve")
            axes.setdefault(
                (direction, axis.id()),
                _Axis(
                    direction,
                    position,
                    tag.strip() if isinstance(tag, str) else "",
                    curve.id() if _is_a(curve, "IfcCurve") else None,
                ),
            )
    return list(axes.values())


def extract_grid_axes(grid: entity_instance) -> dict[str, object]:
    names: dict[str, list[str]] = {}
    unnamed = 0
    for axis in _axes(grid):
        if axis.name:
            names.setdefault(axis.direction, []).append(axis.name)
        else:
            unnamed += 1
    properties: dict[str, object] = {k: ", ".join(v) for k, v in names.items()}
    if unnamed:
        properties["Unnamed"] = unnamed
    return properties


def label_grid_lines(grid: entity_instance, lines: dict[str, int]) -> dict[str, str]:
    """``lines``: geometry key → step id of the curve that the line draws.

    The geometry key stands before the name because the Revit connector names a family
    after the start of the label: the axes "1" of two grids would be one family.
    """
    axes = {axis.curve: axis for axis in _axes(grid)}
    labels: dict[str, str] = {}
    for key, curve in lines.items():
        axis = axes.get(curve)
        if axis is not None:
            label = f"Grid axis {axis.position} of {axis.direction} ({key})"
            labels[key] = f"{label} - {axis.name}" if axis.name else label
    return labels
