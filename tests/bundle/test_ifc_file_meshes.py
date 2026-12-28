"""Meshes are read from the file, and IfcOpenShell only says where they go."""

from __future__ import annotations

import logging

import duckdb
import numpy as np
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

from speckleifc.converter import file_meshes  # noqa: E402
from speckleifc.converter.file_meshes import FileMeshes  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle.model import parse_transform  # noqa: E402
from specklepy.bundle.sgeo import decode  # noqa: E402
from specklepy.bundle.spec import NodeKind, Rel  # noqa: E402
from tests.bundle.test_ifc_shared_solids import (  # noqa: E402
    _axis,
    _guid,
    _NoProgress,
    _project,
    _style,
    _wall,
)


@pytest.fixture(autouse=True)
def nothing_falls_back(request, caplog):
    """IfcOpenShell gets a second chance, which would hide most mistakes."""
    yield
    if "lost" not in request.node.name:
        messages = " ".join(record.message for record in caplog.get_records("call"))
        assert "shaping them again" not in messages
        assert "shapes every mesh" not in messages


@pytest.fixture(autouse=True)
def small_meshes_are_read_too(monkeypatch):
    monkeypatch.setattr(file_meshes, "_FEWEST_FACES", 1)


CUBE = [
    (0, 0, 0),
    (1, 0, 0),
    (1, 1, 0),
    (0, 1, 0),
    (0, 0, 1),
    (1, 0, 1),
    (1, 1, 1),
    (0, 1, 1),
]
CUBE_FACES = [
    (3, 2, 1, 0),
    (4, 5, 6, 7),
    (0, 1, 5, 4),
    (1, 2, 6, 5),
    (2, 3, 7, 6),
    (3, 0, 4, 7),
]
KINDS = ("IfcTriangulatedFaceSet", "IfcPolygonalFaceSet", "IfcFacetedBrep")


def _mesh(f, kind: str, points=CUBE, faces=CUBE_FACES, turned=False):
    points = [tuple(float(c) for c in p) for p in points]
    if kind == "IfcFacetedBrep":
        corners = [f.create_entity("IfcCartesianPoint", p) for p in points]
        shell = []
        for face in faces:
            loop = f.create_entity("IfcPolyLoop", [corners[i] for i in face])
            bound = f.create_entity("IfcFaceOuterBound", loop, not turned)
            shell.append(f.create_entity("IfcFace", [bound]))
        return f.create_entity(kind, f.create_entity("IfcClosedShell", shell))
    coordinates = f.create_entity("IfcCartesianPointList3D", points)
    if kind == "IfcPolygonalFaceSet":
        rows = [
            f.create_entity("IfcIndexedPolygonalFace", [i + 1 for i in face])
            for face in faces
        ]
        return f.create_entity(kind, Coordinates=coordinates, Faces=rows)
    rows = [
        (face[0] + 1, face[i] + 1, face[i + 1] + 1)
        for face in faces
        for i in range(1, len(face) - 1)
    ]
    return f.create_entity(kind, Coordinates=coordinates, CoordIndex=rows)


def _mapped(f, body, items, **operator):
    axes = {
        name: f.create_entity("IfcDirection", [float(c) for c in axis])
        for name, axis in operator.items()
        if name.startswith("Axis")
    }
    source = f.create_entity(
        "IfcRepresentationMap",
        _axis(f),
        f.create_entity("IfcShapeRepresentation", body, "Body", "Tessellation", items),
    )
    target = f.create_entity(
        "IfcCartesianTransformationOperator3DnonUniform",
        **{
            "LocalOrigin": f.create_entity("IfcCartesianPoint", (0.0, 0.0, 0.0)),
            **operator,
            **axes,
        },
    )
    return f.create_entity("IfcMappedItem", source, target)


