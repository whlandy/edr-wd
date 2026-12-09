"""Exercise actual AXWindows acquisition, not a replacement _ax_windows."""
import ctypes
import pytest
from target.automation.macos_instance_events import MacOSAXObserverSource

pytestmark = pytest.mark.unit

@pytest.mark.parametrize('mode', ['success','count_error','copy_error','copy_exception','null'])
def test_attribute_and_failed_array_ownership(mode):
    releases = []
    class CF:
        def CFStringCreateWithCString(self, *args): return 99
        def CFRelease(self, ref): releases.append(getattr(ref,'value',ref))
        def CFArrayGetCount(self, ref):
            if mode == 'count_error': raise RuntimeError('array unreadable')
            return 0
    class AS:
        def AXUIElementCopyAttributeValue(self, app, attribute, out):
            assert attribute == 99
            if mode == 'copy_exception': raise RuntimeError('AX failed')
            if mode == 'copy_error': return -1
            if mode != 'null':
                ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = 1234
            return 0
    source = MacOSAXObserverSource(app_pids_provider=lambda:[1])
    source._cf,source._as = CF(),AS()
    windows,rc = source._ax_windows(1)
    assert releases.count(99) == 1
    if mode == 'success':
        assert rc == 0
        assert 1234 not in releases
        source._release_window_array(windows)
        assert releases.count(1234) == 1
    else:
        assert rc != 0 and windows == []
        assert releases.count(1234) == (1 if mode == 'count_error' else 0)
