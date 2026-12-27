"""Geometry conversion (the ``geometries`` namespace): split an ifcopenshell
triangulation into per-style speckle meshes or polylines paired with their render
material."""

from __future__ import annotations

import hashlib
import logging
import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, cast

import numpy as np
from ifcopenshell import file
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.ifcopenshell_wrapper import (
    Triangulation,
    colour,
    style,
)

from speckleifc.converter.items import mapped_representation
from specklepy.objects.geometry import Mesh, Polyline
from specklepy.objects.other import RenderMaterial

# Larger than the earth, so no place on it. Grid eastings that prefix the zone
# number reach about 60,500,000 m, so the limit sits above that.
COORD_LIMIT_M = 1e8
logger = logging.getLogger(__name__)


@dataclass
class CurveDrawing:
    """The part of a Triangulation that curves are read from."""

    id: str
    verts: Sequence[float]
    edges: Sequence[int]
    edges_item_ids: Sequence[int]
    material_ids: Sequence[int]
    materials: Sequence[style]


def placed_curve(geometry: Triangulation, transform: np.ndarray) -> CurveDrawing:
    """One curve item moved to its place in the product, ``transform`` in metres."""
    verts = np.array(geometry.verts, dtype=float).reshape(-1, 3)
    moved = verts @ transform[:3, :3].T + transform[:3, 3]
    place = hashlib.sha256(transform.tobytes()).hexdigest()[:16]
    return CurveDrawing(
        id=f"{geometry.id}-item-{place}",
        verts=moved.reshape(-1).tolist(),
        edges=geometry.edges,
        edges_item_ids=geometry.edges_item_ids,
        material_ids=geometry.material_ids,
        materials=geometry.materials,
    )


def geometry_to_speckle(geometry: Triangulation) -> list[tuple[Mesh, RenderMaterial]]:
    """Split one triangulation into per-style meshes, paired with their material.

    A style with no faces yields a zero-vertex mesh — callers skip those.
    """
    materials = cast(Sequence[style], geometry.materials)
    MESH_COUNT = max(len(materials), 1)

    material_ids = cast(Sequence[int], geometry.material_ids)
    faces = cast(Sequence[int], geometry.faces)
    verts = cast(Sequence[float], geometry.verts)
    normals = cast(Sequence[float], geometry.normals)

    FACE_COUNT = len(material_ids)

    if len(faces) != FACE_COUNT * 3 or FACE_COUNT == 0:
        # Not really expected, but occasionally some meshes fail to triangulate
        return []

    mapped_meshes = _pre_alloc_mesh_lists(geometry, material_ids, MESH_COUNT)

    mapped_faces_pointers = [0] * MESH_COUNT
    mapped_vertices_pointers = [0] * MESH_COUNT
    mapped_index_counters = [0] * MESH_COUNT

    i = 0
    face_index = 0
    while i < FACE_COUNT:
        mesh_index = material_ids[i]
        mesh: Mesh = mapped_meshes[mesh_index]

        face_ptr = mapped_faces_pointers[mesh_index]
        vert_ptr = mapped_vertices_pointers[mesh_index]

        # Add triangle
        mesh.faces[face_ptr] = 3
        for j in range(3):
            # Add vert
            mesh.faces[face_ptr + 1 + j] = mapped_index_counters[mesh_index] + j
            vert_index = faces[face_index + j] * 3
            mapped_vert_offset = vert_ptr + (j * 3)

            mesh.vertices[mapped_vert_offset] = verts[vert_index]
            mesh.vertices[mapped_vert_offset + 1] = verts[vert_index + 1]
            mesh.vertices[mapped_vert_offset + 2] = verts[vert_index + 2]

            mesh.vertexNormals[mapped_vert_offset] = normals[vert_index]
            mesh.vertexNormals[mapped_vert_offset + 1] = normals[vert_index + 1]
            mesh.vertexNormals[mapped_vert_offset + 2] = normals[vert_index + 2]

        i += 1
        face_index += 3  # number of items in the faces list we just jumped over

        mapped_index_counters[mesh_index] += (
            3  # number of verts we just added to the mesh.vertices i.e. the next index
        )
        mapped_faces_pointers[mesh_index] += (
            4  # number of item's we've just added to the mesh.faces list
        )
        mapped_vertices_pointers[mesh_index] += (
            9  # number of item's we've just added to the mesh.vertices list
        )

    return [
        (mesh, _material_to_speckle(materials[i]))
        for i, mesh in enumerate(mapped_meshes)
    ]


