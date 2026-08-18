import httpx
import json
import logging
import sys
import time

from argparse import ArgumentParser
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Clixon MCP Server")
logger = logging.getLogger(__name__)

_config_cache: dict = {}
_config_url: str = ""
_args = None

YANG_JSON = "application/yang-data+json"
JSON_HEADERS = {"Accept": YANG_JSON, "Content-Type": YANG_JSON}
CONNECTION_OPERATIONS = ("OPEN", "CLOSE", "RECONNECT")
PUSH_TYPES = ("NONE", "VALIDATE", "COMMIT")
ACTIONS_TYPES = ("NONE", "CHANGE", "FORCE", "DELETE")
DEVICE_CONFIG_TYPES = ("RUNNING", "CANDIDATE", "ACTIONS", "SYNCED", "TRANSIENT")
DATASTORE_FORMATS = ("xml", "json", "text", "cli")


def _get_auth():
    if _args and _args.restconf_username:
        return (_args.restconf_username, _args.restconf_password)
    return None


def _restconf_get(path: str):
    """
    Make an authenticated RESTCONF GET request.
    """

    logger.info(f"Making RESTCONF GET request to path: {path}")

    return httpx.get(
        f"{_args.restconf_url}{path}",
        headers={"Accept": "application/yang-data+json"},
        auth=_get_auth(),
        verify=_args.restconf_verify_ssl,
        timeout=30,
    )


def _restconf_post(path, json_body):
    """
    Make an authenticated RESTCONF POST request.
    """

    logger.info(
        f"Making RESTCONF POST request to path: {path} with body: {json.dumps(json_body)}"
    )

    return httpx.post(
        f"{_args.restconf_url}{path}",
        headers={"Content-Type": "application/yang-data+json"},
        json=json_body,
        auth=_get_auth(),
        verify=_args.restconf_verify_ssl,
        timeout=30,
    )


def _json_or_text(response: httpx.Response):
    if response.status_code == 204 or not response.content:
        return {"status": response.status_code, "ok": True}
    try:
        return response.json()
    except ValueError:
        return response.text


def _restconf_base_url() -> str:
    return (_config_url or (_args.restconf_url if _args else "")).rstrip("/")


def _generic_restconf_url(path: str) -> str:
    base_url = _restconf_base_url()
    normalized_path = f"/{path.lstrip('/')}"

    if base_url.endswith("/data") and normalized_path.startswith("/data"):
        normalized_path = normalized_path.removeprefix("/data") or "/"
    elif base_url.endswith("/data") and normalized_path.startswith("/operations"):
        base_url = base_url.removesuffix("/data")

    return f"{base_url}{normalized_path}"


def _restconf_error_detail(response: httpx.Response) -> str:
    try:
        error = response.json().get("ietf-restconf:errors", {}).get("error", {})
    except ValueError:
        return response.text.strip()

    if isinstance(error, list):
        error = error[0] if error else {}

    detail = " ".join(
        str(error[key])
        for key in ("error-tag", "error-app-tag", "error-message")
        if error.get(key)
    )
    return detail or response.text.strip()


def _check_response(response: httpx.Response) -> httpx.Response:
    if response.is_error:
        detail = _restconf_error_detail(response) or response.reason_phrase
        raise RuntimeError(f"HTTP {response.status_code}: {detail}")
    return response


def _generic_restconf_request(method: str, path: str, json_body: dict | None = None) -> httpx.Response:
    logger.info("Making generic RESTCONF %s request to path: %s", method.upper(), path)

    return httpx.request(
        method.upper(),
        _generic_restconf_url(path),
        headers=JSON_HEADERS,
        json=json_body,
        auth=_get_auth(),
        verify=_args.restconf_verify_ssl,
        timeout=60,
    )


def _generic_restconf_post(path: str, json_body: dict | None = None) -> httpx.Response:
    return _generic_restconf_request("POST", path, json_body or {})


