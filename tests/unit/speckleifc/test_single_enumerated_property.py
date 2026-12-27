"""ENG-12521: an enumerated or list property with one value is stored as that value."""

from __future__ import annotations

import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

from speckleifc.property_extraction import extract_properties  # noqa: E402


def _file():
    f = ifcopenshell.file(schema="IFC4")
    project = f.create_entity(
        "IfcProject", GlobalId=ifcopenshell.guid.new(), Name="Project"
    )
    millimetre = f.create_entity(
        "IfcSIUnit", UnitType="LENGTHUNIT", Prefix="MILLI", Name="METRE"
    )
    project.UnitsInContext = f.create_entity("IfcUnitAssignment", Units=[millimetre])
    return f, millimetre


def _wall(f):
    return f.create_entity("IfcWall", GlobalId=ifcopenshell.guid.new(), Name="Wall")


def _type(f, wall):
    kind = f.create_entity(
        "IfcWallType",
        GlobalId=ifcopenshell.guid.new(),
        Name="WallType",
        PredefinedType="STANDARD",
    )
    f.create_entity(
        "IfcRelDefinesByType",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[wall],
        RelatingType=kind,
    )
    return kind


def _pset(f, product, name: str, properties: list):
    pset = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name=name,
        HasProperties=properties,
    )
    if product.is_a("IfcTypeObject"):
        product.HasPropertySets = list(product.HasPropertySets or []) + [pset]
    else:
        f.create_entity(
            "IfcRelDefinesByProperties",
            GlobalId=ifcopenshell.guid.new(),
            RelatedObjects=[product],
            RelatingPropertyDefinition=pset,
        )
    return pset


def _enum(f, name: str, values: list[str] | None):
    kwargs = {"Name": name}
    if values is not None:
        kwargs["EnumerationValues"] = [f.create_entity("IfcLabel", v) for v in values]
    return f.create_entity("IfcPropertyEnumeratedValue", **kwargs)


def _list(f, name: str, values: list[str] | None):
    kwargs = {"Name": name}
    if values is not None:
        kwargs["ListValues"] = [f.create_entity("IfcLabel", v) for v in values]
    return f.create_entity("IfcPropertyListValue", **kwargs)


def test_one_enumerated_value_is_stored_as_that_value():
    f, _ = _file()
    wall = _wall(f)
    _pset(f, wall, "Pset_WallCommon", [_enum(f, "Status", ["NEW"])])

    sets = extract_properties(wall)["Property Sets"]

    assert sets["Pset_WallCommon"]["Status"] == "NEW"


def test_one_enumerated_value_on_the_type_is_stored_as_that_value():
    f, _ = _file()
    wall = _wall(f)
    kind = _type(f, wall)
    _pset(f, kind, "Pset_WallCommon", [_enum(f, "Status", ["EXISTING"])])

    sets = extract_properties(wall)["Element Type Property Sets"]

    assert sets["Pset_WallCommon"]["Status"] == "EXISTING"


def test_one_list_value_is_stored_as_that_value():
    f, _ = _file()
    wall = _wall(f)
    _pset(f, wall, "Pset_WallCommon", [_list(f, "Tags", ["A"])])

    sets = extract_properties(wall)["Property Sets"]

    assert sets["Pset_WallCommon"]["Tags"] == "A"


def test_one_list_value_on_the_type_is_stored_as_that_value():
    f, _ = _file()
    wall = _wall(f)
    kind = _type(f, wall)
    _pset(f, kind, "Pset_WallCommon", [_list(f, "Tags", ["B"])])

    sets = extract_properties(wall)["Element Type Property Sets"]

    assert sets["Pset_WallCommon"]["Tags"] == "B"


def test_several_enumerated_values_stay_a_list():
    f, _ = _file()
    wall = _wall(f)
    _pset(f, wall, "Pset_WallCommon", [_enum(f, "Choices", ["NEW", "EXISTING"])])

    sets = extract_properties(wall)["Property Sets"]

    assert sets["Pset_WallCommon"]["Choices"] == ["NEW", "EXISTING"]


def test_several_list_values_stay_a_list():
    f, _ = _file()
    wall = _wall(f)
    _pset(f, wall, "Pset_WallCommon", [_list(f, "Tags", ["A", "B"])])

    sets = extract_properties(wall)["Property Sets"]

    assert sets["Pset_WallCommon"]["Tags"] == ["A", "B"]


