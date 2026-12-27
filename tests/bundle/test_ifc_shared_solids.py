"""ENG-12421: products that share one solid keep one shape definition."""

from __future__ import annotations

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle import sgeo  # noqa: E402
from specklepy.bundle.model import parse_transform  # noqa: E402
from specklepy.bundle.spec import NodeKind, Rel  # noqa: E402
from tests.bundle.time_limit import time_limit  # noqa: E402

BASE = "shared"
GREY_ARGB = -1644826
CUBE_FACES = 12


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _guid() -> str:
    return ifcopenshell.guid.new()


def _axis(f, origin=(0.0, 0.0, 0.0)):
    origin = tuple(float(c) for c in origin)
    return f.create_entity(
        "IfcAxis2Placement3D",
        Location=f.create_entity("IfcCartesianPoint", Coordinates=origin),
    )


def _cube_brep(f, size=1.0):
    pts = [
        (0.0, 0.0, 0.0),
        (size, 0.0, 0.0),
        (size, size, 0.0),
        (0.0, size, 0.0),
        (0.0, 0.0, size),
        (size, 0.0, size),
        (size, size, size),
        (0.0, size, size),
    ]
    verts = [f.create_entity("IfcCartesianPoint", Coordinates=p) for p in pts]
    faces = []
    for idx in (
        (0, 1, 2, 3),
        (4, 7, 6, 5),
        (0, 4, 5, 1),
        (1, 5, 6, 2),
        (2, 6, 7, 3),
        (3, 7, 4, 0),
    ):
        loop = f.create_entity("IfcPolyLoop", Polygon=[verts[i] for i in idx])
        bound = f.create_entity("IfcFaceOuterBound", Bound=loop, Orientation=True)
        faces.append(f.create_entity("IfcFace", Bounds=[bound]))
    shell = f.create_entity("IfcClosedShell", CfsFaces=faces)
    return f.create_entity("IfcFacetedBrep", Outer=shell)


def _style(f, name: str, rgb: tuple[float, float, float]):
    colour = f.create_entity("IfcColourRgb", Red=rgb[0], Green=rgb[1], Blue=rgb[2])
    rendering = f.create_entity(
        "IfcSurfaceStyleRendering",
        SurfaceColour=colour,
        Transparency=0.0,
        ReflectanceMethod="NOTDEFINED",
    )
    surface = f.create_entity(
        "IfcSurfaceStyle", Name=name, Side="BOTH", Styles=[rendering]
    )
    return f.create_entity("IfcPresentationStyleAssignment", Styles=[surface])


def _project(schema: str = "IFC2X3"):
    f = ifcopenshell.file(schema=schema)
    project = f.create_entity("IfcProject", GlobalId=_guid(), Name="P")
    project.UnitsInContext = f.create_entity(
        "IfcUnitAssignment",
        Units=[f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")],
    )
    model = f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Model",
        CoordinateSpaceDimension=3,
        Precision=1e-6,
        WorldCoordinateSystem=_axis(f),
    )
    body = f.create_entity(
        "IfcGeometricRepresentationSubContext",
        ContextIdentifier="Body",
        ContextType="Model",
        ParentContext=model,
        TargetView="MODEL_VIEW",
    )
    project.RepresentationContexts = [model]
    storey = f.create_entity("IfcBuildingStorey", GlobalId=_guid(), Name="L1")
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=_guid(),
        RelatingObject=project,
        RelatedObjects=[storey],
    )
    return f, body, storey


def _wall(f, body, name: str, item, rtype: str, x: float):
    rep = f.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=body,
        RepresentationIdentifier="Body",
        RepresentationType=rtype,
        Items=[item],
    )
    return f.create_entity(
        "IfcWall",
        GlobalId=_guid(),
        Name=name,
        ObjectPlacement=f.create_entity(
            "IfcLocalPlacement", RelativePlacement=_axis(f, (x, 0.0, 0.0))
        ),
        Representation=f.create_entity(
            "IfcProductDefinitionShape", Representations=[rep]
        ),
    )


def _contain(f, storey, products) -> None:
    f.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=_guid(),
        RelatingStructure=storey,
        RelatedElements=products,
    )


