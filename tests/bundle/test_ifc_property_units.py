"""ENG-12366: a property of an imported IFC keeps the unit that its value is in."""

from __future__ import annotations

import math
from pathlib import Path

import duckdb
import pytest

api = pytest.importorskip("ifcopenshell.api")  # requires the [speckleifc] extra

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _units(f) -> dict:
    """Units of one property each, beside the project's: millimetres and W/m2K."""
    exponents = f.create_entity("IfcDimensionalExponents", 1, 0, 0, 0, 0, 0, 0)
    none = f.create_entity("IfcDimensionalExponents", 0, 0, 0, 0, 0, 0, 0)
    metre = f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")
    length = f.create_entity("IfcLengthMeasure", 0.3048)
    foot = f.create_entity("IfcMeasureWithUnit", length, metre)
    watt = f.create_entity("IfcSIUnit", UnitType="POWERUNIT", Name="WATT")
    element = f.create_entity("IfcDerivedUnitElement", watt, 1)
    transmittance = f.create_entity(
        "IfcDerivedUnit", [element], "THERMALTRANSMITTANCEUNIT"
    )
    f.by_type("IfcProject")[0].UnitsInContext = f.create_entity(
        "IfcUnitAssignment",
        [
            f.create_entity("IfcSIUnit", None, "LENGTHUNIT", "MILLI", "METRE"),
            f.create_entity("IfcSIUnit", None, "AREAUNIT", None, "SQUARE_METRE"),
            f.create_entity("IfcContextDependentUnit", none, "USERDEFINED", "crate"),
            transmittance,
        ],
    )
    return {
        "foot": f.create_entity(
            "IfcConversionBasedUnit", exponents, "LENGTHUNIT", "foot", foot
        ),
        "flow": f.create_entity(
            "IfcContextDependentUnit", none, "USERDEFINED", "Cubic feet per minute"
        ),
        "transmittance": transmittance,
        "euro": f.create_entity("IfcMonetaryUnit", "EUR"),
    }


# name: (measure type, value, own unit, the unit that Speckle should show)
PROPERTIES = {
    "own unit": ("IfcReal", 10.5, "foot", "Foot"),
    "own unit beats the project's": ("IfcLengthMeasure", 10.5, "foot", "Foot"),
    "unit outside SI": ("IfcReal", 4.0, "flow", "Cubic Feet Per Minute"),
    "whole number": ("IfcInteger", 4, "foot", "Foot"),
    "project length": ("IfcLengthMeasure", 1500.0, None, "Millimetre"),
    "project positive length": ("IfcPositiveLengthMeasure", 9.0, None, "Millimetre"),
    "project area": ("IfcAreaMeasure", 2.5, None, "Square Metre"),
    "volume the project has no unit for": ("IfcVolumeMeasure", 2.5, None, None),
    "plain number": ("IfcReal", 1.5, None, None),
    "numeric measure": ("IfcNumericMeasure", 1.5, None, None),
    "count": ("IfcInteger", 3, None, None),
    "derived unit": ("IfcThermalTransmittanceMeasure", 0.2, None, None),
    "own derived unit": ("IfcLengthMeasure", 0.2, "transmittance", None),
    "money": ("IfcMonetaryMeasure", 12.0, "euro", None),
    "text": ("IfcLabel", "10", "foot", None),
    "yes or no": ("IfcBoolean", True, "foot", None),
}


@pytest.fixture(scope="module")
def rows(tmp_path_factory) -> dict[str, tuple]:
    out = tmp_path_factory.mktemp("units")
    f = open_ifc(str(FIXTURE))
    units = _units(f)
    cube = f.by_guid(CUBE_GUID)
    pset = api.run("pset.add_pset", f, product=cube, name="Stock")
    kind = api.run("root.create_entity", f, ifc_class="IfcBuildingElementProxyType")
    api.run("type.assign_type", f, related_objects=[cube], relating_type=kind)
    of_kind = api.run("pset.add_pset", f, product=kind, name="Kind")
    properties = [
        f.create_entity(
            "IfcPropertySingleValue",
            Name=name,
            NominalValue=f.create_entity(measure, value),
            Unit=units.get(unit),
        )
        for name, (measure, value, unit, _) in PROPERTIES.items()
    ]
    pset.HasProperties = properties
    of_kind.HasProperties = properties[:1]

    ImportJob(f, str(out), "units", _NoProgress()).run()
    g = f"read_parquet('{out}/units.eav"
    found = duckdb.execute(
        f"""
        SELECT p.path, e.value_string, e.value_double, e.unit
        FROM {g}.eav.parquet') e
        JOIN {g}.paths.parquet') p USING (path_index)
        """
    ).fetchall()
    return {path: rest for path, *rest in found}


@pytest.mark.parametrize("name", PROPERTIES)
def test_a_property_keeps_its_value_and_gets_its_unit(rows, name):
    _, value, _, expected = PROPERTIES[name]
    text, number, unit = rows[f"properties.Property Sets.Stock.{name}"]

    assert unit == expected
    if isinstance(value, float):
        assert math.isclose(number, value)
    elif isinstance(value, str):
        assert text == value


def test_a_property_of_the_type_gets_its_unit(rows):
    path = "properties.Element Type Property Sets.Kind.own unit"
    assert rows[path][1:] == [10.5, "Foot"]
