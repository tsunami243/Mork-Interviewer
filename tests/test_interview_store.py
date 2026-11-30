"""Offline SQLite list-query budgets and recovery payload compatibility."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from interview_store import InterviewStore


class ObservedStore(InterviewStore):
    def __init__(self, database):
        self.statements = []
        self.connections = 0
        self.before_messages = None
        super().__init__(database)

    @contextmanager
    def connection(self):
        with super().connection() as database:
            self.connections += 1

            def observe(statement):
                self.statements.append(statement)
                if "FROM interview_messages" in statement and self.before_messages:
                    callback, self.before_messages = self.before_messages, None
                    callback()

            database.set_trace_callback(observe)
            yield database

    def reset_observations(self):
        self.statements.clear()
        self.connections = 0

    @property
    def reads(self):
        return [statement for statement in self.statements if statement.lstrip().upper().startswith(("SELECT", "WITH"))]


class InterviewStoreListTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = ObservedStore(directory / "interviews.db")

    def create(self, session_id, owner="owner", profile=None):
        self.store.create(
            session_id=session_id, owner=owner, name=f"Synthetic {session_id}", max_turns=3,
            profile_version_id="synthetic-profile" if profile else None, profile_snapshot=profile,
        )

    def test_list_query_count_is_constant_as_session_count_grows(self):
        for count in (1, 25):
            with self.subTest(sessions=count):
                for index in range(count):
                    session_id = f"{count}-{index}"
                    self.create(session_id, owner=str(count))
                    self.store.save(session_id, status="waiting", phase="Waiting", turn=1,
                                    state={"turn_count": 1}, question="Synthetic question", answer="Synthetic answer")
                self.store.reset_observations()
                self.assertEqual(len(self.store.list(str(count))), count)
                self.assertLessEqual(len(self.store.reads), 3, f"{count} sessions used {len(self.store.reads)} SELECTs")
                self.assertEqual(self.store.connections, 1)

    def test_empty_owner_needs_only_the_session_query(self):
        self.create("unrelated", owner="other")
        self.store.reset_observations()
        self.assertEqual(self.store.list("missing"), [])
        self.assertEqual(len(self.store.reads), 1)
        self.assertEqual(self.store.connections, 1)

    def test_list_preserves_get_payload_order_and_per_session_event_limit(self):
        self.create("first", profile={"text": "Synthetic resume", "id": "synthetic-profile"})
        self.create("second")
        self.create("empty")
        self.create("unrelated", owner="other")
        report = {"overall_summary": "Synthetic report"}
        for session_id in ("first", "second", "unrelated"):
            for turn in range(1, 36):
                self.store.save(
                    session_id, status="completed" if turn == 35 else "waiting", phase="Synthetic phase",
                    turn=turn, state={"turn_count": turn, "interview_report": report if turn == 35 else None},
                    question=f"Question {turn}", answer=f"Answer {turn}",
                )
        with self.store.connection() as database:
            database.execute("UPDATE interview_sessions SET updated_at=1 WHERE id='first'")
            database.execute("UPDATE interview_sessions SET updated_at=2 WHERE id='second'")
            database.execute("UPDATE interview_sessions SET updated_at=0 WHERE id='empty'")
            database.commit()
        expected = [self.store.get(session_id, "owner") for session_id in ("second", "first", "empty")]
        actual = self.store.list("owner")
        self.assertEqual(actual, expected)
        self.assertEqual([len(row["events"]) for row in actual], [30, 30, 1])
        self.assertEqual([len(row["messages"]) for row in actual], [35, 35, 0])
        self.assertEqual(self.store.last_published_state(actual[0])["interview_report"], report)

    def test_list_uses_one_read_snapshot_when_another_connection_publishes(self):
        self.create("first")
        self.store.save("first", status="waiting", phase="Waiting", turn=1, state={"turn_count": 1},
                        question="First question", answer="First answer")
        expected = self.store.get("first", "owner")
        writer = InterviewStore(self.store.database)

        def publish():
            writer.save("first", status="completed", phase="Completed", turn=2, state={"turn_count": 2},
                        question="Second question", answer="Second answer")

        self.store.before_messages = publish
        self.assertEqual(self.store.list("owner"), [expected])
        self.assertIsNone(self.store.before_messages, "The writer must run during the list read")
        current = self.store.get("first", "owner")
        self.assertEqual(current["status"], "completed")
        self.assertEqual(len(current["messages"]), 2)
