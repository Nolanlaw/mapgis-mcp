"""Saved-file append entry points used by the native workspace and recovery."""
from .native_business.append import append_inputs as append_inputs, finish_native_append, prepare_append
from .native_business.reconcile_helpers import recover_native


def prepare_native_append(bridge,file,expected_sha256,record_ids,template,request_id,target):
    return prepare_append(bridge, file, expected_sha256, record_ids, template, request_id, target,
                          finish=finish_native_append)


def reconcile_native_append(bridge,request_id):
    return recover_native(bridge, request_id, finish_native_append,
                          'no native copy was replayed', guard_failed=False)
