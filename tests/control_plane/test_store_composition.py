"""Check that domain extraction preserves a single public store interface."""

import unittest

from deploy.web import control_plane
from deploy.web.control_plane import errors, store


class StoreCompositionTests(unittest.TestCase):
    def test_store_and_error_exports_keep_their_identity(self):
        self.assertIs(control_plane.PlatformStore, store.PlatformStore)
        self.assertIs(control_plane.StoreError, errors.StoreError)
        self.assertIs(store.StoreError, errors.StoreError)

    def test_store_domains_do_not_silently_override_one_another(self):
        owners = {}
        for domain in store.PlatformStore.__mro__:
            for name, value in vars(domain).items():
                if name.startswith("__") or not (
                    callable(value) or isinstance(value, (classmethod, property))
                ):
                    continue
                previous = owners.setdefault(name, domain)
                self.assertIs(
                    previous, domain, f"{name} is defined by both {previous.__name__} and {domain.__name__}"
                )
