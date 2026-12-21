"""Runtime-only NI GPIB framing, serialization and bounded input recovery.

Importing this module, or installing the factory hook, never opens an adapter.
The installed driver and legacy checkout are not modified. The read frame
layout follows Linux's drivers/gpib/ni_usb/ni_usb_gpib.c
(`parse_board_ibrd_readback`), with explicit bounds checks on every block. A
compact completion tail is also supported: it was captured from this NI USB-HS
adapter during zero/OFF preflight and contains a validated read status and
termination, but omits the auxiliary register-write completion status.
"""
from collections import deque
import importlib
import json
import threading
import time


PROTOCOL_REFERENCE = "https://github.com/torvalds/linux/blob/master/drivers/gpib/ni_usb/ni_usb_gpib.c"
TRANSPORT_RECOVERY_POLICY = "verified-idn-lcr-lf-v3"
LCR_COMMAND_TERMINATION_POLICY = "lf-plus-eoi-v1"
GPIB_TIMEOUT_SECONDS = 10.0
# Upstream ni_usb_timeout_msecs: 2000 + usec / 500, plus 500 ms
# scheduling margin. This is a transport-error budget, not measurement dwell.
USB_TIMEOUT_MS = 22500
END = 0x2000
ERR = 0x8000
# NI's USB protocol error codes, from upstream ni_usb_gpib.h. In particular,
# code 5 is NO_BUS, not TIMEOUT as the installed Python driver's label claims.
NIUSB_TIMEOUT_ERROR = 10
NIUSB_ABORTED_ERROR = 1


class TransportError(RuntimeError):
    pass


class TransportProtocolError(TransportError):
    """The USB response cannot establish a valid complete NI read result."""


class TransportReadError(TransportError):
    def __init__(self, message, status, data=b""):
        super().__init__(message)
        self.status = status
        self.data = data


class TransportSyncError(TransportError):
    """An empty instrument output queue could not be established."""


def parse_read_frame(response, expected_length=None):
    """Return (data, status) after validating the complete NI read response.

    A reported GPIB error is retained in status, not hidden as an empty reply.
    The controller wrapper raises it after capturing the validated metadata.
    The byte after the read status is reserved and deliberately not interpreted.
    """
    raw = bytes(response)
    cursor = 0
    blocks = []

    def take(count):
        nonlocal cursor
        if cursor + count > len(raw):
            raise TransportProtocolError(f"Truncated NI read frame at byte {cursor}: need {count}, have {len(raw)-cursor}.")
        data = raw[cursor:cursor + count]
        cursor += count
        return data

    while cursor < len(raw) and raw[cursor] in (0x36, 0x37):
        identifier = take(1)[0]
        size = 15 if identifier == 0x36 else 30
        if identifier == 0x37 and take(1) != b"\x00":
            raise TransportProtocolError("Invalid NI extended-data padding.")
        blocks.append(take(size))

    status_bytes = take(8)
    if status_bytes[0] != 0x38:
        raise TransportProtocolError(f"Expected NI read status 0x38, received 0x{status_bytes[0]:02x}.")
    status = {"id": status_bytes[0], "ibsta": int.from_bytes(status_bytes[1:3], "big"),
              "error_code": status_bytes[3],
              "remaining": (-int.from_bytes(status_bytes[4:6], "little")) & 0xffff}
    take(1)  # Reserved separator, skipped by the upstream parser too.
    last_count = take(1)[0]
    if blocks:
        if last_count > len(blocks[-1]):
            raise TransportProtocolError("NI last-block byte count exceeds its payload.")
        data = b"".join(blocks[:-1]) + blocks[-1][:last_count]
    else:
        # The upstream parser ignores this byte when no data blocks exist.
        # This adapter's genuine empty-read TIMEOUT response leaves 0x1e here;
        # payload size is zero and is verified against the remaining count.
        data = b""
    if take(2) != b"\x00\x00":
        raise TransportProtocolError("Invalid NI read-trailer padding.")
    if len(raw) - cursor == 4:
        # Observed USB-HS firmware response: the read status/count/padding is
        # immediately followed by the termination block. This is an exact
        # format alternative, not permission to accept an incomplete tail.
        variant = "compact"
    else:
        variant = "register_completion"
        register_status = take(8)
        if register_status[0] != 0x09:
            raise TransportProtocolError("Missing NI register-write completion status.")
        if register_status[3]:
            raise TransportProtocolError("NI auxiliary register write failed.")
        if take(4) != b"\x02\x00\x00\x00":
            raise TransportProtocolError("NI read auxiliary register completion count is not two.")
    if take(4) != b"\x04\x00\x00\x00":
        raise TransportProtocolError("Missing NI termination block.")
    if cursor != len(raw):
        raise TransportProtocolError(f"Unexpected {len(raw)-cursor} trailing NI response bytes.")
    if expected_length is not None:
        if not isinstance(expected_length, int) or isinstance(expected_length, bool) or not 1 <= expected_length <= 65535:
            raise TransportProtocolError("Invalid expected NI read length.")
        if status["remaining"] > expected_length or len(data) != expected_length - status["remaining"]:
            raise TransportProtocolError("NI read byte count and remaining-count status disagree.")
    # Like the upstream NI driver, use the operation's explicit error code.
    # IBSTA also contains board state; a previous recovery timeout may leave
    # status bits visible even when the current transfer completed correctly.
    status.update(actual_bytes=len(data), end=bool(status["ibsta"] & END),
                  frame_bytes=len(raw), frame_variant=variant)
    return data, status


