"""IFC curve and point import: ENG-12411, 12412, 12441, 12367, 12372, 12368."""

from __future__ import annotations

import re
from pathlib import Path

import duckdb
import numpy as np
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")
api = pytest.importorskip("ifcopenshell.api")

from speckleifc.converter.geometry import (  # noqa: E402
    CurveDrawing,
    drawing_reach,
    keeps_every_line,
)
from speckleifc.converter.items import ItemReader  # noqa: E402
from speckleifc.ifc_geometry_processing import (  # noqa: E402
    create_curve_item_shape,
    open_ifc,
)
from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle.sgeo import decode  # noqa: E402
from specklepy.bundle.spec import NodeKind, Rel  # noqa: E402
from specklepy.logging.exceptions import SpeckleException  # noqa: E402
from specklepy.objects.geometry import Point, PointCloud, Polyline  # noqa: E402
from tests.bundle.time_limit import time_limit  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _run_import(ifc_file, out: Path, base: str) -> ImportJob:
    job = ImportJob(ifc_file, str(out), base, _NoProgress())
    with time_limit():
        job.run()
    return job


class _Model:
    def __init__(self, out: Path, fixture: bool = True) -> None:
        self.out = out
        self.base = "lines"
        if fixture:
            self.f = open_ifc(str(FIXTURE))
            self.container = (
                self.f.by_guid(CUBE_GUID).ContainedInStructure[0].RelatingStructure
            )
        else:
            self.f, self.container = _lines_only_project()
        self.context = next(
            c
            for c in self.f.by_type("IfcGeometricRepresentationContext")
            if c.ContextType == "Model"
        )

    def point(self, *coords: float):
        values = tuple(float(c) for c in coords)
        if len(values) == 2:
            values = (*values, 0.0)
        return self.f.create_entity("IfcCartesianPoint", Coordinates=values)

    def polyline(self, *points: tuple[float, ...]):
        return self.f.create_entity(
            "IfcPolyline", Points=[self.point(*p) for p in points]
        )

    def circle(self, radius: float = 1000.0):
        origin = self.f.create_entity(
            "IfcAxis2Placement3D", Location=self.point(0.0, 0.0, 0.0)
        )
        return self.f.create_entity("IfcCircle", Position=origin, Radius=float(radius))

    def untrimmed_line(self):
        direction = self.f.create_entity(
            "IfcVector",
            Orientation=self.f.create_entity(
                "IfcDirection", DirectionRatios=(1.0, 0.0, 0.0)
            ),
            Magnitude=1.0,
        )
        return self.f.create_entity(
            "IfcLine", Pnt=self.point(0.0, 0.0, 0.0), Dir=direction
        )

    def representation(self, identifier: str, rtype: str, items: list):
        return self.f.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=self.context,
            RepresentationIdentifier=identifier,
            RepresentationType=rtype,
            Items=items,
        )

    def product(self, ifc_class: str, representations: list, container=True):
        product = api.run("root.create_entity", self.f, ifc_class=ifc_class)
        api.run("geometry.edit_object_placement", self.f, product=product, matrix=None)
        product.Representation = self.f.create_entity(
            "IfcProductDefinitionShape", Representations=representations
        )
        if container:
            api.run(
                "spatial.assign_container",
                self.f,
                products=[product],
                relating_structure=self.container,
            )
        return product

    def run(self) -> ImportJob:
        return _run_import(self.f, self.out, self.base)

    def _table(self, name: str) -> str:
        return f"read_parquet('{self.out}/{self.base}.{name}.parquet')"

    def displayed(self, guid: str) -> list[tuple[str, bytes, str]]:
        rows = duckdb.sql(
            f"""
            SELECT geo.type, geo.content, d.name
            FROM {self._table("eav.objects")} o
            JOIN {self._table("envelope.relations")} i
              ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {self._table("envelope.nodes")} n ON n.id = i.dst
            JOIN {self._table("envelope.relations")} drel
              ON drel.src = n.def_ref AND drel.rel = {int(Rel.DEFINES)}
            JOIN {self._table("geometries")} geo ON geo.geometryIndex = drel.dst
            JOIN {self._table("envelope.nodes")} d ON d.id = n.def_ref
            WHERE o.application_id = '{guid}'
            ORDER BY i.ord
            """
        ).fetchall()
        return [(kind, bytes(content), name) for kind, content, name in rows]

    def instance_transform(self, guid: str) -> list[float]:
        row = duckdb.sql(
            f"""
            SELECT n.transform
            FROM {self._table("eav.objects")} o
            JOIN {self._table("envelope.relations")} i
              ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {self._table("envelope.nodes")} n ON n.id = i.dst
            WHERE o.application_id = '{guid}'
            """
        ).fetchall()
        assert row and row[0][0]
        return [float(v) for v in str(row[0][0]).split(",")]

    def colours(self, guid: str) -> list[int]:
        rows = duckdb.sql(
            f"""
            SELECT mat.argb
            FROM {self._table("eav.objects")} o
            JOIN {self._table("envelope.relations")} i
              ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {self._table("envelope.nodes")} n ON n.id = i.dst
            JOIN {self._table("envelope.relations")} drel
              ON drel.src = n.def_ref AND drel.rel = {int(Rel.DEFINES)}
            JOIN {self._table("envelope.relations")} hm
              ON hm.src = drel.dst AND hm.rel = {int(Rel.HAS_MATERIAL)}
            JOIN {self._table("envelope.nodes")} mat ON mat.id = hm.dst
            WHERE o.application_id = '{guid}' AND mat.kind = {int(NodeKind.MATERIAL)}
            ORDER BY i.ord
            """
        ).fetchall()
        return [int(argb) for (argb,) in rows]


def _lines_only_project():
    import ifcopenshell

    f = ifcopenshell.file(schema="IFC4")
    project = f.create_entity(
        "IfcProject", GlobalId=ifcopenshell.guid.new(), Name="Lines"
    )
    project.UnitsInContext = f.create_entity(
        "IfcUnitAssignment",
        Units=[f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")],
    )
    origin = f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0))
    axis = f.create_entity("IfcAxis2Placement3D", Location=origin)
    context = f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Model",
        CoordinateSpaceDimension=3,
        Precision=1e-5,
        WorldCoordinateSystem=axis,
    )
    project.RepresentationContexts = [context]
    site = f.create_entity("IfcSite", GlobalId=ifcopenshell.guid.new(), Name="Site")
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=ifcopenshell.guid.new(),
        RelatingObject=project,
        RelatedObjects=[site],
    )
    return f, site


@pytest.fixture
def model(tmp_path) -> _Model:
    return _Model(tmp_path)


def _polylines(model: _Model, guid: str) -> list[Polyline]:
    found = []
    for kind, content, _name in model.displayed(guid):
        if kind == "polyline":
            found.append(decode(content))
    return found


def _points(model: _Model, guid: str) -> list[tuple[float, float, float]]:
    found: list[tuple[float, float, float]] = []
    for kind, content, _name in model.displayed(guid):
        if kind != "points":
            continue
        geometry = decode(content)
        if isinstance(geometry, Point):
            found.append((geometry.x, geometry.y, geometry.z))
        elif isinstance(geometry, PointCloud):
            found.extend((p.x, p.y, p.z) for p in geometry.points)
    return found


def test_each_curve_representation_of_a_product_is_shown(model):
    reps = [
        model.representation(
            "Body", "Curve3D", [model.polyline((0, y, 0), (1000, y, 0))]
        )
        for y in (0.0, 1000.0, 2000.0)
    ]
    product = model.product("IfcBuildingElementProxy", reps)
    job = model.run()

    assert job.curve_geometries_count == 3
    assert len(_polylines(model, product.GlobalId)) == 3


