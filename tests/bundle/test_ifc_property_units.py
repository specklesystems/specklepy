"""ENG-12366: a property of an imported IFC keeps the unit that its value is in."""

from __future__ import annotations

import math
from pathlib import Path

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")  # requires the [speckleifc] extra

import ifcopenshell.api as api  # noqa: E402

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from speckleifc.property_extraction import (  # noqa: E402
    _get_properties,
    extract_properties,
)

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
    "unit outside SI": ("IfcReal", 4.0, "flow", "Cubic feet per minute"),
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


def _file_of_step(step: str, schema: str = "IFC4"):
    return ifcopenshell.file.from_string(
        "ISO-10303-21;HEADER;FILE_DESCRIPTION((''),'2;1');"
        "FILE_NAME('','',(''),(''),'','','');"
        f"FILE_SCHEMA(('{schema}'));ENDSEC;DATA;{step}ENDSEC;END-ISO-10303-21;"
    )


def _properties_of_step(step: str, schema: str = "IFC4") -> dict:
    """The properties of the set #9 in a file, as STEP text."""
    return _get_properties(_file_of_step(step, schema).by_id(9).HasProperties, True)


PROJECT = "#1=IFCPROJECT('0YvctVUKr0kugbFTf53O9L',$,$,$,$,$,$,$,#2);"
METRES = "#2=IFCUNITASSIGNMENT((#3));#3=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);"
SET = "#9=IFCPROPERTYSET('0YvctVUKr0kugbFTf53O9M',$,'Stock',$,(#10));"


def test_properties_called_name_and_value_are_still_written():
    properties = _properties_of_step(
        PROJECT + METRES + SET.replace("#10", "#10,#11") + "#10="
        "IFCPROPERTYSINGLEVALUE('name',$,IFCLABEL('N'),$);"
        "#11=IFCPROPERTYSINGLEVALUE('value',$,IFCLENGTHMEASURE(12.),$);"
    )
    assert properties == {"name": "N", "value": 12.0}


def test_a_property_called_value_alone_keeps_its_unit():
    single = "#10=IFCPROPERTYSINGLEVALUE('value',$,IFCLENGTHMEASURE(12.),$);"
    assert _properties_of_step(PROJECT + METRES + SET + single) == {
        "value": {"name": "value", "value": 12.0, "units": "Metre"}
    }


def test_a_derived_unit_with_a_name_gives_no_unit():
    properties = _properties_of_step(
        PROJECT + METRES + SET + "#10=IFCPROPERTYSINGLEVALUE('U',$,IFCREAL(0.2),#11);"
        "#11=IFCDERIVEDUNIT((#12),.THERMALTRANSMITTANCEUNIT.,$,'mW/m2K');"
        "#12=IFCDERIVEDUNITELEMENT(#3,-2);",
        "IFC4X3_ADD2",
    )
    assert properties == {"U": 0.2}


@pytest.mark.parametrize(
    ("units", "value"),
    [
        (PROJECT + METRES, "12.25"),
        (PROJECT + "#2=IFCUNITASSIGNMENT($);", "IFCLENGTHMEASURE(12.25)"),
        ("", "IFCLENGTHMEASURE(12.25)"),
    ],
    ids=["a value without a type", "a project without units", "no project"],
)
def test_a_value_is_read_from_a_malformed_file(units, value):
    single = f"#10=IFCPROPERTYSINGLEVALUE('Length',$,{value},$);"
    assert _properties_of_step(units + SET + single) == {"Length": 12.25}


@pytest.mark.parametrize(
    "unit",
    [
        "'mm'",
        "12.",
        "#1",
        "#11);#11=IFCSIUNIT(*,.LENGTHUNIT.,3.,.METRE.",
        "#11);#11=IFCSIUNIT(*,.LENGTHUNIT.,.MILLI.",
        "#11);#11=IFCCONVERSIONBASEDUNIT($,.LENGTHUNIT.,3.,$",
        "#11);#11=IFCCONTEXTDEPENDENTUNIT($,.USERDEFINED.,3.",
    ],
    ids=["text", "number", "another entity", "prefix", "too short", "name", "own name"],
)
def test_a_malformed_unit_costs_only_the_unit(unit):
    single = f"#10=IFCPROPERTYSINGLEVALUE('Length',$,IFCREAL(12.25),{unit});"
    assert _properties_of_step(PROJECT + METRES + SET + single) == {"Length": 12.25}


def test_other_callers_get_plain_numbers_unless_they_ask():
    f = _file_of_step(
        PROJECT + METRES + SET + "#10="
        "IFCPROPERTYSINGLEVALUE('Length',$,IFCLENGTHMEASURE(12.25),$);"
        "#20=IFCWALL('0YvctVUKr0kugbFTf53O9N',$,$,$,$,$,$,$,$);"
        "#21=IFCRELDEFINESBYPROPERTIES('0YvctVUKr0kugbFTf53O9P',$,$,$,(#20),#9);"
    )
    plain = extract_properties(f.by_id(20))["Property Sets"]["Stock"]
    asked = extract_properties(f.by_id(20), property_units=True)["Property Sets"]
    assert plain == {"Length": 12.25}
    assert asked["Stock"]["Length"]["units"] == "Metre"


def test_a_property_of_the_type_gets_its_unit(rows):
    path = "properties.Element Type Property Sets.Kind.own unit"
    assert rows[path][1:] == [10.5, "Foot"]
