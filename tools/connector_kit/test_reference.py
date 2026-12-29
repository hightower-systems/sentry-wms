import unittest

from reference import HERE, check, read, resolve, unique


class ReferenceTest(unittest.TestCase):
    def setUp(self):
        self.mapping = read(HERE / "mapping.json")
        self.rows = read(HERE / "expected.json")

    def test_baseline(self):
        check(self.mapping, self.rows)

    def test_no_guessing(self):
        for rows in ([], [self.mapping, self.mapping]):
            with self.assertRaises(ValueError):
                resolve(rows)

    def test_binding(self):
        for field in self.mapping:
            with self.subTest(field=field), self.assertRaises(ValueError):
                resolve([{**self.mapping, field: "other"}])

    def test_strict_types(self):
        for value in (True, 1.0):
            with self.assertRaises(ValueError):
                resolve([dict(self.mapping, event_version=value)])
        self.rows[0]["shipped"] = False
        with self.assertRaises(ValueError):
            check(self.mapping, self.rows)

    def test_duplicate_key(self):
        with self.assertRaises(ValueError):
            unique([("sku", "one"), ("sku", "two")])

    def test_extra_fields(self):
        for obj in (self.mapping, self.rows[2]):
            obj["customer"] = "synthetic"
            with self.assertRaises(ValueError):
                check(self.mapping, self.rows)
            del obj["customer"]

    def test_gaps_and_order(self):
        for rows in ([], self.rows[:-1], self.rows[::-1], self.rows * 2):
            with self.assertRaises(ValueError):
                check(self.mapping, rows)

    def test_each_observation_matters(self):
        for row in self.rows:
            for field, value in row.items():
                row[field] = value + 1 if isinstance(value, int) else "different"
                with self.subTest(field=field, step=row["step"]), self.assertRaises(ValueError):
                    check(self.mapping, self.rows)
                row[field] = value


if __name__ == "__main__":
    unittest.main()
