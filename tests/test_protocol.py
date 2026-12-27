import unittest

from conftest import protocol


class ErrorMappingTest(unittest.TestCase):
    def test_classify_known_codes(self):
        self.assertEqual(protocol.classify_error_code(-71114), "storage")
        self.assertEqual(protocol.classify_error_code(-40214), "empty")
        self.assertEqual(protocol.classify_error_code(-40109), "rate_limit")
        self.assertIsNone(protocol.classify_error_code(0))
        self.assertIsNone(protocol.classify_error_code(-1))
        self.assertIsNone(protocol.classify_error_code(None))
        self.assertIsNone(protocol.classify_error_code("nope"))

    def test_find_error_code_nested_multiple_request(self):
        response = {
            "error_code": 0,
            "result": {
                "responses": [
                    {"method": "searchDetectionList", "error_code": -71114,
                     "result": {}}
                ]
            },
        }
        self.assertEqual(protocol.find_error_code(response), -71114)

    def test_find_error_code_success_is_none(self):
        self.assertIsNone(protocol.find_error_code({"error_code": 0, "result": {}}))
        self.assertIsNone(protocol.find_error_code({}))
        self.assertIsNone(protocol.find_error_code(None))

    def test_find_error_code_from_pytapo_exception_text(self):
        text = ('Error: STORAGE_NOT_EXIST, Response: {"method": '
                '"searchDetectionList", "result": {}, "error_code": -71114}')
        self.assertEqual(protocol.find_error_code(text), -71114)
        self.assertEqual(
            protocol.find_error_code("failed: STORAGE_NOT_EXIST"), -71114
        )
        self.assertEqual(
            protocol.find_error_code("ONE_SECOND_REPEAT_REQUEST"), -40109
        )
        self.assertIsNone(protocol.find_error_code("connection reset"))


class TimeCorrectionTest(unittest.TestCase):
    def test_search_window_camera_fast_clock(self):
        # Camera clock 30s ahead of HA: correction = -30. Window must be
        # expressed in camera time and end 60s past camera-now (pytapo).
        start, end = protocol.search_window(
            now_ts=1_000_000, time_correction=-30, window_seconds=30
        )
        self.assertEqual((start, end), (1_000_000, 1_000_090))

    def test_search_window_no_correction(self):
        start, end = protocol.search_window(1_000_000, 0, 120)
        self.assertEqual((start, end), (999_880, 1_000_060))

    def test_adjust_event_timestamps(self):
        events = [{"start_time": 1000, "end_time": 1010, "event_info": []}]
        adjusted = protocol.adjust_event_timestamps(events, -30)
        self.assertEqual(adjusted[0]["start_time"], 970)
        self.assertEqual(adjusted[0]["end_time"], 980)
        # Original not mutated.
        self.assertEqual(events[0]["start_time"], 1000)

    def test_adjust_millisecond_timestamps(self):
        events = [{"start_time": 1_700_000_000_000}]
        adjusted = protocol.adjust_event_timestamps(events, 5)
        self.assertEqual(adjusted[0]["start_time"], 1_700_000_005_000)

    def test_extract_clock_seconds(self):
        payload = {"system": {"clock_status": {"seconds_from_1970": 123456}}}
        self.assertEqual(protocol.extract_clock_seconds(payload), 123456.0)
        self.assertEqual(
            protocol.extract_clock_seconds({"result": {"timestamp": 42}}), 42.0
        )
        self.assertIsNone(protocol.extract_clock_seconds({"result": {}}))


class WindowTest(unittest.TestCase):
    def test_floor_120_applies_below_history(self):
        # Real install that regressed: poll 5s, history 60s -> was 30s.
        self.assertEqual(protocol.compute_window_seconds(5, 60, 5), 120)
        self.assertEqual(protocol.compute_window_seconds(5, 30, 5), 120)
        self.assertEqual(protocol.compute_window_seconds(2, 60, 2), 120)

    def test_history_above_floor_wins(self):
        self.assertEqual(protocol.compute_window_seconds(5, 180, 5), 180)
        self.assertEqual(protocol.compute_window_seconds(10, 300, 10), 300)

    def test_first_poll_and_gap_use_same_window(self):
        self.assertEqual(protocol.compute_window_seconds(5, 60, None), 120)
        self.assertEqual(protocol.compute_window_seconds(5, 180, None), 180)
        self.assertEqual(protocol.compute_window_seconds(5, 60, 600), 120)
        self.assertEqual(protocol.compute_window_seconds(5, 180, 600), 180)