def strict_parse_read(response, expected_length=None):
    data, status = parse_read_frame(response, expected_length)
    if status["error_code"]:
        raise TransportReadError(f"NI GPIB read error {status['error_code']}.", status, data)
    return data


def _log(controller, level, message, record):
    emitter = getattr(controller, "_web_transport_emit", None)
    if emitter is not None:
        try:
            emitter("log", {"level": level, "message": message + " " + json.dumps(record, ensure_ascii=True)})
        except Exception:
            # Preserve the instrument/transport exception if its diagnostic sink
            # itself fails. Point/metadata recorders have their own error path.
            pass


def _usb_timeout(error):
    return getattr(error, "errno", None) == 110 or type(error).__name__ == "USBTimeoutError"


def _mark_identity_unverified(controller, address):
    if isinstance(address, int) and not isinstance(address, bool) and 0 <= address <= 30:
        controller._web_transport_identity_unverified.add(address)


def identity_unverified(resource_or_controller, address=None):
    """Report a latched uncertain stream identity, without contacting hardware.

    False is absence of this latch, not proof that an unknown or unhardened
    resource is verified. Mandatory zero/OFF cleanup remains available; callers
    must not reuse a configuration cache while this flag is set.
    """
    controller = getattr(resource_or_controller, "controller", resource_or_controller)
    if getattr(controller, "_web_transport_hardened", False) is not True:
        return False
    if address is None:
        address = getattr(resource_or_controller, "address", None)
    with controller._web_transport_lock:
        return address in controller._web_transport_identity_unverified


def configure_command_termination(resource, terminator="\n"):
    """Select LF+EOI for a confirmed-model NI resource, without instrument I/O.

    Both LF and EOI are documented WK4300 message terminators. Applying this
    before its identity check also covers explicit recovery probes. Other GPIB
    addresses keep their original framing; serial/VISA resources are unchanged.
    """
    if terminator != "\n":
        raise ValueError("Only the verified LF command termination is supported.")
    controller = getattr(resource, "controller", None)
    if getattr(controller, "_web_transport_hardened", False) is not True:
        return False
    address = getattr(resource, "address", None)
    if not isinstance(address, int) or isinstance(address, bool) or not 1 <= address <= 30:
        raise TransportError("A valid instrument address is required for command termination.")
    with controller._web_transport_lock:
        controller._web_transport_command_terminators[address] = terminator
    return True


def _terminate_command(controller, address, command):
    terminator = controller._web_transport_command_terminators.get(address)
    if terminator is None:
        return command
    if isinstance(command, str):
        return command if command.endswith(terminator) else command + terminator
    if isinstance(command, (bytes, bytearray, memoryview)):
        command, ending = bytes(command), terminator.encode("ascii")
        return command if command.endswith(ending) else command + ending
    raise TransportError("A terminated command must be text or bytes.")


def _read_reply(controller, address, length=256):
    chunks = []
    for _ in range(8):
        chunk = controller.read(address, length)
        chunks.append(chunk)
        status = controller._web_transport_last_status
        if status and status["end"]:
            return b"".join(chunks).decode(errors="replace").strip()
        if not chunk:
            raise TransportProtocolError("NI query returned no payload and no END indication.")
    raise TransportProtocolError("NI query did not reach END within eight reads.")


