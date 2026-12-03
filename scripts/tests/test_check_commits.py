# SPDX-License-Identifier: BSD-3-Clause
"""Unit tests for scripts/check_commits.py."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from check_commits import validate_commit_message


class TestCheckCommits(unittest.TestCase):
    def test_valid_commit(self) -> None:
        msg = (
            "sof-top: Add DSP max clock database keyed by PCI ID\n"
            "\n"
            "The SOF telemetry interface does not publish the DSP core clock.\n"
            "See https://github.com/thesofproject/sof-utils/pull/12/very/long/url/example\n"
            "\n"
            "Signed-off-by: Liam Girdwood <liam.r.girdwood@linux.intel.com>\n"
        )
        self.assertEqual(validate_commit_message("abc1234", msg), [])

    def test_valid_subject_and_sob_only(self) -> None:
        msg = (
            "sof-top: Document DSP clock lookup and add make test\n"
            "\n"
            "Signed-off-by: Kai Vehmanen <kai.vehmanen@linux.intel.com>\n"
        )
        self.assertEqual(validate_commit_message("abc1234", msg), [])

    def test_rejects_missing_prefix_and_long_subject_and_period(self) -> None:
        msg = (
            "Add a very long commit subject without a subsystem prefix that exceeds seventy-five chars.\n"
            "\n"
            "Signed-off-by: Liam Girdwood <liam.r.girdwood@linux.intel.com>\n"
        )
        errs = validate_commit_message("abc1234", msg)
        self.assertTrue(any("exceeds 75" in e for e in errs))
        self.assertTrue(any("<prefix>: <description>" in e for e in errs))
        self.assertTrue(any("trailing period" in e for e in errs))

    def test_rejects_missing_blank_line_and_long_body(self) -> None:
        msg = (
            "ci: Add commit message check\n"
            "Missing blank line after subject and also a very long unwrapped line exceeding seventy-five characters.\n"
            "\n"
            "Signed-off-by: Liam Girdwood <liam.r.girdwood@linux.intel.com>\n"
        )
        errs = validate_commit_message("abc1234", msg)
        self.assertTrue(any("blank line" in e for e in errs))
        self.assertTrue(any("body line exceeds 75" in e for e in errs))

    def test_rejects_missing_or_malformed_sob(self) -> None:
        no_sob = "ci: Add check\n\nBody text.\n"
        self.assertTrue(any("missing 'Signed-off-by:" in e for e in validate_commit_message("a", no_sob)))

        bad_sob = "ci: Add check\n\nSigned-off-by: singleword <a@b.com>\n"
        self.assertTrue(any("malformed Signed-off-by" in e for e in validate_commit_message("a", bad_sob)))

    def test_rejects_wip_and_change_id(self) -> None:
        msg = (
            "WIP: test change\n"
            "\n"
            "Change-Id: I1234567890abcdef\n"
            "Signed-off-by: Liam Girdwood <liam.r.girdwood@linux.intel.com>\n"
        )
        errs = validate_commit_message("abc1234", msg)
        self.assertTrue(any("forbidden prefix" in e for e in errs))
        self.assertTrue(any("Change-Id" in e for e in errs))

    def test_allows_revert_commit_over_75_chars(self) -> None:
        msg = (
            'Revert "sof-builder: Add a long previously merged commit subject that exceeds 75 characters"\n'
            "\n"
            "This reverts commit 1234567890.\n"
            "\n"
            "Signed-off-by: Liam Girdwood <liam.r.girdwood@linux.intel.com>\n"
        )
        self.assertEqual(validate_commit_message("abc1234", msg), [])


if __name__ == "__main__":
    unittest.main()
