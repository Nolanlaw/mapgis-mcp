"""Plan quality gates are evaluated from the sealed report, including on replay."""
import json

from ..foundation import BridgeError
from .models import AUDIT_OPS


class AuditFailed(BridgeError):
    def __init__(self, node_id, summary):
        self.summary = summary
        super().__init__(f"PLAN_AUDIT_FAILED: {node_id} reported {summary['error_count']} error(s) "
                         f"among {summary['violation_count']} violation(s)")


def audit_summary(node, outputs, store):
    if node.op not in AUDIT_OPS or 'report' not in outputs:
        return None
    # Old cache entries predate the gate. Never trust an unverified summary from state.json.
    report = json.loads(store.read_bytes(outputs['report']['sha256']))
    summary = report.get('summary') if isinstance(report, dict) else None
    if not isinstance(summary, dict) or 'passed' not in summary:
        # Custom executors can publish ordinary reports without a DRC verdict.
        return None
    violations = report.get('violations', [])
    total = summary.get('total_violations', summary.get('violation_count', len(violations)))
    errors = summary.get('error_count')
    if errors is None:
        errors = sum(row.get('severity') == 'ERROR' for row in violations)
    result = {'passed': summary['passed'], 'error_count': errors, 'violation_count': total}
    if result['passed'] is False and node.params.get('allow_audit_failure') is not True:
        raise AuditFailed(node.id, result)
    return result
