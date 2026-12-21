"""The server runs as a script, while offline tools also import deploy as a package."""
from tests import ROOT
import importlib
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class SiteImportsTests(unittest.TestCase):
    def test_script_and_package_each_share_dependency_indexes_and_identity_types(self):
        root = ROOT
        with patch.object(sys, "path", [str(root / "deploy"), str(root), *sys.path]):
            for prefix in ("", "deploy."):
                with self.subTest(prefix=prefix):
                    def load(name):
                        return importlib.import_module(prefix + name)

                    desk = load("desk")
                    board = load("web.board")
                    gaps = {"a": {}, "b": {"depends_on": ["a"]}}
                    graph, reverse = board.global_graph_snapshot(
                        board.BoardCache(), {"example": SimpleNamespace(gaps=gaps)},
                    )
                    self.assertIs(desk.reductions._dependency_index(graph, reverse), reverse)
                    self.assertEqual(reverse["a"], ["b"])
                    self.assertIs(load("web.share").reductions, desk.reductions)
                    self.assertIs(load("web.handler_post").reductions, desk.reductions)
                    self.assertIs(load("web.handler_get").model_catalog_payload, desk.model_catalog_payload)
                    auth = load("web.handler_auth")
                    oauth = load("zhihu_oauth")
                    self.assertIs(auth.GithubProofError, desk.github_identity.GithubProofError)
                    self.assertIs(auth.GithubProofError, oauth.GithubProofError)
                    self.assertIs(auth.canonical_handle, desk.canonical_handle)
                    self.assertIs(auth.sponsors, load("web.storage").sponsors)
                    self.assertIs(oauth.sponsors, auth.sponsors)
                    self.assertIs(load("web.community").qr, load("web.share").qr)

                    control = load("web.control_plane")
                    store = load("web.control_plane.store")
                    self.assertIs(control.PlatformStore, store.PlatformStore)
                    for name in ("store", "router", "errors", "routes.request", "persistence.tasks"):
                        self.assertIs(load("web.control_plane." + name).StoreError, control.StoreError)
                    self.assertIs(store.atomic_write_bytes, load("web.control_plane.persistence.vault").atomic_write_bytes)
