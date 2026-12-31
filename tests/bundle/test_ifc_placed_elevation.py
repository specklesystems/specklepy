"""The height of each storey in the stored geometry, beside its elevation, which IFC
measures from the building (ENG-12650)."""

from __future__ import annotations

from pathlib import Path

import duckdb
import numpy as np
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")  # requires the [speckleifc] extra
api = pytest.importorskip("ifcopenshell.api")

from speckleifc.importer import ImportJob  # noqa: E402
from tests.bundle.time_limit import time_limit  # noqa: E402

BASE = "levels"


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _file(site: float = 0.0, unit: dict | None = None):
    f = api.run("project.create_file", version="IFC4")
    project = api.run("root.create_entity", f, ifc_class="IfcProject", name="P")
    length = api.run("unit.add_si_unit", f, unit_type="LENGTHUNIT", **(unit or {}))
    api.run("unit.assign_unit", f, units=[length])
    model = api.run("context.add_context", f, context_type="Model")
    api.run(
        "context.add_context",
        f,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=model,
    )
    _add(f, "IfcSite", "Site", project, site)
    return f


def _add(f, ifc_class: str, name: str, whole, height: float):
    """Placed ``height`` metres above the origin of the file."""
    part = api.run("root.create_entity", f, ifc_class=ifc_class, name=name)
    api.run("aggregate.assign_object", f, products=[part], relating_object=whole)
    _place(f, part, height)
    return part


def _place(f, product, height: float) -> None:
    matrix = np.eye(4)
    matrix[2, 3] = height
    api.run(
        "geometry.edit_object_placement",
        f,
        product=product,
        matrix=matrix,
        is_si=True,
    )


def _add_building(f, height: float, elevation: float, storey_height: float = 3.0):
    """With one storey, and a slab with its base on the floor of that storey."""
    building = _add(f, "IfcBuilding", "House", f.by_type("IfcSite")[0], height)
    storey = _add(f, "IfcBuildingStorey", "Level 1", building, height + storey_height)
    storey.Elevation = elevation
    slab = api.run("root.create_entity", f, ifc_class="IfcSlab", name="Slab")
    api.run("spatial.assign_container", f, products=[slab], relating_structure=storey)
    _place(f, slab, height + storey_height)
    body = next(
        c
        for c in f.by_type("IfcGeometricRepresentationSubContext")
        if c.ContextIdentifier == "Body"
    )
    shape = api.run("geometry.add_slab_representation", f, context=body, depth=0.2)
    api.run("geometry.assign_representation", f, product=slab, representation=shape)
    return storey


def _import(f, out: Path) -> tuple[list[tuple], list[float]]:
    """(elevation, placed elevation, its unit) of each level, and the heights at which
    the slabs are stored."""
    with time_limit(20):
        ImportJob(f, str(out), BASE, _NoProgress()).run()
    nodes = f"read_parquet('{out}/{BASE}.envelope.nodes.parquet')"
    levels = duckdb.sql(
        f"SELECT n.elevation, m.value_double, m.unit FROM {nodes} n "
        f"LEFT JOIN read_parquet('{out}/{BASE}.eav.model.parquet') m "
        f"ON m.path = 'ifc.level.' || n.id || '.placedElevation' "
        f"WHERE n.kind = 5 ORDER BY n.elevation, m.value_double"
    ).fetchall()
    slabs = duckdb.sql(
        f"SELECT transform FROM {nodes} WHERE transform IS NOT NULL"
    ).fetchall()
    return levels, sorted(float(transform.split(",")[11]) for (transform,) in slabs)


def test_a_building_at_the_origin_says_that_its_heights_agree(tmp_path):
    f = _file()
    _add_building(f, height=0.0, elevation=3.0)
    assert _import(f, tmp_path) == ([(3.0, 3.0, "m")], [3.0])


def test_a_raised_building_and_site_raise_the_level_with_its_slab(tmp_path):
    f = _file(site=50.0)
    _add_building(f, height=150.0, elevation=3.0)
    assert _import(f, tmp_path) == ([(3.0, 153.0, "m")], [153.0])


def test_equal_storeys_of_two_buildings_each_have_their_own_height(tmp_path):
    f = _file()
    _add_building(f, height=10.0, elevation=3.0)
    _add_building(f, height=30.0, elevation=3.0)
    assert _import(f, tmp_path) == (
        [(3.0, 13.0, "m"), (3.0, 33.0, "m")],
        [13.0, 33.0],
    )


