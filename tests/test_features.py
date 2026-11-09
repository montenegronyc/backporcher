"""Tests for the feature list.

The load-bearing property is `test_marking_a_pass_runs_the_verify_first`: an
agent cannot claim a feature passing. Everything else here protects the
scheduling and escalation rules the harness ran on for sixty hours.
"""

import json

import pytest

from src.feature_model import DIFFICULTY_TIERS, Feature, FeatureError
from src.features import FeatureStore
from src.project_config import MODEL_TIERS

#: A verify that always succeeds / always fails, so tests never need a toolchain.
PASSING_VERIFY = "exit 0"
FAILING_VERIFY = "echo 'the test does not exist yet' >&2; exit 1"


def feature_dict(feature_id="A-001", **overrides):
    base = {
        "id": feature_id,
        "title": f"{feature_id} title",
        "behavior": "something observable happens",
        "verify": PASSING_VERIFY,
        "depends_on": [],
        "difficulty": "standard",
        "review": False,
        "passes": False,
        "blocked": False,
        "notes": [],
        "passed_at": None,
    }
    base.update(overrides)
    return base


@pytest.fixture
def store_factory(tmp_path):
    def build(features, max_attempts=3, goal="a goal"):
        path = tmp_path / "backporcher" / "features.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "goal": goal, "features": features}, indent=2))
        return FeatureStore(path, max_attempts=max_attempts, repo_root=tmp_path)

    return build


# MARK: - The property everything else rests on


def test_marking_a_pass_runs_the_verify_first(store_factory):
    """An agent saying "done" is not the same as done."""
    store = store_factory([feature_dict(verify=FAILING_VERIFY)])

    passed, output = store.mark_pass("A-001", timeout=30)

    assert not passed
    assert "does not exist yet" in output
    assert not store.load()[0].passes, "passes was flipped despite a failing verify"


def test_a_passing_verify_records_the_pass(store_factory):
    store = store_factory([feature_dict(verify=PASSING_VERIFY)])

    passed, _ = store.mark_pass("A-001", timeout=30)

    feature = store.load()[0]
    assert passed
    assert feature.passes
    assert feature.passed_at


def test_a_verify_that_times_out_is_a_failure_not_a_pass(store_factory):
    store = store_factory([feature_dict(verify="sleep 5")])

    passed, output = store.mark_pass("A-001", timeout=1)

    assert not passed
    assert "timed out" in output


def test_an_unrunnable_verify_is_a_failure_not_a_crash(store_factory):
    store = store_factory([feature_dict(verify="definitely-not-a-real-command-xyz")])

    passed, _ = store.mark_pass("A-001", timeout=30)

    assert not passed


# MARK: - Scheduling


def test_next_workable_respects_dependencies(store_factory):
    store = store_factory(
        [
            feature_dict("A-001"),
            feature_dict("A-002", depends_on=["A-001"]),
        ]
    )

    assert store.next_workable().id == "A-001"
    assert [f.id for f in store.all_workable()] == ["A-001"]


def test_a_dependency_passing_unblocks_its_dependent(store_factory):
    store = store_factory(
        [
            feature_dict("A-001", passes=True),
            feature_dict("A-002", depends_on=["A-001"]),
        ]
    )

    assert store.next_workable().id == "A-002"


def test_next_workable_follows_array_order_not_difficulty(store_factory):
    """Array order is execution order — the plan's author chose the sequence."""
    store = store_factory(
        [
            feature_dict("A-001", difficulty="hard"),
            feature_dict("A-002", difficulty="trivial"),
        ]
    )

    assert store.next_workable().id == "A-001"


def test_blocked_and_passing_features_are_not_workable(store_factory):
    store = store_factory(
        [
            feature_dict("A-001", passes=True),
            feature_dict("A-002", blocked=True),
        ]
    )

    assert store.next_workable() is None
    assert store.all_workable() == []


def test_a_blocked_dependency_strands_its_dependents(store_factory):
    """Nothing workable while features remain is a real state, and not DONE."""
    store = store_factory(
        [
            feature_dict("A-001", blocked=True),
            feature_dict("A-002", depends_on=["A-001"]),
        ]
    )

    status = store.status()
    assert store.next_workable() is None
    assert status.remaining == 1


def test_status_counts(store_factory):
    store = store_factory(
        [
            feature_dict("A-001", passes=True),
            feature_dict("A-002", blocked=True),
            feature_dict("A-003"),
        ]
    )

    status = store.status()
    assert (status.passing, status.blocked, status.total, status.remaining) == (1, 1, 3, 1)
    assert str(status) == "pass 1 / blocked 1 / total 3"


# MARK: - Validation


def test_duplicate_ids_are_refused(store_factory):
    store = store_factory([feature_dict("A-001"), feature_dict("A-001")])
    with pytest.raises(FeatureError, match="Duplicate feature ids"):
        store.load()