def _cut(f, product, item):
    opening = _wall(f, product.Representation.Representations[0][0], "O", item, "B", 0)
    placement = opening.ObjectPlacement
    opening = f.create_entity(
        "IfcOpeningElement",
        GlobalId=_guid(),
        ObjectPlacement=placement,
        Representation=opening.Representation,
    )
    f.create_entity(
        "IfcRelVoidsElement",
        GlobalId=_guid(),
        RelatingBuildingElement=product,
        RelatedOpeningElement=opening,
    )


def _shown(f, tmp_path) -> dict[str, np.ndarray]:
    """GlobalId → the triangles in the model, each three points in metres"""
    files = ImportJob(f, str(tmp_path), "mesh", _NoProgress()).run()
    con = duckdb.connect()

    def rows(table: str, columns: str):
        path = f"{files.directory}/mesh.{table}.parquet"
        return con.execute(f"SELECT {columns} FROM read_parquet('{path}')").fetchall()

    relations = rows("envelope.relations", "rel, src, dst")
    nodes = {n: (d, t) for n, d, t in rows("envelope.nodes", "id, def_ref, transform")}
    kinds = dict(rows("envelope.nodes", "id, kind"))
    meshes = {
        g: decode(bytes(c)) for g, c in rows("geometries", "geometryIndex, content")
    }
    names = dict(rows("eav.objects", "object_index, application_id"))
    shown: dict[str, list[np.ndarray]] = {}
    for _, source, node in (r for r in relations if r[0] == Rel.DISPLAY_INSTANCE):
        assert kinds[node] == NodeKind.INSTANCE
        definition, transform = nodes[node]
        matrix = np.array(parse_transform(transform)).reshape(4, 4)
        for mesh in (
            meshes[r[2]] for r in relations if r[:2] == (Rel.DEFINES, definition)
        ):
            if not hasattr(mesh, "faces"):
                continue
            points = np.array(mesh.vertices).reshape(-1, 3)
            points = points @ matrix[:3, :3].T + matrix[:3, 3]
            corners = np.array(mesh.faces).reshape(-1, 4)[:, 1:]
            shown.setdefault(names[source], []).append(points[corners])
    return {name: np.concatenate(parts) for name, parts in shown.items()}


def _material_names(tmp_path) -> list[str]:
    """The name of the material of each mesh"""
    path = f"{tmp_path}/mesh.envelope"
    rows = duckdb.sql(
        f"""SELECT m.name FROM read_parquet('{path}.relations.parquet') r
        JOIN read_parquet('{path}.nodes.parquet') m ON r.dst = m.id
        WHERE r.rel = {int(Rel.HAS_MATERIAL)} ORDER BY r.src"""
    ).fetchall()
    return [name for (name,) in rows]


def _area(triangles) -> float:
    a, b, c = np.moveaxis(np.asarray(triangles), 1, 0)
    return float(np.linalg.norm(np.cross(b - a, c - a), axis=1).sum() / 2)


def _volume(triangles) -> float:
    """More than zero only for a closed shape whose faces look outward"""
    a, b, c = np.moveaxis(np.asarray(triangles), 1, 0)
    return float(np.einsum("ij,ij", a, np.cross(b, c)) / 6)


def _file(schema="IFC4"):
    f, body, storey = _project(schema)
    return f, body


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize(
    ("schema", "kind"), [("IFC2X3", "IfcFacetedBrep"), *(("IFC4", k) for k in KINDS)]
)
def test_a_mesh_keeps_its_place_and_faces(schema, kind, turned, tmp_path):
    f, body = _file(schema)
    if turned and kind != "IfcFacetedBrep":
        pytest.skip("only a brep can say that an outline is the other way round")
    faces = [face[::-1] for face in CUBE_FACES] if turned else CUBE_FACES
    wall = _wall(f, body, "W", _mesh(f, kind, faces=faces, turned=turned), "B", 5.0)

    triangles = _shown(f, tmp_path)[wall.GlobalId]

    assert len(triangles) == 12
    assert np.allclose(triangles.min(axis=(0, 1)), (5, 0, 0))
    assert np.allclose(triangles.max(axis=(0, 1)), (6, 1, 1))
    assert _area(triangles) == pytest.approx(6)
    assert _volume(triangles) == pytest.approx(1)


