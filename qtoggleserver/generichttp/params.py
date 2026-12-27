"""Definitions of the params of the generic HTTP client, as attribute definitions."""

from typing import Any

from qtoggleserver.core import ports as core_ports


_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


def _make_map_attrdef(display_name: str, description: str, numbers: bool = True) -> dict[str, Any]:
    text = {"type": "string", "display_name": "Value"}
    text_or_number = {
        "type": "union",
        "display_name": "Value",
        "variants": [{"type": "string"}, {"type": "number"}],
    }

    return {
        "type": "object",
        "display_name": display_name,
        "description": description,
        "keys": {"type": "string", "display_name": "Name"},
        "values": text_or_number if numbers else text,
    }


# What read and write requests are made of, for the peripheral and for ports. No defaults here: for a port, they would
# replace the values that it inherits.
_REQUEST_ATTRDEFS = {
    "url": {
        "type": "string",
        "display_name": "URL",
        "description": "May have placeholders, as may all fields below except for the method.",
        "min": 1,
    },
    "method": {
        "type": "string",
        "display_name": "Method",
        "choices": [{"value": m} for m in _METHODS],
    },
    "query": _make_map_attrdef("Raw Query Arguments", "Added to the URL as they are, without encoding."),
    "params": _make_map_attrdef("Query Arguments", "Added to the URL, with special characters encoded."),
    "headers": _make_map_attrdef("Headers", "HTTP headers sent with the request.", numbers=False),
    "cookies": _make_map_attrdef("Cookies", "Cookies sent with the request."),
    "request_body": {
        "type": "union",
        "display_name": "Request Body",
        "description": "A text is sent as it is. Anything else is sent as JSON.",
        "variants": [{"type": "string", "display_name": "Text"}, {"display_name": "JSON"}],
    },
}


def _make_port_request_attrdefs() -> dict[str, dict[str, Any]]:
    # A null drops what the port would inherit; there is no request without a URL, though
    return {n: d if n == "url" else d | {"nullable": True} for n, d in _REQUEST_ATTRDEFS.items()}


def _make_raw_value_attrdef(display_name: str, description: str) -> dict[str, Any]:
    variants = [{"type": "boolean"}, {"type": "number"}, {"type": "string"}]

    return {
        "type": "union",
        "display_name": display_name,
        "description": description,
        "variants": [*variants, {"type": "list", "items": {"type": "union", "variants": variants}}],
    }


_PORT_ATTRDEFS = {
    "type": {
        "type": "string",
        "display_name": "Type",
        "choices": [
            {"value": core_ports.TYPE_BOOLEAN, "display_name": "Boolean"},
            {"value": core_ports.TYPE_NUMBER, "display_name": "Number"},
        ],
        "default": core_ports.TYPE_BOOLEAN,
    },
    "writable": {
        "type": "boolean",
        "display_name": "Writable",
        "description": "By default, a port is writable if it has a write request.",
    },
    "min": {"type": "number", "display_name": "Minimum", "description": "Only for number ports."},
    "max": {"type": "number", "display_name": "Maximum", "description": "Only for number ports."},
    "integer": {
        "type": "boolean",
        "display_name": "Integer",
        "description": "Only for number ports.",
        "default": False,
    },
    "step": {"type": "number", "display_name": "Step", "description": "Only for number ports."},
    "read": {
        "type": "object",
        "display_name": "Read",
        "description": (
            "How to find the value of the port in a response. A URL is only needed if it differs from the one of the "
            "peripheral. Without this section, the port shows the last value written to it."
        ),
        "properties": {
            "json_path": {
                "type": "string",
                "display_name": "JSON Path",
                "description": "Where the value is in a JSON response, as a JSON pointer such as /path/to/field.",
            },
            "body_regex": {
                "type": "string",
                "display_name": "Body Pattern",
                "description": (
                    "A regular expression that finds the value from the start of the response. Its first group is the "
                    "value, or the whole match if it has no groups. Not used together with a JSON path."
                ),
            },
            "true_value": _make_raw_value_attrdef(
                "True Value",
                "The value, or the list of values, that mean true. The others mean false. Only for boolean ports.",
            ),
            "false_value": _make_raw_value_attrdef(
                "False Value",
                "The value, or the list of values, that mean false. The others mean true. Needs an empty true value.",
            ),
            **_make_port_request_attrdefs(),
        },
        "nullable": True,
    },
    "write": {
        "type": "object",
        "display_name": "Write",
        "description": "How to write the value. What is missing here comes from the write request of the peripheral.",
        "properties": _make_port_request_attrdefs(),
        "nullable": True,
    },
}


PARAMS = {
    "variables": _make_map_attrdef(
        "Variables",
        "Values that placeholders can use, such as {{vars.host}}. Useful when a profile gives the ports or requests.",
    )
    | {"group": "Requests", "order": 5},
    "read": {
        "type": "object",
        "display_name": "Read Request",
        "description": "Made at each poll. Ports find their values in its response.",
        "group": "Requests",
        "order": 10,
        "properties": _REQUEST_ATTRDEFS
        | {
            "url": _REQUEST_ATTRDEFS["url"] | {"required": True},
            "method": _REQUEST_ATTRDEFS["method"] | {"default": "GET"},
        },
    },
    "write": {
        "type": "object",
        "display_name": "Write Request",
        "description": "Made when a port is written. Without a URL, it goes to the one of the read request.",
        "group": "Requests",
        "order": 20,
        "properties": _REQUEST_ATTRDEFS | {"method": _REQUEST_ATTRDEFS["method"] | {"default": "POST"}},
    },
    "auth": {
        "type": "object",
        "display_name": "Authentication",
        "group": "Requests",
        "order": 30,
        "properties": {
            "type": {
                "type": "string",
                "display_name": "Type",
                "choices": [
                    {"value": "none", "display_name": "None"},
                    {"value": "basic", "display_name": "Username and Password"},
                ],
                "default": "none",
            },
            "username": {"type": "string", "display_name": "Username"},
            "password": {"type": "string", "display_name": "Password", "sensitive": True},
        },
    },
    "timeout": {
        "display_name": "Timeout",
        "description": "How long to wait for a response.",
        "unit": "seconds",
        "min": 1,
        "group": "Requests",
        "order": 40,
    },
    "ignore_response_code": {
        "display_name": "Ignore Response Code",
        "description": "Use the response even if its status code tells about an error.",
        "group": "Requests",
        "order": 50,
    },
    "ignore_invalid_cert": {
        "display_name": "Ignore Invalid Certificate",
        "description": "Accept HTTPS servers whose certificate can't be checked. This is not secure.",
        "group": "Requests",
        "order": 60,
    },
    "ports": {
        "type": "object",
        "display_name": "Ports",
        "group": "Ports",
        "order": 200,
        "keys": {"type": "string", "display_name": "Port ID", "pattern": core_ports.ID_PATTERN},
        "values": {"type": "object", "properties": _PORT_ATTRDEFS},
    },
}
