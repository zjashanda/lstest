import unittest

from adapters.midea_csk7_hisi.adapter import AdapterError, classify_ota, parse_burn_output, parse_hisi_optlog, validate_profile, validate_role_map


class AdapterTests(unittest.TestCase):
    def test_csk_requires_all_markers_and_version(self):
        text = "CONNECT WITH ROM SUCCESS\nMD5 CHECK SUCCESS\nFLASH DOWNLOAD SUCCESS\nProject Version: V1"
        self.assertTrue(parse_burn_output(text, "V1")["pass"])
        self.assertFalse(parse_burn_output(text.replace("MD5 CHECK SUCCESS", "MD5 CHECK FAIL"), "V1")["pass"])
        self.assertFalse(parse_burn_output(text, "V2")["pass"])

    def test_hisi_decodes_and_requires_eight_parts(self):
        payload = "\n".join(f"partition {i} flash success" for i in range(8)).encode("gb18030")
        result = parse_hisi_optlog(payload)
        self.assertTrue(result["pass"])
        self.assertEqual(result["parts_observed"], 8)
        self.assertFalse(parse_hisi_optlog(payload.splitlines()[0])["pass"])

    def test_role_map_fails_closed(self):
        with self.assertRaises(AdapterError):
            validate_role_map({"roles": {"control": {"state": "resolved", "port": "A"}}})
        result = validate_role_map({"roles": {name: {"state": "resolved", "port": name} for name in ("control", "csk", "ws63")}})
        self.assertTrue(result["valid"])

    def test_ota_categories_are_distinct(self):
        self.assertEqual(classify_ota({"network_valid": False})["category"], "invalid_network")
        self.assertEqual(classify_ota({"network_valid": True, "push_available": False})["category"], "invalid_no_push")
        self.assertEqual(classify_ota({"network_valid": True, "push_available": True, "script_exit": 1, "ota_update_success": True, "online": True})["category"], "script_false_failure")
        self.assertEqual(classify_ota({"network_valid": True, "push_available": True, "script_exit": 0, "power_window_covered": True, "ota_download_success": True, "ota_update_success": True, "online": True})["category"], "valid_success")

    def test_profile_is_fail_closed_until_snapshot(self):
        import json
        from pathlib import Path
        profile = json.loads((Path(__file__).parents[1] / "profiles" / "midea-csk7-hisi" / "profile.json").read_text())
        with self.assertRaises(AdapterError):
            validate_profile(profile)


if __name__ == "__main__":
    unittest.main()