@pytest.mark.parametrize("kind", KINDS)
def test_ifcopenshell_does_not_get_the_mesh_and_the_file_is_restored(kind):
    f, body = _file()
    wall = _wall(f, body, "W", _mesh(f, kind), "B", 0.0)
    before = f.to_string()

    with FileMeshes(f):
        (item,) = wall.Representation.Representations[0].Items
        assert item.is_a("IfcTriangulatedFaceSet")
        assert len(item.CoordIndex) == 5

    assert f.to_string() == before


@pytest.mark.parametrize("kind", KINDS)
def test_a_mesh_in_millimetres(kind, tmp_path):
    f, body = _file()
    f.by_type("IfcSIUnit")[0].Prefix = "MILLI"
    small = [[0.5 * c for c in p] for p in CUBE]
    wall = _wall(f, body, "W", _mesh(f, kind, small), "B", 2000.0)

    triangles = _shown(f, tmp_path)[wall.GlobalId]

    assert _area(triangles) == pytest.approx(6 * 0.0005**2)
    assert np.allclose(triangles.min(axis=(0, 1)), (2, 0, 0))


@pytest.mark.parametrize(
    ("operator", "size"),
    [
        ({"Axis1": (0, 1, 0), "Axis2": (-1, 0, 0), "Axis3": (0, 0, 1)}, (1, 1, 1)),
        ({"Axis1": (-1, 0, 0), "Axis2": (0, 1, 0), "Axis3": (0, 0, 1)}, (1, 1, 1)),
        ({"Scale": 2.0, "Scale2": 3.0, "Scale3": 4.0}, (2, 3, 4)),
    ],
    ids=["turned", "mirrored", "uneven"],
)
def test_a_map_places_the_mesh(operator, size, tmp_path):
    f, body = _file()
    item = _mapped(f, body, [_mesh(f, "IfcPolygonalFaceSet")], **operator)
    wall = _wall(f, body, "W", item, "MappedRepresentation", 0.0)

    triangles = _shown(f, tmp_path)[wall.GlobalId]

    assert np.allclose(np.ptp(triangles, axis=(0, 1)), size)
    assert _volume(triangles) == pytest.approx(np.prod(size))


@pytest.mark.parametrize("kinds", [KINDS[:1], KINDS[1:]])
def test_one_map_used_twice_in_a_product_shows_twice(kinds, tmp_path):
    f, body = _file()
    item = _mapped(f, body, [_mesh(f, kind) for kind in kinds])
    wall = _wall(f, body, "W", item, "MappedRepresentation", 0.0)
    away = f.create_entity("IfcCartesianPoint", (10.0, 0.0, 0.0))
    move = f.create_entity("IfcCartesianTransformationOperator3D", LocalOrigin=away)
    again = f.create_entity("IfcMappedItem", item.MappingSource, move)
    wall.Representation.Representations[0].Items = [item, again]

    triangles = _shown(f, tmp_path)[wall.GlobalId]

    assert len(triangles) == 2 * len(kinds) * 12
    assert np.allclose(np.ptp(triangles, axis=(0, 1)), (11, 1, 1))


def test_each_item_keeps_its_colour(tmp_path):
    f, body = _file("IFC2X3")
    items = [
        _mesh(f, "IfcFacetedBrep"),
        _mesh(f, "IfcFacetedBrep", [(x + 3, y, z) for x, y, z in CUBE]),
    ]
    for item, name, rgb in zip(
        items, ("red", "blue"), ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)), strict=True
    ):
        f.create_entity("IfcStyledItem", item, [_style(f, name, rgb)], None)
    wall = _wall(f, body, "W", items[0], "Brep", 0.0)
    wall.Representation.Representations[0].Items = items

    _shown(f, tmp_path)

    assert _material_names(tmp_path) == ["red", "blue"]


