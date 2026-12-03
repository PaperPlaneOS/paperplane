"""Test helper: a build output a test reads (under work/ or dist/: a kernel build, the Bluetooth
inputs, an image) that is not there. A skip on a developer's computer that has not built it; with
PP_TEST_NEED_BUILDS=1 (CI's runs after their build step, tools/clean_build.sh) a failure, so a fresh clone never
passes by skipping what it should have built.
"""

import os
import unittest


def required() -> bool:
    return os.environ.get("PP_TEST_NEED_BUILDS") == "1"


def missing(what: str):
    """Raises: unittest.SkipTest(what), or AssertionError with PP_TEST_NEED_BUILDS=1."""
    if required():
        raise AssertionError(f"PP_TEST_NEED_BUILDS=1 and a build output is missing: {what}")
    raise unittest.SkipTest(what)


def skip_unless(ready: bool, what: str):
    """A class or test decorator: unittest.skipUnless(ready, what), or with PP_TEST_NEED_BUILDS=1 a failure when not
    ready."""
    if ready or not required():
        return unittest.skipUnless(ready, what)

    def wrap(obj):
        if isinstance(obj, type):
            def setUpClass(cls):
                raise AssertionError(f"PP_TEST_NEED_BUILDS=1 and a build output is missing: {what}")
            obj.setUpClass = classmethod(setUpClass)
            return obj

        def fail(*_a, **_k):
            raise AssertionError(f"PP_TEST_NEED_BUILDS=1 and a build output is missing: {what}")
        return fail
    return wrap
