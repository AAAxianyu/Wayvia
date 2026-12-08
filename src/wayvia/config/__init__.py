"""Versioned, strict configuration and provenance-aware rule inputs."""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import re
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from wayvia.errors import WayviaError

SecretRef = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
Port = Annotated[int, Field(ge=1, le=65535)]
MAX_PROVIDER_NODES = 128


def normalize_domain(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid_domain")
    return _normalized_domain(value)


@lru_cache(maxsize=4096)
def _normalized_domain(value: str) -> str:
    value = value.rstrip(".").lower()
    if value.startswith("*."):
        value = value[2:]
    try:
        if not value.isascii():
            value = value.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("invalid_domain") from exc
    if (
        len(value) > 253
        or not value
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in value.split(".")
        )
    ):
        raise ValueError("invalid_domain")
    return value


def split_endpoint(value: str) -> tuple[str, int]:
    """Accept DNS/IPv4 host:port and bracketed IPv6; reject URL/userinfo."""
    if value.startswith("["):
        match = re.fullmatch(r"\[([^\]]+)\]:(\d+)", value)
        if not match:
            raise ValueError("invalid_endpoint")
        host, port_text = match.groups()
        if ipaddress.ip_address(host).version != 6:
            raise ValueError("invalid_endpoint")
    else:
        if value.count(":") != 1:
            raise ValueError("invalid_endpoint")
        host, port_text = value.rsplit(":", 1)
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            host = normalize_domain(host)
    if not port_text.isdecimal() or not 1 <= int(port_text) <= 65535:
        raise ValueError("invalid_port")
    return host, int(port_text)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


class Deployment(StrictModel):
    id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
    mode: Literal["production", "lab"] = "production"


class Entry(StrictModel):
    endpoint: str
    protocol: Literal["trojan"] = "trojan"
    tls_certificate_ref: SecretRef
    server_name: str
    listen: str = "0.0.0.0"

    @field_validator("endpoint")
    @classmethod
    def endpoint_valid(cls, value: str) -> str:
        split_endpoint(value)
        return value

    @field_validator("server_name")
    @classmethod
    def sni_valid(cls, value: str) -> str:
        return normalize_domain(value)

    @field_validator("listen")
    @classmethod
    def listen_valid(cls, value: str) -> str:
        return str(ipaddress.ip_address(value))


class Carrier(Entry):
    credential_ref: SecretRef
    # ADR 016: hysteria2 carries OpenVPN UDP as QUIC datagrams (needs vpn.transport udp).
    protocol: Literal["trojan", "hysteria2"] = "trojan"
    # ADR 017. Declared rates switch Hysteria2 from BBR to Brutal, which keeps sending
    # at that rate through loss. Only for a measured link: too high congests itself.
    up_mbps: Annotated[int, Field(ge=1, le=10000)] | None = None
    down_mbps: Annotated[int, Field(ge=1, le=10000)] | None = None
    # ADR 017. Loss-tolerant congestion control for this host's route to the carrier
    # endpoint only, instead of the host-wide default. Used by a TCP carrier.
    route_congestion_control: Literal["bbr"] | None = None

    @model_validator(mode="after")
    def brutal_rates(self) -> Carrier:
        if (self.up_mbps is None) != (self.down_mbps is None):
            raise ValueError("carrier_rates_go_together")
        if self.up_mbps is not None and self.protocol != "hysteria2":
            raise ValueError("carrier_rates_require_hysteria2")
        if self.route_congestion_control and self.protocol != "trojan":
            raise ValueError("carrier_route_congestion_control_is_for_a_tcp_carrier")
        return self

    @property
    def paced(self) -> bool:
        """True when the carrier sends at a declared rate instead of reacting to loss."""
        return self.up_mbps is not None