def test_a_dependency_on_an_unknown_feature_is_refused(store_factory):
    store = store_factory([feature_dict("A-001", depends_on=["NOPE-9"])])
    with pytest.raises(FeatureError, match="unknown feature"):
        store.load()


def test_a_self_dependency_is_refused(store_factory):
    store = store_factory([feature_dict("A-001", depends_on=["A-001"])])
    with pytest.raises(FeatureError, match="depends on itself"):
        store.load()


def test_a_dependency_cycle_is_named(store_factory):
    """Serially this looked like 'DONE with work left over'. Phase 3 needs it caught."""
    store = store_factory(
        [
            feature_dict("A-001", depends_on=["A-003"]),
            feature_dict("A-002", depends_on=["A-001"]),
            feature_dict("A-003", depends_on=["A-002"]),
        ]
    )

    with pytest.raises(FeatureError, match="Dependency cycle"):
        store.load()


def test_a_long_dependency_chain_is_not_mistaken_for_a_cycle(store_factory):
    store = store_factory(
        [feature_dict(f"A-{i:03d}", depends_on=[f"A-{i - 1:03d}"] if i > 1 else []) for i in range(1, 12)]
    )

    assert store.next_workable().id == "A-001"


def test_a_missing_required_field_names_the_feature(store_factory):
    store = store_factory([{"id": "A-001", "title": "t"}])
    with pytest.raises(FeatureError, match="A-001.*missing.*behavior"):
        store.load()


def test_an_unknown_difficulty_is_refused(store_factory):
    store = store_factory([feature_dict(difficulty="impossible")])
    with pytest.raises(FeatureError, match="difficulty"):
        store.load()


def test_a_missing_file_names_the_fix(tmp_path):
    store = FeatureStore(tmp_path / "nope.json", max_attempts=3, repo_root=tmp_path)
    with pytest.raises(FeatureError, match="backporcher plan"):
        store.load()


def test_malformed_json_is_reported_as_such(tmp_path):
    path = tmp_path / "features.json"
    path.write_text("{not json")
    store = FeatureStore(path, max_attempts=3, repo_root=tmp_path)

    with pytest.raises(FeatureError, match="not valid JSON"):
        store.load()


def test_a_document_without_a_features_array_is_refused(tmp_path):
    path = tmp_path / "features.json"
    path.write_text('{"version": 1}')
    store = FeatureStore(path, max_attempts=3, repo_root=tmp_path)

    with pytest.raises(FeatureError, match="features' array"):
        store.load()


# MARK: - Model escalation


def test_difficulty_picks_the_starting_model(store_factory):
    store = store_factory(
        [
            feature_dict("A-001", difficulty="trivial"),
            feature_dict("A-002", difficulty="standard"),
            feature_dict("A-003", difficulty="hard"),
        ]
    )
    features = store.load()

    picked = [store.pick_model(f, MODEL_TIERS[0], MODEL_TIERS[-1]) for f in features]
    assert picked == list(MODEL_TIERS)


def test_a_review_feature_always_starts_at_the_top_tier(store_factory):
    """A green test can hide a serious bug at an FFI boundary."""
    store = store_factory([feature_dict(difficulty="trivial", review=True)])

    assert store.pick_model(store.load()[0], MODEL_TIERS[0], MODEL_TIERS[-1]) == MODEL_TIERS[-1]


def test_each_failed_attempt_escalates_one_tier(store_factory):
    store = store_factory([feature_dict(difficulty="trivial")])
    feature = store.load()[0]

    assert store.pick_model(feature, MODEL_TIERS[0], MODEL_TIERS[-1]) == "haiku"
    store.start("A-001")
    assert store.pick_model(feature, MODEL_TIERS[0], MODEL_TIERS[-1]) == "sonnet"
    store.record_failure("A-001", "rejected")
    store.start("A-001")
    assert store.pick_model(feature, MODEL_TIERS[0], MODEL_TIERS[-1]) == "opus"


def test_escalation_cannot_exceed_the_ceiling(store_factory):
    """`model_ceil = sonnet` is how a repo opts out of opus when limits bite."""
    store = store_factory([feature_dict(difficulty="hard")], max_attempts=9)
    feature = store.load()[0]
    for _ in range(4):
        store.start("A-001")

    assert store.pick_model(feature, "haiku", "sonnet") == "sonnet"


def test_the_floor_overrides_a_cheap_difficulty(store_factory):
    """`model_floor = sonnet` is how a repo opts out of haiku."""
    store = store_factory([feature_dict(difficulty="trivial")])

    assert store.pick_model(store.load()[0], "sonnet", "opus") == "sonnet"


def test_every_difficulty_maps_into_the_tier_ladder():
    assert set(DIFFICULTY_TIERS.values()) <= set(range(len(MODEL_TIERS)))