def test_circles_in_representations_of_their_own_are_shown_beside_lines(model):
    # The curve iterator yields the line and refuses each circle without a word.
    line = model.representation(
        "Body", "Curve3D", [model.polyline((0, 0, 0), (1000, 0, 0))]
    )
    circles = [
        model.representation("Body", "Curve3D", [model.circle(radius)])
        for radius in (1000.0, 500.0)
    ]
    product = model.product("IfcBuildingElementProxy", [line, *circles])
    model.run()

    curves = _polylines(model, product.GlobalId)
    assert sorted(round(max(map(abs, c.value)), 6) for c in curves) == [0.5, 1.0, 1.0]
    assert sorted(len(c.value) // 3 > 2 for c in curves) == [False, True, True]


def _plan_context(model: _Model):
    return model.f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Plan",
        CoordinateSpaceDimension=2,
        Precision=1e-5,
        WorldCoordinateSystem=model.f.create_entity(
            "IfcAxis2Placement2D",
            Location=model.f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
        ),
    )


def _in_plan(model: _Model, plan, item):
    drawing = model.representation("FootPrint", "Curve3D", [item])
    drawing.ContextOfItems = plan
    return drawing


def _in_model(model: _Model, item):
    return model.representation("Body", "Curve3D", [item])


def test_a_plan_drawing_costs_no_other_product_its_model_lines(model):
    # IfcOpenShell reads only the Plan contexts for curves once one holds a drawing.
    plan = _plan_context(model)
    short = model.polyline((0, 0, 0), (1000, 0, 0))
    tall = model.polyline((0, 0, 0), (0, 3000, 0))
    in_model = model.product("IfcBuildingElementProxy", [_in_model(model, short)])
    in_plan = model.product("IfcBuildingElementProxy", [_in_plan(model, plan, tall)])
    circle = model.product(
        "IfcBuildingElementProxy", [_in_plan(model, plan, model.circle())]
    )
    model.run()

    assert [c.value[3] for c in _polylines(model, in_model.GlobalId)] == [1.0]
    assert [c.value[4] for c in _polylines(model, in_plan.GlobalId)] == [3.0]
    assert len(_polylines(model, circle.GlobalId)) == 1


@pytest.mark.parametrize("model_item", ["line", "circle"])
@pytest.mark.parametrize("plan_item", ["line", "circle"])
def test_a_product_with_a_model_and_a_plan_drawing_shows_the_model_one(
    model, model_item, plan_item
):
    def item(kind: str, size: float):
        if kind == "circle":
            return model.circle(size)
        return model.polyline((0, 0, 0), (size, 0, 0))

    product = model.product(
        "IfcBuildingElementProxy",
        [
            _in_plan(model, _plan_context(model), item(plan_item, 3000.0)),
            _in_model(model, item(model_item, 1000.0)),
        ],
    )
    model.run()

    curves = _polylines(model, product.GlobalId)
    assert [round(max(map(abs, c.value)), 6) for c in curves] == [1.0]


def _box(model: _Model):
    corner = model.point(0, 0, 0)
    box = model.f.create_entity(
        "IfcBoundingBox", Corner=corner, XDim=1000.0, YDim=1000.0, ZDim=1000.0
    )
    return model.representation("Box", "BoundingBox", [box])


def test_a_box_beside_a_drawing_adds_no_lines(model):
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    with_model_line = model.product(
        "IfcBuildingElementProxy", [_in_model(model, line), _box(model)]
    )
    with_plan_line = model.product(
        "IfcBuildingElementProxy",
        [_in_plan(model, _plan_context(model), line), _box(model)],
    )
    model.run()

    assert len(_polylines(model, with_model_line.GlobalId)) == 1
    assert len(_polylines(model, with_plan_line.GlobalId)) == 1


def test_a_drawing_without_a_context_does_not_stop_the_import(model):
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    stray = model.f.create_entity(
        "IfcShapeRepresentation",
        RepresentationIdentifier="Body",
        RepresentationType="Curve3D",
        Items=[model.circle()],
    )
    product = model.product("IfcBuildingElementProxy", [_in_model(model, line), stray])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_line_in_a_context_of_another_name_arrives_beside_a_plan_drawing(model):
    other = _plan_context(model)
    other.ContextType = "Sketch"
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    in_other = model.product("IfcBuildingElementProxy", [_in_plan(model, other, line)])
    model.product(
        "IfcBuildingElementProxy", [_in_plan(model, _plan_context(model), line)]
    )
    model.run()

    assert len(_polylines(model, in_other.GlobalId)) == 1


def _curve_set(model: _Model, items: list):
    return model.representation(
        "FootPrint",
        "GeometricCurveSet",
        [model.f.create_entity("IfcGeometricCurveSet", Elements=items)],
    )


