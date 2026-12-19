"""ACP (OpenAI + Stripe) checkout tokens. Human-in-the-loop.

This package is the Agentic Commerce Protocol. It is not AP2 and it is
not ACT 2.0. AP2 symbols are not renamed here. The spec is still beta.
The main path requires the human to click Buy and confirm the order,
address, and payment. 3DS may require another authentication step.
A parsed checkout token is not a successful payment.

Public sources for field names (not invented as OpenAI's spec):

- https://www.agenticcommerce.dev/docs/reference/checkout
- https://www.agenticcommerce.dev/docs/concepts/lifecycle
- https://github.com/agentic-commerce-protocol/agentic-commerce-protocol
- https://docs.stripe.com/agentic-commerce/protocols/acp
- https://docs.stripe.com/agentic-commerce/concepts/shared-payment-tokens

Stripe receipt acceptance reuses ``acn.services.stripe_receipt``.
"""

from .checkout import AcpCheckout, AcpRejected, parse_checkout_token
from .protocol import (
    PROTOCOL_DISPLAY_NAME,
    SETTLEMENT_DESTINATION,
    AcpProtocol,
    AcpSettlement,
)

__all__ = [
    "PROTOCOL_DISPLAY_NAME",
    "SETTLEMENT_DESTINATION",
    "AcpCheckout",
    "AcpProtocol",
    "AcpRejected",
    "AcpSettlement",
    "parse_checkout_token",
]
