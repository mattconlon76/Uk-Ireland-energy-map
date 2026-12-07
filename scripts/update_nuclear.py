#!/usr/bin/env python3
"""Safely refresh Nuclear_Operations.json from EDF's generating-status page.

Install: pip install requests beautifulsoup4
Run: python scripts/update_nuclear.py
Test: python scripts/update_nuclear.py --test

Both input JSON files must contain arrays of station records.
Existing asset IDs and additional operational fields are preserved.
"""

import argparse
import copy
import json
import logging
import os
import re
import sys
import tempfile
import unittest

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup


SOURCE_URL = "https://www.edfenergy.com/energy/power-station/daily-statuses"

NAMES = (
    "Torness",
    "Sizewell B",
    "Heysham 2",
    "Heysham 1",
    "Hartlepool",
)

EXPECTED_TURBINES = {name: 2 for name in NAMES}

FIELDS = {
    "Status": "status",
    "Shutdown category": "shutdown_category",
    "Expected return to service date": "expected_return_to_service",
    "Date of next statutory outage": "next_statutory_outage",
}

REACTOR = re.compile(r"Reactor\s+(\d+)", re.I)
TURBINE = re.compile(r"Turbine\s+Generator\s+(\d+)", re.I)
NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?")

LOG = logging.getLogger("nuclear")


class DataError(ValueError):
    pass