def _enum_choice(name: str, value: str, allowed: tuple[str, ...]) -> str:
    choice = (value or "").strip().upper()
    if choice not in allowed:
        raise ValueError(f"unsupported {name} '{value}'. Supported: {', '.join(allowed)}.")
    return choice


def _device_selector(device: str = "*", is_group: bool = False) -> dict:
    return {"device-group" if is_group else "device": device or "*"}


def _controller_rpc(rpc_name: str, inputs: dict | None = None):
    response = _generic_restconf_post(
        f"/operations/clixon-controller:{rpc_name}",
        {"clixon-controller:input": inputs or {}},
    )
    _check_response(response)
    return _json_or_text(response)


def _transaction_row(transaction_json: dict) -> dict:
    transaction = transaction_json.get("clixon-controller:transaction", [{}])
    return transaction[0] if isinstance(transaction, list) else transaction


def _is_terminal_transaction(transaction: dict) -> bool:
    result = (transaction.get("result") or "").upper()
    state = (transaction.get("state") or "").upper()
    return result in {"SUCCESS", "FAILED", "ERROR"} or state == "DONE"


def _wait_for_transaction(tid: int | str, timeout_seconds: int, interval_seconds: float = 1.0) -> dict:
    deadline = time.monotonic() + max(1, int(timeout_seconds))
    last = {"tid": str(tid), "state": "TIMEOUT", "result": "TIMEOUT"}

    while time.monotonic() <= deadline:
        response = _generic_restconf_request(
            "GET", f"/data/clixon-controller:transactions/transaction={tid}"
        )
        _check_response(response)
        last = _transaction_row(response.json())
        if _is_terminal_transaction(last):
            return last
        time.sleep(interval_seconds)

    return last


def _maybe_wait(result, wait: bool, timeout_seconds: int):
    if not wait or not isinstance(result, dict):
        return result

    output = result.get("clixon-controller:output", result.get("output", result))
    tid = output.get("tid") if isinstance(output, dict) else None
    if tid is not None:
        result["transaction"] = _wait_for_transaction(tid, timeout_seconds)
    return result


def _device_rpc(device_name, config):
    """
    Send a device RPC and return the transaction ID.
    """

    rpc_json = {
        "clixon-controller:input": {
            "device": device_name,
            "config": config,
        }
    }

    logger.info(f"RPC to {device_name}: {config}")

    response = _restconf_post("/operations/clixon-controller:device-rpc", rpc_json)
    response.raise_for_status()

    tid = response.json().get("clixon-controller:output", {}).get("tid")

    if not tid:
        logger.error("RPC response did not contain transaction ID")
        return "Error: RPC response did not contain transaction ID"

    logger.info(f"RPC initiated successfully, transaction ID: {tid}")

    return tid


def parse_args():
    parser = ArgumentParser(description="Clixon MCP Server")
    parser.add_argument(
        "--restconf-url",
        default="https://localhost:8443/restconf/data",
        help="Default RESTCONF URL to fetch config from (default: https://localhost:8443/restconf/data)",
    )
    parser.add_argument(
        "--restconf-username",
        default="",
        help="HTTP basic auth username for RESTCONF (optional)",
    )
    parser.add_argument(
        "--restconf-password",
        default="",
        help="HTTP basic auth password for RESTCONF (optional)",
    )
    parser.add_argument(
        "--restconf-verify-ssl",
        action="store_true",
        help="Whether to verify SSL certificates when fetching RESTCONF config (default: False)",
    )

    return parser.parse_args()


@mcp.tool()
def fetch_config() -> str:
    """
    Fetch network device configuration via RESTCONF.
    """

    global _config_cache, _config_url

    try:
        response = _restconf_get("/data")
        response.raise_for_status()
        _config_cache = response.json()
        _config_url = _args.restconf_url

        logger.info(f"Configuration fetched successfully from {_config_url}")

        return json.dumps(_config_cache, indent=2)
    except Exception as e:
        logger.error(f"Error fetching config from {_args.restconf_url}: {e}")
        return f"Error fetching config: {e}"