def _harden_controller(controller, emit):
    if getattr(controller, "_web_transport_hardened", False) is True:
        return controller
    required = ("command", "write", "read", "query", "_in", "_parse_read", "_tcode", "_usb_ms")
    if any(not hasattr(controller, name) for name in required):
        raise TransportError("GPIB controller lacks the NI protocol hooks required for verified recovery.")
    lock = threading.RLock()
    controller._web_transport_lock = lock
    controller._web_transport_emit = emit
    controller._web_transport_context = None
    controller._web_transport_last_status = None
    controller._web_transport_last_diagnostic = None
    controller._web_transport_identities = {}
    controller._web_transport_identity_unverified = set()
    controller._web_transport_command_terminators = {}
    controller._web_pending_ni_read = False
    originals = {name: getattr(controller, name) for name in ("command", "write", "read", "query", "_in", "_out")}

    def captured_out(data):
        raw = bytes(data)
        context = controller._web_transport_context
        if context is not None:
            context["requests"].append({"raw_hex": raw[:4096].hex(), "actual_bytes": len(raw)})
        if raw and raw[0] == 0x0a:
            # A USB timeout does not cancel the adapter's outstanding READ.
            # Retain this state until a complete validated read result arrives.
            controller._web_pending_ni_read = True
        return originals["_out"](data)

    def captured_in(length):
        result = originals["_in"](length)
        context = controller._web_transport_context
        if context is not None:
            context["frames"].append({"requested_bytes": length, "actual_bytes": len(result),
                                      "raw_hex": bytes(result[:4096]).hex(), "truncated_log": len(result) > 4096})
        return result

    def parsed_read(response):
        context = controller._web_transport_context
        expected = context.get("expected_read_length") if context else None
        data, status = parse_read_frame(response, expected)
        controller._web_pending_ni_read = False
        controller._web_transport_last_status = status
        if context is not None:
            context["read_statuses"].append(status)
        if status["error_code"]:
            raise TransportReadError(f"NI GPIB read error {status['error_code']}.", status, data)
        return data

    def call(operation, *args, **kwargs):
        with lock:
            outer = controller._web_transport_context is None
            if outer and controller._web_pending_ni_read:
                raise TransportSyncError("An outstanding NI read completion must be recovered before any new GPIB transaction.")
            if outer:
                controller._web_transport_context = {"operation": operation,
                    "address": args[0] if args and operation != "command" else None,
                    "command": str(args[1])[:1024] if len(args) > 1 and operation in ("query", "write") else None,
                    "started_monotonic": time.monotonic(), "frames": deque(maxlen=32),
                    "requests": deque(maxlen=32), "read_statuses": []}
            context = controller._web_transport_context
            previous_expected = context.get("expected_read_length")
            if operation == "read":
                context["expected_read_length"] = kwargs.get("length", args[1] if len(args) > 1 else 256)
                controller._web_transport_last_status = None
            error = None
            result = None
            try:
                if operation == "query":
                    # One atomic write/read transaction. If a response spans
                    # reads, finish that same response before sending any query.
                    address, command = args[:2]
                    length = kwargs.get("length", args[2] if len(args) > 2 else 256)
                    controller.write(address, command)
                    result = _read_reply(controller, address, length)
                    if str(command).strip().upper() == "*IDN?" and result:
                        expected = controller._web_transport_identities.get(address)
                        if expected is None:
                            controller._web_transport_identities[address] = result
                        elif result != expected:
                            # A shifted ordinary IDN response must not replace
                            # the sentinel that explicit recovery will verify.
                            _mark_identity_unverified(controller, address)
                            context["identity_mismatch"] = True
                elif operation == "write":
                    address, command = args[:2]
                    framed = _terminate_command(controller, address, command)
                    if address in controller._web_transport_command_terminators:
                        context["command_termination"] = "LF+EOI"
                    result = originals[operation](address, framed, *args[2:], **kwargs)
                else:
                    result = originals[operation](*args, **kwargs)
                return result
            except BaseException as exc:
                error = exc
                raise
            finally:
                if operation == "read":
                    if previous_expected is None:
                        context.pop("expected_read_length", None)
                    else:
                        context["expected_read_length"] = previous_expected
                if outer:
                    address = context.get("address")
                    if error is not None or (operation == "query" and not result):
                        _mark_identity_unverified(controller, address)
                    record = dict(context)
                    record["identity_unverified"] = address in controller._web_transport_identity_unverified
                    record["frames"] = list(record["frames"])
                    record["requests"] = list(record["requests"])
                    record["elapsed_seconds"] = max(0., time.monotonic() - record["started_monotonic"])
                    record["error"] = str(error) if error else None
                    record["response"] = result if isinstance(result, str) else None
                    controller._web_transport_last_diagnostic = record
                    controller._web_transport_context = None
                    if error is not None:
                        _log(controller, "warning", "GPIB transport transaction failed:", record)
                    elif operation == "query" and not result:
                        _log(controller, "warning", "GPIB query returned a blank response:", record)
                    elif context.get("identity_mismatch"):
                        _log(controller, "warning", "GPIB ordinary identity query disagreed with the cached identity:", record)

    controller._in = captured_in
    controller._out = captured_out
    controller._parse_read = parsed_read
    for name in ("command", "write", "read", "query"):
        setattr(controller, name, lambda *args, _operation=name, **kwargs: call(_operation, *args, **kwargs))
    controller.resynchronize_input = lambda address, **kwargs: _resynchronize_controller(controller, address, **kwargs)
    controller._web_transport_hardened = True
    return controller