def test_ordinary_lines_arrive_beside_a_full_circle(model):
    drawing = _curve_set(
        model,
        [
            model.polyline((0, 0, 0), (2000, 0, 0)),
            model.polyline((0, 1000, 0), (2000, 1000, 0)),
            model.circle(),
        ],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 3
    lengths = sorted(
        max(line.value[0::3])
        - min(line.value[0::3])
        + max(line.value[1::3])
        - min(line.value[1::3])
        for line in lines
    )
    assert lengths[0] == pytest.approx(2.0)
    assert lengths[1] == pytest.approx(2.0)


def test_ordinary_lines_arrive_beside_an_untrimmed_line(model):
    drawing = _curve_set(
        model,
        [
            model.polyline((0, 0, 0), (2000, 0, 0)),
            model.polyline((0, 1000, 0), (2000, 1000, 0)),
            model.untrimmed_line(),
        ],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 2
    for line in lines:
        assert max(abs(v) for v in line.value) < 10


def test_a_full_circle_alone_is_shown(model):
    product = model.product(
        "IfcBuildingElementProxy", [_curve_set(model, [model.circle()])]
    )
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_lone_untrimmed_line_is_left_out(model):
    product = model.product(
        "IfcBuildingElementProxy", [_curve_set(model, [model.untrimmed_line()])]
    )
    model.run()

    assert _polylines(model, product.GlobalId) == []


def test_a_grid_keeps_axis_names_when_one_axis_is_a_circle(model):
    one = model.polyline((0, 0, 0), (0, 9000, 0))
    two = model.polyline((3000, 0, 0), (3000, 9000, 0))
    circle = model.circle(2000)
    drawing = _curve_set(model, [one, two, circle])
    grid = api.run("root.create_entity", model.f, ifc_class="IfcGrid")
    api.run("geometry.edit_object_placement", model.f, product=grid, matrix=None)
    grid.UAxes = [
        model.f.create_entity(
            "IfcGridAxis", AxisTag="1.1", AxisCurve=one, SameSense=True
        ),
        model.f.create_entity(
            "IfcGridAxis", AxisTag="2", AxisCurve=two, SameSense=True
        ),
    ]
    grid.VAxes = [
        model.f.create_entity(
            "IfcGridAxis", AxisTag="C", AxisCurve=circle, SameSense=True
        )
    ]
    grid.Representation = model.f.create_entity(
        "IfcProductDefinitionShape", Representations=[drawing]
    )
    api.run(
        "spatial.assign_container",
        model.f,
        products=[grid],
        relating_structure=model.container,
    )
    model.run()

    labels = [name for _kind, _content, name in model.displayed(grid.GlobalId)]
    assert labels == [
        "Grid axis 1 of U (" + labels[0].split("(")[1],
        "Grid axis 2 of U (" + labels[1].split("(")[1],
        "Grid axis 1 of V (" + labels[2].split("(")[1],
    ]
    assert labels[0].endswith(" - 1.1")
    assert labels[1].endswith(" - 2")
    assert labels[2].endswith(" - C")


def test_a_meshed_wall_still_hides_axis_and_footprint(model):
    cube = model.f.by_guid(CUBE_GUID)
    body = cube.Representation.Representations[0]
    axis = model.representation(
        "Axis", "Curve2D", [model.polyline((0, 0, 0), (0, 0, 3000))]
    )
    foot = model.representation(
        "FootPrint", "Curve2D", [model.polyline((0, 0, 0), (1000, 0, 0))]
    )
    wall = model.product("IfcWall", [body, axis, foot])
    model.run()

    kinds = [kind for kind, _content, _name in model.displayed(wall.GlobalId)]
    assert kinds == ["mesh"]


def test_a_wall_whose_body_fails_shows_its_axis_and_footprint(model):
    empty_body = model.representation("Body", "SweptSolid", [])
    axis = model.representation(
        "Axis", "Curve2D", [model.polyline((0, 0, 0), (0, 0, 3000))]
    )
    foot = model.representation(
        "FootPrint", "Curve2D", [model.polyline((0, 0, 0), (1000, 0, 0))]
    )
    wall = model.product("IfcWall", [empty_body, axis, foot])
    model.run()

    assert len(_polylines(model, wall.GlobalId)) == 2


def test_a_trimmed_line_still_arrives(model):
    direction = model.f.create_entity(
        "IfcVector",
        Orientation=model.f.create_entity(
            "IfcDirection", DirectionRatios=(1.0, 0.0, 0.0)
        ),
        Magnitude=1.0,
    )
    basis = model.f.create_entity(
        "IfcLine", Pnt=model.point(0.0, 0.0, 0.0), Dir=direction
    )
    trimmed = model.f.create_entity(
        "IfcTrimmedCurve",
        BasisCurve=basis,
        Trim1=[model.point(0.0, 0.0, 0.0)],
        Trim2=[model.point(2000.0, 0.0, 0.0)],
        SenseAgreement=True,
        MasterRepresentation="CARTESIAN",
    )
    product = model.product("IfcBuildingElementProxy", [_curve_set(model, [trimmed])])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 1
    assert max(abs(v) for v in lines[0].value) < 10


def test_a_line_at_six_million_metres_is_kept(model):
    drawing = _curve_set(
        model,
        [model.polyline((6_000_000_000, 0, 0), (6_000_002_000, 0, 0))],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 1
    assert max(lines[0].value[0::3]) == pytest.approx(6_000_002.0)


def test_a_line_at_sixty_million_metres_is_kept(model):
    drawing = _curve_set(
        model,
        [model.polyline((60_500_000_000, 0, 0), (60_500_002_000, 0, 0))],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 1
    assert max(lines[0].value[0::3]) == pytest.approx(60_500_002.0)


def test_a_line_beyond_a_hundred_thousand_kilometres_is_left_out(model, caplog):
    drawing = _curve_set(
        model,
        [model.polyline((200_000_000_000, 0, 0), (200_000_002_000, 0, 0))],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    with caplog.at_level("WARNING"):
        model.run()

    assert _polylines(model, product.GlobalId) == []
    assert "Left out 1 line" in caplog.text


def test_a_placed_line_beyond_a_hundred_thousand_kilometres_is_left_out(model, caplog):
    drawing = _curve_set(model, [model.polyline((0, 0, 0), (2000, 0, 0))])
    product = model.product("IfcBuildingElementProxy", [drawing])
    matrix = np.eye(4)
    matrix[0, 3] = 200_000_000.0
    api.run(
        "geometry.edit_object_placement",
        model.f,
        product=product,
        matrix=matrix,
    )
    with caplog.at_level("WARNING"):
        model.run()

    assert _polylines(model, product.GlobalId) == []
    assert "Left out 1 line" in caplog.text


def test_a_mapped_untrimmed_line_is_left_out(model):
    line = model.untrimmed_line()
    mapped_rep = model.representation("FootPrint", "Curve2D", [line])
    origin = model.f.create_entity(
        "IfcAxis2Placement3D", Location=model.point(0.0, 0.0, 0.0)
    )
    mapped = model.f.create_entity(
        "IfcMappedItem",
        MappingSource=model.f.create_entity(
            "IfcRepresentationMap",
            MappingOrigin=origin,
            MappedRepresentation=mapped_rep,
        ),
        MappingTarget=model.f.create_entity(
            "IfcCartesianTransformationOperator3D",
            LocalOrigin=model.point(0.0, 0.0, 0.0),
        ),
    )
    product = model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "MappedRepresentation", [mapped])],
    )
    model.run()

    assert _polylines(model, product.GlobalId) == []


def test_a_file_that_holds_only_lines_imports(tmp_path):
    model = _Model(tmp_path, fixture=False)
    drawing = _curve_set(model, [model.polyline((0, 0, 0), (2000, 0, 0))])
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_plan_lines_only_file_imports_when_model_is_empty(tmp_path):
    model = _Model(tmp_path, fixture=False)
    plan_origin = model.f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0))
    plan = model.f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Plan",
        CoordinateSpaceDimension=2,
        Precision=1e-5,
        WorldCoordinateSystem=model.f.create_entity(
            "IfcAxis2Placement2D", Location=plan_origin
        ),
    )
    project = model.f.by_type("IfcProject")[0]
    project.RepresentationContexts = [*project.RepresentationContexts, plan]
    drawing = model.f.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=plan,
        RepresentationIdentifier="FootPrint",
        RepresentationType="Curve2D",
        Items=[
            model.f.create_entity(
                "IfcPolyline",
                Points=[
                    model.f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
                    model.f.create_entity("IfcCartesianPoint", Coordinates=(2.0, 0.0)),
                ],
            )
        ],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_grid_whose_only_axis_is_a_circle_keeps_its_name(model):
    circle = model.circle(2000)
    drawing = _curve_set(model, [circle])
    grid = api.run("root.create_entity", model.f, ifc_class="IfcGrid")
    api.run("geometry.edit_object_placement", model.f, product=grid, matrix=None)
    grid.UAxes = []
    grid.VAxes = [
        model.f.create_entity(
            "IfcGridAxis", AxisTag="C", AxisCurve=circle, SameSense=True
        )
    ]
    grid.WAxes = []
    grid.Representation = model.f.create_entity(
        "IfcProductDefinitionShape", Representations=[drawing]
    )
    api.run(
        "spatial.assign_container",
        model.f,
        products=[grid],
        relating_structure=model.container,
    )
    model.run()

    labels = [name for _kind, _content, name in model.displayed(grid.GlobalId)]
    assert len(labels) == 1
    assert labels[0].startswith("Grid axis 1 of V (")
    assert labels[0].endswith(" - C")


def test_an_annotation_cartesian_point_is_shown(model):
    point = model.point(1000, 2000, 3000)
    annotation = model.product(
        "IfcAnnotation",
        [model.representation("Annotation", "Point", [point])],
    )
    model.run()

    assert _points(model, annotation.GlobalId) == [
        (pytest.approx(1.0), pytest.approx(2.0), pytest.approx(3.0))
    ]


def test_an_annotation_point_list_is_shown(model):
    cloud = model.f.create_entity(
        "IfcCartesianPointList3D",
        CoordList=[(0.0, 0.0, 0.0), (1000.0, 0.0, 0.0), (0.0, 2000.0, 0.0)],
    )
    annotation = model.product(
        "IfcAnnotation",
        [model.representation("Annotation", "PointCloud", [cloud])],
    )
    model.run()

    assert _points(model, annotation.GlobalId) == [
        (pytest.approx(0.0), pytest.approx(0.0), pytest.approx(0.0)),
        (pytest.approx(1.0), pytest.approx(0.0), pytest.approx(0.0)),
        (pytest.approx(0.0), pytest.approx(2.0), pytest.approx(0.0)),
    ]


def test_a_file_that_holds_only_points_imports(tmp_path):
    model = _Model(tmp_path, fixture=False)
    annotation = model.product(
        "IfcAnnotation",
        [model.representation("Annotation", "Point", [model.point(1, 2, 3)])],
    )
    model.run()

    assert _points(model, annotation.GlobalId) == [
        (pytest.approx(1.0), pytest.approx(2.0), pytest.approx(3.0))
    ]