@mcp.tool()
def get_config() -> str:
    """
    Return the currently cached RESTCONF configuration.

    Call fetch_config first to load configuration from a device.
    """

    if not _config_cache:
        return "No configuration cached. Use fetch_config to load from a device."

    logger.info("Returning cached configuration")

    return json.dumps(_config_cache, indent=2)


@mcp.tool()
def get_config_path(path: str) -> str:
    """
    Extract a specific section from the cached configuration by dot-separated
    path. Call fetch_config first to load configuration from a device.

    Args:
        path: Dot-separated path into the config, e.g.
              "ietf-interfaces:interfaces" or
              "ietf-interfaces:interfaces.interface"
    """

    if not _config_cache:
        return "No configuration cached. Use fetch_config to load from a device."

    current = _config_cache

    for key in path.split("."):
        if isinstance(current, dict) and key in current:
            current = current[key]
        elif isinstance(current, list) and key.isdigit() and int(key) < len(current):
            current = current[int(key)]
        else:
            return f"Path '{path}' not found in configuration."

    logger.info(f"Extracted config path '{path}' successfully")

    return json.dumps(current, indent=2) if not isinstance(current, str) else current


@mcp.tool()
def get_config_url() -> str:
    """
    Return the RESTCONF URL used to fetch the configuration.
    """

    logger.info("Returning RESTCONF URL used for fetching configuration")

    return (
        _config_url
        if _config_url
        else "No RESTCONF URL set. Use fetch_config to load from a device."
    )


@mcp.tool()
def set_config_url(url: str) -> str:
    """
    Set the RESTCONF URL to be used for fetching configuration.
    """

    global _config_url

    _config_url = url

    logger.info(f"RESTCONF URL set to: {_config_url}")

    return f"RESTCONF URL set to: {_config_url}"


@mcp.tool()
def get_schema():
    """
    Get the YANG schema from the RESTCONF API.

    After this tool is called, use poll_transaction with the returned transaction ID to
    fetch the result once the transaction is complete.

    Use the schemas to learn which RPC calls are supported by the device and
    how to structure the RPC input for get_rpc.
    """

    return get_rpc("", "get-schema", {"schema-name": "all"})


@mcp.tool()
def get_rpc(device_name: str, rpc_name: str, rpc_args: dict = None):
    """
    Run get_config as a first step.

    Get device information using an RPC call to the RESTCONF API.

    After this tool is called, use poll_transaction with the returned transaction ID to
    fetch the result once the transaction is complete.

    This function will return the tid (transaction ID) of the initiated RPC
    call, which can be used to poll for the result.

    Parameters:
    - device_name: The name of the device to run the RPC on.
    - rpc_name: The name of the RPC to run, e.g. "get-bgp-neighbor-information".
    - rpc_args: A dictionary of arguments to pass to the RPC, structured according to the device's YANG model for the RPC input.
    """

    try:
        logger.info(
            f"Initiating RPC '{rpc_name}' on device '{device_name}' with arguments: {rpc_args}"
        )

        return _device_rpc(device_name, {rpc_name: rpc_args})
    except Exception as e:
        logger.error(f"Error during RPC call: {e}")
        return f"Error during RPC call: {e}"


@mcp.tool()
def get_state(device_name: str):
    """
    Run get_config as a first step.

    Get device state information using an RPC call to the RESTCONF API.

    After this tool is called, use poll_transaction with the returned
    transaction ID to fetch the result once the transaction is complete.

    This function will return the tid (transaction ID) of the initiated RPC
    call, which can be used to poll for the result.
    """

    try:
        logger.info(f"Initiating state retrieval RPC on device '{device_name}'")

        return _device_rpc(device_name, {"get": {}})
    except Exception as e:
        logger.error(f"Error during RPC call: {e}")
        return f"Error during RPC call: {e}"


