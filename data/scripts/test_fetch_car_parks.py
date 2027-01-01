"""Offline regression coverage for the 2027 Barra tariff cutover."""
import io
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import fetch_car_parks as parks

CUTOVER = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)  # midnight Macau
LOCALES = {"zh": "C", "pt": "P", "en": "E"}


def stale_row(park_id: str, *, record_id: str | None = None) -> ET.Element:
    # The before text is the normalized DSAT export captured on Jan 1.
    # Encode it back to XML's ##-joined attribute format, including whitespace.
    attrs = {
        "CP_ID": record_id or park_id,
        "X_coords": "22.18306",
        "Y_coords": "113.52999",
        "NameC": "媽閣交通樞紐停車場",
        "ContactNo": "63325476",
        "height": "2.1",
        "Lcar_price_C": "日間 MOP3##夜間 MOP1.5",
        "moto_price_C": "日間 MOP1##夜間 MOP0.5",
        "Hcar_price_C": "日間 MOP6##夜間 MOP3",
    }
    for locale, suffix in LOCALES.items():
        before = parks.REMARK_CORRECTIONS[park_id]["remarks"][locale]["before"]
        attrs[f"remark_price_{suffix}"] = "## " + before.replace("\n", " ## ") + " ##"
    return ET.Element("Car_park_info", attrs)


def remarks(row: dict) -> dict[str, str]:
    return row["fees"]["remark"]


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return (CUTOVER + timedelta(hours=8)).astimezone(tz)


class CarParkCorrectionTests(unittest.TestCase):
    def test_b3_caps_and_exceptions_in_all_languages(self):
        row = parks.build([stale_row("7075")], CUTOVER)[0]
        expected = {
            "zh": ("2027年1月1日起入場", "每連續24小時封頂收費MOP75", "每連續24小時封頂收費MOP10",
                   "八日", "不適用於電動車專用泊位", "第九日起", "雙倍"),
            "pt": ("1 de janeiro de 2027", "75 patacas por cada período contínuo de 24 horas",
                   "10 patacas por cada período contínuo de 24 horas", "oito dias consecutivos",
                   "exclui os lugares destinados a veículos eléctricos", "nono dia", "dobro"),
            "en": ("entering from 1 Jan 2027", "MOP75 cap per continuous 24-hour period",
                   "MOP10 cap per continuous 24-hour period", "8 consecutive days",
                   "does not apply to designated EV parking spaces", "ninth consecutive day", "double"),
        }
        for locale, phrases in expected.items():
            with self.subTest(locale=locale):
                for phrase in phrases:
                    self.assertIn(phrase, remarks(row)[locale])
                self.assertNotIn("2026", remarks(row)[locale])

    def test_b2_first_full_hour_in_all_languages(self):
        row = parks.build([stale_row("7094")], CUTOVER)[0]
        for locale, phrases in {
            "zh": ("首小時免費", "2027年1月1日", "第九日起", "雙倍"),
            "pt": ("primeira hora gratuita", "1 de janeiro de 2027", "nono dia", "dobro"),
            "en": ("first-hour-free", "1 Jan 2027", "ninth consecutive day", "double"),
        }.items():
            with self.subTest(locale=locale):
                for phrase in phrases:
                    self.assertIn(phrase, remarks(row)[locale])
                self.assertNotIn("2026", remarks(row)[locale])
        self.assertNotIn("primeira meia hora", remarks(row)["pt"])

    def test_before_cutover_and_other_ids_are_unchanged(self):
        for park_id in ("7075", "7094"):
            with self.subTest(park_id=park_id):
                before = parks.build([stale_row(park_id)], CUTOVER - timedelta(microseconds=1))[0]
                self.assertEqual(remarks(before), {
                    loc: rule["before"] for loc, rule in parks.REMARK_CORRECTIONS[park_id]["remarks"].items()
                })
                other = parks.build([stale_row(park_id, record_id="9999")], CUTOVER)[0]
                self.assertEqual(remarks(other), remarks(before))

    def test_no_changes_to_rates_coordinates_or_other_metadata(self):
        for park_id in ("7075", "7094"):
            with self.subTest(park_id=park_id):
                before = parks.build([stale_row(park_id)], CUTOVER - timedelta(seconds=1))[0]
                after = parks.build([stale_row(park_id)], CUTOVER)[0]
                self.assertNotEqual(remarks(before), remarks(after))
                before["fees"].pop("remark")
                after["fees"].pop("remark")
                self.assertEqual(before, after)

    def test_already_updated_and_unrecognized_upstream_remarks_pass_through(self):
        for park_id in ("7075", "7094"):
            for locale, suffix in LOCALES.items():
                with self.subTest(park_id=park_id, locale=locale):
                    row = stale_row(park_id)
                    after = parks.REMARK_CORRECTIONS[park_id]["remarks"][locale]["after"]
                    for new in (after, after + "\nA later upstream revision", ""):
                        row.set(f"remark_price_{suffix}", new.replace("\n", "##"))
                        actual = remarks(parks.build([row], CUTOVER)[0])
                        self.assertEqual(actual[locale], new)
                        # Other locales remain independently corrected.
                        for other in LOCALES.keys() - {locale}:
                            self.assertEqual(actual[other], parks.REMARK_CORRECTIONS[park_id]["remarks"][other]["after"])

    def test_repeat_import_through_run_does_not_restore_stale_remarks(self):
        root = ET.Element("CarPark")
        root.extend(stale_row(park_id) for park_id in ("7075", "7094"))
        for i in range(parks.MIN_CAR_PARKS - 2):
            root.append(stale_row("7075", record_id=str(8000 + i)))
        xml = ET.tostring(root, encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "car-parks.json"
            with (
                patch.dict(os.environ, {"DATAGOVMO_APPCODE": "test-only"}),
                patch.object(parks, "fetch_xml", return_value=xml),
                patch.object(parks, "OUTPUT_PATH", output),
                patch.object(parks, "datetime", FixedDatetime),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(parks.run(), 0)
                first = json.loads(output.read_text())
                self.assertEqual(parks.run(), 0)
                second = json.loads(output.read_text())
            self.assertEqual(first, second)
            self.assertEqual(len(second["carParks"]), parks.MIN_CAR_PARKS)
            self.assertEqual(second["fetchedAtUtc"], FixedDatetime.now(timezone.utc).isoformat())
            by_id = {r["id"]: r for r in second["carParks"]}
            for park_id in ("7075", "7094"):
                self.assertEqual(remarks(by_id[park_id]), {
                    loc: rule["after"] for loc, rule in parks.REMARK_CORRECTIONS[park_id]["remarks"].items()
                })
            self.assertEqual(remarks(by_id["8000"]), {
                loc: rule["before"] for loc, rule in parks.REMARK_CORRECTIONS["7075"]["remarks"].items()
            })

    def test_committed_snapshot_matches_corrections_if_upstream_is_still_stale(self):
        snapshot = json.loads(parks.OUTPUT_PATH.read_text(encoding="utf-8"))
        by_id = {row["id"]: row for row in snapshot["carParks"]}
        for park_id, rule in parks.REMARK_CORRECTIONS.items():
            for locale, correction in rule["remarks"].items():
                with self.subTest(park=park_id, locale=locale):
                    self.assertNotEqual(remarks(by_id[park_id])[locale], correction["before"])


if __name__ == "__main__":
    unittest.main()
