"""Tests for the parts that remove things. Run: python -m unittest discover tests

Everything happens inside a temporary folder.
"""
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import drivesift_core as ds  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sparse  # noqa: E402

OLD = time.time() - 10 * 86400


def touch(path, size=10, mtime=OLD):
    sparse.make(path, size, mtime)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ds_test_")
        self.env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def p(self, *parts):
        return os.path.join(self.tmp, *parts)


class Protection(Base):
    def test_system_files_are_locked(self):
        for name in ("hiberfil.sys", "pagefile.sys", "swapfile.sys"):
            touch(self.p(name))
            self.assertIsNotNone(ds.check_removable(self.p(name)), name)

    def test_windows_and_program_folders_are_locked(self):
        os.environ["SystemRoot"] = self.p("Windows")
        os.environ["ProgramFiles"] = self.p("Program Files")
        touch(self.p("Windows", "big.dat"))
        touch(self.p("Program Files", "Game", "data.pak"))
        touch(self.p("Users", "me", "movie.mp4"))
        self.assertIsNotNone(ds.check_removable(self.p("Windows", "big.dat")))
        self.assertIsNotNone(ds.check_removable(self.p("Program Files", "Game", "data.pak")))
        self.assertIsNone(ds.check_removable(self.p("Users", "me", "movie.mp4")))

    def test_links_are_locked(self):
        touch(self.p("real.bin"))
        os.symlink(self.p("real.bin"), self.p("link.bin"))
        self.assertIsNotNone(ds.check_removable(self.p("link.bin")))

    def test_link_into_protected_folder_is_locked(self):
        os.environ["SystemRoot"] = self.p("Windows")
        touch(self.p("Windows", "x.bin"))
        os.makedirs(self.p("Users"))
        os.symlink(self.p("Windows"), self.p("Users", "sneaky"))
        self.assertIsNotNone(ds.check_removable(self.p("Users", "sneaky", "x.bin")))

    def test_delete_refuses_locked(self):
        touch(self.p("hiberfil.sys"))
        with self.assertRaises(PermissionError):
            ds.delete_permanently(self.p("hiberfil.sys"))
        self.assertTrue(os.path.exists(self.p("hiberfil.sys")))

    def test_delete_allowed_file(self):
        touch(self.p("Users", "old.iso"))
        ds.delete_permanently(self.p("Users", "old.iso"))
        self.assertFalse(os.path.exists(self.p("Users", "old.iso")))


class Scanning(Base):
    def test_finds_big_files_and_skips_links(self):
        touch(self.p("d", "a", "huge.mkv"), size=2 * ds.GB)
        touch(self.p("d", "a", "small.txt"), size=10)
        touch(self.p("outside", "elsewhere.vhdx"), size=3 * ds.GB)
        os.symlink(self.p("outside"), self.p("d", "link"))
        res = ds.scan_drive(self.p("d"))
        names = [f["name"] for f in res["large"]]
        self.assertEqual(names, ["huge.mkv"])
        self.assertEqual(res["files"], 2)
        self.assertEqual(res["large"][0]["kind"], "video")

    def test_excluded_folder_is_skipped(self):
        touch(self.p("d", "keep", "a.zip"), size=2 * ds.GB)
        touch(self.p("d", "skip", "b.zip"), size=2 * ds.GB)
        res = ds.scan_drive(self.p("d"), excluded=[self.p("d", "skip")])
        self.assertEqual([f["name"] for f in res["large"]], ["a.zip"])

    def test_stop(self):
        touch(self.p("d", "a.bin"))
        c = ds.ScanControl()
        c.stop = True
        self.assertTrue(ds.scan_drive(self.p("d"), control=c)["stopped"])


class TempCleaning(Base):
    def cat(self, **kw):
        c = dict(key="t", name="t", show="", tag="Safe", admin=False, color="#fff", dirs=[self.p("temp")])
        c.update(kw)
        return c

    def test_only_old_files_are_removed(self):
        touch(self.p("temp", "old.tmp"), 100)
        touch(self.p("temp", "sub", "old2.tmp"), 50)
        touch(self.p("temp", "new.tmp"), 10, mtime=time.time())
        self.assertEqual(ds.measure_temp(self.cat(), 2), (150, 2))
        freed, removed, skipped = ds.clean_temp(self.cat(), 2)
        self.assertEqual((freed, removed), (150, 2))
        self.assertTrue(os.path.exists(self.p("temp", "new.tmp")))
        self.assertFalse(os.path.exists(self.p("temp", "sub")))  # emptied folder removed
        self.assertTrue(os.path.isdir(self.p("temp")))  # the temp folder itself stays

    def test_never_follows_links_out(self):
        touch(self.p("precious", "photo.jpg"), 100)
        touch(self.p("temp", "x.tmp"), 1)
        os.symlink(self.p("precious"), self.p("temp", "link"))
        ds.clean_temp(self.cat(), 0)
        self.assertTrue(os.path.exists(self.p("precious", "photo.jpg")))

    def test_pattern_only(self):
        touch(self.p("temp", "thumbcache_256.db"), 100)
        touch(self.p("temp", "iconcache_256.db"), 100)
        ds.clean_temp(self.cat(pattern="thumbcache_*.db"), 0)
        self.assertFalse(os.path.exists(self.p("temp", "thumbcache_256.db")))
        self.assertTrue(os.path.exists(self.p("temp", "iconcache_256.db")))

    def test_browser_caches_are_cache_folders_only(self):
        for pat in ds._browser_caches():
            low = pat.lower()
            self.assertTrue(any(k in low for k in ("cache_data", "code cache", "gpucache", "cache2")), pat)
            for bad in ("cookies", "login data", "history", "bookmarks", "preferences"):
                self.assertNotIn(bad, low)


