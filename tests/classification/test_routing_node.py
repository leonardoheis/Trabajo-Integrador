import pytest

from classiflow.classification.domain.results import RoutingInput
from classiflow.classification.exceptions import ClassificationRecordNotFoundError
from classiflow.classification.nodes.routing import RoutingNode
from classiflow.database.repositories.audit import InMemoryAuditRepository
from classiflow.database.repositories.classification_record import (
    InMemoryClassificationRecordRepository,
)
from classiflow.events.broadcaster import EventBroadcaster
from classiflow.pipeline.context import JobContext
from classiflow.services.audit.service import AuditService

_JOB_ID = "test-job-routing-001"


class _FakeStorage:
    def __init__(self) -> None:
        self.moved: list[tuple[str, str, str]] = []

    async def save_staged(self, job_id: str, filename: str, file_bytes: bytes) -> str:
        raise NotImplementedError

    async def move_to_final(self, job_id: str, filename: str, subdirectory: str) -> str:
        self.moved.append((job_id, filename, subdirectory))
        return f"/storage/documents/{subdirectory}/{job_id}_{filename}"


def _routing_input(**overrides: object) -> RoutingInput:
    defaults: dict[str, object] = {
        "job_id": _JOB_ID,
        "filename": "doc.pdf",
        "enriched_id": 1,
        "label": "ordenanzas",
        "confidence": 0.9,
        "review_route": "accept",
    }
    defaults.update(overrides)
    return RoutingInput.model_validate(defaults)


class TestRoutingNodeRun:
    async def test_accept_moves_to_classified_subdirectory(self) -> None:
        storage = _FakeStorage()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=storage,
            classification_repo=InMemoryClassificationRecordRepository(),
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        result = await node.run(ctx, _routing_input(review_route="accept", label="ordenanzas"))
        assert storage.moved == [(_JOB_ID, "doc.pdf", "classified/ordenanzas")]
        assert "classified/ordenanzas" in result.stored_path

    async def test_human_review_moves_to_review_subdirectory(self) -> None:
        storage = _FakeStorage()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=storage,
            classification_repo=InMemoryClassificationRecordRepository(),
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        result = await node.run(ctx, _routing_input(review_route="human_review"))
        assert storage.moved == [(_JOB_ID, "doc.pdf", "review/human_review")]
        assert "review/human_review" in result.stored_path

    async def test_persists_classification_record(self) -> None:
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(
            ctx, _routing_input(label="ordenanzas", confidence=0.9, review_route="accept")
        )
        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.label == "ordenanzas"
        assert record.stored_path is not None

    async def test_second_call_updates_the_same_record_not_a_duplicate(self) -> None:
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(ctx, _routing_input(review_route="human_review"))
        await node.run(
            ctx, _routing_input(review_route="accept", label="ordenanzas", human_overridden=True)
        )
        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.review_route == "accept"
        assert record.human_overridden is True

    async def test_persists_judge_verdict_fields(self) -> None:
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(
            ctx,
            _routing_input(
                review_route="human_review",
                judged_by_llm=True,
                judge_final_label="resoluciones_concejo_municipal",
                judge_reasoning="second opinion's evidence is stronger here",
            ),
        )
        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.judge_final_label == "resoluciones_concejo_municipal"
        assert record.judge_reasoning == "second opinion's evidence is stronger here"

    async def test_machine_review_route_is_set_once_and_never_replaced(self) -> None:
        # The human-decision endpoint re-runs this node with review_route=accept. The
        # machine's original route is history and must not follow it.
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")

        await node.run(ctx, _routing_input(review_route="human_review"))
        await node.run(ctx, _routing_input(review_route="accept", human_overridden=True))

        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.review_route == "accept"
        assert record.machine_review_route == "human_review"

    async def test_expected_label_survives_a_second_routing_pass(self) -> None:
        # The human-decision endpoint re-runs this node without the corpus label. An
        # unconditional assign would erase what the first (automatic) pass stored.
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")

        await node.run(ctx, _routing_input(expected_label="ordenanzas"))
        await node.run(ctx, _routing_input(label="decretos", human_overridden=True))

        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.expected_label == "ordenanzas"


class TestApplyHumanDecision:
    async def test_files_under_the_reviewers_label_and_marks_the_override(self) -> None:
        storage = _FakeStorage()
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=storage,
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(ctx, _routing_input(review_route="human_review", label="ordenanzas"))

        await node.apply_human_decision(ctx, _JOB_ID, label="decretos", original_label="ordenanzas")

        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.label == "decretos"
        assert record.review_route == "accept"
        assert record.human_overridden is True
        assert record.original_label == "ordenanzas"
        assert storage.moved[-1][2] == "classified/decretos"

    async def test_leaves_the_machine_route_alone(self) -> None:
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(ctx, _routing_input(review_route="human_review"))

        await node.apply_human_decision(ctx, _JOB_ID, label="decretos", original_label=None)

        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.machine_review_route == "human_review"

    async def test_raises_when_no_record_exists(self) -> None:
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=InMemoryClassificationRecordRepository(),
        )
        ctx = JobContext(job_id="no-such-job", filename="doc.pdf")
        with pytest.raises(ClassificationRecordNotFoundError):
            await node.apply_human_decision(
                ctx, "no-such-job", label="decretos", original_label=None
            )

    async def test_second_decision_cannot_overwrite_original_label(self) -> None:
        """Guards against the TOCTOU race where a caller computes original_label from
        a stale record snapshot: the write-once check must run against the record's
        own currently-loaded state, not whatever the caller passes in."""
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(ctx, _routing_input(review_route="human_review", label="ordenanzas"))

        await node.apply_human_decision(ctx, _JOB_ID, label="decretos", original_label="ordenanzas")
        # Simulates a caller that computed original_label from a stale pre-fetch.
        await node.apply_human_decision(
            ctx, _JOB_ID, label="resoluciones", original_label="decretos"
        )

        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.original_label == "ordenanzas"
        assert record.label == "resoluciones"


class TestReopenForReview:
    async def test_returns_the_document_to_the_review_queue(self) -> None:
        storage = _FakeStorage()
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=storage,
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(ctx, _routing_input(review_route="human_review"))
        await node.apply_human_decision(ctx, _JOB_ID, label="decretos", original_label="ordenanzas")

        await node.reopen_for_review(ctx, _JOB_ID)

        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.review_route == "human_review"
        assert storage.moved[-1][2] == "review/human_review"

    async def test_cannot_fabricate_the_machine_prediction(self) -> None:
        """The bug this operation exists to make unrepresentable: a reopen has no
        original_label parameter, so the reviewer's answer can never become it."""
        repo = InMemoryClassificationRecordRepository()
        node = RoutingNode(
            audit=AuditService(InMemoryAuditRepository()),
            broadcaster=EventBroadcaster(),
            storage=_FakeStorage(),
            classification_repo=repo,
        )
        ctx = JobContext(job_id=_JOB_ID, filename="doc.pdf")
        await node.run(ctx, _routing_input(review_route="human_review"))
        await node.apply_human_decision(ctx, _JOB_ID, label="decretos", original_label=None)

        await node.reopen_for_review(ctx, _JOB_ID)

        record = await repo.find_by_job_id(_JOB_ID)
        assert record is not None
        assert record.original_label is None
        assert record.label == "decretos"
