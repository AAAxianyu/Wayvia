"""Public, pinned domestic rule sets used by memory-constrained Mihomo clients."""

import os
import re

from wayvia.client import https_url
from wayvia.errors import WayviaError

# Digests cover the normalized domains and CIDRs, not just the upstream version label.
STOCK_RULES = {
    "domestic-library-domain": (
        "domain",
        "0fe9acd1afee0fa6a736c06bcefa7f417f95d464ffcddc28f73f5d2445a4fdd6",
    ),
    "domestic-ip": (
        "ipcidr",
        "f29078aedc38221ecbd5a38983d5ee4c8647204851c69d844a3e64d6af859889",
    ),
}


def mobile_rules_url(user_agent, requested):
    agent = (user_agent or "").lower()
    if not requested and not ("clashmi/" in agent and re.search(r"\bplatform/ios\b", agent)):
        return None
    url = os.environ.get("WAYVIA_MRS_BASE_URL", "").rstrip("/")
    if not url:
        return None
    parsed = https_url(url)
    if parsed.query or parsed.fragment:
        raise WayviaError("invalid_rules_url", "Expected a public HTTPS rules directory")
    return url