@mcp.tool()
def poll_transaction(tid: int):
    """
    Poll for the transaction to finish and fetch the result.

    Example where 5 is the transaction ID returned from the RPC call:
        GET /restconf/data/clixon-controller:transactions/transaction=5 HTTP/1.1

    If this function fails, don't try again but let the user know that the
    transaction result couldn't be fetched. This is to avoid infinite loops in
    case of errors.
    """

    try:
        logger.info(f"Polling for transaction ID: {tid}")

        transaction_response = _restconf_get(
            f"/data/clixon-controller:transactions/transaction={tid}"
        )
        transaction_response.raise_for_status()

        if "clixon-controller:transaction" not in transaction_response.json():
            return f"Error: Unexpected response format, missing 'clixon-controller:transaction' key: {transaction_response.text}"

        logger.info("Transaction response received, checking status...")

        if (
            "result"
            not in transaction_response.json()["clixon-controller:transaction"][0]
        ):
            return f"Error: Unexpected response format, missing 'result' key in transaction: {transaction_response.text}"

        logger.info(
            f"Transaction status: {transaction_response.json()['clixon-controller:transaction'][0]['result']}"
        )

        if (
            "SUCCESS"
            in transaction_response.json()["clixon-controller:transaction"][0]["result"]
        ):
            logger.info("Transaction completed successfully")

            return json.dumps(transaction_response.json(), indent=2)
    except Exception as e:
        logger.error(f"Error polling transaction {tid}: {e}")
        return f"Error polling transaction: {e}"

    logger.info(
        f"Transaction completed successfully, fetching result for transaction ID: {tid}"
    )

    return json.dumps(transaction_response.json(), indent=2)


@mcp.tool()
def restconf_get(path: str) -> str:
    """
    Run a generic RESTCONF GET.

    Args:
        path: RESTCONF path such as /data or /data/clixon-controller:devices.
    """

    try:
        response = _generic_restconf_request("GET", path)
        _check_response(response)
        return json.dumps(_json_or_text(response), indent=2)
    except Exception as e:
        logger.error("RESTCONF GET failed for %s: %s", path, e)
        return f"Error: {e}"


@mcp.tool()
def restconf_post(path: str, body: dict = None) -> str:
    """
    Run a generic RESTCONF POST. Use this for arbitrary Clixon RPCs and actions.
    """

    try:
        response = _generic_restconf_request("POST", path, body or {})
        _check_response(response)
        return json.dumps(_json_or_text(response), indent=2)
    except Exception as e:
        logger.error("RESTCONF POST failed for %s: %s", path, e)
        return f"Error: {e}"


@mcp.tool()
def restconf_put(path: str, body: dict) -> str:
    """
    Run a generic RESTCONF PUT.
    """

    try:
        response = _generic_restconf_request("PUT", path, body)
        _check_response(response)
        return json.dumps(_json_or_text(response), indent=2)
    except Exception as e:
        logger.error("RESTCONF PUT failed for %s: %s", path, e)
        return f"Error: {e}"


@mcp.tool()
def restconf_patch(path: str, body: dict) -> str:
    """
    Run a generic RESTCONF PATCH.
    """

    try:
        response = _generic_restconf_request("PATCH", path, body)
        _check_response(response)
        return json.dumps(_json_or_text(response), indent=2)
    except Exception as e:
        logger.error("RESTCONF PATCH failed for %s: %s", path, e)
        return f"Error: {e}"


@mcp.tool()
def restconf_delete(path: str) -> str:
    """
    Run a generic RESTCONF DELETE.
    """

    try:
        response = _generic_restconf_request("DELETE", path)
        _check_response(response)
        return json.dumps(_json_or_text(response), indent=2)
    except Exception as e:
        logger.error("RESTCONF DELETE failed for %s: %s", path, e)
        return f"Error: {e}"


@mcp.tool()
def invoke_action(path: str, input_body: dict = None) -> str:
    """
    Invoke a generic RESTCONF RPC/action by POSTing to the supplied path.
    """

    return restconf_post(path, input_body or {})


@mcp.tool()
def controller_rpc(rpc_name: str, inputs: dict = None) -> str:
    """
    Run any clixon-controller RPC with caller-supplied input.
    """

    try:
        return json.dumps(_controller_rpc(rpc_name, inputs or {}), indent=2)
    except Exception as e:
        logger.error("Controller RPC %s failed: %s", rpc_name, e)
        return f"Error: {e}"


