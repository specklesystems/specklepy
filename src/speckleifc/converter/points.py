"""Point shape items: IfcCartesianPoint and IfcCartesianPointList3D."""

from __future__ import annotations

import numpy as np
from ifcopenshell.entity_instance import entity_instance

from speckleifc.converter.geometry import COORD_LIMIT_M
from speckleifc.converter.items import ItemReader, PlacedItem
from speckleifc.ifc_geometry_processing import lowered
from specklepy.objects.geometry import Point, PointCloud
from specklepy.objects.other import RenderMaterial

_DEFAULT_DIFFUSE = (
    (255 << 24) | (round(0.7 * 255) << 16) | (round(0.7 * 255) << 8) | round(0.7 * 255)
)
POINT_ITEMS = ("IfcCartesianPoint", "IfcCartesianPointList3D")
# Structural tools store a beam centre of gravity and a reference point this way.
_SKIP_POINT_IDENTIFIERS = frozenset({"cog"})
# A product with a mesh shows no lines of these either (ENG-11487).
_HIDDEN_BESIDE_MESH = frozenset({"axis", "footprint"})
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


def point_geometries(
    product: entity_instance, reader: ItemReader, has_mesh: bool
) -> list[Point | PointCloud]:
    """Local-metre Point or PointCloud for each point item of ``product``."""
    geometries: list[Point | PointCloud] = []
    for item, transform in _point_items(product, reader, has_mesh):
        points = _placed_points(item, transform, reader.unit_scale)
        if not points:
            continue
        geometry = (
            points[0]
            if item.is_a("IfcCartesianPoint")
            else PointCloud(points=points, units="m")
        )
        # Not the GlobalId, which a malformed file can give to two products.
        geometry.applicationId = f"{product.id()}_pt{len(geometries)}"
        geometries.append(geometry)
    return geometries


def within_limit(
    geometries: list[Point | PointCloud], placement: list[float]
) -> tuple[list[Point | PointCloud], int]:
    """What stands within the limit of the lines, and how many points do not."""
    matrix = np.array(placement, dtype=float).reshape(4, 4)
    kept: list[Point | PointCloud] = []
    left_out = 0
    for geometry in geometries:
        points = geometry.points if isinstance(geometry, PointCloud) else [geometry]
        local = np.array([(p.x, p.y, p.z, 1.0) for p in points])
        with np.errstate(invalid="ignore"):
            # A comparison with NaN is false, so this drops what is not finite too.
            near = (np.abs(local @ matrix.T) <= COORD_LIMIT_M).all(axis=1)
        if near.all():
            kept.append(geometry)
            continue
        left_out += int((~near).sum())
        if isinstance(geometry, PointCloud) and near.any():
            geometry.points = [p for p, ok in zip(points, near, strict=True) if ok]
            kept.append(geometry)
    return kept, left_out


def _point_items(
    product: entity_instance, reader: ItemReader, has_mesh: bool
) -> list[PlacedItem]:
    found: list[PlacedItem] = []
    for shape in product.Representation.Representations or ():
        identifier = lowered(shape.RepresentationIdentifier)
        if identifier in _SKIP_POINT_IDENTIFIERS:
            continue
        if has_mesh and identifier in _HIDDEN_BESIDE_MESH:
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