def _shared_solid_file(*, n: int = 4, mapped: bool = False, styles=None, opening=False):
    f, body, storey = _project()
    shared = _cube_brep(f)
    mapped_item = None
    if mapped:
        mapped_rep = f.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=body,
            RepresentationIdentifier="Body",
            RepresentationType="Brep",
            Items=[shared],
        )
        rep_map = f.create_entity(
            "IfcRepresentationMap",
            MappingOrigin=_axis(f),
            MappedRepresentation=mapped_rep,
        )
    products = []
    for i in range(n):
        if mapped:
            target = f.create_entity(
                "IfcCartesianTransformationOperator3D",
                LocalOrigin=f.create_entity(
                    "IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)
                ),
                Scale=1.0,
            )
            mapped_item = f.create_entity(
                "IfcMappedItem", MappingSource=rep_map, MappingTarget=target
            )
            if styles is not None:
                f.create_entity(
                    "IfcStyledItem", Item=mapped_item, Styles=[_style(f, *styles[i])]
                )
            item, rtype = mapped_item, "MappedRepresentation"
        else:
            item, rtype = shared, "Brep"
        wall = _wall(f, body, f"W{i}", item, rtype, float(i) * 2.0)
        if styles is not None and not mapped:
            assignment = _style(f, *styles[i])
            material = f.create_entity("IfcMaterial", Name=f"M{i}")
            styled = f.create_entity("IfcStyledItem", Styles=[assignment])
            style_rep = f.create_entity(
                "IfcStyledRepresentation", ContextOfItems=body, Items=[styled]
            )
            f.create_entity(
                "IfcMaterialDefinitionRepresentation",
                RepresentedMaterial=material,
                Representations=[style_rep],
            )
            f.create_entity(
                "IfcRelAssociatesMaterial",
                GlobalId=_guid(),
                RelatedObjects=[wall],
                RelatingMaterial=material,
            )
        products.append(wall)
    _contain(f, storey, products)
    if opening:
        void = _cube_brep(f, size=0.5)
        void_rep = f.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=body,
            RepresentationIdentifier="Body",
            RepresentationType="Brep",
            Items=[void],
        )
        opening_el = f.create_entity(
            "IfcOpeningElement",
            GlobalId=_guid(),
            Name="O",
            ObjectPlacement=f.create_entity(
                "IfcLocalPlacement", RelativePlacement=_axis(f, (0.25, 0.25, 0.0))
            ),
            Representation=f.create_entity(
                "IfcProductDefinitionShape", Representations=[void_rep]
            ),
        )
        f.create_entity(
            "IfcRelVoidsElement",
            GlobalId=_guid(),
            RelatingBuildingElement=products[0],
            RelatedOpeningElement=opening_el,
        )
    return f, products


def _import(ifc_file, tmp_path):
    with time_limit():
        ImportJob(ifc_file, str(tmp_path), BASE, _NoProgress()).run()
    return duckdb.connect(), f"read_parquet('{tmp_path}/{BASE}"


def _geometry_count(con, g) -> int:
    return con.execute(f"SELECT count(*) FROM {g}.geometries.parquet')").fetchone()[0]


def _instance_count(con, g) -> int:
    return con.execute(
        f"SELECT count(*) FROM {g}.envelope.nodes.parquet') "
        f"WHERE kind = {int(NodeKind.INSTANCE)}"
    ).fetchone()[0]


def _product_view(con, g, guid: str):
    rows = con.execute(
        f"""
        SELECT n.transform, geo.content, mat.name, mat.argb, p.path, e.value_string
        FROM {g}.eav.objects.parquet') o
        JOIN {g}.envelope.relations.parquet') i
          ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
        JOIN {g}.envelope.nodes.parquet') n ON n.id = i.dst
        JOIN {g}.envelope.relations.parquet') d
          ON d.src = n.def_ref AND d.rel = {int(Rel.DEFINES)}
        JOIN {g}.geometries.parquet') geo ON geo.geometryIndex = d.dst
        JOIN {g}.envelope.relations.parquet') hm
          ON hm.src = geo.geometryIndex AND hm.rel = {int(Rel.HAS_MATERIAL)}
        JOIN {g}.envelope.nodes.parquet') mat ON mat.id = hm.dst
        JOIN {g}.eav.eav.parquet') e ON e.object_index = o.object_index
        JOIN {g}.eav.paths.parquet') p USING (path_index)
        WHERE o.application_id = ? AND p.path = 'name'
        """,
        [guid],
    ).fetchall()
    assert len(rows) == 1
    transform, content, mat_name, argb, _, name = rows[0]
    mesh = sgeo.decode(content)
    faces = len(mesh.faces) // 4
    return {
        "name": name,
        "transform": parse_transform(transform),
        "faces": faces,
        "material": mat_name,
        "argb": argb,
        "definition": con.execute(
            f"""
            SELECT n.def_ref
            FROM {g}.eav.objects.parquet') o
            JOIN {g}.envelope.relations.parquet') i
              ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {g}.envelope.nodes.parquet') n ON n.id = i.dst
            WHERE o.application_id = ?
            """,
            [guid],
        ).fetchone()[0],
    }