# ── only IfcOpenShell can cut a solid ────────────────────────────────────────


@pytest.mark.parametrize("kind", KINDS)
def test_an_opening_still_cuts_a_mesh(kind, tmp_path):
    f, body = _file()
    wall = _wall(f, body, "W", _mesh(f, kind), "B", 0.0)
    _cut(f, wall, _mesh(f, kind, [(x, y / 2, z) for x, y, z in CUBE]))

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(0.5)


def test_an_opening_still_cuts_a_mapped_mesh(tmp_path):
    f, body = _file()
    item = _mapped(f, body, [_mesh(f, KINDS[0])])
    wall = _wall(f, body, "W", item, "MappedRepresentation", 0.0)
    _cut(f, wall, _mesh(f, KINDS[0], [(x, y / 2, z) for x, y, z in CUBE]))

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(0.5)


def test_an_opening_of_an_assembly_still_cuts_its_part(tmp_path):
    f, body = _file()
    whole = _wall(f, body, "W", _mesh(f, KINDS[0]), "B", 0.0)
    part = _wall(f, body, "P", _mesh(f, KINDS[0]), "B", 0.0)
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=whole,
        RelatedObjects=[part],
    )
    _cut(f, whole, _mesh(f, KINDS[0], [(x, y / 2, z) for x, y, z in CUBE]))

    assert _volume(_shown(f, tmp_path)[part.GlobalId]) == pytest.approx(0.5)


def test_a_mesh_in_a_boolean_is_still_cut(tmp_path):
    f, body = _file()
    half = _mesh(f, "IfcFacetedBrep", [(x, y / 2, z) for x, y, z in CUBE])
    item = f.create_entity(
        "IfcBooleanResult", "DIFFERENCE", _mesh(f, "IfcFacetedBrep"), half
    )
    wall = _wall(f, body, "W", item, "CSG", 0.0)
    with FileMeshes(f) as meshes:
        assert not meshes._meshes

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(0.5)


# ── faces ────────────────────────────────────────────────────────────────────

NOTCHED = [(0, 0), (4, 0), (4, 3), (2, 1), (0, 3)]


def _face_area(tmp_path, points, faces, kind="IfcPolygonalFaceSet") -> float:
    f, body = _file()
    wall = _wall(f, body, "W", _mesh(f, kind, points, faces), "B", 0.0)
    return _area(_shown(f, tmp_path)[wall.GlobalId])


@pytest.mark.parametrize("first", range(5))
@pytest.mark.parametrize("kind", KINDS[1:])
def test_a_notched_face(first, kind, tmp_path):
    points = [(x, y, 0) for x, y in NOTCHED[first:] + NOTCHED[:first]]

    assert _face_area(tmp_path, points, [range(5)], kind) == pytest.approx(8)


def test_a_notched_face_that_is_bent(tmp_path):
    points = [(x, y, 0.05 * (x == 4 and y == 3)) for x, y in NOTCHED]

    assert _face_area(tmp_path, points, [range(5)]) == pytest.approx(8, rel=0.01)


def test_a_corner_given_twice_does_not_drop_a_bent_face(tmp_path):
    points = [(x, y, 0.05 * (x == 4 and y == 3)) for x, y in NOTCHED]
    points.insert(2, points[2])

    assert _face_area(tmp_path, points, [range(6)]) == pytest.approx(8, rel=0.01)


def test_a_twisted_face_keeps_its_four_corners(tmp_path):
    f, body = _file()
    points = [(2, 0, 2), (1, 2, 0), (2, 2, 2), (0, 1, 0)]
    mesh = _mesh(f, "IfcPolygonalFaceSet", points, [range(4)])
    wall = _wall(f, body, "W", mesh, "B", 0.0)

    triangles = _shown(f, tmp_path)[wall.GlobalId]

    assert {tuple(p) for p in triangles.reshape(-1, 3)} == set(points)


