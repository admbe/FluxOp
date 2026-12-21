"""Plain-English guidance for Azure Virtual Desktop error codes (docs/AVD-MONITORING.md).

WVDErrors carries a symbolic code, a source (Client, RDGateway, RDStack,
RDBroker, RDAgent, RDVmManager, FSLogix, Diagnostics) and ServiceError: TRUE
when the failure happened inside the Azure Virtual Desktop service, FALSE when
it happened in the deployment, the network or the user's device (Microsoft
Learn, "Azure Virtual Desktop Insights glossary", Diagnostics and errors).

``guide()`` answers three questions for a code: what it means, who owns the
fix, and what to check first. Codes seen in production have their own entry;
anything else falls back to a family by name pattern and source, and says so
(``known: False``), so an unfamiliar code is never presented as understood.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

LEARN_DIAGNOSE = "https://learn.microsoft.com/troubleshoot/azure/virtual-desktop/troubleshoot-set-up-overview"
LEARN_CONNECTION_QUALITY = "https://learn.microsoft.com/troubleshoot/azure/virtual-desktop/troubleshoot-connection-quality"
LEARN_SHORTPATH = "https://learn.microsoft.com/azure/virtual-desktop/rdp-shortpath"
LEARN_FSLOGIX = "https://learn.microsoft.com/fslogix/troubleshooting-events-logs-diagnostics"

NETWORK = "network"
SIGN_IN = "sign_in"
PROFILE = "profile"
SESSION_HOST = "session_host"
SERVICE = "service"
OTHER = "other"

CATEGORIES: dict[str, dict[str, str]] = {
    NETWORK: {
        "label": "Network drop",
        "owner": "User's network / connectivity path",
        "summary": "The connection between the user's device and Azure Virtual Desktop was lost or could not be set up.",
        "learnMore": LEARN_CONNECTION_QUALITY,
    },
    SIGN_IN: {
        "label": "Sign-in / account",
        "owner": "User and identity team",
        "summary": "The user's credentials or account stopped the sign-in: expired or wrong password, locked or expired account.",
        "learnMore": LEARN_DIAGNOSE,
    },
    PROFILE: {
        "label": "FSLogix profile",
        "owner": "AVD platform team (profile storage)",
        "summary": "FSLogix could not attach the user's profile container.",
        "learnMore": LEARN_FSLOGIX,
    },
    SESSION_HOST: {
        "label": "Session host / pool configuration",
        "owner": "AVD platform team",
        "summary": "The session host or host pool configuration stopped the connection.",
        "learnMore": LEARN_DIAGNOSE,
    },
    SERVICE: {
        "label": "Azure Virtual Desktop service",
        "owner": "Microsoft (open a support case if it persists)",
        "summary": "The failure happened inside the Azure Virtual Desktop service (ServiceError = TRUE).",
        "learnMore": LEARN_DIAGNOSE,
    },
    OTHER: {
        "label": "Other",
        "owner": "AVD platform team (triage)",
        "summary": "Not a code Flux has guidance for yet; read the message and the source.",
        "learnMore": LEARN_DIAGNOSE,
    },
}


@dataclass(frozen=True)
class Guidance:
    category: str
    meaning: str
    action: str
    learn_more: str = ""


_MULTIPATH = (
    "RDP Multipath, the transport that carries the session over more than one network path, lost the connection. "
    "This is the user's network (Wi-Fi, VPN, ISP, home router) more often than the session host."
)
_UDP = "The UDP transport (RDP Shortpath or TURN relay) lost the connection; the client normally reconnects on its own."

GUIDANCE: dict[str, Guidance] = {
    # -- network --------------------------------------------------------------------
    "MultipathTransportNetworkDrop": Guidance(
        NETWORK, _MULTIPATH,
        "If it is spread across many users, compare it with round-trip time on Connection performance. If a few users "
        "carry most of it, check their network (Wi-Fi, VPN split tunnelling, home router).",
        LEARN_CONNECTION_QUALITY,
    ),
    "MultipathNetworkDrop": Guidance(NETWORK, _UDP, "Same as other network drops: look for a pattern by user, client and gateway region.", LEARN_SHORTPATH),
    "ShortpathNetworkDrop": Guidance(NETWORK, _UDP, "Same as other network drops: look for a pattern by user, client and gateway region.", LEARN_SHORTPATH),
    "MultipathWebsocketRemoteReset": Guidance(
        NETWORK, "A network device between the client and the service (proxy, firewall, VPN) reset the TCP connection.",
        "Check proxies and TLS inspection on the user's path; Azure Virtual Desktop traffic should bypass them.",
        LEARN_CONNECTION_QUALITY,
    ),
    "MultipathWebsocketTransportNetworkDropOnPeerLeg": Guidance(
        NETWORK, "The session host lost the client's side of the Multipath WebSocket transport: a client-side network drop.",
        "Look for a pattern by user and location.", LEARN_CONNECTION_QUALITY,
    ),
    "MultipathWritePostIncomplete": Guidance(NETWORK, _MULTIPATH, "Look for a pattern by user and location.", LEARN_CONNECTION_QUALITY),
    "MultipathNetworkOperationBlocked": Guidance(
        NETWORK, "A network operation on the client's UDP path was blocked, usually by a local firewall or security agent.",
        "Check the client's firewall or endpoint-security product for UDP 3478 and the RDP Shortpath ports.", LEARN_SHORTPATH,
    ),
    "MultipathRemoteUnreachable": Guidance(
        NETWORK, "The remote UDP endpoint became unreachable from the client.", "Look for a pattern by user and location.", LEARN_SHORTPATH,
    ),
    "MultipathTransportReliabilityThresholdFailure": Guidance(
        NETWORK, "The network became too unreliable for the session to continue (heavy packet loss).",
        "Check the user's network quality; compare with the connection's round-trip time and bandwidth.", LEARN_CONNECTION_QUALITY,
    ),
    "ClientNetworkLost": Guidance(
        NETWORK, "The user's device lost its network connection to the service.",
        "Usually a laptop sleeping, a Wi-Fi roam or a VPN reconnect. Act only if a few users repeat it often.", LEARN_CONNECTION_QUALITY,
    ),
    "ClientNetworkUnavailable": Guidance(NETWORK, "The user's network went down.", "No action unless it repeats for the same users.", LEARN_CONNECTION_QUALITY),
    "ConnectionFailedClientDisconnect": Guidance(
        NETWORK, "The network between the client and the service was interrupted while the connection was being set up.",
        "Look for a pattern by client version and gateway region; if one client version dominates, update it.", LEARN_CONNECTION_QUALITY,
    ),
    "TransportClosedUnexpectedly": Guidance(NETWORK, "The client's connection to the service closed unexpectedly.", "Look for a pattern by user and location.", LEARN_CONNECTION_QUALITY),
    "ConnectionBroken": Guidance(NETWORK, "The client's connection to the service was lost.", "Look for a pattern by user and location.", LEARN_CONNECTION_QUALITY),
    "ConnectionBrokenMissedHeartbeatThresholdExceeded": Guidance(
        NETWORK, "The client stopped receiving heartbeats from the session host: the network dropped, or the host stopped responding.",
        "If it clusters on particular session hosts, check their CPU and memory on Session hosts; otherwise treat it as a network drop.",
        LEARN_CONNECTION_QUALITY,
    ),
    "SocketConnectionTimedOut": Guidance(NETWORK, "The client's connection timed out.", "Look for a pattern by user and location.", LEARN_CONNECTION_QUALITY),
    "SocketConnectionClosed": Guidance(NETWORK, "The client's connection closed unexpectedly.", "Look for a pattern by user and location.", LEARN_CONNECTION_QUALITY),
    "GenericTransportFailure": Guidance(NETWORK, "The client's connection to the service was lost.", "Look for a pattern by user and location.", LEARN_CONNECTION_QUALITY),
    "DnsLookupFailed": Guidance(
        NETWORK, "The client could not resolve the Azure Virtual Desktop service names.",
        "Check DNS on the user's network or VPN; the client must resolve the service's public endpoints.", LEARN_DIAGNOSE,
    ),
    "AutoreconnectFailedBecauseSessionEnded": Guidance(
        NETWORK, "After a drop, the client tried to reconnect, but the session had already ended (signed out, or the host restarted).",
        "Expected after a sign-out or host restart; check scaling plan force-logoff settings if users report lost work.", LEARN_DIAGNOSE,
    ),
    # -- sign-in / account ----------------------------------------------------------
    "PasswordExpired": Guidance(SIGN_IN, "The user's password has expired.", "The user resets their password; no platform action.", LEARN_DIAGNOSE),
    "PasswordMustChange": Guidance(SIGN_IN, "The user must change their password before signing in.", "The user changes their password; no platform action.", LEARN_DIAGNOSE),
    "AccountExpired": Guidance(SIGN_IN, "The user's account has expired.", "Identity team: extend or disable the account.", LEARN_DIAGNOSE),
    "AccountLockedOut": Guidance(
        SIGN_IN, "The user's account is locked out.",
        "Identity team: unlock it, and check whether a saved stale password keeps locking it.", LEARN_DIAGNOSE,
    ),
    "InvalidCredentials": Guidance(SIGN_IN, "The username or password was wrong.", "No action unless one user repeats it (possible lockout).", LEARN_DIAGNOSE),
    "AuthenticationLogonFailed": Guidance(
        SIGN_IN, "The user failed to authenticate to the session host.",
        "Usually a wrong or expired password. If many users fail on the same host, check that host's domain trust and time sync.",
        LEARN_DIAGNOSE,
    ),
    "LogonFailed": Guidance(SIGN_IN, "The user failed to authenticate to the session host.", "As for AuthenticationLogonFailed.", LEARN_DIAGNOSE),
    "SSL_ERR_CREDENTIAL_PROMPT_FAILED": Guidance(
        SIGN_IN, "The client's credential prompt failed to open.", "Usually local to the device; update or reinstall the client.", LEARN_DIAGNOSE,
    ),
    "SSL_ERR_CREDENTIAL_PROMPT_FAILED_WITH_RPC_S_CALL_FAILED": Guidance(
        SIGN_IN, "The client's credential prompt failed (RPC call failed on the device).", "Usually local to the device; update or reinstall the client.", LEARN_DIAGNOSE,
    ),
    "ConnectionInitiationSequenceTimeout": Guidance(
        SIGN_IN, "The connection timed out before it finished starting, often because a credential or MFA prompt was left unanswered.",
        "If it clusters on particular hosts rather than users, check those hosts' load and the RD agent.", LEARN_DIAGNOSE,
    ),
    # -- FSLogix profile ------------------------------------------------------------
    "ERROR_SHARING_VIOLATION": Guidance(
        PROFILE, "The profile container was already in use, usually by the same user's session on another host or an orphaned session.",
        "Sign the user out of any other session. If it keeps happening, look for stale locks on the profile share and check "
        "FSLogix concurrent-access settings.",
        LEARN_FSLOGIX,
    ),
    "ERROR_ACCESS_DENIED": Guidance(
        PROFILE, "The session host was denied access to the profile share or container.",
        "Check share and NTFS permissions (or storage account identity-based access) for the user and the session host's computer account.",
        LEARN_FSLOGIX,
    ),
    # -- session host / configuration -----------------------------------------------
    "ResourceNotFound": Guidance(
        SESSION_HOST, "The service tried to use a virtual machine that no longer exists: a deleted VM is still registered as a session host.",
        "Remove the stale session host from the host pool (Session hosts tab lists it), or restore the VM.", LEARN_DIAGNOSE,
    ),
    "ConnectionFailedAdErrorNoSuchMember": Guidance(
        SESSION_HOST, "The RD agent could not add the user to the session host's local Remote Desktop Users group; the user was not found in the directory.",
        "Check that the user or group assigned to the application group exists in Active Directory and has synced.", LEARN_DIAGNOSE,
    ),
    "ConnectionFailedNoHealthyRdshAvailable": Guidance(
        SESSION_HOST, "No healthy session host was available for the user.",
        "Check Session hosts for unavailable or drain-mode hosts and the scaling plan's minimum hosts.", LEARN_DIAGNOSE,
    ),
    "ConnectionFailedUserHasValidSessionButRdshIsUnhealthy": Guidance(
        SESSION_HOST, "The user has a session on a host that is now unhealthy.",
        "Check that host's health checks on Session hosts; restart it or log the session off.", LEARN_DIAGNOSE,
    ),
    "GraphicsCapsNotReceived": Guidance(
        SESSION_HOST, "The session host did not send its graphics capabilities during sign-in (a logon-stage failure).",
        "If it clusters on particular hosts, check their load and recent updates; restart the host if it repeats.", LEARN_DIAGNOSE,
    ),
    # -- service ----------------------------------------------------------------------
    "ConnectionFailedIncorrectGatewayInstance": Guidance(
        SERVICE, "The service routed the connection to a gateway instance that did not know it; a transient service-side routing failure.",
        "The client normally retries. If it persists or spikes, check Azure Service Health and open a support case.", LEARN_DIAGNOSE,
    ),
    "ActivityTimeout": Guidance(
        SERVICE, "The service timed out an activity that stopped making progress.",
        "Usually a symptom of another error on the same connection; open the user's timeline to see it.", LEARN_DIAGNOSE,
    ),
}

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(multipath|shortpath|network|socket|transport|websocket|dns|heartbeat|reconnect)", re.I), NETWORK),
    (re.compile(r"(password|account|credential|logon|authentic|mfa|kerberos)", re.I), SIGN_IN),
    (re.compile(r"(rdsh|sessionhost|drain|registration|agent)", re.I), SESSION_HOST),
)


def guide(code_symbolic: str, source: str = "", service_error: bool = False) -> dict[str, Any]:
    """Meaning, owner and first check for one error code (see module docstring)."""
    code = (code_symbolic or "").strip()
    entry = GUIDANCE.get(code)
    if entry is not None:
        category = entry.category
        meaning, action, link, known = entry.meaning, entry.action, entry.learn_more, True
    else:
        if (source or "").lower() == "fslogix":
            category = PROFILE
        elif service_error:
            category = SERVICE
        else:
            category = next((value for pattern, value in _PATTERNS if pattern.search(code)), OTHER)
        info = CATEGORIES[category]
        meaning = info["summary"]
        action = "Flux has no specific guidance for this code; read the message and look for a pattern by user, host and client."
        link, known = info["learnMore"], False
    info = CATEGORIES[category]
    return {
        "category": category,
        "categoryLabel": info["label"],
        "owner": info["owner"],
        "meaning": meaning,
        "action": action,
        "learnMore": link or info["learnMore"],
        "known": known,
    }


def category_summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Errors and affected users per category, largest first.

    ``rows`` are ``byCode`` rows carrying ``guidance``; users are summed per
    code, so a user hitting two codes in a category counts twice (labelled
    ``userCodePairs`` for that reason).
    """
    totals: dict[str, dict[str, Any]] = {}
    for row in rows:
        guidance = row.get("guidance") or {}
        category = guidance.get("category") or OTHER
        entry = totals.setdefault(
            category,
            {
                "category": category,
                "label": CATEGORIES[category]["label"],
                "owner": CATEGORIES[category]["owner"],
                "errors": 0,
                "userCodePairs": 0,
                "codes": 0,
            },
        )
        entry["errors"] += int(row.get("count") or 0)
        entry["userCodePairs"] += int(row.get("users") or 0)
        entry["codes"] += 1
    total = sum(item["errors"] for item in totals.values())
    for item in totals.values():
        item["share"] = round(100.0 * item["errors"] / total, 1) if total else None
    return sorted(totals.values(), key=lambda item: -item["errors"])


def category_case_sql(code: str = "code_symbolic", source: str = "source", service_error: str = "service_error") -> str:
    """``guide()``'s category as a SQL CASE, for the avd_errors semantic view.

    Same precedence as ``guide``: a known code, then an FSLogix source, then
    ServiceError, then the name patterns. Codes and patterns are constants
    from this module, never user input.
    """
    whens = [f"WHEN {code} = '{name}' THEN '{entry.category}'" for name, entry in sorted(GUIDANCE.items())]
    whens.append(f"WHEN lower({source}) = 'fslogix' THEN '{PROFILE}'")
    whens.append(f"WHEN {service_error} THEN '{SERVICE}'")
    whens.extend(f"WHEN regexp_matches({code}, '{pattern.pattern}', 'i') THEN '{category}'" for pattern, category in _PATTERNS)
    return "CASE " + "\n         ".join(whens) + f"\n         ELSE '{OTHER}' END"
