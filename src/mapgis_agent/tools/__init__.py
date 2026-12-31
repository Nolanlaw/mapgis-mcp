"""Typed MapGIS handlers. Each module is imported only on family registration."""


def require_opencv():
    from ..registry.schemas import HAS_OPENCV
    if not HAS_OPENCV:
        from ..transport.primitives import bridge_error
        raise bridge_error('PROVIDER_UNAVAILABLE: this operation requires OpenCV from the full or scan-cv profile')