def curves_to_speckle(
    geometry: Triangulation | CurveDrawing,
    key: str | None = None,
    ifc_file: file | None = None,
    mapped_colours: dict[int, int | None] | None = None,
    placement: Sequence[float] | None = None,
    oversized: list[int] | None = None,
) -> list[tuple[Polyline, RenderMaterial]]:
    """Join a curve triangulation's edges into polylines, one per connected run of
    same-style edges, paired with their material.

    Joining relies on shared vertex indices, so the iterator must weld vertices.
    """
    materials = cast(Sequence[style], geometry.materials)
    verts = cast(Sequence[float], geometry.verts)

    key = key or cast(str, geometry.id)
    result = []
    runs = _usable_runs(geometry, ifc_file, placement, oversized)
    for n, (indices, material_id, curve_id) in runs:
        # Products that share a map can each give its curve another colour.
        mapped_colour = (mapped_colours or {}).get(curve_id)
        suffix = "" if mapped_colour is None else f"_{mapped_colour:x}"
        value = [verts[v * 3 + axis] for v in indices for axis in range(3)]
        polyline = Polyline(
            value=value, units="m", applicationId=f"{key}_crv{n}{suffix}"
        )
        material = _curve_style_material(
            ifc_file, curve_id, mapped_colours or {}
        ) or _material_to_speckle(materials[material_id])
        result.append((polyline, material))
    return result


def curve_ids(
    geometry: Triangulation | CurveDrawing,
    ifc_file: file | None = None,
    placement: Sequence[float] | None = None,
) -> list[int]:
    """The step id of the curve behind each polyline of ``curves_to_speckle``."""
    return [
        curve_id for _, (_, _, curve_id) in _usable_runs(geometry, ifc_file, placement)
    ]


def _connected_runs(
    geometry: Triangulation | CurveDrawing,
) -> list[tuple[list[int], int, int]]:
    """``(vertex indices, material id, step id of the curve)`` of each run"""
    edges = cast(Sequence[int], geometry.edges)
    material_ids = cast(Sequence[int], geometry.material_ids)
    item_ids = cast(Sequence[int], geometry.edges_item_ids)
    EDGE_COUNT = len(edges) // 2

    runs: list[tuple[list[int], int, int]] = []
    for i in range(EDGE_COUNT):
        start, end = edges[2 * i], edges[2 * i + 1]
        material_id = material_ids[i]
        if runs and runs[-1][0][-1] == start and runs[-1][1] == material_id:
            runs[-1][0].append(end)
        else:
            runs.append(([start, end], material_id, item_ids[i]))
    return runs


def _usable_runs(
    geometry: Triangulation | CurveDrawing,
    ifc_file: file | None,
    placement: Sequence[float] | None = None,
    oversized: list[int] | None = None,
) -> list[tuple[int, tuple[list[int], int, int]]]:
    """The runs to show, numbered before any is left out: products that share a
    drawing share its lines by that number, and one of them can lose a line that
    another keeps."""
    verts = cast(Sequence[float], geometry.verts)
    all_near = keeps_every_line(drawing_reach(geometry), placement)
    kept = []
    for n, run in enumerate(_connected_runs(geometry)):
        if _is_untrimmed_line(ifc_file, run[2]):
            continue
        if all_near:
            kept.append((n, run))
            continue
        reason = _run_drop_reason(verts, run[0], placement)
        if reason == "size" and oversized is not None:
            oversized[0] += 1
        if reason is not None:
            continue
        kept.append((n, run))
    return kept


def drawing_reach(geometry: Triangulation | CurveDrawing) -> float:
    """The largest coordinate of a drawing, infinite when one is not finite."""
    verts = np.abs(np.array(geometry.verts, dtype=float))
    if not np.isfinite(verts).all():
        return math.inf
    return float(verts.max(initial=0.0))


