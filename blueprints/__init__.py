"""Feature blueprints for the SpaManager HTTP application."""

from .customers import CUSTOMER_BLUEPRINT
from .hot_tubs import HOT_TUB_BLUEPRINT
from .visits import VISIT_BLUEPRINT

__all__ = (
    "CUSTOMER_BLUEPRINT",
    "HOT_TUB_BLUEPRINT",
    "VISIT_BLUEPRINT",
)
