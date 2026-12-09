import unittest

from route_offsets import geometry_key
from sync_bus_routes import ReviewNeeded, place_direction, service_fields, stop_anchors, update_geometry


class BusRefreshTests(unittest.TestCase):
    def test_inserts_a_stop_without_changing_the_road_or_the_junction_spans(self):
        coords = [[113.55, 22.15], [113.551, 22.15], [113.552, 22.15]]
        route = {
            "geometry": {"geometry": {"coordinates": coords}, "properties": {}},
            "roadProfile": {"geometryKey": geometry_key(coords), "sections": [{"start": 0, "end": 2}]},
        }
        spans = [{"id": "j1", "start": 0.1, "end": 0.2}]
        junction = {"geometryKey": geometry_key(coords), "junctions": spans}
        catalogue = {"T3": {"coordinates": [113.5505, 22.15002]}}
        positions = place_direction(["T1", "T2"], ["T1", "T3", "T2"], [0, 2], coords, {}, catalogue)

        update_geometry(route, positions, junction)

        new_coords = route["geometry"]["geometry"]["coordinates"]
        self.assertEqual(new_coords, [coords[0], [113.5505, 22.15], *coords[1:]])
        self.assertEqual(route["stopOffsets"], [0, 1, 3])
        self.assertEqual(route["roadProfile"]["sections"], [{"start": 0, "end": 3}])
        self.assertEqual(route["roadProfile"]["geometryKey"], junction["geometryKey"])
        self.assertEqual(junction["junctions"], spans)

    def test_rejects_reordering_and_stops_off_the_existing_road(self):
        with self.assertRaises(ReviewNeeded):
            stop_anchors(["T1", "T2", "T3", "T4"], ["T1", "T3", "T2", "T4"])
        with self.assertRaises(ReviewNeeded):
            place_direction(["T1", "T2"], ["T1", "T3", "T2"], [0, 1],
                            [[113.55, 22.15], [113.551, 22.15]], {},
                            {"T3": {"coordinates": [113.5505, 22.1505]}})

    def test_incomplete_weekend_data_cannot_turn_into_a_service_cancellation(self):
        def hours(period):
            return {"period": period, "start": "06:15", "end": "23:30", "freq_min": 15, "freq_max": 18}

        weekday = hours("星期一至六（強制性假日除外）")
        with self.assertRaises(ReviewNeeded):
            service_fields([weekday], [hours("每日")])
        closed = {"period": "星期日及強制性假日", "no_service": True}
        self.assertIsNone(service_fields([weekday, closed], [weekday, closed])["serviceHoursStartSun"])


if __name__ == "__main__":
    unittest.main()