def _world_origin(transform: list[float]) -> tuple[float, float, float]:
    return (transform[3], transform[7], transform[11])


def test_products_that_share_a_solid_share_one_shape(tmp_path):
    ifc_file, products = _shared_solid_file()
    con, g = _import(ifc_file, tmp_path)

    assert _geometry_count(con, g) == 1
    assert _instance_count(con, g) == 4
    views = [_product_view(con, g, p.GlobalId) for p in products]
    assert [v["name"] for v in views] == ["W0", "W1", "W2", "W3"]
    assert [v["transform"][3] for v in views] == [0.0, 2.0, 4.0, 6.0]
    assert [_world_origin(v["transform"]) for v in views] == [
        (0.0, 0.0, 0.0),
        (2.0, 0.0, 0.0),
        (4.0, 0.0, 0.0),
        (6.0, 0.0, 0.0),
    ]
    assert all(v["faces"] == CUBE_FACES for v in views)
    assert all(v["material"] == "IfcWall" and v["argb"] == GREY_ARGB for v in views)
    assert len({v["definition"] for v in views}) == 1


def test_solids_that_differ_only_in_size_keep_their_own_shape(tmp_path):
    f, products = _shared_solid_file(n=2)
    shape = products[1].Representation.Representations[0]
    shape.Items = [_cube_brep(f, size=2.0)]
    con, g = _import(f, tmp_path)

    assert _geometry_count(con, g) == 2
    sizes = []
    for product in products:
        [(content,)] = con.execute(
            f"""
            SELECT geo.content
            FROM {g}.eav.objects.parquet') o
            JOIN {g}.envelope.relations.parquet') i
              ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {g}.envelope.nodes.parquet') n ON n.id = i.dst
            JOIN {g}.envelope.relations.parquet') d
              ON d.src = n.def_ref AND d.rel = {int(Rel.DEFINES)}
            JOIN {g}.geometries.parquet') geo ON geo.geometryIndex = d.dst
            WHERE o.application_id = '{product.GlobalId}'
            """
        ).fetchall()
        sizes.append(max(sgeo.decode(bytes(content)).vertices))
    assert sizes == pytest.approx([1.0, 2.0])


def test_many_products_that_share_one_solid_share_one_shape(tmp_path):
    ifc_file, products = _shared_solid_file(n=20)
    con, g = _import(ifc_file, tmp_path)

    assert _geometry_count(con, g) == 1
    assert _instance_count(con, g) == 20
    views = [_product_view(con, g, p.GlobalId) for p in products]
    assert [v["name"] for v in views] == [f"W{i}" for i in range(20)]
    assert [v["transform"][3] for v in views] == [float(i) * 2.0 for i in range(20)]
    assert len({v["definition"] for v in views}) == 1


def test_mapped_items_still_share_one_shape(tmp_path):
    ifc_file, products = _shared_solid_file(mapped=True)
    con, g = _import(ifc_file, tmp_path)

    assert _geometry_count(con, g) == 1
    assert _instance_count(con, g) == 4
    views = [_product_view(con, g, p.GlobalId) for p in products]
    assert [v["transform"][3] for v in views] == [0.0, 2.0, 4.0, 6.0]
    assert len({v["definition"] for v in views}) == 1


def test_mapped_items_with_different_styles_keep_separate_shapes(tmp_path):
    styles = [("Red", (1.0, 0.0, 0.0)), ("Blue", (0.0, 0.0, 1.0))]
    ifc_file, products = _shared_solid_file(n=2, mapped=True, styles=styles)
    con, g = _import(ifc_file, tmp_path)

    assert _geometry_count(con, g) == 2
    views = [_product_view(con, g, p.GlobalId) for p in products]
    assert views[0]["material"] == "Red"
    assert views[1]["material"] == "Blue"
    assert views[0]["argb"] != views[1]["argb"]
    assert views[0]["definition"] != views[1]["definition"]
    assert [v["transform"][3] for v in views] == [0.0, 2.0]


