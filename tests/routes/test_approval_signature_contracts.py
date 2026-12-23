"""Bind approval-route kwargs against the real service signatures.

Admission route tests historically mocked ``approve_join_request``
with an unconstrained ``AsyncMock``, so a route could pass ``note=``
while the service rejected that keyword. These checks call
``inspect.signature(...).bind`` on the real methods the routes use.
"""

from __future__ import annotations

import inspect

from acn.services.agent_service import AgentService
from acn.services.subnet_service import SubnetService


def test_approve_join_request_accepts_route_kwargs() -> None:
    inspect.signature(SubnetService.approve_join_request).bind(
        None,
        "subnet-1",
        "rq-1",
        owner_id="agent-owner",
        note="welcome aboard",
    )


def test_reject_join_request_accepts_route_kwargs() -> None:
    inspect.signature(SubnetService.reject_join_request).bind(
        None,
        "subnet-1",
        "rq-1",
        owner_id="agent-owner",
        note="not a fit",
    )


def test_agent_service_exposes_find_by_owner() -> None:
    inspect.signature(AgentService.find_by_owner).bind(None, "user-alice")
