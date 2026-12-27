"""The items of a product's representations, each with its place in the product."""

from __future__ import annotations

from collections.abc import Iterable, Iterator

import numpy as np
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.util.placement import (
    get_axis2placement,
    get_local_placement,
    get_mappeditem_transformation,
)

PlacedItem = tuple[entity_instance, np.ndarray]


class ItemReader:
    """Walks through mapped items and geometric sets to the items of some classes.

    A map is only entered when it holds such an item, so a map of another kind
    costs one look however often it is used, and its transform is never read.
    """

    def __init__(self, *ifc_classes: str) -> None:
        self._classes = ifc_classes
        self._maps_with_items: dict[int, bool] = {}

    def read(self, items: Iterable[entity_instance] | None) -> list[PlacedItem]:
        """Transforms are in the length unit of the file."""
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
                    yield from self._walk(
                        mapped.Items, transform @ _mapped_item_transform(item)
                    )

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


def in_metres(transform: np.ndarray, unit_scale: float) -> np.ndarray:
    scaled = transform.copy()
    scaled[:3, 3] *= unit_scale
    return scaled


def product_placement_metres(
    product: entity_instance, unit_scale: float
) -> list[float]:
    matrix = np.array(get_local_placement(product.ObjectPlacement), dtype=float)
    return in_metres(matrix, unit_scale).reshape(-1).tolist()


def _mapped_item_transform(item: entity_instance) -> np.ndarray:
    target = item.MappingTarget
    if target.is_a("IfcCartesianTransformationOperator3D"):
        return get_mappeditem_transformation(item)
    # get_mappeditem_transformation gives None for a 2D operator.
    origin = get_axis2placement(item.MappingSource.MappingOrigin)
    return _operator_2d(target) @ origin


def _operator_2d(operator: entity_instance) -> np.ndarray:
    axis1 = operator.Axis1.DirectionRatios if operator.Axis1 else None
    axis2 = operator.Axis2.DirectionRatios if operator.Axis2 else None
    if axis1 is not None:
        x = np.array(axis1[:2], dtype=float)
    elif axis2 is not None:
        x = np.array((axis2[1], -axis2[0]), dtype=float)
    else:
        x = np.array((1.0, 0.0))
    x /= np.linalg.norm(x)
    y = np.array((-x[1], x[0]))
    if axis2 is not None and np.dot(y, axis2[:2]) < 0:
        y = -y

    scale = 1.0 if operator.Scale is None else operator.Scale
    scale2 = getattr(operator, "Scale2", None)
    matrix = np.eye(4)
    matrix[:2, 0] = x * scale
    matrix[:2, 1] = y * (scale if scale2 is None else scale2)
    matrix[:2, 3] = operator.LocalOrigin.Coordinates[:2]
    return matrix
