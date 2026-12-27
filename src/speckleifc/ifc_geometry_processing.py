import logging
import multiprocessing
from typing import cast

import ifcopenshell.geom
from ifcopenshell import SchemaError, file, ifcopenshell_wrapper, open, sqlite
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.geom import iterator, settings
from ifcopenshell.ifcopenshell_wrapper import TriangulationElement

from specklepy.logging.exceptions import SpeckleException

logger = logging.getLogger(__name__)

GEOMETRY_LIBRARY = "hybrid-opencascade-cgal"  # First OCC then fallback to CGAL


def _create_iterator_settings() -> settings:
    ifc_settings = settings()
    # triangles for now, speckle does support n-gons, but may be less performant
    ifc_settings.set("triangulation-type", ifcopenshell_wrapper.TRIANGLE_MESH)
    # no need to weld verts
    ifc_settings.set("weld-vertices", False)
    #
    ifc_settings.set("use-world-coords", False)
    ifc_settings.set("permissive-shape-reuse", True)

    # Tiny performance improvement,
    ifc_settings.set("no-wire-intersection-check", True)
    # Rendermaterials inherit the material names instead of type + unique id
    ifc_settings.set("use-material-names", True)

    # IfcOpenshell defaults to 0.001mm here, which leads to very dense meshes.
    # lowering the mesh quality a bit here leads to meshes
    # that are still much higher quality than webifc

    # We still need to experiment with the affect on memory usage
    # It may be desirable to lower this further, and increase the angular deflection
    # to compensate. This would allow large meshes to be lower quality,
    # while keeping small meshes relatively similar.
    ifc_settings.set("mesher-linear-deflection", 0.2)

    return ifc_settings


def open_ifc(file_path: str) -> file:
    try:
        ifc_file = open(file_path)
    except SchemaError:
        raise
    except FileNotFoundError:
        raise
    except Exception as ex:
        raise SpeckleException("File could not be opened as an IFC file") from ex

    if isinstance(ifc_file, file):
        # schema_identifier, not schema: `schema` collapses IFC4X3, IFC4X3_TC1 and
        # IFC4X3_ADD2 into one family, which ifcopenshell 0.9 no longer all supports.
        logger.info(
            "Opened IFC file with schema %s",
            ifc_file.schema_identifier,
            extra={"ifc.schema_identifier": ifc_file.schema_identifier},
        )
        return ifc_file
    else:
        raise SpeckleException(f"file at {file_path} is not a compatible ifc file type")


# RepresentationType values that carry 3D shape (IFC2x3 + IFC4 vocabularies).
# Curve-only types (Curve2D, GeometricCurveSet, Annotation2D, ...) are deliberately
# absent: they never yield a solid and must not steer context selection.
_3D_REPRESENTATION_TYPES = frozenset(
    t.lower()
    for t in (
        "SweptSolid",
        "AdvancedSweptSolid",
        "Brep",
        "AdvancedBrep",
        "CSG",
        "Clipping",
        "SurfaceModel",
        "SolidModel",
        "Tessellation",
        "MappedRepresentation",
        "SectionedSpine",
    )
)

# What IfcOpenShell's own default picks (mapping.cpp,
# addRepresentationsFromDefaultContexts): top-level contexts of these types, plus
# their sub-contexts.
_DEFAULT_CONTEXT_TYPES = frozenset(("model", "design", "model view", "detail view"))


def all_contexts(ifc_file: file) -> list[int]:
    return [
        context.id()
        for context in ifc_file.by_type("IfcGeometricRepresentationContext")
    ]


def model_contexts(ifc_file: file) -> list[int]:
    """Ids of the Model-family contexts and their sub-contexts."""
    ids: set[int] = set()
    for context in ifc_file.by_type("IfcGeometricRepresentationContext", False):
        context_type = (context.ContextType or "").lower()
        if context_type in _DEFAULT_CONTEXT_TYPES:
            ids.add(context.id())
            for sub in context.HasSubContexts or ():
                ids.add(sub.id())
    return sorted(ids)