def test_an_empty_or_missing_enum_or_list_stays_omitted():
    f, _ = _file()
    wall = _wall(f)
    _pset(
        f,
        wall,
        "Pset_WallCommon",
        [
            _enum(f, "EmptyEnum", []),
            _enum(f, "MissingEnum", None),
            _list(f, "EmptyList", []),
            _list(f, "MissingList", None),
            f.create_entity(
                "IfcPropertySingleValue",
                Name="Reference",
                NominalValue=f.create_entity("IfcIdentifier", "W1"),
            ),
        ],
    )

    props = extract_properties(wall)["Property Sets"]["Pset_WallCommon"]

    assert props == {"Reference": "W1"}


def test_a_one_value_length_list_keeps_its_own_unit():
    f, millimetre = _file()
    wall = _wall(f)
    width = f.create_entity(
        "IfcPropertyListValue",
        Name="Width",
        ListValues=[f.create_entity("IfcLengthMeasure", 1500.0)],
        Unit=millimetre,
    )
    _pset(f, wall, "Pset_WallCommon", [width])

    props = extract_properties(wall, property_units=True)["Property Sets"][
        "Pset_WallCommon"
    ]

    assert props["Width"] == {"name": "Width", "value": 1500.0, "units": "Millimetre"}


def test_a_one_value_length_list_keeps_the_project_unit():
    f, _ = _file()
    wall = _wall(f)
    width = f.create_entity(
        "IfcPropertyListValue",
        Name="Width",
        ListValues=[f.create_entity("IfcLengthMeasure", 1500.0)],
    )
    _pset(f, wall, "Pset_WallCommon", [width])

    props = extract_properties(wall, property_units=True)["Property Sets"][
        "Pset_WallCommon"
    ]

    assert props["Width"] == {"name": "Width", "value": 1500.0, "units": "Millimetre"}


def test_a_one_value_enumerated_text_has_no_unit():
    f, _ = _file()
    wall = _wall(f)
    _pset(f, wall, "Pset_WallCommon", [_enum(f, "Status", ["NEW"])])

    props = extract_properties(wall, property_units=True)["Property Sets"][
        "Pset_WallCommon"
    ]

    assert props["Status"] == "NEW"


def test_a_one_value_enumerated_length_keeps_the_enumeration_unit():
    f, millimetre = _file()
    wall = _wall(f)
    enumeration = f.create_entity(
        "IfcPropertyEnumeration",
        Name="Heights",
        EnumerationValues=[f.create_entity("IfcLengthMeasure", 2000.0)],
        Unit=millimetre,
    )
    height = f.create_entity(
        "IfcPropertyEnumeratedValue",
        Name="Height",
        EnumerationValues=[f.create_entity("IfcLengthMeasure", 2000.0)],
        EnumerationReference=enumeration,
    )
    _pset(f, wall, "Pset_WallCommon", [height])

    props = extract_properties(wall, property_units=True)["Property Sets"][
        "Pset_WallCommon"
    ]

    assert props["Height"] == {"name": "Height", "value": 2000.0, "units": "Millimetre"}


def test_a_property_inside_a_complex_property_stays_omitted():
    f, _ = _file()
    wall = _wall(f)
    inner = f.create_entity(
        "IfcPropertySingleValue",
        Name="Inner",
        NominalValue=f.create_entity("IfcLabel", "X"),
    )
    nested = _enum(f, "Status", ["NEW"])
    complex_prop = f.create_entity(
        "IfcComplexProperty",
        Name="Complex",
        UsageName="Usage",
        HasProperties=[inner, nested],
    )
    _pset(
        f,
        wall,
        "Pset_WallCommon",
        [
            complex_prop,
            f.create_entity(
                "IfcPropertySingleValue",
                Name="Reference",
                NominalValue=f.create_entity("IfcIdentifier", "W1"),
            ),
        ],
    )

    props = extract_properties(wall)["Property Sets"]["Pset_WallCommon"]

    assert props == {"Reference": "W1"}
    assert "Complex" not in props
    assert "Status" not in props
    assert "Inner" not in props
