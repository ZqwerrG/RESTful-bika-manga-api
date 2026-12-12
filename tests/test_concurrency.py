"""Threaded image-pipeline regressions with generated images and no network."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

from flask import g
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cloud-functions"))
with patch.dict(os.environ, {"CACHE_DB": "", "REDIS_URL": ""}):
    import runtime


class ImageConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"CACHE_DB": "", "REDIS_URL": "", "CACHE_NAMESPACE": "concurrency-test"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.cache_patch = patch.object(runtime, "cache", runtime.Cache())
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)
        self.app = runtime.create_app(__name__)
        buffer = io.BytesIO()
        with Image.new("RGB", (64, 32), "white") as image:
            image.save(buffer, "PNG")
        self.image_bytes = buffer.getvalue()
        self.loader = lambda number: self.image_bytes

        @self.app.get("/image/<int:number>")
        def image(number):
            g.private_source = True
            g.source_identity = "test-account"
            return runtime.serve(["test-image", number], lambda: self.loader(number))

    @contextlib.contextmanager
    def limits(self, downloads=4, shared=8, processing=1, queue=2):
        with patch.multiple(runtime,
                            IMAGE_CONCURRENCY=downloads,
                            IMAGE_GLOBAL_CONCURRENCY=shared,
                            IMAGE_PROCESS_CONCURRENCY=processing,
                            IMAGE_QUEUE_TIMEOUT_SECONDS=queue,
                            cold=threading.BoundedSemaphore(downloads),
                            processors=threading.BoundedSemaphore(processing)):
            yield

    def get(self, number):
        # Flask clients must not be shared between request threads.
        return self.app.test_client().get(f"/image/{number}")

    def test_downloads_overlap_while_decoding_stays_bounded(self):
        workers = 4
        downloads_ready = threading.Barrier(workers)
        guard = threading.Lock()
        active = {"downloads": 0, "processing": 0}
        peak = {"downloads": 0, "processing": 0}
        original = runtime.process

        def load(number):
            with guard:
                active["downloads"] += 1
                peak["downloads"] = max(peak["downloads"], active["downloads"])
            try:
                downloads_ready.wait(timeout=3)
                return self.image_bytes
            finally:
                with guard:
                    active["downloads"] -= 1

        def process(image, options):
            with guard:
                active["processing"] += 1
                peak["processing"] = max(peak["processing"], active["processing"])
            try:
                time.sleep(.02)
                return original(image, options)
            finally:
                with guard:
                    active["processing"] -= 1

        self.loader = load
        with self.limits(downloads=workers), patch.object(runtime, "process", side_effect=process):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                responses = list(pool.map(self.get, range(workers)))
        self.assertEqual([response.status_code for response in responses], [200] * workers)
        self.assertEqual(peak, {"downloads": workers, "processing": 1})
        for response in responses:
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(response.headers["CDN-Cache-Control"], "private, no-store")
        self.assertEqual(runtime.cache.leases, {})

    def test_processing_limit_is_configurable(self):
        processing_ready = threading.Barrier(2)
        original = runtime.process

        def process(image, options):
            processing_ready.wait(timeout=3)
            return original(image, options)

        with self.limits(processing=2), patch.object(runtime, "process", side_effect=process):
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(self.get, range(2)))
        self.assertEqual([response.status_code for response in responses], [200, 200])

    def test_local_limit_queues_next_image_until_capacity_returns(self):
        first_entered, release_first, second_entered = (threading.Event() for _ in range(3))

        def load(number):
            if number == 1:
                first_entered.set()
                if not release_first.wait(3):
                    raise AssertionError("first download was never released")
            else:
                second_entered.set()
            return self.image_bytes

        self.loader = load
        with self.limits(downloads=1):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.get, 1)
                try:
                    self.assertTrue(first_entered.wait(2))
                    second = pool.submit(self.get, 2)
                    self.assertFalse(second_entered.wait(.1))
                    self.assertFalse(second.done())
                finally:
                    release_first.set()
                self.assertEqual(first.result(timeout=3).status_code, 200)
                self.assertEqual(second.result(timeout=3).status_code, 200)
        self.assertTrue(second_entered.is_set())
        self.assertEqual(runtime.cache.leases, {})

    def test_global_limit_waits_for_a_shared_slot(self):
        slot = runtime.cache.key(["slot", 0])
        runtime.cache.claim(slot, "other-worker")
        waiting = threading.Event()
        original = runtime.cache.claim

        def claim(key, owner):
            result = original(key, owner)
            if key == slot and not result:
                waiting.set()
            return result

        with self.limits(shared=1), patch.object(runtime.cache, "claim", side_effect=claim):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.get, 1)
                try:
                    self.assertTrue(waiting.wait(2))
                    self.assertFalse(pending.done())
                finally:
                    runtime.cache.release(slot, "other-worker")
                self.assertEqual(pending.result(timeout=3).status_code, 200)
        self.assertEqual(runtime.cache.leases, {})

    def test_saturated_local_global_and_processor_queues_are_bounded(self):
        for stage in ("local", "global", "processing"):
            with self.subTest(stage=stage), self.limits(downloads=1, shared=1, queue=.05):
                if stage == "local":
                    runtime.cold.acquire()
                    release = runtime.cold.release
                elif stage == "processing":
                    runtime.processors.acquire()
                    release = runtime.processors.release
                else:
                    slot = runtime.cache.key(["slot", 0])
                    runtime.cache.claim(slot, "other-worker")
                    release = lambda: runtime.cache.release(slot, "other-worker")
                try:
                    started = time.monotonic()
                    response = self.get(1)
                    elapsed = time.monotonic() - started
                finally:
                    release()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["Retry-After"], "2")
                self.assertGreaterEqual(elapsed, .04)
                self.assertLess(elapsed, .8)
                self.assertEqual(runtime.cache.leases, {})
                self.assertEqual(self.get(2).status_code, 200)
                runtime.cache.items.clear()
                runtime.cache.size = 0

    def test_request_budget_caps_queue_wait(self):
        with self.limits(downloads=1, queue=5):
            runtime.cold.acquire()
            try:
                with self.app.test_request_context():
                    g.deadline = time.monotonic() + .05
                    started = time.monotonic()
                    with self.assertRaises(runtime.ApiError) as raised:
                        with runtime.image_slot():
                            self.fail("capacity was exhausted")
                    self.assertEqual(raised.exception.status, 503)
                    self.assertLess(time.monotonic() - started, .8)
            finally:
                runtime.cold.release()

    def test_failure_releases_download_and_processing_slots(self):
        with self.limits(downloads=1, shared=1):
            with patch.object(runtime, "process", side_effect=runtime.ApiError(502, "decode failed")):
                response = self.get(1)
            self.assertEqual(response.status_code, 502)
            self.assertEqual(runtime.cache.leases, {})
            self.assertEqual(self.get(2).status_code, 200)
            self.assertEqual(runtime.cache.leases, {})

    def test_same_image_requests_share_one_download(self):
        first_entered, release_first = threading.Event(), threading.Event()
        calls = []

        def load(number):
            calls.append(number)
            first_entered.set()
            if not release_first.wait(3):
                raise AssertionError("download was never released")
            return self.image_bytes

        self.loader = load
        with self.limits():
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(self.get, 1) for _ in range(4)]
                try:
                    self.assertTrue(first_entered.wait(2))
                finally:
                    release_first.set()
                responses = [future.result(timeout=3) for future in futures]
        self.assertEqual(calls, [1])
        self.assertEqual([response.status_code for response in responses], [200] * 4)
        self.assertEqual([response.headers["X-Cache"] for response in responses].count("MISS"), 1)
        self.assertEqual(runtime.cache.leases, {})

    def test_warm_image_skips_full_download_and_processing_queues(self):
        with self.limits(downloads=1, shared=1):
            self.assertEqual(self.get(1).status_code, 200)
            runtime.cold.acquire()
            runtime.processors.acquire()
            runtime.cache.claim(runtime.cache.key(["slot", 0]), "other-worker")
            try:
                with patch.object(self, "loader", side_effect=AssertionError("cached image downloaded again")):
                    cached = self.get(1)
            finally:
                runtime.cold.release()
                runtime.processors.release()
                runtime.cache.release(runtime.cache.key(["slot", 0]), "other-worker")
        self.assertEqual(cached.status_code, 200)
        self.assertEqual(cached.headers["X-Cache"], "HIT")

    def test_health_reports_effective_limits(self):
        with self.limits(downloads=3, shared=7, processing=2, queue=1.5):
            data = self.app.test_client().get("/health/runtime").get_json()
        self.assertEqual(data["image_concurrency"], 3)
        self.assertEqual(data["image_global_concurrency"], 7)
        self.assertEqual(data["image_process_concurrency"], 2)
        self.assertEqual(data["image_queue_timeout_seconds"], 1.5)


if __name__ == "__main__":
    unittest.main()