def test_the_height_is_in_metres_where_the_elevation_is_in_the_file_unit(tmp_path):
    f = _file(unit={"prefix": "MILLI"})
    _add_building(f, height=100.0, elevation=3000.0)
    levels, slabs = _import(f, tmp_path)
    assert levels == [(3000.0, pytest.approx(103.0), "m")]
    assert slabs == [pytest.approx(103.0)]


def test_a_coordinate_system_of_the_file_moves_neither_level_nor_slab(tmp_path):
    f = _file()
    _add_building(f, height=100.0, elevation=3.0)
    context = f.by_type("IfcGeometricRepresentationContext", include_subtypes=False)[0]
    context.WorldCoordinateSystem = f.create_entity(
        "IfcAxis2Placement3D",
        Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 7.0)),
    )
    assert _import(f, tmp_path) == ([(3.0, 103.0, "m")], [103.0])


def test_a_storey_without_a_placement_has_no_height(tmp_path, caplog):
    f = _file()
    storey = _add_building(f, height=100.0, elevation=3.0)
    f.by_type("IfcSlab")[0].ObjectPlacement.PlacementRelTo = None
    storey.ObjectPlacement = None
    levels, _ = _import(f, tmp_path)
    assert levels == [(3.0, None, None)]
    assert f"IfcBuildingStorey #{storey.id()} has no placement" in caplog.text


def test_a_storey_placed_by_a_loop_has_no_height(tmp_path, caplog):
    f = _file()
    storey = _add_building(f, height=100.0, elevation=3.0)
    f.by_type("IfcSlab")[0].ObjectPlacement.PlacementRelTo = None
    building = f.by_type("IfcBuilding")[0]
    building.ObjectPlacement.PlacementRelTo = storey.ObjectPlacement
    levels, _ = _import(f, tmp_path)
    assert levels == [(3.0, None, None)]
    assert f"placement of IfcBuildingStorey #{storey.id()}" in caplog.text


def _add_storeys(f, *storeys: tuple[float | None, float]):
    """A building at the origin, with an (elevation, placed height) for each storey."""
    building = _add(f, "IfcBuilding", "House", f.by_type("IfcSite")[0], 0.0)
    for elevation, height in storeys:
        storey = _add(f, "IfcBuildingStorey", "Level", building, height)
        storey.Elevation = elevation
    return building


def test_storeys_left_at_one_height_have_none_but_other_buildings_do(tmp_path, caplog):
    f = _file()
    left = _add_storeys(f, (0.0, 0.0), (0.2, 0.0), (0.4, 0.0))
    _add_building(f, height=10.0, elevation=3.0)
    levels, _ = _import(f, tmp_path)
    assert levels == [
        (0.0, None, None),
        (0.2, None, None),
        (0.4, None, None),
        (3.0, 13.0, "m"),
    ]
    assert f"The 3 storeys of #{left.id()} are all placed at one height" in caplog.text


@pytest.mark.parametrize(
    "storeys",
    [
        pytest.param([(0.0, 0.0), (0.0, 0.0)], id="the same storey twice"),
        pytest.param([(3.0, 3.0), (3.0000001, 3.0)], id="the noise of floats"),
        pytest.param([(0.0, 0.0), (0.0, 0.0), (3.0, 3.0)], id="wings at one level"),
        pytest.param([(0.0, 0.0), (1.5, 1.5)], id="split levels"),
        pytest.param([(3.0, 3.0), (None, 3.0)], id="no elevation to differ from"),
    ],
)
def test_storeys_that_share_a_height_and_an_elevation_have_theirs(tmp_path, storeys):
    f = _file()
    _add_storeys(f, *storeys)
    _add_building(f, height=10.0, elevation=3.0)
    levels, _ = _import(f, tmp_path)
    heights = sorted(placed for _, placed, _ in levels)
    assert heights == sorted([*(height for _, height in storeys), 13.0])


def test_an_elevation_written_as_text_is_read_as_its_number(tmp_path):
    f = _file()
    _add_building(f, height=10.0, elevation=2.75)
    f = ifcopenshell.file.from_string(f.to_string().replace("2.75", "'2.75'"))
    assert f.by_type("IfcBuildingStorey")[0].Elevation == "2.75"
    assert _import(f, tmp_path) == ([(2.75, 13.0, "m")], [13.0])


