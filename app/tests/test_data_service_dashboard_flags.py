import unittest

from app.services.data_service import DataService


class DashboardFlagTests(unittest.TestCase):
    def test_no_delivery_requires_current_shortage(self):
        materials = [
            {
                '物料': '080200000001',
                'total_demand': 10,
                'unrestricted_stock': 6,
                'inspection_stock': 2,
                'current_shortage': 2,
                'projected_shortage': 0,
            },
            {
                '物料': '080200000002',
                'total_demand': 10,
                'unrestricted_stock': 8,
                'inspection_stock': 2,
                'current_shortage': 0,
                'projected_shortage': 2,
            },
        ]

        DataService._compute_dashboard_flags(
            materials,
            demand_details_map={},
            delivery_schedules_map={},
            notified_substitutes=set(),
        )

        self.assertTrue(materials[0]['no_delivery'])
        self.assertFalse(materials[1]['no_delivery'])


if __name__ == '__main__':
    unittest.main()
