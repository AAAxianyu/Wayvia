"""ADR 017: the agent accepts a carrier route only as its sealed manifest declares it."""

import pytest
from test_topology import probes

from wayvia.adapters.base import AdapterError
from wayvia.agent.models import Action, RouteSpec
from wayvia.agent.planner import build_plan
from wayvia.agent.validation import validate_plan_topology
from wayvia.config import example_config, validate_config
from wayvia.render import ServerRenderer

DEVICES = [{"id": "one", "password": "p" * 32}]
SECRETS = {"carrier-credential": "c" * 32}


def ingress_files(**carrier):
    data = example_config()
    data["carrier"] = {**data["carrier"], "endpoint": "203.0.113.9:443", **carrier}
    return ServerRenderer(validate_config(data)).render("ingress", DEVICES, SECRETS)


def test_a_declared_route_passes_topology_validation():
    files = ingress_files(route_congestion_control="bbr")
    plan = build_plan("ingress", "1", files, "b" * 8, probes=probes())
    validate_plan_topology(plan)
    assert next(a for a in plan.actions if a.kind == "carrier_route").route.destination == (
        "203.0.113.9"
    )


def test_a_route_the_manifest_does_not_declare_is_refused():
    files = ingress_files()
    plan = build_plan("ingress", "1", files, "b" * 8, probes=probes())
    assert next(a for a in plan.actions if a.kind == "carrier_route").route is None
    forged = plan.model_copy(
        update={
            "actions": tuple(
                Action(
                    kind="carrier_route",
                    resource="wayvia_carrier_route",
                    route=RouteSpec(destination="198.51.100.7", congestion_control="bbr"),
                )
                if action.kind == "carrier_route"
                else action
                for action in plan.actions
            )
        }
    ).seal()
    with pytest.raises(AdapterError):
        validate_plan_topology(forged)


def test_a_different_destination_than_the_carrier_is_refused():
    files = ingress_files(route_congestion_control="bbr")
    plan = build_plan("ingress", "1", files, "b" * 8, probes=probes())
    forged = plan.model_copy(
        update={
            "actions": tuple(
                action.model_copy(
                    update={
                        "route": RouteSpec(destination="198.51.100.7", congestion_control="bbr")
                    }
                )
                if action.kind == "carrier_route"
                else action
                for action in plan.actions
            )
        }
    ).seal()
    with pytest.raises(AdapterError):
        validate_plan_topology(forged)
