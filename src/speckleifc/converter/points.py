"""Point shape items: IfcCartesianPoint and IfcCartesianPointList3D."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
from ifcopenshell.entity_instance import entity_instance

from speckleifc.converter.items import ItemReader, PlacedItem, in_metres
from specklepy.objects.geometry import Point, PointCloud
from specklepy.objects.other import RenderMaterial

_DEFAULT_DIFFUSE = (
    (255 << 24) | (round(0.7 * 255) << 16) | (round(0.7 * 255) << 8) | round(0.7 * 255)
)
# Structural tools store a beam centre of gravity and a reference point this way.
POINT_ITEMS = ("IfcCartesianPoint", "IfcCartesianPointList3D")
_SKIP_POINT_IDENTIFIERS = frozenset({"cog"})
_STRUCTURAL_REFERENCE_CLASSES = (
    "IfcBeam",
    "IfcColumn",
    "IfcMember",
    "IfcPlate",
    "IfcFooting",
    "IfcPile",
    "IfcBearing",
    "IfcTendon",
    "IfcReinforcingBar",
)


def default_point_material() -> RenderMaterial:
    return RenderMaterial(
        applicationId="ifc-default-material",
        name="DefaultMaterial",
        diffuse=_DEFAULT_DIFFUSE,
        opacity=1.0,
    )


def product_point_geometries(
    product: entity_instance, reader: ItemReader, read_unit_scale: Callable[[], float]
) -> list[Point | PointCloud]:
    """Local-metre Point or PointCloud for each point item of ``product``."""
    geometries: list[Point | PointCloud] = []
    items = _point_items(product, reader)
    if not items:
        return geometries
    unit_scale = read_unit_scale()
    for item, transform in items:
        points = _placed_points(item, in_metres(transform, unit_scale), unit_scale)
        if not points:
            continue
        geometry = (
            points[0]
            if item.is_a("IfcCartesianPoint")
            else PointCloud(points=points, units="m")
        )
        geometry.applicationId = f"{product.GlobalId}_pt{len(geometries)}"
        geometries.append(geometry)
    return geometries


def _point_items(product: entity_instance, reader: ItemReader) -> list[PlacedItem]:
    found: list[PlacedItem] = []
    for shape in product.Representation.Representations or ():
        identifier = (shape.RepresentationIdentifier or "").lower()
        if identifier in _SKIP_POINT_IDENTIFIERS:
            continue
        if identifier == "reference" and any(
            product.is_a(ifc_class) for ifc_class in _STRUCTURAL_REFERENCE_CLASSES
        ):
            continue
        found.extend(reader.read(shape.Items))
    return found


def _placed_points(
    item: entity_instance, transform: np.ndarray, unit_scale: float
) -> list[Point]:
    rows = (
        [item.Coordinates]
        if item.is_a("IfcCartesianPoint")
        else list(item.CoordList or ())
    )
    points = []
    for row in rows:
        local = np.zeros(4)
        local[: len(row)] = row
        local *= unit_scale
        local[3] = 1.0
        x, y, z, _ = (transform @ local).tolist()
        points.append(Point(x=x, y=y, z=z, units="m"))
    return points
