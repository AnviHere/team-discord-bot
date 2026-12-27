import unittest
from types import SimpleNamespace

import logic


def _att(filename: str) -> SimpleNamespace:
    return SimpleNamespace(filename=filename)


class BatchSubmitAttachmentMatchingTests(unittest.TestCase):
    def test_empty_tasks_or_attachments_returns_error(self) -> None:
        task = {"id": 1, "title": "Hero Sprite Idle"}
        att = _att("hero_sprite_idle.png")

        pairs, mode, err = logic.match_batch_attachments([], [att])
        self.assertEqual(pairs, [])
        self.assertEqual(mode, "error")
        self.assertIsInstance(err, str)
        self.assertTrue(err.strip())

        pairs, mode, err = logic.match_batch_attachments([task], [])
        self.assertEqual(pairs, [])
        self.assertEqual(mode, "error")
        self.assertIsInstance(err, str)
        self.assertTrue(err.strip())

        pairs, mode, err = logic.match_batch_attachments([], [])
        self.assertEqual(pairs, [])
        self.assertEqual(mode, "error")
        self.assertIsInstance(err, str)
        self.assertTrue(err.strip())

    def test_single_task_and_single_attachment_is_shared(self) -> None:
        task = {"id": 1, "title": "Title Screen Logo"}
        att = _att("logo.png")

        pairs, mode, err = logic.match_batch_attachments([task], [att])
        self.assertEqual(pairs, [(task, att)])
        self.assertEqual(mode, "shared")
        self.assertIsNone(err)

    def test_multiple_tasks_with_single_shared_attachment(self) -> None:
        tasks = [
            {"id": 1, "title": "Main Menu Background"},
            {"id": 2, "title": "Settings Panel Background"},
            {"id": 3, "title": "Pause Overlay Background"},
        ]
        shared = _att("shared_background.png")

        pairs, mode, err = logic.match_batch_attachments(tasks, [shared])
        self.assertEqual(mode, "shared")
        self.assertIsNone(err)
        self.assertEqual(pairs, [(t, shared) for t in tasks])

    def test_equal_count_with_clear_filename_token_overlap(self) -> None:
        task_hero = {"id": 1, "title": "Hero Walk Cycle"}
        task_goblin = {"id": 2, "title": "Goblin Attack Sprite"}
        task_potion = {"id": 3, "title": "Health Potion Icon"}

        att_potion = _att("health_potion_icon_v2.png")
        att_hero = _att("hero-walk-cycle.png")
        att_goblin = _att("goblin_attack_sprite.png")

        pairs, mode, err = logic.match_batch_attachments(
            [task_hero, task_goblin, task_potion],
            [att_potion, att_hero, att_goblin],
        )
        self.assertEqual(mode, "one_to_one")
        self.assertIsNone(err)
        self.assertEqual(
            pairs,
            [
                (task_hero, att_hero),
                (task_goblin, att_goblin),
                (task_potion, att_potion),
            ],
        )

    def test_equal_count_with_generic_filenames_falls_back_to_selection_order(self) -> None:
        task_a = {"id": 10, "title": "Forest Tileset"}
        task_b = {"id": 11, "title": "Dungeon Wall"}
        att_1 = _att("img1.png")
        att_2 = _att("img2.png")

        pairs, mode, err = logic.match_batch_attachments(
            [task_a, task_b],
            [att_1, att_2],
        )
        self.assertEqual(mode, "one_to_one")
        self.assertIsNone(err)
        self.assertEqual(pairs, [(task_a, att_1), (task_b, att_2)])

    def test_count_mismatch_returns_error_mentioning_counts(self) -> None:
        tasks = [
            {"id": 1, "title": "Task One"},
            {"id": 2, "title": "Task Two"},
            {"id": 3, "title": "Task Three"},
        ]
        attachments = [_att("one.png"), _att("two.png")]

        pairs, mode, err = logic.match_batch_attachments(tasks, attachments)
        self.assertEqual(pairs, [])
        self.assertEqual(mode, "error")
        self.assertIsNotNone(err)
        self.assertIn("3", err)
        self.assertIn("2", err)

    def test_over_ten_tasks_with_mismatched_count_includes_guidance(self) -> None:
        tasks = [{"id": i, "title": f"Asset {i}"} for i in range(1, 13)]
        attachments = [_att(f"file_{i}.png") for i in range(1, 4)]

        pairs, mode, err = logic.match_batch_attachments(tasks, attachments)
        self.assertEqual(pairs, [])
        self.assertEqual(mode, "error")
        self.assertIsNotNone(err)
        lower_err = err.lower()
        self.assertIn("12", err)
        self.assertIn("3", err)
        self.assertIn("1", err)
        self.assertIn("10", err)
        self.assertTrue(
            "shared" in lower_err or "up to 10" in lower_err,
            f"Expected guidance about 1 shared image or up to 10 tasks, got: {err!r}",
        )


if __name__ == "__main__":
    unittest.main()