class EventLagTest(unittest.TestCase):
    def test_lag_seconds(self):
        self.assertEqual(protocol.event_lag_seconds(1_700_000_045.0, 1_700_000_000), 45.0)

    def test_lag_rounded_one_decimal(self):
        self.assertEqual(protocol.event_lag_seconds(100.26, 100), 0.3)

    def test_negative_lag_not_clamped(self):
        self.assertEqual(protocol.event_lag_seconds(1_700_000_000.0, 1_700_000_012), -12.0)

    def test_millisecond_start_time(self):
        self.assertEqual(
            protocol.event_lag_seconds(1_700_000_045.0, 1_700_000_000_000), 45.0
        )

    def test_unusable_start_time(self):
        self.assertIsNone(protocol.event_lag_seconds(100.0, None))
        self.assertIsNone(protocol.event_lag_seconds(100.0, "soon"))
        self.assertIsNone(protocol.event_lag_seconds(100.0, 0))


class GalleryTest(unittest.TestCase):
    def test_parse_gallery_faces(self):
        payload = {
            "face_detection": {
                "search_faces_info_result": {
                    "total_num": 3,
                    "faces_infos": [
                        {"face_id": 42, "name": "Example", "tag": "family"},
                        {"face_id": 43, "name": "", "tag": "stranger"},
                        {"face_id": 44, "name": "Guest", "tag": "stranger"},
                        {"face_id": None, "name": "Broken"},
                    ],
                }
            }
        }
        self.assertEqual(protocol.parse_gallery_faces(payload), {"42": "Example"})

    def test_parse_gallery_faces_empty(self):
        self.assertEqual(protocol.parse_gallery_faces({}), {})
        self.assertEqual(protocol.parse_gallery_faces(None), {})


class GalleryComparisonTest(unittest.TestCase):
    def test_statuses(self):
        rows = protocol.gallery_comparison(
            {"10": "An", "2": "Binh", "3": "Chi"},
            {"10": "An", "2": "Binh Nguyen"},
        )
        self.assertEqual(
            [(r["face_id"], r["status"], r["manual_name"]) for r in rows],
            [("2", "different", "Binh Nguyen"), ("3", "unmapped", None), ("10", "match", "An")],
        )

    def test_empty(self):
        self.assertEqual(protocol.gallery_comparison({}, {"1": "An"}), [])


class MergeOptionalSettingsTest(unittest.TestCase):
    def test_absent_keys_keep_current(self):
        options = {"sync_gallery_names": True, "face_clear_seconds": 60,
                   "trigger_entity": "binary_sensor.person"}
        self.assertEqual(protocol.merge_optional_settings(options, {}, 3600), options)

    def test_apply_and_strip(self):
        merged = protocol.merge_optional_settings(
            {}, {"sync_gallery_names": True, "face_clear_seconds": 0,
                 "trigger_entity": " binary_sensor.door "}, 3600)
        self.assertEqual(merged, {"sync_gallery_names": True, "face_clear_seconds": 0,
                                  "trigger_entity": "binary_sensor.door"})

    def test_empty_trigger_clears(self):
        merged = protocol.merge_optional_settings(
            {"trigger_entity": "binary_sensor.person"}, {"trigger_entity": " "}, 3600)
        self.assertEqual(merged["trigger_entity"], "")

    def test_invalid_values_raise(self):
        for msg in ({"sync_gallery_names": "yes"},
                    {"face_clear_seconds": True},
                    {"face_clear_seconds": 3601},
                    {"face_clear_seconds": -1},
                    {"trigger_entity": "sensor.person"},
                    {"trigger_entity": "binary_sensor.Bad Name"}):
            with self.assertRaises(ValueError):
                protocol.merge_optional_settings({}, msg, 3600)


if __name__ == "__main__":
    unittest.main()