def test_a_beam_centre_of_gravity_point_is_left_out(model):
    cube = model.f.by_guid(CUBE_GUID)
    body = cube.Representation.Representations[0]
    beam = model.product(
        "IfcBeam",
        [body, model.representation("CoG", "Point", [model.point(500, 500, 500)])],
    )
    model.run()

    kinds = [kind for kind, _content, _name in model.displayed(beam.GlobalId)]
    assert "points" not in kinds
    assert "mesh" in kinds


def test_a_beam_with_only_a_centre_of_gravity_point_shows_nothing(model):
    beam = model.product(
        "IfcBeam",
        [model.representation("CoG", "Point", [model.point(500, 500, 500)])],
    )
    model.run()

    assert model.displayed(beam.GlobalId) == []


def test_a_beam_reference_point_is_left_out(model):
    beam = model.product(
        "IfcBeam",
        [model.representation("Reference", "Point", [model.point(100, 0, 0)])],
    )
    model.run()

    assert model.displayed(beam.GlobalId) == []


def test_a_beam_standard_case_reference_point_is_left_out(model):
    beam = model.product(
        "IfcBeamStandardCase",
        [model.representation("Reference", "Point", [model.point(100, 0, 0)])],
    )
    model.run()

    assert model.displayed(beam.GlobalId) == []


def test_an_annotation_reference_point_is_shown(model):
    annotation = model.product(
        "IfcAnnotation",
        [model.representation("Reference", "Point", [model.point(1000, 2000, 3000)])],
    )
    model.run()

    assert _points(model, annotation.GlobalId) == [
        (pytest.approx(1.0), pytest.approx(2.0), pytest.approx(3.0))
    ]


def test_a_proxy_keeps_a_reference_point_beside_its_mesh(model):
    cube = model.f.by_guid(CUBE_GUID)
    body = cube.Representation.Representations[0]
    proxy = model.product(
        "IfcBuildingElementProxy",
        [body, model.representation("Reference", "Point", [model.point(500, 500, 0)])],
    )
    model.run()

    kinds = [kind for kind, _content, _name in model.displayed(proxy.GlobalId)]
    assert "mesh" in kinds
    assert _points(model, proxy.GlobalId) == [
        (pytest.approx(0.5), pytest.approx(0.5), pytest.approx(0.0))
    ]


def test_an_annotation_keeps_its_point_and_leaves_line_and_text_out(model):
    text = model.f.create_entity(
        "IfcTextLiteral",
        Literal="note",
        Placement=model.f.create_entity(
            "IfcAxis2Placement3D", Location=model.point(0.0, 0.0, 0.0)
        ),
        Path="RIGHT",
    )
    annotation = model.product(
        "IfcAnnotation",
        [
            model.representation(
                "Annotation",
                "Annotation2D",
                [
                    model.polyline((0, 0, 0), (1000, 0, 0)),
                    text,
                    model.point(1000, 2000, 3000),
                ],
            )
        ],
    )
    model.run()

    kinds = [kind for kind, _content, _name in model.displayed(annotation.GlobalId)]
    assert kinds == ["points"]
    assert _points(model, annotation.GlobalId) == [
        (pytest.approx(1.0), pytest.approx(2.0), pytest.approx(3.0))
    ]


def test_a_placed_point_keeps_its_placement(model):
    annotation = model.product(
        "IfcAnnotation",
        [model.representation("Annotation", "Point", [model.point(1000, 0, 0)])],
    )
    matrix = np.eye(4)
    matrix[0, 3] = 4.0
    api.run(
        "geometry.edit_object_placement",
        model.f,
        product=annotation,
        matrix=matrix,
    )
    model.run()

    assert _points(model, annotation.GlobalId) == [
        (pytest.approx(1.0), pytest.approx(0.0), pytest.approx(0.0))
    ]
    transform = model.instance_transform(annotation.GlobalId)
    assert transform[3] == pytest.approx(4.0)


def _style_curve(model: _Model, item, rgb: tuple[float, float, float]) -> None:
    colour = model.f.create_entity(
        "IfcColourRgb", Red=rgb[0], Green=rgb[1], Blue=rgb[2]
    )
    style = model.f.create_entity("IfcCurveStyle", CurveColour=colour)
    model.f.create_entity("IfcStyledItem", Item=item, Styles=[style])


def test_a_line_keeps_its_curve_style_colour(model):
    line = model.polyline((0, 0, 0), (2000, 0, 0))
    _style_curve(model, line, (1.0, 0.0, 0.0))
    product = model.product("IfcBuildingElementProxy", [_curve_set(model, [line])])
    model.run()

    colours = model.colours(product.GlobalId)
    assert colours
    assert colours[0] & 0xFFFFFFFF == 0xFFFF0000


def test_a_mapped_line_keeps_the_style_on_the_mapped_item(model):
    line = model.polyline((0, 0, 0), (2000, 0, 0))
    mapped_rep = model.representation("FootPrint", "Curve2D", [line])
    origin = model.f.create_entity(
        "IfcAxis2Placement3D", Location=model.point(0.0, 0.0, 0.0)
    )
    mapped = model.f.create_entity(
        "IfcMappedItem",
        MappingSource=model.f.create_entity(
            "IfcRepresentationMap",
            MappingOrigin=origin,
            MappedRepresentation=mapped_rep,
        ),
        MappingTarget=model.f.create_entity(
            "IfcCartesianTransformationOperator3D",
            LocalOrigin=model.point(0.0, 0.0, 0.0),
        ),
    )
    _style_curve(model, mapped, (0.0, 0.0, 1.0))
    product = model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "MappedRepresentation", [mapped])],
    )
    model.run()

    colours = model.colours(product.GlobalId)
    assert colours
    assert colours[0] & 0xFFFFFFFF == 0xFF0000FF


def _mapped_curve_product(model: _Model, source, rgb: tuple[float, float, float]):
    mapped = model.f.create_entity(
        "IfcMappedItem",
        MappingSource=source,
        MappingTarget=model.f.create_entity(
            "IfcCartesianTransformationOperator3D",
            LocalOrigin=model.point(0.0, 0.0, 0.0),
        ),
    )
    _style_curve(model, mapped, rgb)
    return model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "MappedRepresentation", [mapped])],
    )


@pytest.mark.parametrize("kind", ["line", "circle"])
def test_two_mapped_curves_keep_their_own_colours(model, kind):
    curve = (
        model.circle() if kind == "circle" else model.polyline((0, 0, 0), (2000, 0, 0))
    )
    mapped_rep = model.representation("FootPrint", "Curve2D", [curve])
    origin = model.f.create_entity(
        "IfcAxis2Placement3D", Location=model.point(0.0, 0.0, 0.0)
    )
    source = model.f.create_entity(
        "IfcRepresentationMap",
        MappingOrigin=origin,
        MappedRepresentation=mapped_rep,
    )
    red = _mapped_curve_product(model, source, (1.0, 0.0, 0.0))
    blue = _mapped_curve_product(model, source, (0.0, 0.0, 1.0))
    model.run()

    assert model.colours(red.GlobalId)[0] & 0xFFFFFFFF == 0xFFFF0000
    assert model.colours(blue.GlobalId)[0] & 0xFFFFFFFF == 0xFF0000FF


def test_an_annotation_line_is_still_left_out(model):
    annotation = model.product(
        "IfcAnnotation",
        [
            model.representation(
                "Annotation",
                "Curve3D",
                [model.polyline((0, 0, 0), (1000, 0, 0))],
            )
        ],
    )
    model.run()

    assert model.displayed(annotation.GlobalId) == []


def _map_of(model: _Model, items: list):
    return model.f.create_entity(
        "IfcRepresentationMap",
        MappingOrigin=model.f.create_entity(
            "IfcAxis2Placement3D", Location=model.point(0, 0, 0)
        ),
        MappedRepresentation=model.representation("Body", "Curve3D", items),
    )


def _product_of_map(model: _Model, source):
    mapped = model.f.create_entity(
        "IfcMappedItem",
        MappingSource=source,
        MappingTarget=model.f.create_entity(
            "IfcCartesianTransformationOperator3D", LocalOrigin=model.point(0, 0, 0)
        ),
    )
    return model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "MappedRepresentation", [mapped])],
    )


