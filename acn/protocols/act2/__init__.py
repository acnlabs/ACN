"""ACT 2.0 (Alipay / IIFAA) delegated authorization plus Alipay channel.

This package is ACT 2.0. It is not AP2. AP2 symbols are not renamed
here. ACT 2.0 uses payment tokens. The agent never touches the raw
account. L2/L3 authorization within a still-valid grant may charge
unattended only when a signed ACN grant and a valid Alipay-side
authorization both match. L1 instant pay, first bind, missing
signature, and charges that still need user confirmation stay pending.

Public sources for field names (not invented as IIFAA's spec):

- https://www.act-protocol.com/documentation/delegation
- https://www.act-protocol.com/documentation/payment
- https://www.act-protocol.com/documentation/scenarios
- https://github.com/antgroup/ACT/blob/main/docs/specification/scenarios.en.md
- https://aipay.alipay.com/docs/agent-pay/delegation-pay.html
- https://aipay.alipay.com/docs/ai-receive/MACHINE_PAY.md
- https://aipay.alipay.com/wallet-guide

No prior Alipay client was found in this repository.
"""

from .protocol import (
    PROTOCOL_DISPLAY_NAME,
    SETTLEMENT_DESTINATION,
    Act2Protocol,
    Act2Settlement,
)
from .token import Act2Authorization, Act2Rejected, parse_payment_token

__all__ = [
    "PROTOCOL_DISPLAY_NAME",
    "SETTLEMENT_DESTINATION",
    "Act2Authorization",
    "Act2Protocol",
    "Act2Rejected",
    "Act2Settlement",
    "parse_payment_token",
]