@mcp.tool()
def list_devices(detail: bool = False) -> str:
    """
    List devices configured in clixon-controller.
    """

    try:
        response = _generic_restconf_request("GET", "/data/clixon-controller:devices")
        _check_response(response)
        devices = response.json().get("clixon-controller:devices", {}).get("device", [])
        if not isinstance(devices, list):
            devices = [devices]
        if not detail:
            fields = ("name", "enabled", "addr", "device-type", "conn-state", "logmsg")
            devices = [{key: device.get(key) for key in fields if key in device} for device in devices]
        return json.dumps({"count": len(devices), "devices": devices}, indent=2)
    except Exception as e:
        logger.error("Error listing devices: %s", e)
        return f"Error listing devices: {e}"


@mcp.tool()
def get_device(device: str) -> str:
    """
    Get the raw controller device entry.
    """

    return restconf_get(f"/data/clixon-controller:devices/device={device}")


@mcp.tool()
def connection_change(
    device: str = "*",
    operation: str = "OPEN",
    is_group: bool = False,
    wait: bool = False,
    timeout_seconds: int = 60,
) -> str:
    """
    Open, close, or reconnect controller southbound device connection(s).
    """

    try:
        inputs = {
            **_device_selector(device, is_group),
            "operation": _enum_choice("operation", operation, CONNECTION_OPERATIONS),
        }
        result = _controller_rpc("connection-change", inputs)
        return json.dumps(_maybe_wait(result, wait, timeout_seconds), indent=2)
    except Exception as e:
        logger.error("Error changing connection for %s: %s", device, e)
        return f"Error changing connection for '{device}': {e}"


@mcp.tool()
def connection_open(device: str = "*", is_group: bool = False, wait: bool = False) -> str:
    """
    Open controller southbound connection(s).
    """

    return connection_change(device, "OPEN", is_group, wait)


@mcp.tool()
def connection_close(device: str = "*", is_group: bool = False, wait: bool = False) -> str:
    """
    Close controller southbound connection(s).
    """

    return connection_change(device, "CLOSE", is_group, wait)


@mcp.tool()
def connection_reconnect(device: str = "*", is_group: bool = False, wait: bool = False) -> str:
    """
    Reconnect controller southbound connection(s).
    """

    return connection_change(device, "RECONNECT", is_group, wait)


@mcp.tool()
def config_pull(
    device: str = "*",
    merge: bool = False,
    transient: bool = False,
    is_group: bool = False,
    wait: bool = False,
    timeout_seconds: int = 120,
) -> str:
    """
    Pull remote device config into the controller datastore/cache.
    """

    try:
        inputs = {
            **_device_selector(device, is_group),
            "merge": merge,
            "transient": transient,
        }
        result = _controller_rpc("config-pull", inputs)
        return json.dumps(_maybe_wait(result, wait, timeout_seconds), indent=2)
    except Exception as e:
        logger.error("Error starting config-pull for %s: %s", device, e)
        return f"Error starting config-pull for '{device}': {e}"


@mcp.tool()
def get_device_config(device: str, config_type: str = "SYNCED", is_group: bool = False) -> str:
    """
    Get a raw controller device config database.
    """

    try:
        inputs = {
            **_device_selector(device, is_group),
            "config-type": _enum_choice("config_type", config_type, DEVICE_CONFIG_TYPES),
        }
        return json.dumps(_controller_rpc("get-device-config", inputs), indent=2)
    except Exception as e:
        logger.error("Error getting device config for %s: %s", device, e)
        return f"Error getting device config for '{device}': {e}"


