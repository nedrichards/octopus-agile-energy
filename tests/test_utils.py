import builtins
import fcntl
import json
import os
import stat
import tempfile
import unittest
import weakref
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from src.utils import CacheManager, weak_callback


class CacheManagerTests(unittest.TestCase):
    def test_deferred_cache_construction_does_not_touch_disk(self):
        with patch("src.utils.os.makedirs", side_effect=AssertionError("UI disk I/O")), \
                patch("src.utils.os.scandir", side_effect=AssertionError("UI expiry scan")):
            cache = CacheManager(initialize=False)
        self.assertFalse(cache._initialized)

    def test_deleted_file_releases_its_in_memory_payload(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
            cache = CacheManager()
            cache.set("usage", {"samples": [1]})
            Path(cache._get_cache_filepath("usage")).unlink()
            self.assertEqual(cache.get("usage"), (None, None))
            self.assertFalse(cache._memory_cache)

    def test_cache_directory_and_files_are_private(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
                cache = CacheManager()
                cache.set("octopus_usage_A-SECRET", {"samples": [1]})

            cache_path = Path(cache._get_cache_filepath("octopus_usage_A-SECRET"))
            directory_mode = stat.S_IMODE(os.stat(cache.cache_dir).st_mode)
            file_mode = stat.S_IMODE(cache_path.stat().st_mode)

            self.assertEqual(directory_mode, 0o700)
            self.assertEqual(file_mode, 0o600)
            self.assertEqual(cache.get("octopus_usage_A-SECRET")[0], {"samples": [1]})

    def test_invalid_scalar_cache_payload_is_a_cache_miss(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
                cache = CacheManager()

            cache_path = Path(cache._get_cache_filepath("bad"))
            cache_path.write_text("42", encoding="utf-8")

            self.assertEqual(cache.get("bad"), (None, None))

    def test_writer_does_not_cache_its_payload_with_a_later_writers_signature(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
            first = CacheManager()
            second = CacheManager()
            lock = first._lock_cache_directory

            @contextmanager
            def replace_and_write_again():
                with lock():
                    yield
                second.set("rates", {"value": 2})

            with patch.object(first, "_lock_cache_directory", replace_and_write_again):
                first.set("rates", {"value": 1})

            self.assertEqual(first.get("rates")[0], {"value": 2})

    def test_reader_uses_timestamp_of_the_file_it_opens(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
            reader = CacheManager()
            writer = CacheManager()
            writer.set("rates", {"value": 1})
            filepath = writer._get_cache_filepath("rates")
            os.utime(filepath, ns=(1_000_000_000, 1_000_000_000))

            def replace_before_open(*args, **kwargs):
                writer.set("rates", {"value": 2})
                os.utime(filepath, ns=(2_000_000_000, 2_000_000_000))
                return builtins.open(*args, **kwargs)

            with patch("src.utils.open", side_effect=replace_before_open):
                self.assertEqual(reader.get("rates"), ({"value": 2}, 2.0))

    def test_replacement_with_same_timestamp_and_size_invalidates_memory_cache(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
            reader = CacheManager()
            writer = CacheManager()
            writer.set("rates", {"value": 1})
            filepath = writer._get_cache_filepath("rates")
            original = os.stat(filepath)
            self.assertEqual(reader.get("rates")[0], {"value": 1})
            writer.set("rates", {"value": 2})
            os.utime(filepath, ns=(original.st_atime_ns, original.st_mtime_ns))

            self.assertEqual(reader.get("rates")[0], {"value": 2})

    def test_expiry_and_replacement_hold_the_same_directory_lock(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
            cleaner = CacheManager()
            writer = CacheManager()
            replace = os.replace
            remove = os.remove
            fd = os.open(cleaner.cache_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                def assert_locked(operation, *args):
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    operation(*args)

                with patch("src.utils.os.replace", side_effect=lambda *args: assert_locked(replace, *args)):
                    writer.set("rates", {"value": 1})

                expired = Path(writer._get_cache_filepath("rates"))
                temporary = expired.with_name(".cache-active.tmp")
                unrelated = expired.with_name("unrelated.json")
                for path in (temporary, unrelated):
                    path.touch()
                for path in (expired, temporary, unrelated):
                    os.utime(path, ns=(0, 0))

                with patch("src.utils.os.remove", side_effect=lambda *args: assert_locked(remove, *args)):
                    cleaner.cleanup()

                self.assertFalse(expired.exists())
                self.assertTrue(temporary.exists())
                self.assertTrue(unrelated.exists())
            finally:
                os.close(fd)

    def test_invalid_reader_does_not_unlink_a_concurrent_replacement(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
            reader = CacheManager()
            writer = CacheManager()
            filepath = Path(reader._get_cache_filepath("rates"))
            filepath.write_text("{", encoding="utf-8")
            load = json.load

            def replace_before_read(file):
                writer.set("rates", {"value": 2})
                return load(file)

            with patch("src.utils.json.load", side_effect=replace_before_read):
                self.assertEqual(reader.get("rates"), (None, None))

            self.assertEqual(reader.get("rates")[0], {"value": 2})

    def test_unchanged_cache_is_decoded_only_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("src.utils.GLib.get_user_cache_dir", return_value=temp_dir):
                cache = CacheManager()
                cache.set("rates", {"results": [1]})
                cache._memory_cache.clear()

                with patch("src.utils.json.load", wraps=json.load) as json_load:
                    self.assertEqual(cache.get("rates")[0], {"results": [1]})
                    self.assertEqual(cache.get("rates")[0], {"results": [1]})

            self.assertEqual(json_load.call_count, 1)


class WeakCallbackTests(unittest.TestCase):
    def test_native_callback_does_not_keep_its_owner_alive(self):
        class Owner:
            def callback(self, value):
                return value

        owner = Owner()
        reference = weakref.ref(owner)
        callback = weak_callback(owner.callback)
        self.assertEqual(callback(7), 7)
        del owner
        self.assertIsNone(reference())
        self.assertIsNone(callback(7))


if __name__ == "__main__":
    unittest.main()
