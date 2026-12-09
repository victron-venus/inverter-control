"""Exact, separate parser for the bounded in-process writer provenance schema."""

# Exact wire schemas reject bools/subclasses; explicit guards keep rejection paths clear.
# pylint: disable=unidiomatic-typecheck,too-many-boolean-expressions,too-many-return-statements

import ast
import math
import re

PREFIX = "Native D-Bus write timing: "
SCHEMA = "dbus-send-provenance-v1"
PAYLOAD_LIMIT = 32768
TOP = {
    "phase",
    "schema",
    "clock",
    "observed_at",
    "pid",
    "loop_native_tid",
    "sender",
    "send_returned",
    "underlying_send",
    "bus",
    "writer",
    "future",
    "modules",
    "modules_truncated",
}
HASH = re.compile(r"[0-9a-f]{64}")


def text(value, limit, optional=True):
    if value is None:
        return optional
    if type(value) is not str:
        return False
    return len(value) <= limit


def finite(value):
    try:
        return type(value) in (int, float) and value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def positive_int(value):
    return type(value) is int and value > 0


def digest(value):
    return type(value) is str and HASH.fullmatch(value) is not None


def descriptor(value, optional=False):
    if value is None:
        return optional
    return (
        type(value) is dict
        and set(value) == {"module", "qualname"}
        and text(value["module"], 256)
        and text(value["qualname"], 256)
    )


def role(value, empty_allowed=False):
    if (
        type(value) is not dict
        or set(value) != {"class", "mro", "mro_truncated"}
        or type(value["mro"]) is not list
        or len(value["mro"]) > 8
        or type(value["mro_truncated"]) is not bool
        or (value["mro_truncated"] and len(value["mro"]) != 8)
        or not all(descriptor(item) for item in value["mro"])
    ):
        return False
    if not value["mro"]:
        return empty_allowed and value["class"] is None and not value["mro_truncated"]
    return value["class"] == value["mro"][0]


def code(value):
    if type(value) is not dict:
        return False
    if value.get("status") in {"no_python_code", "code_budget_exceeded"}:
        return set(value) == {"status"}
    return (
        set(value) == {"status", "format", "python", "sha256"}
        and value["status"] == "captured_python_code"
        and value["format"] == "python-marshal-v4-sha256"
        and type(value["python"]) is str
        and re.fullmatch(r"\d{1,2}\.\d{1,2}", value["python"], re.ASCII) is not None
        and digest(value["sha256"])
    )


def module(value):
    base = {"module", "file", "spec_origin", "status"}
    if not module_fields_valid(value, base):
        return False
    return module_status_valid(value, base)


def module_fields_valid(value, base):
    return (
        type(value) is dict
        and base.issubset(value)
        and text(value["module"], 256, False)
        and text(value["file"], 512)
        and text(value["spec_origin"], 512)
    )


def module_allowed(value):
    return value["module"] in {
        "builtins",
        "_asyncio",
        "inverter_control.dbus_native",
    } or value["module"].startswith(("dbus_fast.", "asyncio."))


def module_status_valid(value, base):
    status = value["status"]
    allowed = module_allowed(value)
    if status == "module_not_allowlisted":
        return (
            not allowed
            and set(value) == base
            and value["file"] is None
            and value["spec_origin"] is None
        )
    if not allowed:
        return False
    if status == "module_not_loaded":
        return set(value) == base and value["file"] is None and value["spec_origin"] is None
    if status in {
        "no_bounded_file_path",
        "not_regular_file",
        "file_budget_exceeded",
        "file_changed_during_read",
    }:
        return set(value) == base
    if status == "file_unavailable":
        return file_unavailable_valid(value, base)
    return current_file_valid(value, base)


def file_unavailable_valid(value, base):
    return (
        set(value) == base | {"error_type"}
        and text(value["error_type"], 256, False)
        and re.fullmatch(r"[A-Za-z_]\w*", value["error_type"], re.ASCII) is not None
    )


def current_file_valid(value, base):
    return (
        value["status"] == "current_file_hashed"
        and set(value) == base | {"bytes", "current_file_sha256", "loaded_bytes_verified"}
        and type(value["file"]) is str
        and type(value["bytes"]) is int
        and 0 <= value["bytes"] <= 4 * 1024 * 1024
        and digest(value["current_file_sha256"])
        and value["loaded_bytes_verified"] is False
    )


def header_valid(value):
    """Require the exact top-level identity, clock, and sender fields."""
    return (
        type(value) is dict
        and set(value) == TOP
        and value["phase"] == "writer_provenance"
        and value["schema"] == SCHEMA
        and value["clock"] == "monotonic"
        and finite(value["observed_at"])
        and positive_int(value["pid"])
        and positive_int(value["loop_native_tid"])
        and text(value["sender"], 128)
        and (
            value["sender"] is None
            or re.fullmatch(r":\d+\.\d+", value["sender"], re.ASCII) is not None
        )
        and type(value["send_returned"]) is bool
        and type(value["modules_truncated"]) is bool
    )


def send_valid(send):
    """Require the exact underlying send descriptor."""
    return (
        type(send) is dict
        and set(send) == {"module", "qualname", "bound_callable_type", "code"}
        and text(send["module"], 256)
        and text(send["qualname"], 256)
        and descriptor(send["bound_callable_type"])
        and code(send["code"])
    )


def roles_valid(value):
    """Require consistent bus, writer, and future role records."""
    if not all(
        role(
            value[name],
            empty_allowed=name == "future" and not value["send_returned"],
        )
        for name in ("bus", "writer", "future")
    ):
        return False
    return bool(value["send_returned"] or not value["future"]["mro"])


def modules_valid(value, send):
    """Require the exact bounded module list derived from the role records."""
    modules = [send["module"]] if send["module"] else []
    for name in ("bus", "writer", "future"):
        for item in value[name]["mro"]:
            if item["module"] and item["module"] not in modules:
                modules.append(item["module"])
    rows = value["modules"]
    return (
        type(rows) is list
        and len(rows) <= 8
        and all(module(item) for item in rows)
        and [item["module"] for item in rows] == modules[:8]
        and value["modules_truncated"] == (len(modules) > 8)
        and sum(item.get("bytes", 0) for item in rows) <= 8 * 1024 * 1024
        and len(repr(value).encode("utf-8")) <= PAYLOAD_LIMIT
    )


def validate_provenance(value):
    """Return an exact record or None. Never call a disk hash loaded-code proof."""
    try:
        if not header_valid(value):
            return None
        send = value["underlying_send"]
        if not send_valid(send) or not roles_valid(value) or not modules_valid(value, send):
            return None
        return value
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None


def parse_provenance(line):
    """Parse only the provenance phase; native timing schemas remain independent."""
    if PREFIX not in line:
        return None
    payload = line.split(PREFIX, 1)[1].removesuffix("\n").removesuffix("\r")
    try:
        if len(payload.encode("utf-8")) > PAYLOAD_LIMIT:
            return None
        tree = ast.parse(payload.strip(), mode="eval")
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = [ast.literal_eval(key) for key in node.keys]
                if not all(type(key) is str for key in keys) or len(set(keys)) != len(keys):
                    return None
        return validate_provenance(ast.literal_eval(tree))
    except (
        SyntaxError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        return None
