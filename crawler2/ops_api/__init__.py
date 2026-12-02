# ruff: noqa: E501  (long prose lines in module docstrings and comments)
"""crawler2 operational API (``crawler2-ops``): the supported interface for Control Center operations.

Contract: docs/architecture/operational-api-contract.md. Rules enforced here: fixed endpoints that each map to one
library call (no arbitrary CQL, no arbitrary Redis commands), bearer-token authentication with three scopes, TLS off
loopback, request ids, an audit log line for every mutation, and no secrets in responses or logs.
"""