def test_products_that_share_a_drawing_share_its_line(model):
    source = _map_of(model, [model.polyline((0, 0, 0), (1000, 0, 0))])
    products = [_product_of_map(model, source) for _ in range(3)]
    model.run()

    assert [len(_polylines(model, p.GlobalId)) for p in products] == [1, 1, 1]
    guids = ", ".join(f"'{p.GlobalId}'" for p in products)
    definitions = duckdb.sql(
        f"""
        SELECT count(DISTINCT n.def_ref)
        FROM {model._table("eav.objects")} o
        JOIN {model._table("envelope.relations")} i
          ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
        JOIN {model._table("envelope.nodes")} n ON n.id = i.dst
        WHERE o.application_id IN ({guids})
        """
    )
    assert definitions.fetchall() == [(1,)]


def _place_at(model: _Model, product, x: float) -> None:
    product.ObjectPlacement = model.f.create_entity(
        "IfcLocalPlacement",
        RelativePlacement=model.f.create_entity(
            "IfcAxis2Placement3D", Location=model.point(x, 0, 0)
        ),
    )


def _record_lines(monkeypatch) -> list[Polyline]:
    built = []

    def make(**kwargs):
        built.append(Polyline(**kwargs))
        return built[-1]

    monkeypatch.setattr("speckleifc.converter.geometry.Polyline", make)
    return built


@pytest.mark.parametrize("easting", [0.0, 6.05e10])
@pytest.mark.parametrize("beside", ["nothing", "circle"])
def test_products_that_share_a_drawing_build_its_lines_once(
    model, beside, easting, monkeypatch
):
    built = _record_lines(monkeypatch)
    shaped = []

    def shape(item):
        shaped.append(item.id())
        return create_curve_item_shape(item)

    monkeypatch.setattr("speckleifc.importer.create_curve_item_shape", shape)
    items = [model.polyline((0, i, 0), (1000, i, 0)) for i in range(3)]
    if beside == "circle":
        items.append(model.circle())
    source = _map_of(model, items)
    products = [_product_of_map(model, source) for _ in range(5)]
    for product in products:
        _place_at(model, product, easting)
    model.run()

    assert len(built) == len(items)
    assert len(shaped) == len(set(shaped)) == (beside == "circle")
    assert [len(_polylines(model, p.GlobalId)) for p in products] == [len(items)] * 5


def test_products_that_colour_a_shared_drawing_build_each_colour_once(
    model, monkeypatch
):
    built = _record_lines(monkeypatch)
    source = _map_of(model, [model.polyline((0, 0, 0), (1000, 0, 0))])
    red, blue = (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)
    products = [
        _mapped_curve_product(model, source, rgb) for rgb in (red, blue, red, blue)
    ]
    model.run()

    assert len(built) == 2
    colours = [model.colours(p.GlobalId)[0] & 0xFFFFFFFF for p in products]
    assert colours == [0xFFFF0000, 0xFF0000FF] * 2


def _cloud(model: _Model, *points: tuple[float, float, float]):
    return model.f.create_entity("IfcCartesianPointList3D", CoordList=points)


def test_products_that_share_points_store_them_once(model):
    source = _map_of(model, [_cloud(model, (1000.0, 0.0, 0.0), (2000.0, 0.0, 0.0))])
    products = [_product_of_map(model, source) for _ in range(4)]
    products[1].Representation.Representations[0].Items[
        0
    ].MappingTarget.LocalOrigin = model.point(5000, 0, 0)
    model.run()

    names = [model.displayed(p.GlobalId)[0][2] for p in products]
    assert names[0] == names[2] == names[3] != names[1]
    first, moved = (
        [(1.0, 0.0, 0.0), (2.0, 0.0, 0.0)],
        [(6.0, 0.0, 0.0), (7.0, 0.0, 0.0)],
    )
    shown = [_points(model, p.GlobalId) for p in products]
    assert shown == [first, moved, first, first]


def test_shared_points_are_left_out_only_where_they_are_too_far(model):
    source = _map_of(model, [_cloud(model, (0.0, 0.0, 0.0), (6e10, 0.0, 0.0))])
    near, far, again = (_product_of_map(model, source) for _ in range(3))
    _place_at(model, far, 5e10)
    model.run()

    shown = [len(_points(model, p.GlobalId)) for p in (near, far, again)]
    assert shown == [2, 1, 2]


def test_a_map_that_cannot_be_read_costs_its_users_no_other_curve(model, caplog):
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    broken = _map_of(model, [model.f.create_entity("IfcGeometricSet", Elements=[line])])
    products = [_product_of_map(model, broken) for _ in range(2)]
    mapped_ids = []
    for product in products:
        shape = product.Representation.Representations[0]
        mapped_ids.append(shape.Items[0].id())
        shape.Items = [model.circle(), *shape.Items]
    rows, count = re.subn(
        rf"IFCGEOMETRICSET\(\(#{line.id()}\)\)",
        "IFCGEOMETRICSET((5))",
        model.f.to_string(),
    )
    assert count == 1
    model.f = ifcopenshell.file.from_string(rows)
    with caplog.at_level("WARNING"):
        model.run()

    assert [len(_polylines(model, p.GlobalId)) for p in products] == [1, 1]
    for mapped_id in mapped_ids:
        assert f"Left out mapped item #{mapped_id}" in caplog.text


def test_a_product_with_an_unreadable_point_stores_none_of_them(model):
    good, bad = model.point(1000, 0, 0), model.point(2000, 0, 0)
    product = model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "Curve3D", [good, bad])],
    )
    rows, count = re.subn(
        rf"#{bad.id()}=IFCCARTESIANPOINT\(.*\);",
        f"#{bad.id()}=IFCCARTESIANPOINT((1.,2.,3.,4.,5.));",
        model.f.to_string(),
    )
    assert count == 1
    model.f = ifcopenshell.file.from_string(rows)
    model.run()

    assert model.displayed(product.GlobalId) == []
    stored = duckdb.sql(f"SELECT type FROM {model._table('geometries')}").fetchall()
    assert ("points",) not in stored


def test_an_unreadable_map_is_not_walked_by_each_way_to_it(model, caplog):
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    items = [model.f.create_entity("IfcGeometricSet", Elements=[line])]
    for _ in range(6):
        target = _operator(model, 3, (0, 0, 0))
        source = _map_of(model, items)
        items = [
            model.f.create_entity(
                "IfcMappedItem", MappingSource=source, MappingTarget=target
            )
            for _ in range(2)
        ]
    rows = model.f.to_string().replace(
        f"IFCGEOMETRICSET((#{line.id()}))", "IFCGEOMETRICSET((5))"
    )
    broken = ifcopenshell.file.from_string(rows)
    reader = ItemReader(broken, "IfcCurve")
    with caplog.at_level("WARNING"):
        assert reader.read([broken.by_id(item.id()) for item in items]) == []

    assert len(caplog.records) == 2


def test_maps_around_a_map_keep_no_copy_of_its_ids(model):
    inner = _mapped(
        model,
        [model.polyline((0, 0, 0), (1000, 0, 0)) for _ in range(3)],
        _operator(model, 3, (0, 0, 0)),
    )
    outer = _mapped(model, [inner], _operator(model, 3, (0, 0, 0)))
    reader = ItemReader(model.f, "IfcCurve")

    assert len(reader.ids_in([inner])) == 3
    assert reader.ids_in([outer]) is reader.ids_in([inner])


def test_a_shared_drawing_loses_a_line_only_where_it_is_too_far(model):
    source = _map_of(
        model,
        [
            model.polyline((0, 0, 0), (1000, 0, 0)),
            model.polyline((6e10, 0, 0), (6e10, 1000, 0)),
        ],
    )
    near, far, again = (_product_of_map(model, source) for _ in range(3))
    _place_at(model, far, 5e10)
    model.run()

    shown = [len(_polylines(model, p.GlobalId)) for p in (near, far, again)]
    assert shown == [2, 1, 2]


