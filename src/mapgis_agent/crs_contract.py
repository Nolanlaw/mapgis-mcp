"""Compatibility exports for the hash-bound native CRS contract."""
from .io.crs_sidecar import (
    NATIVE_HEADER, SCHEMA_VERSION, _check_native_header, _details, _parameter, _zone,
    make_crs_sidecar, read_crs_sidecar, rebuild_crs_sidecar_for_output,
    resolve_effective_crs, sidecar_path, validate_declared_crs_compatibility, write_crs_sidecar,
)
