"""
LOCKMATE — Output Pipeline Package

Handles sanitized file serialization, independent output security gate,
and contract-compliant report.json and records.jsonl generation.
"""

from .pipeline import OutputPipeline

__all__ = ["OutputPipeline"]
