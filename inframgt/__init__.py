"""InfraMGT: lightweight, read-only, self-hosted AI infrastructure monitoring.

Standard library only. Physical compute nodes (collectors) and logical
inference endpoints (engine APIs) are separate target types; every numeric
telemetry path carries a provenance quality of "measured", "estimated" or
"unavailable".
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