# MARK: - Attempts, which live outside git


def test_attempts_survive_rewriting_the_feature_list(store_factory):
    """The whole reason attempts are not stored in features.json: a rejected
    shift's `git reset --hard` would erase the record of the attempt that just
    failed, and the next shift would repeat it."""
    store = store_factory([feature_dict()])
    store.start("A-001")
    assert store.attempt_count("A-001") == 1

    # Simulate the rollback: the committed file goes back to its original state.
    store.save([Feature.from_dict(feature_dict())])

    assert store.attempt_count("A-001") == 1


def test_start_auto_blocks_once_the_budget_is_spent(store_factory):
    store = store_factory([feature_dict()], max_attempts=2)
    store.start("A-001")
    store.start("A-001")

    with pytest.raises(FeatureError, match="auto-blocked"):
        store.start("A-001")

    assert store.load()[0].blocked


def test_start_reports_previous_failures_to_the_next_shift(store_factory):
    store = store_factory([feature_dict()])
    store.start("A-001")
    store.record_failure("A-001", "left uncommitted changes")

    _, previous = store.start("A-001")

    assert "left uncommitted changes" in previous


def test_record_failure_blocks_only_once_the_budget_is_spent(store_factory):
    store = store_factory([feature_dict()], max_attempts=2)

    store.start("A-001")
    assert store.record_failure("A-001", "first") is False
    store.start("A-001")
    assert store.record_failure("A-001", "second") is True
    assert store.load()[0].blocked


def test_a_refunded_attempt_is_not_charged(store_factory):
    """A rate limit or a crash is not the agent's fault."""
    store = store_factory([feature_dict()])
    store.start("A-001")
    store.start("A-001")

    store.refund_attempt("A-001")

    assert store.attempt_count("A-001") == 1


def test_the_current_feature_is_recorded_for_crash_recovery(store_factory):
    store = store_factory([feature_dict()])
    store.start("A-001")

    assert store.current_feature_id == "A-001"


# MARK: - Transitions a human or the evaluator makes


def test_block_records_the_reason(store_factory):
    store = store_factory([feature_dict()])

    store.block("A-001", "the spec is ambiguous about 29.97 drop-frame")

    feature = store.load()[0]
    assert feature.blocked
    assert "29.97 drop-frame" in feature.notes[-1]


def test_unblock_refunds_the_attempts(store_factory):
    """Unblocking without this puts the feature straight back into auto-block,
    which looks exactly like the unblock not working."""
    store = store_factory([feature_dict()], max_attempts=2)
    store.start("A-001")
    store.start("A-001")
    store.block("A-001", "needs a decision")

    store.unblock("A-001", "decided: use 25fps")

    assert not store.load()[0].blocked
    assert store.attempt_count("A-001") == 0
    store.start("A-001")  # must not raise


def test_reopen_undoes_a_vacuous_pass(store_factory):
    store = store_factory([feature_dict(passes=True, passed_at="2026-11-09T10:00:00+0000")])

    store.reopen("A-001", "test asserts the preset's codec string, never ffprobes the output")

    feature = store.load()[0]
    assert not feature.passes
    assert feature.passed_at is None
    assert "ffprobes" in feature.notes[-1]


def test_an_unknown_feature_id_is_refused(store_factory):
    store = store_factory([feature_dict()])
    with pytest.raises(FeatureError, match="Unknown feature"):
        store.block("NOPE-1", "reason")


# MARK: - Round-tripping


def test_saving_preserves_the_goal(store_factory):
    store = store_factory([feature_dict()], goal="ship the thing")

    store.save(store.load())

    assert json.loads(store.path.read_text())["goal"] == "ship the thing"


def test_saving_preserves_the_spec_fields(store_factory):
    store = store_factory([feature_dict(review=True, area="encoding", depends_on=[])])

    before = store.load()[0].spec_fields()
    store.save(store.load())

    assert store.load()[0].spec_fields() == before


def test_spec_fields_exclude_what_a_shift_may_change(store_factory):
    store = store_factory([feature_dict()])
    feature = store.load()[0]

    spec = feature.spec_fields()

    for mutable in ("passes", "blocked", "notes", "passed_at"):
        assert mutable not in spec
    assert spec["verify"] == PASSING_VERIFY


# MARK: - Gate-only features


def test_a_feature_with_no_verify_is_gate_only(store_factory):
    """Issue-sourced features cannot have a verify inferred from prose."""
    store = store_factory([feature_dict(verify="")])

    assert store.load()[0].is_gate_only


def test_a_feature_with_a_verify_is_not_gate_only(store_factory):
    store = store_factory([feature_dict()])
    assert not store.load()[0].is_gate_only


def test_whitespace_is_not_a_verify(store_factory):
    store = store_factory([feature_dict(verify="   ")])
    assert store.load()[0].is_gate_only
