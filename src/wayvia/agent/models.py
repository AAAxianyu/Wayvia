"""The local privileged protocol is a closed set of frozen structured actions."""

import hashlib
import ipaddress
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

FILES = {
    "ingress.json",
    "bridge.json",
    "carrier.json",
    "exit.json",
    "vpn-client.conf",
    "vpn-server.conf",
    "manifest.json",
}
UNITS = {
    "wayvia-ingress.service",
    "wayvia-bridge.service",
    "wayvia-carrier.service",
    "wayvia-exit.service",
    "wayvia-vpn-client.service",
    "wayvia-vpn-server.service",
}
LAYERS = {"access", "carrier", "vpn", "egress", "dns", "ipv6", "return"}


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ShapingSpec(Frozen):
    """Exit outbound tuning.

    Fixed rates: a guaranteed carrier class below a total under the provider cap
    (ADR 014). No rates: a shared uplink whose capacity moves with other tenants,
    so the exit only paces with ``fq`` and may use BBR to keep its share (ADR 015).
    """

    egress_kbit: int | None = Field(default=None, ge=256, le=10_000_000)
    carrier_kbit: int | None = Field(default=None, ge=128, le=10_000_000)
    carrier_port: int = Field(ge=1, le=65535)
    notsent_lowat: int | None = Field(default=None, ge=16384, le=4194304)
    # Fair queue on the VPN tun just below the carrier rate, so inner flows are
    # scheduled there instead of waiting behind one another inside the carrier.
    tunnel_kbit: int | None = Field(default=None, ge=128, le=10_000_000)
    congestion_control: Literal["bbr"] | None = None

    @model_validator(mode="after")
    def share(self):
        if (self.egress_kbit is None) != (self.carrier_kbit is None):
            raise ValueError("egress and carrier rates go together")
        if self.carrier_kbit is None:
            if self.tunnel_kbit is not None:
                raise ValueError("a tunnel rate needs a carrier share")
            return self
        if self.carrier_kbit >= self.egress_kbit:
            raise ValueError("carrier share must leave exit bandwidth")
        # Inner traffic leaves through the carrier class; a tun rate at or above its
        # guarantee lets the backlog move back into the carrier socket under uploads.
        if self.tunnel_kbit is not None and self.tunnel_kbit >= self.carrier_kbit:
            raise ValueError("tunnel rate must stay below the carrier share")
        return self

    @property
    def rated(self):
        return self.carrier_kbit is not None


class RouteSpec(Frozen):
    """Congestion control for this host's route to one carrier endpoint (ADR 017).

    Host-wide defaults stay untouched: only traffic to this single address is
    affected, and rollback restores whatever route was there before.
    """

    destination: str
    congestion_control: Literal["bbr"]

    @model_validator(mode="after")
    def host_address(self):
        if ipaddress.ip_address(self.destination).version != 4:
            raise ValueError("a carrier route needs one IPv4 address")
        return self


class Action(Frozen):
    kind: Literal[
        "install_config",
        "namespace",
        "veth",
        "guard",
        "service",
        "exit_nat",
        "shaping",
        "carrier_route",
    ]
    resource: str
    content: str | None = None
    operation: Literal["ensure", "restart", "stop"] = "ensure"
    namespace: Literal["wayvia-egress"] | None = None
    interface: str | None = None
    subnet: str | None = None
    # None on a shaping action means "ensure no Wayvia shaping remains".
    shaping: ShapingSpec | None = None
    # None on a carrier_route action means "ensure no Wayvia route override remains".
    route: RouteSpec | None = None

    @model_validator(mode="after")
    def restrict(self):
        allowed = {
            "install_config": FILES,
            "namespace": {"wayvia-egress"},
            "veth": {"wayvia-host"},
            "guard": {"wayvia_guard"},
            "service": UNITS,
            "exit_nat": {"wayvia_exit"},
            "shaping": {"wayvia_shaping"},
            "carrier_route": {"wayvia_carrier_route"},
        }
        if self.resource not in allowed[self.kind]:
            raise ValueError("resource is outside Wayvia ownership")
        if self.kind == "install_config" and (
            self.content is None or len(self.content) > 1024 * 1024
        ):
            raise ValueError("bounded config content is required")
        if self.kind != "install_config" and self.content is not None:
            raise ValueError("raw content is not permitted for network or service actions")
        if self.interface and not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,14}", self.interface):
            raise ValueError("invalid network interface")
        if self.kind == "exit_nat" and not self.interface:
            raise ValueError("exit NAT needs the explicit physical egress interface")
        if self.kind == "shaping" and (not self.interface or self.namespace):
            raise ValueError("shaping needs the explicit host egress interface")
        if self.kind != "shaping" and self.shaping is not None:
            raise ValueError("shaping parameters belong to a shaping action")
        if self.kind != "carrier_route" and self.route is not None:
            raise ValueError("route parameters belong to a carrier route action")
        if self.kind == "carrier_route" and (self.namespace or self.interface):
            raise ValueError("a carrier route is a host route to one address")
        if self.kind == "exit_nat":
            network = ipaddress.ip_network(self.subnet or "", strict=True)
            if (
                network.version != 4
                or not network.is_private
                or network.prefixlen < 16
                or network.overlaps(ipaddress.ip_network("10.89.0.0/30"))
            ):
                raise ValueError("invalid or conflicting private VPN subnet")
        return self


