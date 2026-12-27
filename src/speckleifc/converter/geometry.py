"""Geometry conversion (the ``geometries`` namespace): split an ifcopenshell
triangulation into per-style speckle meshes or polylines paired with their render
material."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from typing import Any, cast

from ifcopenshell import file
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.ifcopenshell_wrapper import (
    Triangulation,
    colour,
    style,
)

from specklepy.objects.geometry import Mesh, Polyline
from specklepy.objects.other import RenderMaterial

# Larger than the earth, so no place on it. Grid eastings that prefix the zone
# number reach about 60,500,000 m, so the limit sits above that.
_CURVE_COORD_LIMIT_M = 1e8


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
    geometry: Triangulation,
    key: str | None = None,
    ifc_file: file | None = None,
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
    for n, (indices, material_id, _) in enumerate(
        _usable_runs(geometry, ifc_file, placement, oversized)
    ):
        value = [verts[v * 3 + axis] for v in indices for axis in range(3)]
        polyline = Polyline(value=value, units="m", applicationId=f"{key}_crv{n}")
        result.append((polyline, _material_to_speckle(materials[material_id])))
    return result


def curve_ids(
    geometry: Triangulation,
    ifc_file: file | None = None,
    placement: Sequence[float] | None = None,
) -> list[int]:
    """The step id of the curve behind each polyline of ``curves_to_speckle``."""
    return [curve_id for _, _, curve_id in _usable_runs(geometry, ifc_file, placement)]


def _connected_runs(geometry: Triangulation) -> list[tuple[list[int], int, int]]:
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
    geometry: Triangulation,
    ifc_file: file | None,
    placement: Sequence[float] | None = None,
    oversized: list[int] | None = None,
) -> list[tuple[list[int], int, int]]:
    verts = cast(Sequence[float], geometry.verts)
    kept = []
    for run in _connected_runs(geometry):
        # ENG-12412: an IfcLine with no trim is endless; drop it by kind first.
        if _is_untrimmed_line(ifc_file, run[2]):
            continue
        reason = _run_drop_reason(verts, run[0], placement)
        if reason == "size" and oversized is not None:
            oversized[0] += 1
        if reason is not None:
            continue
        kept.append(run)
    return kept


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
            if abs(coord) > _CURVE_COORD_LIMIT_M:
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
