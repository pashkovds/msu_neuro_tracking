"""Regression checks for saving keys repeated in a rig's .env file.

Run: python -m unittest discover -s tests -p test_envfile_duplicates.py
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import envfile


class DuplicateAssignmentsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / ".env"

    def test_first_matching_value_does_not_hide_later_override(self):
        self.path.write_text(
            "MODEL_S3_URI=new_model\nMODEL_S3_URI=rat_pure_model\n"
        )
        self.assertEqual(
            envfile.update(self.path, {"MODEL_S3_URI": "new_model"}),
            ["MODEL_S3_URI"],
        )
        self.assertEqual(envfile.read(self.path)["MODEL_S3_URI"], "new_model")

    def test_only_effective_assignment_changes_and_keeps_comment(self):
        self.path.write_text(
            "MODEL_S3_URI=earlier\n"
            "# MODEL_S3_URI=example\n"
            "export MODEL_S3_URI=rat_pure_model # rig model\n"
            "OTHER=untouched\n"
        )
        envfile.update(self.path, {"MODEL_S3_URI": "new_model"})
        self.assertEqual(
            self.path.read_text(),
            "MODEL_S3_URI=earlier\n"
            "# MODEL_S3_URI=example\n"
            "export MODEL_S3_URI=new_model # rig model\n"
            "OTHER=untouched\n",
        )

    def test_effective_value_already_matches_is_a_true_noop(self):
        original = "MODEL_S3_URI=old\nMODEL_S3_URI=new_model\n"
        self.path.write_text(original)
        self.assertEqual(envfile.update(self.path, {"MODEL_S3_URI": "new_model"}), [])
        self.assertEqual(self.path.read_text(), original)

    def test_clearing_duplicate_model_selects_blank_effective_value(self):
        self.path.write_text("MODEL_S3_URI=\nMODEL_S3_URI=rat_pure_model\n")
        self.assertEqual(
            envfile.update(self.path, {"MODEL_S3_URI": ""}), ["MODEL_S3_URI"]
        )
        self.assertEqual(envfile.read(self.path)["MODEL_S3_URI"], "")


if __name__ == "__main__":
    unittest.main()