def test_a_shared_circle_stands_where_each_product_draws_it(model):
    source = _map_of(model, [model.circle()])
    products = [_product_of_map(model, source) for _ in range(2)]
    target = products[1].Representation.Representations[0].Items[0].MappingTarget
    target.LocalOrigin = model.point(5000, 0, 0)
    model.run()

    middles = []
    for product in products:
        [circle] = _polylines(model, product.GlobalId)
        xs = circle.value[::3]
        middles.append((min(xs) + max(xs)) / 2)
    assert middles[1] - middles[0] == pytest.approx(5.0, abs=0.01)


@pytest.mark.parametrize("broken", [float("nan"), float("inf")])
def test_a_drawing_that_is_not_finite_has_each_line_looked_at(broken):
    placement = np.eye(4).reshape(-1).tolist()
    drawing = CurveDrawing("d", [0.0, broken, 0.0], [], [], [], [])

    assert keeps_every_line(1.0, placement)
    assert not keeps_every_line(drawing_reach(drawing), placement)
    assert not keeps_every_line(1.0, [*placement[:12], broken, *placement[13:]])


def test_a_line_left_out_for_one_product_moves_no_line_of_another(model):
    source = _map_of(
        model,
        [
            model.polyline((9.9e10, 0, 0), (9.9e10, 1000, 0)),
            model.polyline((0, 0, 0), (2000, 0, 0)),
        ],
    )
    far = _product_of_map(model, source)
    far.ObjectPlacement = model.f.create_entity(
        "IfcLocalPlacement",
        RelativePlacement=model.f.create_entity(
            "IfcAxis2Placement3D", Location=model.point(5e9, 0, 0)
        ),
    )
    near = _product_of_map(model, source)
    model.run()

    assert len(_polylines(model, far.GlobalId)) == 1
    lengths = sorted(
        round(max(abs(c.value[3] - c.value[0]), abs(c.value[4] - c.value[1])), 3)
        for c in _polylines(model, near.GlobalId)
    )
    assert lengths == [1.0, 2.0]


def _arc(model: _Model):
    return model.f.create_entity(
        "IfcTrimmedCurve",
        BasisCurve=model.circle(),
        Trim1=[model.f.create_entity("IfcParameterValue", 0.0)],
        Trim2=[model.f.create_entity("IfcParameterValue", 1.5)],
        SenseAgreement=True,
        MasterRepresentation="PARAMETER",
    )


def _indexed(model: _Model):
    points = model.f.create_entity(
        "IfcCartesianPointList3D",
        CoordList=((0.0, 0.0, 0.0), (1000.0, 0.0, 0.0), (1000.0, 1000.0, 0.0)),
    )
    return model.f.create_entity("IfcIndexedPolyCurve", Points=points)


def _composite(model: _Model):
    segment = model.f.create_entity(
        "IfcCompositeCurveSegment",
        Transition="CONTINUOUS",
        SameSense=True,
        ParentCurve=model.polyline((0, 0, 0), (0, 1000, 0)),
    )
    return model.f.create_entity(
        "IfcCompositeCurve", Segments=[segment], SelfIntersect=False
    )


@pytest.mark.parametrize("circle_first", [True, False])
def test_a_circle_arrives_beside_curves_of_the_same_representation(model, circle_first):
    curves = [
        model.polyline((0, 0, 0), (2000, 0, 0)),
        _arc(model),
        _indexed(model),
        _composite(model),
    ]
    curves.insert(0 if circle_first else len(curves), model.circle())
    product = model.product(
        "IfcBuildingElementProxy", [model.representation("Body", "Curve3D", curves)]
    )
    model.run()

    assert len(_polylines(model, product.GlobalId)) == len(curves)


@pytest.mark.parametrize("as_set", [True, False])
def test_a_line_arrives_beside_a_point_of_the_same_drawing(model, as_set):
    items = [model.polyline((0, 0, 0), (2000, 0, 0)), model.point(500, 0, 0)]
    drawing = (
        _curve_set(model, items)
        if as_set
        else model.representation("Body", "Curve3D", items)
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1
    assert _points(model, product.GlobalId) == [(0.5, 0.0, 0.0)]


@pytest.mark.parametrize("beside_a_line", [True, False])
def test_a_circle_is_round(model, beside_a_line):
    circle = model.circle(1000.0)
    drawing = (
        _curve_set(model, [circle, model.polyline((0, 0, 0), (0, 0, 1000))])
        if beside_a_line
        else _in_model(model, circle)
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    corners = max(
        (np.array(c.value).reshape(-1, 3) for c in _polylines(model, product.GlobalId)),
        key=len,
    )
    assert len(corners) >= 20
    assert np.linalg.norm(corners, axis=1) == pytest.approx(1.0)


def _mapped(model: _Model, items: list, target, origin=None):
    source = _map_of(model, items)
    if origin is not None:
        source.MappingOrigin = origin
    return model.f.create_entity(
        "IfcMappedItem", MappingSource=source, MappingTarget=target
    )


def _operator(model: _Model, dimension: int, offset: tuple, axis1=None, scale=None):
    location = model.f.create_entity(
        "IfcCartesianPoint", Coordinates=tuple(float(v) for v in offset[:dimension])
    )
    return model.f.create_entity(
        f"IfcCartesianTransformationOperator{dimension}D",
        LocalOrigin=location,
        Axis1=axis1
        and model.f.create_entity(
            "IfcDirection", DirectionRatios=tuple(float(v) for v in axis1[:dimension])
        ),
        Scale=scale,
    )


@pytest.mark.parametrize("dimension", [2, 3])
def test_a_circle_and_a_point_of_a_map_land_where_its_line_does(model, dimension):
    # IfcOpenShell places the line; the circle and the point are placed here.
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    target = _operator(model, dimension, (5000, 2000, 0), (0, 1, 0), 2.0)
    turned = model.f.create_entity(
        "IfcAxis2Placement3D",
        Location=model.point(300, 0, 0),
        RefDirection=model.f.create_entity(
            "IfcDirection", DirectionRatios=(0.0, 1.0, 0.0)
        ),
    )

    def show(items: list):
        mapped = _mapped(model, items, target, turned)
        return model.product(
            "IfcBuildingElementProxy",
            [model.representation("Body", "MappedRepresentation", [mapped])],
        )

    lined = show([line])
    circled = show([model.circle(1000.0)])
    pointed = show([model.point(1000, 0, 0)])
    model.run()

    (drawn,) = _polylines(model, lined.GlobalId)
    (circle,) = _polylines(model, circled.GlobalId)
    end = drawn.value[3:6]
    assert circle.value[:3] == pytest.approx(end, abs=1e-6)
    assert _points(model, pointed.GlobalId)[0] == pytest.approx(end, abs=1e-6)


def test_a_2d_map_inside_a_3d_map_imports(model):
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    inner = _mapped(model, [line, model.point(0, 0, 0)], _operator(model, 2, (100, 0)))
    outer = _mapped(model, [inner], _operator(model, 3, (5000, 0, 0)))
    product = model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "MappedRepresentation", [outer])],
    )
    model.run()

    (drawn,) = _polylines(model, product.GlobalId)
    assert drawn.value[:3] == pytest.approx([5.1, 0.0, 0.0])
    assert _points(model, product.GlobalId)[0] == pytest.approx((5.1, 0.0, 0.0))


def test_a_point_that_has_no_readable_place_does_not_stop_the_import(model, caplog):
    line = model.product(
        "IfcBuildingElementProxy",
        [_in_model(model, model.polyline((0, 0, 0), (1000, 0, 0)))],
    )
    pointed = model.product(
        "IfcBuildingElementProxy", [_in_model(model, model.point(0, 0, 0))]
    )
    pointed.ObjectPlacement = model.f.create_entity("IfcGridPlacement")
    with caplog.at_level("WARNING"):
        model.run()

    assert len(_polylines(model, line.GlobalId)) == 1
    assert _points(model, pointed.GlobalId) == []
    assert f"Left out the points of product #{pointed.id()}" in caplog.text