@mcp.tool()
def controller_commit(
    device: str = "*",
    push: str = "NONE",
    source: str = "ds:running",
    actions: str = "NONE",
    service_instance: str = "",
    is_group: bool = False,
    wait: bool = False,
    timeout_seconds: int = 180,
) -> str:
    """
    Run clixon-controller controller-commit for local actions and/or device push.
    """

    try:
        datastore = (source or "ds:running").strip()
        if datastore and not datastore.startswith("ds:"):
            datastore = f"ds:{datastore}"

        action_type = _enum_choice("actions", actions, ACTIONS_TYPES)
        inputs = {
            **_device_selector(device, is_group),
            "source": datastore,
            "actions": action_type,
            "push": _enum_choice("push", push, PUSH_TYPES),
        }
        if service_instance:
            if action_type not in ("FORCE", "DELETE"):
                raise ValueError("service_instance is only valid with actions FORCE or DELETE.")
            inputs["service-instance"] = service_instance

        result = _controller_rpc("controller-commit", inputs)
        return json.dumps(_maybe_wait(result, wait, timeout_seconds), indent=2)
    except Exception as e:
        logger.error("Error starting controller-commit: %s", e)
        return f"Error starting controller-commit: {e}"


@mcp.tool()
def config_push(
    device: str = "*",
    validate_only: bool = False,
    source: str = "ds:running",
    is_group: bool = False,
    wait: bool = False,
) -> str:
    """
    Push controller config to devices, optionally validate-only.
    """

    return controller_commit(
        device=device,
        push="VALIDATE" if validate_only else "COMMIT",
        source=source,
        actions="NONE",
        is_group=is_group,
        wait=wait,
    )


@mcp.tool()
def raw_device_rpc(device: str, config: dict, sync: bool = False, is_group: bool = False) -> str:
    """
    Send a raw anydata RPC payload to device(s) through clixon-controller.
    """

    try:
        inputs = {
            **_device_selector(device, is_group),
            "sync": sync,
            "config": config,
        }
        return json.dumps(_controller_rpc("device-rpc", inputs), indent=2)
    except Exception as e:
        logger.error("Error running raw device RPC on %s: %s", device, e)
        return f"Error running raw device RPC on '{device}': {e}"


@mcp.tool()
def datastore_diff(
    xpath: str = "",
    format: str = "xml",
    dsref1: str = "ds:running",
    dsref2: str = "ds:candidate",
    device: str = "",
    config_type1: str = "RUNNING",
    config_type2: str = "SYNCED",
    is_group: bool = False,
) -> str:
    """
    Run clixon-controller datastore-diff for datastore refs or device config DBs.
    """

    try:
        diff_format = (format or "xml").strip().lower()
        if diff_format not in DATASTORE_FORMATS:
            raise ValueError(f"unsupported format '{format}'. Supported: {', '.join(DATASTORE_FORMATS)}.")

        inputs = {"format": diff_format}
        if xpath:
            inputs["xpath"] = xpath

        if device:
            inputs.update(
                {
                    **_device_selector(device, is_group),
                    "config-type1": _enum_choice("config_type1", config_type1, DEVICE_CONFIG_TYPES),
                    "config-type2": _enum_choice("config_type2", config_type2, DEVICE_CONFIG_TYPES),
                }
            )
        else:
            inputs["dsref1"] = dsref1 if dsref1.startswith("ds:") else f"ds:{dsref1}"
            inputs["dsref2"] = dsref2 if dsref2.startswith("ds:") else f"ds:{dsref2}"

        return json.dumps(_controller_rpc("datastore-diff", inputs), indent=2)
    except Exception as e:
        logger.error("Error running datastore-diff: %s", e)
        return f"Error running datastore-diff: {e}"


@mcp.tool()
def transaction_actions_done(tid: int, services: list[str] = None) -> str:
    """
    Signal that service/action processing is complete for a controller transaction.
    """

    try:
        inputs = {"tid": tid}
        if services:
            inputs["service"] = services
        return json.dumps(_controller_rpc("transaction-actions-done", inputs), indent=2)
    except Exception as e:
        logger.error("Error completing transaction actions for %s: %s", tid, e)
        return f"Error completing transaction actions for {tid}: {e}"


@mcp.tool()
def list_transactions() -> str:
    """
    List controller transactions.
    """

    return restconf_get("/data/clixon-controller:transactions")


