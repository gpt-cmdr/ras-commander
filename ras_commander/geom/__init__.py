"""
Geometry Subpackage - HEC-RAS geometry file operations

This subpackage provides comprehensive functionality for reading and modifying
HEC-RAS plain text geometry files (.g##). It handles 1D cross sections, 2D flow
areas, storage areas, connections, inline structures, bridges, and culverts.

Classes:
    GeomParser - Utility functions for parsing geometry files
    GeomPreprocessor - Geometry preprocessor file operations
    GeomLandCover - 2D Manning's n land cover operations
    GeomCrossSection - 1D cross section operations
    GeomStorage - Storage area operations
    GeomProjection - Model geometry reprojection operations
    GeomLateral - Lateral structures and SA/2D connections
    GeomInlineWeir - Inline weir operations
    GeomBridge - Bridge operations
    GeomCulvert - Culvert operations
    GeomHtabUtils - HTAB parameter calculation utilities
    GeomHtab - Unified HTAB optimization for all geometry elements
    GeomMetadata - Efficient geometry element count extraction
    GeomNetwork - 1D reach and junction authoring
    GeomPump - Plain-text pump station operations
    GeomMeshEngine - 2D mesh generation: native HEC-RAS (default) or experimental fast-mesh

Example:
    >>> from ras_commander import GeomCrossSection, GeomBridge
    >>>
    >>> # Get cross section data
    >>> xs_df = GeomCrossSection.get_cross_sections("model.g01")
    >>>
    >>> # Get bridge deck geometry
    >>> deck_df = GeomBridge.get_deck("model.g01", "River", "Reach", "1000")
    >>>
    >>> # Calculate optimal HTAB parameters
    >>> from ras_commander.geom import GeomHtabUtils
    >>> params = GeomHtabUtils.calculate_optimal_xs_htab(
    ...     invert=580.0, max_wse=605.0, safety_factor=1.3
    ... )
    >>>
    >>> # One-call optimization of ALL HTAB from results
    >>> from ras_commander.geom import GeomHtab
    >>> result = GeomHtab.optimize_all_htab_from_results(
    ...     "model.g01", "model.p01.hdf"
    ... )
    >>> print(f"Optimized {result['xs_modified']} XS, {result['structures_modified']} structures")
"""

from .GeomParser import GeomParser
from .GeomPreprocessor import GeomPreprocessor
from ._rust_preprocess import (
    ExperimentalWarning,
    RustPreprocessError,
    RustPreprocessNotFoundError,
    RustPreprocessRefusedError,
    RustEngineInfo,
    RustPreprocessResult,
    RustDatasetComparison,
    RustEquivalenceReport,
)
from .GeomLandCover import GeomLandCover
from .GeomCrossSection import (
    CrossSectionBankStations,
    CrossSectionBuildInput,
    CrossSectionBuildResult,
    CrossSectionManningsN,
    CrossSectionReachLengths,
    GeomCrossSection,
)
from .ManningsFromLandCover import ManningsFromLandCover
from .GeomStorage import GeomStorage
from .GeomProjection import GeomProjection
from .GeomLateral import GeomLateral
from .GeomInlineWeir import GeomInlineWeir
from .GeomBridge import GeomBridge
from .GeomCulvert import GeomCulvert
from .GeomCulvertGIS import GeomCulvertGIS
from .GeomHtabUtils import GeomHtabUtils
from .GeomHtab import GeomHtab
from .GeomMetadata import GeomMetadata
from .GeomNetwork import GeomNetwork
from .GeomReferenceFeatures import GeomReferenceFeatures
from .GeomBcLines import GeomBcLines
from .GeomMesh import GeomMesh
from .GeomMeshRepair import GeomMeshRepair
from .GeomMeshEngine import (
    ExperimentalEngineWarning,
    FastMeshEngineError,
    FastMeshNotFoundError,
    GeomMeshEngine,
    MeshBuildResult,
)
from ._seed_repair import ComputationPointRepairPlan
from .GeomPipeNetwork import GeomPipeNetwork
from .GeomPump import GeomPump
from .GeomMeshDataclasses import (
    BCConflict,
    BCFixResult,
    DomainContainmentResult,
    DomainContainmentViolation,
    GridAnchor,
    MeshResult,
    MeshCellSubsetPlan,
    MeshSeedRepairResult,
)

__all__ = [
    'GeomParser',
    'GeomPreprocessor',
    'ExperimentalWarning',
    'RustPreprocessError',
    'RustPreprocessNotFoundError',
    'RustPreprocessRefusedError',
    'RustEngineInfo',
    'RustPreprocessResult',
    'RustDatasetComparison',
    'RustEquivalenceReport',
    'GeomLandCover',
    'ManningsFromLandCover',
    'GeomCrossSection',
    'CrossSectionBankStations',
    'CrossSectionBuildInput',
    'CrossSectionBuildResult',
    'CrossSectionManningsN',
    'CrossSectionReachLengths',
    'GeomStorage',
    'GeomProjection',
    'GeomLateral',
    'GeomInlineWeir',
    'GeomBridge',
    'GeomCulvert',
    'GeomCulvertGIS',
    'GeomHtabUtils',
    'GeomHtab',
    'GeomMetadata',
    'GeomNetwork',
    'GeomReferenceFeatures',
    'GeomBcLines',
    'GeomMesh',
    'GeomMeshRepair',
    'GeomMeshEngine',
    'MeshBuildResult',
    'ExperimentalEngineWarning',
    'FastMeshEngineError',
    'FastMeshNotFoundError',
    'GeomPipeNetwork',
    'GeomPump',
    'MeshResult',
    'MeshCellSubsetPlan',
    'MeshSeedRepairResult',
    'ComputationPointRepairPlan',
    'BCConflict',
    'BCFixResult',
    'DomainContainmentResult',
    'DomainContainmentViolation',
    'GridAnchor',
]
