import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import communication.telegram.telegram_bot as tg_bot
import tools.resources.resource_validator as rv_mod


class TestTelegramSharedPoller(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmp_dir.name)
        self.rv_patch = patch.object(rv_mod, "DEFAULT_OUTPUT_DIR", self.out_dir)
        self.tg_patch = patch.object(tg_bot, "_output_dir", return_value=self.out_dir)
        self.rv_patch.start()
        self.tg_patch.start()
        with tg_bot._POLLERS_LOCK:
            tg_bot._POLLERS.clear()
        tg_bot._conversations.clear()

    def tearDown(self):
        with tg_bot._POLLERS_LOCK:
            for poller in list(tg_bot._POLLERS.values()):
                with poller._lock:
                    poller._active_runs.clear()
            tg_bot._POLLERS.clear()
        tg_bot._conversations.clear()
        self.tg_patch.stop()
        self.rv_patch.stop()
        self.tmp_dir.cleanup()

    def test_concurrent_runs_share_single_poller_and_route_by_run_id(self):
        rv_mod.update_workflow_state(
            project_name="ProjOne",
            status="RESOURCE_BLOCKED",
            missing_roles={"Backend Developer": 1},
            resolution="PENDING",
            run_id="run-111",
        )
        rv_mod.update_workflow_state(
            project_name="ProjTwo",
            status="RESOURCE_BLOCKED",
            missing_roles={"QA Engineer": 1},
            resolution="PENDING",
            run_id="run-222",
        )

        in_flight = 0
        max_in_flight = 0
        in_flight_lock = threading.Lock()
        sent_messages = []
        batch = [
            # Approve ProjTwo first (should not be stolen by ProjOne)
            {"update_id": 10, "message": {"chat": {"id": "chat-pm"}, "text": "/approve_external_hiring run-222"}},
            # Duplicate update_id=10 must be ignored
            {"update_id": 10, "message": {"chat": {"id": "chat-pm"}, "text": "/approve_external_hiring run-222"}},
        ]

        def fake_call(bot_self, method, payload=None, timeout=30):
            nonlocal in_flight, max_in_flight
            if method == "getUpdates":
                with in_flight_lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                time.sleep(0.02)
                with in_flight_lock:
                    in_flight -= 1
                offset = payload.get("offset", 0)
                return {"ok": True, "result": [u for u in batch if u["update_id"] >= offset]}
            if method == "sendMessage":
                sent_messages.append(payload)
                return {"ok": True}
            return {"ok": True}

        async def _run_two_listeners():
            t1 = asyncio.create_task(tg_bot.run_telegram_listener("ProjOne", run_id="run-111"))
            t2 = asyncio.create_task(tg_bot.run_telegram_listener("ProjTwo", run_id="run-222"))
            for _ in range(50):
                state2 = rv_mod.check_workflow_resolution("ProjTwo")
                if state2.get("resolution") == "APPROVE_EXTERNAL_HIRING":
                    break
                await asyncio.sleep(0.02)
            # Unregister ProjTwo while ProjOne remains active
            t2.cancel()
            await t2
            poller = tg_bot._POLLERS["tok-shared"]
            self.assertEqual(poller.active_run_count(), 1)
            t1.cancel()
            await t1

        with patch.object(tg_bot, "_load_telegram_config", return_value=("tok-shared", "chat-pm")), patch.object(
            tg_bot.TelegramBot, "_call", fake_call
        ):
            asyncio.run(_run_two_listeners())

        # Only one getUpdates ever in flight at a time
        self.assertEqual(max_in_flight, 1)
        # ProjTwo approved, ProjOne untouched
        self.assertEqual(rv_mod.check_workflow_resolution("ProjTwo")["resolution"], "APPROVE_EXTERNAL_HIRING")
        self.assertEqual(rv_mod.check_workflow_resolution("ProjOne")["resolution"], "PENDING")
        # Duplicate update_id=10 processed only once -> 1 decision_log entry
        log = json.loads((self.out_dir / "decision_log.json").read_text(encoding="utf-8"))
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["run_id"], "run-222")

    def test_two_pms_authorization_and_stale_or_invalid_commands(self):
        rv_mod.update_workflow_state(
            project_name="ProjPM1",
            status="RESOURCE_BLOCKED",
            missing_roles={"BE": 1},
            resolution="PENDING",
            run_id="run-pm1",
        )
        rv_mod.update_workflow_state(
            project_name="ProjPM2",
            status="RESOURCE_BLOCKED",
            missing_roles={"FE": 1},
            resolution="PENDING",
            run_id="run-pm2",
        )

        sent = []
        poller = tg_bot._SharedTokenPoller(token="tok-auth", default_chat_id="pm1")
        poller.bot.send = lambda cid, txt, parse_mode="Markdown": sent.append((cid, txt)) or True
        with patch.object(tg_bot.TelegramBot, "get_updates", return_value=[]):
            poller.register_run("ProjPM1", "run-pm1", expected_chat_id="pm1")
            poller.register_run("ProjPM2", "run-pm2", expected_chat_id="pm2")

            # PM1 tries to approve PM2's run -> rejected as unauthorized
            poller._process_update(
                {"update_id": 1, "message": {"chat": {"id": "pm1"}, "text": "/approve_external_hiring run-pm2"}}
            )
            self.assertIn("Unauthorized", sent[-1][1])
            self.assertEqual(rv_mod.check_workflow_resolution("ProjPM2")["resolution"], "PENDING")

            # Unknown user tries to send command -> rejected
            poller._process_update(
                {"update_id": 2, "message": {"chat": {"id": "stranger"}, "text": "/approve_external_hiring run-pm1"}}
            )
            self.assertIn("Unauthorized", sent[-1][1])

            # Stale / unregistered run_id -> rejected
            poller._process_update(
                {"update_id": 3, "message": {"chat": {"id": "pm1"}, "text": "/approve_external_hiring run-stale"}}
            )
            self.assertIn("not active", sent[-1][1])

            # Malformed command -> rejected
            poller._process_update(
                {"update_id": 4, "message": {"chat": {"id": "pm1"}, "text": "/approve_external_hiring"}}
            )
            self.assertIn("Invalid command format", sent[-1][1])

            # PM2 approves their own run -> accepted
            poller._process_update(
                {"update_id": 5, "message": {"chat": {"id": "pm2"}, "text": "/approve_external_hiring run-pm2"}}
            )
            self.assertEqual(rv_mod.check_workflow_resolution("ProjPM2")["resolution"], "APPROVE_EXTERNAL_HIRING")

            poller.unregister_run("run-pm1")
            poller.unregister_run("run-pm2")

    def test_in_flight_get_updates_does_not_spawn_second_poller_and_recovers_from_error(self):
        entered_poll = threading.Event()
        release_poll = threading.Event()
        call_count = 0

        def fake_get_updates(bot_self):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                entered_poll.set()
                release_poll.wait(timeout=2.0)
                raise RuntimeError("transient network error")
            return []

        poller = tg_bot._SharedTokenPoller(token="tok-inflight", default_chat_id="pm1")
        with patch.object(tg_bot.TelegramBot, "get_updates", fake_get_updates):
            poller.register_run("ProjA", "run-a", expected_chat_id="pm1")
            self.assertTrue(entered_poll.wait(timeout=2.0))
            first_thread = poller._thread

            # Unregister ProjA while getUpdates is still in-flight, then register ProjB
            poller.unregister_run("run-a")
            poller.register_run("ProjB", "run-b", expected_chat_id="pm1")
            second_thread = poller._thread

            self.assertIs(first_thread, second_thread)
            release_poll.set()
            time.sleep(0.1)
            self.assertGreaterEqual(call_count, 1)

        poller.unregister_run("run-b")

    def test_get_updates_does_not_advance_offset_on_fetch(self):
        bot = tg_bot.TelegramBot(token="tok-fetch", chat_id="pm1")
        with patch.object(
            bot,
            "_call",
            return_value={"ok": True, "result": [{"update_id": 42, "message": {"chat": {"id": "pm1"}, "text": "hi"}}]},
        ):
            updates = bot.get_updates()
        self.assertEqual(len(updates), 1)
        self.assertEqual(bot._offset, 0)

    def test_failed_update_does_not_advance_offset_and_retries_next_poll(self):
        rv_mod.update_workflow_state(
            project_name="ProjRetry1",
            status="RESOURCE_BLOCKED",
            missing_roles={"BE": 1},
            resolution="PENDING",
            run_id="run-r1",
        )
        rv_mod.update_workflow_state(
            project_name="ProjRetry2",
            status="RESOURCE_BLOCKED",
            missing_roles={"FE": 1},
            resolution="PENDING",
            run_id="run-r2",
        )

        poller = tg_bot._SharedTokenPoller(token="tok-retry", default_chat_id="pm1")
        poller.bot.send = lambda cid, txt, parse_mode="Markdown": True

        attempt_state = {"fail_first": True, "attempts": [], "handled": []}
        poll_snapshots = []

        def flaky_handler(bot, chat_id, text, run):
            attempt_state["attempts"].append(run.run_id)

            if run.run_id == "run-r1" and attempt_state["fail_first"]:
                attempt_state["fail_first"] = False
                raise RuntimeError("transient handler failure")

            attempt_state["handled"].append(run.run_id)
            tg_bot.handle_approve_external_hiring(
                bot, chat_id, text=text, project_name=run.project_name, expected_run_id=run.run_id
            )

        batch = [
            {"update_id": 100, "message": {"chat": {"id": "pm1"}, "text": "/approve_external_hiring run-r1"}},
            {"update_id": 101, "message": {"chat": {"id": "pm1"}, "text": "/approve_external_hiring run-r2"}},
        ]
        seen_offsets = []
        poll_done = threading.Event()

        def fake_call(bot_self, method, payload=None, timeout=30):
            if method == "getUpdates":
                offset = payload["offset"]
                seen_offsets.append(offset)
                poll_snapshots.append({
                    "offset": offset,
                    "attempts": list(attempt_state["attempts"]),
                    "processed": set(poller._processed_update_ids),
                })
                res = [u for u in batch if u["update_id"] >= offset]
                if not res:
                    poll_done.set()
                return {"ok": True, "result": res}
            return {"ok": True}

        with patch.object(tg_bot.TelegramBot, "_call", fake_call):
            poller.register_run(
                "ProjRetry1",
                "run-r1",
                expected_chat_id="pm1",
                handlers={"approveexternalhiring": flaky_handler},
            )
            poller.register_run(
                "ProjRetry2",
                "run-r2",
                expected_chat_id="pm1",
                handlers={"approveexternalhiring": flaky_handler},
            )
            self.assertTrue(poll_done.wait(timeout=3.0))
            poller.unregister_run("run-r1")
            poller.unregister_run("run-r2")

        self.assertEqual(seen_offsets[:3], [0, 0, 102])

        # First poll failed on update 100; update 101 was not attempted or acknowledged.
        self.assertEqual(poll_snapshots[1]["attempts"], ["run-r1"])
        self.assertEqual(poll_snapshots[1]["processed"], set())
        self.assertEqual(poll_snapshots[1]["offset"], 0)

        # Update 100 was retried successfully before update 101 was processed.
        self.assertEqual(
            attempt_state["attempts"],
            ["run-r1", "run-r1", "run-r2"],
        )
        self.assertEqual(attempt_state["handled"], ["run-r1", "run-r2"])

        self.assertEqual(poller.bot._offset, 102)
        self.assertIn(100, poller._processed_update_ids)
        self.assertIn(101, poller._processed_update_ids)


if __name__ == "__main__":
    unittest.main()
