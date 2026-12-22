import pytest


@pytest.fixture(scope='session')
def app():
    # Keep one application alive until every Qt test and all worker threads end.
    # Delete widgets on the Qt thread before interpreter shutdown; allowing Python
    # cycle collection to do this after QApplication teardown aborts on Windows.
    import gc
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    application = QApplication.instance() or QApplication([])
    yield application
    for widget in application.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    application.processEvents()
    gc.collect()
    import shiboken6
    shiboken6.delete(application)

@pytest.fixture(autouse=True)
def no_unmocked_external_http(monkeypatch):
    """Tests may use MockTransport or real loopback peers, never public TLS."""
    import httpx
    original = httpx.AsyncHTTPTransport.handle_async_request
    async def handle(transport, request):
        if request.url.host not in ('127.0.0.1', 'localhost', '::1'):
            raise AssertionError(f'Unmocked external HTTP request: {request.url.host}')
        return await original(transport, request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)


@pytest.fixture(scope='session', autouse=True)
def math_service_peer():
    """Every companion test reaches Math only through the real Math service."""
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import math_service_peer as peer
    try:
        peer.ensure()
    except __import__('unittest').SkipTest:
        pass  # Math-dependent tests then fail with MathUnavailable, never skip.
