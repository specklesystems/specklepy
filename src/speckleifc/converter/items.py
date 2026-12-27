"""The items of a product's representations, each with its place in the product."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from functools import cached_property

import ifcopenshell.geom
import numpy as np
from ifcopenshell import file
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.util.unit import calculate_unit_scale

logger = logging.getLogger(__name__)

PlacedItem = tuple[entity_instance, np.ndarray]


class ItemReader:
    """Walks through mapped items and geometric sets to the items of some classes.

    A map is only entered when it holds such an item, so a map of another kind
    costs one look however often it is used, and its transform is never read.
    """

    def __init__(self, ifc_file: file, *ifc_classes: str) -> None:
        self._file = ifc_file
        self._classes = ifc_classes
        self._maps_with_items: dict[int, bool] = {}

    @cached_property
    def unit_scale(self) -> float:
        return float(calculate_unit_scale(self._file))

    def read(self, items: Iterable[entity_instance] | None) -> list[PlacedItem]:
        """Transforms are in metres."""
        return list(self._walk(items, np.eye(4)))

    def _walk(
        self, items: Iterable[entity_instance] | None, transform: np.ndarray
    ) -> Iterator[PlacedItem]:
        for item in items or ():
            if self._is_wanted(item):
                yield item, transform
            elif item.is_a("IfcGeometricSet"):
                yield from self._walk(item.Elements, transform)
            elif item.is_a("IfcMappedItem"):
                mapped = mapped_representation(item)
                if mapped is not None and self._holds_items(mapped):
                    try:
                        own = self._mapped_item_transform(item)
                    except Exception:
                        logger.warning("Left out mapped item #%d", item.id())
                        continue
                    yield from self._walk(mapped.Items, transform @ own)

    def _mapped_item_transform(self, item: entity_instance) -> np.ndarray:
        target = _operator_matrix(item.MappingTarget, self.unit_scale)
        return target @ _placement_matrix(item.MappingSource.MappingOrigin)

    def _is_wanted(self, item: entity_instance) -> bool:
        return any(item.is_a(ifc_class) for ifc_class in self._classes)

    def _holds_items(self, representation: entity_instance) -> bool:
        key = representation.id()
        if key not in self._maps_with_items:
            self._maps_with_items[key] = False
            self._maps_with_items[key] = any(
                self._is_wanted_or_holds(item) for item in representation.Items or ()
            )
        return self._maps_with_items[key]

    def _is_wanted_or_holds(self, item: entity_instance) -> bool:
        if self._is_wanted(item):
            return True
        if item.is_a("IfcGeometricSet"):
            return any(self._is_wanted(element) for element in item.Elements or ())
        if item.is_a("IfcMappedItem"):
            mapped = mapped_representation(item)
            return mapped is not None and self._holds_items(mapped)
        return False


def mapped_representation(item: entity_instance) -> entity_instance | None:
    source = item.MappingSource
    return None if source is None else source.MappedRepresentation


def product_placement(product: entity_instance) -> list[float]:
    """Row-major, in metres."""
    placement = product.ObjectPlacement
    if placement is None:
        return np.eye(4).reshape(-1).tolist()
    _refuse_placement_loop(placement)
    return _placement_matrix(placement).reshape(-1).tolist()


def _refuse_placement_loop(placement: entity_instance) -> None:
    """IfcOpenShell follows a loop until the process crashes, which no ``except`` can
    catch."""
    seen: set[int] = set()
    parent: entity_instance | None = placement
    while parent is not None:
        if parent.id() in seen:
            raise ValueError(f"Placement #{placement.id()} is relative to itself")
        seen.add(parent.id())
        parent = getattr(parent, "PlacementRelTo", None)


def _placement_matrix(placement: entity_instance) -> np.ndarray:
    # ifcopenshell.util.placement shears or divides by zero when the axes are not
    # perpendicular, where the shapes beside this item come out right.
    shape = ifcopenshell.geom.create_shape(ifcopenshell.geom.settings(), placement)
    matrix = np.array(shape.matrix, dtype=float).reshape(4, 4, order="F")
    if not np.isfinite(matrix).all():
        raise ValueError(f"No finite placement in #{placement.id()}")
    return matrix


def _operator_matrix(operator: entity_instance, unit_scale: float) -> np.ndarray:
    """An IfcCartesianTransformationOperator, which IfcOpenShell only applies inside
    a shape."""
    z = _unit(_direction(operator, "Axis3", (0.0, 0.0, 1.0)))
    x = _direction(operator, "Axis1", (1.0, 0.0, 0.0))
    x = x - np.dot(x, z) * z
    if np.linalg.norm(x) < 1e-9:
        x = np.cross((0.0, 1.0, 0.0), z)
    x = _unit(x)
    y = np.cross(z, x)
    if np.dot(y, _direction(operator, "Axis2", tuple(y))) < 0:
        y = -y

    scale = 1.0 if operator.Scale is None else operator.Scale
    scale2 = getattr(operator, "Scale2", None)
    scale3 = getattr(operator, "Scale3", None)
    matrix = np.eye(4)
    matrix[:3, 0] = x * scale
    matrix[:3, 1] = y * (scale if scale2 is None else scale2)
    if operator.is_a("IfcCartesianTransformationOperator3D"):
        matrix[:3, 2] = z * (scale if scale3 is None else scale3)
    origin = operator.LocalOrigin.Coordinates
    matrix[: len(origin), 3] = np.array(origin) * unit_scale
    return matrix


def _direction(operator: entity_instance, name: str, default: tuple) -> np.ndarray:
    direction = getattr(operator, name, None)
    ratios = default if direction is None else direction.DirectionRatios
    vector = np.zeros(3)
    vector[: len(ratios)] = ratios
    return vector


def _unit(vector: np.ndarray) -> np.ndarray:
    return vector / np.linalg.norm(vector)
