"""Loopback HTTP contract consumed by n8n; no n8n runtime or external calls.

AI-assisted regression coverage. Run using the standard Python unittest suite.
All payloads, accounts, credentials and database state are disposable test data.
"""
import http.client
import json
import secrets
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from src import growth_engine as g


class TestWebhookContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "contract.db"
        self.token = secrets.token_urlsafe(24)
        self.server = g.serve(self.db, 0, self.token)
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.rows = g.source_accounts()
        self.payload = {"event_id": "contract-001", "account": self.rows[0]}

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=5)

    def call(self, body, *, path="/webhook/accounts", method="POST",
             content_type="application/json", authenticated=True):
        headers = {"Content-Type": content_type}
        if authenticated:
            headers["Authorization"] = "Bearer " + self.token
        with closing(http.client.HTTPConnection(
                "127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request(method, path, body=body, headers=headers)
            response = client.getresponse()
            self.assertEqual(response.getheader("Content-Type"), "application/json")
            data = json.loads(response.read())
            self.assertIsInstance(data, dict)
            return response.status, data

    def state(self):
        # Include the event ledger and audit table, not just account counts.
        with closing(g.connect(self.db)) as conn:
            return {
                name: [tuple(row) for row in conn.execute(
                    "SELECT * FROM " + name + " ORDER BY rowid")]
                for name in ("accounts", "events", "drafts", "audit")
            }

    def assert_rejected_without_write(self, expected, body, **kwargs):
        initial = self.state()
        status, response = self.call(body, **kwargs)
        self.assertEqual(status, expected)
        self.assertIsInstance(response.get("error"), str)
        self.assertTrue(response["error"])
        self.assertEqual(self.state(), initial)

    def test_http_envelope_errors_have_no_side_effects(self):
        valid = json.dumps(self.payload)
        for label, status, body, kwargs in [
            ("missing authentication", 401, valid, {"authenticated": False}),
            ("unknown route", 404, valid, {"path": "/missing"}),
            ("wrong method", 404, None, {"method": "GET"}),
            ("unsupported media type", 415, valid, {"content_type": "text/plain"}),
            ("empty body", 413, b"", {}),
            ("oversized body", 413, b" " * 32769, {}),
        ]:
            with self.subTest(case=label):
                self.assert_rejected_without_write(status, body, **kwargs)

    def test_malformed_payload_can_be_corrected_and_retried(self):
        malformed = [
            ("malformed JSON", b"{"),
            ("non-object envelope", b"[]"),
            ("missing account", json.dumps({"event_id": "contract-001"})),
            ("invalid event ID", json.dumps({**self.payload, "event_id": "bad id"})),
            ("unknown signal format", json.dumps({
                **self.payload, "account": {**self.rows[0], "signals": {}}
            })),
        ]
        for label, body in malformed:
            with self.subTest(case=label):
                self.assert_rejected_without_write(400, body)

        status, response = self.call(json.dumps(self.payload))
        self.assertEqual((status, response["result"]), (201, "created"))
        self.assertEqual(response["score"], [100, 100])
        self.assertEqual(len(self.state()["events"]), 1)

    def test_conflict_and_replay_preserve_committed_state(self):
        valid = json.dumps(self.payload)
        status, response = self.call(valid)
        self.assertEqual((status, response["result"]), (201, "created"))
        committed = self.state()

        conflict = json.dumps({**self.payload, "account": self.rows[1]})
        self.assert_rejected_without_write(400, conflict)

        status, response = self.call(valid)
        self.assertEqual((status, response["result"]), (200, "replay"))
        self.assertEqual(self.state(), committed)
        self.assertEqual(len(committed["accounts"]), 1)
        self.assertEqual(len(committed["events"]), 1)
        self.assertEqual(len(committed["audit"]), 1)
        self.assertEqual(committed["drafts"], [])


    def test_database_failure_returns_json_500_and_rolls_back(self):
        # Induce a genuine SQLite failure after account/event insertion but
        # before the transaction commits. No mock HTTP server is involved.
        status, _ = self.call(json.dumps(self.payload))
        self.assertEqual(status, 201)
        committed = self.state()
        next_payload = json.dumps({
            "event_id": "contract-002", "account": self.rows[1],
        })
        with closing(g.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER synthetic_audit_failure BEFORE INSERT ON audit
                BEGIN SELECT RAISE(ABORT, 'synthetic internal SQL detail'); END
            """)

        status, response = self.call(next_payload)
        self.assertEqual(status, 500)
        self.assertEqual(response, {"error": "database operation failed"})
        self.assertEqual(self.state(), committed)

        # Remove the injected fault and submit the SAME event again.
        with closing(g.connect(self.db)) as conn, conn:
            conn.execute("DROP TRIGGER synthetic_audit_failure")
        status, response = self.call(next_payload)
        self.assertEqual((status, response["result"]), (201, "created"))
        recovered = self.state()
        self.assertEqual(len(recovered["accounts"]), 2)
        self.assertEqual(len(recovered["events"]), 2)
        self.assertEqual(len(recovered["audit"]), 2)
        status, response = self.call(next_payload)
        self.assertEqual((status, response["result"]), (200, "replay"))
        self.assertEqual(self.state(), recovered)


    def test_timeout_after_commit_can_be_retried_with_same_event(self):
        # Hold only the first HTTP response, after the real ingest transaction
        # committed. The client really times out on the loopback socket.
        response_ready = threading.Event()
        release_response = threading.Event()
        response_finished = threading.Event()
        handler = self.server.RequestHandlerClass
        respond = handler.respond

        def delayed_created_response(instance, status, data):
            if status != 201:
                return respond(instance, status, data)
            response_ready.set()
            try:
                release_response.wait(timeout=10)
                return respond(instance, status, data)
            finally:
                response_finished.set()

        valid = json.dumps(self.payload)
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.token,
        }
        with patch.object(handler, "respond", delayed_created_response):
            with closing(http.client.HTTPConnection(
                    "127.0.0.1", self.server.server_port, timeout=5)) as client:
                try:
                    client.request("POST", "/webhook/accounts",
                                   body=valid, headers=headers)
                    self.assertTrue(response_ready.wait(timeout=5))
                    # Synchronize on the committed-but-unacknowledged
                    # request rather than guessing how long SQLite takes.
                    client.sock.settimeout(0.1)
                    with self.assertRaises(TimeoutError):
                        client.getresponse()
                finally:
                    release_response.set()
                    self.assertTrue(response_finished.wait(timeout=5))

        committed = self.state()
        self.assertEqual(len(committed["accounts"]), 1)
        self.assertEqual(len(committed["events"]), 1)
        self.assertEqual(len(committed["audit"]), 1)
        self.assertEqual(committed["drafts"], [])

        # A timeout does not prove that the server failed to commit.
        # Re-submit the identical event, not a new event identifier.
        status, response = self.call(valid)
        self.assertEqual((status, response["result"]), (200, "replay"))
        self.assertEqual(self.state(), committed)


    def concurrent_calls(self, payloads):
        # Force every handler past the initial event lookup before any is
        # allowed to proceed to the write transaction. No timing guesses or
        # mock database: only synchronize the real offline research function.
        barrier = threading.Barrier(len(payloads), timeout=4)
        research = g.research

        def synchronized_research(*args, **kwargs):
            barrier.wait()
            return research(*args, **kwargs)

        with patch.object(g, "research", synchronized_research):
            with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
                return list(pool.map(self.call, map(json.dumps, payloads)))

    def test_concurrent_identical_events_commit_once(self):
        results = self.concurrent_calls([self.payload] * 5)
        self.assertCountEqual(
            [(status, response["result"]) for status, response in results],
            [(201, "created")] + [(200, "replay")] * 4,
        )
        self.assertTrue(all(response["domain"] == self.rows[0]["domain"]
                            for _, response in results))
        committed = self.state()
        self.assertEqual(len(committed["accounts"]), 1)
        self.assertEqual(len(committed["events"]), 1)
        self.assertEqual(len(committed["audit"]), 1)
        self.assertEqual(committed["drafts"], [])

    def test_concurrent_conflicting_events_keep_only_winner(self):
        payloads = [self.payload, {**self.payload, "account": self.rows[1]}]
        results = self.concurrent_calls(payloads)
        self.assertCountEqual([status for status, _ in results], [201, 400])
        winner = next(i for i, (status, _) in enumerate(results) if status == 201)
        loser = 1 - winner
        self.assertEqual(results[winner][1]["result"], "created")
        self.assertEqual(results[loser][1], {"error": "event ID conflict"})
        account = payloads[winner]["account"]
        self.assertEqual(results[winner][1]["domain"], account["domain"])
        stored = g.snapshot(self.db)["accounts"]
        self.assertEqual([row["domain"] for row in stored], [account["domain"]])
        self.assertEqual(stored[0]["evidence"], account["evidence"])

        committed = self.state()
        self.assertEqual(len(committed["accounts"]), 1)
        self.assertEqual(len(committed["events"]), 1)
        self.assertEqual(len(committed["audit"]), 1)
        self.assertEqual(committed["drafts"], [])
        status, response = self.call(json.dumps(payloads[winner]))
        self.assertEqual((status, response["result"]), (200, "replay"))
        self.assert_rejected_without_write(400, json.dumps(payloads[loser]))
        self.assertEqual(self.state(), committed)


    def test_failed_updates_preserve_review_and_suppression_then_replay(self):
        # Start with two eligible synthetic accounts. Exercise the real
        # review and reply functions locally; the webhook performs intake.
        accounts = [self.rows[0], self.rows[10]]
        pending_domain, suppressed_domain = [row["domain"] for row in accounts]
        for i, row in enumerate(accounts):
            status, response = self.call(json.dumps({
                "event_id": f"initial-{i}", "account": row,
            }))
            self.assertEqual((status, response["result"], response["tier"]),
                             (201, "created", "A"))
            g.draft(self.db, row["domain"])
        self.assertFalse(g.review(self.db, suppressed_domain, "approved")["sent"])
        reply = g.simulate_reply(self.db, suppressed_domain, "unsubscribe")
        self.assertFalse(reply["live_reply"])

        original = self.state()
        draft_snapshot = {d["domain"]: d for d in g.snapshot(self.db)["drafts"]}
        self.assertEqual(draft_snapshot[pending_domain]["status"], "pending_review")
        self.assertEqual(draft_snapshot[suppressed_domain]["status"], "suppressed")

        updates = [json.dumps({
            "event_id": f"update-{i}",
            "account": {**row, "evidence": "Revised fictional evidence.",
                        "signals": {**row["signals"], "scale": False}},
        }) for i, row in enumerate(accounts)]
        with closing(g.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER synthetic_update_failure BEFORE INSERT ON audit
                WHEN NEW.action = 'updated'
                BEGIN SELECT RAISE(ABORT, 'synthetic update fault'); END
            """)

        # The fault happens after the upsert and potential draft deletion.
        # Neither the new score nor any other partial write may survive.
        for body in updates:
            self.assert_rejected_without_write(500, body)
            self.assertEqual(self.state(), original)
        with closing(g.connect(self.db)) as conn, conn:
            conn.execute("DROP TRIGGER synthetic_update_failure")

        # Retry exactly the same event IDs after recovery.
        for body in updates:
            status, response = self.call(body)
            self.assertEqual((status, response["result"], response["tier"]),
                             (200, "updated", "A"))
            self.assertEqual(response["score"], [85, 85])
        recovered = g.snapshot(self.db)
        self.assertEqual(len(recovered["accounts"]), 2)
        self.assertTrue(all(row["evidence"] == "Revised fictional evidence."
                            for row in recovered["accounts"]))
        self.assertEqual(recovered["drafts"], [draft_snapshot[suppressed_domain]])
        self.assertEqual(len(self.state()["events"]), 4)
        self.assertEqual(len(self.state()["audit"]), len(original["audit"]) + 2)

        # A fresh human-review draft is allowed only for the pending account;
        # the opted-out account stays suppressed despite its qualifying score.
        g.draft(self.db, pending_domain)
        committed = self.state()
        with self.assertRaises(ValueError):
            g.draft(self.db, suppressed_domain)
        self.assertEqual(self.state(), committed)
        for body in updates:
            status, response = self.call(body)
            self.assertEqual((status, response["result"]), (200, "replay"))
            self.assertEqual(self.state(), committed)
        metrics = g.snapshot(self.db)["metrics"]
        self.assertEqual(metrics["draft_statuses"], {
            "pending_review": 1, "suppressed": 1,
        })
        self.assertEqual(metrics["live_emails_sent"], 0)
        self.assertEqual(metrics["live_crm_writes"], 0)


if __name__ == "__main__":
    unittest.main()