def test_a_storey_that_is_a_part_of_what_it_contains_does_not_hang(tmp_path):
    f = _file()
    storey = _add_building(f, height=10.0, elevation=3.0)
    building = f.by_type("IfcBuilding")[0]
    assembly = _add(f, "IfcElementAssembly", "Loop", building, 10.0)
    f.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements += (assembly,)
    storey.Decomposes[0].RelatedObjects = [assembly]
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=ifcopenshell.guid.new(),
        RelatingObject=assembly,
        RelatedObjects=[storey],
    )
    assert _import(f, tmp_path) == ([(3.0, 13.0, "m")], [13.0])


def test_storeys_that_their_building_contains_are_compared_within_it(tmp_path):
    f = _file()
    _add_storeys(f, (0.0, 0.0), (6.0, 0.0))
    _add_building(f, height=10.0, elevation=3.0)
    for building in f.by_type("IfcBuilding"):
        aggregation = building.IsDecomposedBy[0]
        f.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=ifcopenshell.guid.new(),
            RelatingStructure=building,
            RelatedElements=aggregation.RelatedObjects,
        )
        f.remove(aggregation)
    levels, _ = _import(f, tmp_path)
    assert levels == [(0.0, None, None), (3.0, 13.0, "m"), (6.0, None, None)]


@pytest.mark.parametrize("has_id", [True, False])
def test_storeys_beside_an_inner_building_are_not_compared_with_its(tmp_path, has_id):
    f = _file()
    inner = _add_building(f, height=10.0, elevation=3.0).Decomposes[0].RelatingObject
    outer = _add_storeys(f, (0.0, 0.0), (6.0, 0.0))
    inner.Decomposes[0].RelatedObjects = [outer]
    aggregation = outer.IsDecomposedBy[0]
    aggregation.RelatedObjects = [inner, *aggregation.RelatedObjects]
    if not has_id:
        text = f.to_string().replace(f"'{inner.GlobalId}'", "$")
        f = ifcopenshell.file.from_string(text)
    levels, _ = _import(f, tmp_path)
    assert levels == [(0.0, None, None), (3.0, 13.0, "m"), (6.0, None, None)]


@pytest.mark.parametrize(
    ("building", "storey", "elevation", "placed"),
    [
        pytest.param(0.0, 0.0, 3.0, None, id="left at its building"),
        pytest.param(100.0, 100.0, 3.0, None, id="left at its raised building"),
        pytest.param(100.0, 100.0, -3.0, None, id="a basement left at its building"),
        pytest.param(100.0, 0.0, 3.0, None, id="left at the origin"),
        pytest.param(0.0, -1.0, 3.0, None, id="left at a site below its building"),
        pytest.param(100.0, 100.0, 0.0, 100.0, id="the ground floor"),
        pytest.param(-3.0, 0.0, 3.0, 0.0, id="above its building, at the origin"),
        pytest.param(3.0, 0.0, -3.0, 0.0, id="below its building, at the origin"),
        pytest.param(100.0, 103.0, 3.0, 103.0, id="above its building"),
    ],
)
def test_a_single_storey_has_its_height_unless_it_was_never_placed(
    tmp_path, building, storey, elevation, placed
):
    f = _file()
    _add_building(f, building, elevation, storey_height=storey - building)
    unit = None if placed is None else "m"
    assert _import(f, tmp_path) == ([(elevation, placed, unit)], [storey])


@pytest.mark.parametrize(("elevation", "placed"), [(0.0, 50.0), (3.0, None)])
def test_a_single_storey_under_no_building_has_its_height_at_elevation_zero(
    tmp_path, elevation, placed
):
    f = _file(site=50.0)
    storey = _add_building(f, 50.0, elevation, storey_height=0.0)
    site = f.by_type("IfcSite")[0]
    api.run("aggregate.assign_object", f, products=[storey], relating_object=site)
    unit = None if placed is None else "m"
    assert _import(f, tmp_path) == ([(elevation, placed, unit)], [50.0])


def test_a_single_storey_of_a_building_of_unknown_height_has_no_height(tmp_path):
    f = _file()
    _add_building(f, height=0.0, elevation=3.0)
    f.by_type("IfcBuilding")[0].ObjectPlacement = None
    levels, _ = _import(f, tmp_path)
    assert levels == [(3.0, None, None)]


def test_storeys_at_one_height_above_their_building_are_not_placed_either(tmp_path):
    f = _file()
    _add_building(f, height=10.0, elevation=3.0)
    _add_storeys(f, (2.0, 5.0), (6.0, 5.0))
    levels, _ = _import(f, tmp_path)
    assert levels == [(2.0, None, None), (3.0, 13.0, "m"), (6.0, None, None)]
