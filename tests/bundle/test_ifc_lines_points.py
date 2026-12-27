"""IFC curve and point import: ENG-12411, 12412, 12441, 12367, 12372, 12368."""

from __future__ import annotations

import signal
from pathlib import Path

import duckdb
import numpy as np
import pytest

api = pytest.importorskip("ifcopenshell.api")

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle.sgeo import decode  # noqa: E402
from specklepy.bundle.spec import NodeKind, Rel  # noqa: E402
from specklepy.objects.geometry import Point, PointCloud, Polyline  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"
IMPORT_TIMEOUT_S = 30


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


class _Timeout(Exception):
    pass


def _run_import(ifc_file, out: Path, base: str) -> ImportJob:
    def _alarm(_signum, _frame):
        raise _Timeout(f"IFC import exceeded {IMPORT_TIMEOUT_S}s")

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(IMPORT_TIMEOUT_S)
    try:
        job = ImportJob(ifc_file, str(out), base, _NoProgress())
        job.run()
        return job
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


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


def test_a_wall_whose_body_fails_still_hides_axis_and_footprint(model):
    empty_body = model.representation("Body", "SweptSolid", [])
    axis = model.representation(
        "Axis", "Curve2D", [model.polyline((0, 0, 0), (0, 0, 3000))]
    )
    foot = model.representation(
        "FootPrint", "Curve2D", [model.polyline((0, 0, 0), (1000, 0, 0))]
    )
    wall = model.product("IfcWall", [empty_body, axis, foot])
    model.run()

    assert model.displayed(wall.GlobalId) == []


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


def test_two_mapped_lines_keep_their_own_colours(model):
    line = model.polyline((0, 0, 0), (2000, 0, 0))
    mapped_rep = model.representation("FootPrint", "Curve2D", [line])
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