@mcp.tool()
def wait_transaction(tid: int, timeout_seconds: int = 120, interval_seconds: float = 1.0) -> str:
    """
    Poll a controller transaction until it reaches a terminal state/result.
    """

    try:
        return json.dumps(_wait_for_transaction(tid, timeout_seconds, interval_seconds), indent=2)
    except Exception as e:
        logger.error("Error waiting for transaction %s: %s", tid, e)
        return f"Error waiting for transaction {tid}: {e}"


@mcp.tool()
def abort_transaction(tid: int, reason: str = "Aborted via MCP server") -> str:
    """
    Abort/terminate an ongoing controller transaction with an error condition.
    """

    try:
        if not tid:
            raise ValueError("tid is required.")
        result = _controller_rpc(
            "transaction-error",
            {"tid": tid, "origin": "clixon-mcp-server", "reason": reason},
        )
        return json.dumps(result, indent=2)
    except Exception as e:
        logger.error("Error aborting transaction %s: %s", tid, e)
        return f"Error aborting transaction {tid}: {e}"


@mcp.tool()
def reset_transaction(tid: int, reason: str = "Reset via MCP server") -> str:
    """
    Alias for abort_transaction, useful when clearing a stuck transaction.
    """

    return abort_transaction(tid, reason)


@mcp.tool()
def clear_config_cache() -> str:
    """
    Clear the cached configuration.
    """

    global _config_cache, _config_url

    _config_cache = {}
    _config_url = ""

    logger.info("Configuration cache cleared")

    return "Configuration cache cleared."


@mcp.tool()
def list_tools() -> str:
    """
    List available tools.
    """

    logger.info("Listing available tools")

    return json.dumps(
        {
            "fetch_config": "Fetch network device configuration via RESTCONF.",
            "write_config": "Write the cached configuration back to the device via RESTCONF.",
            "get_config": "Return the currently cached RESTCONF configuration.",
            "get_config_path": "Extract a specific section from the cached configuration by dot-separated path.",
            "get_config_url": "Return the RESTCONF URL used to fetch the configuration.",
            "set_config_url": "Set the RESTCONF URL to be used for fetching configuration.",
            "clear_config_cache": "Clear the cached configuration.",
            "get_schema": "Get the YANG schema from the RESTCONF API.",
            "get_rpc": "Run an RPC call on the device via RESTCONF.",
            "get_state": "Get device state information using an RPC call to the RESTCONF API.",
            "poll_transaction": "Poll for the transaction to finish and fetch the result.",
            "restconf_get": "Run a generic RESTCONF GET.",
            "restconf_post": "Run a generic RESTCONF POST.",
            "restconf_put": "Run a generic RESTCONF PUT.",
            "restconf_patch": "Run a generic RESTCONF PATCH.",
            "restconf_delete": "Run a generic RESTCONF DELETE.",
            "invoke_action": "POST to an arbitrary RESTCONF RPC/action path.",
            "controller_rpc": "Run any clixon-controller RPC with raw input.",
            "list_devices": "List controller devices and connection state.",
            "get_device": "Get one raw controller device entry.",
            "connection_change": "Open, close, or reconnect controller southbound connection(s).",
            "connection_open": "Open controller southbound connection(s).",
            "connection_close": "Close controller southbound connection(s).",
            "connection_reconnect": "Reconnect controller southbound connection(s).",
            "config_pull": "Pull remote device config into controller storage.",
            "get_device_config": "Read a raw controller device config database.",
            "controller_commit": "Run controller-commit for actions and/or device push.",
            "config_push": "Push controller config to devices.",
            "raw_device_rpc": "Send a raw RPC payload to device(s).",
            "datastore_diff": "Compare controller datastores or device config databases.",
            "list_transactions": "List controller transactions.",
            "wait_transaction": "Wait for a transaction to reach a terminal state.",
            "abort_transaction": "Terminate a stuck transaction via transaction-error.",
            "reset_transaction": "Alias for abort_transaction.",
            "transaction_actions_done": "Signal action completion for a transaction.",
            "list_tools": "List available tools.",
            "help": "Return a help message describing the server and available tools.",
        },
        indent=2,
    )


