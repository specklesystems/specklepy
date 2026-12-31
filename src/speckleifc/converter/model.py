"""Model-scoped placement + CRS rows (``eav.model``) from IFC georeferencing.

Mirrors the C# Revit producer's modelPlacement contract (ENG-9099): transforms map
the stored internal frame → the named datum's space, emitted whether or not anything
was baked into geometry. speckleifc never rebases coordinates, so ``default`` is
``internalOrigin`` (identity) and ``appliedToGeometry`` is false; the IFC map
conversion, when present, rides as the ``mapConversion`` option.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection, Mapping
from typing import Any

import numpy as np
from ifcopenshell import entity_instance, file
from ifcopenshell.util import geolocation
from ifcopenshell.util.unit import (
    calculate_unit_scale,
    get_prefix_multiplier,
    get_project_unit,
)

from speckleifc.converter.items import product_placement
from specklepy.bundle.builder import BundleBuilder, BundleLevel

logger = logging.getLogger(__name__)

IDENTITY = (
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
)  # fmt: skip

_CRS_UNIT_NAMES = {
    "M": "m",
    "METRE": "m",
    "METER": "m",
    "MILLIMETRE": "mm",
    "MILLIMETER": "mm",
    "CENTIMETRE": "cm",
    "CENTIMETER": "cm",
    "FT": "ft",
    "FOOT": "ft",
    "FEET": "ft",
    "INCH": "in",
    "US SURVEY FOOT": "US survey foot",
    "US SURVEY FEET": "US survey foot",
}

_CRS_UNIT_METRES = {
    "m": 1.0,
    "mm": 0.001,
    "cm": 0.01,
    "ft": 0.3048,
    "in": 0.0254,
    "US survey foot": 1200 / 3937,
}


def emit_source_unit(ifc_file: file, builder: BundleBuilder) -> None:
    """Geometry is stored in metres, but elevations and lengths keep the source's
    numbers, which only this unit explains (ENG-12457)."""
    try:
        # Of several units, which IFC forbids, the cache has the one of the geometry.
        unit = get_project_unit(ifc_file, "LENGTHUNIT", use_cache=True)
        name, metres = _name_and_size(unit) if unit else (None, None)
    except Exception:
        logger.warning("Failed to read the length unit", exc_info=True)
        return
    if name is not None:
        builder.add_model_property("sourceFile.units", name)
    elif metres is not None:
        builder.add_model_property("sourceFile.metresPerUnit", metres, "m")
    else:
        logger.warning("The file has no known length unit")


def emit_placed_elevations(
    storeys_of: Mapping[
        entity_instance | None, list[tuple[entity_instance, BundleLevel]]
    ],
    builder: BundleBuilder,
) -> None:
    """``ifc.level.{K}.placedElevation``: the height of a storey in the stored geometry,
    in metres. The elevation of its level is measured from the building, wherever that
    stands, and in the unit of the file (ENG-12650).

    A reader joins K to ``nodes.id`` and uses the value as it is: nothing to add or to
    convert. Without a row the height is unknown, as in imports from before ENG-12650,
    and a reader has only the elevation.
    """
    for building, storeys in storeys_of.items():
        heights = {
            level.k: height
            for storey, level in storeys
            if (height := _placed_height(storey)) is not None
        }
        elevations = [
            level.fields.elevation
            for storey, level in storeys
            if level.k in heights and storey.Elevation is not None
        ]
        if _all_equal(heights.values()) and (
            not _all_equal(elevations)
            or (
                not _all_equal([0.0, *elevations])
                and not _is_offset(max(heights.values()), elevations[0], building)
            )
        ):
            # Storeys that were never placed: their elevations are the better source.
            logger.warning(
                "The %d storeys of %s are all placed at one height, which their "
                "elevations contradict",
                len(heights),
                "no building" if building is None else f"#{building.id()}",
            )
            continue
        for k, height in heights.items():
            builder.add_model_property(f"ifc.level.{k}.placedElevation", height, "m")


def _is_offset(
    height: float, elevation: float, building: entity_instance | None
) -> bool:
    """Whether a storey stands above or below its building, as its elevation says.

    Not when the height of the building is unknown: without a row a storey is read as
    before ENG-12650."""
    base = None if building is None else _placed_height(building)
    if base is None or _all_equal([base, height]):
        return False
    return (height > base) == (elevation > 0)


def _placed_height(product: entity_instance) -> float | None:
    if product.ObjectPlacement is None:
        logger.warning("%s #%d has no placement", product.is_a(), product.id())
        return None
    try:
        return product_placement(product)[11]
    except Exception:
        logger.warning(
            "Failed to read the placement of %s #%d",
            product.is_a(),
            product.id(),
            exc_info=True,
        )
        return None


def _all_equal(numbers: Collection[float]) -> bool:
    # Only for the noise of floats: elevations are in the unit of the file here, and a
    # building that is taken for unplaced by mistake is read as before ENG-12650.
    return not numbers or max(numbers) - min(numbers) <= 0.001


def emit_georeferencing(ifc_file: file, builder: BundleBuilder) -> None:
    options: dict[str, tuple[float, ...]] = {"internalOrigin": IDENTITY}
    map_transform = _map_conversion_transform(ifc_file)
    if map_transform is not None:
        options["mapConversion"] = map_transform
    builder.add_model_placement("internalOrigin", IDENTITY, "m", False, options=options)
    if map_transform is not None:
        # Models imported before ENG-12407 have a transform without the source's scale.
        # This row tells them apart, so it is written for a scale of 1 too.
        builder.add_model_property(
            "modelPlacement.options.mapConversion.scale",
            float(geolocation.get_helmert_transformation_parameters(ifc_file).scale),
        )
    _emit_crs(ifc_file, builder)
    _emit_true_north(ifc_file, builder)
    _emit_site_anchor(ifc_file, builder)
    _warn_on_non_identity_wcs(ifc_file)


def _map_conversion_transform(ifc_file: file) -> tuple[float, ...] | None:
    try:
        parameters = geolocation.get_helmert_transformation_parameters(ifc_file)
        if parameters is None:
            return None
        # local (project units) → map units; stored coordinates are metres, so
        # pre-scale metres → project units.
        local_to_map = geolocation.auto_local2global(
            ifc_file, np.eye(4), should_return_in_map_units=True
        )
        local_to_map[:3, :3] = _linear_part(ifc_file, parameters)
        unit_scale = calculate_unit_scale(ifc_file)  # project length unit → metres
        metres_to_local = np.diag([1.0 / unit_scale] * 3 + [1.0])
        return tuple(float(v) for v in (local_to_map @ metres_to_local).flatten())
    except Exception:
        logger.warning("Failed to derive the IFC map conversion", exc_info=True)
        return None


def _linear_part(
    ifc_file: file, parameters: geolocation.HelmertTransformation
) -> np.ndarray:
    """Rotation and scale from project units to map units. ``auto_local2global``
    normalizes the axes of its result, which drops the scale (ENG-12407)."""
    theta = math.atan2(parameters.xao, parameters.xaa)
    rotation = np.array(
        [
            [math.cos(theta), -math.sin(theta), 0.0],
            [math.sin(theta), math.cos(theta), 0.0],
            [0.0, 0.0, 1.0],
        ]
    )
    factors = np.array([parameters.factor_x, parameters.factor_y, parameters.factor_z])
    linear = rotation @ np.diag(parameters.scale * factors)
    wcs = geolocation.get_wcs(ifc_file)
    return linear if wcs is None else linear @ np.linalg.inv(wcs)[:3, :3]


def _emit_crs(ifc_file: file, builder: BundleBuilder) -> None:
    try:
        crs: dict[str, Any] | None = geolocation.get_crs(ifc_file)
    except Exception:
        logger.warning("Failed to read the projected CRS", exc_info=True)
        return
    if not crs:
        return
    name = crs.get("Name")
    if name:
        builder.add_model_property("crs.horizontal.nativeCode", str(name))
        authority, _, code = str(name).partition(":")
        if code:
            builder.add_model_property("crs.horizontal.authority", authority)
            builder.add_model_property("crs.horizontal.code", code)
    description = crs.get("Description")
    if description:
        builder.add_model_property("crs.horizontal.definition", str(description))
    # Coordinates of an IfcGeographicCRS are angles, and it has no MapUnit.
    if ifc_file.schema == "IFC2X3" or "MapUnit" in crs:
        _emit_crs_units(ifc_file, crs.get("MapUnit"), builder)


def _emit_crs_units(ifc_file: file, map_unit: Any, builder: BundleBuilder) -> None:
    try:
        # IFC reads coordinates without a MapUnit in the project's length unit.
        unit = map_unit
        if unit is None or unit == "":
            # Coordinates in the project's unit leave only a grid factor, close to 1.
            parameters = geolocation.get_helmert_transformation_parameters(ifc_file)
            scale = parameters.scale * parameters.factor_x if parameters else 1.0
            if not 0.95 < scale < 1.05:
                logger.warning(
                    "The projected CRS has no unit, and with a map scale of %s it may "
                    "not be the project's",
                    scale,
                )
                return
            unit = get_project_unit(ifc_file, "LENGTHUNIT")
        if isinstance(unit, str):
            # IFC2X3 has a property with the name of the unit. IFC's foot is 0.3048 m.
            metres = None
            units = _crs_unit_of_name(unit)
        else:
            units, metres = _name_and_size(unit)
    except Exception:
        logger.warning("Failed to read the unit of the projected CRS", exc_info=True)
        return
    if units is not None:
        builder.add_model_property("crs.units", units)
    elif metres is not None:
        builder.add_model_property("crs.metresPerUnit", metres, "m")
    else:
        logger.warning("The projected CRS has an unknown unit: %s", unit)


def _name_and_size(unit: entity_instance) -> tuple[str | None, float | None]:
    metres = _metres_per_unit(unit)
    name = None if metres is None else _crs_unit_of_size(metres)
    # Some files round the size of a survey foot to that of the other foot.
    if name == "ft" and _crs_unit_of_name(unit.Name or "") == "US survey foot":
        name = "US survey foot"
    return name, metres


def _metres_per_unit(unit: entity_instance) -> float | None:
    metres = 1.0
    for _ in range(5):  # a malformed unit can be defined by itself
        if unit.is_a("IfcSIUnit"):
            metres *= get_prefix_multiplier(unit.Prefix)
            return metres if unit.Name == "METRE" and metres > 0 else None
        if not unit.is_a("IfcConversionBasedUnit"):
            return None
        metres *= unit.ConversionFactor.ValueComponent.wrappedValue
        unit = unit.ConversionFactor.UnitComponent
    return None


def _crs_unit_of_name(name: str) -> str | None:
    key = name.strip().upper().replace("_", " ")
    return _CRS_UNIT_NAMES.get(key) or _CRS_UNIT_NAMES.get(key.removesuffix("S"))


def _crs_unit_of_size(metres: float) -> str | None:
    """Goes by size, as files give the name FOOT to the US survey foot too. The two
    differ by 2e-6, so the tolerance takes a size that is rounded to six decimals."""
    name, size = min(_CRS_UNIT_METRES.items(), key=lambda u: abs(u[1] - metres))
    return name if math.isclose(size, metres, rel_tol=1.5e-6) else None


def _emit_true_north(ifc_file: file, builder: BundleBuilder) -> None:
    # get_true_north returns 0 both for "absent" and a genuine 0° — only emit when a
    # TrueNorth direction is authored.
    try:
        contexts = ifc_file.by_type(
            "IfcGeometricRepresentationContext", include_subtypes=False
        )
        if not any(getattr(c, "TrueNorth", None) for c in contexts):
            return
        degrees = geolocation.get_true_north(ifc_file)
    except Exception:
        logger.warning("Failed to read TrueNorth", exc_info=True)
        return
    builder.add_model_property(
        "projectLocation.trueNorthAngle", math.radians(degrees), "rad"
    )


def _emit_site_anchor(ifc_file: file, builder: BundleBuilder) -> None:
    try:
        sites = ifc_file.by_type("IfcSite")
    except Exception:
        return
    if not sites:
        return
    site = sites[0]
    latitude = _dms_to_decimal(getattr(site, "RefLatitude", None))
    longitude = _dms_to_decimal(getattr(site, "RefLongitude", None))
    if latitude is None or longitude is None:
        return
    builder.add_model_property("geolocation.anchor.latitude", latitude, "deg")
    builder.add_model_property("geolocation.anchor.longitude", longitude, "deg")
    elevation = getattr(site, "RefElevation", None)
    if elevation is not None:
        try:
            builder.add_model_property(
                "geolocation.anchor.elevation",
                float(elevation) * calculate_unit_scale(ifc_file),
                "m",
            )
        except Exception:
            logger.warning("Failed to convert RefElevation", exc_info=True)
    builder.add_model_property("geolocation.anchor.source", "ifcSite")


def _dms_to_decimal(dms: Any) -> float | None:
    if not dms:
        return None
    try:
        return geolocation.dms2dd(*list(dms)[:4])
    except Exception:
        logger.warning("Failed to convert site lat/long %s", dms, exc_info=True)
        return None


def _warn_on_non_identity_wcs(ifc_file: file) -> None:
    try:
        wcs = geolocation.get_wcs(ifc_file)
    except Exception:
        return
    if wcs is not None and not np.allclose(wcs, np.eye(4)):
        # the geometry iterator does not apply the context WCS; stored coordinates
        # are neither local nor WCS-based for such files
        logger.warning(
            "IFC WorldCoordinateSystem is not identity; stored coordinates do not "
            "include it"
        )
