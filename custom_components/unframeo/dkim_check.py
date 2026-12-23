"""Whether an email was signed by its sender's domain (PLAN.md 22.2). Checked
here, not read from a header the mailbox provider wrote: a sender can write
such a header too."""

from __future__ import annotations

from collections.abc import Collection
import logging

import dkim
import dns.exception
import dns.resolver

DNS_TIMEOUT = 5
# Signatures by the sender's domain to try, each a DNS lookup.
MAX_SIGNATURES = 5
# Not rsa-sha1, which dkimpy still takes (RFC 8301).
ALGORITHMS = {b"rsa-sha256", b"ed25519-sha256"}

# dkimpy logs an error for every bad signature, and strangers write those.
_QUIET = logging.getLogger(f"{__name__}.dkimpy")
_QUIET.setLevel(logging.CRITICAL + 1)


class DnsUnavailable(Exception):
    """DNS did not answer, so whether there is a key is not known."""


def lookup(name: bytes, timeout: float = DNS_TIMEOUT) -> bytes | None:
    """The TXT record of a name, or None if it has none. dkimpy's own lookup
    takes a DNS failure for a missing key."""
    try:
        answer = dns.resolver.resolve(
            name.decode("ascii"), "TXT", lifetime=timeout, search=False
        )
    except (
        dns.exception.Timeout,
        dns.resolver.NoNameservers,
        dns.resolver.NoResolverConfiguration,
        OSError,
    ) as err:
        raise DnsUnavailable(str(err)) from err
    except (dns.exception.DNSException, UnicodeError):
        return None  # no such name, no TXT record, or not a name at all
    return b"".join(answer[0].strings)


def signed_by(raw: bytes, domain: str, headers: Collection[str]) -> bool:
    """Whether a valid signature by exactly `domain` covers the whole body,
    From, and at least one of `headers` (lowercase names). Blocking. Raises
    DnsUnavailable if no signature passed and a key could not be asked for."""
    unavailable: DnsUnavailable | None = None
    tried = 0
    count = sum(
        name.lower() == b"dkim-signature"
        for name, _ in dkim.DKIM(raw, logger=_QUIET).headers
    )
    for idx in range(count):
        if tried == MAX_SIGNATURES:
            break
        try:
            message = dkim.DKIM(raw, logger=_QUIET, timeout=DNS_TIMEOUT)
            fields, covered, _ = message.verify_headerprep(idx)
            if fields[b"d"].lower() != domain.encode("ascii"):
                continue
            # With l= only the start of the body is signed: anyone can add
            # to the rest.
            if b"l" in fields or fields[b"a"] not in ALGORITHMS:
                continue
            if b"from" not in covered or not any(
                h.encode("ascii") in covered for h in headers
            ):
                continue
            tried += 1
            if message.verify(idx, dnsfunc=lookup):
                return True
        except DnsUnavailable as err:
            unavailable = err
        except Exception:
            # The sender wrote the signature, and dkimpy raises many kinds of
            # error for a malformed one. It does not count; another may.
            continue
    if unavailable is not None:
        raise unavailable
    return False