def test_a_broken_map_without_points_does_not_stop_the_import(model):
    broken = model.f.create_entity(
        "IfcMappedItem",
        MappingSource=_map_of(model, [model.polyline((0, 0, 0), (1000, 0, 0))]),
    )
    model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "MappedRepresentation", [broken])],
    )
    line = model.product(
        "IfcBuildingElementProxy",
        [_in_model(model, model.polyline((0, 0, 0), (1000, 0, 0)))],
    )
    model.run()

    assert len(_polylines(model, line.GlobalId)) == 1


def test_a_curve_style_with_an_empty_colour_channel_keeps_its_line(model):
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    _style_curve(model, line, (1.0, 0.0, 0.0))
    colour = model.f.create_entity("IfcColourRgb", Green=0.0, Blue=0.0)
    model.f.by_type("IfcCurveStyle")[-1].CurveColour = colour
    product = model.product("IfcBuildingElementProxy", [_in_model(model, line)])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


@pytest.mark.parametrize(
    "axes",
    [
        {"Axis": (0.0, 0.0, 1.0), "RefDirection": (1.0, 0.0, 1.0)},
        {"Axis": (1.0, 0.0, 0.0)},
    ],
)
def test_a_circle_and_a_point_stand_where_a_line_of_the_same_placement_does(
    model, axes
):
    placement = model.f.create_entity(
        "IfcAxis2Placement3D",
        Location=model.point(5000, 0, 0),
        **{
            name: model.f.create_entity("IfcDirection", DirectionRatios=ratios)
            for name, ratios in axes.items()
        },
    )
    products = []
    for item in (
        model.polyline((0, 0, 0), (1000, 0, 0)),
        model.circle(),
        model.point(0, 0, 0),
    ):
        product = model.product("IfcBuildingElementProxy", [_in_model(model, item)])
        product.ObjectPlacement = model.f.create_entity(
            "IfcLocalPlacement", RelativePlacement=placement
        )
        products.append(product)
    model.run()

    line, circle, point = (model.instance_transform(p.GlobalId) for p in products)
    assert circle == pytest.approx(line)
    assert point == pytest.approx(line)


def test_a_map_used_again_beside_a_point_shows_its_line_twice(model):
    source = _map_of(model, [model.polyline((0, 0, 0), (1000, 0, 0))])
    first, second = (
        model.f.create_entity(
            "IfcMappedItem",
            MappingSource=source,
            MappingTarget=_operator(model, 3, (x, 0, 0)),
        )
        for x in (0, 5000)
    )
    product = model.product(
        "IfcBuildingElementProxy",
        [
            model.representation("Body", "MappedRepresentation", [first]),
            model.representation("Body", "Curve3D", [second, model.point(0, 0, 0)]),
        ],
    )
    model.run()

    starts = sorted(round(c.value[0], 6) for c in _polylines(model, product.GlobalId))
    assert starts == [0.0, 5.0]


def test_a_broken_map_costs_its_product_no_other_curve(model):
    broken = model.f.create_entity(
        "IfcMappedItem", MappingSource=_map_of(model, [model.circle()])
    )
    product = model.product(
        "IfcBuildingElementProxy", [_in_model(model, broken), _circle_in_model(model)]
    )
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def _circle_in_model(model: _Model):
    return _in_model(model, model.circle())


def test_a_surface_curve_is_drawn_once(model):
    surface = model.f.create_entity(
        "IfcPlane",
        Position=model.f.create_entity(
            "IfcAxis2Placement3D", Location=model.point(0, 0, 0)
        ),
    )
    flat = model.f.create_entity(
        "IfcPolyline",
        Points=[
            model.f.create_entity("IfcCartesianPoint", Coordinates=c)
            for c in ((0.0, 0.0), (1000.0, 0.0))
        ],
    )
    curve = model.f.create_entity(
        "IfcSurfaceCurve",
        Curve3D=model.polyline((0, 0, 0), (1000, 0, 0)),
        AssociatedGeometry=[
            model.f.create_entity(
                "IfcPcurve", BasisSurface=surface, ReferenceCurve=flat
            )
        ],
        MasterRepresentation="CURVE3D",
    )
    product = model.product("IfcBuildingElementProxy", [_in_model(model, curve)])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_curve_without_a_shape_is_counted(model, caplog):
    offset = model.f.create_entity(
        "IfcOffsetCurve3D",
        BasisCurve=model.polyline((0, 0, 0), (1000, 0, 0)),
        Distance=100.0,
        SelfIntersect=False,
        RefDirection=model.f.create_entity(
            "IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)
        ),
    )
    model.product("IfcBuildingElementProxy", [_in_model(model, offset)])
    with caplog.at_level("WARNING"):
        model.run()

    assert "Left out 1 curves that have no shape" in caplog.text


def test_a_point_placed_relative_to_itself_does_not_crash_the_import(model, caplog):
    product = model.product(
        "IfcBuildingElementProxy", [_in_model(model, model.point(0, 0, 0))]
    )
    product.ObjectPlacement.PlacementRelTo = product.ObjectPlacement
    with caplog.at_level("WARNING"):
        model.run()

    assert f"Left out the points of product #{product.id()}" in caplog.text


@pytest.mark.parametrize("drawing", ["line", "circle", "solid"])
def test_a_shape_placed_relative_to_itself_does_not_crash_the_import(model, drawing):
    cube = model.f.by_guid(CUBE_GUID).Representation.Representations[0]
    shape = {
        "line": _in_model(
            model,
            model.f.create_entity(
                "IfcPolyline", Points=[model.point(0, 0, 0), model.point(1000, 0, 0)]
            ),
        ),
        "circle": _circle_in_model(model),
        "solid": cube,
    }[drawing]
    product = model.product("IfcBuildingElementProxy", [shape])
    product.ObjectPlacement.PlacementRelTo = product.ObjectPlacement
    model.run()

    assert model.displayed(CUBE_GUID)
    assert not model.displayed(product.GlobalId)


@pytest.mark.parametrize("holder", ["representation", "bare", "set"])
def test_a_map_target_that_leads_back_to_it_does_not_crash_the_import(model, holder):
    item = _mapped(model, [model.circle()], _operator(model, 3, (0, 0, 0)))
    shown = model.representation("Body", "MappedRepresentation", [item])
    model.product("IfcBuildingElementProxy", [shown])
    looped = {
        "representation": lambda: shown,
        "bare": lambda: model.f.create_entity("IfcShapeRepresentation", Items=[item]),
        "set": lambda: model.f.create_entity("IfcGeometricSet", Elements=[item]),
    }[holder]()
    target = item.MappingTarget
    text = model.f.to_string()
    old = f",#{target.id()});"
    row = next(r for r in text.splitlines() if r.startswith(f"#{item.id()}="))
    assert row.endswith(old)
    broken = row.removesuffix(old) + f",#{looped.id()});"
    model.f = ifcopenshell.file.from_string(text.replace(row, broken))
    model.run()

    assert model.displayed(CUBE_GUID)


@pytest.mark.parametrize(
    ("dimension", "axes"),
    [
        (3, {"Axis1": (-1.0, 0.0, 0.0)}),
        (3, {"Axis1": (0.6, 0.8, 0.0), "Axis3": (0.0, 0.0, -1.0)}),
        (3, {"Axis2": (0.0, -1.0, 0.0), "Axis3": (0.0, 0.6, 0.8)}),
        (2, {"Axis1": (2.0, 0.0), "Axis2": (0.0, 2.0)}),
        (2, {"Axis1": (0.6, 0.8), "Axis2": (0.0, 1.0)}),
    ],
)
def test_a_point_of_a_map_stands_on_its_line_whatever_axes_are_given(
    model, dimension, axes
):
    target = _operator(model, dimension, (5000, 2000, 0))
    for name, ratios in axes.items():
        direction = model.f.create_entity("IfcDirection", DirectionRatios=ratios)
        setattr(target, name, direction)
    far_end = (3000, 4000, 1000)
    line, point = (
        model.product(
            "IfcBuildingElementProxy",
            [_in_model(model, _mapped(model, [item], target))],
        )
        for item in (model.polyline((0, 0, 0), far_end), model.point(*far_end))
    )
    model.run()

    [drawn] = _polylines(model, line.GlobalId)
    [placed] = _points(model, point.GlobalId)
    assert placed == pytest.approx(drawn.value[-3:])


