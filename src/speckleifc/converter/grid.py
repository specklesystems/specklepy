"""Grid axes: an ``IfcGridAxis`` has no GlobalId, so it is no object of its own. Its
name is a property of the grid, and a label on the line that draws it."""

from __future__ import annotations

from ifcopenshell.entity_instance import entity_instance

_LISTS = ("U", "V", "W")


def _axes(grid: entity_instance) -> list[tuple[str, str, int]]:
    """``(name, list and position, step id of the curve)`` of each axis"""
    return [
        ((axis.AxisTag or "").strip(), f"{letter}{n}", axis.AxisCurve.id())
        for letter in _LISTS
        for n, axis in enumerate(getattr(grid, f"{letter}Axes") or (), start=1)
    ]


def extract_grid_axes(grid: entity_instance) -> dict[str, object]:
    axes = _axes(grid)
    properties: dict[str, object] = {}
    for letter in _LISTS:
        names = [name for name, place, _ in axes if name and place[0] == letter]
        if names:
            properties[letter] = ", ".join(names)
    unnamed = sum(not name for name, _, _ in axes)
    if unnamed:
        properties["Unnamed"] = unnamed
    return properties


def label_grid_lines(grid: entity_instance, lines: dict[str, int]) -> dict[str, str]:
    """``lines``: geometry key → step id of the curve that the line draws.

    The label ends with the geometry key because the Revit connector takes it for the
    name of a family: the axes "1" of two grids would be one family.
    """
    axes = {curve: (name, place) for name, place, curve in _axes(grid)}
    return {
        key: f"{axes[curve][0]} (grid axis {axes[curve][1]}, {key})".lstrip()
        for key, curve in lines.items()
        if curve in axes
    }