def contexts_for_3d_representations(ifc_file: file) -> list[int]:
    """Context ids IfcOpenShell should read: its own default choice, widened with every
    context a 3D shape representation actually points at.

    IfcOpenShell selects representations context-first. With the default settings it
    keeps the Model-family contexts (+ sub-contexts) and only falls back to "all
    contexts" when those hold *nothing*. Some exporters (ICPrefab/iTConcrete precast
    files, ENG-9524) attach every Body representation to a *Plan* context; one stray
    FootPrint curve in a Model sub-context then defeats the fallback and the whole file
    reads as empty. Building the id set from the representations themselves makes the
    selection evidence-based while staying a strict superset of the default, so nothing
    the default converts is lost.
    """
    ids = set(model_contexts(ifc_file))
    for rep in ifc_file.by_type("IfcShapeRepresentation"):
        is_3d = (rep.RepresentationType or "").lower() in _3D_REPRESENTATION_TYPES
        if is_3d and rep.ContextOfItems is not None:
            ids.add(rep.ContextOfItems.id())
    return sorted(ids)


def create_geometry_iterator(
    ifc_file: file | sqlite, context_ids: list[int] | None = None
) -> iterator:
    ifc_settings = _create_iterator_settings()
    if context_ids:
        ifc_settings.set("context-ids", context_ids)
    # An opening's void is cut from its host's geometry regardless of this filter;
    # the opening's own solid is never something we want to display.
    exclude: list[str] | list[entity_instance] = ["IfcOpeningElement"]
    # ENG-12391: the iterator waits forever on a product without a GlobalId. It takes
    # classes or instances, not both.
    without_guid = [p for p in ifc_file.by_type("IfcProduct") if p.GlobalId is None]
    if without_guid:
        exclude = [*ifc_file.by_type("IfcOpeningElement"), *without_guid]
    return iterator(
        ifc_settings,
        ifc_file,
        multiprocessing.cpu_count(),
        exclude=exclude,
        geometry_library=GEOMETRY_LIBRARY,  # type: ignore
    )


def create_curve_iterator(
    ifc_file: file, products: list[entity_instance], context_ids: list[int] | None
) -> iterator:
    ifc_settings = _create_iterator_settings()
    ifc_settings.set("dimensionality", ifcopenshell_wrapper.CURVES)
    ifc_settings.set("weld-vertices", True)
    if context_ids:
        ifc_settings.set("context-ids", context_ids)
    return iterator(
        ifc_settings,
        ifc_file,
        multiprocessing.cpu_count(),
        include=products,
        geometry_library=GEOMETRY_LIBRARY,  # type: ignore
    )


def product_has_solid_representation(product: entity_instance) -> bool:
    """True when a representation is a solid, including a mapped solid source.

    Axis and FootPrint of such a product stay hidden even when the Body fails
    to convert (ENG-12412).
    """
    representation = getattr(product, "Representation", None)
    if representation is None:
        return False
    return any(
        _representation_is_solid(rep) for rep in representation.Representations or ()
    )


def _representation_is_solid(representation: entity_instance) -> bool:
    rtype = (representation.RepresentationType or "").lower()
    if rtype == "mappedrepresentation":
        for item in representation.Items or ():
            if not item.is_a("IfcMappedItem"):
                continue
            source = item.MappingSource
            mapped = getattr(source, "MappedRepresentation", None) if source else None
            if mapped is not None and _representation_is_solid(mapped):
                return True
        return False
    return rtype in _3D_REPRESENTATION_TYPES


def refused_curve_representations(
    product: entity_instance, yielded: set[int], context_ids: list[int]
) -> list[entity_instance]:
    """The representations of a curve product that the CURVES iterator left out.

    ``yielded`` holds the ids of the representations it did shape. It refuses a
    whole representation, without an error, when that holds a full IfcCircle or an
    untrimmed IfcLine (ENG-12412), and still yields the product's others.
    """
    return [
        representation
        for representation in product.Representation.Representations or ()
        if representation.ContextOfItems is not None
        and representation.ContextOfItems.id() in context_ids
        and not {representation.id(), *_mapped_representation_ids(representation)}
        & yielded
    ]


def _mapped_representation_ids(representation: entity_instance) -> set[int]:
    """What the iterator can name a mapped representation after."""
    sources = [
        item.MappingSource
        for item in representation.Items or ()
        if item.is_a("IfcMappedItem")
    ]
    return {
        source.MappedRepresentation.id()
        for source in sources
        if source is not None and source.MappedRepresentation is not None
    }


def create_curve_shape(
    product: entity_instance, representation: entity_instance
) -> TriangulationElement:
    """Default mesher shape for a representation the CURVES iterator refuses.

    Weld vertices so ``curves_to_speckle`` can join the edges.
    """
    ifc_settings = _create_iterator_settings()
    ifc_settings.set("weld-vertices", True)
    return cast(
        TriangulationElement,
        ifcopenshell.geom.create_shape(ifc_settings, product, representation),
    )