def test_a_window_joined_to_the_edge_stays_open(tmp_path):
    # A window in a wall, cut free by an edge that runs there and back
    outer = [(0, 0, 0), (8, 0, 0), (8, 8, 0), (0, 8, 0)]
    window = [(2, 2, 0), (2, 6, 0), (6, 6, 0), (6, 2, 0)]
    face = [0, 1, 2, 3, 0, 4, 5, 6, 7, 4]
    f, body = _file()
    mesh = _mesh(f, "IfcPolygonalFaceSet", outer + window, [face])
    wall = _wall(f, body, "W", mesh, "B", 0.0)

    with FileMeshes(f) as meshes:
        assert not meshes._meshes  # IfcOpenShell can split it, and we cannot
    assert _area(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(48)


@pytest.mark.parametrize(
    "outline",
    [
        [(0, 0), (2, 2), (2, 0), (0, 1)],
        [(0.5, 2.5), (3, 1), (3, 4), (3.5, 0.5), (1, 3)],
    ],
)
def test_an_outline_that_crosses_itself_is_not_split_here(outline):
    corners = np.array([(x, y, 0) for x, y in outline], dtype=float)

    assert file_meshes._clip_ears(corners)[0] is None


def test_a_mesh_with_a_hole_in_a_face_goes_to_ifcopenshell(tmp_path):
    f, body = _file()
    points = [(0, 0, 0), (8, 0, 0), (8, 8, 0), (0, 8, 0)]
    points += [(2, 2, 0), (6, 2, 0), (6, 6, 0), (2, 6, 0), (0, 0, 9), (8, 0, 9)]
    mesh = _mesh(f, "IfcPolygonalFaceSet", points, [(0, 1, 9, 8)])
    holed = f.create_entity(
        "IfcIndexedPolygonalFaceWithVoids", (1, 2, 3, 4), [(5, 6, 7, 8)]
    )
    mesh.Faces = [holed, *mesh.Faces]
    wall = _wall(f, body, "W", mesh, "B", 0.0)

    assert _area(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(48 + 72)


def test_a_sheet_keeps_both_of_its_sides(tmp_path):
    sheet = [(0, 1, 2), (2, 1, 0)]

    assert _face_area(tmp_path, CUBE, sheet, KINDS[0]) == pytest.approx(1)


@pytest.mark.parametrize("again", [(1, 2, 0), (9, 10, 8)])
def test_a_triangle_held_twice_shows_once(again, tmp_path):
    points = [*CUBE, *CUBE]

    assert _face_area(tmp_path, points, [(0, 1, 2), again]) == pytest.approx(0.5)


def test_a_point_that_no_face_uses_does_not_move_the_mesh(tmp_path):
    f, body = _file()
    mesh = _mesh(f, KINDS[0], [*CUBE, (9e11, 0, 0)])
    wall = _wall(f, body, "W", mesh, "B", 0.0)

    triangles = _shown(f, tmp_path)[wall.GlobalId]

    assert np.abs(triangles - triangles.round()).max() < 1e-9


# ── what goes wrong ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("corner", [0, 99])
def test_a_mesh_with_a_corner_that_does_not_exist_is_left_to_ifcopenshell(
    corner, tmp_path
):
    f, body = _file()
    broken = _mesh(f, KINDS[0])
    broken.CoordIndex = [(1, 2, 3), (1, 2, corner)]
    _wall(f, body, "broken", broken, "B", 0.0)
    good = _wall(f, body, "good", _mesh(f, KINDS[0]), "B", 0.0)
    with FileMeshes(f) as meshes:
        assert len(meshes._meshes) == 1

    assert _volume(_shown(f, tmp_path)[good.GlobalId]) == pytest.approx(1)


def test_a_lost_stand_in_is_shaped_by_ifcopenshell(tmp_path, monkeypatch, caplog):
    f, body = _file()
    wall = _wall(f, body, "W", _mesh(f, KINDS[0]), "B", 5.0)
    monkeypatch.setattr(FileMeshes, "_place", lambda *_: None)

    with caplog.at_level(logging.WARNING):
        triangles = _shown(f, tmp_path)[wall.GlobalId]

    assert _volume(triangles) == pytest.approx(1)
    assert np.allclose(triangles.max(axis=(0, 1)), (6, 1, 1))
    assert "shaping them again" in caplog.text


def test_only_the_product_whose_stand_in_is_lost_is_shaped_again(tmp_path, monkeypatch):
    f, body = _file()
    for i in range(3):
        _wall(f, body, "W", _mesh(f, KINDS[0]), "B", float(i))
    placed, calls = FileMeshes._placed, []

    def loses_the_first(self, *args):
        calls.append(args)
        if len(calls) == 1:
            raise file_meshes.StandInLostError
        return placed(self, *args)

    monkeypatch.setattr(FileMeshes, "_placed", loses_the_first)
    job = ImportJob(f, str(tmp_path), "mesh", _NoProgress())
    job.run()

    assert len(calls) == 3
    assert job.geometries_count == 3


@pytest.mark.parametrize("first", [0, 7])
def test_the_corners_of_a_stand_in_are_found_in_any_order(first):
    faces = [file_meshes._FACES[i][::-1] for i in (3, 0, 4, 1, 2)]
    place = np.array([(0, -2, 0), (3, 0, 0), (0, 0, first + 1)], dtype=float)
    corners = file_meshes._CORNERS[[c for face in faces for c in face]] @ place + 100

    assert file_meshes._corner_order(corners) == tuple(c for f in faces for c in f)


def test_a_mesh_of_few_faces_is_left_to_ifcopenshell(monkeypatch):
    monkeypatch.setattr(file_meshes, "_FEWEST_FACES", 7)
    f, body = _file()
    walls = [_wall(f, body, "W", _mesh(f, kind), "B", 0.0) for kind in KINDS]
    items = [wall.Representation.Representations[0].Items[0].id() for wall in walls]

    with FileMeshes(f):
        now = [wall.Representation.Representations[0].Items[0].id() for wall in walls]

    # A cube has twelve triangles but six faces.
    assert [a == b for a, b in zip(now, items, strict=True)] == [False, True, True]


@pytest.mark.parametrize("schema", ["IFC2X3", "IFC4"])
def test_the_first_of_two_styles_is_shown(schema, tmp_path):
    f, body = _file(schema)
    names = [f"style {i}" for i in range(6)]
    mesh = _mesh(f, "IfcFacetedBrep")
    for name in names:
        f.create_entity("IfcStyledItem", mesh, [_style(f, name, (1.0, 0, 0))], None)
    _wall(f, body, "W", mesh, "B", 0.0)

    _shown(f, tmp_path)

    assert _material_names(tmp_path) == names[:1]
    assert [s.Styles[0].Styles[0].Name for s in mesh.StyledByItem] == names


def test_a_mesh_lost_for_want_of_area_does_not_hide_the_lines_of_its_product(tmp_path):
    f, body = _file()
    flat = _mesh(f, KINDS[0], [(1, 1, 1)] * 8)
    wall = _wall(f, body, "lost", flat, "Tessellation", 0.0)
    ends = [f.create_entity("IfcCartesianPoint", p) for p in ((0.0,) * 3, (1.0,) * 3)]
    axis = f.create_entity(
        "IfcShapeRepresentation",
        f.create_entity(
            "IfcGeometricRepresentationSubContext",
            ContextIdentifier="Axis",
            ContextType="Model",
            ParentContext=body.ParentContext,
            TargetView="GRAPH_VIEW",
        ),
        "Axis",
        "Curve3D",
        [f.create_entity("IfcPolyline", ends)],
    )
    wall.Representation.Representations = [
        *wall.Representation.Representations,
        axis,
    ]

    job = ImportJob(f, str(tmp_path), "mesh", _NoProgress())
    job.run()

    assert job.curve_geometries_count == 1


def test_a_lost_stand_in_in_a_plan_context_is_found_again(tmp_path, monkeypatch):
    f, body = _file()
    model = body.ParentContext
    f.by_type("IfcProject")[0].RepresentationContexts = [
        model,
        plan := f.create_entity(
            "IfcGeometricRepresentationContext",
            ContextType="Plan",
            CoordinateSpaceDimension=3,
            WorldCoordinateSystem=_axis(f),
        ),
    ]
    wall = _wall(f, plan, "W", _mesh(f, KINDS[0]), "Tessellation", 0.0)
    # The Model context holds no solid, but enough for IfcOpenShell to look there only
    ends = [f.create_entity("IfcCartesianPoint", p) for p in ((0.0,) * 3, (1.0,) * 3)]
    _wall(f, body, "line", f.create_entity("IfcPolyline", ends), "Curve3D", 0.0)
    # and one that IfcOpenShell shapes at once, from the Plan context
    other = _mesh(f, KINDS[0])
    other.PnIndex = list(range(1, 9))
    _wall(f, plan, "other", other, "Tessellation", 5.0)
    monkeypatch.setattr(FileMeshes, "_place", lambda *_: None)

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(1)


def test_a_style_that_lists_the_mesh_does_not_stop_the_import(tmp_path):
    f, body = _file()
    mesh = _mesh(f, KINDS[0])
    f.create_entity("IfcStyledItem", None, [_style(f, "S", (1.0, 0, 0))], None)
    wall = _wall(f, body, "W", mesh, "B", 0.0)
    f = ifcopenshell.file.from_string(_with_mesh_as_style(f, mesh))

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(1)


def _with_mesh_as_style(f, mesh) -> str:
    """ifcopenshell refuses to make this, but a file can hold it."""
    return f.to_string().replace("IFCSTYLEDITEM($,(", f"IFCSTYLEDITEM($,(#{mesh.id()},")


def test_when_all_is_lost_the_file_is_put_back_and_imports_as_before(
    tmp_path, monkeypatch
):
    f, body = _file()
    walls = [_wall(f, body, "W", _mesh(f, kind), "B", 0.0) for kind in KINDS]
    before = f.to_string()
    put, calls = FileMeshes._replace, []

    def fails_at_the_second(self, *args):
        calls.append(args)
        if len(calls) == 2:
            raise ValueError
        put(self, *args)

    monkeypatch.setattr(FileMeshes, "_replace", fails_at_the_second)
    with FileMeshes(f):
        assert f.to_string() == before

    calls.clear()
    shown = _shown(f, tmp_path)
    assert [_volume(shown[w.GlobalId]) for w in walls] == pytest.approx([1, 1, 1])


# ── files made to be slow ────────────────────────────────────────────────────


def test_meshes_that_share_a_point_list_hold_their_own_points_only():
    f, body = _file()
    points = [(float(i), float(i % 7), 0.0) for i in range(5000)]
    mesh = _mesh(f, KINDS[0], points, [(0, 1, 2), (2, 1, 3)])
    others = [
        f.create_entity(KINDS[0], mesh.Coordinates, CoordIndex=mesh.CoordIndex)
        for _ in range(20)
    ]
    for item in others:
        _wall(f, body, "W", item, "B", 0.0)

    with FileMeshes(f) as meshes:
        held = [mesh.points for mesh in meshes._meshes.values()]

    assert len(held) == 20
    assert all(len(p) == 4 and p.base is None for p in held)


def test_outlines_that_take_long_to_split_go_to_ifcopenshell(monkeypatch):
    monkeypatch.setattr(file_meshes, "_MOST_TURNS", 250)
    f, body = _file()
    points = [(x, y, 0) for x, y in NOTCHED]
    _, turns = file_meshes._clip_ears(np.array(points, dtype=float))
    assert 100 < turns < 125
    split, calls = file_meshes._clip_ears, []
    monkeypatch.setattr(
        file_meshes, "_clip_ears", lambda c: calls.append(c) or split(c)
    )
    for _ in range(9):
        _wall(f, body, "W", _mesh(f, KINDS[1], points, [range(5)]), "B", 0.0)

    with FileMeshes(f) as meshes:
        assert len(meshes._meshes) == 3
    assert len(calls) == 3


@pytest.mark.parametrize("schema", ["IFC2X3", "IFC4"])
@pytest.mark.parametrize(
    "line",
    [
        "IFCPRESENTATIONLAYERASSIGNMENT('L',$,#{},$)",
        "IFCSHAPEREPRESENTATION(#{context},'Body','Brep',#{})",
    ],
)
def test_a_mesh_where_a_list_belongs_does_not_stop_the_import(line, schema, tmp_path):
    f, body = _file(schema)
    mesh = _mesh(f, "IfcFacetedBrep")
    wall = _wall(f, body, "W", mesh, "Brep", 0.0)
    line = line.format(mesh.id(), context=body.id())
    f = ifcopenshell.file.from_string(
        f.to_string().replace("DATA;\n", f"DATA;\n#9999={line};\n")
    )
    assert len(f.get_inverse(f.by_id(mesh.id()))) == 2

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(1)


def test_a_mesh_lost_in_the_model_context_does_not_hide_a_plan_context(tmp_path):
    f, body = _file()
    model = body.ParentContext
    plan = f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Plan",
        CoordinateSpaceDimension=3,
        WorldCoordinateSystem=_axis(f),
    )
    f.by_type("IfcProject")[0].RepresentationContexts = [model, plan]
    _wall(f, body, "flat", _mesh(f, KINDS[0], [(1, 1, 1)] * 8), "Tessellation", 0.0)
    wall = _wall(f, plan, "W", _mesh(f, KINDS[0]), "Tessellation", 0.0)

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(1)


@pytest.mark.parametrize("kind", KINDS[1:])
@pytest.mark.parametrize("again", [(1, 2, 3, 0), (9, 10, 11, 8)])
def test_a_face_held_twice_shows_once(again, kind, tmp_path):
    f, body = _file()
    points = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), *[(5, 5, 5)] * 4]
    points += points[:4]
    wall = _wall(f, body, "W", _mesh(f, kind, points, [(0, 1, 2, 3), again]), "B", 0.0)

    assert _area(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(1)


def test_a_face_without_any_area_does_not_send_the_mesh_to_ifcopenshell(tmp_path):
    f, body = _file()
    cube = [(3, 2, 1, 0), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6)]
    faces = [*cube, (3, 0, 4, 7), (0, 1, 1, 0)]
    wall = _wall(f, body, "W", _mesh(f, KINDS[1], CUBE, faces), "B", 0.0)
    with FileMeshes(f) as meshes:
        assert len(meshes._meshes) == 1

    assert _volume(_shown(f, tmp_path)[wall.GlobalId]) == pytest.approx(1)


@pytest.mark.parametrize("kind", KINDS[:2])
def test_a_mesh_that_numbers_its_points_anew_is_left_to_ifcopenshell(kind):
    f, body = _file()
    mesh = _mesh(f, kind, [(9, 9, 9), *CUBE])
    mesh.PnIndex = list(range(2, 10))
    _wall(f, body, "W", mesh, "B", 0.0)

    with FileMeshes(f) as meshes:
        assert not meshes._meshes


def test_products_whose_stand_in_is_lost_do_not_slow_each_other(tmp_path, monkeypatch):
    f, body = _file()
    for i in range(5):
        _wall(f, body, "lost", _mesh(f, KINDS[0]), "B", float(i))
    tried = []
    place = FileMeshes._place

    def not_found(self, corners):
        tried.append(len(self._orders))
        place(self, corners)

    monkeypatch.setattr(FileMeshes, "_place", not_found)
    _shown(f, tmp_path)

    assert max(tried) <= 2
