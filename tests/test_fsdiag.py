import os
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from hopt import fsdiag


class FsdiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: (os.chmod(self.tmp / "src" / "secret.pyc", 0o600)
                                 if (self.tmp / "src" / "secret.pyc").exists() else None,
                                 shutil.rmtree(self.tmp, ignore_errors=True)))
        (self.tmp / "src").mkdir()
        (self.tmp / "src" / "ok.txt").write_text("x")
        (self.tmp / "src" / "secret.pyc").write_text("y")

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_a_refused_copy_names_the_file_with_its_owner_and_mode(self):
        os.chmod(self.tmp / "src" / "secret.pyc", 0)
        with self.assertRaises(shutil.Error) as caught:
            try:
                shutil.copytree(self.tmp / "src", self.tmp / "dst")
            except OSError as error:
                raise fsdiag.annotate(error)
        note = "\n".join(caught.exception.__notes__)
        self.assertIn("secret.pyc", note)
        self.assertIn("mode ----------", note)

    def test_files_owned_by_another_user_are_flagged(self):
        with unittest.mock.patch("hopt.fsdiag.os.getuid", return_value=os.getuid() + 1):
            found = fsdiag.foreign(self.tmp / "src")
            text = fsdiag.describe(found[0])
        self.assertEqual(len(found), 2)
        self.assertIn("not owned by this user", text)

    def test_own_files_are_not_flagged(self):
        self.assertEqual(fsdiag.foreign(self.tmp / "src"), [])
        self.assertNotIn("not owned", fsdiag.describe(self.tmp / "src" / "ok.txt"))

    def test_a_failed_git_call_carries_git_message(self):
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            try:
                subprocess.run(["git", "-C", str(self.tmp / "src"), "add", "-A"], capture_output=True, text=True,
                               check=True)
            except subprocess.CalledProcessError as error:
                raise fsdiag.annotate_git(error, self.tmp / "src")
        self.assertIn("git said:", "\n".join(caught.exception.__notes__))
        self.assertIn("not a git repository", "\n".join(caught.exception.__notes__))


if __name__ == "__main__":
    unittest.main()