def test_points_out_of_reach_are_left_out_with_one_warning(model, caplog):
    near = model.point(1000, 0, 0)
    clouds = [
        model.f.create_entity("IfcCartesianPointList3D", CoordList=rows)
        for rows in (
            [(0.0, 0.0, 0.0), (2e14, 0.0, 0.0), (2000.0, 0.0, 0.0)],
            [(2e14, 0.0, 0.0)],
        )
    ]
    product = model.product(
        "IfcBuildingElementProxy",
        [
            _in_model(model, item)
            for item in (near, model.point(2e14, 0, 0), model.point(12345.5, 0, 0))
        ]
        + [_in_model(model, cloud) for cloud in clouds],
    )
    moved_away = model.product("IfcBuildingElementProxy", [_in_model(model, near)])
    moved_away.ObjectPlacement.RelativePlacement = model.f.create_entity(
        "IfcAxis2Placement3D", Location=model.point(2e14, 0, 0)
    )
    # A file can hold a number that is read as infinite; the API refuses to make one.
    text = model.f.to_string()
    assert text.count("12345.5") == 1
    model.f = ifcopenshell.file.from_string(text.replace("12345.5", "1.E+400"))
    with caplog.at_level("WARNING"):
        model.run()

    xs = sorted(x for x, _y, _z in _points(model, product.GlobalId))
    assert xs == pytest.approx([0.0, 1.0, 2.0])
    assert _points(model, moved_away.GlobalId) == []
    assert "Left out 5 points beyond 100000 km" in caplog.text


@pytest.mark.parametrize("has_mesh", [True, False])
def test_footprint_and_axis_points_show_only_without_a_mesh(model, has_mesh):
    drawings = [
        model.representation(name, "Curve2D", [model.point(x, 0, 0)])
        for name, x in (("Axis", 1000), ("FootPrint", 2000))
    ]
    body = model.f.by_guid(CUBE_GUID).Representation.Representations[0]
    wall = model.product("IfcWall", [body, *drawings] if has_mesh else drawings)
    model.run()

    kinds = [kind for kind, _content, _name in model.displayed(wall.GlobalId)]
    assert kinds == (["mesh"] if has_mesh else ["points", "points"])


def test_a_file_without_any_shape_is_refused(tmp_path):
    empty = _Model(tmp_path, fixture=False)
    with pytest.raises(SpeckleException, match="Failed to find any geometry"):
        empty.run()


@pytest.mark.parametrize(
    ("sound", "broken"),
    [
        (r"IFCCOLOURRGB\(\$,0.25", "IFCCOLOURRGB($,1.E400"),
        (r"IFCCOLOURRGB\(\$,0.25", "IFCCOLOURRGB($,'x'"),
        (r"IFCCOLOURRGB\(\$,0.25", "IFCCOLOURRGB($,IFCREAL(0.25)"),
        (r"IFCCURVESTYLE\(\$,\$,\$,#\d+", "IFCCURVESTYLE($,$,$,5"),
        (r"'Drawn','Curve3D'", "'Drawn',5"),
        (r"'Drawn','Curve3D',\(#\d+\)", "'Drawn','Curve3D',('x')"),
        (r"'Stray','Sketch'", "'Stray',5"),
    ],
)
def test_a_malformed_value_beside_a_line_does_not_fail_the_import(model, sound, broken):
    line = model.polyline((0, 0, 0), (1000, 0, 0))
    _style_curve(model, line, (0.25, 0.5, 0.75))
    model.product(
        "IfcBuildingElementProxy",
        [
            model.representation("Drawn", "Curve3D", [line]),
            _in_model(model, model.polyline((0, 0, 0), (0, 1000, 0))),
            _circle_in_model(model),
        ],
    )
    model.f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextIdentifier="Stray",
        ContextType="Sketch",
        CoordinateSpaceDimension=3,
        WorldCoordinateSystem=model.f.create_entity(
            "IfcAxis2Placement3D", Location=model.point(0, 0, 0)
        ),
    )
    text, count = re.subn(sound, lambda _: broken, model.f.to_string())
    assert count == 1
    model.f = ifcopenshell.file.from_string(text)
    model.run()

    assert model.displayed(CUBE_GUID)


@pytest.mark.parametrize("fault", ["maps itself", "holds no entity"])
def test_a_malformed_map_beside_a_circle_does_not_fail_the_import(model, fault):
    mapped_representation = model.representation("Odd", "MappedRepresentation", [])
    item = model.f.create_entity(
        "IfcMappedItem",
        MappingSource=model.f.create_entity(
            "IfcRepresentationMap",
            MappingOrigin=model.f.create_entity(
                "IfcAxis2Placement3D", Location=model.point(0, 0, 0)
            ),
            MappedRepresentation=mapped_representation,
        ),
        MappingTarget=_operator(model, 3, (0, 0, 0)),
    )
    mapped_representation.Items = [item]
    product = model.product("IfcBuildingElementProxy", [_circle_in_model(model)])
    odd = model.representation("Other", "MappedRepresentation", [item])
    product.Representation.Representations = [
        *product.Representation.Representations,
        odd,
    ]
    if fault == "holds no entity":
        rows, count = re.subn(
            r"('Other','MappedRepresentation',)\(#\d+\)",
            r"\1('x')",
            model.f.to_string(),
        )
        assert count == 1
        model.f = ifcopenshell.file.from_string(rows)
    model.run()

    assert model.displayed(CUBE_GUID)
    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_product_that_shares_its_global_id_shows_its_own_point(model):
    # the points are read in file order, and the element in the tree is kept
    outside, inside = (
        model.product(
            "IfcBuildingElementProxy",
            [_in_model(model, model.point(x, 0, 0))],
            container=in_tree,
        )
        for x, in_tree in ((1000, False), (2000, True))
    )
    inside.GlobalId = outside.GlobalId
    model.run()

    assert _points(model, inside.GlobalId) == [pytest.approx((2, 0, 0))]


def test_a_global_id_that_is_a_number_ends_with_an_error_and_not_a_hang(model):
    cube = f"'{CUBE_GUID}'"
    text = model.f.to_string()
    assert text.count(cube) == 1
    model.f = ifcopenshell.file.from_string(text.replace(cube, "5"))

    with pytest.raises(Exception, match="Failed to find any geometry"):
        model.run()


def test_a_map_target_that_nests_others_does_not_hold_up_the_import(model):
    target = _operator(model, 3, (1000, 0, 0))
    for _ in range(40):
        below, target = target, _operator(model, 3, (1000, 0, 0))
        target.Axis1 = target.Axis2 = below
    item = _mapped(model, [model.point(0, 0, 0)], target)
    model.product("IfcBuildingElementProxy", [_in_model(model, item)])
    model.run()

    assert model.displayed(CUBE_GUID)


def test_a_set_of_sets_is_left_out(model):
    nested = model.f.create_entity(
        "IfcGeometricSet", Elements=[model.point(1000, 0, 0)]
    )
    for _ in range(40):
        nested = model.f.create_entity("IfcGeometricSet", Elements=[nested, nested])
    outer = model.f.create_entity(
        "IfcGeometricSet", Elements=[model.point(2000, 0, 0), nested]
    )
    product = model.product("IfcBuildingElementProxy", [_in_model(model, outer)])
    model.run()

    assert _points(model, product.GlobalId) == [pytest.approx((2, 0, 0))]
