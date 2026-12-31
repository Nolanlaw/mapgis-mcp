"""Bundle guards for native layers whose CRS may live in a companion file."""

from ..foundation import file_sha256
from ..io.crs_sidecar import (
    rebuild_crs_sidecar_for_output,
    sidecar_path,
    write_crs_sidecar,
)


def companion_guard(snapshot):
    path = str(sidecar_path(snapshot.path))
    if snapshot.sidecar_sha256 is None:
        return {"file": path, "must_be_absent": True}
    return {"file": path, "sha256": snapshot.sidecar_sha256}


def preserve_frame(snapshot, target):
    """Bind the original CRS to a new attribute-only branch."""
    contract = snapshot.crs_contract
    if contract is not None:
        output = rebuild_crs_sidecar_for_output(contract, target, file_sha256(target))
        write_crs_sidecar(target, output)
