import unittest
from itertools import combinations

from stage12 import select_stage12, split


class Stage12Tests(unittest.TestCase):
    def setUp(self):
        self.s = {
            n: dict(pop=n, full=0.6 - 0.05 * n, market=0.1, history=0.4, tree=0.4)
            for n in range(1, 10)
        }
        self.four = [1, 2, 3, 4]

    def test_six(self):
        four, bets = split(self.four, self.s, {"9": 0.2})
        self.assertEqual(four, self.four)
        self.assertEqual(len(bets), 4)
        self.assertIn((1, 2, 6), bets)
        self.assertNotIn((2, 3, 4), bets)

    def test_keep_long_tickets(self):
        four, bets = split([1, 2, 3, 6], self.s, {"9": 0.2})
        self.assertEqual(len(bets), 4)
        self.assertEqual(sum(6 in b for b in bets), 3)
        self.assertIn((1, 2, 9), bets)

    def test_keep_two_long(self):
        four, bets = split([1, 2, 6, 7], self.s, {})
        self.assertEqual(bets, list(combinations(four, 3)))

    def test_priority_and_scratch(self):
        card = dict(entries=[{"active": True, "馬番": i} for i in self.four])
        rows = [dict(horse_no=i) for i in self.four]
        record = dict(
            win=dict(combinations={str(i): {} for i in self.four}),
            trio=dict(
                combinations={
                    "-".join(map(str, b)): {} for b in combinations(self.four, 3)
                }
            ),
        )
        for decision in [(self.four, [], 0), (self.four, [(1, 2, 3)], 400)]:
            self.assertEqual(
                select_stage12(
                    lambda *a: decision, None, card, rows, None, record, None
                ),
                decision,
            )
        record["win"]["combinations"]["5"] = {}
        with self.assertRaisesRegex(ValueError, "不一致"):
            select_stage12(lambda *a: decision, None, card, rows, None, record, None)
