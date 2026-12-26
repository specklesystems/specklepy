"""Relation-only sweeps (the ``relations`` namespace): passes whose sole output is
edges between already-interned objects — port connectivity, void/fill hosting and
space boundaries. Membership edges (IN_SYSTEM, IN_GROUP, ON_LEVEL, …) are emitted by
their owning managers in :mod:`speckleifc.converter.node`."""

from __future__ import annotations

import logging
from collections.abc import Mapping

from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.geom import file

from specklepy.bundle.builder import BundleBuilder, BundleObject

logger = logging.getLogger(__name__)


def emit_connections(
    ifc_file: file, builder: BundleBuilder, systems_of: Mapping[int, set[int]]
) -> None:
    for rel in ifc_file.by_type("IfcRelConnectsPorts"):
        source = _owner_of_port(rel.RelatingPort)
        target = _owner_of_port(rel.RelatedPort)
        if source is None or target is None:
            continue
        source_id = getattr(source, "GlobalId", None)
        target_id = getattr(target, "GlobalId", None)
        if not source_id or not target_id:
            continue
        source_obj = builder.try_get_object(source_id)
        target_obj = builder.try_get_object(target_id)
        if source_obj is None or target_obj is None:
            logger.debug(
                "Connection %s → %s not fully converted; skipping CONNECTS_TO",
                source_id,
                target_id,
            )
            continue
        shared = systems_of.get(source_obj.k, set()) & systems_of.get(
            target_obj.k, set()
        )
        # with more than one, the file does not say which the connection is in
        scope = next(iter(shared)) if len(shared) == 1 else 0
        src_flow = getattr(rel.RelatingPort, "FlowDirection", None)
        tgt_flow = getattr(rel.RelatedPort, "FlowDirection", None)
        # SOURCE→SINK is directed; anything else is undirected → reciprocal pair
        if src_flow == "SOURCE" and tgt_flow == "SINK":
            source_obj.connect_to(target_obj, scope)
        elif src_flow == "SINK" and tgt_flow == "SOURCE":
            target_obj.connect_to(source_obj, scope)
        else:
            source_obj.connect_to(target_obj, scope)
            target_obj.connect_to(source_obj, scope)


def emit_hosting(ifc_file: file, builder: BundleBuilder) -> None:
    for rel in ifc_file.by_type("IfcRelFillsElement"):
        opening = rel.RelatingOpeningElement
        filler = rel.RelatedBuildingElement
        if opening is None or filler is None:
            continue
        host = next(
            (
                v.RelatingBuildingElement
                for v in getattr(opening, "VoidsElements", None) or []
                if v.RelatingBuildingElement is not None
            ),
            None,
        )
        if host is None:
            continue
        filler_obj = builder.try_get_object(getattr(filler, "GlobalId", None) or "")
        host_obj = builder.try_get_object(getattr(host, "GlobalId", None) or "")
        if filler_obj is None or host_obj is None:
            logger.debug(
                "Fill/void pair %s → %s not fully converted; skipping HOSTED_ON",
                getattr(filler, "GlobalId", None),
                getattr(host, "GlobalId", None),
            )
            continue
        if filler_obj.host is None:
            filler_obj.host = host_obj


def emit_space_boundaries(ifc_file: file, builder: BundleBuilder) -> None:
    emitted: set[tuple[int, int]] = set()
    sides_of: dict[int, dict[int, BundleObject | None]] = {}
    for rel in ifc_file.by_type("IfcRelSpaceBoundary"):
        space = getattr(rel, "RelatingSpace", None)
        element = getattr(rel, "RelatedBuildingElement", None)
        if space is None or element is None:  # virtual boundary
            continue
        space_obj = builder.try_get_object(getattr(space, "GlobalId", None) or "")
        if element.is_a("IfcDoor") or element.is_a("IfcVirtualElement"):
            sides_of.setdefault(element.id(), {})[space.id()] = (
                space_obj if space.is_a("IfcSpace") else None
            )
        element_obj = builder.try_get_object(getattr(element, "GlobalId", None) or "")
        if space_obj is None or element_obj is None:
            logger.debug(
                "Space boundary %s not fully converted; skipping BOUNDS",
                getattr(rel, "GlobalId", None),
            )
            continue
        if (element_obj.k, space_obj.k) not in emitted:
            emitted.add((element_obj.k, space_obj.k))
            element_obj.bounds(space_obj)

    _link_rooms(ifc_file, builder, sides_of)


def _link_rooms(
    ifc_file: file,
    builder: BundleBuilder,
    sides_of: Mapping[int, Mapping[int, BundleObject | None]],
) -> None:
    """Room adjacency, scoped by the door. A virtual element is an open boundary and
    nothing tangible, so it is only a link and has no scope (ENG-12353)."""
    linked: set[tuple[frozenset[int], int]] = set()
    for step_id, sides in sides_of.items():
        element = ifc_file.by_id(step_id)
        scope = 0
        if element.is_a("IfcDoor"):
            door = builder.try_get_object(element.GlobalId or "")
            if door is None:
                continue
            scope = door.k
        # a room that holds another of the sides is not a side of its own
        wholes = {whole for side in sides for whole in _wholes_of(ifc_file.by_id(side))}
        sides = {side: room for side, room in sides.items() if side not in wholes}
        rooms = [room for room in sides.values() if room is not None]
        pair = frozenset(room.k for room in rooms)
        # with more than two, the file does not say which are open to each other
        if len(sides) != 2 or len(pair) != 2 or (pair, scope) in linked:
            continue
        linked.add((pair, scope))
        a, b = rooms
        a.connect_to(b, scope)
        b.connect_to(a, scope)


def _wholes_of(element: entity_instance) -> set[int]:
    wholes: set[int] = set()
    todo = [element]
    while todo:
        for rel in getattr(todo.pop(), "Decomposes", None) or []:
            whole = rel.RelatingObject
            if whole is not None and whole.id() not in wholes:
                wholes.add(whole.id())
                todo.append(whole)
    return wholes


def _owner_of_port(port: entity_instance | None) -> entity_instance | None:
    if port is None:
        return None
    # IFC4: port nested under its element via IfcRelNests (inverse: Nests)
    for rel in getattr(port, "Nests", None) or []:
        if rel.RelatingObject is not None:
            return rel.RelatingObject
    # Legacy: IfcRelConnectsPortToElement (inverse: ContainedIn)
    for rel in getattr(port, "ContainedIn", None) or []:
        if getattr(rel, "RelatedElement", None) is not None:
            return rel.RelatedElement
    return None
