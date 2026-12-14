"""Offline regression checks using a tiny manual tree and a scripted terminal."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import manhunt as m


def fixture(name, desc, synopsis="", refs="", errors=""):
    return (f"NAME\n       {name} - {desc}\nSYNOPSIS\n       {synopsis}\n"
            f"DESCRIPTION\n       {desc}\nERRORS\n       {errors}\nSEE ALSO\n       {refs}\n")


class ManhuntTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        setup = contextlib.ExitStack()
        self.addCleanup(setup.close)
        setup.enter_context(patch.dict(os.environ, MANPATH=tmp.name, MANHUNT_MODEL=""))
        setup.enter_context(patch.object(m, "CACHE", self.root / "cache"))
        setup.enter_context(patch("manhunt.shutil.which", return_value=None))
        m.shutil.which.side_effect = lambda name: name if name == "man" else None
        setup.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.render = setup.enter_context(patch.object(m, "render", side_effect=lambda p, *a: Path(p).read_text()))
        m.page_lines.cache_clear()
        self.addCleanup(m.page_lines.cache_clear)

        self.add("open", fixture("open", "open a file", refs="unlink(2)", errors="ENOENT Missing file"))
        self.add("unlink", fixture("unlink", "delete a file", refs="open(2)"))
        self.add("stat", fixture("stat, fstat", "get file status",
                 "#include <sys/stat.h>\n       int stat(const char *path);\n       int fstat(int fd);", "open(2)"))
        self.add("stat", fixture("stat", "file metadata", "st_mtime st_size"), "3type")
        self.add("getpid", fixture("getpid", "get process identification"))
        self.add("getenv", fixture("getenv", "get an environment variable"), "3")
        self.add("setenv", fixture("setenv", "change an environment variable"), "3")
        self.add("getcwd", fixture("getcwd", "get current working directory"), "3")
        self.add("qsort", fixture("qsort", "sort an array"), "3")
        self.catalog = m.Catalog(m.load_index())

    def add(self, name, text, section="2"):
        page = self.root / ("man" + section) / (name + "." + section)
        page.parent.mkdir(exist_ok=True)
        page.write_text(text)
        return page

    def test_rank(self):
        expected = {"delete a file": "unlink", "get file size": "stat",
                    "st_mtime": "stat", "file modification time": "stat",
                    "get pid": "getpid", "get environment variable": "getenv",
                    "set environment variable": "setenv", "get current working directory": "getcwd",
                    "fstat()": "stat", "open ENOENT": "open"}
        for query, name in expected.items():
            with self.subTest(query=query):
                self.assertEqual(self.catalog.rank(query, 1)[0]["page"], name)
        self.assertEqual(self.catalog.rank("nonexistentword", 1), [])
        self.assertEqual(self.catalog.rank("stat(3type)", 1)[0]["sec"], "3type")
        self.assertTrue(all(d["sec"] == "3" for d in self.catalog.rank("3 get", 10)))

    def test_alias_and_related(self):
        doc = self.catalog.rank("fstat", 1)[0]
        self.assertEqual(m.synopsis(doc, "fstat"), "#include <sys/stat.h>\n\nint fstat(int fd);")
        self.assertEqual([m.page_id(d) for d in self.catalog.related(doc)], ["open(2)"])

    def test_incremental(self):
        self.render.reset_mock()
        docs = m.load_index()
        self.render.assert_not_called()
        self.assertEqual(docs, self.catalog.docs)
        self.add("stat", fixture("stat", "changed metadata", "st_ino"), "3type")
        self.add("close", fixture("close", "close a descriptor"))
        (self.root / "man2" / "unlink.2").unlink()
        docs = m.load_index()
        self.assertEqual(self.render.call_count, 2)
        self.assertNotIn("unlink", [d["page"] for d in docs])
        doc = m.Catalog(docs).rank("stat", 1)[0]
        self.assertIn("st_ino", doc["symbols"])
        self.assertNotIn("st_mtime", doc["symbols"])

    def test_precedence_and_alias_stubs(self):
        other = self.root / "other" / "man2"
        other.mkdir(parents=True)
        (other / "stat.2").write_text(fixture("stat", "wrong copy"))
        os.environ["MANPATH"] += ":" + str(other.parent)
        self.add("fstat", ".so man2/stat.2")
        docs = m.load_index()
        self.assertEqual([d["desc"] for d in docs if m.page_id(d) == "stat(2)"], ["get file status"])
        self.assertNotIn("fstat", [d["page"] for d in docs])

    def play(self, query, keys):
        frames = []
        keys = iter(keys)

        class Screen:
            def getmaxyx(self):
                return 24, 90

            def erase(self):
                frames.append({})

            def addnstr(self, y, x, text, limit, attr):
                frames[-1][y, x] = text[:limit]

            def get_wch(self):
                return next(keys)

        with patch("curses.curs_set"):
            m.browser(Screen(), self.catalog, query, 20)
        self.assertIsNone(next(keys, None))
        return frames

    def test_navigation(self):
        frames = self.play("stat", "\nEr\nq\x0f\t:sort array\n/qsort\nlqq")
        titles = [frame[0, 0] for frame in frames]
        self.assertIn("Related to stat(2)", titles[3])
        self.assertIn("open(2)", titles[4])
        self.assertEqual(titles[3], titles[5])
        self.assertEqual(titles[2], titles[6])
        self.assertEqual(titles[3], titles[7])
        self.assertIn("qsort(3)", titles[-2])
        self.assertIn("sort array /qsort", titles[-1])

    def test_quit_and_cancel(self):
        frames = self.play("stat", "qj/nonexistent\x1bqq")
        self.assertIn("again", frames[1][23, 0])
        self.assertEqual(frames[2][0, 0], frames[-2][0, 0])
        self.assertIn("again", frames[-1][23, 0])

    def test_jump_to_error(self):
        frames = self.play("open ENOENT", "\nqq")
        self.assertIn("ENOENT", frames[1][1, 0])


if __name__ == "__main__":
    unittest.main()
