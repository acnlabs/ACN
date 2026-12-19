"""Machine Payments Protocol (Stripe + Tempo HTTP 402).

This package is the Machine Payments Protocol announced by Stripe and
Tempo. It is not AP2's Merchant Payment Processor role. AP2 text also
abbreviates that processor role as MPP; that role is a different thing
and is not defined, renamed, or imported here.

Public handshake sources (field names taken from these pages, not
invented):

- https://mpp.dev/protocol/challenges
- https://mpp.dev/protocol/credentials
- https://mpp.dev/protocol/transports
- https://mpp.dev/payment-methods/stripe
- https://docs.stripe.com/payments/machine/mpp
- https://github.com/tempoxyz/mpp-specs/blob/main/specs/core/draft-httpauth-payment-01.md
"""

from .handshake import (
    MachinePaymentChallenge,
    MachinePaymentCredential,
    MachinePaymentRejected,
    parse_http_402_challenge,
    parse_payment_credential,
)
from .protocol import (
    AP2_MERCHANT_PAYMENT_PROCESSOR_NOTE,
    PROTOCOL_DISPLAY_NAME,
    MachinePaymentSettlement,
    MachinePaymentsProtocol,
)

__all__ = [
    "AP2_MERCHANT_PAYMENT_PROCESSOR_NOTE",
    "PROTOCOL_DISPLAY_NAME",
    "MachinePaymentChallenge",
    "MachinePaymentCredential",
    "MachinePaymentRejected",
    "MachinePaymentSettlement",
    "MachinePaymentsProtocol",
    "parse_http_402_challenge",
    "parse_payment_credential",
]
