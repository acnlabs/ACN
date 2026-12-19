"""UCP (Google retail discovery and after-sales). Human-in-the-loop.

This package is the Universal Commerce Protocol. It is not AP2 and it
is not ACP. AP2 symbols are not renamed here. Production checkout
keeps the customer inside Google Pay. The human completes payment in
Google Pay / the wallet. Discovery alone is not payment success.

Public sources for field names (not invented as Google's spec):

- https://ucp.dev/latest/specification/overview/
- https://ucp.dev/specification/shopping/catalog/
- https://ucp.dev/latest/specification/shopping/checkout/
- https://ucp.dev/latest/specification/shopping/order/
- https://developers.google.com/merchant/ucp/guides/checkout/native
- https://support.google.com/merchants/answer/16837055

No prior Google Pay client was found in this repository.
"""

from .discovery import (
    UcpAfterSales,
    UcpCheckout,
    UcpDiscovery,
    UcpRejected,
    parse_after_sales,
    parse_checkout,
    parse_discovery,
)
from .protocol import (
    PROTOCOL_DISPLAY_NAME,
    SETTLEMENT_DESTINATION,
    UcpProtocol,
    UcpSettlement,
)

__all__ = [
    "PROTOCOL_DISPLAY_NAME",
    "SETTLEMENT_DESTINATION",
    "UcpAfterSales",
    "UcpCheckout",
    "UcpDiscovery",
    "UcpProtocol",
    "UcpRejected",
    "UcpSettlement",
    "parse_after_sales",
    "parse_checkout",
    "parse_discovery",
]
