import unittest

from airtap.charger.contract import ContractError, command_schema, validate_command, _validate
from airtap.charger.mcp_server import tool_definitions


def command():
    return {"commandId": "command", "sessionId": "session", "expectedObservationId": "observation",
            "action": {"kind": "tap", "x": 1, "y": 2, "direction": None, "amount": None,
                       "text": None, "key": None, "milliseconds": None}}


class GeneratedContractTests(unittest.TestCase):
    def test_mcp_and_runtime_use_the_same_command_schema(self):
        execute = next(tool for tool in tool_definitions() if tool["name"] == "airtap_execute")
        # The same, less the saved app password and private details, which only a task from the cloud may type.
        expected = command_schema()
        variants = expected["properties"]["action"]["oneOf"]
        self.assertTrue({"type_secret", "type_private"} <= {variant["properties"]["kind"]["const"] for variant in variants})
        expected["properties"]["action"]["oneOf"] = [variant for variant in variants
                                                     if variant["properties"]["kind"]["const"] not in ("type_secret", "type_private")]
        self.assertEqual(execute["inputSchema"]["properties"]["command"], expected)

    def test_returned_schema_and_command_do_not_alias_validation(self):
        schema = command_schema()
        schema["properties"]["commandId"]["minLength"] = 0
        invalid = command()
        invalid["commandId"] = ""
        with self.assertRaises(ContractError):
            validate_command(invalid)
        value = command()
        copy = validate_command(value)
        value["action"]["x"] = 99
        self.assertEqual(copy["action"]["x"], 1)

    def test_unknown_validation_keyword_fails_closed(self):
        with self.assertRaises(RuntimeError):
            _validate("value", {"type": "string", "pattern": "^safe$"}, "test")

    def test_boolean_nonfinite_and_out_of_safe_integer_range_are_rejected(self):
        for number in (True, float("nan"), float("inf"), 9007199254740992, 10 ** 1000):
            value = command()
            value["action"]["x"] = number
            with self.subTest(number=number), self.assertRaises(ContractError):
                validate_command(value)

    def test_integral_json_number_matches_typescript_and_json_schema(self):
        value = command()
        value["action"]["x"] = 1.0
        self.assertEqual(validate_command(value)["action"]["x"], 1)

    def test_empty_and_extra_fields_are_rejected(self):
        for field in ("commandId", "sessionId", "expectedObservationId"):
            value = command()
            value[field] = ""
            with self.subTest(field=field), self.assertRaises(ContractError):
                validate_command(value)
        value = command()
        value["shell"] = "command"
        with self.assertRaises(ContractError):
            validate_command(value)


if __name__ == "__main__":
    unittest.main()
