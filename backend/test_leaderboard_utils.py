import unittest
from datetime import datetime, timedelta, timezone

from leaderboard_utils import rank_best_verified_scores


class BestVerifiedLeaderboardTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    def rank(self, rows, limit=100):
        return rank_best_verified_scores(
            rows,
            "same-tournament-session",
            lambda uid: uid != "banned",
            limit,
        )

    def test_one_entry_per_player_and_only_best_verified_score(self):
        rows = [
            {"telegram_id": "1", "score": 100, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now},
            {"telegram_id": "1", "score": 250, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now + timedelta(minutes=1)},
            {"telegram_id": "1", "score": 90, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now + timedelta(minutes=2)},
        ]
        ranked = self.rank(rows)
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["score"], 250)

    def test_equal_scores_use_earliest_server_achievement(self):
        rows = [
            {"telegram_id": "later", "score": 500, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now + timedelta(minutes=5)},
            {"telegram_id": "earlier", "score": 500, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now},
        ]
        self.assertEqual([row["telegram_id"] for row in self.rank(rows)],
                         ["earlier", "later"])

    def test_unverified_wrong_session_and_banned_scores_are_excluded(self):
        rows = [
            {"telegram_id": "unverified", "score": 999, "session_key": "same-tournament-session",
             "verification_status": "client_submitted", "created_at": self.now},
            {"telegram_id": "wrong-session", "score": 999, "session_key": "another-session",
             "verification_status": "server_replayed", "created_at": self.now},
            {"telegram_id": "banned", "score": 999, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now},
            {"telegram_id": "valid", "score": 100, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now},
        ]
        self.assertEqual([row["telegram_id"] for row in self.rank(rows)], ["valid"])

    def test_missing_timestamp_ranks_after_a_known_equal_score(self):
        rows = [
            {"telegram_id": "unknown-time", "score": 200, "session_key": "same-tournament-session",
             "verification_status": "server_replayed"},
            {"telegram_id": "known-time", "score": 200, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now},
        ]
        self.assertEqual([row["telegram_id"] for row in self.rank(rows)],
                         ["known-time", "unknown-time"])

    def test_limit_is_applied_after_unique_player_ranking(self):
        rows = [
            {"telegram_id": str(i), "score": i, "session_key": "same-tournament-session",
             "verification_status": "server_replayed", "created_at": self.now}
            for i in range(1, 5)
        ]
        self.assertEqual(len(self.rank(rows, limit=2)), 2)


if __name__ == "__main__":
    unittest.main()