def install_backend_transport(backend, emit=None):
    """Install a lazy, idempotent runtime factory hook before opening hardware."""
    attributes = vars(backend)
    if attributes.get("_web_transport_installed") is True:
        return backend
    existing = attributes.get("_gpib_controller")
    if existing is not None:
        raise TransportError("Install verified GPIB transport before opening its controller.")
    original_factory = attributes.get("_gpib_controller_factory")

    def factory(*args, **kwargs):
        source = original_factory
        if source is None:
            source = importlib.import_module("ni_gpib_usb_hs").NIUSBGPIB
        kwargs.update(timeout_usec=10_000_000, usb_timeout_ms=USB_TIMEOUT_MS)
        return _harden_controller(source(*args, **kwargs), emit)

    backend._gpib_controller_factory = factory
    backend._gpib_timeout_seconds = GPIB_TIMEOUT_SECONDS
    backend._web_transport_installed = True
    return backend


def _resynchronize_controller(controller, address, *, max_reads=3, timeout_seconds=.1):
    if getattr(controller, "_web_transport_hardened", False) is not True:
        raise TransportSyncError("Verified NI transport recovery is not installed.")
    if not isinstance(max_reads, int) or isinstance(max_reads, bool) or not 1 <= max_reads <= 3:
        raise ValueError("Identity recovery permits one to three complete replies.")
    if not 0.01 <= timeout_seconds <= 0.3:
        raise ValueError("Input recovery timeout must be between 0.01 and 0.3 seconds.")
    if not isinstance(address, int) or isinstance(address, bool) or not 0 <= address <= 30:
        raise TransportSyncError("A valid GPIB address is required for input recovery.")
    with controller._web_transport_lock:
        _mark_identity_unverified(controller, address)
        saved = controller._tcode, controller._usb_ms
        try:
            if controller._web_pending_ni_read:
                return _recover_read_and_verify_identity(controller, address, saved, max_reads)
            # Do not provoke an empty instrument read: this adapter's firmware
            # did not complete that operation within the bounded USB budget.
            # A completed NI frame permits one read-only identity sentinel.
            return _verify_identity_probe(controller, address, max_reads)
        finally:
            controller._tcode, controller._usb_ms = saved


def _recover_read_and_verify_identity(controller, address, normal_timeouts, max_replies=3):
    result = recover_pending_adapter(controller.dev, expected_length=256,
        allow_stop=True, stop_immediately=True, usb_timeout_ms=2500,
        emit=controller._web_transport_emit)
    status = result["status"]
    if status["actual_bytes"] or status["error_code"] not in (NIUSB_ABORTED_ERROR, NIUSB_TIMEOUT_ERROR):
        raise TransportSyncError("Adapter recovery did not establish a verified zero-byte ABORTED/TIMEOUT completion.")
    controller._web_pending_ni_read = False
    controller._tcode, controller._usb_ms = normal_timeouts
    return _verify_identity_probe(controller, address, max_replies)


def _verify_identity_probe(controller, address, max_replies=3):
    # Adapter completion (including ABORTED) alone is not stream identity proof.
    # Establish framing with one known identity transaction. Never send a second
    # probe merely because an earlier reply was encountered.
    expected = controller._web_transport_identities.get(address)
    if not expected:
        raise TransportSyncError("No previously completed instrument identity is available for verified resynchronization.")
    controller.write(address, "*IDN?")
    for index in range(max_replies):
        try:
            reply = _read_reply(controller, address)
        except Exception as exc:
            raise TransportSyncError(f"Identity resynchronization did not complete: {exc}") from exc
        if reply == expected:
            controller._web_transport_identity_unverified.discard(address)
        _log(controller, "info" if reply == expected else "warning", "GPIB identity resynchronization:",
             {"address": address, "reply_index": index + 1, "response": reply,
              "matches_cached_identity": reply == expected,
              "identity_unverified": address in controller._web_transport_identity_unverified})
        if reply == expected:
            return True
    raise TransportSyncError(f"No cached identity match within {max_replies} complete replies; no second IDN probe was sent.")


