"""Backward-compatible import for the packaged offline demo fixture."""
from pico.retail_demo_fixture import RetailDemoClient

RetailWorkflowDemoClient = RetailDemoClient

__all__ = ['RetailDemoClient', 'RetailWorkflowDemoClient']
