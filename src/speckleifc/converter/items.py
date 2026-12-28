"""The items of a product's representations, each with its place in the product."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from functools import cached_property

import ifcopenshell.geom
import numpy as np
from ifcopenshell import file, ifcopenshell_wrapper
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.util.unit import calculate_unit_scale

logger = logging.getLogger(__name__)

# Not the id of any item, so each user of the map learns that it cannot be read.
_UNREADABLE = frozenset({0})
PlacedItem = tuple[entity_instance, np.ndarray]
# Long enough to keep its digits beside an origin thousands of kilometres away.
_PROBE_STEP = 10_000.0


class ItemReader:
    """Walks through mapped items and geometric sets to the items of some classes.

    A map is only entered when it holds such an item, so a map of another kind
    costs one look however often it is used, and its transform is never read.
    """

    def __init__(self, ifc_file: file, *ifc_classes: str) -> None:
        self._file = ifc_file
        self._classes = ifc_classes
        self._ids_in_map: dict[int, frozenset[int]] = {}

    @cached_property
    def unit_scale(self) -> float:
        return float(calculate_unit_scale(self._file))

    def read(self, items: Iterable[entity_instance] | None) -> list[PlacedItem]:
        """Transforms are in metres."""
        return list(self._walk(items, np.eye(4)))

    def ids_in(self, items: Iterable[entity_instance] | None) -> frozenset[int]:
        """Step ids of what ``read`` finds. A map is walked once for all its users."""
        found: set[int] = set()
        held: frozenset[int] = frozenset()
        for item in items or ():
            if self._is_wanted(item):
                found.add(item.id())
            elif item.is_a("IfcGeometricSet"):
                found.update(
                    element.id()
                    for element in item.Elements or ()
                    if self._is_wanted(element)
                )
            elif item.is_a("IfcMappedItem"):
                mapped = mapped_representation(item)
                if mapped is not None:
                    inner = self._ids_in_representation(mapped)
                    if len(inner) > len(held):
                        held, inner = inner, held
                    found |= inner - held
        # A map around another map holds the same ids, so it needs no copy of them.
        return held if found <= held else held | found

    def _walk(
        self, items: Iterable[entity_instance] | None, transform: np.ndarray
    ) -> Iterator[PlacedItem]:
        for item in items or ():
            if self._is_wanted(item):
                yield item, transform
            elif item.is_a("IfcGeometricSet"):
                # IFC has no set inside a set, and a file of them never ends.
                for element in item.Elements or ():
                    if self._is_wanted(element):
                        yield element, transform
            elif item.is_a("IfcMappedItem"):
                mapped = mapped_representation(item)
                if mapped is None:
                    continue
                held = self._ids_in_representation(mapped)
                if held == _UNREADABLE:
                    # Not walked: maps around it can lead here by very many ways.
                    logger.warning("Left out mapped item #%d", item.id())
                elif held:
                    try:
                        own = self._mapped_item_transform(item)
                        placed = list(self._walk(mapped.Items, transform @ own))
                    except RecursionError:
                        # A map that holds itself, once for each of its uses.
                        raise
                    except Exception:
                        logger.warning("Left out mapped item #%d", item.id())
                        continue
                    yield from placed

    def _mapped_item_transform(self, item: entity_instance) -> np.ndarray:
        """Shapes a path of three steps in the place of the map's own items.

        IfcOpenShell departs from the IFC rules for some map operators, and this item
        has to stay with the lines that it shapes from the same map.
        """
        _refuse_nesting(item.MappingSource.MappingOrigin)
        _refuse_nesting(item.MappingTarget)
        probe = self._probe_file
        source = probe.create_entity(
            "IfcRepresentationMap",
            MappingOrigin=probe.add(item.MappingSource.MappingOrigin),
            MappedRepresentation=self._probe,
        )
        mapped = probe.create_entity(
            "IfcMappedItem",
            MappingSource=source,
            MappingTarget=probe.add(item.MappingTarget),
        )
        settings = ifcopenshell.geom.settings()
        settings.set("dimensionality", ifcopenshell_wrapper.CURVES)
        settings.set("weld-vertices", False)
        shape = ifcopenshell.geom.create_shape(settings, mapped)
        steps = (
            np.array(shape.verts).reshape(-1, 3)[list(shape.edges)].reshape(-1, 2, 3)
        )
        if len(steps) != 3 or not np.isfinite(steps).all():
            raise ValueError(f"No place for mapped item #{item.id()}")
        matrix = np.eye(4)
        matrix[:3, :3] = (steps[:, 1] - steps[:, 0]).T / _PROBE_STEP
        # The probe file has no unit of its own, so only its origin needs one.
        matrix[:3, 3] = steps[0, 0] * self.unit_scale
        return matrix

    @cached_property
    def _probe_file(self) -> file:
        return file(schema=self._file.schema_identifier)

    @cached_property
    def _probe(self) -> entity_instance:
        probe = self._probe_file
        s = _PROBE_STEP
        corners = [(0.0, 0.0, 0.0), (s, 0.0, 0.0), (s, s, 0.0), (s, s, s)]
        path = probe.create_entity(
            "IfcPolyline",
            Points=[
                probe.create_entity("IfcCartesianPoint", Coordinates=corner)
                for corner in corners
            ],
        )
        return probe.create_entity("IfcShapeRepresentation", Items=[path])

    def _is_wanted(self, item: entity_instance) -> bool:
        return any(item.is_a(ifc_class) for ifc_class in self._classes)

    def _ids_in_representation(self, representation: entity_instance) -> frozenset[int]:
        key = representation.id()
        if key not in self._ids_in_map:
            # A map that holds itself finds this instead of never ending.
            self._ids_in_map[key] = frozenset()
            try:
                self._ids_in_map[key] = self.ids_in(representation.Items)
            except Exception:
                self._ids_in_map[key] = _UNREADABLE
        return self._ids_in_map[key]


def mapped_representation(item: entity_instance) -> entity_instance | None:
    source = item.MappingSource
    return None if source is None else source.MappedRepresentation


def product_placement(product: entity_instance) -> list[float]:
    """Row-major, in metres."""
    placement = product.ObjectPlacement
    if placement is None:
        return np.eye(4).reshape(-1).tolist()
    if placement_loops(product, {}):
        raise ValueError(f"Placement #{placement.id()} is relative to itself")
    return _placement_matrix(placement).reshape(-1).tolist()


def placement_loops(product: entity_instance, known: dict[int, bool]) -> bool:
    """IfcOpenShell follows a loop until the process crashes, which no ``except`` can
    catch. ``known`` keeps a long chain from being walked again for each product."""
    chain: set[int] = set()
    parent = product.ObjectPlacement
    loops = False
    while isinstance(parent, entity_instance):
        step_id = parent.id()
        if step_id in chain or step_id in known:
            loops = known.get(step_id, True)
            break
        chain.add(step_id)
        parent = getattr(parent, "PlacementRelTo", None)
    known.update(dict.fromkeys(chain, loops))
    return loops


def _refuse_nesting(part: entity_instance) -> None:
    """An origin or a target holds points and directions, which hold numbers. What
    goes deeper can lead back to itself, and copying that crashes the process."""
    if any(_entities_in(held) for held in _entities_in(part)):
        raise ValueError(f"#{part.id()} holds more than points and directions")


def _entities_in(part: entity_instance) -> list[entity_instance]:
    found: list[entity_instance] = []
    pending = list(part)
    while pending:
        value = pending.pop()
        if isinstance(value, entity_instance):
            found.append(value)
        elif isinstance(value, tuple):
            pending.extend(value)
    return found


def _placement_matrix(placement: entity_instance) -> np.ndarray:
    # ifcopenshell.util.placement shears or divides by zero when the axes are not
    # perpendicular, where the shapes beside this item come out right.
    shape = ifcopenshell.geom.create_shape(ifcopenshell.geom.settings(), placement)
    matrix = np.array(shape.matrix, dtype=float).reshape(4, 4, order="F")
    if not np.isfinite(matrix).all():
        raise ValueError(f"No finite placement in #{placement.id()}")
    return matrix
