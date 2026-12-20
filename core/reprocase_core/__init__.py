"""reprocase_core — execution analysis engine.

Layers, bottom up:

* ``models``          normalized entities, contracts, reconstructed graph
* ``storage``         persistence protocol + SQLite implementation + JSONL ingest
* ``reconstruction``  flat records -> execution graph and timeline
* ``detection``       deterministic failure rules
* ``diagnosis``       evidence-backed root-cause ranking
* ``replay``          controlled reproduction
* ``regression``      failure -> approved test -> verification
"""

__version__ = "0.2.0"
