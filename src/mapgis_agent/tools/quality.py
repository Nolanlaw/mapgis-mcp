"""Saved-file audits, placement, previews, FDR and ABI probes."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..transport.primitives import bridge_error


class AuditSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    file: str
    expected_sha256: Annotated[str, Field(pattern='^[a-f0-9]{64}$')]
    role: str | None = None


def _audit(root, files, reference_crs, before_files, legend_items, slib_path, options):
    from ..drc import run_drc_audit
    values = dict(options or {})
    for name, value in (('before_files', before_files), ('legend_items', legend_items), ('slib_path', slib_path)):
        if value is not None:
            if name in values:
                raise bridge_error('INVALID_TOOL_ARGUMENTS: audit option was supplied twice')
            values[name] = value
    if {'root', 'enforce_frames', 'files', 'reference_crs'}.intersection(values):
        raise bridge_error('INVALID_TOOL_ARGUMENTS: reserved audit options')
    return run_drc_audit(files, reference_crs, root=root, enforce_frames=True, **values)


def register(runtime, tool):
    root = runtime.root

    @tool
    def mapgis_audit_check(files: Annotated[list[AuditSource], Field(min_length=1, max_length=32)],
                           reference_crs: str | None = None, before_files: list[AuditSource] | None = None,
                           legend_items: list[dict] | None = None, slib_path: str | None = None,
                           options: dict | None = None) -> dict:
        return _audit(root, files, reference_crs, before_files, legend_items, slib_path, options)

    def output_path(output):
        path = (root / output).resolve()
        if not any(path.is_relative_to(root / member) for member in ('work', 'deliverables')):
            raise bridge_error('Writes require a project-owned destination')
        return path

    @tool
    def mapgis_place_labels(file: str, expected_sha256: str,
                            solver: Literal['greedy_local', 'simulated_annealing'] = 'greedy_local',
                            options: dict | None = None) -> dict:
        from ..label_placement import place_labels
        return place_labels(file, expected_sha256, solver=solver, **(options or {}))

    @tool
    def mapgis_render_preview(files: list[AuditSource], output_png: str, options: dict | None = None) -> dict:
        from ..visual_preview import render_diff_heatmap, render_overview
        values = dict(options or {})
        destination = output_path(output_png)
        if 'compare_png' in values:
            pair = values.pop('compare_png')
            if (files or values or not isinstance(pair, list) or len(pair) != 2
                    or any(not isinstance(path, str) for path in pair)):
                raise bridge_error('INVALID_TOOL_ARGUMENTS: pass two PNG names and no vector inputs for comparison')
            before, after = map(output_path, pair)
            absolute = output_path(destination.with_name(destination.stem + '-absolute.png'))
            if destination.exists() or absolute.exists():
                raise bridge_error('OUTPUT_CONFLICT')
            return render_diff_heatmap(before, after, destination)
        return render_overview([item.model_dump() for item in files], destination, **values)

    @tool
    def mapgis_export_fdr(output_zip: str, options: dict | None = None) -> dict:
        from ..fdr import export_fdr_bundle
        return export_fdr_bundle(root, output_path(output_zip), **(options or {}))

    @tool
    def mapgis_probe_abi(install_dir: str | None = None) -> dict:
        import json
        from ..abi_profiles import probe_installation
        if install_dir is None and (config := root / 'config.local.json').is_file():
            install_dir = json.loads(config.read_text(encoding='utf8')).get('mapgis_installation')
        return probe_installation(install_dir)
