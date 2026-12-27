import asyncio
import dataclasses
import logging
import time

from collections.abc import Iterator
from typing import Any

import aiohttp
import jinja2

from jinja2 import meta as jinja2_meta
from qtoggleserver.conf import metadata
from qtoggleserver.core import ports as core_ports
from qtoggleserver.lib import polled
from qtoggleserver.peripherals import PeripheralPort
from qtoggleserver.utils import expressions as expressions_utils
from qtoggleserver.utils import json as json_utils
from qtoggleserver.utils import template as template_utils

from . import params


DEFAULT_TIMEOUT = 10  # seconds

# Details that tell one read request from another
READ_REQUEST_FIELDS = ["cookies", "headers", "method", "params", "query", "request_body", "url"]

# Placeholders that belong to a port, so a read request using them is made once per port
PORT_PLACEHOLDERS = {"attrs", "port", "value"}

# Request field holding the port a read request is made for, when it is made for a single port
PORT_ID_FIELD = "_port_id"


def drop_nulls(details: dict[str, Any]) -> dict[str, Any]:
    """Leave out the null values, as a null means dropping an inherited value."""
    return {k: v for k, v in details.items() if v is not None}


class Variables:
    """The variables, as templates see them. Not a dict, whose methods would hide variables such as `items`."""

    def __init__(self, values: dict[str, Any]) -> None:
        self._values: dict[str, Any] = values

    def __getitem__(self, name: str) -> Any:
        # Using a missing variable is an error, as an empty text would lead to a wrong request
        return self._values.get(name, jinja2.StrictUndefined(f'variable "{name}" is not set'))