class Folders(Base):
    def test_folder_totals_add_up(self):
        touch(self.p("d", "a", "b", "x.bin"), 100 * 1024 ** 2)
        touch(self.p("d", "a", "y.bin"), 50 * 1024 ** 2)
        touch(self.p("d", "tiny", "z.txt"), 10)
        dirs = ds.scan_drive(self.p("d") + os.sep)["dirs"]
        mb = {os.path.relpath(k, self.tmp): v // 1024 ** 2 for k, v in dirs.items()}
        self.assertEqual(mb, {"d": 150, os.path.join("d", "a"): 150, os.path.join("d", "a", "b"): 100})

    def test_folder_protection(self):
        os.environ["SystemRoot"] = self.p("Windows")
        os.makedirs(self.p("Windows", "System32"))
        os.makedirs(self.p("Users", "me", "Old"))
        self.assertIsNotNone(ds.check_removable_dir(self.p("Windows")))
        self.assertIsNotNone(ds.check_removable_dir(self.p("Windows", "System32")))
        self.assertIsNotNone(ds.check_removable_dir(self.tmp[:3] if os.name == "nt" else "/"))
        self.assertIsNone(ds.check_removable_dir(self.p("Users", "me", "Old")))
        os.environ["HOME"] = os.environ["USERPROFILE"] = self.p("Users", "me")
        self.assertIsNotNone(ds.check_removable_dir(self.p("Users", "me")))
        self.assertIsNotNone(ds.check_removable_dir(self.p("Users")))

    def test_folder_holding_protected_folder_is_refused(self):
        os.environ["SystemRoot"] = self.p("box", "Windows")
        os.makedirs(self.p("box", "Windows"))
        self.assertIsNotNone(ds.check_removable_dir(self.p("box")))

    def test_remove_tree_never_follows_links(self):
        touch(self.p("precious", "photo.jpg"), 100)
        touch(self.p("junk", "a", "b.tmp"), 10)
        os.symlink(self.p("precious"), self.p("junk", "link"))
        freed, skipped = ds.remove_tree(self.p("junk"))
        self.assertFalse(os.path.exists(self.p("junk")))
        self.assertTrue(os.path.exists(self.p("precious", "photo.jpg")))
        self.assertEqual(freed, 10)

    def test_delete_permanently_folder(self):
        touch(self.p("old", "x.bin"), 5)
        self.assertEqual(ds.delete_permanently(self.p("old")), 5)
        self.assertFalse(os.path.exists(self.p("old")))


class Network(Base):
    def test_share_addresses(self):
        self.assertTrue(ds.valid_share("\\\\NAS\\Media"))
        self.assertTrue(ds.valid_share("\\\\192.168.1.20\\share\\sub"))
        for bad in ("C:\\Videos", "\\\\NAS", "NAS\\Media", "\\\\NAS\\Me*dia", ""):
            self.assertFalse(ds.valid_share(bad), bad)
        self.assertTrue(ds.is_unc("\\\\NAS\\Media\\a.mp4"))
        self.assertEqual(ds.share_name("\\\\NAS\\Media\\Movies"), "\\\\NAS\\Media")

    def test_network_flag_from_drive_list(self):
        drives = [dict(root=self.p("Z") + os.sep, network=True)]
        self.assertTrue(ds.is_network_path(self.p("Z", "a.mp4"), drives))
        self.assertFalse(ds.is_network_path(self.p("C", "a.mp4"), drives))

    def test_replace_in_place_permanent(self):
        import shrink_engine as se
        touch(self.p("Z", "Movies", "Holiday.mov"), 1000, mtime=OLD)
        touch(self.p("Z", "Movies", "Holiday_compressed.mp4"), 300, mtime=time.time())
        se.ORIG_MTIME[self.p("Z", "Movies", "Holiday.mov")] = OLD
        final, note = se.replace_in_place(self.p("Z", "Movies", "Holiday.mov"),
                                          self.p("Z", "Movies", "Holiday_compressed.mp4"), permanent=True)
        self.assertEqual(final, self.p("Z", "Movies", "Holiday.mp4"))
        self.assertEqual(sorted(os.listdir(self.p("Z", "Movies"))), ["Holiday.mp4"])
        self.assertAlmostEqual(os.path.getmtime(final), OLD, delta=2)

    def test_replace_keeps_both_if_name_taken(self):
        import shrink_engine as se
        touch(self.p("Z", "a.mov"), 1000)
        touch(self.p("Z", "a.mp4"), 50)
        touch(self.p("Z", "a_compressed.mp4"), 300)
        final, note = se.replace_in_place(self.p("Z", "a.mov"), self.p("Z", "a_compressed.mp4"), permanent=True)
        self.assertEqual(final, self.p("Z", "a_compressed.mp4"))
        self.assertTrue(os.path.exists(self.p("Z", "a.mp4")))


class Settings(Base):
    def test_roundtrip_and_unknown_keys_ignored(self):
        path = self.p("s.json")
        s = ds.Settings(path)
        s.set("threshold_gb", 3)
        with open(path, "a") as f:
            f.write("")
        s2 = ds.Settings(path)
        self.assertEqual(s2["threshold_gb"], 3)
        with open(path, "w") as f:
            f.write('{"threshold_gb": 5, "evil": 1}')
        s3 = ds.Settings(path)
        self.assertEqual(s3["threshold_gb"], 5)
        self.assertNotIn("evil", s3)


if __name__ == "__main__":
    unittest.main()
