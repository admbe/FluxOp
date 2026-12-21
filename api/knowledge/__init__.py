"""Flux knowledge service: typed, evidenced relationships over the estate.

A logical knowledge graph stored relationally (assessment/knowledge-graph-spec.md).
Source systems stay authoritative; this package projects their relationships
into versioned assertions with provenance, and answers bounded questions about
them. It never computes money itself: cost context comes from the existing
governed services (avd_cost, costs_current) keyed by the entity ids it selects.

Feature-flagged by FLUX_KNOWLEDGE_ENABLED. Nothing here runs unless it is on.
"""