class Probe(Frozen):
    layer: Literal["access", "carrier", "vpn", "egress", "dns", "ipv6", "return"]
    kind: Literal[
        "service",
        "tcp",
        "route",
        "http",
        "dns",
        "ipv6_guard",
        "unsupported",
        "trojan_http",
        "trojan_vpn",
        "udp_listener",
        "vpn_handshake",
        "vpn_session",
    ]
    target: str = ""
    port: int = Field(default=0, ge=0, le=65535)
    expected: str = ""
    url: str = ""
    namespace: Literal["wayvia-egress"] | None = None
    timeout: int = Field(default=5, ge=1, le=20)
    response_format: Literal["text", "cloudflare_trace"] = "text"
    fallback_urls: tuple[str, ...] = Field(default=(), max_length=2)

    @model_validator(mode="after")
    def restrict(self):
        if self.response_format != "text" or self.fallback_urls:
            if self.kind not in {"http", "trojan_http"}:
                raise ValueError("HTTP options require an HTTP probe")
            primary = self.url if self.kind == "trojan_http" else self.target
            urls = (primary, *self.fallback_urls)
            if len(set(urls)) != len(urls):
                raise ValueError("probe endpoints must be distinct")
            for url in urls:
                parsed = urlsplit(url)
                if (
                    parsed.scheme != "https"
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                    or parsed.fragment
                    or any(c in url for c in "\n\r\x00")
                ):
                    raise ValueError("redundant/structured probes require credential-free HTTPS")
            if self.response_format == "cloudflare_trace":
                ipaddress.ip_address(self.expected)
        if self.kind == "service" and self.target not in UNITS:
            raise ValueError("probe unit is not owned")
        if self.kind == "http" and (
            not self.target.startswith(("https://", "http://")) or not self.expected
        ):
            raise ValueError("HTTP probe requires a URL and expected exit address/body")
        if self.target.startswith("-") or any(c in self.target for c in "\n\r\x00"):
            raise ValueError("invalid probe target")
        if self.kind == "trojan_http" and (
            not self.url.startswith(("http://", "https://"))
            or not self.expected
            or any(c in self.url for c in "\n\r\x00")
        ):
            raise ValueError("Trojan HTTP probe needs a URL and expected body")
        if self.kind in {"tcp", "dns", "trojan_http", "trojan_vpn", "vpn_handshake"} and (
            not self.target or not self.port
        ):
            raise ValueError("probe requires target and port")
        if self.kind in {
            "tcp",
            "dns",
            "route",
            "trojan_http",
            "trojan_vpn",
            "vpn_handshake",
            "vpn_session",
        }:
            ipaddress.ip_address(self.target)
        if self.kind == "dns" and not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", self.expected
        ):
            raise ValueError("DNS probe needs a domain name")
        return self


class Plan(Frozen):
    schema_version: Literal[1] = 1
    role: Literal["ingress", "exit"]
    revision: str
    baseline: str
    created_at: datetime
    expires_at: datetime
    confirm_seconds: int = Field(default=120, ge=10, le=600)
    actions: tuple[Action, ...]
    probes: tuple[Probe, ...]
    digest: str = ""

    @model_validator(mode="after")
    def dates(self):
        if self.created_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("plan timestamps must have a timezone")
        if self.expires_at <= self.created_at:
            raise ValueError("invalid validity window")
        if (self.expires_at - self.created_at).total_seconds() > 900:
            raise ValueError("plan validity must not exceed 15 minutes")
        if len({(a.kind, a.resource, a.namespace) for a in self.actions}) != len(self.actions):
            raise ValueError("duplicate action resource")
        if len({p.layer for p in self.probes}) != len(self.probes):
            raise ValueError("duplicate probe layer")
        return self

    def computed_digest(self):
        value = self.model_dump(mode="json", exclude={"digest"})
        for action in value["actions"]:
            if action["shaping"] is None:
                del action["shaping"]
        # Preserve sealed v1 plans when optional HTTP fields use their legacy defaults.
        for probe in value["probes"]:
            if probe["response_format"] == "text":
                del probe["response_format"]
            if not probe["fallback_urls"]:
                del probe["fallback_urls"]
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def seal(self):
        return self.model_copy(update={"digest": self.computed_digest()})

    def check(self, baseline, now=None):
        from wayvia.adapters.base import AdapterError

        if self.digest != self.computed_digest():
            raise AdapterError("PLAN_TAMPERED", "Plan digest does not match immutable contents")
        if (now or datetime.now(UTC)) >= self.expires_at:
            raise AdapterError("PLAN_EXPIRED", "Plan has expired; inspect and plan again")
        if self.created_at > (now or datetime.now(UTC)):
            raise AdapterError("PLAN_FUTURE", "Plan creation time is in the future")
        if baseline != self.baseline:
            raise AdapterError("BASELINE_CHANGED", "Host resources changed after planning")


class State(StrEnum):
    APPLYING = "APPLYING"
    VERIFYING = "VERIFYING"
    AWAITING_CONFIRM = "AWAITING_CONFIRM"
    ACTIVE = "ACTIVE"
    ROLLING_BACK = "ROLLING_BACK"
    ROLLED_BACK = "ROLLED_BACK"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    DEGRADED = "DEGRADED"
    SUPERSEDED = "SUPERSEDED"