def keeps_every_line(reach: float, placement: Sequence[float] | None) -> bool:
    """Whether no line of a drawing with this reach can be too far away here. False
    only means that each line has to be looked at."""
    if placement is None:
        return reach <= COORD_LIMIT_M
    # A little under the limit, so that rounding cannot make the two answers differ.
    return all(
        reach * sum(abs(placement[axis + column]) for column in (0, 4, 8))
        + abs(placement[12 + axis])
        <= COORD_LIMIT_M * 0.999
        for axis in range(3)
    )


def _run_drop_reason(
    verts: Sequence[float],
    indices: list[int],
    placement: Sequence[float] | None,
) -> str | None:
    oversized = False
    for vertex in indices:
        local = (
            verts[vertex * 3],
            verts[vertex * 3 + 1],
            verts[vertex * 3 + 2],
        )
        for axis in range(3):
            coord = _placed_coord(local, placement, axis)
            if not math.isfinite(coord):
                return "infinite"
            if abs(coord) > COORD_LIMIT_M:
                oversized = True
    return "size" if oversized else None


def _placed_coord(
    local: tuple[float, float, float],
    placement: Sequence[float] | None,
    axis: int,
) -> float:
    if placement is None:
        return local[axis]
    # ifcopenshell hands the placement column-major
    return (
        placement[axis] * local[0]
        + placement[4 + axis] * local[1]
        + placement[8 + axis] * local[2]
        + placement[12 + axis]
    )


def _is_untrimmed_line(ifc_file: file | None, curve_id: int) -> bool:
    if ifc_file is None or curve_id <= 0:
        return False
    try:
        item = ifc_file.by_id(curve_id)
    except RuntimeError:
        return False
    return isinstance(item, entity_instance) and item.is_a("IfcLine")


def _curve_style_material(
    ifc_file: file | None,
    curve_id: int,
    mapped_colours: dict[int, int | None],
) -> RenderMaterial | None:
    # ENG-12368: the curve iterator ignores IfcCurveStyle and yields DefaultMaterial.
    if ifc_file is None or curve_id <= 0:
        return None
    try:
        item = ifc_file.by_id(curve_id)
    except RuntimeError:
        return None
    if not isinstance(item, entity_instance):
        return None
    colour = _styled_curve_colour(item)
    if colour is None:
        colour = mapped_colours.get(curve_id)
    return None if colour is None else _curve_material(colour)


@lru_cache(maxsize=256)
def _curve_material(colour: int) -> RenderMaterial:
    return RenderMaterial(
        applicationId=f"ifc-curve-style-{colour}",
        name=None,
        diffuse=colour,
        opacity=1.0,
    )


def _styled_curve_colour(item: entity_instance) -> int | None:
    for styled in getattr(item, "StyledByItem", None) or ():
        try:
            colour = _colour_from_styled_item(styled)
        except Exception:
            # A line without its colour is better than an import that fails.
            logger.warning("No colour in styled item #%d", styled.id())
            continue
        if colour is not None:
            return colour
    return None


def mapped_curve_colours(
    product: entity_instance | None, ids_in_maps: dict[int, set[int]]
) -> dict[int, int | None]:
    """Colour of each curve that this product draws through a styled IfcMappedItem.

    Another product that shares the map can style the same curve differently. A
    curve that this product draws in two colours has None. ``ids_in_maps`` keeps a
    shared map from being walked again for each product.
    """
    representation = getattr(product, "Representation", None)
    if product is None or representation is None:
        return {}
    colours: dict[int, int | None] = {}
    for shape in representation.Representations or ():
        try:
            _add_mapped_colours(shape, colours, ids_in_maps)
        except Exception:
            logger.warning("Unreadable colours in product #%d", product.id())
    return colours


