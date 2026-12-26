"""emit_georeferencing over synthetic IFC4 files: the map conversion becomes the
``mapConversion`` placement option (internal metres → map units), the projected CRS,
true north and site anchor land as model rows, and none of them appear when the file
carries no georeferencing."""

from __future__ import annotations

import math

import duckdb
import numpy as np
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")  # requires the [speckleifc] extra

from ifcopenshell.util import geolocation  # noqa: E402

from speckleifc.converter.model import emit_georeferencing  # noqa: E402
from specklepy.bundle import BundleBuilder, Producer  # noqa: E402

BASE = "geo"


def _project_with_units(f):
    proj = f.create_entity(
        "IfcProject", GlobalId=ifcopenshell.guid.new(), Name="Project"
    )
    si = f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")
    proj.UnitsInContext = f.create_entity("IfcUnitAssignment", Units=[si])
    return proj, si


def _georeferenced_file(schema="IFC4", conversion="IfcMapConversion", **factors):
    f = ifcopenshell.file(schema=schema)
    proj, si = _project_with_units(f)
    ctx = f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Model",
        CoordinateSpaceDimension=3,
        WorldCoordinateSystem=f.create_entity(
            "IfcAxis2Placement3D",
            Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)),
        ),
        TrueNorth=f.create_entity("IfcDirection", DirectionRatios=(0.0, 1.0)),
    )
    proj.RepresentationContexts = [ctx]
    crs = f.create_entity(
        "IfcProjectedCRS",
        Name="EPSG:25832",
        Description="ETRS89 / UTM 32N",
        MapUnit=si,
    )
    f.create_entity(
        conversion,
        SourceCRS=ctx,
        TargetCRS=crs,
        Eastings=1000.0,
        Northings=2000.0,
        OrthogonalHeight=50.0,
        XAxisAbscissa=1.0,
        XAxisOrdinate=0.0,
        Scale=1.0,
        **factors,
    )
    f.create_entity(
        "IfcSite",
        GlobalId=ifcopenshell.guid.new(),
        RefLatitude=(51, 30, 0, 0),
        RefLongitude=(0, 7, 39, 0),
        RefElevation=12.5,
    )
    return f


def _model_rows(out: str) -> dict:
    return {
        path: (s, d, b, unit)
        for path, s, d, b, unit in duckdb.sql(
            f"SELECT path, value_string, value_double, value_boolean, unit "
            f"FROM read_parquet('{out}/{BASE}.eav.model.parquet')"
        ).fetchall()
    }


def _emit(f, tmp_path) -> dict:
    out = str(tmp_path)
    builder = BundleBuilder(Producer("ifc", "0.8.5"), "m", out, BASE)
    emit_georeferencing(f, builder)
    builder.pipeline.intern_object("x")  # a bundle needs at least the objects table
    builder.build()
    return _model_rows(out)


def test_georeferenced_file_emits_full_row_set(tmp_path):
    rows = _emit(_georeferenced_file(), tmp_path)

    assert rows["modelPlacement.default"][0] == "internalOrigin"
    assert rows["modelPlacement.source"][0] == "internalOrigin"
    assert rows["modelPlacement.units"][0] == "m"
    assert rows["modelPlacement.appliedToGeometry"][2] is False

    # identity rotation + scale 1 in a metre file → pure E/N/H translation
    transform = [
        float(v)
        for v in rows["modelPlacement.options.mapConversion.transform"][0].split(",")
    ]
    assert transform[3] == 1000.0
    assert transform[7] == 2000.0
    assert transform[11] == 50.0
    assert transform[0] == transform[5] == transform[10] == transform[15] == 1.0
    assert rows["modelPlacement.options.mapConversion.scale"][1] == 1.0

    assert rows["crs.horizontal.authority"][0] == "EPSG"
    assert rows["crs.horizontal.code"][0] == "25832"
    assert rows["crs.horizontal.nativeCode"][0] == "EPSG:25832"
    assert rows["crs.horizontal.definition"][0] == "ETRS89 / UTM 32N"
    assert rows["crs.units"][0] == "m"

    assert rows["projectLocation.trueNorthAngle"][1] == pytest.approx(0.0)
    assert rows["projectLocation.trueNorthAngle"][3] == "rad"

    assert rows["geolocation.anchor.latitude"][1] == pytest.approx(51.5)
    assert rows["geolocation.anchor.latitude"][3] == "deg"
    assert rows["geolocation.anchor.longitude"][1] == pytest.approx(0.1275, abs=1e-4)
    assert rows["geolocation.anchor.elevation"][1] == pytest.approx(12.5)
    assert rows["geolocation.anchor.source"][0] == "ifcSite"


