"""Domain operations composed by PlatformStore.

Each mixin uses the owning store's connections, locks and transaction helpers.
Never instantiate a mixin or start an independent store from a domain method.
"""
