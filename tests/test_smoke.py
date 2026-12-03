import unittest

import sub_auto_router


class SmokeTest(unittest.TestCase):
    def test_package_imports(self):
        self.assertIsNotNone(sub_auto_router)


if __name__ == "__main__":
    unittest.main()