def test_map_conversion_scales_from_project_units(tmp_path):
    f = _georeferenced_file()
    # switch the project length unit to millimetres: stored metres must be
    # rescaled into project units before the helmert step
    si = f.by_type("IfcSIUnit")[0]
    si.Prefix = "MILLI"
    rows = _emit(f, tmp_path)
    transform = [
        float(v)
        for v in rows["modelPlacement.options.mapConversion.transform"][0].split(",")
    ]
    assert transform[0] == pytest.approx(1000.0)  # 1 m = 1000 project units
    assert transform[3] == pytest.approx(1000.0)  # E/N/H stay map-unit absolute
    assert transform[7] == pytest.approx(2000.0)


@pytest.mark.parametrize("wcs", ["none", "moved and turned"])
@pytest.mark.parametrize(
    ("prefix", "scale", "factors"),
    [
        (None, 0.9996, None),
        ("MILLI", 0.001, None),
        ("MILLI", 0.001 * 0.9996, None),
        ("MILLI", 0.001, {"FactorX": 0.9996, "FactorY": 0.9998, "FactorZ": 1.0}),
    ],
)
def test_map_conversion_keeps_the_scale_of_the_source(
    tmp_path, prefix, scale, factors, wcs
):
    f = (
        _georeferenced_file("IFC4X3_ADD2", "IfcMapConversionScaled", **factors)
        if factors
        else _georeferenced_file()
    )
    project_unit = f.create_entity(
        "IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE", Prefix=prefix
    )
    f.by_type("IfcUnitAssignment")[0].Units = [project_unit]
    metres = 0.001 if prefix else 1.0
    conversion = f.by_type("IfcMapConversion")[0]
    conversion.XAxisAbscissa = math.cos(math.radians(25))
    conversion.XAxisOrdinate = math.sin(math.radians(25))
    conversion.Scale = scale
    if wcs != "none":
        placement = f.by_type("IfcAxis2Placement3D")[0]
        placement.Location.Coordinates = (10.0 / metres, 20.0 / metres, 5.0 / metres)
        placement.Axis = f.create_entity(
            "IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)
        )
        placement.RefDirection = f.create_entity(
            "IfcDirection", DirectionRatios=(0.0, 1.0, 0.0)
        )
    rows = _emit(f, tmp_path)

    transform = np.array(
        [
            float(v)
            for v in rows["modelPlacement.options.mapConversion.transform"][0].split(
                ","
            )
        ]
    ).reshape(4, 4)
    point = (1000.0, -250.0, 30.0)
    expected = geolocation.auto_xyz2enh(f, *(v / metres for v in point))
    assert (transform @ [*point, 1.0])[:3] == pytest.approx(expected, abs=1e-6)
    assert rows["modelPlacement.options.mapConversion.scale"][1] == scale


def test_map_conversion_without_a_scale_has_a_scale_of_one(tmp_path):
    f = _georeferenced_file()
    f.by_type("IfcMapConversion")[0].Scale = None
    rows = _emit(f, tmp_path)
    assert rows["modelPlacement.options.mapConversion.scale"][1] == 1.0


