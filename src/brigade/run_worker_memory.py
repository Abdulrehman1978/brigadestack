"""Supervisor and worker entry points for local direct Hub reads."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys
from threading import Lock
from urllib.parse import urlsplit

from . import fleet_client, memory_hub_client as hubc, run_grant_delivery as delivery

REFUSAL = "worker memory authority is unavailable"
dispatch_attempt: ContextVar[int | None] = ContextVar("worker_memory_attempt", default=None)
route_decision: ContextVar[str | None] = ContextVar("worker_memory_route", default=None)
active_path: ContextVar[Path | None] = ContextVar("worker_memory_active_path", default=None)


@dataclass
class Cleanup:
    client: hubc.MemoryHubClient
    fields: dict[str, str]
    delivery_path: Path | None = None
    invalidated: bool = False


_pending: dict[str, Cleanup] = {}
_pending_lock = Lock()


class LaunchRefusal(Exception):
    """The supervisor cannot prove the worker has usable memory authority."""


def _hub_endpoint(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    if not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise delivery.DeliveryRefusal("invalid worker grant Hub identity")
    return endpoint


def _cleanup(state: Cleanup) -> None:
    identity = "admission_id" if "admission_id" in state.fields else "decision_id"
    report = state.client.call("worker_cleanup", timeout=None, **state.fields)
    if report.get("status") != "invalidated" or report.get(identity) != state.fields[identity]:
        raise LaunchRefusal(REFUSAL)


def _finish_cleanup(state: Cleanup) -> None:
    if state.delivery_path is not None:
        try:
            delivery.cleanup(state.delivery_path)
        except delivery.CleanupRefusal:
            pass
        else:
            state.delivery_path = None
    if not state.invalidated:
        try:
            _cleanup(state)
        except (LaunchRefusal, HTTPException, hubc.HubRefusal, hubc.HubUnavailable):
            pass
        else:
            state.invalidated = True
    if state.delivery_path is not None or not state.invalidated:
        raise LaunchRefusal(REFUSAL)


def finish_previous(run_id: str | None) -> None:
    """Keep retries closed until both cleanup steps are confirmed."""
    if run_id is None:
        return
    with _pending_lock:
        previous = _pending.get(run_id)
        if previous is not None:
            _finish_cleanup(previous)
            del _pending[run_id]


@contextmanager
def authorize(decision_id: str | None, run_id: str | None, seat: str, attempt: int | None) -> Iterator[None]:
    """Admit, issue, deliver and invalidate one worker attempt."""
    if not decision_id or not run_id or attempt is None or attempt < 1:
        raise LaunchRefusal(REFUSAL)
    dispatch_fields = {"decision_id": decision_id, "run_id": run_id, "seat": seat, "attempt_id": str(attempt)}
    try:
        finish_previous(run_id)
        with delivery._open_runtime():
            pass
        settings = fleet_client.load_fleet_settings(strict=True, include_admin=False)
        client = hubc.MemoryHubClient(_hub_endpoint(settings["hub_url"]), settings["node_token"])
    except (
        fleet_client.FleetClientError,
        ValueError,
        OSError,
        HTTPException,
        delivery.DeliveryRefusal,
        hubc.HubConfigError,
        hubc.HubRefusal,
        hubc.HubUnavailable,
    ):
        raise LaunchRefusal(REFUSAL) from None
    cleanup_state = Cleanup(client, dispatch_fields)
    try:
        admitted = client.call("worker_admit", timeout=None, **dispatch_fields)
    except (HTTPException, hubc.HubRefusal, hubc.HubUnavailable) as error:
        if not isinstance(error, hubc.HubRefusal) or error.status >= 500:
            with _pending_lock:
                _pending[run_id] = cleanup_state
        raise LaunchRefusal(REFUSAL) from None
    admission = admitted.get("admission_id")
    if not isinstance(admission, str) or not admission:
        with _pending_lock:
            _pending[run_id] = cleanup_state
        raise LaunchRefusal(REFUSAL)
    cleanup_state.fields = {"admission_id": admission}
    try:
        reply = client.call("worker_issue", admission_id=admission)
        bearer = reply.pop("bearer", None)
        if reply.get("status") != "issued" or reply.get("admission_id") != admission or not isinstance(bearer, str):
            raise LaunchRefusal(REFUSAL)
        with delivery.stage(bearer, hub=client.hub_url) as path:
            state = active_path.set(path)
            try:
                yield
            finally:
                active_path.reset(state)
    except delivery.CleanupRefusal as caught:
        cleanup_state.delivery_path = caught.path
        raise LaunchRefusal(REFUSAL) from None
    except (HTTPException, delivery.DeliveryRefusal, hubc.HubRefusal, hubc.HubUnavailable):
        raise LaunchRefusal(REFUSAL) from None
    finally:
        with _pending_lock:
            _pending[run_id] = cleanup_state
            _finish_cleanup(cleanup_state)
            del _pending[run_id]


def environment(environ: dict[str, str], path: Path) -> dict[str, str]:
    """Drop credential sources from both inherited and seat-specific variables."""
    return {
        **{
            key: value
            for key, value in environ.items()
            if not key.startswith(("BRIGADE_FLEET_", "BRIGADE_MEMORY_HUB_", "BRIGADE_MESSAGES_"))
        },
        delivery.PATH_ENV: str(path),
    }


def worker_mode() -> bool:
    return delivery.PATH_ENV in os.environ


def worker_client(*, transport: hubc.Transport | None = None) -> hubc.MemoryHubClient:
    path = Path(os.environ.get(delivery.PATH_ENV, ""))
    try:
        bearer = delivery.resolve(path)
        return hubc.MemoryHubClient(_hub_endpoint(delivery.bound_hub(path)), bearer, transport=transport)
    except (ValueError, delivery.DeliveryRefusal, hubc.HubConfigError, hubc.HubUnavailable):
        raise hubc.HubRefusal(403, {"code": "worker_memory_refused", "error": REFUSAL}) from None


def refuse(args) -> int:
    message = {"code": "worker_memory_refused", "error": REFUSAL}
    print(json.dumps(message) if getattr(args, "json", False) else REFUSAL, file=sys.stderr)
    return 1


def dispatch(args, *, transport: hubc.Transport | None = None) -> int:
    try:
        client = worker_client(transport=transport)
        if args.memory_command == "search" and not args.include_archived:
            body = client.call("search", query=args.query, limit=min(args.limit, 20))
        elif args.memory_command == "hub" and args.memory_hub_command == "card":
            fields = {"card_id": args.card_id, "offset": args.offset}
            if args.scope is not None:
                fields["scope"] = args.scope
            body = client.call("card", **fields)
        else:
            raise hubc.HubRefusal(403, {"code": "worker_memory_refused", "error": REFUSAL})
    except (HTTPException, hubc.HubRefusal, hubc.HubUnavailable):
        return refuse(args)
    if getattr(args, "json", False):
        print(json.dumps(body))
    elif args.memory_command == "search":
        for match in body.get("matches", []):
            print(f"{match.get('card_id', '')} {match.get('title', '')}".rstrip())
    else:
        print(body.get("card", {}).get("text", ""), end="")
    return 0
