import logging
import math
from typing import Any, Tuple

from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.util.element import get_type
from ifcopenshell.util.unit import (
    get_full_unit_name,
    get_measure_unit_type,
    get_project_unit,
)

logger = logging.getLogger(__name__)

UNIT_MAPPING = {
    "IfcQuantityLength": "LENGTHUNIT",
    "IfcQuantityArea": "AREAUNIT",
    "IfcQuantityVolume": "VOLUMEUNIT",
    "IfcQuantityCount": None,  # Count quantities have no units
    "IfcQuantityWeight": "MASSUNIT",
    "IfcQuantityTime": "TIMEUNIT",
}


class ExportHints:
    """IFC types and dotted set names, keyed by the eav path flatten writes.

    One type per property path: a later value of another type takes the first one.
    """

    def __init__(self) -> None:
        self._types: dict[str, str] = {}
        self._mixed: set[str] = set()
        self._set_names: dict[str, str] = {}

    def note_single(self, path: str, ifc_type: str) -> None:
        first = self._types.get(path)
        if first is None:
            self._types[path] = ifc_type
        elif first != ifc_type:
            self._mixed.add(path)

    def note_set(self, set_path: str, name: object) -> None:
        if isinstance(name, str) and "." in name:
            self._set_names[set_path] = name

    def write_value_types(self, builder: object) -> None:
        add = builder.add_model_property
        for path, ifc_type in self._types.items():
            add(f"ifc.valueType.{path}", ifc_type)
        if self._mixed:
            logger.info(
                "%d properties have a later value of another IFC type",
                len(self._mixed),
            )

    def write_set_names(self, builder: object) -> None:
        add = builder.add_model_property
        for set_path, name in self._set_names.items():
            add(f"ifc.setName.{set_path}", name)


def extract_properties(
    element: entity_instance,
    property_units: bool = False,
    hints: ExportHints | None = None,
) -> dict[str, object]:
    """With ``property_units``, a number that has a unit is ``{name, value, units}``."""
    kept_types: dict[str, dict[object, dict[str, str]]] = {}
    (psets, qtos) = _get_ifc_object_properties(
        element, property_units, kept_types if hints is not None else None
    )

    properties: dict[str, object] = {
        "Attributes": _get_attributes(element),
        "Property Sets": psets,
    }

    if qtos:
        properties["Quantities"] = qtos

    ifc_type = get_type(element)
    if ifc_type is not None:
        properties["Element Type Property Sets"] = _get_ifc_element_type_properties(
            ifc_type,
            property_units,
            kept_types if hints is not None else None,
        )
        properties["Element Type Attributes"] = _get_attributes(
            ifc_type,
        )

    if hints is not None:
        _note_kept_hints(hints, properties, kept_types)

    # FEA-716: `IfcRelAssociatesMaterial`/`IfcRelAssociatesClassification` are data
    # associations (IfcRelAssociates*), not property sets, so _get_ifc_object_properties
    # (which only walks IfcRelDefinesByProperties) never sees them — hence Bram's "IFC
    # Material"/"Classification Uniformat" going missing. Surfaced here as ordinary
    # top-level properties, named and shaped to match what Revit's own IFC import
    # already calls them and how it groups their fields ("IFC Material" > Name (Color
    # when it has one); "Classification <system>" > Classification, Name, Reference) —
    # the exact grouped layout from the customer's screenshot, each a sub-dict rather
    # than one flattened string, consistent with how `Quantities` groups
    # `Qto_*BaseQuantities` fields instead of flattening those too. So a model
    # round-tripped through Revit and one round-tripped straight through this importer
    # read the same on this data, and it doesn't need a bespoke bundle-spec
    # relationship: the OBJECT_HAS_MATERIAL/NODE_HAS_MATERIAL edges other producers
    # (AutoCAD/SketchUp via the managed pipeline) already use are placement-painting
    # appearance with defined fill precedence over geometry — a different concept from
    # this data-level assignment, and Revit's own producer doesn't use them for its
    # data material either.
    material_name = extract_material_name(element)
    if material_name:
        properties["IFC Material"] = {"Name": material_name}

    for system_name, value in _get_classifications(element, ifc_type).items():
        properties[f"Classification {system_name}"] = value

    return properties