def resynchronize_input(resource_or_controller, address=None, **kwargs):
    """Verify stream identity without reset, clear, voltage or relay commands."""
    controller = getattr(resource_or_controller, "controller", resource_or_controller)
    if address is None:
        address = getattr(resource_or_controller, "address", None)
    return _resynchronize_controller(controller, address, **kwargs)


def recover_pending_adapter(device, *, expected_length=256, allow_stop=False, stop_immediately=False,
                            usb_timeout_ms=2500, emit=None):
    """Consume a known previous NI read completion before controller startup.

    The caller must own the exclusive hardware session and know that a previous
    NI READ was left outstanding. This is never called during normal startup.
    `device` is an already selected PyUSB device, not a NIUSBGPIB constructor.
    First read its existing bulk-IN response without sending a GPIB command.
    Optional NI vendor STOP (0x20) only aborts adapter I/O; it does not issue
    instrument reset/clear or change voltage, settings, or relay routing.
    Success establishes completion of that adapter read, not generic instrument
    readiness. The caller must still perform fresh identity/zero-OFF checks.
    """
    if not isinstance(expected_length, int) or isinstance(expected_length, bool) or not 1 <= expected_length <= 4096:
        raise ValueError("Pending read length must be from 1 to 4096 bytes.")
    if not isinstance(usb_timeout_ms, int) or isinstance(usb_timeout_ms, bool) or not 100 <= usb_timeout_ms <= 5000:
        raise ValueError("Pending USB completion budget must be from 100 to 5000 ms.")
    if stop_immediately and not allow_stop:
        raise ValueError("Immediate adapter STOP requires allow_stop=True.")
    received = []
    stopped = False
    control_reply = None
    length = (expected_length // 30 + 2) * 32
    try:
        try:
            if stop_immediately:
                raise OSError(110, "A known pending NI read requires bounded adapter STOP.")
            raw = bytes(device.read(0x84, length, timeout=usb_timeout_ms))
        except Exception as exc:
            # An arbitrary USB/protocol error is not evidence of an empty queue.
            timeout = _usb_timeout(exc)
            if not timeout or not allow_stop:
                raise TransportSyncError(f"Pending NI completion was not retrieved: {exc}") from exc
            # Linux ni_usb_stop uses vendor IN request 0x20, wValue=wIndex=0,
            # and an 8-byte control status; it then waits for the interrupted
            # bulk read to finish with ABORTED status. No SCPI command is sent.
            control_reply = bytes(device.ctrl_transfer(0xc0, 0x20, 0, 0, 8, timeout=1000))
            if len(control_reply) != 8:
                raise TransportSyncError("NI adapter STOP did not return its complete 8-byte status.")
            stopped = True
            raw = bytes(device.read(0x84, length, timeout=usb_timeout_ms))
        received.append(raw.hex())
        data, status = parse_read_frame(raw, expected_length)
        if status["error_code"] not in (0, NIUSB_ABORTED_ERROR, NIUSB_TIMEOUT_ERROR):
            raise TransportSyncError(f"Pending NI read completed with error {status['error_code']}.")
        result = {"adapter_read_completed": True, "vendor_stop_used": stopped,
                  "control_status_hex": control_reply.hex() if control_reply is not None else None,
                  "completion_frame_hex": raw.hex(), "status": status,
                  "discarded_payload_hex": data.hex(),
                  "instrument_queue_empty": status["error_code"] == NIUSB_TIMEOUT_ERROR and not data}
        if emit is not None:
            emit("log", {"level": "info", "message": "Known pending NI adapter read completed: " + json.dumps(result)})
        return result
    except Exception as exc:
        if emit is not None:
            emit("log", {"level": "warning", "message": "Pending NI adapter recovery failed: " + json.dumps(
                {"vendor_stop_used": stopped, "control_status_hex": control_reply.hex() if control_reply is not None else None,
                 "received_frames_hex": received, "error": str(exc)})})
        if isinstance(exc, TransportSyncError):
            raise
        raise TransportSyncError(f"Pending NI adapter completion remains unverified: {exc}") from exc