def iter_strings(obj: Any) -> Iterator[str]:
    """Yield every string in `obj`, dict keys included, as any of them may hold placeholders."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from iter_strings(k)
            yield from iter_strings(v)
    elif isinstance(obj, list):
        for e in obj:
            yield from iter_strings(e)


@dataclasses.dataclass
class Response:
    status: int
    body: str
    json: Any
    headers: dict[str, Any]


class GenericHTTPClient(polled.PolledPeripheral):
    DISPLAY_NAME = "Generic HTTP Client"
    DESCRIPTION = "Reads and writes ports through HTTP requests."

    # We refresh only the written port's read request ourselves, instead of polling all of them
    POLL_AFTER_WRITE = False

    PARAMS = params.PARAMS

    logger = logging.getLogger(__name__)

    def __init__(
        self,
        *,
        variables: dict[str, Any] | None = None,
        read: dict[str, Any] | None = None,
        write: dict[str, Any] | None = None,
        auth: dict[str, Any] | None = None,
        ignore_response_code: bool = False,
        ignore_invalid_cert: bool = False,
        timeout: int = DEFAULT_TIMEOUT,
        ports: dict[str, dict[str, Any]],
        **kwargs,
    ) -> None:
        # Without a read section, our ports have to read from an URL of their own, or be write-only
        self.read_details: dict[str, Any] | None = drop_nulls(read) if read is not None else None
        if self.read_details is not None:
            if self.read_details.get("url") is None:
                raise ValueError("The read section needs a URL")
            self.read_details.setdefault("method", "GET")

        self.write_details: dict[str, Any] = drop_nulls(write or {})
        if self.read_details is not None:
            self.write_details.setdefault("url", self.read_details["url"])
        self.write_details.setdefault("method", "POST")

        # Every port that can be written needs a write URL, merged the same way as when it gets written
        without_url = [
            id_
            for id_, details in ports.items()
            if details.get("writable", details.get("write") is not None)
            and drop_nulls({**self.write_details, **(details.get("write") or {})}).get("url") is None
        ]
        if without_url:
            raise ValueError(f"Ports {', '.join(without_url)} need a write URL")

        self.variables: Variables = Variables(variables or {})
        self.auth: dict[str, str] = auth or {}
        self.auth.setdefault("type", "none")
        self.ignore_response_code: bool = ignore_response_code
        self.ignore_invalid_cert: bool = ignore_invalid_cert
        self.timeout: int = timeout
        self.port_details: dict[str, dict[str, Any]] = ports

        # Read requests, keyed so that ports wanting the very same one share it
        self.read_requests: dict[str, dict[str, Any]] = {}
        self.port_read_keys: dict[str, str] = {}
        if self.read_details is not None and not self.uses_port_placeholders(self.read_details):
            # Keep our own request even when no port reads from it, as it tells us whether the device is still there.
            # One that needs a port can't be made on its own, though.
            self.read_requests[self.make_read_key(self.read_details)] = self.read_details
        for id_, details in ports.items():
            port_read = details.get("read")
            if port_read is None:
                continue

            # Our own read section supplies the defaults, and a null drops one of them
            request = drop_nulls({**(self.read_details or {}), **port_read})
            request.setdefault("method", "GET")
            if request.get("url") is None:
                raise ValueError(f"Port {id_} has a read section without an URL and there is none to inherit")

            if self.uses_port_placeholders(request):
                request[PORT_ID_FIELD] = id_

            key = self.make_read_key(request)
            self.read_requests.setdefault(key, request)
            self.port_read_keys[id_] = key

        self.last_responses: dict[str, Response] = {}
        self.read_failures: dict[str, int] = {}  # failures in a row, by request key
        # Requests with the same key go one at a time, so their responses are always kept in the order they were made
        self.read_locks: dict[str, asyncio.Lock] = {key: asyncio.Lock() for key in self.read_requests}

        super().__init__(**kwargs)

    async def make_port_args(self) -> list[dict[str, Any] | type[core_ports.BasePort]]:
        from .ports import GenericHTTPPort

        port_args = []
        for id_, details in self.port_details.items():
            port_args.append({"driver": GenericHTTPPort, "id": id_, **details})

        return port_args

    async def get_common_context(self) -> dict[str, Any]:
        eval_context = await expressions_utils.build_context(int(time.time() * 1000))

        return {
            "vars": self.variables,
            "peripheral_name": self.get_name(),
            "metadata": metadata.get_all(),
            "device_attrs": eval_context.device_attrs,
            "port_values": eval_context.port_values,
            "port_read_values": eval_context.port_read_values,
            "port_written_values": eval_context.port_written_values,
            "port_attrs": eval_context.port_attrs,
        }

    @staticmethod
    def make_read_key(details: dict[str, Any]) -> str:
        """Identify a read request, so that ports wanting the very same one share it."""
        fields = [*READ_REQUEST_FIELDS, PORT_ID_FIELD]

        return json_utils.dumps({f: details[f] for f in fields if f in details}, sort_keys=True)

    @staticmethod
    def uses_port_placeholders(details: dict[str, Any]) -> bool:
        """Tell whether a read request uses any of the placeholders that belong to a port."""
        env = template_utils.get_native_env()
        fields = [details[f] for f in READ_REQUEST_FIELDS if f in details]

        return any(
            jinja2_meta.find_undeclared_variables(env.parse(s)) & PORT_PLACEHOLDERS for s in iter_strings(fields)
        )

    def get_last_response(self, port_id: str) -> Response | None:
        """Last response of the read request made for the given port."""
        key = self.port_read_keys.get(port_id)

        return self.last_responses.get(key) if key is not None else None

    async def poll(self) -> None:
        keys = []
        for key in self.read_requests:
            if self.wants_read_request(key):
                keys.append(key)
            else:
                # Forget what we knew, so the port doesn't come back with a stale value once enabled again
                self.last_responses.pop(key, None)
                self.read_failures.pop(key, None)

        if not keys:
            return

        errors = await self.fetch(keys)
        if len(errors) == len(keys):
            # Nothing could be read, so fail the poll and leave logging and going offline to the poll loop
            if len(errors) == 1:
                raise next(iter(errors.values()))

            names = ", ".join(self.get_read_request_name(key) for key in errors)
            raise ExceptionGroup(f"every read request failed: {names}", list(errors.values()))

        # One failing request shouldn't hide the ports that read from the other ones
        for key, error in errors.items():
            self.log_read_error(key, error)

    def wants_read_request(self, key: str) -> bool:
        """Tell whether a read request is worth making, as one made for a single port needs that port enabled."""
        port_id = self.read_requests[key].get(PORT_ID_FIELD)
        if port_id is None:
            return True

        port = self.get_port(port_id)
        return port is not None and port.is_enabled()

    def get_read_request_name(self, key: str) -> str:
        """Name a read request in log lines, telling apart the ones made for a single port."""
        details = self.read_requests[key]
        port_id = details.get(PORT_ID_FIELD)

        return f"{details['url']} (for port {port_id})" if port_id is not None else details["url"]

    async def fetch(self, keys: list[str], count_failures: bool = True) -> dict[str, Exception]:
        """Make the given read requests in parallel and keep their responses, returning the errors by key."""
        async with aiohttp.ClientSession() as session:
            context = await self.get_common_context()
            results = await asyncio.gather(*(self.fetch_one(session, key, context, count_failures) for key in keys))

        return {key: error for key, error in zip(keys, results, strict=True) if error is not None}

    async def fetch_one(
        self, session: aiohttp.ClientSession, key: str, context: dict[str, Any], count_failures: bool
    ) -> Exception | None:
        """Make a read request and keep its response, returning the error if it fails."""
        # The response is kept while still holding the lock, so a newer one can't be overwritten by this one
        async with self.read_locks[key]:
            try:
                response = await self.read_request(session, key, context)
            except Exception as e:
                if count_failures:
                    self.read_failures[key] = self.read_failures.get(key, 0) + 1
                    # Keep the last response for as many failures as the peripheral tolerates before going offline
                    if self.read_failures[key] > self._retry_count:
                        self.last_responses.pop(key, None)

                return e

            self.read_failures.pop(key, None)
            self.last_responses[key] = response

        return None

    def log_read_error(self, key: str, error: Exception) -> None:
        """Log a failed read request, keeping a request that stays broken from flooding the log."""
        name = self.get_read_request_name(key)
        if self.read_failures.get(key) == 1:
            self.error("read request to %s failed: %s", name, error, exc_info=error)
        else:
            self.debug("read request to %s still failing: %s", name, error)

    async def read_request(self, session: aiohttp.ClientSession, key: str, context: dict[str, Any]) -> Response:
        details = self.read_requests[key]
        port_id = details.get(PORT_ID_FIELD)
        if port_id is not None:
            port = self.get_port(port_id)
            if port is None:
                raise ValueError(f"Port {port_id} isn't loaded")

            context = context | await self.get_placeholders_context(port)

        request_params = await self.prepare_request(details, context)
        self.debug("read request %s %s", request_params["method"], request_params["url"])
        async with session.request(**request_params) as response:
            data = await response.read()
            body = data.decode()

            # Attempt to decode JSON but don't worry at all if that is not possible
            try:
                json_ = json_utils.loads(body)
            except Exception:
                json_ = None

            return Response(status=response.status, body=body, json=json_, headers=dict(response.headers))

    async def write_port_value(
        self, port: PeripheralPort, request_details: dict[str, Any], context: dict[str, Any]
    ) -> None:
        # Our own write section supplies the defaults, and a null drops one of them
        details = drop_nulls({**self.write_details, **request_details})
        details.setdefault("method", "POST")

        context = await self.get_common_context() | await self.get_placeholders_context(port) | context

        async with aiohttp.ClientSession() as session:
            request_params = await self.prepare_request(details, context)
            self.debug("write request %s %s", request_params["method"], request_params["url"])
            async with session.request(**request_params) as response:
                try:
                    _ = await response.read()
                except Exception as e:
                    self.error("write request failed: %s", e, exc_info=True)

                if response.status != 200 and not self.ignore_response_code:
                    raise core_ports.PortWriteError(f"Write request failed with status code {response.status}")

        # The write went through, so a failed refresh is only worth a log line, never a failed write
        key = self.port_read_keys.get(port.get_initial_id())
        if key is not None:
            try:
                errors = await self.fetch([key], count_failures=False)
            except Exception as e:
                errors = {key: e}

            for error in errors.values():
                self.warning("read request after writing %s failed: %s", port.get_id(), error)

    async def prepare_request(self, details: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        headers = dict(details.get("headers") or {})
        request_body = details.get("request_body")
        if request_body is not None:
            request_body = await self.replace_placeholders_rec(request_body, context)

        if request_body is not None and not isinstance(request_body, str):  # assuming JSON body
            request_body = json_utils.dumps(request_body)
            headers.setdefault("Content-Type", "application/json")

        auth = None
        if self.auth["type"] == "basic":
            auth = aiohttp.BasicAuth(self.auth.get("username", ""), self.auth.get("password", ""))

        url = details["url"]
        if details.get("query"):
            # Don't use `urlencode` because we don't want our special characters to be encoded, as they might be part
            # of a template.
            query_str = "&".join(f"{k}={v}" for k, v in details["query"].items())
            url = url + "?" + query_str
        url = await self.replace_placeholders_rec(url, context)

        d = {"method": details["method"], "url": url, "ssl": not self.ignore_invalid_cert, "timeout": self.timeout}

        if "params" in details:
            d["params"] = await self.replace_placeholders_rec(details["params"], context)

        if headers:
            d["headers"] = await self.replace_placeholders_text(headers, context)

        if "cookies" in details:
            d["cookies"] = await self.replace_placeholders_text(details["cookies"], context)

        if request_body is not None:
            d["data"] = request_body

        if auth:
            d["auth"] = auth

        return d

    async def get_placeholders_context(self, port: core_ports.BasePort) -> dict[str, Any]:
        context = {"port": port, "value": port.get_last_read_value(), "attrs": await port.get_attrs()}

        return context

    async def replace_placeholders_text(self, details: dict[str, Any], context: dict[str, Any]) -> dict[str, str]:
        """Replace the placeholders of a flat dictionary whose values must stay text, such as `1.10`."""
        result = {}
        for k, v in details.items():
            value = await self.replace_placeholders_rec(v, context)
            if not isinstance(value, str):
                value = await template_utils.render(str(v), context)
            result[str(await self.replace_placeholders_rec(k, context))] = value

        return result

    async def replace_placeholders_rec(self, obj: Any, context: dict[str, Any]) -> Any:
        if isinstance(obj, dict):
            return {
                await self.replace_placeholders_rec(k, context): await self.replace_placeholders_rec(v, context)
                for k, v in obj.items()
            }
        elif isinstance(obj, list):
            return [await self.replace_placeholders_rec(e, context) for e in obj]
        elif isinstance(obj, str):
            value = await template_utils.render_native(obj, context)
            if isinstance(value, jinja2.StrictUndefined):
                str(value)  # raises the error that names the missing variable
            return value
        else:
            return obj