def test_shared_solid_with_different_materials_keeps_separate_shapes(tmp_path):
    styles = [("Red", (1.0, 0.0, 0.0)), ("Blue", (0.0, 0.0, 1.0))]
    ifc_file, products = _shared_solid_file(n=2, styles=styles)
    con, g = _import(ifc_file, tmp_path)

    assert _geometry_count(con, g) == 2
    views = [_product_view(con, g, p.GlobalId) for p in products]
    assert views[0]["material"] == "Red"
    assert views[1]["material"] == "Blue"
    assert views[0]["argb"] != views[1]["argb"]
    assert views[0]["definition"] != views[1]["definition"]
    assert [v["name"] for v in views] == ["W0", "W1"]


def test_an_opening_cuts_only_its_own_product(tmp_path):
    ifc_file, products = _shared_solid_file(opening=True)
    con, g = _import(ifc_file, tmp_path)

    views = [_product_view(con, g, p.GlobalId) for p in products]
    assert views[0]["faces"] > CUBE_FACES
    assert all(v["faces"] == CUBE_FACES for v in views[1:])
    assert len({v["definition"] for v in views[1:]}) == 1
    assert views[0]["definition"] != views[1]["definition"]
    assert views[0]["transform"][3] == 0.0
    assert [v["name"] for v in views] == ["W0", "W1", "W2", "W3"]
    assert _geometry_count(con, g) == 2


def _extruded_solid(f):
    profile = f.create_entity(
        "IfcRectangleProfileDef",
        ProfileType="AREA",
        Position=f.create_entity(
            "IfcAxis2Placement2D",
            Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
        ),
        XDim=4.0,
        YDim=0.3,
    )
    return f.create_entity(
        "IfcExtrudedAreaSolid",
        SweptArea=profile,
        Position=_axis(f),
        ExtrudedDirection=f.create_entity(
            "IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)
        ),
        Depth=3.0,
    )


def _associate_layer_set(f, body, wall) -> None:
    layers = []
    for name, rgb, thickness in (
        ("Brick", (0.8, 0.2, 0.2), 0.1),
        ("Insulation", (0.9, 0.9, 0.2), 0.2),
    ):
        material = f.create_entity("IfcMaterial", Name=name)
        styled = f.create_entity("IfcStyledItem", Styles=[_style(f, name, rgb)])
        style_rep = f.create_entity(
            "IfcStyledRepresentation", ContextOfItems=body, Items=[styled]
        )
        f.create_entity(
            "IfcMaterialDefinitionRepresentation",
            RepresentedMaterial=material,
            Representations=[style_rep],
        )
        layers.append(
            f.create_entity(
                "IfcMaterialLayer", Material=material, LayerThickness=thickness
            )
        )
    layer_set = f.create_entity(
        "IfcMaterialLayerSet", MaterialLayers=layers, LayerSetName="Wall"
    )
    usage = f.create_entity(
        "IfcMaterialLayerSetUsage",
        ForLayerSet=layer_set,
        LayerSetDirection="AXIS2",
        DirectionSense="POSITIVE",
        OffsetFromReferenceLine=-0.15,
    )
    f.create_entity(
        "IfcRelAssociatesMaterial",
        GlobalId=_guid(),
        RelatedObjects=[wall],
        RelatingMaterial=usage,
    )


def test_a_layer_set_on_one_product_follows_the_stored_mesh(tmp_path):
    f, body, storey = _project()
    solid = _extruded_solid(f)
    products = [
        _wall(f, body, "W0", solid, "SweptSolid", 0.0),
        _wall(f, body, "W1", solid, "SweptSolid", 2.0),
    ]
    _associate_layer_set(f, body, products[0])
    _contain(f, storey, products)
    con, g = _import(f, tmp_path)

    views = [_product_view(con, g, p.GlobalId) for p in products]
    assert views[0]["faces"] == views[1]["faces"] == CUBE_FACES
    assert views[0]["material"] == views[1]["material"] == "IfcWall"
    assert views[0]["argb"] == views[1]["argb"] == GREY_ARGB
    assert views[0]["definition"] == views[1]["definition"]
    assert _geometry_count(con, g) == 1
    assert [v["name"] for v in views] == ["W0", "W1"]
    assert [v["transform"][3] for v in views] == [0.0, 2.0]
