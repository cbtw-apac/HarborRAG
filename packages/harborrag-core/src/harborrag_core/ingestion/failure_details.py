"""Operator messages shared by connector checks, durable workers and ingestion views."""

from __future__ import annotations

import re
from ipaddress import IPv4Address, IPv6Address, ip_address

DESTINATION_BLOCKED = "destination_blocked"
ALLOWED_HOSTS_VARIABLE = "HARBORRAG_CONNECTOR_ALLOWED_HOSTS"

_RESOLUTION = " resolves to the private address "
_GUIDANCE = f"; list the host or its network in {ALLOWED_HOSTS_VARIABLE} to allow it"
_HOST = re.compile(r"[a-zA-Z0-9_.-]{1,254}")


def blocked_destination_message(host: str, peer: IPv4Address | IPv6Address) -> str:
    """Build allowlist guidance from a hostname or IP and the address the policy refused.

    Fall back to the peer for malformed hosts. A raw URL, credentials and IPv6
    interface identifiers must never become part of an operator message.
    """
    address = str(peer).partition("%")[0]
    if not _HOST.fullmatch(host):
        try:
            host = str(IPv6Address(host.partition("%")[0]))
        except ValueError:
            host = address
    return f"{host}{_RESOLUTION}{address}{_GUIDANCE}"


def public_failure_detail(code: object, detail: object) -> str | None:
    """Accept only canonical blocked-host guidance at history and storage boundaries.

    Existing histories and task summaries contain plain strings. Rebuild the
    message from its two permitted fields so extra diagnostic text fails closed.
    """
    if code != DESTINATION_BLOCKED or not isinstance(detail, str):
        return None
    if not detail.endswith(_GUIDANCE):
        return None
    host, _, address = detail.removesuffix(_GUIDANCE).partition(_RESOLUTION)
    try:
        peer = ip_address(address)
    except ValueError:
        return None
    message = blocked_destination_message(host, peer)
    return message if message == detail else None
