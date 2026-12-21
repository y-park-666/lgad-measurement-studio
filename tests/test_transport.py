"""NI packet replay and fake USB only: no controller constructor opens hardware."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import Mock, patch

from lgad_web.transport import (END, TransportError, TransportProtocolError,
    TransportReadError, TransportSyncError, install_backend_transport,
    configure_command_termination, identity_unverified, parse_read_frame,
    recover_pending_adapter, resynchronize_input, strict_parse_read)


def packet(data=b"0,0", *, requested=256, error=0, end=True, extended=False, compact=False):
    """Build the complete upstream NIUSB read result, including its status tail."""
    block_size = 30 if extended else 15
    header = b"\x37\x00" if extended else b"\x36"
    pieces = [data[i:i + block_size] for i in range(0, len(data), block_size)]
    body = b"".join(header + piece.ljust(block_size, b"\x00") for piece in pieces)
    ibsta = (END if end else 0) | (0xc000 if error == 10 else 0)
    remaining = requested - len(data)
    status = b"\x38" + ibsta.to_bytes(2, "big") + bytes([error]) + ((-remaining) & 0xffff).to_bytes(2, "little") + b"\x00\x00"
    last = len(pieces[-1]) if pieces else 0
    register_completion = b"" if compact else b"\x09" + bytes(7) + b"\x02\x00\x00\x00"
    return body + status + b"\x00" + bytes([last]) + b"\x00\x00" + register_completion + b"\x04\x00\x00\x00"


# Captured compact adapter frame with identifying and unused bytes replaced.
REAL_USB_HS_IDN = bytes.fromhex(
    "37005741594e45204b4552522c2034333130302c2030303030303030302c20353700"
    "2e302e344c430a787878787878787878787878787878787878787878787838204c00"
    "25ffffffe007000004000000")
REAL_USB_HS_EMPTY_TIMEOUT = bytes.fromhex("38004c0a00ffffffe01e000004000000")
# Captured one-byte reply with unused payload bytes replaced:
# :MEAS:EQU-CCT? completed with one LF byte. The other 29 bytes in the
# fixed-size payload block contain nonzero buffer leftovers, not reply data.
REAL_USB_HS_CIRCUIT_BLANK = bytes.fromhex(
    "37000a7878787878787878787878787878787878787878787878787878787878"
    "38204c0001ffffffe001000004000000")


class FakeUSB:
    def __init__(self, responses):
        self.responses = deque(responses)
        self.next = None
        self.writes = []
        self.controls = []
        self.lock = threading.Lock()

    def write(self, endpoint, data, timeout):
        with self.lock:
            self.writes.append((bytes(data), timeout, threading.get_ident()))
            self.next = bytes(data)
        time.sleep(.0001)  # Deliberate opportunity for an unguarded query to race.
        return len(data)

    def read(self, endpoint, length, timeout):
        with self.lock:
            if self.next[0] == 0x0a:
                response = self.responses.popleft()
                if isinstance(response, Exception):
                    raise response
                return response
            return bytes([self.next[0]]) + bytes(11)

    def ctrl_transfer(self, request_type, request, value, index, length, timeout):
        self.controls.append((request_type, request, value, index, length, timeout, len(self.writes)))
        return bytes(length)


def fake_factory(responses):
    # Importing the class does not instantiate it. The fake subclass below does
    # not call NIUSBGPIB.__init__, usb.core.find, or any adapter operation.
    try:
        from ni_gpib_usb_hs.controller import NIUSBGPIB, _timeout_code
    except ModuleNotFoundError as error:
        raise unittest.SkipTest("NI GPIB-USB-HS driver is unavailable") from error
    class FakeNI(NIUSBGPIB):
        def __init__(self, timeout_usec=3000000, usb_timeout_ms=5000):
            self.my_pad = 0
            self._tcode = _timeout_code(timeout_usec)
            self._usb_ms = usb_timeout_ms
            self.dev = FakeUSB(responses)
    return FakeNI


def installed(responses, emit=None):
    backend = SimpleNamespace(_gpib_controller=None,
                              _gpib_controller_factory=fake_factory(responses))
    install_backend_transport(backend, emit)
    controller = backend._gpib_controller_factory()
    return backend, controller


class PacketTests(unittest.TestCase):
    def test_captured_blank_circuit_reply_does_not_read_nonzero_block_padding(self):
        data, status = parse_read_frame(REAL_USB_HS_CIRCUIT_BLANK, 256)
        self.assertEqual(data, b"\n")
        self.assertEqual(status["actual_bytes"], 1)
        self.assertEqual(status["remaining"], 255)
        self.assertEqual(status["error_code"], 0)
        self.assertTrue(status["end"])
        self.assertEqual(status["frame_variant"], "compact")

    def test_valid_short_extended_and_full_blocks(self):
        for length in (0, 1, 3, 15, 16, 30, 31, 256):
            for extended in (False, True):
                with self.subTest(length=length, extended=extended):
                    value = b"A" * length
                    result, status = parse_read_frame(packet(value, extended=extended), 256)
                    self.assertEqual(result, value)
                    self.assertEqual(status["actual_bytes"], length)
                    self.assertTrue(status["end"])

    def test_every_truncation_is_rejected_including_silent_empty_cases(self):
        response = packet()
        for end in range(len(response)):
            with self.subTest(end=end), self.assertRaises(TransportProtocolError):
                strict_parse_read(response[:end], 256)
        for response in (b"", b"\x36", bytes(12), b"\x36" + b"0,0" + bytes(12)):
            with self.assertRaises(TransportProtocolError):
                strict_parse_read(response)

    def test_real_usb_hs_compact_idn_frame_and_every_truncation(self):
        value, status = parse_read_frame(REAL_USB_HS_IDN, 256)
        self.assertEqual(value, b"WAYNE KERR, 43100, 00000000, 5.0.4LC\n")
        self.assertEqual((len(REAL_USB_HS_IDN), len(value)), (80, 37))
        self.assertEqual(status["ibsta"], 0x204c)
        self.assertEqual(status["remaining"], 219)
        self.assertEqual(status["frame_variant"], "compact")
        for end in range(len(REAL_USB_HS_IDN)):
            with self.subTest(end=end), self.assertRaises(TransportProtocolError):
                strict_parse_read(REAL_USB_HS_IDN[:end], 256)
        for offset in (64, 68, 73, 74, 75, 76, 77, 78, 79):
            corrupted = bytearray(REAL_USB_HS_IDN)
            corrupted[offset] ^= 0xff
            with self.subTest(offset=offset), self.assertRaises(TransportProtocolError):
                strict_parse_read(corrupted, 256)

    def test_compact_status_and_empty_timeout_retain_full_validation(self):
        for data in (b"", b"0,0", b"A"*256):
            for extended in (False, True):
                self.assertEqual(strict_parse_read(packet(data, compact=True, extended=extended), 256), data)
        with self.assertRaises(TransportReadError) as error:
            strict_parse_read(packet(b"", compact=True, error=10, end=False), 256)
        self.assertEqual(error.exception.status["error_code"], 10)
        self.assertEqual(error.exception.status["frame_variant"], "compact")
        with self.assertRaises(TransportProtocolError):
            strict_parse_read(REAL_USB_HS_IDN + b"\x00", 256)

    def test_actual_empty_timeout_ignores_unused_last_count_but_checks_status(self):
        data, status = parse_read_frame(REAL_USB_HS_EMPTY_TIMEOUT, 256)
        self.assertEqual(data, b"")
        self.assertEqual(status["error_code"], 10)
        self.assertEqual(status["remaining"], 256)
        self.assertEqual(status["actual_bytes"], 0)
        with self.assertRaises(TransportReadError):
            strict_parse_read(REAL_USB_HS_EMPTY_TIMEOUT, 256)
        for end in range(len(REAL_USB_HS_EMPTY_TIMEOUT)):
            with self.subTest(end=end), self.assertRaises(TransportProtocolError):
                strict_parse_read(REAL_USB_HS_EMPTY_TIMEOUT[:end], 256)
        for offset in (0, 4, 5, 10, 11, 12, 13, 14, 15):
            raw = bytearray(REAL_USB_HS_EMPTY_TIMEOUT)
            raw[offset] ^= 0xff
            with self.subTest(offset=offset), self.assertRaises(TransportProtocolError):
                strict_parse_read(raw, 256)

    def test_full_frame_error_and_byte_count_are_not_silently_accepted(self):
        with self.assertRaises(TransportReadError) as error:
            strict_parse_read(packet(b"", error=10, end=False), 256)
        self.assertEqual(error.exception.status["error_code"], 10)
        self.assertEqual(error.exception.status["actual_bytes"], 0)
        with self.assertRaises(TransportProtocolError):
            strict_parse_read(packet(requested=128), 256)
        for offset in (-1, -5, -13, -16, -28):
            raw = bytearray(packet())
            raw[offset] ^= 0xff
            with self.subTest(offset=offset), self.assertRaises(TransportProtocolError):
                strict_parse_read(raw, 256)
        with self.assertRaises(TransportProtocolError):
            strict_parse_read(packet() + b"\x00", 256)

    def test_board_status_bits_do_not_replace_explicit_operation_error_code(self):
        raw = bytearray(packet())
        raw[17] |= 0x80  # Read IBSTA ERR board state, explicit read error remains 0.
        raw[29] |= 0x80  # Register IBSTA board state, completed writes remain two.
        self.assertEqual(strict_parse_read(raw, 256), b"0,0")


class ControllerTests(unittest.TestCase):
    def test_lcr_lf_framing_is_address_scoped_and_idempotent_for_text_and_bytes(self):
        _, controller = installed([packet(b"0\n")])
        resource = SimpleNamespace(controller=controller, address=6)
        self.assertTrue(configure_command_termination(resource))
        controller.write(6, ":MEAS:LEV 0.1")
        controller.write(6, ":MEAS:FREQ 10000\n")
        controller.write(6, b":MEAS:SPEED MED")
        controller.write(23, ":SOUR:VOLT 0")
        self.assertEqual(controller.query(6, ":MEAS:EQU-CCT?"), "0")
        frames = [data for data, _, _ in controller.dev.writes if data[0] == 0x0d]
        payloads = [data[8:8 + ((~int.from_bytes(data[1:3], "little")) & 0xffff) + 1] for data in frames]
        self.assertEqual(payloads, [b":MEAS:LEV 0.1\n", b":MEAS:FREQ 10000\n", b":MEAS:SPEED MED\n",
                                    b":SOUR:VOLT 0", b":MEAS:EQU-CCT?\n"])
        self.assertTrue(all(data[6] == 0x08 for data in frames), "LF must preserve EOI on the final byte.")
        self.assertEqual(controller._web_transport_last_diagnostic["command_termination"], "LF+EOI")
        self.assertFalse(configure_command_termination(object()))
        with self.assertRaises(ValueError):
            configure_command_termination(resource, "\r")

    def test_explicit_identity_recovery_uses_the_same_lcr_line_termination(self):
        identity = b"WAYNE KERR, 43100, 00000000, 5.0.4LC\n"
        _, controller = installed([packet(identity), packet(identity)])
        resource = SimpleNamespace(controller=controller, address=6)
        configure_command_termination(resource)
        controller.query(6, "*IDN?")
        self.assertTrue(resynchronize_input(resource))
        frames = [data for data, _, _ in controller.dev.writes if data[0] == 0x0d]
        self.assertEqual([data[8:14] for data in frames], [b"*IDN?\n", b"*IDN?\n"])
        self.assertFalse(identity_unverified(resource))

    def test_install_is_lazy_idempotent_and_reaches_real_timeout_knobs(self):
        factory = Mock(side_effect=fake_factory([packet()]))
        backend = SimpleNamespace(_gpib_controller=None, _gpib_controller_factory=factory)
        install_backend_transport(backend)
        first_hook = backend._gpib_controller_factory
        install_backend_transport(backend)
        self.assertIs(backend._gpib_controller_factory, first_hook)
        factory.assert_not_called()
        controller = first_hook()
        factory.assert_called_once_with(timeout_usec=10000000, usb_timeout_ms=22500)
        self.assertEqual(controller._tcode, 0xfd)
        self.assertEqual(controller._usb_ms, 22500)
        self.assertEqual(backend._gpib_timeout_seconds, 10)
        self.assertEqual(controller.query(6, ":MEAS:BIAS-STAT?"), "0,0")

    def test_mock_backend_install_does_not_materialize_or_open_a_controller(self):
        backend = Mock()
        install_backend_transport(backend)
        self.assertTrue(vars(backend)["_web_transport_installed"])
        backend.assert_not_called()

    def test_cannot_install_after_opening_an_unverified_controller(self):
        with self.assertRaises(TransportError):
            install_backend_transport(SimpleNamespace(_gpib_controller=object()))

    def test_query_completes_same_reply_until_end_without_another_write(self):
        _, controller = installed([packet(b"A" * 256, end=False), packet(b"B")])
        self.assertEqual(controller.query(6, "LONG?"), "A" * 256 + "B")
        self.assertEqual(sum(raw[0] == 0x0d for raw, _, _ in controller.dev.writes), 1)

    def test_blank_and_malformed_frames_are_logged_with_raw_bytes(self):
        emit = Mock()
        _, controller = installed([packet(b"\r\n"), b"\x36"], emit)
        self.assertEqual(controller.query(6, "STATUS?"), "")
        with self.assertRaises(TransportProtocolError):
            controller.query(6, "STATUS?")
        self.assertEqual(emit.call_count, 2)
        self.assertIn('"raw_hex": "36"', emit.call_args.args[1]["message"])
        self.assertIn('"command": "STATUS?"', emit.call_args.args[1]["message"])
        self.assertIsNone(controller._web_transport_context)

    def test_actual_compact_packet_survives_complete_atomic_query(self):
        _, controller = installed([REAL_USB_HS_IDN])
        self.assertEqual(controller.query(6, "*IDN?"), "WAYNE KERR, 43100, 00000000, 5.0.4LC")
        self.assertEqual(controller._web_transport_last_status["frame_variant"], "compact")

    def test_complete_queries_are_atomic_across_threads(self):
        _, controller = installed([packet()] * 12)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lambda n: controller.query(6, f"STATUS{n}?"), range(12))), ["0,0"] * 12)
        writes = controller.dev.writes
        self.assertEqual(len(writes), 48)  # command/write/command/read per query
        for offset in range(0, len(writes), 4):
            self.assertEqual(len({item[2] for item in writes[offset:offset+4]}), 1)

    def test_resynchronization_uses_one_identity_sentinel_and_discards_stale_reply(self):
        _, controller = installed([REAL_USB_HS_IDN, packet(b"old response"), REAL_USB_HS_IDN, packet()])
        controller.query(6, "*IDN?")
        resource = SimpleNamespace(controller=controller, address=6)
        saved = controller._tcode, controller._usb_ms
        self.assertIs(resynchronize_input(resource), True)
        self.assertEqual((controller._tcode, controller._usb_ms), saved)
        self.assertFalse(controller.dev.controls, "A clean completed stream must not provoke adapter STOP or an empty read.")
        self.assertEqual(controller.query(6, "STATUS?"), "0,0")

    def test_resynchronization_never_treats_usb_or_malformed_response_as_empty(self):
        for response in (b"", b"\x36", RuntimeError("USB timeout"), packet(b"partial", error=10, end=False)):
            _, controller = installed([REAL_USB_HS_IDN, response])
            controller.query(6, "*IDN?")
            saved = controller._tcode, controller._usb_ms
            with self.subTest(response=response), self.assertRaises(TransportSyncError):
                resynchronize_input(SimpleNamespace(controller=controller, address=6))
            self.assertEqual((controller._tcode, controller._usb_ms), saved)

    def test_resynchronization_is_bounded_and_unavailable_transport_fails_closed(self):
        _, controller = installed([REAL_USB_HS_IDN, packet(b"stale 1"), packet(b"stale 2"), packet(b"stale 3"), packet()])
        controller.query(6, "*IDN?")
        with self.assertRaisesRegex(TransportSyncError, "3 complete replies"):
            resynchronize_input(SimpleNamespace(controller=controller, address=6))
        self.assertTrue(identity_unverified(controller, 6))
        self.assertEqual(len(controller.dev.responses), 1)
        with self.assertRaises(TransportSyncError):
            resynchronize_input(SimpleNamespace(controller=object(), address=6))

    def test_completed_blank_reply_recovers_by_identity_before_fresh_off_query(self):
        _, controller = installed([REAL_USB_HS_IDN, packet(b"\r\n", compact=True),
                                  packet(b"7e-12,1000000"), REAL_USB_HS_IDN, packet()])
        controller.query(6, "*IDN?")
        self.assertEqual(controller.query(6, ":MEAS:BIAS-STAT?"), "")
        self.assertFalse(controller._web_pending_ni_read)
        self.assertIs(resynchronize_input(SimpleNamespace(controller=controller, address=6)), True)
        self.assertEqual(controller.query(6, ":MEAS:BIAS-STAT?"), "0,0")
        self.assertFalse(controller.dev.controls)

    def test_recorded_timeout_then_blank_identity_and_timeout_remains_unverified(self):
        # 2026-12-03 13:57:02/17, run 20261203-133523-0aca4d2c:
        # both error-10 packets are exact captures. The identity reply was
        # logged only as a stripped blank, so its LF frame below is synthetic.
        records = []
        _, controller = installed([REAL_USB_HS_IDN, REAL_USB_HS_EMPTY_TIMEOUT,
                                  packet(b"\n", compact=True), REAL_USB_HS_EMPTY_TIMEOUT,
                                  packet(b"0,0", compact=True)],
                                 emit=lambda name, values: records.append(values))
        identity = controller.query(6, "*IDN?")
        with self.assertRaises(TransportReadError) as failed:
            controller.query(6, ":MEAS:EQU-CCT?")
        self.assertEqual(failed.exception.status["error_code"], 10)
        self.assertEqual(failed.exception.status["actual_bytes"], 0)
        self.assertTrue(identity_unverified(controller, 6))
        self.assertFalse(controller._web_pending_ni_read,
                         "A validated TIMEOUT completion is not an outstanding USB read.")
        with self.assertRaisesRegex(TransportSyncError, "Identity resynchronization did not complete"):
            resynchronize_input(SimpleNamespace(controller=controller, address=6))
        self.assertEqual(controller._web_transport_identities[6], identity)
        self.assertFalse(controller._web_pending_ni_read)
        self.assertFalse(controller.dev.controls, "No adapter STOP is needed after a completed NI read.")
        # Output cleanup may still obtain an OFF reply; that does not turn the
        # preceding failed identity check into verified stream recovery.
        self.assertEqual(controller.query(6, ":MEAS:BIAS-STAT?"), "0,0")
        self.assertTrue(identity_unverified(controller, 6),
                        "A successful OFF reply does not establish identity synchronization.")
        commands = []
        for raw, _, _ in controller.dev.writes:
            if raw[0] == 0x0d:
                count = ((~int.from_bytes(raw[1:3], "little")) & 0xffff) + 1
                commands.append(raw[8:8+count].decode())
        self.assertEqual(commands, ["*IDN?", ":MEAS:EQU-CCT?", "*IDN?", ":MEAS:BIAS-STAT?"])
        self.assertTrue(any("matches_cached_identity" in r.get("message", "") and
                            '"matches_cached_identity": false' in r["message"] for r in records))

    def test_identity_uncertainty_is_address_specific_and_only_explicit_probe_clears_it(self):
        _, controller = installed([REAL_USB_HS_IDN, packet(b"KEITHLEY,6487,TEST"),
                                  REAL_USB_HS_EMPTY_TIMEOUT, packet(b"0,0"),
                                  REAL_USB_HS_IDN, REAL_USB_HS_IDN])
        controller.query(6, "*IDN?")
        controller.query(23, "*IDN?")
        with self.assertRaises(TransportReadError):
            controller.query(6, ":MEAS:EQU-CCT?")
        self.assertTrue(identity_unverified(SimpleNamespace(controller=controller, address=6)))
        self.assertFalse(identity_unverified(controller, 23))
        self.assertEqual(controller.query(6, ":MEAS:BIAS-STAT?"), "0,0")
        self.assertTrue(identity_unverified(controller, 6))
        controller.query(6, "*IDN?")
        self.assertTrue(identity_unverified(controller, 6),
                        "An ordinary identity query must not silently clear a failed recovery latch.")
        self.assertIs(resynchronize_input(controller, 6), True)
        self.assertFalse(identity_unverified(controller, 6))
        self.assertFalse(identity_unverified(controller, 23))
        self.assertFalse(controller.dev.controls)

    def test_shifted_ordinary_identity_response_cannot_poison_the_recovery_sentinel(self):
        records = []
        _, controller = installed([REAL_USB_HS_IDN, packet(b"0"), REAL_USB_HS_IDN],
                                 emit=lambda name, values: records.append(values))
        expected = controller.query(6, "*IDN?")
        self.assertEqual(controller.query(6, "*IDN?"), "0")
        self.assertEqual(controller._web_transport_identities[6], expected)
        self.assertTrue(identity_unverified(controller, 6))
        self.assertIn('"identity_unverified": true', records[-1]["message"])
        self.assertTrue(resynchronize_input(controller, 6))
        self.assertFalse(identity_unverified(controller, 6))

    def test_pending_adapter_completion_is_read_without_initialization_or_gpib_write(self):
        device = Mock()
        device.read.return_value = REAL_USB_HS_EMPTY_TIMEOUT
        result = recover_pending_adapter(device)
        self.assertTrue(result["adapter_read_completed"])
        self.assertTrue(result["instrument_queue_empty"])
        self.assertFalse(result["vendor_stop_used"])
        device.write.assert_not_called()
        device.ctrl_transfer.assert_not_called()

    def test_optional_adapter_stop_waits_for_validated_aborted_completion(self):
        device = Mock()
        device.read.side_effect = [OSError(110, "USB timeout"), packet(b"", error=1, end=False, compact=True)]
        device.ctrl_transfer.return_value = bytes(8)
        result = recover_pending_adapter(device, allow_stop=True)
        self.assertTrue(result["adapter_read_completed"])
        self.assertTrue(result["vendor_stop_used"])
        self.assertFalse(result["instrument_queue_empty"], "ABORTED is adapter completion, not proof of an empty instrument queue.")
        device.ctrl_transfer.assert_called_once_with(0xc0, 0x20, 0, 0, 8, timeout=1000)
        device.write.assert_not_called()

    def test_pending_recovery_never_turns_usb_timeout_or_short_stop_into_success(self):
        device = Mock()
        device.read.side_effect = OSError(110, "USB timeout")
        with self.assertRaises(TransportSyncError):
            recover_pending_adapter(device)
        device.ctrl_transfer.assert_not_called()
        device.ctrl_transfer.return_value = bytes(7)
        with self.assertRaises(TransportSyncError):
            recover_pending_adapter(device, allow_stop=True)

    def test_query_usb_timeout_resynchronizes_adapter_then_one_identity_probe(self):
        _, controller = installed([REAL_USB_HS_IDN, OSError(110, "USB timeout"),
            packet(b"", error=1, end=False, compact=True), packet(b"0,0"),
            REAL_USB_HS_IDN, packet(b"0,0")])
        identity = controller.query(6, "*IDN?")
        with self.assertRaises(OSError):
            controller.query(6, ":MEAS:TRIG?")
        self.assertTrue(controller._web_pending_ni_read)
        with self.assertRaises(TransportSyncError):
            controller.query(6, "MUST_NOT_WRITE?")
        self.assertIs(resynchronize_input(SimpleNamespace(controller=controller, address=6)), True)
        # No extra GPIB transaction was sent between the failed read and STOP.
        self.assertEqual(controller.dev.controls[0][-1], 8)
        self.assertEqual(controller._web_transport_identities[6], identity)
        self.assertEqual(controller.query(6, ":MEAS:BIAS-STAT?"), "0,0")
        commands = []
        for raw, _, _ in controller.dev.writes:
            if raw[0] == 0x0d:
                count = ((~int.from_bytes(raw[1:3], "little")) & 0xffff) + 1
                commands.append(raw[8:8+count].decode())
        self.assertEqual(commands, ["*IDN?", ":MEAS:TRIG?", "*IDN?", ":MEAS:BIAS-STAT?"])

    def test_identity_probe_usb_timeout_remains_unverified(self):
        _, controller = installed([REAL_USB_HS_IDN, OSError(110, "USB timeout"),
            packet(b"", error=1, end=False, compact=True), REAL_USB_HS_IDN])
        controller.query(6, "*IDN?")
        with self.assertRaises(TransportSyncError):
            resynchronize_input(SimpleNamespace(controller=controller, address=6))
        self.assertTrue(controller._web_pending_ni_read)
        self.assertFalse(controller.dev.controls)
        self.assertEqual(controller._usb_ms, 22500)
        self.assertEqual(controller._tcode, 0xfd)

    def test_aborted_completion_without_cached_identity_or_match_fails_closed(self):
        _, controller = installed([OSError(110, "USB timeout"), packet(b"", error=1, end=False, compact=True)])
        with self.assertRaises(OSError):
            controller.query(6, "STATUS?")
        with self.assertRaisesRegex(TransportSyncError, "No previously completed"):
            resynchronize_input(SimpleNamespace(controller=controller, address=6))
        _, controller = installed([REAL_USB_HS_IDN, OSError(110, "USB timeout"),
            packet(b"", error=1, end=False, compact=True)] + [packet(b"stale")] * 3)
        controller.query(6, "*IDN?")
        with self.assertRaises(OSError):
            controller.query(6, ":MEAS:TRIG?")
        with self.assertRaisesRegex(TransportSyncError, "No cached identity match"):
            resynchronize_input(SimpleNamespace(controller=controller, address=6))
        self.assertEqual(sum(raw[0] == 0x0d for raw, _, _ in controller.dev.writes), 3,
                         "Original IDN, failed trigger and one recovery probe; never a second recovery probe.")
        device = Mock()
        device.read.side_effect = [OSError(110, "USB timeout"), b"\x38"]
        device.ctrl_transfer.return_value = bytes(8)
        with self.assertRaises(TransportSyncError):
            recover_pending_adapter(device, allow_stop=True)


if __name__ == "__main__":
    unittest.main()
