"""Point shape items: IfcCartesianPoint and IfcCartesianPointList3D."""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.util.placement import (
    get_local_placement,
    get_mappeditem_transformation,
)
from ifcopenshell.util.unit import calculate_unit_scale

from specklepy.objects.geometry import Point, PointCloud
from specklepy.objects.other import RenderMaterial

_DEFAULT_DIFFUSE = (
    (255 << 24) | (round(0.7 * 255) << 16) | (round(0.7 * 255) << 8) | round(0.7 * 255)
)
# Structural tools store a beam centre of gravity and a reference point this way.
# The Speckle exporter writes a drawing point beside text or a surface as Reference.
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
    product: entity_instance, unit_scale: float
) -> list[Point | PointCloud]:
    """Local-metre Point or PointCloud for each point item of ``product``."""
    representation = getattr(product, "Representation", None)
    if representation is None:
        return []
    geometries: list[Point | PointCloud] = []
    index = 0
    for shape in representation.Representations or ():
        identifier = (shape.RepresentationIdentifier or "").lower()
        if identifier in _SKIP_POINT_IDENTIFIERS:
            continue
        if identifier == "reference" and any(
            product.is_a(ifc_class) for ifc_class in _STRUCTURAL_REFERENCE_CLASSES
        ):
            continue
        for item in shape.Items or ():
            for geometry in _geometries_from_item(item, None, unit_scale):
                geometry.applicationId = f"{product.GlobalId}_pt{index}"
                geometries.append(geometry)
                index += 1
    return geometries


def product_placement_metres(
    product: entity_instance, unit_scale: float
) -> list[float]:
    placement = getattr(product, "ObjectPlacement", None)
    if placement is None:
        matrix = np.eye(4)
    else:
        matrix = np.array(get_local_placement(placement), dtype=float, copy=True)
    matrix[:3, 3] *= unit_scale
    return matrix.reshape(-1).tolist()


def file_unit_scale(ifc_file) -> float:
    return float(calculate_unit_scale(ifc_file))


def _geometries_from_item(
    item: entity_instance,
    transform: np.ndarray | None,
    unit_scale: float,
) -> Iterator[Point | PointCloud]:
    if item.is_a("IfcCartesianPoint"):
        x, y, z = _coords(item, transform, unit_scale)
        yield Point(x=x, y=y, z=z, units="m")
        return
    if item.is_a("IfcCartesianPointList3D"):
        points = []
        for raw in item.CoordList or ():
            x, y, z = _transform_xyz(raw, transform, unit_scale)
            points.append(Point(x=x, y=y, z=z, units="m"))
        if points:
            yield PointCloud(points=points, units="m")
        return
    if item.is_a("IfcMappedItem"):
        mapped = get_mappeditem_transformation(item)
        composed = mapped if transform is None else transform @ mapped
        source = item.MappingSource
        mapped_rep = getattr(source, "MappedRepresentation", None) if source else None
        if mapped_rep is None:
            return
        for nested in mapped_rep.Items or ():
            yield from _geometries_from_item(nested, composed, unit_scale)
        return
    if item.is_a("IfcGeometricCurveSet") or item.is_a("IfcGeometricSet"):
        for nested in item.Elements or ():
            yield from _geometries_from_item(nested, transform, unit_scale)


def _coords(
    point: entity_instance, transform: np.ndarray | None, unit_scale: float
) -> tuple[float, float, float]:
    return _transform_xyz(point.Coordinates, transform, unit_scale)


def _transform_xyz(
    raw: object, transform: np.ndarray | None, unit_scale: float
) -> tuple[float, float, float]:
    coords = list(raw) if isinstance(raw, (tuple, list)) else []
    x = float(coords[0]) if len(coords) > 0 else 0.0
    y = float(coords[1]) if len(coords) > 1 else 0.0
    z = float(coords[2]) if len(coords) > 2 else 0.0
    if transform is not None:
        vec = transform @ np.array([x, y, z, 1.0])
        x, y, z = float(vec[0]), float(vec[1]), float(vec[2])
    return x * unit_scale, y * unit_scale, z * unit_scale
