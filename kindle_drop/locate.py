"""Find the paired Kindle after its address changed (the router gave it another one).

Only runs when the saved address does not answer. Every address of this PC's own private
networks is tried at once on the paired SSH port; a device counts as the Kindle only when its
SSH host key matches the fingerprint verified during pairing. The scan sends nothing else:
no key, no login, no data.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ipaddress
import secrets
import socket

CONNECT_TIMEOUT = 2.0  # seconds: an awake Kindle answers in milliseconds, one saving Wi-Fi power in about a second
HANDSHAKE_TIMEOUT = 5
MAX_HOSTS = 254  # one /24 per network: larger networks are searched around this PC's address


def neighbours(address):
    """The other host addresses of the /24 holding address."""
    address = ipaddress.ip_address(address)
    network = ipaddress.ip_network(f'{address}/24', strict=False)
    return [str(host) for host in network.hosts() if host != address][:MAX_HOSTS]


def candidates(skip=()):
    from .app import local_ips
    seen, result = set(skip), []
    for own in local_ips():
        for host in neighbours(own):
            if host not in seen:
                seen.add(host)
                result.append(host)
    return result


def host_fingerprint(host, port, connect_timeout=CONNECT_TIMEOUT):
    """The SHA256 fingerprint of the SSH host key at host:port, or None when nothing answers with SSH."""
    from .app import fingerprint, ssh
    try:
        sock = socket.create_connection((host, port), timeout=connect_timeout)
    except OSError:
        return None
    try:
        sock.settimeout(HANDSHAKE_TIMEOUT)
        transport = ssh().Transport(sock)
        try:
            transport.start_client(timeout=HANDSHAKE_TIMEOUT)
            return fingerprint(transport.get_remote_server_key())
        finally:
            transport.close()
    except Exception:
        return None
    finally:
        sock.close()


def locate(expected, port, skip=()):
    """The address on this PC's networks whose SSH host key is the expected fingerprint, or None."""
    if not expected:
        return None
    hosts = candidates(skip)
    if not hosts:
        return None
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:  # one wave: about CONNECT_TIMEOUT in all
        for host, found in zip(hosts, pool.map(lambda host: host_fingerprint(host, port), hosts)):
            if found and secrets.compare_digest(found, expected):
                return host
    return None