def test_ifc2x3_map_conversion_keeps_its_scale(tmp_path):
    f = ifcopenshell.file(schema="IFC2X3")
    project, unit = _project_with_units(f)
    unit.Prefix = "MILLI"
    conversion = {"Eastings": 1000.0, "Northings": 2000.0, "Scale": 0.0009996}
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[project],
        RelatingPropertyDefinition=f.create_entity(
            "IfcPropertySet",
            GlobalId=ifcopenshell.guid.new(),
            Name="ePSet_MapConversion",
            HasProperties=[
                f.create_entity(
                    "IfcPropertySingleValue",
                    Name=name,
                    NominalValue=f.create_entity("IfcReal", value),
                )
                for name, value in conversion.items()
            ],
        ),
    )
    rows = _emit(f, tmp_path)
    transform = [
        float(v)
        for v in rows["modelPlacement.options.mapConversion.transform"][0].split(",")
    ]
    assert transform[0] == pytest.approx(0.9996)
    assert transform[3] == pytest.approx(1000.0)
    assert rows["modelPlacement.options.mapConversion.scale"][1] == 0.0009996


def _foot(f, name, metres):
    return f.create_entity(
        "IfcConversionBasedUnit",
        Dimensions=f.create_entity("IfcDimensionalExponents", 1, 0, 0, 0, 0, 0, 0),
        UnitType="LENGTHUNIT",
        **({"Name": name} if name else {}),
        ConversionFactor=f.create_entity(
            "IfcMeasureWithUnit",
            ValueComponent=f.create_entity("IfcLengthMeasure", metres),
            UnitComponent=f.create_entity(
                "IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE"
            ),
        ),
    )


@pytest.mark.parametrize(
    ("name", "metres", "units"),
    [
        ("FOOT", 0.3048, "ft"),
        ("US SURVEY FOOT", 1200 / 3937, "US survey foot"),
        ("FOOT", 1200 / 3937, "US survey foot"),
        ("FOOT", 0.304801, "US survey foot"),
        ("US SURVEY FOOT", 0.3048, "US survey foot"),
        (None, 0.3048, "ft"),
        ("YARD", 0.9144, None),
        ("FOOT", 0.305, None),
    ],
)
def test_map_unit_is_named_by_its_size(tmp_path, name, metres, units):
    f = _georeferenced_file()
    f.by_type("IfcProjectedCRS")[0].MapUnit = _foot(f, name, metres)
    rows = _emit(f, tmp_path)
    assert rows.get("crs.units", (None,))[0] == units
    size = rows.get("crs.metresPerUnit", (None, None))[1]
    assert size == (None if units else metres)


@pytest.mark.parametrize(
    ("scale", "factor", "units"),
    [
        (None, None, "mm"),
        (1.0, None, "mm"),
        (0.9996, None, "mm"),
        (0.001, None, None),
        (0.0009996, None, None),
        (0.9144, None, None),
        (1.0, 0.9996, "mm"),
        (1.0, 0.001, None),
    ],
)
def test_missing_map_unit_is_the_length_unit_unless_the_scale_differs(
    tmp_path, caplog, scale, factor, units
):
    factors = dict.fromkeys(("FactorX", "FactorY", "FactorZ"), factor)
    f = (
        _georeferenced_file("IFC4X3_ADD2", "IfcMapConversionScaled", **factors)
        if factor
        else _georeferenced_file()
    )
    millimetre = f.create_entity(
        "IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE", Prefix="MILLI"
    )
    f.by_type("IfcUnitAssignment")[0].Units = [millimetre]
    f.by_type("IfcMapConversion")[0].Scale = scale
    f.by_type("IfcProjectedCRS")[0].MapUnit = None
    rows = _emit(f, tmp_path)
    assert rows.get("crs.units", (None,))[0] == units
    assert "crs.metresPerUnit" not in rows
    assert ("no unit" in caplog.text) == (units is None)


def test_map_unit_of_a_chain_of_units(tmp_path):
    f = _georeferenced_file()
    unit = _foot(f, "YARD", 3.0)
    unit.ConversionFactor.UnitComponent = _foot(f, "FOOT", 304.8)
    millimetre = f.create_entity(
        "IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE", Prefix="MILLI"
    )
    unit.ConversionFactor.UnitComponent.ConversionFactor.UnitComponent = millimetre
    f.by_type("IfcProjectedCRS")[0].MapUnit = unit
    rows = _emit(f, tmp_path)
    assert rows["crs.metresPerUnit"][1] == pytest.approx(0.9144)


