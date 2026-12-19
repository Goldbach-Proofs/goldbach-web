import ipaddress
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.web import geo


class ChinaIPRangesTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "apnic.txt"

    def write(self, *lines):
        self.path.write_text("\n".join(lines), encoding="utf-8")

    def test_unsorted_overlapping_and_adjacent_allocations(self):
        self.write(
            "apnic|CN|ipv4|192.0.2.14|1|20240101|assigned",
            "apnic|CN|ipv4|192.0.2.7|3|20240101|allocated",
            "apnic|CN|ipv4|192.0.2.9|2|20240101|assigned",
            "apnic|CN|ipv4|192.0.2.11|2|20240101|allocated",
            "apnic|CN|ipv6|2001:db8::4|126|20240101|assigned",
            "apnic|CN|ipv6|2001:db8::|126|20240101|allocated",
            "apnic|CN|ipv6|2001:db8::2|128|20240101|allocated",
        )
        ranges = geo.china_ip_ranges(self.path)
        self.assertEqual(ranges, geo.build_ip_ranges(geo.china_networks(self.path)))
        for n in range(6, 16):
            address = ipaddress.ip_address(f"192.0.2.{n}")
            self.assertEqual(geo.is_ip_in_ranges(address, ranges), 7 <= n <= 12 or n == 14)
        for n in range(9):
            address = ipaddress.ip_address("2001:db8::") + n
            self.assertEqual(geo.is_ip_in_ranges(address, ranges), n < 8)

    def test_empty_or_ignored_rows(self):
        self.write(
            "apnic|CN|ipv4|bad|1",
            "apnic|JP|ipv4|bad|1|20240101|assigned",
            "apnic|CN|ipv6|bad|1|20240101|reserved",
            "apnic|CN|asn|bad|1|20240101|allocated",
        )
        self.assertEqual(geo.china_ip_ranges(self.path), {4: ((), ()), 6: ((), ())})
        self.assertEqual(list(geo.china_networks(self.path)), [])

    def test_standby_parse_is_shared_only_for_identical_input(self):
        geo._parse_ranges.cache_clear()
        self.addCleanup(geo._parse_ranges.cache_clear)
        self.write("apnic|CN|ipv4|192.0.2.1|1|20240101|allocated")
        with patch.object(geo, "_china_delegations", wraps=geo._china_delegations) as parse:
            preview = geo.china_ip_ranges(self.path)
            preview.clear()
            live = geo.china_ip_ranges(self.path)
            self.assertEqual(parse.call_count, 1)
            ip = ipaddress.ip_address("192.0.2.1")
            self.assertTrue(geo.is_ip_in_ranges(ip, live))
            self.write("apnic|CN|ipv4|192.0.2.2|1|20240101|allocated")
            self.assertFalse(geo.is_ip_in_ranges(ip, geo.china_ip_ranges(self.path)))
            self.assertEqual(parse.call_count, 2)
            self.write("apnic|CN|ipv4|invalid|1|20240101|allocated")
            with self.assertRaises(ipaddress.AddressValueError):
                geo.china_ip_ranges(self.path)

    def test_network_iterator_stays_lazy_and_preserves_cidr_splits(self):
        self.write(
            "apnic|CN|ipv4|192.0.2.7|3|20240101|allocated",
            "apnic|CN|ipv6|2001:db8::|64|20240101|assigned",
            "apnic|CN|ipv4|invalid|3|20240101|allocated",
        )
        networks = geo.china_networks(self.path)
        self.assertEqual([str(next(networks)) for _ in range(3)],
                         ["192.0.2.7/32", "192.0.2.8/31", "2001:db8::/64"])
        with self.assertRaises(ipaddress.AddressValueError):
            next(networks)

    def test_invalid_delegations_fail_in_both_paths(self):
        for allocation, error in (
            ("ipv4|invalid|1", ipaddress.AddressValueError),
            ("ipv4|192.0.2.1|oops", ValueError),
            ("ipv4|192.0.2.1|0", ValueError),
            ("ipv4|192.0.2.1|-1", ValueError),
            ("ipv4|255.255.255.255|1", ipaddress.AddressValueError),
            ("ipv6|2001:db8::1|64", ValueError),
            ("ipv6|2001:db8::|129", ipaddress.NetmaskValueError),
        ):
            with self.subTest(allocation=allocation):
                self.write(f"apnic|CN|{allocation}|20240101|allocated")
                with self.assertRaises(error):
                    list(geo.china_networks(self.path))
                with self.assertRaises(error):
                    geo.china_ip_ranges(self.path)