def key(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def edf_time(text):
    """Convert EDF UK local reporting time to ISO 8601."""
    for pattern in (
        "%a, %d/%m/%Y - %H:%M",
        "%d/%m/%Y - %H:%M",
    ):
        try:
            naive = datetime.strptime(text, pattern)
            return naive.replace(
                tzinfo=ZoneInfo("Europe/London")
            ).isoformat(timespec="minutes")
        except ValueError:
            continue

    raise DataError(f"Invalid EDF reporting time: {text!r}")


def download():
    response = requests.get(
        SOURCE_URL,
        timeout=30,
        headers={
            "User-Agent": "EnergyIntelligenceMap/1.0",
            "Accept": "text/html",
        },
    )

    response.raise_for_status()

    if not response.text.strip():
        raise DataError("EDF returned an empty page")

    return response.text


def direct_text(node):
    return " ".join(node.stripped_strings).strip()


def labelled_value(scope, label):
    """Extract a labelled value within one turbine element."""
    tokens = [
        " ".join(text.split())
        for text in scope.stripped_strings
    ]

    positions = [
        i for i, text in enumerate(tokens)
        if text == label
    ]

    if len(positions) > 1:
        raise DataError(f"Duplicate {label} in turbine")

    if not positions:
        return None

    i = positions[0]

    if i + 1 >= len(tokens) or tokens[i + 1] in FIELDS:
        raise DataError(f"Missing {label} value")

    return tokens[i + 1]


def sections(html):
    soup = BeautifulSoup(html, "html.parser")

    reports = soup.select("section.daily-status-report")
    found = {}

    for report in reports:
        heading = report.select_one(
            "h2, h3, .station-name"
        )

        if heading is None:
            raise DataError(
                "EDF report missing station heading"
            )

        heading_name = direct_text(heading)

        matches = [
            name for name in NAMES
            if key(name) == key(heading_name)
        ]

        if not matches:
            continue

        name = matches[0]

        if name in found:
            raise DataError(
                f"Duplicate EDF report: {name}"
            )

        found[name] = report

    if set(found) != set(NAMES):
        missing = sorted(set(NAMES) - set(found))
        raise DataError(
            f"EDF station coverage mismatch: missing {missing}"
        )

    return found


def timestamp_from_report(report, label):
    """Extract the explicit timezone-aware HTML datetime."""
    candidates = []

    for node in report.find_all(string=True):
        if " ".join(node.split()) != label:
            continue

        parent = node.parent

        for scope in (parent, parent.parent):
            if scope is None:
                continue

            times = scope.select("time[datetime]")

            if len(times) == 1:
                candidates.append(times[0]["datetime"])
                break

    if len(candidates) != 1:
        raise DataError(
            f"Missing or ambiguous {label} timestamp"
        )

    raw = candidates[0].strip()

    try:
        dt = datetime.fromisoformat(
            raw.replace("Z", "+00:00")
        )
    except ValueError as error:
        raise DataError(
            f"Invalid EDF datetime {raw!r}"
        ) from error

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise DataError(
            f"EDF datetime missing UTC offset: {raw!r}"
        )

    return raw


def parse_station(name, report):
    reactors = []

    for reactor_node in report.select(".reactor"):
        if reactor_node.find_parent(
            class_="reactor"
        ) is not None:
            raise DataError(
                f"{name}: nested reactor blocks"
            )

        heading = reactor_node.select_one(
            "h3, h4, .reactor-name"
        )

        match = (
            REACTOR.fullmatch(direct_text(heading))
            if heading else None
        )

        if not match:
            raise DataError(
                f"{name}: reactor number missing"
            )

        reactor = {
            "reactor": match.group(1),
            "turbines": [],
        }

        for turbine_node in reactor_node.select(".turbine"):
            if turbine_node.find_parent(
                class_="reactor"
            ) is not reactor_node:
                raise DataError(
                    f"{name}: turbine outside reactor"
                )

            title = turbine_node.select_one(
                ".name, h4, h5, .turbine-name"
            )

            turbine_match = (
                TURBINE.fullmatch(direct_text(title))
                if title else None
            )

            if not turbine_match:
                raise DataError(
                    f"{name}: turbine number missing"
                )

            readings = turbine_node.select(
                ".generation-amount"
            )

            if len(readings) != 1:
                raise DataError(
                    f"{name}: expected one generation reading"
                )

            raw = (
                direct_text(readings[0])
                .replace(",", "")
                .removesuffix(" MW")
                .strip()
            )

            if not NUMBER.fullmatch(raw):
                raise DataError(
                    f"{name}: invalid generation {raw!r}"
                )

            turbine = {
                "turbine": turbine_match.group(1),
                "generation_mw": float(raw),
            }

            for label, field in FIELDS.items():
                value = labelled_value(
                    turbine_node,
                    label,
                )

                if value is not None:
                    turbine[field] = value

            reactor["turbines"].append(turbine)

        if not reactor["turbines"]:
            raise DataError(
                f"{name}: reactor without turbines"
            )

        reactors.append(reactor)

    turbines = [
        turbine
        for reactor in reactors
        for turbine in reactor["turbines"]
    ]

    if len(turbines) != EXPECTED_TURBINES[name]:
        raise DataError(
            f"{name}: expected 2 turbines, "
            f"found {len(turbines)}"
        )

    identifiers = [
        (reactor["reactor"], turbine["turbine"])
        for reactor in reactors
        for turbine in reactor["turbines"]
    ]

    if len(set(identifiers)) != len(identifiers):
        raise DataError(
            f"{name}: duplicate turbine IDs"
        )

    for turbine in turbines:
        if (
            not turbine.get("status")
            or not -2000 <= turbine["generation_mw"] <= 2000
        ):
            raise DataError(
                f"{name}: invalid turbine status or generation"
            )

    def offline(turbine):
        status = turbine["status"].lower()

        return bool(
            turbine.get("shutdown_category")
        ) or any(
            word in status
            for word in (
                "shutdown",
                "shut down",
                "outage",
                "trip",
                "offline",
                "off line",
            )
        )

    down = sum(
        offline(turbine)
        for turbine in turbines
    )

    reduced = any(
        "reduced" in turbine["status"].lower()
        for turbine in turbines
    )

    if down == len(turbines):
        operating_status = "Shutdown"
    elif down:
        operating_status = "Partial outage"
    elif reduced:
        operating_status = "Reduced generation"
    else:
        operating_status = "Operational"

    outages = [
        turbine["next_statutory_outage"]
        for turbine in turbines
        if turbine.get("next_statutory_outage")
    ]

    def month_order(value):
        for fmt in ("%b %Y", "%B %Y"):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue

        raise DataError(
            f"{name}: invalid statutory outage date {value!r}"
        )

    next_outage = (
        min(outages, key=month_order)
        if outages else None
    )

    return {
        "name": name,
        "generation_mw": round(
            sum(
                turbine["generation_mw"]
                for turbine in turbines
            ),
            3,
        ),
        "operating_status": operating_status,
        "next_statutory_outage": next_outage,
        "data_timestamp": timestamp_from_report(
            report,
            "Generation (MW) data as at",
        ),
        "last_updated": timestamp_from_report(
            report,
            "Last updated",
        ),
        "reactors": reactors,
    }


def load_array(path):
    data = json.loads(
        path.read_text(encoding="utf-8")
    )

    if (
        not isinstance(data, list)
        or not all(isinstance(row, dict) for row in data)
    ):
        raise DataError(
            f"{path} must be a JSON array of objects"
        )

    return data


def merge(assets, existing, parsed):
    """Preserve existing IDs, record order and additional fields."""
    asset_by_name = {}

    for row in assets:
        if key(row.get("name", "")) in {
            key(name) for name in NAMES
        }:
            name = next(
                name for name in NAMES
                if key(name) == key(row["name"])
            )

            if (
                name in asset_by_name
                or row.get("id") is None
            ):
                raise DataError(
                    f"Missing/duplicate station asset ID: {name}"
                )

            asset_by_name[name] = row["id"]

    if (
        set(asset_by_name) != set(NAMES)
        or len({
            str(value)
            for value in asset_by_name.values()
        }) != 5
    ):
        raise DataError(
            "Asset file must contain five unique EDF station IDs"
        )

    if len(existing) != 5:
        raise DataError(
            "Operations file must contain exactly five records"
        )

    by_id = {}

    for row in existing:
        if (
            row.get("id") is None
            or str(row["id"]) in by_id
        ):
            raise DataError(
                "Operations records have missing or duplicate IDs"
            )

        by_id[str(row["id"])] = row

    if set(by_id) != {
        str(value)
        for value in asset_by_name.values()
    }:
        raise DataError(
            "Operations IDs do not match station asset IDs"
        )

    result = copy.deepcopy(existing)

    for row in result:
        name = next(
            name
            for name, asset_id in asset_by_name.items()
            if str(asset_id) == str(row["id"])
        )

        if key(row.get("name", "")) != key(name):
            raise DataError(
                f"Operations name/ID mismatch for {name}"
            )

        if name not in parsed:
            raise DataError(
                f"Missing extracted station: {name}"
            )

        row.update(parsed[name])

        row["name"] = by_id[
            str(row["id"])
        ]["name"]

    return result


def atomic_save(path, data):
    descriptor, temp = tempfile.mkstemp(
        prefix=".nuclear_",
        suffix=".json",
        dir=path.parent,
    )

    try:
        with os.fdopen(
            descriptor,
            "w",
            encoding="utf-8",
        ) as file:
            json.dump(
                data,
                file,
                indent=2,
                ensure_ascii=False,
                allow_nan=False,
            )

            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        os.replace(temp, path)

    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def update(assets_path, operations_path, html=None):
    assets = load_array(assets_path)
    existing = load_array(operations_path)

    extracted = {
        name: parse_station(name, report)
        for name, report in sections(
            html if html is not None else download()
        ).items()
    }

    updated = merge(
        assets,
        existing,
        extracted,
    )

    atomic_save(
        operations_path,
        updated,
    )

    return updated


SNAPSHOT = {
    "Torness": [
        ("1", "1", 611, "Nominal full load", "Sep 2027", None),
        ("2", "2", 559, "Nominal full load", "Apr 2029", None),
    ],
    "Sizewell B": [
        ("1", "1", 602, "Nominal full load", "Feb 2028", None),
        ("1", "2", 602, "Nominal full load", "Feb 2028", None),
    ],
    "Heysham 2": [
        (
            "7", "7", 528,
            "At reduced load on standby boiler feed pumps",
            "May 2028", None,
        ),
        ("8", "8", -22, "Statutory outage", None, "Planned"),
    ],
    "Heysham 1": [
        ("1", "1", 503, "Nominal full load", "Jun 2027", None),
        (
            "2", "2", -13,
            "Shutdown to address boiler tube leak",
            "Apr 2029", "Non planned",
        ),
    ],
    "Hartlepool": [
        ("1", "1", -38, "Unplanned trip", "Sep 2028", "Non planned"),
        ("2", "2", 578, "Nominal full load", None, None),
    ],
}


def snapshot_html():
    """Representative EDF HTML structure for offline testing."""
    parts = ["<main>"]

    for name, turbines in SNAPSHOT.items():
        parts += [
            f'<section class="daily-status-report"><h2>{name}</h2>',
            (
                '<div class="updated">'
                '<span>Last updated</span>'
                '<time datetime="2026-12-04T11:30:00+00:00">'
                'Fri, 04/12/2026 - 11:30'
                '</time></div>'
            ),
            (
                '<div class="as-at">'
                '<span>Generation (MW) data as at</span>'
                '<time datetime="2026-12-04T11:30:00+00:00">'
                'Fri, 04/12/2026 - 11:30'
                '</time></div>'
            ),
        ]

        previous = None

        for reactor, turbine, mw, status, outage, shutdown in turbines:
            if reactor != previous:
                if previous is not None:
                    parts.append("</div>")

                parts.append(
                    f'<div class="reactor"><h3>Reactor {reactor}</h3>'
                )

                previous = reactor

            parts += [
                '<div class="turbine">',
                (
                    '<div class="name">'
                    f'<div>Turbine Generator {turbine}</div>'
                    '</div>'
                ),
                f'<span class="generation-amount">{mw}</span>',
                '<span>MW</span>',
            ]

            if shutdown:
                parts += [
                    '<div>Shutdown category</div>',
                    f'<div>{shutdown}</div>',
                    '<div>Expected return to service date</div>',
                    '<div>December 10 2026</div>',
                ]

            parts += [
                '<div>Status</div>',
                f'<div>{status}</div>',
            ]

            if outage:
                parts += [
                    '<div>Date of next statutory outage</div>',
                    f'<div>{outage}</div>',
                ]

            parts.append("</div>")

        parts.append("</div></section>")

    return "".join(parts) + "</main>"


class Tests(unittest.TestCase):

    def test_snapshot_totals_status_and_offsets(self):
        reports = {
            name: parse_station(name, report)
            for name, report in sections(snapshot_html()).items()
        }

        self.assertEqual(len(reports), 5)
        self.assertEqual(set(reports), set(NAMES))

        total_turbines = sum(
            len(reactor["turbines"])
            for station in reports.values()
            for reactor in station["reactors"]
        )

        self.assertEqual(total_turbines, 10)

        for station in reports.values():
            self.assertEqual(
                sum(
                    len(reactor["turbines"])
                    for reactor in station["reactors"]
                ),
                2,
            )

        expected = {
            "Sizewell B": 1204,
            "Torness": 1170,
            "Hartlepool": 540,
            "Heysham 1": 490,
            "Heysham 2": 506,
        }

        self.assertEqual(
            {
                name: value["generation_mw"]
                for name, value in reports.items()
            },
            expected,
        )

        for name in (
            "Hartlepool",
            "Heysham 1",
            "Heysham 2",
        ):
            self.assertEqual(
                reports[name]["operating_status"],
                "Partial outage",
            )

        self.assertEqual(
            reports["Sizewell B"]["operating_status"],
            "Operational",
        )

        self.assertEqual(
            reports["Torness"]["data_timestamp"],
            "2026-12-04T11:30:00+00:00",
        )

        self.assertEqual(
            edf_time("Fri, 03/07/2026 - 11:30"),
            "2026-07-03T11:30+01:00",
        )

        self.assertEqual(
            [
                turbine["generation_mw"]
                for reactor in reports["Heysham 2"]["reactors"]
                for turbine in reactor["turbines"]
            ],
            [528, -22],
        )

    def test_preserve_ids_array_and_existing_fields(self):
        assets = [
            {"id": f"asset-{i}", "name": name}
            for i, name in enumerate(NAMES)
        ]

        existing = [
            {
                "id": asset["id"],
                "name": asset["name"],
                "generation_mw": 0,
                "operating_status": "old",
                "next_statutory_outage": None,
                "data_timestamp": "old",
                "map_colour": "blue",
            }
            for asset in assets
        ]

        reports = {
            name: parse_station(name, report)
            for name, report in sections(snapshot_html()).items()
        }

        result = merge(assets, existing, reports)

        self.assertIsInstance(result, list)

        self.assertEqual(
            [row["id"] for row in result],
            [asset["id"] for asset in assets],
        )

        self.assertTrue(
            all(
                row["map_colour"] == "blue"
                and "reactors" in row
                for row in result
            )
        )

        with self.assertRaises(DataError):
            merge(assets, existing[:-1], reports)

    def test_failed_extraction_keeps_existing_file(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            assets_path = Path(folder) / "Nuclear_Stations.json"
            operations_path = Path(folder) / "Nuclear_Operations.json"

            assets = [
                {"id": f"asset-{i}", "name": name}
                for i, name in enumerate(NAMES)
            ]

            original = [
                {
                    "id": asset["id"],
                    "name": asset["name"],
                    "generation_mw": 999,
                    "operating_status": "old",
                    "next_statutory_outage": None,
                    "data_timestamp": "old",
                }
                for asset in assets
            ]

            assets_path.write_text(
                json.dumps(assets),
                encoding="utf-8",
            )

            operations_path.write_text(
                json.dumps(original),
                encoding="utf-8",
            )

            before = operations_path.read_bytes()

            with self.assertRaises(DataError):
                update(
                    assets_path,
                    operations_path,
                    html="<p>Invalid EDF report</p>",
                )

            self.assertEqual(
                operations_path.read_bytes(),
                before,
            )

    def test_missing_station_rejected(self):
        with self.assertRaises(DataError):
            sections(
                snapshot_html().replace(
                    "<h2>Hartlepool</h2>",
                    "<h2>Unknown</h2>",
                )
            )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__
    )

    parser.add_argument(
        "--assets",
        type=Path,
        default=Path("Nuclear_Stations.json"),
    )

    parser.add_argument(
        "--output",
        type=Path,
        default=Path("Nuclear_Operations.json"),
    )

    parser.add_argument(
        "--test",
        action="store_true",
        help="Run offline EDF snapshot tests",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    if args.test:
        result = unittest.TextTestRunner(
            verbosity=2
        ).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(
                Tests
            )
        )

        return 0 if result.wasSuccessful() else 1

    try:
        records = update(
            args.assets,
            args.output,
        )

        LOG.info(
            "Updated %s: %s",
            args.output,
            ", ".join(
                f"{row['name']} {row['generation_mw']:g} MW"
                for row in records
            ),
        )

        return 0

    except (
        requests.RequestException,
        DataError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ) as error:
        LOG.error(
            "Update aborted, existing Nuclear_Operations.json "
            "preserved: %s",
            error,
        )

        return 1


if __name__ == "__main__":
    sys.exit(main())