def test_no_map_unit_and_no_length_unit(tmp_path, caplog):
    f = _georeferenced_file()
    f.by_type("IfcProjectedCRS")[0].MapUnit = None
    f.by_type("IfcProject")[0].UnitsInContext = None
    rows = _emit(f, tmp_path)
    assert not {"crs.units", "crs.metresPerUnit"} & rows.keys()
    assert "unit of the projected CRS" in caplog.text


def test_geographic_crs_has_no_length_unit(tmp_path):
    f = _georeferenced_file("IFC4X3_ADD2")
    f.by_type("IfcMapConversion")[0].TargetCRS = f.create_entity(
        "IfcGeographicCRS", Name="EPSG:4326"
    )
    rows = _emit(f, tmp_path)
    assert rows["crs.horizontal.code"][0] == "4326"
    assert not {"crs.units", "crs.metresPerUnit"} & rows.keys()


def test_map_unit_without_a_size_is_left_out(tmp_path, caplog):
    f = _georeferenced_file()
    unit = _foot(f, "FOOT", 1.0)
    unit.ConversionFactor.UnitComponent = unit
    f.by_type("IfcProjectedCRS")[0].MapUnit = unit
    rows = _emit(f, tmp_path)
    assert not {"crs.units", "crs.metresPerUnit"} & rows.keys()
    assert "unknown unit" in caplog.text
    assert rows["crs.horizontal.code"][0] == "25832"


@pytest.mark.parametrize(
    ("text", "units"),
    [
        ("METRE", "m"),
        ("Feet", "ft"),
        ("US survey foot", "US survey foot"),
        ("Millimeters", "mm"),
        ("US_SURVEY_FOOT", "US survey foot"),
        ("Klafter", None),
        ("", "mm"),
        (None, "mm"),
    ],
)
def test_ifc2x3_map_unit_is_a_text(tmp_path, text, units):
    f = ifcopenshell.file(schema="IFC2X3")
    project, unit = _project_with_units(f)
    unit.Prefix = "MILLI"
    crs = {"Name": "EPSG:25832"} | ({} if text is None else {"MapUnit": text})
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[project],
        RelatingPropertyDefinition=f.create_entity(
            "IfcPropertySet",
            GlobalId=ifcopenshell.guid.new(),
            Name="ePSet_ProjectedCRS",
            HasProperties=[
                f.create_entity(
                    "IfcPropertySingleValue",
                    Name=name,
                    NominalValue=f.create_entity("IfcLabel", value),
                )
                for name, value in crs.items()
            ],
        ),
    )
    rows = _emit(f, tmp_path)
    assert rows.get("crs.units", (None,))[0] == units


def test_bare_file_emits_baseline_only(tmp_path):
    f = ifcopenshell.file(schema="IFC4")
    _project_with_units(f)
    rows = _emit(f, tmp_path)
    placement_paths = {p for p in rows if p.startswith("modelPlacement.")}
    assert placement_paths == {
        "modelPlacement.default",
        "modelPlacement.source",
        "modelPlacement.transform",
        "modelPlacement.units",
        "modelPlacement.appliedToGeometry",
        "modelPlacement.options.internalOrigin.transform",
    }
    assert not any(
        p.startswith(("crs.", "geolocation.", "projectLocation.")) for p in rows
    )


def test_true_north_angle_is_radians(tmp_path):
    f = _georeferenced_file()
    ctx = f.by_type("IfcGeometricRepresentationContext", include_subtypes=False)[0]
    # rotate true north 30° anticlockwise
    ctx.TrueNorth.DirectionRatios = (
        -math.sin(math.radians(30)),
        math.cos(math.radians(30)),
    )
    rows = _emit(f, tmp_path)
    assert rows["projectLocation.trueNorthAngle"][1] == pytest.approx(math.radians(30))