class VPN(StrictModel):
    transport: Literal["tcp", "udp"] = "tcp"
    remote_on_exit: str = "127.0.0.1:1194"
    client_certificate_ref: SecretRef
    server_certificate_ref: SecretRef
    ca_ref: SecretRef = "vpn-ca"
    server_name: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")] = "wayvia-vpn-server"
    tls_crypt_ref: SecretRef | None = None
    subnet: str = "10.77.0.0/24"
    interface: Literal["tun0"] = "tun0"
    mtu: Annotated[int, Field(ge=1200, le=1500)] = 1400
    expected_exit_ip: str | None = None
    # Optional carrier buffering limits (ADR 014); unset keeps OpenVPN defaults.
    tcp_queue_limit: Annotated[int, Field(ge=16, le=4096)] | None = None
    socket_buffer: Annotated[int, Field(ge=16384, le=4194304)] | None = None

    @field_validator("remote_on_exit")
    @classmethod
    def loopback_only(cls, value: str) -> str:
        host, _ = split_endpoint(value)
        if host != "127.0.0.1":
            raise ValueError("vpn_endpoint_must_be_ipv4_loopback")
        return value

    @field_validator("subnet")
    @classmethod
    def subnet_valid(cls, value: str) -> str:
        subnet = ipaddress.ip_network(value, strict=True)
        if subnet.version != 4 or not subnet.is_private or not 16 <= subnet.prefixlen <= 29:
            raise ValueError("vpn_subnet_must_be_private_ipv4_slash16_to29")
        if subnet.overlaps(ipaddress.ip_network("10.89.0.0/30")):
            raise ValueError("vpn_subnet_conflicts_with_namespace_link")
        return str(subnet)

    @field_validator("expected_exit_ip")
    @classmethod
    def expected_ip_valid(cls, value: str | None) -> str | None:
        return str(ipaddress.ip_address(value)) if value else None


