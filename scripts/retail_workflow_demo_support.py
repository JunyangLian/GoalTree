"""Backward-compatible import for the packaged offline demo fixture."""
from kernel.retail_demo_fixture import RetailDemoClient

RetailWorkflowDemoClient = RetailDemoClient

__all__ = ['RetailDemoClient', 'RetailWorkflowDemoClient']
