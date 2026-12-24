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
    def test_first_poll_uses_history(self):
        self.assertEqual(protocol.compute_window_seconds(5, 120, None), 120)

    def test_steady_state_narrow(self):
        self.assertEqual(protocol.compute_window_seconds(5, 120, 5), 30)
        self.assertEqual(protocol.compute_window_seconds(10, 120, 10), 40)
        self.assertEqual(protocol.compute_window_seconds(2, 120, 2), 30)

    def test_gap_widens_up_to_history(self):
        self.assertEqual(protocol.compute_window_seconds(5, 120, 90), 100)
        self.assertEqual(protocol.compute_window_seconds(5, 120, 600), 120)

    def test_history_is_hard_cap(self):
        self.assertEqual(protocol.compute_window_seconds(60, 30, 60), 30)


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


if __name__ == "__main__":
    unittest.main()