class RuleSet(StrictModel):
    source: Annotated[str, Field(min_length=1, max_length=512)]
    version: Annotated[str, Field(min_length=1, max_length=128)]
    domains: list[str] = Field(default_factory=list)
    cidrs: list[str] = Field(default_factory=list)
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    source_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None

    @field_validator("domains")
    @classmethod
    def domains_valid(cls, values: list[str]) -> list[str]:
        normalized = [normalize_domain(value) for value in values]
        if len(set(normalized)) != len(normalized):
            raise ValueError("duplicate_domain_rule")
        return normalized

    @field_validator("cidrs")
    @classmethod
    def cidrs_valid(cls, values: list[str]) -> list[str]:
        normalized = [str(ipaddress.ip_network(value, strict=True)) for value in values]
        if len(set(normalized)) != len(normalized):
            raise ValueError("duplicate_network_rule")
        return normalized

    @model_validator(mode="after")
    def verify_digest(self) -> RuleSet:
        if not self.domains and not self.cidrs:
            raise ValueError("empty_rule_set")
        if self.sha256 and self.sha256 != self.content_digest:
            raise ValueError("rule_set_digest_mismatch")
        return self

    @property
    def content_digest(self) -> str:
        body = json.dumps({"domains": self.domains, "cidrs": self.cidrs}, sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()


class ExplicitRule(StrictModel):
    id: SecretRef
    domain: str | None = None
    cidr: str | None = None
    action: Literal["direct", "block"]

    @field_validator("domain")
    @classmethod
    def domain_valid(cls, value: str | None) -> str | None:
        return normalize_domain(value) if value else None

    @field_validator("cidr")
    @classmethod
    def cidr_valid(cls, value: str | None) -> str | None:
        return str(ipaddress.ip_network(value, strict=True)) if value else None

    @model_validator(mode="after")
    def one_target(self) -> ExplicitRule:
        if bool(self.domain) == bool(self.cidr):
            raise ValueError("explicit_rule_requires_one_target")
        return self


class Policy(StrictModel):
    domestic_rules_ref: SecretRef
    domestic_domain_rules_ref: SecretRef | None = None
    local_rules_ref: SecretRef
    default_action: Literal["proxy"] = "proxy"
    proxy_ipv6: Literal["block_until_supported"] = "block_until_supported"
    udp: Literal["allow", "block"] = "allow"
    explicit_rules: list[ExplicitRule] = Field(default_factory=list)
    # Suffixes that always use the protected path, ahead of domestic domain/IP rules.
    proxy_domains: list[str] = Field(default_factory=list, max_length=256)

    @field_validator("proxy_domains")
    @classmethod
    def proxy_domains_valid(cls, value: list[str]) -> list[str]:
        domains = [normalize_domain(item) for item in value]
        if len(set(domains)) != len(domains):
            raise ValueError("duplicate_proxy_domain")
        return domains


class Resolver(StrictModel):
    address: str
    port: Port = 53
    protocol: Literal["udp", "tcp", "tls", "https"] = "udp"
    server_name: str | None = None
    path: str = "/dns-query"

    @field_validator("address")
    @classmethod
    def address_valid(cls, value: str) -> str:
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return normalize_domain(value)

    @field_validator("server_name")
    @classmethod
    def name_valid(cls, value: str | None) -> str | None:
        return normalize_domain(value) if value else None

    @field_validator("path")
    @classmethod
    def path_valid(cls, value: str) -> str:
        if not re.fullmatch(r"/[a-zA-Z0-9/_.-]*", value):
            raise ValueError("invalid_dns_path")
        return value


class DNS(StrictModel):
    domestic_resolver_ref: SecretRef
    internal_resolver_ref: SecretRef
    proxy_resolver_ref: SecretRef
    bootstrap_resolver_ref: SecretRef
    resolvers: dict[SecretRef, Resolver]


class Shaping(StrictModel):
    """Exit outbound tuning; see ADR 014 (fixed rates) and ADR 015 (shared bandwidth).

    With both rates the exit uses the HTB below a fixed provider limit. Without rates
    (a shared, fluctuating uplink) the exit keeps a pacing ``fq`` root and may switch
    TCP to a loss-tolerant congestion control, so the carrier holds its share.
    """

    egress_kbit: Annotated[int, Field(ge=256, le=10_000_000)] | None = None
    carrier_kbit: Annotated[int, Field(ge=128, le=10_000_000)] | None = None
    notsent_lowat: Annotated[int, Field(ge=16384, le=4194304)] | None = 131072
    tunnel_kbit: Annotated[int, Field(ge=128, le=10_000_000)] | None = None
    congestion_control: Literal["bbr"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def carrier_share(self) -> Shaping:
        if (self.egress_kbit is None) != (self.carrier_kbit is None):
            raise ValueError("egress_and_carrier_rates_go_together")
        if self.carrier_kbit is None:
            if self.tunnel_kbit is not None:
                raise ValueError("tunnel_rate_needs_a_carrier_share")
            return self
        if self.carrier_kbit >= self.egress_kbit:
            raise ValueError("carrier_share_must_leave_exit_bandwidth")
        if self.tunnel_kbit is not None and self.tunnel_kbit >= self.carrier_kbit:
            raise ValueError("tunnel_rate_must_stay_below_carrier_share")
        return self


class ProviderNode(StrictModel):
    node: Annotated[str, Field(min_length=1, max_length=256)]
    expected_exit_ip: str

    @field_validator("expected_exit_ip")
    @classmethod
    def ipv4_exit(cls, value):
        return str(ipaddress.IPv4Address(value))


class ProviderRoute(ProviderNode):
    on_demand: bool = Field(default=False, exclude_if=lambda value: not value)
    id: SecretRef
    label: Annotated[str, Field(min_length=1, max_length=64)]
    subscription_ref: SecretRef | None = None

    @field_validator("label")
    @classmethod
    def display_label(cls, value):
        if value.strip() != value or not value.isprintable() or value == "主线路":
            raise ValueError("invalid_provider_route_label")
        return value


class ProviderWebSocket(StrictModel):
    path: Annotated[str, Field(pattern=r"^/[A-Za-z0-9_-][A-Za-z0-9/_-]{0,126}$")]
    listen_port: Port
    probe_port: Port


class Provider(ProviderNode):
    subscription_ref: SecretRef
    probe_url: Annotated[str, Field(max_length=2048)]
    websocket: ProviderWebSocket | None = Field(default=None, exclude_if=lambda v: v is None)
    routes: list[ProviderRoute] = Field(
        default_factory=list, max_length=MAX_PROVIDER_NODES - 1, exclude_if=lambda v: not v
    )
    refresh_seconds: Annotated[int, Field(ge=60, le=604800)] = 3600
    client_mtu: Annotated[int, Field(ge=1200, le=1500)] = 1400

    @field_validator("probe_url")
    @classmethod
    def https_probe(cls, value):
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.fragment
        ):
            raise ValueError("provider_probe_requires_https")
        return value

    @model_validator(mode="after")
    def distinct_routes(self):
        for values in (
            [r.id for r in self.routes],
            [r.label for r in self.routes],
            [
                (self.subscription_ref, self.node),
                *((r.subscription_ref or self.subscription_ref, r.node) for r in self.routes),
            ],
        ):
            if len(values) != len(set(values)):
                raise ValueError("duplicate_provider_route")
        return self


class CarrierProfile(StrictModel):
    """One named way to carry this deployment's VPN, kept beside the active one.

    ADR 017. A profile holds the carrier, VPN and shaping settings that belong
    together for one exit link, so alternatives travel with the configuration
    instead of living in files placed side by side on the server. Selecting a
    profile only rewrites those fields; the change still goes through the normal
    plan, apply and confirm steps, and nothing switches on its own.
    """

    label: Annotated[str, Field(min_length=1, max_length=64)]
    carrier: Carrier
    vpn: VPN
    shaping: Shaping | None = None

    @model_validator(mode="after")
    def transport_matches(self) -> CarrierProfile:
        if self.vpn.transport == "udp" and self.carrier.protocol != "hysteria2":
            raise ValueError("carrier_transport_mismatch")
        return self


class WayviaConfig(StrictModel):
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {
                    "required": ["carrier", "vpn"],
                    "properties": {
                        "carrier": {"type": "object"},
                        "vpn": {"type": "object"},
                        "provider": {"type": "null"},
                    },
                },
                {
                    "required": ["provider"],
                    "properties": {
                        "provider": {"type": "object"},
                        "carrier": {"type": "null"},
                        "vpn": {"type": "null"},
                        "shaping": {"type": "null"},
                    },
                },
            ]
        }
    )
    schema_version: Literal[1]
    deployment: Deployment
    entry: Entry
    carrier: Carrier | None = None
    vpn: VPN | None = None
    provider: Provider | None = Field(default=None, exclude_if=lambda value: value is None)
    policy: Policy
    dns: DNS
    rulesets: dict[SecretRef, RuleSet]
    shaping: Shaping | None = None
    # ADR 017: named alternatives for this exit link, and which one is in use.
    carrier_profiles: dict[SecretRef, CarrierProfile] = Field(default_factory=dict)
    carrier_profile: SecretRef | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def references_and_conflicts(self) -> WayviaConfig:
        for ref in (
            self.policy.domestic_rules_ref,
            self.policy.local_rules_ref,
            self.policy.domestic_domain_rules_ref,
        ):
            if ref is None:
                continue
            if ref not in self.rulesets:
                raise ValueError("missing_rule_set_reference")
        for ref in (
            self.dns.domestic_resolver_ref,
            self.dns.internal_resolver_ref,
            self.dns.proxy_resolver_ref,
            self.dns.bootstrap_resolver_ref,
        ):
            if ref not in self.dns.resolvers:
                raise ValueError("missing_dns_resolver_reference")
        bootstrap = self.dns.resolvers[self.dns.bootstrap_resolver_ref]
        try:
            ipaddress.ip_address(bootstrap.address)
        except ValueError as exc:
            raise ValueError("bootstrap_dns_requires_ip_address") from exc
        # ADR 016: OpenVPN UDP needs the Hysteria2 carrier (TCP may use either carrier).
        if (
            self.carrier
            and self.vpn
            and self.vpn.transport == "udp"
            and self.carrier.protocol != "hysteria2"
        ):
            raise ValueError("carrier_transport_mismatch")
        if self.provider:
            ws = self.provider.websocket
            if ws and (self.entry.listen != "127.0.0.1" or ws.listen_port == ws.probe_port):
                raise ValueError("websocket_requires_distinct_loopback_listeners")
            if ipaddress.ip_address(self.entry.listen).version != 4:
                raise ValueError("provider_requires_ipv4_listener")
            if self.carrier or self.vpn or self.shaping or self.carrier_profiles:
                raise ValueError("provider_conflicts_with_self_hosted_exit")
            refs = {
                self.provider.subscription_ref,
                *(r.subscription_ref for r in self.provider.routes),
            }
            if refs & {"admin-token", self.entry.tls_certificate_ref}:
                raise ValueError("credential_roles_must_use_distinct_references")
        else:
            if not self.carrier or not self.vpn:
                raise ValueError("self_hosted_requires_carrier_and_vpn")
            refs = [
                self.entry.tls_certificate_ref,
                self.carrier.credential_ref,
                self.carrier.tls_certificate_ref,
                self.vpn.client_certificate_ref,
                self.vpn.server_certificate_ref,
                self.vpn.ca_ref,
            ]
            if len(set(refs)) != len(refs):
                raise ValueError("credential_roles_must_use_distinct_references")
            if self.entry.endpoint == self.carrier.endpoint:
                raise ValueError("entry_and_carrier_endpoints_must_differ")
            # The named profile must be the settings actually in force, so the file
            # cannot claim one carrier while running another.
            if bool(self.carrier_profiles) != bool(self.carrier_profile):
                raise ValueError("carrier_profiles_require_the_active_profile_name")
            if self.carrier_profile:
                if self.carrier_profile not in self.carrier_profiles:
                    raise ValueError("missing_carrier_profile_reference")
                active = self.carrier_profiles[self.carrier_profile]
                if (
                    active.carrier != self.carrier
                    or active.vpn != self.vpn
                    or active.shaping != self.shaping
                ):
                    raise ValueError("active_carrier_does_not_match_the_named_profile")
        explicit = {rule.domain for rule in self.policy.explicit_rules if rule.domain}
        if explicit & set(self.policy.proxy_domains):
            raise ValueError("proxy_domain_conflicts_with_explicit_rule")
        direct_sets = [
            self.rulesets[self.policy.domestic_rules_ref],
            self.rulesets[self.policy.local_rules_ref],
        ]
        if self.policy.domestic_domain_rules_ref:
            direct_sets.append(self.rulesets[self.policy.domestic_domain_rules_ref])
        seen: set[str] = set()
        for rule in self.policy.explicit_rules:
            if rule.id in seen:
                raise ValueError("duplicate_explicit_rule_id")
            seen.add(rule.id)
            if rule.action == "block":
                for ruleset in direct_sets:
                    if rule.domain and any(
                        rule.domain == domain
                        or rule.domain.endswith("." + domain)
                        or domain.endswith("." + rule.domain)
                        for domain in ruleset.domains
                    ):
                        raise ValueError("block_rule_conflicts_with_direct_domain")
                    if rule.cidr and any(
                        ipaddress.ip_network(rule.cidr).version
                        == ipaddress.ip_network(cidr).version
                        and ipaddress.ip_network(rule.cidr).overlaps(ipaddress.ip_network(cidr))
                        for cidr in ruleset.cidrs
                    ):
                        raise ValueError("block_rule_conflicts_with_direct_network")
            for previous in self.policy.explicit_rules:
                if previous.id == rule.id:
                    break
                if previous.action == rule.action:
                    continue
                if (
                    previous.domain
                    and rule.domain
                    and (
                        previous.domain == rule.domain
                        or previous.domain.endswith("." + rule.domain)
                        or rule.domain.endswith("." + previous.domain)
                    )
                ):
                    raise ValueError("conflicting_explicit_domain_rules")
                if previous.cidr and rule.cidr:
                    first, second = (
                        ipaddress.ip_network(previous.cidr),
                        ipaddress.ip_network(rule.cidr),
                    )
                    if first.version == second.version and first.overlaps(second):
                        raise ValueError("conflicting_explicit_network_rules")
        return self

    @property
    def client_mtu(self):
        return self.provider.client_mtu if self.provider else self.vpn.mtu

    @property
    def revision(self) -> str:
        value = self.model_dump(mode="json")
        # Optional tuning added after deployment must not re-key existing revisions.
        if value["shaping"] is None:
            del value["shaping"]
        if self.provider is None:
            for key in ("tcp_queue_limit", "socket_buffer"):
                if value["vpn"][key] is None:
                    del value["vpn"][key]
        if not value["policy"]["proxy_domains"]:
            del value["policy"]["proxy_domains"]
        body = json.dumps(value, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(body.encode()).hexdigest()


class _UniqueLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    pass


def _unique_mapping(loader: _UniqueLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError("duplicate_yaml_key")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def validate_config(data) -> WayviaConfig:
    """Validate a parsed configuration mapping, reporting field paths without inputs."""
    try:
        return WayviaConfig.model_validate(data)
    except ValidationError as exc:
        # Pydantic inputs/context may contain passwords supplied to rejected fields.
        errors = [
            {
                "path": ".".join(map(str, error["loc"])),
                "code": error["type"],
                "message": error["msg"],
            }
            for error in exc.errors(include_input=False, include_context=False)
        ]
        raise WayviaError(
            "invalid_config", "Configuration validation failed", details={"errors": errors}
        ) from None


def load_config(path: str | Path) -> WayviaConfig:
    try:
        source = Path(path).read_text(encoding="utf-8")
        if len(source) > 8 * 1024 * 1024:
            raise ValueError("config_too_large")
        data = yaml.load(source, Loader=_UniqueLoader)
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        code = "config_not_readable" if isinstance(exc, OSError) else "invalid_yaml"
        raise WayviaError(code, "Configuration could not be read or parsed") from None
    return validate_config(data)


class ConfigLoader:
    load = staticmethod(load_config)


def describe_carrier_profiles(config: WayviaConfig) -> dict:
    """Which carrier profiles this configuration offers, and which one is in force."""
    return {
        "active": config.carrier_profile,
        "profiles": [
            {
                "name": name,
                "label": profile.label,
                "active": name == config.carrier_profile,
                "carrier_protocol": profile.carrier.protocol,
                "carrier_endpoint": profile.carrier.endpoint,
                "vpn_transport": profile.vpn.transport,
                "paced_carrier": profile.carrier.paced,
                "route_congestion_control": profile.carrier.route_congestion_control,
                "shaping": profile.shaping.model_dump(mode="json") if profile.shaping else None,
            }
            for name, profile in sorted(config.carrier_profiles.items())
        ],
    }


def select_carrier_profile(data: dict, name: str) -> dict:
    """Return the mapping with the named profile's carrier, VPN and shaping in force.

    Validation runs before the caller writes anything, so an unusable combination
    never reaches a configuration file. Switching still needs plan, apply and confirm.
    """
    profiles = data.get("carrier_profiles") or {}
    if not isinstance(profiles, dict) or name not in profiles:
        raise WayviaError(
            "unknown_carrier_profile",
            "The configuration does not declare that carrier profile",
            details={"available": sorted(profiles) if isinstance(profiles, dict) else []},
        )
    profile = copy.deepcopy(profiles[name])
    if not isinstance(profile, dict):
        raise WayviaError("unknown_carrier_profile", "Carrier profile is not a mapping")
    updated = dict(data)
    updated["carrier"] = profile.get("carrier")
    updated["vpn"] = profile.get("vpn")
    if profile.get("shaping") is None:
        updated.pop("shaping", None)
    else:
        updated["shaping"] = profile["shaping"]
    updated["carrier_profile"] = name
    validate_config(updated)
    return updated


def example_config(*, provider=False) -> dict:
    """A safe template: example addresses, no real credentials, explicit rule provenance."""
    domestic = json.loads(files(__package__).joinpath("data/cn-apnic.json").read_text())
    domestic_domains = json.loads(
        files(__package__).joinpath("data/domestic-domains.json").read_text()
    )
    data = {
        "schema_version": 1,
        "deployment": {"id": "wayvia", "mode": "production"},
        "entry": {
            "endpoint": "entry.wayvia.example:443",
            "protocol": "trojan",
            "tls_certificate_ref": "entry-tls",
            "server_name": "entry.wayvia.example",
        },
        "carrier": {
            "endpoint": "exit.wayvia.example:443",
            "protocol": "trojan",
            "credential_ref": "carrier-credential",
            "tls_certificate_ref": "carrier-tls",
            "server_name": "exit.wayvia.example",
        },
        "vpn": {
            "transport": "tcp",
            "remote_on_exit": "127.0.0.1:1194",
            "client_certificate_ref": "vpn-client",
            "server_certificate_ref": "vpn-server",
            "ca_ref": "vpn-ca",
            "server_name": "wayvia-vpn-server",
            "subnet": "10.77.0.0/24",
            "interface": "tun0",
            "mtu": 1400,
        },
        "policy": {
            "domestic_rules_ref": "domestic-rules",
            "domestic_domain_rules_ref": "domestic-domains",
            "local_rules_ref": "local-rules",
            "default_action": "proxy",
            "proxy_ipv6": "block_until_supported",
            "udp": "allow",
        },
        "dns": {
            "domestic_resolver_ref": "domestic-dns",
            "internal_resolver_ref": "internal-dns",
            "proxy_resolver_ref": "exit-dns",
            "bootstrap_resolver_ref": "bootstrap-dns",
            "resolvers": {
                "domestic-dns": {"address": "223.5.5.5", "port": 53, "protocol": "udp"},
                "internal-dns": {"address": "192.168.1.1", "port": 53, "protocol": "udp"},
                "exit-dns": {"address": "1.1.1.1", "port": 53, "protocol": "udp"},
                "bootstrap-dns": {"address": "223.5.5.5", "port": 53, "protocol": "udp"},
            },
        },
        "rulesets": {
            "domestic-rules": domestic,
            "domestic-domains": domestic_domains,
            "local-rules": {
                "source": "IANA private-use and operator local domains",
                "version": "iana-special-use-1",
                "domains": ["localhost", "local"],
                "cidrs": [
                    "10.0.0.0/8",
                    "172.16.0.0/12",
                    "192.168.0.0/16",
                    "127.0.0.0/8",
                    "169.254.0.0/16",
                    "::1/128",
                    "fc00::/7",
                    "fe80::/10",
                ],
            },
        },
    }

    if provider:
        del data["carrier"], data["vpn"]
        data["entry"]["endpoint"] = "entry.wayvia.example:8443"
        data["policy"]["udp"] = "block"
        data["provider"] = {
            "subscription_ref": "provider-url",
            "node": "Japan 01",
            "probe_url": "https://probe.wayvia.example/ip",
            "expected_exit_ip": "203.0.113.10",
        }
    return data


class RuleSetImporter:
    """Import explicit local inputs, never silently fetch a mutable remote rule source."""

    @staticmethod
    def from_apnic(path: str | Path, *, expected_sha256: str, country: str = "CN") -> RuleSet:
        raw = Path(path).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected_sha256:
            raise WayviaError("rule_source_digest_mismatch", "Rule source digest does not match")
        if not re.fullmatch(r"[A-Z]{2}", country):
            raise WayviaError("invalid_country", "Expected a two-letter allocation country")
        networks = []
        serial = None
        try:
            for line in raw.decode("utf-8").splitlines():
                if line.startswith("#") or not line:
                    continue
                parts = line.split("|")
                if parts[0] == "2" and parts[1] == "apnic":
                    serial = parts[2]
                if len(parts) < 7 or parts[0] != "apnic" or parts[1] != country:
                    continue
                if parts[6] not in {"allocated", "assigned"}:
                    continue
                if parts[2] == "ipv4":
                    first = ipaddress.IPv4Address(parts[3])
                    last = ipaddress.IPv4Address(int(first) + int(parts[4]) - 1)
                    networks.extend(ipaddress.summarize_address_range(first, last))
                elif parts[2] == "ipv6":
                    networks.append(ipaddress.IPv6Network(f"{parts[3]}/{parts[4]}", strict=True))
        except (ValueError, IndexError, UnicodeError):
            raise WayviaError("invalid_rule_source", "Invalid APNIC delegated statistics") from None
        if not serial or not networks:
            raise WayviaError("empty_rule_source", "No allocated networks found in APNIC source")
        collapsed = []
        for family in (4, 6):
            collapsed.extend(
                str(net)
                for net in ipaddress.collapse_addresses(
                    net for net in networks if net.version == family
                )
            )
        return RuleSet(
            source="https://ftp.apnic.net/stats/apnic/delegated-apnic-" + serial,
            version=serial,
            cidrs=collapsed,
            source_sha256=digest,
        )

    @staticmethod
    def from_domains(
        path: str | Path, *, source: str, version: str, expected_sha256: str
    ) -> RuleSet:
        raw = Path(path).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected_sha256:
            raise WayviaError("rule_source_digest_mismatch", "Rule source digest does not match")
        try:
            domains = [
                line.strip()
                for line in raw.decode("utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            ruleset = RuleSet(source=source, version=version, domains=domains, source_sha256=digest)
            return ruleset.model_copy(update={"sha256": ruleset.content_digest})
        except (ValueError, UnicodeError):
            raise WayviaError(
                "invalid_rule_source", "Expected one domain suffix per line"
            ) from None

    @staticmethod
    def from_dnsmasq(
        path: str | Path, *, source: str, version: str, expected_sha256: str
    ) -> RuleSet:
        """Import suffix intent only; never inherit the source's DNS upstreams.

        Supports explicit `server=/domain/address[#port]` records. Comments and
        duplicate/parent-covered suffixes are harmless. Other dnsmasq directives
        and catch-all records fail closed instead of silently changing routing.
        """
        raw = Path(path).read_bytes()
        raw_digest = hashlib.sha256(raw).hexdigest()
        if raw_digest != expected_sha256:
            raise WayviaError("rule_source_digest_mismatch", "Rule source digest does not match")
        try:
            domains = set()
            for line in raw.decode("utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                match = re.fullmatch(r"server=/([^/]+)/([^/\s]+)", line)
                if not match:
                    raise ValueError("unsupported_dnsmasq_directive")
                domain, upstream = match.groups()
                address, separator, port = upstream.partition("#")
                ipaddress.ip_address(address)
                if separator and (not port.isdecimal() or not 1 <= int(port) <= 65535):
                    raise ValueError("invalid_dnsmasq_upstream")
                domains.add(normalize_domain(domain))
            minimal = []
            for domain in sorted(domains):
                labels = domain.split(".")
                if not any(".".join(labels[index:]) in domains for index in range(1, len(labels))):
                    minimal.append(domain)
            ruleset = RuleSet(
                source=source, version=version, domains=minimal, source_sha256=raw_digest
            )
            return ruleset.model_copy(update={"sha256": ruleset.content_digest})
        except (ValueError, UnicodeError):
            raise WayviaError(
                "invalid_rule_source", "Unsupported or invalid dnsmasq domain source"
            ) from None