def extract_material_name(element: entity_instance) -> str | None:
    """The element's IFC data-material assignment (``IfcRelAssociatesMaterial``),
    as a single display name — FEA-716. This is distinct from render/visual
    material (``IfcSurfaceStyle`` → ``MaterialManager``/``HAS_MATERIAL``): it's the
    "IFC Material" parameter authoring tools show (e.g. Revit), sourced from the
    material *data* relationship, not geometry styling. Occurrence-level
    association wins; falls back to the element type's when the occurrence carries
    none, matching how psets/qtos already prefer the occurrence.
    """
    name = _material_name_from_associations(element)
    if name is not None:
        return name
    ifc_type = get_type(element)
    if ifc_type is not None:
        return _material_name_from_associations(ifc_type)
    return None


def _material_name_from_associations(element: entity_instance) -> str | None:
    for rel in getattr(element, "HasAssociations", None) or []:
        if not rel.is_a("IfcRelAssociatesMaterial"):
            continue
        name = _material_select_name(rel.RelatingMaterial)
        if name:
            return name
    return None


def _material_select_name(material: entity_instance | None) -> str | None:
    """Resolve any ``IfcMaterialSelect`` variant to a single display name. Layered
    and constituent materials (walls, slabs, ...) commonly carry more than one
    constituent material; those are joined so nothing is silently dropped, mirroring
    how Revit surfaces a compound structure's "IFC Material" as one delimited value.
    """
    if material is None:
        return None

    if material.is_a("IfcMaterial"):
        return material.Name or None

    if material.is_a("IfcMaterialList"):
        names = [m.Name for m in material.Materials or [] if m.Name]
        return _join_names(names)

    if material.is_a("IfcMaterialConstituentSet"):
        names = [
            c.Material.Name
            for c in material.MaterialConstituents or []
            if c.Material is not None and c.Material.Name
        ]
        return _join_names(names)

    if material.is_a("IfcMaterialLayerSetUsage"):
        return _material_select_name(material.ForLayerSet)

    if material.is_a("IfcMaterialLayerSet"):
        names = [
            layer.Material.Name
            for layer in material.MaterialLayers or []
            if layer.Material is not None and layer.Material.Name
        ]
        return _join_names(names)

    if material.is_a("IfcMaterialProfileSetUsage"):
        return _material_select_name(material.ForProfileSet)

    if material.is_a("IfcMaterialProfileSet"):
        names = [
            profile.Material.Name
            for profile in material.MaterialProfiles or []
            if profile.Material is not None and profile.Material.Name
        ]
        return _join_names(names)

    return None


def _join_names(names: list[str]) -> str | None:
    # de-dupe while preserving order — a uniform layer set otherwise repeats itself
    seen: dict[str, None] = dict.fromkeys(names)
    return "; ".join(seen) or None


def _get_classifications(
    element: entity_instance, ifc_type: entity_instance | None
) -> dict[str, dict[str, str]]:
    """``IfcRelAssociatesClassification`` → ``{system name: {Classification, Name,
    Reference}}``, e.g. "Classification Uniformat" → ``{"Classification":
    "Uniformat", "Name": "Roof Construction", "Reference": "B1020"}`` (FEA-716) — a
    sub-dict per system, grouped and labelled the way Revit's own IFC import already
    shows it, rather than one flattened string. Occurrence associations win over the
    type's, per system, matching how psets/qtos already prefer the occurrence.

    Kept as a property rather than a bundle relationship: the bundle spec's node/rel
    catalogue has no CLASSIFICATION node kind today (only
    MATERIAL/COLOR/LEVEL/CONTAINER), so there's no relationship primitive to model
    this on — adding one is a spec-level change (ADR territory), out of scope here.
    """
    result: dict[str, dict[str, str]] = {}
    if ifc_type is not None:
        result.update(_classifications_from_associations(ifc_type))
    result.update(_classifications_from_associations(element))
    return result


