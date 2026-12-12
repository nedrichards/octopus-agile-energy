import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import weakref
from contextlib import contextmanager, suppress

from gi.repository import GLib

logger = logging.getLogger(__name__)


def weak_callback(callback):
    """Let native widget callbacks refer to their Python owner without a cycle."""
    reference = weakref.WeakMethod(callback)

    def invoke(*args):
        method = reference()
        if method is not None:
            return method(*args)
        return None

    return invoke


class CacheManager:
    """
    Manages simple file-based caching for network requests.
    """
    def __init__(self, cache_dir_name="octopus-agile-app", cache_expiry_days=7, initialize=True):
        self.cache_dir = os.path.join(GLib.get_user_cache_dir(), cache_dir_name)
        self.cache_expiry_days = cache_expiry_days
        self._memory_cache = {}
        self._initialization_lock = threading.Lock()
        self._initialized = False
        if initialize:
            self._ensure_initialized()

    def _ensure_initialized(self):
        # UI owners can defer disk setup and expiry scans to their first worker.
        with self._initialization_lock:
            if not self._initialized:
                self._ensure_cache_dir()
                self.cleanup()
                self._initialized = True

    def _ensure_cache_dir(self):
        """Ensures the cache directory exists."""
        os.makedirs(self.cache_dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(self.cache_dir, 0o700)
        except OSError as exc:
            logger.warning("Could not enforce private cache-directory permissions: %s", type(exc).__name__)

    def _get_cache_filepath(self, key):
        """Generates a unique file path for a given cache key."""
        # Use a stable hash to make the key safe for use as a filename.
        hashed_key = hashlib.sha256(key.encode('utf-8')).hexdigest()
        return os.path.join(self.cache_dir, hashed_key + ".json")

    @staticmethod
    def _file_signature(file_stat):
        return file_stat.st_dev, file_stat.st_ino, file_stat.st_mtime_ns, file_stat.st_size

    @contextmanager
    def _lock_cache_directory(self):
        fd = os.open(self.cache_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def get(self, key: str) -> tuple[dict | None, float | None]:
        """
        Retrieves data from cache if available.
        Returns a tuple: (data, modification_time_as_timestamp).
        Returns (None, None) if not found or on error.
        """
        filepath = self._get_cache_filepath(key)
        try:
            self._ensure_initialized()
            with open(filepath, encoding='utf-8') as f:
                file_stat = os.fstat(f.fileno())
                signature = self._file_signature(file_stat)
                memory_entry = self._memory_cache.get(filepath)
                if memory_entry and memory_entry[0] == signature:
                    return memory_entry[1], file_stat.st_mtime

                data = json.load(f)
            if not isinstance(data, (dict, list)):
                raise TypeError("Unexpected cache payload type")
            self._memory_cache[filepath] = (signature, data)
            return data, file_stat.st_mtime
        except FileNotFoundError:
            self._memory_cache.pop(filepath, None)
            return None, None
        except (OSError, TypeError, ValueError) as exc:
            self._memory_cache.pop(filepath, None)
            logger.error("Cache read failed: %s", type(exc).__name__)
            # An atomic writer may already have replaced the unreadable file.
            return None, None

    def set(self, key: str, data: dict | list, *, current=None) -> bool:
        """Stores data in the cache atomically, but only if it's not empty."""
        if not data:
            logger.warning("Refusing to cache an empty response")
            return False

        filepath = self._get_cache_filepath(key)
        file_descriptor = None
        temp_filepath = None

        try:
            self._ensure_initialized()
            cached = self._memory_cache.get(filepath)
            if cached and cached[1] is not data and cached[1] == data:
                with self._lock_cache_directory(), suppress(FileNotFoundError):
                    if current and not current():
                        return False
                    if self._file_signature(os.stat(filepath)) == cached[0]:
                        os.utime(filepath, follow_symlinks=False)
                        self._memory_cache[filepath] = (self._file_signature(os.stat(filepath)), data)
                        return True
            file_descriptor, temp_filepath = tempfile.mkstemp(
                prefix=".cache-",
                suffix=".tmp",
                dir=self.cache_dir,
                text=True,
            )
            with os.fdopen(file_descriptor, 'w', encoding='utf-8') as f:
                file_descriptor = None
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                f.flush()
                os.fsync(f.fileno())  # Ensure data is flushed to disk
                signature = self._file_signature(os.fstat(f.fileno()))

            # Atomically replace the old file with the new one
            with self._lock_cache_directory():
                if current and not current():
                    return False
                os.replace(temp_filepath, filepath)
                temp_filepath = None
                self._memory_cache[filepath] = (signature, data)
            return True
        except (OSError, TypeError, ValueError) as exc:
            logger.error("Cache write failed: %s", type(exc).__name__)
            return False
        finally:
            if file_descriptor is not None:
                with suppress(OSError):
                    os.close(file_descriptor)
            if temp_filepath and os.path.exists(temp_filepath):
                with suppress(OSError):
                    os.remove(temp_filepath)

    def discard(self, key, *, current=None):
        self._ensure_initialized()
        filepath = self._get_cache_filepath(key)
        with self._lock_cache_directory():
            if current and not current():
                return
            self._memory_cache.pop(filepath, None)
            with suppress(FileNotFoundError):
                os.remove(filepath)

    def cleanup(self) -> None:
        """Removes cache files older than the specified expiry days."""
        cutoff = time.time() - (self.cache_expiry_days * 86400)
        try:
            with self._lock_cache_directory(), os.scandir(self.cache_dir) as entries:
                for entry in entries:
                    if not re.fullmatch(r"[0-9a-f]{64}\.json", entry.name):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                            os.remove(entry.path)
                            self._memory_cache.pop(entry.path, None)
                            logger.debug("Removed expired cache file: %s", entry.name)
                    except OSError as exc:
                        logger.warning("Error removing an expired cache file: %s", type(exc).__name__)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning("Error scanning the cache directory: %s", type(exc).__name__)
