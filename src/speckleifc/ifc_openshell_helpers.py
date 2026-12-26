import logging
from collections.abc import Generator, Iterable
from itertools import chain
from typing import cast

from ifcopenshell import file
from ifcopenshell.entity_instance import entity_instance

logger = logging.getLogger(__name__)


def get_children(step_element: entity_instance) -> Generator[entity_instance]:
    yield from chain(
        get_spatial_children(step_element), get_aggregate_children(step_element)
    )


def get_spatial_children(step_element: entity_instance) -> Generator[entity_instance]:
    spatial_relations = cast(
        Iterable[entity_instance] | None,
        getattr(step_element, "ContainsElements", None),
    )
    if spatial_relations is not None:
        for relation in spatial_relations:
            yield from cast(Iterable[entity_instance], relation.RelatedElements)


def get_aggregate_children(step_element: entity_instance) -> Generator[entity_instance]:
    aggregate_relations = cast(
        Iterable[entity_instance] | None,
        getattr(step_element, "IsDecomposedBy", None),
    )
    if aggregate_relations is not None:
        for relation in aggregate_relations:
            yield from cast(Iterable[entity_instance], relation.RelatedObjects)


def cut_decomposition_loops(ifc_file: file) -> None:
    """Elements that are each other's parts are invalid, and keep the geometry iterator
    and every climb to the whole from ending (ENG-12391). Takes the part that closes
    such a loop out of its relation, in memory."""
    parts_of: dict[entity_instance, list[tuple[entity_instance, entity_instance]]] = {}
    for rel_class in ("IfcRelAggregates", "IfcRelNests"):
        for rel in ifc_file.by_type(rel_class):
            if rel.RelatingObject is not None:
                parts_of.setdefault(rel.RelatingObject, []).extend(
                    (part, rel) for part in rel.RelatedObjects or ()
                )
    parts = {part for held in parts_of.values() for part, _ in held}
    # from what the import reaches, so that a cut takes nothing out of its reach
    starts = sorted(
        parts_of,
        key=lambda e: (
            not (e.is_a("IfcProject") or getattr(e, "ContainedInStructure", None)),
            e in parts,
        ),
    )
    closing: dict[entity_instance, set[entity_instance]] = {}
    done: set[entity_instance] = set()
    for start in starts:
        if start in done:
            continue
        above = {start}
        stack = [(start, iter(parts_of[start]))]
        while stack:
            whole, held = stack[-1]
            part, rel = next(held, (None, None))
            if part is None:
                stack.pop()
                above.discard(whole)
                done.add(whole)
            elif part in above:
                closing.setdefault(rel, set()).add(part)
            elif part not in done and part in parts_of:
                above.add(part)
                stack.append((part, iter(parts_of[part])))
    for rel, looping in closing.items():
        logger.warning(
            "#%d is a part of its own parts %s; leaving that out",
            rel.RelatingObject.id(),
            ", ".join(f"#{part.id()}" for part in looping),
        )
        rest = [part for part in rel.RelatedObjects if part not in looping]
        if rest:
            rel.RelatedObjects = rest
        else:
            ifc_file.remove(rel)
