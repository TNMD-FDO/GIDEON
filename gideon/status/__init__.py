"""The read-only terminal front door for GIDEON's box status.

Status presents needs attention, waiting on you, at a glance, and on the build
box the developer block. A styled terminal draws them as panels. Status exits 0
when no active page needs attention, 1 when one does, and 2 when it cannot check.
This package imports only the standard library, ``yaml``, and ``gideon`` and
performs no writes.
"""
