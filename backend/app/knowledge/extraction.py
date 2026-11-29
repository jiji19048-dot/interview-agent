"""Compatibility entry point for the evidence-backed extraction pipeline."""

from .discovery import KnowledgeDiscoveryService

KnowledgeExtractionService = KnowledgeDiscoveryService

__all__ = ['KnowledgeDiscoveryService', 'KnowledgeExtractionService']