def _classifications_from_associations(
    element: entity_instance,
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for rel in getattr(element, "HasAssociations", None) or []:
        if not rel.is_a("IfcRelAssociatesClassification"):
            continue
        entry = _classification_entry(rel.RelatingClassification)
        if entry is not None:
            system_name, value = entry
            result[system_name] = value
    return result


def _classification_entry(
    reference: entity_instance | None,
) -> tuple[str, dict[str, str]] | None:
    if reference is None:
        return None

    if reference.is_a("IfcClassificationReference"):
        source = getattr(reference, "ReferencedSource", None)
        system_name = str(
            (getattr(source, "Name", None) if source else None)
            or (reference.Name or "Classification")
        )
        identification = getattr(reference, "Identification", None) or getattr(
            reference, "ItemReference", None
        )
        value: dict[str, str] = {"Classification": system_name}
        if reference.Name:
            value["Name"] = str(reference.Name)
        if identification:
            value["Reference"] = str(identification)
        return (system_name, value) if len(value) > 1 else None

    if reference.is_a("IfcClassification"):
        if not reference.Name:
            return None
        name = str(reference.Name)
        return (name, {"Classification": name})

    return None


def _get_attributes(element: entity_instance) -> dict[str, object]:
    return element.get_info(True, False, scalar_only=True)


def _numbered_property_sets(
    entries: list[tuple[str | None, Any]],
) -> dict[str | None, Any]:
    """Keep every named set. The last set of a name keeps that name, as last-wins did.
    Earlier sets of the same name get `` (2)``, `` (3)``, … on the full original
    name, skipping names already reserved or assigned (ENG-12341).
    """
    unnamed = [props for name, props in entries if name is None]
    named = [(name, props) for name, props in entries if name is not None]

    last_index: dict[str, int] = {}
    for index, (name, _) in enumerate(named):
        last_index[name] = index

    assigned: list[str | None] = [None] * len(named)
    used: set[str] = set()
    for name, index in last_index.items():
        assigned[index] = name
        used.add(name)

    next_suffix: dict[str, int] = {}
    for index, (name, _) in enumerate(named):
        if assigned[index] is not None:
            continue
        suffix = next_suffix.get(name, 2)
        candidate = f"{name} ({suffix})"
        while candidate in used:
            suffix += 1
            candidate = f"{name} ({suffix})"
        assigned[index] = candidate
        used.add(candidate)
        next_suffix[name] = suffix + 1

    result: dict[str | None, Any] = {
        assigned[index]: named[index][1] for index in range(len(named))
    }
    if unnamed:
        result[None] = unnamed[-1]
    return result


def _split_types(
    entries: list[tuple[str | None, tuple[dict[str, Any], dict[str, str]]]],
    group: str,
    kept_types: dict[str, dict[object, dict[str, str]]] | None,
) -> dict[str, object]:
    """The numbered sets; their types go to ``kept_types`` under the same names."""
    numbered = _numbered_property_sets(entries)
    if kept_types is not None:
        kept_types[group] = {name: types for name, (_, types) in numbered.items()}
    return {name: properties for name, (properties, _) in numbered.items()}


def _get_ifc_element_type_properties(
    element: entity_instance,
    property_units: bool,
    kept_types: dict[str, dict[object, dict[str, str]]] | None = None,
) -> dict[str, object]:
    entries: dict[int, tuple[str | None, tuple[dict[str, Any], dict[str, str]]]] = {}
    for definition in element.HasPropertySets or []:
        if not definition.is_a("IfcPropertySet"):
            continue

        types: dict[str, str] = {}
        properties = _get_properties(definition.HasProperties, property_units, types)
        # A set that is related twice counts where it stands last, as last-wins did.
        entries.pop(definition.id(), None)
        entries[definition.id()] = (definition.Name, (properties, types))
    return _split_types(
        list(entries.values()), "Element Type Property Sets", kept_types
    )


def _get_ifc_object_properties(
    element: entity_instance,
    property_units: bool,
    kept_types: dict[str, dict[object, dict[str, str]]] | None = None,
) -> Tuple[dict[str, object], dict[str, object]]:
    pset_entries: dict[
        int, tuple[str | None, tuple[dict[str, Any], dict[str, str]]]
    ] = {}
    qtos: dict[str, object] = {}

    for rel in getattr(element, "IsDefinedBy", []):
        if not rel.is_a("IfcRelDefinesByProperties"):
            continue

        definition: entity_instance | None = rel.RelatingPropertyDefinition
        if not definition:
            continue

        try:
            if definition.is_a("IfcPropertySet"):
                types: dict[str, str] = {}
                properties = _get_properties(
                    definition.HasProperties, property_units, types
                )

                if properties:
                    pset_entries.pop(definition.id(), None)
                    pset_entries[definition.id()] = (
                        definition.Name,
                        (properties, types),
                    )

            elif definition.is_a("IfcElementQuantity"):
                quantities_data = _get_quantities(definition.Quantities, element)
                if not quantities_data:
                    continue
                quantities_data["id"] = definition.id()
                qtos[definition.Name] = quantities_data

        except (KeyError, AttributeError):
            # If entity access fails, skip this quantity set
            print(f"Skipping {definition}")
            continue

    return (
        _split_types(list(pset_entries.values()), "Property Sets", kept_types),
        qtos,
    )


def _note_kept_hints(
    hints: ExportHints,
    properties: dict[str, object],
    kept_types: dict[str, dict[object, dict[str, str]]],
) -> None:
    for group in ("Property Sets", "Element Type Property Sets"):
        sets = properties.get(group)
        if not isinstance(sets, dict):
            continue
        types_by_set = kept_types.get(group, {})
        for set_name in sets:
            set_path = f"properties.{group}.{set_name}"
            hints.note_set(set_path, set_name)
            for prop_name, ifc_type in types_by_set.get(set_name, {}).items():
                hints.note_single(f"{set_path}.{prop_name}", ifc_type)
    quantities = properties.get("Quantities")
    if isinstance(quantities, dict):
        for set_name in quantities:
            hints.note_set(f"properties.Quantities.{set_name}", set_name)


def _get_properties(
    properties: entity_instance,
    property_units: bool,
    types: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    There already exists a canonical way to get properties
    `ifcopenshell.util.element.get_properties` but it's very verbose
    and we don't want to bloat our selves with supporting complex property types

    This is a slimmed down version, only supporting a couple of property types
    """
    result: dict[str, Any] = {}

    for prop in properties:
        name = prop.Name
        if prop.is_a("IfcPropertySingleValue"):
            val = prop.NominalValue
            if val is not None:
                value = val.wrappedValue if hasattr(val, "wrappedValue") else val
                units = _get_property_units(prop, value) if property_units else None
                result[name] = (
                    {"name": name, "value": value, "units": units} if units else value
                )
                if types is not None and hasattr(val, "is_a"):
                    types[name] = val.is_a()
        elif prop.is_a("IfcPropertyListValue"):
            values = getattr(prop, "ListValues", None)
            if values:
                result[name] = _one_or_many(name, prop, values, property_units)
                if types is not None:
                    types.pop(name, None)
        elif prop.is_a("IfcPropertyEnumeratedValue"):
            values = getattr(prop, "EnumerationValues", None)
            if values:
                result[name] = _one_or_many(name, prop, values, property_units)
                if types is not None:
                    types.pop(name, None)

        # elif prop.is_a("IfcPropertyTableValue"):
        #     properties[name] = #not sure if we want to support these...

    # The bundle reads a dict of both `name` and `value` as one value with its unit, and
    # would drop a `value` that is such a dict itself.
    if "name" in result and isinstance(result.get("value"), dict):
        result["value"] = result["value"]["value"]
    return result


def _one_or_many(
    name: str, prop: entity_instance, values: Any, property_units: bool
) -> Any:
    unwrapped = [v.wrappedValue if hasattr(v, "wrappedValue") else v for v in values]
    # ENG-12521: the bundle skips a list, so one chosen value is stored as that value.
    if len(unwrapped) != 1:
        return unwrapped
    value = unwrapped[0]
    units = _get_property_units(prop, value, values[0]) if property_units else None
    return {"name": name, "value": value, "units": units} if units else value


def _get_property_units(
    prop: entity_instance, value: Any, measure: Any = None
) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return _read_property_units(prop, measure)
    except (AttributeError, LookupError, RuntimeError, TypeError):
        # Whatever a malformed file holds in place of a unit must not cost the value.
        return None


def _read_property_units(prop: entity_instance, measure: Any = None) -> str | None:
    """The unit of a single value: its own, else the project's for its measure type."""
    if measure is None:
        unit = prop.Unit
        nominal = prop.NominalValue
    else:
        # ENG-12521: a list has Unit; an enumerated value has it on the enumeration.
        try:
            unit = prop.Unit
        except AttributeError:
            unit = None
        if unit is None:
            reference = getattr(prop, "EnumerationReference", None)
            unit = getattr(reference, "Unit", None) if reference is not None else None
        nominal = measure
    if unit is None:
        unit_type = get_measure_unit_type(nominal.is_a())
        # IfcNumericMeasure is a plain number, which ifcopenshell calls USERDEFINED.
        if unit_type in (None, "USERDEFINED"):
            return None
        unit = get_project_unit(prop.file, unit_type, use_cache=True)

    # Other than an IfcNamedUnit, a derived unit or a currency has no name in IFC4. The
    # project's unit would be a wrong one here.
    if unit is None or not unit.is_a("IfcNamedUnit") or not unit.Name:
        return None
    # An IfcContextDependentUnit has a name of the file's own, whose case can matter.
    if unit.is_a("IfcContextDependentUnit"):
        return unit.Name if isinstance(unit.Name, str) else None
    return _format_unit_name(unit)


def _format_unit_name(unit: entity_instance) -> str:
    return get_full_unit_name(unit).replace("_", " ").title()


def _get_quantities(
    quantities: list[entity_instance], element: entity_instance
) -> dict[str, Any]:
    """Extract quantity values from IfcPhysicalQuantity entities."""
    results: dict[str, Any] = {}
    for quantity in quantities or []:
        quantity_name = quantity.Name

        if quantity.is_a("IfcPhysicalSimpleQuantity"):
            # Get the quantity value (3rd attribute for simple quantities)
            value = getattr(quantity, quantity.attribute_name(3))
            unit_info = _get_unit_info(element, quantity)

            # Server does not consider `NaN` valid json
            if math.isnan(value):
                value = None

            if unit_info:
                # Create structured quantity object with units
                results[quantity_name] = {
                    "name": quantity_name,
                    "value": value,
                    **unit_info,
                }
            else:
                # No unit info available, keep as simple value with name
                results[quantity_name] = {"name": quantity_name, "value": value}

        elif quantity.is_a("IfcPhysicalComplexQuantity"):
            # Handle complex quantities
            data = {
                k: v
                for k, v in quantity.get_info().items()
                if v is not None and k != "Name"
            }
            data["properties"] = _get_quantities(quantity.HasQuantities, element)
            del data["HasQuantities"]
            results[quantity_name] = data
    return results


def _get_unit_info(
    element: entity_instance, quantity: entity_instance
) -> dict[str, str]:
    """Get unit information for a quantity."""
    # Early return for count quantities - they don't have units
    quantity_type = quantity.is_a()
    if quantity_type == "IfcQuantityCount":
        return {}

    unit = getattr(quantity, "Unit", None)
    # IfcDerivedUnit has no Name; fall back to the project unit for those
    if unit and getattr(unit, "Name", None):
        # Quantity has its own unit
        return {"units": _format_unit_name(unit)}

    else:
        # Fall back to project unit based on quantity type
        unit_type = UNIT_MAPPING.get(quantity_type)
        if not unit_type:
            return {}

        # Get the project unit for this unit type
        project_unit = get_project_unit(element.file, unit_type, use_cache=True)
        if not project_unit:
            return {}

        return {"units": _format_unit_name(project_unit)}