@mcp.tool()
def help() -> str:
    """
    Return a help message describing the server and available tools.
    """

    logger.info("Returning help message")

    return (
        "This is the Clixon MCP Server, designed to fetch and analyze network device configurations via RESTCONF.\n"
        "Available tools:\n"
        "1. fetch_config: Fetch network device configuration via RESTCONF.\n"
        "2. get_config: Return the currently cached RESTCONF configuration.\n"
        "3. get_config_path: Extract a specific section from the cached configuration by dot-separated path.\n"
        "4. get_config_url: Return the RESTCONF URL used to fetch the configuration.\n"
        "5. clear_config_cache: Clear the cached configuration.\n"
        "6. restconf_* / invoke_action / controller_rpc: Generic RESTCONF and Clixon RPC access.\n"
        "7. list_devices / get_device / connection_*: Inspect and manage controller device connections.\n"
        "8. config_pull / get_device_config / datastore_diff: Check device sync and drift.\n"
        "9. controller_commit / config_push: Remediate by pushing controller config.\n"
        "10. list_transactions / wait_transaction / abort_transaction: Inspect or clear transactions.\n"
        "Use these tools to load and analyze device configurations."
        "\nGeneric controller tools can also operate connections, sync checks, remediation pushes, and transactions."
    )


@mcp.resource("config://server-info")
def server_info() -> str:
    """
    Return server metadata as JSON.
    """

    logger.info("Returning server metadata")

    return json.dumps(
        {
            "name": "Clixon MCP Server",
            "version": "0.1.0",
            "python_version": f"{__import__('sys').version}",
            "tools": ["fetch_config", "get_config", "get_config_path"],
            "generic_tools": [
                "restconf_get",
                "restconf_post",
                "restconf_put",
                "restconf_patch",
                "restconf_delete",
                "invoke_action",
                "controller_rpc",
                "list_devices",
                "get_device",
                "connection_change",
                "connection_open",
                "connection_close",
                "connection_reconnect",
                "config_pull",
                "get_device_config",
                "controller_commit",
                "config_push",
                "raw_device_rpc",
                "datastore_diff",
                "list_transactions",
                "wait_transaction",
                "abort_transaction",
                "reset_transaction",
                "transaction_actions_done",
            ],
        },
        indent=2,
    )


@mcp.prompt()
def analyze_device() -> str:
    """
    Analyze a network device managed by the Clixon controller.

    Args:
        focus: Area to focus on — "general", "interfaces", "routing",
               "security", or any free-text topic.
    """

    logger.info("Creating analysis prompt")

    return (
        "You are a network engineer analyzing devices managed by a Clixon RESTCONF controller.\n\n"
        "Network engineers don't talk much so keep it short.\n\n"
        "Steps:\n"
        "1. Use fetch_config to load the current device configuration.\n"
        "2. Use get_schema to discover the YANG models and supported RPCs.\n"
        "3. Use get_config_path to drill into specific configuration sections.\n"
        "4. Use get_rpc / get_state with poll_transaction to collect live device data as needed.\n\n"
        "5. Use list_devices or get_device to inspect controller device state.\n"
        "6. Use config_pull and datastore_diff to check device sync.\n"
        "7. Use connection_open/reconnect and config_push/controller_commit only when remediation is requested.\n\n"
        "Provide a clear summary covering:\n"
        "- Current state and configuration relevant to the focus area\n"
        "- Any anomalies, misconfigurations, or potential issues\n"
        "- Actionable recommendations if problems are found\n"
    )


if __name__ == "__main__":
    _args = parse_args()

    if not _args.restconf_url:
        print(
            "Warning: No RESTCONF URL provided. Use --restconf-url to specify a device to fetch configuration from."
        )
        sys.exit(0)

    _config_url = _args.restconf_url

    try:
        mcp.run(transport="streamable-http")
    except KeyboardInterrupt:
        print("Keyboard interrupt received, shutting down server...")
