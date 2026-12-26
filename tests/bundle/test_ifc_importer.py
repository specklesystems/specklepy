"""ImportJob relationship rails over a synthetic in-memory IFC (no geometry) —
exercises the branches the sample files don't cover: raw-class container subtypes,
IN_ROOM/BOUNDS/HOSTED_ON/IN_ASSEMBLY/IN_GROUP, directed vs undirected CONNECTS_TO,
system label folding, and the double-reachable-element policy."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")  # requires the [speckleifc] extra

from speckleifc.converter.node import MEP_SYSTEM_SUBTYPE  # noqa: E402
from speckleifc.ifc_openshell_helpers import cut_decomposition_loops  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle.spec import NODE_KINDS, NodeKind, Rel  # noqa: E402

BASE = "syn"


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _guid() -> str:
    return ifcopenshell.guid.new()


GUIDS: dict[str, str] = {}


def _named_guid(label: str) -> str:
    return GUIDS.setdefault(label, _guid())


def _synthetic_file():
    f = ifcopenshell.file(schema="IFC4")
    proj = f.create_entity(
        "IfcProject", GlobalId=_named_guid("project"), Name="Project"
    )
    si = f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")
    proj.UnitsInContext = f.create_entity("IfcUnitAssignment", Units=[si])

    site = f.create_entity("IfcSite", GlobalId=_named_guid("site"), Name="Site")
    storey = f.create_entity(
        "IfcBuildingStorey",
        GlobalId=_named_guid("storey"),
        Name="L1",
        Elevation=3.0,
    )
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=proj,
        RelatedObjects=[site],
    )
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=site,
        RelatedObjects=[storey],
    )

    wall = f.create_entity("IfcWall", GlobalId=_named_guid("wall"), Name="Wall")
    door = f.create_entity("IfcDoor", GlobalId=_named_guid("door"), Name="Door")
    assembly = f.create_entity(
        "IfcElementAssembly", GlobalId=_named_guid("assembly"), Name="Truss"
    )
    member = f.create_entity("IfcMember", GlobalId=_named_guid("member"), Name="Chord")
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=assembly,
        RelatedObjects=[member],
    )

    space = f.create_entity("IfcSpace", GlobalId=_named_guid("space"), Name="Room")
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=storey,
        RelatedObjects=[space],
    )
    chair = f.create_entity(
        "IfcFurnishingElement", GlobalId=_named_guid("chair"), Name="Chair"
    )
    f.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=_guid(),
        RelatingStructure=space,
        RelatedElements=[chair],
    )

    pipe_a = f.create_entity(
        "IfcFlowSegment", GlobalId=_named_guid("pipe_a"), Name="Pipe A"
    )
    pipe_b = f.create_entity(
        "IfcFlowSegment", GlobalId=_named_guid("pipe_b"), Name="Pipe B"
    )
    pipe_x = f.create_entity(
        "IfcFlowSegment", GlobalId=_named_guid("pipe_x"), Name="Pipe X"
    )
    pipe_y = f.create_entity(
        "IfcFlowSegment", GlobalId=_named_guid("pipe_y"), Name="Pipe Y"
    )
    pipe_z = f.create_entity(
        "IfcFlowSegment", GlobalId=_named_guid("pipe_z"), Name="Pipe Z"
    )

    f.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=_guid(),
        RelatingStructure=storey,
        RelatedElements=[wall, door, assembly, pipe_a, pipe_b, pipe_x, pipe_y, pipe_z],
    )
    # the wall is deliberately reachable twice (storey containment + space
    # containment) — the importer must keep the first conversion and not crash
    f.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=_guid(),
        RelatingStructure=space,
        RelatedElements=[wall],
    )

    # hosting: wall ← opening ← door
    opening = f.create_entity("IfcOpeningElement", GlobalId=_named_guid("opening"))
    f.create_entity(
        "IfcRelVoidsElement",
        GlobalId=_guid(),
        RelatingBuildingElement=wall,
        RelatedOpeningElement=opening,
    )
    f.create_entity(
        "IfcRelFillsElement",
        GlobalId=_guid(),
        RelatingOpeningElement=opening,
        RelatedBuildingElement=door,
    )

    # space boundary: wall bounds the room
    f.create_entity(
        "IfcRelSpaceBoundary",
        GlobalId=_guid(),
        RelatingSpace=space,
        RelatedBuildingElement=wall,
    )

    # group: wall in a plain IfcGroup
    group = f.create_entity("IfcGroup", GlobalId=_named_guid("group"), Name="G1")
    f.create_entity(
        "IfcRelAssignsToGroup",
        GlobalId=_guid(),
        RelatedObjects=[wall],
        RelatingGroup=group,
    )

    # systems: predefined type folded into the label; name == type must not repeat
    hvac = f.create_entity(
        "IfcDistributionSystem",
        GlobalId=_named_guid("hvac"),
        Name="HVAC",
        PredefinedType="AIRCONDITIONING",
    )
    f.create_entity(
        "IfcRelAssignsToGroup",
        GlobalId=_guid(),
        RelatedObjects=[pipe_a, pipe_b, pipe_z],
        RelatingGroup=hvac,
    )
    pwc = f.create_entity(
        "IfcDistributionSystem",
        GlobalId=_named_guid("pwc"),
        Name="S_PWC",
        ObjectType="S_PWC",
    )
    # pipe_a belongs to both systems — multi-system membership must survive
    f.create_entity(
        "IfcRelAssignsToGroup",
        GlobalId=_guid(),
        RelatedObjects=[pipe_x, pipe_a, pipe_z],
        RelatingGroup=pwc,
    )

    # ports: a→b directed (SOURCE→SINK), x↔y undirected (SOURCEANDSINK)
    def _port(owner, flow, label):
        port = f.create_entity(
            "IfcDistributionPort", GlobalId=_named_guid(label), FlowDirection=flow
        )
        f.create_entity(
            "IfcRelNests",
            GlobalId=_guid(),
            RelatingObject=owner,
            RelatedObjects=[port],
        )
        return port

    f.create_entity(
        "IfcRelConnectsPorts",
        GlobalId=_guid(),
        RelatingPort=_port(pipe_a, "SOURCE", "port_a"),
        RelatedPort=_port(pipe_b, "SINK", "port_b"),
    )
    f.create_entity(
        "IfcRelConnectsPorts",
        GlobalId=_guid(),
        RelatingPort=_port(pipe_x, "SOURCEANDSINK", "port_x"),
        RelatedPort=_port(pipe_y, "SOURCEANDSINK", "port_y"),
    )
    # a and z share both systems, which does not say which one the connection is in
    f.create_entity(
        "IfcRelConnectsPorts",
        GlobalId=_guid(),
        RelatingPort=_port(pipe_a, "SOURCE", "port_a2"),
        RelatedPort=_port(pipe_z, "SINK", "port_z"),
    )
    # an opening is not converted, so a connection to its port has no second end
    f.create_entity(
        "IfcRelConnectsPorts",
        GlobalId=_guid(),
        RelatingPort=_port(pipe_y, "SOURCE", "port_y2"),
        RelatedPort=_port(opening, "SINK", "port_opening"),
    )
    # what is not converted can still be a member of a system: ports, an opening
    # and another system
    f.create_entity(
        "IfcRelAssignsToGroup",
        GlobalId=_guid(),
        RelatedObjects=[*f.by_type("IfcDistributionPort"), opening, hvac],
        RelatingGroup=pwc,
    )
    # what stands between rooms: a door, or a virtual element, which is an open
    # boundary. Only between exactly two rooms does it say what it links.
    rooms = [
        f.create_entity("IfcSpace", GlobalId=_named_guid(f"room_{n}"), Name=f"Room {n}")
        for n in "abcd"
    ]
    outside = f.create_entity("IfcExternalSpatialElement", GlobalId=_named_guid("out"))
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=storey,
        RelatedObjects=[*rooms, outside],
    )
    not_converted = f.create_entity("IfcSpace", GlobalId=_guid())
    same_guid = f.create_entity("IfcSpace", GlobalId=_named_guid("room_d"))
    part = f.create_entity("IfcSpace", GlobalId=_named_guid("room_a_part"))
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=rooms[0],
        RelatedObjects=[part],
    )
    door_2, door_3, door_4, door_5 = (
        f.create_entity("IfcDoor", GlobalId=_named_guid(label), Name=label)
        for label in ("door_2", "door_3", "door_4", "door_5")
    )
    f.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=_guid(),
        RelatingStructure=storey,
        RelatedElements=[door_2, door_3, door_4, door_5],
    )
    loose_door = f.create_entity("IfcDoor", GlobalId=_named_guid("loose_door"))
    virtual = [
        f.create_entity("IfcVirtualElement", GlobalId=_named_guid(f"virtual_{n}"))
        for n in range(7)
    ]
    for element, sides in (
        (virtual[0], rooms[:2]),
        (virtual[1], rooms[:2]),
        (virtual[2], rooms[1:]),
        (virtual[3], rooms[2:3]),
        (virtual[4], [rooms[2], outside]),
        (virtual[5], [rooms[3], same_guid]),
        (virtual[6], [*rooms[2:], not_converted]),
        (door, [*rooms[:2], rooms[1]]),
        (door_2, rooms[:2]),
        (door_3, rooms[1:]),
        (door_4, [rooms[0], part]),
        (door_5, [part, rooms[0], rooms[1]]),
        (loose_door, rooms[2:]),
    ):
        for room in sides:
            f.create_entity(
                "IfcRelSpaceBoundary",
                GlobalId=_guid(),
                RelatingSpace=room,
                RelatedBuildingElement=element,
            )
    return f


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    return _import(_synthetic_file(), str(tmp_path_factory.mktemp("synthetic")))


def _import(ifc_file, out: str):
    job = ImportJob(ifc_file, out, BASE, _NoProgress())
    job._convert_and_emit()  # no geometry in the synthetic file — skip the pre-pass
    job.builder.build()

    con = duckdb.connect()
    g = f"read_parquet('{out}/{BASE}"

    def k_of(label: str) -> int:
        return con.execute(
            f"SELECT object_index FROM {g}.eav.objects.parquet') "
            "WHERE application_id = ?",
            [GUIDS[label]],
        ).fetchone()[0]

    rels = set(
        con.execute(
            f"SELECT rel, src, dst FROM {g}.envelope.relations.parquet')"
        ).fetchall()
    )
    return con, g, k_of, rels


def test_containers_keep_raw_ifc_class_subtypes(bundle):
    con, g, _, _ = bundle
    containers = {
        name: (subtype, def_ref)
        for name, subtype, def_ref in con.execute(
            f"SELECT name, subtype, def_ref FROM {g}.envelope.nodes.parquet') "
            f"WHERE kind = {int(NodeKind.CONTAINER)}"
        ).fetchall()
    }
    assert containers["Project"][0] == "IfcProject"
    assert containers["Site"][0] == "IfcSite"
    assert containers["L1"][0] == "IfcBuildingStorey"
    assert containers["Room"][0] == "IfcSpace"
    # parent chain: Site's parent is the Project container
    project_k = con.execute(
        f"SELECT id FROM {g}.envelope.nodes.parquet') WHERE name = 'Project'"
    ).fetchone()[0]
    assert containers["Site"][1] == project_k


def test_scene_tree_and_level(bundle):
    con, g, k_of, rels = bundle
    wall = k_of("wall")
    in_collection = [r for r in rels if r[0] == int(Rel.IN_COLLECTION) and r[1] == wall]
    assert len(in_collection) == 1  # double-reachable wall converted exactly once

    level = con.execute(
        f"SELECT id, elevation FROM {g}.envelope.nodes.parquet') "
        f"WHERE kind = {int(NodeKind.LEVEL)}"
    ).fetchall()
    assert len(level) == 1 and level[0][1] == 3.0
    assert (int(Rel.ON_LEVEL), wall, level[0][0]) in rels

    # the storey's own object row sits inside its own container, not on a level
    storey = k_of("storey")
    assert not any(r[0] == int(Rel.ON_LEVEL) and r[1] == storey for r in rels)


def test_assembly_rails(bundle):
    _, _, k_of, rels = bundle
    assembly, member = k_of("assembly"), k_of("member")
    assert (int(Rel.SUBELEMENT), assembly, member) in rels
    assert (int(Rel.IN_ASSEMBLY), member, assembly) in rels


def test_hosting_and_space_rails(bundle):
    _, _, k_of, rels = bundle
    wall, door, space, chair = k_of("wall"), k_of("door"), k_of("space"), k_of("chair")
    assert (int(Rel.HOSTED_ON), door, wall) in rels
    assert (int(Rel.BOUNDS), wall, space) in rels
    assert (int(Rel.IN_ROOM), chair, space) in rels


def test_group_rail(bundle):
    con, g, k_of, rels = bundle
    group_rows = con.execute(
        f"SELECT id, name FROM {g}.envelope.nodes.parquet') "
        f"WHERE kind = {int(NodeKind.CONTAINER)} AND subtype = 'Group'"
    ).fetchall()
    assert [r[1] for r in group_rows] == ["G1"]
    assert (int(Rel.IN_GROUP), k_of("wall"), group_rows[0][0]) in rels


def test_system_labels_and_membership(bundle):
    con, g, k_of, rels = bundle
    # the exporter's subtype tag is a catalogued CONTAINER vocabulary value
    container_row = next(r for r in NODE_KINDS if r.id == int(NodeKind.CONTAINER))
    assert MEP_SYSTEM_SUBTYPE in (container_row.subtype_values or "").split(",")

    sysrows = con.execute(
        f"SELECT id, name FROM {g}.envelope.nodes.parquet') "
        f"WHERE kind = {int(NodeKind.CONTAINER)} AND subtype = ?",
        [MEP_SYSTEM_SUBTYPE],
    ).fetchall()
    assert {r[1] for r in sysrows} == {"HVAC (AIRCONDITIONING)", "S_PWC"}

    sys_k = {name: k for k, name in sysrows}
    member_edges = {(src, dst) for r, src, dst in rels if r == int(Rel.IN_SYSTEM)}
    # pipe_a is in both systems — one IN_SYSTEM edge per membership
    assert member_edges == {
        (k_of("pipe_a"), sys_k["HVAC (AIRCONDITIONING)"]),
        (k_of("pipe_b"), sys_k["HVAC (AIRCONDITIONING)"]),
        (k_of("pipe_x"), sys_k["S_PWC"]),
        (k_of("pipe_a"), sys_k["S_PWC"]),
        (k_of("pipe_z"), sys_k["HVAC (AIRCONDITIONING)"]),
        (k_of("pipe_z"), sys_k["S_PWC"]),
    }


def test_connections(bundle):
    _, _, k_of, rels = bundle
    a, b = k_of("pipe_a"), k_of("pipe_b")
    x, y = k_of("pipe_x"), k_of("pipe_y")
    assert (int(Rel.CONNECTS_TO), a, b) in rels
    assert (int(Rel.CONNECTS_TO), b, a) not in rels
    assert (int(Rel.CONNECTS_TO), x, y) in rels and (int(Rel.CONNECTS_TO), y, x) in rels


def _connections(bundle):
    con, g, _, _ = bundle
    return sorted(
        con.execute(
            f"SELECT src, dst, ord FROM {g}.envelope.relations.parquet') "
            f"WHERE rel = {int(Rel.CONNECTS_TO)}"
        ).fetchall()
    )


def test_connection_is_scoped_by_the_one_system_it_is_in(bundle):
    con, g, k_of, _ = bundle
    hvac = con.execute(
        f"SELECT id FROM {g}.envelope.nodes.parquet') WHERE name LIKE 'HVAC%'"
    ).fetchone()[0]
    a, b, x, y, z = (k_of(f"pipe_{n}") for n in "abxyz")
    pipes = {a, b, x, y, z}
    assert [c for c in _connections(bundle) if c[0] in pipes] == sorted(
        [(a, b, hvac), (a, z, 0), (x, y, 0), (y, x, 0)]
    )


def test_doors_and_open_boundaries_link_their_two_rooms(bundle):
    con, g, k_of, _ = bundle
    a, b, c, d = (k_of(f"room_{n}") for n in "abcd")
    part = k_of("room_a_part")
    links = [link for link in _connections(bundle) if link[0] in {a, b, c, d, part}]
    # a room and its own part are not two sides
    assert links == sorted(
        [
            (*pair, scope)
            for pair in ((a, b), (b, a))
            for scope in (0, k_of("door"), k_of("door_2"))
        ]
        + [(part, b, k_of("door_5")), (b, part, k_of("door_5"))]
    )
    assert not _application_ids(bundle) & {GUIDS["virtual_0"], GUIDS["loose_door"]}


def _application_ids(bundle) -> set[str]:
    con, g, _, _ = bundle
    rows = con.execute(f"SELECT application_id FROM {g}.eav.objects.parquet')")
    return {row[0] for row in rows.fetchall()}


@pytest.mark.parametrize(
    "label", ["project", "site", "storey", "space", "assembly", "member", "wall"]
)
def test_only_what_has_no_guid_is_left_out(bundle, label, tmp_path, caplog):
    text = _synthetic_file().to_string().replace(f"'{GUIDS[label]}'", "$")
    without = _import(ifcopenshell.file.from_string(text), str(tmp_path))
    assert _application_ids(without) == _application_ids(bundle) - {GUIDS[label]}
    assert "has no GlobalId" in caplog.text


def _hold_each_other(f, *ids: dict):
    a, b = (f.create_entity("IfcElementAssembly", **id) for id in ids)
    for whole, part in ((a, b), (b, a)):
        f.create_entity(
            "IfcRelAggregates",
            GlobalId=_guid(),
            RelatingObject=whole,
            RelatedObjects=[part],
        )
    return a


@pytest.mark.parametrize("in_storey", ["contained", "aggregated"])
def test_cutting_a_loop_loses_nothing_in_the_storey(tmp_path, in_storey):
    f = _synthetic_file()
    outside = f.create_entity("IfcElementAssembly", GlobalId=_guid())
    held = f.create_entity("IfcRelAggregates", GlobalId=_guid(), RelatingObject=outside)
    a = _hold_each_other(
        f, {"GlobalId": _named_guid("whole_a")}, {"GlobalId": _named_guid("whole_b")}
    )
    held.RelatedObjects = [f.by_guid(GUIDS["whole_b"])]
    storey = f.by_type("IfcBuildingStorey")[0]
    if in_storey == "contained":
        f.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=_guid(),
            RelatingStructure=storey,
            RelatedElements=[a],
        )
    else:
        f.create_entity(
            "IfcRelAggregates",
            GlobalId=_guid(),
            RelatingObject=storey,
            RelatedObjects=[a],
        )
    # the relation of the project last, so that file order does not decide
    first = f.by_type("IfcProject")[0].IsDecomposedBy[0]
    f.create_entity("IfcRelAggregates", *first)
    f.remove(first)
    cut_decomposition_loops(f)
    ids = _application_ids(_import(f, str(tmp_path)))
    assert {GUIDS["whole_a"], GUIDS["whole_b"]} <= ids


def _import_geometry_in_a_loop(out: str) -> None:
    path = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
    f = ifcopenshell.open(str(path))
    cube = next(p for p in f.by_type("IfcProduct") if p.Representation)
    whole = _hold_each_other(
        f, {"GlobalId": _named_guid("whole_a")}, {"GlobalId": _named_guid("whole_b")}
    )
    middle, part = (
        f.create_entity(
            "IfcWall",
            GlobalId=_named_guid(label),
            ObjectPlacement=cube.ObjectPlacement,
            Representation=cube.Representation,
        )
        for label in ("loop_middle", "loop_part")
    )
    for parent, child in ((whole, middle), (middle, part)):
        f.create_entity(
            "IfcRelAggregates",
            GlobalId=_guid(),
            RelatingObject=parent,
            RelatedObjects=[child],
        )
    f.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=_guid(),
        RelatingStructure=f.by_type("IfcSpatialStructureElement")[0],
        RelatedElements=[whole, _hold_each_other(f, {}, {})],
    )
    job = ImportJob(f, out, BASE, _NoProgress())
    job.run()
    assert job.geometries_count == job.geometries_used == 3
    for label in ("whole_a", "whole_b", "loop_middle", "loop_part"):
        assert job.builder.try_get_object(GUIDS[label]).properties_written


def test_geometry_in_a_loop_does_not_stop_the_import(tmp_path):
    # in a process of its own: without the fix the geometry iterator never returns
    process = multiprocessing.get_context("spawn").Process(
        target=_import_geometry_in_a_loop, args=(str(tmp_path),), daemon=True
    )
    process.start()
    process.join(30)
    process.kill()
    assert process.exitcode == 0


def test_geometry_without_a_guid_does_not_stop_the_import(tmp_path, monkeypatch):
    # with more than one thread the geometry iterator would wait forever, not raise
    monkeypatch.setattr("multiprocessing.cpu_count", lambda: 1)
    path = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
    f = ifcopenshell.open(str(path))
    cube = next(p for p in f.by_type("IfcProduct") if p.Representation)
    body = cube.Representation.Representations[0]
    line = f.create_entity(
        "IfcPolyline",
        [f.create_entity("IfcCartesianPoint", (x, 0.0, 0.0)) for x in (0.0, 1.0)],
    )
    curves = f.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=body.ContextOfItems,
        RepresentationIdentifier="Axis",
        RepresentationType="GeometricCurveSet",
        Items=[f.create_entity("IfcGeometricCurveSet", [line])],
    )
    for cls, id, representation in (
        ("IfcBuildingElementProxy", {}, body),
        ("IfcBuildingElementProxy", {}, curves),
        ("IfcOpeningElement", {"GlobalId": _guid()}, body),
    ):
        f.create_entity(
            cls,
            **id,
            ObjectPlacement=cube.ObjectPlacement,
            Representation=f.create_entity(
                "IfcProductDefinitionShape", Representations=[representation]
            ),
        )

    job = ImportJob(f, str(tmp_path), BASE, _NoProgress())
    job.run()

    assert (job.geometries_count, job.curve_geometries_count) == (1, 0)
    rows = duckdb.sql(
        f"SELECT application_id FROM '{tmp_path}/{BASE}.eav.objects.parquet'"
    )
    assert (cube.GlobalId,) in rows.fetchall()


def test_every_object_has_data(bundle):
    con, g, _, _ = bundle
    without_class = con.execute(
        f"""
        SELECT o.application_id
        FROM {g}.eav.objects.parquet') o
        WHERE o.object_index NOT IN (
            SELECT e.object_index
            FROM {g}.eav.eav.parquet') e
            JOIN {g}.eav.paths.parquet') p USING (path_index)
            WHERE p.path = 'ifcType'
        )
        """
    ).fetchall()
    assert without_class == []


def test_eav_context_properties(bundle):
    con, g, _, _ = bundle
    rows = con.execute(
        f"""
        SELECT o.application_id, p.path, e.value_string
        FROM {g}.eav.eav.parquet') e
        JOIN {g}.eav.paths.parquet') p USING (path_index)
        JOIN {g}.eav.objects.parquet') o USING (object_index)
        WHERE p.path IN ('properties.Building Storey', 'ifcType',
                         'properties.parentApplicationId')
        """
    ).fetchall()
    by_obj = {}
    for app_id, path, value in rows:
        by_obj.setdefault(app_id, {})[path] = value
    wall = by_obj[GUIDS["wall"]]
    assert wall["ifcType"] == "IfcWall"
    assert wall["properties.Building Storey"] == "L1"
    # the assembly member records its product parent
    member = by_obj[GUIDS["member"]]
    assert member["properties.parentApplicationId"] == GUIDS["assembly"]


def test_default_scene_view(bundle):
    con, g, _, _ = bundle
    sv = con.execute(
        f"SELECT ord, source, ref FROM {g}.envelope.scene_views.parquet') "
        "WHERE is_default ORDER BY view, ord"
    ).fetchall()
    assert sv == [(0, "rel", str(int(Rel.ON_LEVEL))), (1, "eav", "ifcType")]


def test_baseline_model_placement_rows(bundle):
    con, g, _, _ = bundle
    rows = dict(
        con.execute(
            f"SELECT path, coalesce(value_string, CAST(value_boolean AS VARCHAR)) "
            f"FROM {g}.eav.model.parquet')"
        ).fetchall()
    )
    assert rows["modelPlacement.default"] == "internalOrigin"
    assert rows["modelPlacement.units"] == "m"
    assert rows["modelPlacement.appliedToGeometry"] == "false"
    assert "modelPlacement.options.internalOrigin.transform" in rows
    # no georeferencing in the synthetic file → no CRS/anchor rows
    assert not any(p.startswith(("crs.", "geolocation.")) for p in rows)
