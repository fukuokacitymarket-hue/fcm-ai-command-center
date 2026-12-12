"""#27: the command help is in Japanese; command names, options and choices are unchanged."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import paths  # noqa: E402  (cli is imported lazily: it pulls in schedule, which
#   test_ops configures through the environment at its own import)

paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


def parser():
    from fcmacc import cli
    return cli.build_parser()


def help_of(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            parser().parse_args(list(argv) + ["--help"])
        except SystemExit as e:
            assert e.code == 0, e.code
    return out.getvalue()


class TestHelp(unittest.TestCase):
    def test_top_level_help_is_japanese(self):
        text = help_of()
        self.assertTrue(text.startswith("使い方：fcmacc"))
        for word in ("引数", "オプション", "この説明を出して終わる", "タスク表", "監査ログ"):
            self.assertIn(word, text)
        for english in ("usage:", "show this help message", "optional arguments", "positional arguments"):
            self.assertNotIn(english, text)

    def test_every_subcommand_has_a_japanese_help_line(self):
        sub = next(a for a in parser()._actions if a.dest == "cmd")
        for choice in sub._choices_actions:
            self.assertRegex(choice.help or "", r"[ぁ-んァ-ヶ一-龥]", choice.dest)

    def test_nested_help_and_options_are_japanese(self):
        text = help_of("task", "start")
        self.assertIn("所有権を取り", help_of("task"))
        self.assertIn("会話のID", text)
        self.assertIn("--session SESSION", text)             # option names stay as they are
        self.assertIn("{set,clear,status,project}", help_of("goal"))

    def test_parse_errors_are_japanese_and_exit_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            parser().parse_args(["task", "start"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("エラー：", err.getvalue())
        self.assertIn("使い方：", err.getvalue())

    def error_of(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            parser().parse_args(list(argv))
        self.assertEqual(cm.exception.code, 2)
        return err.getvalue().splitlines()[-1]

    def test_argparse_error_bodies_are_japanese(self):                     # #30
        self.assertIn("次の引数が必要です：", self.error_of("task", "start"))
        line = self.error_of("task", "nosuch")
        self.assertIn("選べない値です：'nosuch'（選べるのは ", line)
        self.assertIn("引数 操作：", line)                                    # the argument name stays
        self.assertIn("int として読めない値です：'x'", self.error_of("task", "add", "題", "--priority", "x"))
        self.assertIn("値が1つ必要です", self.error_of("task", "add", "題", "--priority"))
        self.assertIn("知らない引数です：--nosuch", self.error_of("task", "list", "--nosuch"))
        for line in (self.error_of("task", "start"), self.error_of("task", "nosuch")):
            for english in ("invalid choice", "required", "choose from", "argument "):
                self.assertNotIn(english, line)

    def test_unknown_error_wording_is_kept(self):                           # #30
        from fcmacc import cli
        self.assertEqual(cli._error_ja("something new"), "something new")
        self.assertEqual(cli._error_ja("argument --x: something new"), "引数 --x：something new")

    def test_parsing_is_unchanged(self):
        a = parser().parse_args(["--actor", "human:owner", "task", "add", "題", "--after", "1,2",
                                           "--risk", "L1"])
        self.assertEqual((a.cmd, a.sub, a.title, a.after, a.risk, a.priority, a.actor),
                         ("task", "add", "題", "1,2", "L1", 50, "human:owner"))
        a = parser().parse_args(["review", "packet", "--tasks", "3"])
        self.assertEqual((a.sub, a.tasks, a.reviewer), ("packet", "3", "muse"))


if __name__ == "__main__":
    unittest.main()