def _add_mapped_colours(
    shape: entity_instance,
    colours: dict[int, int | None],
    ids_in_maps: dict[int, set[int]],
) -> None:
    for mapped in shape.Items or ():
        if not mapped.is_a("IfcMappedItem"):
            continue
        colour = _styled_curve_colour(mapped)
        if colour is None:
            continue
        source = mapped_representation(mapped)
        if source is None:
            continue
        if source.id() not in ids_in_maps:
            ids_in_maps[source.id()] = _item_ids_in(source)
        for item_id in ids_in_maps[source.id()]:
            known = colours.setdefault(item_id, colour)
            if known != colour:
                colours[item_id] = None


def _item_ids_in(source: entity_instance) -> set[int]:
    found: set[int] = set()
    pending = list(source.Items or ())
    while pending:
        item = pending.pop()
        if item.id() in found:
            continue
        found.add(item.id())
        if item.is_a("IfcMappedItem"):
            representation = mapped_representation(item)
            if representation is not None:
                pending.extend(representation.Items or ())
        elif item.is_a("IfcGeometricSet"):
            pending.extend(item.Elements or ())
    return found


def _colour_from_styled_item(styled: entity_instance) -> int | None:
    if not styled.is_a("IfcStyledItem"):
        return None
    for presentation in _presentation_styles(styled):
        if not presentation.is_a("IfcCurveStyle"):
            continue
        colour = presentation.CurveColour
        if colour is None or not colour.is_a("IfcColourRgb"):
            continue
        channels = (colour.Red, colour.Green, colour.Blue)
        if None not in channels:
            return _rgb_to_argb(*channels)
    return None


def _presentation_styles(styled: entity_instance) -> list[entity_instance]:
    found: list[entity_instance] = []
    for presentation in styled.Styles or ():
        if presentation.is_a("IfcPresentationStyleAssignment"):
            found.extend(presentation.Styles or ())
        else:
            found.append(presentation)
    return found


def _rgb_to_argb(red: float, green: float, blue: float) -> int:
    r_int = max(0, min(255, int(round(red * 255))))
    g_int = max(0, min(255, int(round(green * 255))))
    b_int = max(0, min(255, int(round(blue * 255))))
    return (255 << 24) | (r_int << 16) | (g_int << 8) | b_int


def _material_to_speckle(material: style) -> RenderMaterial:
    return RenderMaterial(
        applicationId=str(material.calc_hash()),
        name=material.name,
        diffuse=_color_to_argb(material.diffuse),
        opacity=1 - material.transparency if material.has_transparency() else 1,
    )


def _color_to_argb(colour: colour) -> int:
    # Clamp values to [0, 1] and convert to 0–255
    a_int = 255
    r_int = max(0, min(255, int(round(colour.r() * 255))))
    g_int = max(0, min(255, int(round(colour.g() * 255))))
    b_int = max(0, min(255, int(round(colour.b() * 255))))

    return (a_int << 24) | (r_int << 16) | (g_int << 8) | b_int


def _pre_alloc_mesh_lists(
    geometry: Triangulation, material_ids: Sequence[int], MESH_COUNT: int
) -> list[Mesh]:
    """
    This is a performance optimisation to pre-size the lists
    since we're expecting potential hundreds of thousands of verts in a single model
    This is very much in the hot path, so worth the extra bit of convoluted logic
    """
    appId = cast(str, geometry.id)

    material_face_counts = defaultdict(int)
    for mat_id in material_ids:
        material_face_counts[mat_id] += 1

    meshes = []
    for mat_id in range(MESH_COUNT):
        face_count = material_face_counts.get(mat_id, 0)
        mesh = Mesh(
            units="m",
            vertices=[-1] * (face_count * 9),
            vertexNormals=[-1] * (face_count * 9),
            faces=[-1] * (face_count * 4),  # 1 marker + 3 vertex indices
            applicationId=f"{appId}_mat{mat_id}",
        )
        meshes.append(mesh)
    return meshes


def transposed(matrix: Any) -> list[float]:
    # ifcopenshell hands the placement column-major; bundles store row-major
    return [
        matrix[0], matrix[4], matrix[8], matrix[12],
        matrix[1], matrix[5], matrix[9], matrix[13],
        matrix[2], matrix[6], matrix[10], matrix[14],
        matrix[3], matrix[7], matrix[11], matrix[15],
    ]  # fmt: skip
