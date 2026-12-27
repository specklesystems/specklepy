"""ENG-12341: several property sets with the same name are all kept."""

from __future__ import annotations

import signal
from pathlib import Path

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

import ifcopenshell.api as api  # noqa: E402

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from speckleifc.property_extraction import extract_properties  # noqa: E402

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "bundle"
    / "fixtures"
    / ("cube_with_distribution_system.ifc")
)
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"
IMPORT_LIMIT_SECONDS = 60


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _import_with_limit(job: ImportJob) -> None:
    def _expired(signum: int, frame: object) -> None:
        raise TimeoutError("IFC import exceeded the time limit")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.alarm(IMPORT_LIMIT_SECONDS)
    try:
        job.run()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _file():
    return open_ifc(str(FIXTURE))


def _add_pset(f, product, name: str, properties: dict[str, object]):
    pset = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name=name,
        HasProperties=[
            f.create_entity(
                "IfcPropertySingleValue",
                Name=prop_name,
                NominalValue=f.create_entity("IfcLabel", str(value)),
            )
            for prop_name, value in properties.items()
        ],
    )
    if product.is_a("IfcTypeObject"):
        existing = list(product.HasPropertySets or [])
        existing.append(pset)
        product.HasPropertySets = existing
    else:
        f.create_entity(
            "IfcRelDefinesByProperties",
            GlobalId=ifcopenshell.guid.new(),
            RelatedObjects=[product],
            RelatingPropertyDefinition=pset,
        )
    return pset


def test_the_last_occurrence_set_keeps_the_bare_name_and_the_earlier_one_is_numbered():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Cut", {"A": "1"})
    _add_pset(f, cube, "Cut", {"B": "2"})

    sets = extract_properties(cube)["Property Sets"]

    assert sets["Cut"] == {"B": "2"}
    assert sets["Cut (2)"] == {"A": "1"}
    assert "A" not in sets["Cut"]


def test_three_occurrence_sets_of_one_name_keep_the_last_and_number_the_earlier_two():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Cut", {"V": "1"})
    _add_pset(f, cube, "Cut", {"V": "2"})
    _add_pset(f, cube, "Cut", {"V": "3"})

    sets = extract_properties(cube)["Property Sets"]

    assert sets["Cut"] == {"V": "3"}
    assert sets["Cut (2)"] == {"V": "1"}
    assert sets["Cut (3)"] == {"V": "2"}


def test_numbers_already_in_use_are_skipped_for_every_duplicate():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    for name, value in (
        ("Cut", "1"),
        ("Cut (3)", "real"),
        ("Cut", "2"),
        ("Cut", "3"),
        ("Cut", "last"),
    ):
        _add_pset(f, cube, name, {"A": value})

    sets = extract_properties(cube)["Property Sets"]

    assert {name: props["A"] for name, props in sets.items()} == {
        "Cut": "last",
        "Cut (2)": "1",
        "Cut (3)": "real",
        "Cut (4)": "2",
        "Cut (5)": "3",
    }


def test_a_real_numbered_name_is_not_taken_by_a_duplicate():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Cut", {"A": "1"})
    _add_pset(f, cube, "Cut", {"B": "2"})
    _add_pset(f, cube, "Cut", {"C": "3"})
    _add_pset(f, cube, "Cut (2)", {"D": "4"})

    sets = extract_properties(cube)["Property Sets"]

    assert sets["Cut"] == {"C": "3"}
    assert sets["Cut (2)"] == {"D": "4"}
    assert sets["Cut (3)"] == {"A": "1"}
    assert sets["Cut (4)"] == {"B": "2"}


def test_a_repeated_name_that_already_has_a_suffix_gets_the_suffix_on_the_full_name():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Cut (2)", {"A": "1"})
    _add_pset(f, cube, "Cut (2)", {"B": "2"})

    sets = extract_properties(cube)["Property Sets"]

    assert sets["Cut (2)"] == {"B": "2"}
    assert sets["Cut (2) (2)"] == {"A": "1"}


def test_the_last_type_set_keeps_the_bare_name_and_the_earlier_one_is_numbered():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    kind = api.run("root.create_entity", f, ifc_class="IfcBuildingElementProxyType")
    api.run("type.assign_type", f, related_objects=[cube], relating_type=kind)
    _add_pset(f, kind, "Cut", {"A": "1"})
    _add_pset(f, kind, "Cut", {"B": "2"})

    sets = extract_properties(cube)["Element Type Property Sets"]

    assert sets["Cut"] == {"B": "2"}
    assert sets["Cut (2)"] == {"A": "1"}


def test_an_empty_last_type_set_keeps_the_bare_name():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    kind = api.run("root.create_entity", f, ifc_class="IfcBuildingElementProxyType")
    api.run("type.assign_type", f, related_objects=[cube], relating_type=kind)
    _add_pset(f, kind, "Cut", {"A": "1"})
    empty = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name="Cut",
        HasProperties=[],
    )
    kind.HasPropertySets = list(kind.HasPropertySets or []) + [empty]

    sets = extract_properties(cube)["Element Type Property Sets"]

    assert sets["Cut"] == {}
    assert sets["Cut (2)"] == {"A": "1"}


