import time
import unittest

from inference_routing_bench import client
from inference_routing_bench.trace import Request

from .fakes import FakeLLM, start


def req(id, at, content="one two three", max_tokens=5):
    return Request(id=id, at=at, kind="rag", tenant="t", group="g", messages=({"role": "user", "content": content},),
                   max_tokens=max_tokens)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.server, self.url = start()

    def tearDown(self):
        self.server.shutdown()

    def test_a_burst_of_forty_requests_is_all_answered(self):
        results = client.run(self.url, "m", [req(f"b{i}", 0.0, max_tokens=3) for i in range(40)], lead_s=0.2)
        self.assertEqual({r.status for r in results}, {200})          # with the default backlog of 5, about 30 got status 0

    def test_streams_are_timed_and_usage_is_recorded(self):
        results = client.run(self.url, "m", [req("a", 0.0), req("b", 0.2)], lead_s=0.1)
        self.assertEqual([r.id for r in results], ["a", "b"])
        a, b = results
        self.assertTrue(a.ok and b.ok)
        self.assertEqual((a.status, a.output_chunks, a.completion_tokens, a.prompt_tokens), (200, 5, 5, 3))
        self.assertGreaterEqual(a.ttft_s, FakeLLM.prefill_s)
        self.assertLess(b.ttft_s, a.ttft_s)                       # same prompt again: the fake's cache answers faster
        self.assertEqual((a.cached_tokens, b.cached_tokens), (0, 3))
        self.assertGreater(a.e2e_s, a.ttft_s)
        body = FakeLLM.bodies[0]
        self.assertEqual((body["model"], body["stream"], body["max_tokens"], body["stream_options"]),
                         ("m", True, 5, {"include_usage": True}))

    def test_requests_go_out_at_their_arrival_times_and_lateness_is_recorded(self):
        t0 = time.monotonic()
        results = client.run(self.url, "m", [req("a", 10.0), req("b", 10.3), req("c", 10.6)], lead_s=0.05)
        self.assertGreater(time.monotonic() - t0, 0.6)            # the first arrival is the start, not 10 s later
        self.assertEqual([r.scheduled_s for r in results], [0.0, 0.3, 0.6])
        self.assertTrue(all(r.lateness_s < 0.1 for r in results))
        fast = client.run(self.url, "m", [req("x", 0.0), req("y", 1.0)], speedup=10, lead_s=0.05)
        self.assertEqual(fast[1].scheduled_s, 0.1)
        starved = client.run(self.url, "m", [req(f"s{i}", 0.0, max_tokens=20) for i in range(4)], workers=1, lead_s=0.05)
        self.assertGreater(starved[-1].lateness_s, 0.05)           # one worker: the last request waited for the others

    def test_errors_and_dead_endpoints_are_results_not_crashes(self):
        FakeLLM.status = 503
        r = client.run(self.url, "m", [req("a", 0.0)], lead_s=0.05)[0]
        self.assertEqual(r.status, 503)
        self.assertFalse(r.ok)
        self.assertIn("overloaded", r.error)
        dead = client.run("http://127.0.0.1:9/", "m", [req("a", 0.0)], timeout=2, lead_s=0.05)[0]
        self.assertEqual(dead.status, 0)
        self.assertIn("Error", dead.error)
        with self.assertRaisesRegex(ValueError, "http"):
            client.run("ftp://x", "m", [req("a", 0.0)])
        with self.assertRaises(ValueError):
            client.run(self.url, "m", [req("a", 0.0)], speedup=0)

    def test_an_error_the_server_sends_inside_the_stream_fails_the_request(self):
        FakeLLM.fail_after = 2                                   # two tokens, then vLLM's error event on the 200 stream
        r = client.run(self.url, "m", [req("a", 0.0)], lead_s=0.05)[0]
        self.assertEqual((r.status, r.output_chunks), (200, 2))
        self.assertIsNotNone(r.ttft_s)
        self.assertFalse(r.ok)                                   # tokens came first, but the answer was cut off
        self.assertEqual(r.error, "the server failed the stream: Internal server error")
        FakeLLM.fail_after = 0
        r = client.run(self.url, "m", [req("b", 0.0)], lead_s=0.05)[0]
        self.assertEqual(r.error, "the server failed the stream: Internal server error")

    def test_a_stream_that_stops_before_done_is_not_a_complete_answer(self):
        # The server (or a proxy in front of it) closed the connection after two of five tokens. With no chunked
        # framing to break, the client saw a clean end of stream and counted the request as answered.
        from inference_routing_bench import metrics
        FakeLLM.cut_after = 2
        r = client.run(self.url, "m", [req("a", 0.0)], lead_s=0.05)[0]
        self.assertEqual((r.status, r.output_chunks), (200, 2))
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "the stream ended before [DONE], after 2 content chunks")
        self.assertEqual((metrics.summarize([r])["errors"], metrics.summarize([r])["goodput"]), (1, 0.0))
        FakeLLM.cut_after = 0                                    # cut before any token: still the older message
        r = client.run(self.url, "m", [req("b", 0.0)], lead_s=0.05)[0]
        self.assertEqual(r.error, "the stream ended without a content token")
        FakeLLM.cut_after = None                                 # a whole stream ends with [DONE] and stays a success
        self.assertTrue(client.run(self.url, "m", [req("c", 0.0)], lead_s=0.05)[0].ok)

    def test_a_malformed_chunk_fails_its_request_and_not_the_run(self):
        FakeLLM.first_chunk = b"null"                            # valid JSON, not an object: .get() raised and ended the run
        a, b = client.run(self.url, "m", [req("a", 0.0), req("b", 0.05)], lead_s=0.05)
        self.assertEqual((a.status, b.status), (0, 0))
        self.assertIn("not a JSON object: null", a.error)

    def test_a_chunk_with_misshapen_parts_fails_its_request_and_not_the_run(self):
        # Each was an AttributeError in the client's thread, which ended the replay and lost every measurement.
        for chunk, message in ((b'{"choices": ["x"]}', "choices are not objects"),
                               (b'{"choices": {"0": {}}}', "choices are not objects"),
                               (b'{"choices": [{"delta": "x"}]}', "choices are not objects"),
                               (b'{"choices": [], "usage": [1]}', "usage is not an object"),
                               (b'{"choices": [], "usage": {"prompt_tokens_details": 5}}', "usage is not an object")):
            with self.subTest(chunk=chunk):
                FakeLLM.first_chunk = chunk
                a, b = client.run(self.url, "m", [req("a", 0.0), req("b", 0.05)], lead_s=0.05)
                self.assertFalse(a.ok or b.ok)
                self.assertIn(message, a.error)

    def test_a_usage_count_that_is_not_a_number_fails_its_request_and_not_the_run(self):
        # The counts were stored as they came. A string or a list went through the replay and then into the summary's
        # sums, a TypeError once every request was back: the whole run's measurements lost to one field of one answer.
        from inference_routing_bench import metrics
        for usage, message in (({"prompt_tokens": "12", "prompt_tokens_details": {"cached_tokens": 3}}, "prompt_tokens"),
                               ({"prompt_tokens": 12, "prompt_tokens_details": {"cached_tokens": "3"}}, "cached_tokens"),
                               ({"prompt_tokens": 12, "completion_tokens": [3]}, "completion_tokens"),
                               ({"prompt_tokens": True, "prompt_tokens_details": {"cached_tokens": 3}}, "prompt_tokens")):
            with self.subTest(usage=usage):
                FakeLLM.usage = usage
                measured = client.run(self.url, "m", [req("a", 0.0), req("b", 0.05)], lead_s=0.05)
                self.assertFalse(measured[0].ok or measured[1].ok)
                self.assertIn(f"usage.{message} is not a whole number", measured[0].error)
                self.assertEqual(metrics.summarize(measured)["errors"], 2)
        FakeLLM.usage = {"prompt_tokens": 12, "completion_tokens": None, "prompt_tokens_details": None}   # absent counts are fine
        measured = client.run(self.url, "m", [req("c", 0.0)], lead_s=0.05)
        self.assertTrue(measured[0].ok, measured[0].error)
        self.assertEqual((measured[0].prompt_tokens, measured[0].cached_tokens), (12, None))
        self.assertNotIn("server_cached_prompt_share", metrics.summarize(measured))

    def test_an_https_endpoint_loads_the_trust_store_once_and_not_on_the_clock(self):
        # Every request loaded the CA certificates after its clock had started: a few ms alone, over 20 ms in a burst,
        # all of it in the router's time to first token and end-to-end latency.
        import ssl
        from unittest import mock
        load = ssl.create_default_context

        def slow(*args, **kwargs):
            time.sleep(0.4)
            return load(*args, **kwargs)

        with mock.patch.object(ssl, "create_default_context", side_effect=slow) as made:
            # the fake speaks plain HTTP, so each handshake fails at once; what is timed is what came before it
            results = client.run(self.url.replace("http://", "https://"), "m", [req(f"r{i}", 0.0) for i in range(3)], lead_s=0.05)
        self.assertEqual(made.call_count, 1)
        for r in results:
            self.assertIn("SSL", r.error)
            self.assertLess(r.e2e_s, 0.3)
            self.assertLess(r.lateness_s, 0.3)                       # loaded before the trace's clock starts, too

    def test_a_stream_of_keep_alives_and_no_data_times_out(self):
        # The timeout was the socket's, which any byte resets: behind a gateway that sends ": keep-alive" comments while
        # it waits for a stuck server, a request never gave up, and the run waited for it without end.
        FakeLLM.keepalive_s = 2.0
        t0 = time.monotonic()
        r = client.run(self.url, "m", [req("a", 0.0)], timeout=0.5, lead_s=0.05)[0]
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual((r.status, r.ok, r.ttft_s), (0, False, None))
        self.assertIn("TimeoutError: no data in the stream for 0.5 s", r.error)
        FakeLLM.keepalive_s = 0.3                                # keep-alives for less than the timeout are only a slow start
        r = client.run(self.url, "m", [req("b", 0.0)], timeout=1.0, lead_s=0.05)[0]
        self.assertTrue(r.ok, r.error)
        self.assertGreater(r.ttft_s, 0.3)
