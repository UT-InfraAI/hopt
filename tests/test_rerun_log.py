"""The host rerun keeps each arm's command, exit code and output, for the live page's host log."""
from unittest.mock import patch

from hopt import verification
from tests.test_staging import PackageFixture, local_exec


class RerunLogTests(PackageFixture):
    def test_each_arm_records_its_command_exit_code_and_output(self):
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch.object(verification, "_exec", side_effect=local_exec):
            result = verification.rerun_package(self.package, self.base, self.tmp / "rerun", "Python", "t")
        self.assertTrue(result["ok"], result["detail"])
        self.assertEqual([(e["arm"], e["label"], e["returncode"]) for e in result["log"]], [("bug", "fixed", 0), ("fixed", "bug", 0)])
        self.assertTrue(all("run.sh" in e["command"] for e in result["log"]))