def test_an_empty_occurrence_set_reserves_no_name():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Cut", {"A": "1"})
    _add_pset(f, cube, "Cut", {"B": "2"})
    empty = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name="Cut (2)",
        HasProperties=[],
    )
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[cube],
        RelatingPropertyDefinition=empty,
    )

    sets = extract_properties(cube)["Property Sets"]

    assert sets["Cut"] == {"B": "2"}
    assert sets["Cut (2)"] == {"A": "1"}


def test_the_same_occurrence_set_related_twice_is_kept_once():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    pset = _add_pset(f, cube, "Cut", {"A": "1"})
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[cube],
        RelatingPropertyDefinition=pset,
    )

    sets = extract_properties(cube)["Property Sets"]

    assert sets == {"Cut": {"A": "1"}}


@pytest.mark.parametrize("on_type", [False, True])
def test_a_set_that_is_related_again_counts_where_it_stands_last(on_type):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    if on_type:
        kind = api.run("root.create_entity", f, ifc_class="IfcBuildingElementProxyType")
        api.run("type.assign_type", f, related_objects=[cube], relating_type=kind)
        first = _add_pset(f, kind, "Cut", {"A": "1"})
        _add_pset(f, kind, "Cut", {"B": "2"})
        kind.HasPropertySets = [*kind.HasPropertySets, first]
    else:
        first = _add_pset(f, cube, "Cut", {"A": "1"})
        _add_pset(f, cube, "Cut", {"B": "2"})
        f.create_entity(
            "IfcRelDefinesByProperties",
            GlobalId=ifcopenshell.guid.new(),
            RelatedObjects=[cube],
            RelatingPropertyDefinition=first,
        )

    group = "Element Type Property Sets" if on_type else "Property Sets"
    sets = extract_properties(cube)[group]

    assert sets["Cut"] == {"A": "1"}
    assert sets["Cut (2)"] == {"B": "2"}


def test_an_unnamed_set_keeps_the_none_key():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    pset = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name=None,
        HasProperties=[
            f.create_entity(
                "IfcPropertySingleValue",
                Name="A",
                NominalValue=f.create_entity("IfcLabel", "1"),
            )
        ],
    )
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[cube],
        RelatingPropertyDefinition=pset,
    )

    sets = extract_properties(cube)["Property Sets"]

    assert sets[None] == {"A": "1"}
    assert "None (2)" not in sets


def test_the_same_name_on_an_occurrence_and_its_type_stay_in_separate_dicts():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    kind = api.run("root.create_entity", f, ifc_class="IfcBuildingElementProxyType")
    api.run("type.assign_type", f, related_objects=[cube], relating_type=kind)
    _add_pset(f, cube, "Cut", {"A": "1"})
    _add_pset(f, kind, "Cut", {"B": "2"})

    properties = extract_properties(cube)

    assert properties["Property Sets"]["Cut"] == {"A": "1"}
    assert properties["Element Type Property Sets"]["Cut"] == {"B": "2"}
    assert "Cut (2)" not in properties["Property Sets"]
    assert "Cut (2)" not in properties["Element Type Property Sets"]


def test_an_empty_occurrence_set_does_not_take_the_bare_name():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    empty = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name="Cut",
        HasProperties=[],
    )
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[cube],
        RelatingPropertyDefinition=empty,
    )
    _add_pset(f, cube, "Cut", {"A": "1"})

    sets = extract_properties(cube)["Property Sets"]

    assert sets["Cut"] == {"A": "1"}
    assert "Cut (2)" not in sets


def test_a_second_extract_gives_the_same_set_names_and_values():
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Cut", {"A": "1"})
    _add_pset(f, cube, "Cut", {"B": "2"})

    first = extract_properties(cube)["Property Sets"]
    second = extract_properties(f.by_guid(CUBE_GUID))["Property Sets"]

    assert first == second
    assert first["Cut"] == {"B": "2"}
    assert first["Cut (2)"] == {"A": "1"}


def test_the_bundle_keeps_both_sets_under_the_bare_and_numbered_names(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Cut", {"A": "1"})
    _add_pset(f, cube, "Cut", {"B": "2"})

    _import_with_limit(ImportJob(f, str(tmp_path), "dups", _NoProgress()))

    rows = dict(
        duckdb.execute(
            f"""
            SELECT p.path, e.value_string
            FROM '{tmp_path}/dups.eav.eav.parquet' e
            JOIN '{tmp_path}/dups.eav.paths.parquet' p USING (path_index)
            WHERE p.path LIKE 'properties.Property Sets.Cut%'
            """
        ).fetchall()
    )
    assert rows["properties.Property Sets.Cut.B"] == "2"
    assert rows["properties.Property Sets.Cut (2).A"] == "1"
    assert "properties.Property Sets.Cut.A" not in rows
