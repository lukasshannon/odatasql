"""Optional service-specific metadata adapters selected explicitly at capture time."""

from .dataverse import DataverseClient

ADAPTERS = {"dataverse": DataverseClient}
