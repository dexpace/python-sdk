# Copyright (c) 2026 dexpace and Omar Aljarrah.
# Licensed under the MIT License. See LICENSE.md in the repository root for details.

"""Tests for ``StagedPipelineBuilder``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from dexpace.sdk.core.pipeline import Pipeline, Policy, Stage, StagedPipelineBuilder
from dexpace.sdk.core.pipeline.policies.logging_policy import LoggingPolicy
from dexpace.sdk.core.pipeline.policies.retry import RetryPolicy
from dexpace.sdk.core.pipeline.policies.tracing_policy import TracingPolicy

if TYPE_CHECKING:
    from dexpace.sdk.core.http.context.call_context import CallContext
    from dexpace.sdk.core.http.request.request import Request
    from dexpace.sdk.core.http.response.response import Response
    from dexpace.sdk.core.pipeline.context import PipelineContext


class _StubTransport:
    """Minimal HttpClient that returns a fixed Response."""

    def execute(self, request: Request) -> Response:  # pragma: no cover — never called here
        raise NotImplementedError


class _MarkerPolicy(Policy):
    """Non-pillar policy at PRE_AUTH for stacking tests."""

    STAGE = Stage.PRE_AUTH
    __slots__ = ("tag",)

    def __init__(self, tag: str) -> None:
        self.tag = tag

    def send(self, request: Request, ctx: PipelineContext) -> Response:
        return self.next.send(request, ctx)


class _SecondMarkerPolicy(Policy):
    """Non-pillar policy at POST_AUTH for cross-stage tests."""

    STAGE = Stage.POST_AUTH
    __slots__ = ("tag",)

    def __init__(self, tag: str) -> None:
        self.tag = tag

    def send(self, request: Request, ctx: PipelineContext) -> Response:
        return self.next.send(request, ctx)


@pytest.fixture
def transport() -> _StubTransport:
    return _StubTransport()


class TestAppendPrepend:
    @pytest.mark.req("PIPE-1", "PIPE-7")
    def test_append_non_pillar_stacks(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(_MarkerPolicy("a")).append(_MarkerPolicy("b"))
        flat = b._flatten()
        assert [p.tag for p in flat if isinstance(p, _MarkerPolicy)] == ["a", "b"]

    @pytest.mark.req("PIPE-7")
    def test_prepend_non_pillar_inserts_at_head(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(_MarkerPolicy("a")).prepend(_MarkerPolicy("z"))
        flat = b._flatten()
        assert [p.tag for p in flat if isinstance(p, _MarkerPolicy)] == ["z", "a"]

    def test_append_pillar_slots_once(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        retry = RetryPolicy()
        b.append(retry)
        assert b._pillars[Stage.RETRY] is retry

    @pytest.mark.req("PIPE-24", "PIPE-4", "PIPE-5")
    def test_append_pillar_second_time_raises(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(RetryPolicy())
        with pytest.raises(ValueError, match="Pillar stage RETRY is already filled"):
            b.append(RetryPolicy())

    def test_append_pillar_with_force_overwrites(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        first = RetryPolicy()
        replacement = RetryPolicy()
        b.append(first)
        b.append(replacement, force=True)
        assert b._pillars[Stage.RETRY] is replacement


class TestSameInstancePillarIdempotency:
    """Re-installing the SAME step onto its pillar is an idempotent no-op."""

    @pytest.mark.req("PIPE-6")
    def test_reappend_same_pillar_instance_is_noop(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        retry = RetryPolicy()
        b.append(retry)
        # Re-appending the *same* object must not raise and must not duplicate.
        b.append(retry)
        assert b._pillars[Stage.RETRY] is retry
        flat = b._flatten()
        assert sum(1 for p in flat if isinstance(p, RetryPolicy)) == 1

    @pytest.mark.req("PIPE-6")
    def test_reprepend_same_pillar_instance_is_noop(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        retry = RetryPolicy()
        b.append(retry)
        # The prepend path must be idempotent for the same instance too.
        b.prepend(retry)
        assert b._pillars[Stage.RETRY] is retry
        assert sum(1 for p in b._flatten() if isinstance(p, RetryPolicy)) == 1

    @pytest.mark.req("PIPE-6")
    def test_distinct_pillar_instance_still_raises(self, transport: _StubTransport) -> None:
        # Reference identity, not value equality: a *distinct* RetryPolicy
        # (a different object) still collides with the incumbent.
        b = StagedPipelineBuilder(transport)
        b.append(RetryPolicy())
        with pytest.raises(ValueError, match="Pillar stage RETRY is already filled"):
            b.append(RetryPolicy())


class TestBatchAdd:
    """append_all preserves batch order; prepend_all reverses it (PIPE-38)."""

    @pytest.mark.req("PIPE-38")
    def test_append_all_preserves_order(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.append_all([_MarkerPolicy("a"), _MarkerPolicy("b"), _MarkerPolicy("c")])
        tags = [p.tag for p in b._flatten() if isinstance(p, _MarkerPolicy)]
        assert tags == ["a", "b", "c"]

    @pytest.mark.req("PIPE-38")
    def test_prepend_all_reverses_order(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.prepend_all([_MarkerPolicy("a"), _MarkerPolicy("b"), _MarkerPolicy("c")])
        tags = [p.tag for p in b._flatten() if isinstance(p, _MarkerPolicy)]
        # Each element prepended individually → reversed batch order.
        assert tags == ["c", "b", "a"]

    @pytest.mark.req("PIPE-38")
    def test_append_all_and_prepend_all_are_asymmetric(self, transport: _StubTransport) -> None:
        batch = ["a", "b", "c"]
        appended = StagedPipelineBuilder(transport)
        appended.append_all([_MarkerPolicy(t) for t in batch])
        prepended = StagedPipelineBuilder(transport)
        prepended.prepend_all([_MarkerPolicy(t) for t in batch])
        app_tags = [p.tag for p in appended._flatten() if isinstance(p, _MarkerPolicy)]
        pre_tags = [p.tag for p in prepended._flatten() if isinstance(p, _MarkerPolicy)]
        assert app_tags == batch
        assert pre_tags == list(reversed(batch))

    @pytest.mark.req("PIPE-38")
    def test_append_all_returns_self_for_chaining(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        assert b.append_all([_MarkerPolicy("a")]) is b
        assert b.prepend_all([_MarkerPolicy("z")]) is b

    @pytest.mark.req("PIPE-38")
    def test_append_all_is_atomic_on_pillar_conflict(self, transport: _StubTransport) -> None:
        # A rejected element (second distinct pillar) rolls the whole batch back.
        b = StagedPipelineBuilder(transport)
        original = RetryPolicy()
        b.append(original)
        with pytest.raises(ValueError, match="RETRY"):
            b.append_all([_MarkerPolicy("m"), RetryPolicy()])
        assert b._pillars[Stage.RETRY] is original
        assert not any(isinstance(p, _MarkerPolicy) for p in b._flatten())


@pytest.mark.parametrize("before", [True, False])
def test_cross_stage_insert_leaves_builder_unchanged(
    transport: _StubTransport,
    before: bool,
) -> None:
    builder = StagedPipelineBuilder(transport)
    marker = _MarkerPolicy("original")
    builder.append(marker)
    insert = builder.insert_before if before else builder.insert_after
    with pytest.raises(ValueError, match="append"):
        insert(_MarkerPolicy, _SecondMarkerPolicy("other"))
    assert builder._flatten() == [marker]


class TestSurgicalEdits:
    @pytest.mark.req("PIPE-19")
    def test_replace_pillar(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        original = RetryPolicy()
        new = RetryPolicy()
        b.append(original).replace(RetryPolicy, new)
        assert b._pillars[Stage.RETRY] is new

    def test_replace_pillar_with_multiple_pillars_present(
        self,
        transport: _StubTransport,
    ) -> None:
        # Regression: ``replace`` used to ``del`` from ``_pillars`` while
        # iterating it. With more than one pillar installed, the lookup must
        # complete before the deletion so no RuntimeError surfaces and the
        # other pillars survive untouched.
        b = StagedPipelineBuilder(transport)
        logging = LoggingPolicy()
        b.append(RetryPolicy()).append(logging)
        new_retry = RetryPolicy()
        b.replace(RetryPolicy, new_retry)
        assert b._pillars[Stage.RETRY] is new_retry
        assert b._pillars[Stage.LOGGING] is logging

    def test_replace_non_pillar(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(_MarkerPolicy("a")).append(_MarkerPolicy("b"))
        new = _MarkerPolicy("replacement")
        b.replace(_MarkerPolicy, new)
        flat = b._flatten()
        assert any(p is new for p in flat)

    @pytest.mark.req("PIPE-21")
    def test_replace_missing_raises(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        with pytest.raises(ValueError, match="No instance of RetryPolicy"):
            b.replace(RetryPolicy, RetryPolicy())

    @pytest.mark.req("PIPE-18")
    def test_insert_after(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        a = _MarkerPolicy("a")
        b_pol = _MarkerPolicy("b")
        b.append(a).append(b_pol)
        inserted = _MarkerPolicy("inserted")
        b.insert_after(_MarkerPolicy, inserted)
        tags = [p.tag for p in b._flatten() if isinstance(p, _MarkerPolicy)]
        # insert_after first match (a) → inserted slots between a and b
        assert tags == ["a", "inserted", "b"]

    @pytest.mark.req("PIPE-18")
    def test_insert_before(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        a = _MarkerPolicy("a")
        b_pol = _MarkerPolicy("b")
        b.append(a).append(b_pol)
        inserted = _MarkerPolicy("inserted")
        b.insert_before(_MarkerPolicy, inserted)
        tags = [p.tag for p in b._flatten() if isinstance(p, _MarkerPolicy)]
        assert tags == ["inserted", "a", "b"]

    @pytest.mark.req("PIPE-20", "PIPE-7")
    def test_remove_all_of_type(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(_MarkerPolicy("a")).append(_MarkerPolicy("b")).append(_SecondMarkerPolicy("c"))
        b.remove(_MarkerPolicy)
        flat = b._flatten()
        assert not any(isinstance(p, _MarkerPolicy) for p in flat)
        assert any(isinstance(p, _SecondMarkerPolicy) for p in flat)


class TestBuild:
    @pytest.mark.req("PIPE-1", "PIPE-25", "PIPE-8")
    def test_build_orders_by_stage(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        # Append in scrambled order
        b.append(LoggingPolicy()).append(RetryPolicy()).append(_MarkerPolicy("auth-side"))
        pipeline = b.build()
        # Walk the chain
        from dexpace.sdk.core.pipeline._transport_runner import _TransportRunner

        stages: list[Stage] = []
        node: Policy | None = pipeline._chain
        while node is not None and not isinstance(node, _TransportRunner):
            stages.append(node.STAGE)
            node = getattr(node, "next", None)
        # Expected non-decreasing: RETRY, PRE_AUTH, LOGGING
        assert stages == [Stage.RETRY, Stage.PRE_AUTH, Stage.LOGGING]

    def test_build_empty(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        pipeline = b.build()
        assert isinstance(pipeline, Pipeline)


class TestFromPipeline:
    @pytest.mark.req("PIPE-22")
    def test_round_trip(self, transport: _StubTransport) -> None:
        original = Pipeline(
            transport,
            policies=[RetryPolicy(), LoggingPolicy(), TracingPolicy()],
        )
        from dexpace.sdk.core.pipeline._transport_runner import _TransportRunner

        def stages(p: Pipeline) -> list[Stage]:
            out: list[Stage] = []
            node: Policy | None = p._chain
            while node is not None and not isinstance(node, _TransportRunner):
                out.append(node.STAGE)
                node = getattr(node, "next", None)
            return out

        # Snapshot before harvesting: ``from_pipeline`` consumes ``original``
        # by detaching its policies for re-wiring, so the rebuilt pipeline
        # must carry the same stage ordering the original had.
        expected = stages(original)
        rebuilt = StagedPipelineBuilder.from_pipeline(original).build()
        assert stages(rebuilt) == expected

    def test_misordered_pipeline_raises(self, transport: _StubTransport) -> None:
        # Build a misordered pipeline: LOGGING before RETRY
        original = Pipeline(
            transport,
            policies=[LoggingPolicy(), RetryPolicy()],
        )
        with pytest.raises(ValueError, match="non-decreasing stage order"):
            StagedPipelineBuilder.from_pipeline(original)

    def test_sansio_step_raises_value_error(self, transport: _StubTransport) -> None:
        # A bare callable becomes an internal SansIO runner with no STAGE.
        # from_pipeline must surface a clear ValueError, not a raw AttributeError.
        def stamp(request: Request, ctx: CallContext) -> Request:
            return request

        original = Pipeline(transport, policies=[stamp])
        with pytest.raises(ValueError, match="SansIO"):
            StagedPipelineBuilder.from_pipeline(original)


class TestOccupancyGuards:
    """A singleton (pillar) stage admits at most one occupant, on every path."""

    @pytest.mark.req("PIPE-18", "PIPE-23", "PIPE-5")
    def test_insert_second_pillar_via_splice_raises(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        original = RetryPolicy()
        marker = _MarkerPolicy("m")
        b.append(original).append(marker)
        # ``insert_after`` re-buckets through ``_reload``; a second RetryPolicy
        # must not silently clobber the incumbent.
        with pytest.raises(ValueError, match="RETRY"):
            b.insert_after(_MarkerPolicy, RetryPolicy())
        # Occupancy + atomicity: incumbent survives, marker untouched.
        assert b._pillars[Stage.RETRY] is original
        assert [p.tag for p in b._flatten() if isinstance(p, _MarkerPolicy)] == ["m"]

    def test_insert_second_pillar_error_names_incumbent_type(
        self,
        transport: _StubTransport,
    ) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(RetryPolicy()).append(_MarkerPolicy("m"))
        with pytest.raises(ValueError, match="RetryPolicy"):
            b.insert_before(_MarkerPolicy, RetryPolicy())


class TestNoRelocation:
    """Shipped singleton policies own their stage; replace can't relocate them."""

    @pytest.mark.req("PIPE-19", "PIPE-36")
    def test_replace_pillar_with_different_stage_rejected(
        self,
        transport: _StubTransport,
    ) -> None:
        b = StagedPipelineBuilder(transport)
        retry = RetryPolicy()
        b.append(retry)
        # ``_MarkerPolicy`` declares PRE_AUTH — replacing the RETRY singleton
        # with it would relocate the slot's occupant to a different stage.
        with pytest.raises(ValueError, match="relocate"):
            b.replace(RetryPolicy, _MarkerPolicy("x"))
        # Atomic: the retry pillar is untouched, no marker leaked in.
        assert b._pillars[Stage.RETRY] is retry
        assert not any(isinstance(p, _MarkerPolicy) for p in b._flatten())

    def test_replace_pillar_same_stage_still_allowed(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(RetryPolicy())
        new = RetryPolicy()
        b.replace(RetryPolicy, new)
        assert b._pillars[Stage.RETRY] is new


class TestAtomicEdits:
    """A failing edit or batch leaves no partial mutation visible."""

    def test_replace_cross_stage_conflict_is_atomic(self, transport: _StubTransport) -> None:
        # replace(marker -> RetryPolicy) while RETRY is already filled: the
        # append of the second retry must fail *before* the marker is removed.
        b = StagedPipelineBuilder(transport)
        b.append(RetryPolicy()).append(_MarkerPolicy("m"))
        with pytest.raises(ValueError, match="RETRY"):
            b.replace(_MarkerPolicy, RetryPolicy())
        assert [p.tag for p in b._flatten() if isinstance(p, _MarkerPolicy)] == ["m"]

    @pytest.mark.req("PIPE-23")
    def test_batch_rolls_back_on_failure(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        original = RetryPolicy()
        b.append(original)
        with pytest.raises(ValueError, match="RETRY"), b.batch() as bb:
            bb.append(_MarkerPolicy("m1"))
            bb.append(_SecondMarkerPolicy("m2"))
            bb.append(RetryPolicy())  # duplicate pillar → raises
        flat = b._flatten()
        assert b._pillars[Stage.RETRY] is original
        assert not any(isinstance(p, _MarkerPolicy) for p in flat)
        assert not any(isinstance(p, _SecondMarkerPolicy) for p in flat)

    def test_batch_commits_on_success(self, transport: _StubTransport) -> None:
        b = StagedPipelineBuilder(transport)
        with b.batch() as bb:
            bb.append(_MarkerPolicy("m1")).append(_SecondMarkerPolicy("m2"))
        flat = b._flatten()
        assert any(isinstance(p, _MarkerPolicy) for p in flat)
        assert any(isinstance(p, _SecondMarkerPolicy) for p in flat)

    def test_failed_batch_leaves_prior_build_intact(self, transport: _StubTransport) -> None:
        from dexpace.sdk.core.pipeline._transport_runner import _TransportRunner

        def stages(p: Pipeline) -> list[Stage]:
            out: list[Stage] = []
            node: Policy | None = p._chain
            while node is not None and not isinstance(node, _TransportRunner):
                out.append(node.STAGE)
                node = getattr(node, "next", None)
            return out

        b = StagedPipelineBuilder(transport)
        b.append(RetryPolicy())
        built = b.build()
        before = stages(built)
        with pytest.raises(ValueError), b.batch() as bb:
            bb.append(_MarkerPolicy("m")).append(RetryPolicy())
        assert stages(built) == before


class TestPillarOrderFixed:
    @pytest.mark.req("PIPE-1", "PIPE-22")
    def test_pillar_relative_order_is_fixed_regardless_of_insert_order(
        self,
        transport: _StubTransport,
    ) -> None:
        b = StagedPipelineBuilder(transport)
        # Append pillars out of stage order: LOGGING before RETRY.
        b.append(LoggingPolicy()).append(RetryPolicy())
        stages = [p.STAGE for p in b._flatten()]
        # RETRY (200) must precede LOGGING (700) in the flattened order.
        assert stages.index(Stage.RETRY) < stages.index(Stage.LOGGING)


class TestPillarReplacementSafety:
    """Default raises; force=True is the explicit escape."""

    @pytest.mark.req("PIPE-5")
    def test_double_pillar_without_force_surfaces_loud_error(
        self,
        transport: _StubTransport,
    ) -> None:
        b = StagedPipelineBuilder(transport)
        b.append(RetryPolicy())
        with pytest.raises(ValueError) as exc_info:
            b.append(RetryPolicy())
        # Error message guides the user toward the explicit escape
        assert "force=True" in str(exc_info.value) or "replace(" in str(exc_info.value)

    def test_replace_method_is_the_recommended_swap(
        self,
        transport: _StubTransport,
    ) -> None:
        b = StagedPipelineBuilder(transport)
        first = RetryPolicy()
        second = RetryPolicy()
        b.append(first)
        # No force required for the explicit replace path
        b.replace(RetryPolicy, second)
        assert b._pillars[Stage.RETRY] is second


def _unused(_: Any) -> None: ...
