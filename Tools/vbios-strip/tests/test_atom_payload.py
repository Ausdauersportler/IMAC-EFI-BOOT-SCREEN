import unittest

from atom_payload import UnsupportedPayload, validate_command, validate_data


def command(*opcodes):
    return bytes((6 + len(opcodes), 0, 1, 1, 0, 0, *opcodes))


class AtomPayloadTests(unittest.TestCase):
    def test_relative_control_flow_and_master_indices(self):
        validate_command(command(102, 1, 82, 0, 67, 13, 0, 91), (1, 1), 1, {1})
        validate_command(command(66, 0x25, 1, 0x63, 1, 15, 0, 0x5A, 0x5A, 91),
                         (1, 1), 1, {1})

    def test_invalid_and_rom_absolute_command_payloads(self):
        for opcodes in ((), (0xFF,), (102, 0, 91), (102, 2, 91), (82, 1, 91),
                        (67, 6, 0), (67, 0, 0), (68, 7, 0, 91),
                        (122, 8, 0, 91), (3, 5, 0x42, 0, 4, 0, 0, 91)):
            with self.subTest(opcodes=opcodes):
                with self.assertRaises(UnsupportedPayload):
                    validate_command(command(*opcodes), (1, 1), 1, {1})
        with self.assertRaises(UnsupportedPayload):
            validate_command(command(91), (1, 0xFF), 1, {})

    def test_known_and_unproven_data_payloads(self):
        validate_data(bytes((8, 0, 1, 1, 0, 0, 0, 0)), 0x0C, (1, 1))
        validate_data(bytes((5, 0, 1, 1, 0)), 0x22, (1, 1))
        for data, index, version in (
            (bytes(8), 0x0C, (1, 2)),
            (bytes(8), 0x21, (1, 1)),
            (bytes(7), 0x0C, (1, 1)),
            (bytes(4) + b"\x01", 0x22, (1, 1)),
            (bytes(4) + b"\x00\x80" + bytes(8), 0x07, (3, 1)),
        ):
            with self.subTest(index=index, version=version):
                with self.assertRaises(UnsupportedPayload):
                    validate_data(data, index, version)
