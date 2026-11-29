"""Side-effect-free bounded atomic, live, fallback, and learn strategies."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from animetta.tools.gamebot.contracts.v2 import (
    BudgetVector,
    Observation,
    RuntimeManifest,
)
from animetta.tools.minecraft.skill.applicability import applicability_for_goal
from animetta.tools.minecraft.skill.ir import SkillDefinition, SkillProgram, compile_skill_program
from animetta.tools.minecraft.skill.trust import (
    SkillEnvironmentTrust,
    stable_environment_fingerprint,
)
from animetta.tools.minecraft.survival.registry import WorkflowRegistry
from animetta.tools.minecraft.survival.workflows import (
    InventoryThreshold,
    diamond_survival_workflow,
    iron_survival_workflow,
    nether_preparation_workflows,
)
from animetta.tools.minecraft.voyager.budget import BudgetUsage, ExecutionBudget
from animetta.tools.minecraft.voyager.goal_models import AtomicAction, GoalSpec
from animetta.tools.minecraft.voyager.strategies.atomic import AtomicStrategy
from animetta.tools.minecraft.voyager.strategies.builtin import BuiltinMissionStrategy
from animetta.tools.minecraft.voyager.strategies.fallback import FallbackStrategy
from animetta.tools.minecraft.voyager.strategies.learn import LearnStrategy
from animetta.tools.minecraft.voyager.strategies.live import LiveStrategy
from animetta.tools.minecraft.voyager.strategies.mission import MissionStrategy
from animetta.tools.minecraft.voyager.strategies.program import SkillProgramStrategy


def generated_learner(program: dict, *, maximum: ExecutionBudget | None = None):
    candidate_goal = goal("oak_log").model_copy(
        update={"constraints": {"skill_candidate": {"program": program}}}
    )
    learner = LearnStrategy(
        resolve_frontier=lambda _: (),
        propose_node=lambda _: pytest.fail("generated learning must not call static templates"),
        max_frontier_nodes=1,
        max_attempts=2,
        manifest=runtime_shaped_manifest(),
        compilation_budget=maximum or budget(),
        source_command_id="generated-command",
    )
    return learner, candidate_goal


def candidate_program() -> dict:
    return {
        "name": "bounded_oak_candidate",
        "steps": [
            {
                "kind": "action",
                "step_id": "gather",
                "capability": "collect",
                "parameters": {
                    "count": {"kind": "literal", "value": 1},
                },
                "maximum_cost": {
                    "max_actions": 1,
                    "max_travel_distance": 8,
                    "max_blocks_changed": 2,
                },
            }
        ],
        "postconditions": [
            {
                "op": "gte",
                "left": {"kind": "observation", "path": "inventory.oak_log"},
                "right": {"kind": "literal", "value": 1},
            }
        ],
    }


def test_generated_learning_executes_model_program_once_and_defers_trust() -> None:
    learner, candidate_goal = generated_learner(candidate_program())
    mission = MissionStrategy(builtin=None, live=None, learn=learner, fallback=None)
    state = mission.prepare(candidate_goal)
    first = mission.propose(state, observation_with({}))
    assert first.kind == "execute" and first.parameters == {"count": 1}
    assert first.maximum_cost.max_travel_distance == 8
    state = mission.accept_result(state, {"outcome": "success", "receipt_hash": "actual-receipt"})
    complete = mission.propose(state, observation_with({"minecraft:oak_log": 1}))
    assert complete.kind == "complete"
    assert complete.output["selected_strategy"] == "learn"
    assert len(complete.output["candidate_revisions"]) == 1
    assert complete.output["learning_evidence"] == ("actual-receipt",)
    assert complete.output["independent_validations"] == ()
    assert complete.output["trust_outcomes"] == (
        "candidate_untrusted:INDEPENDENT_VALIDATION_DEFERRED",
    )


def test_generated_candidate_cannot_escape_budget_or_learning_authority() -> None:
    learner, candidate_goal = generated_learner(
        candidate_program(), maximum=budget().model_copy(update={"max_travel_distance": 7})
    )
    decision = learner.propose(learner.prepare(candidate_goal), observation_with({}))
    assert decision.code == "INVALID_SKILL_CANDIDATE"
    no_learning = MissionStrategy(
        builtin=BuiltinMissionStrategy(manifest=runtime_shaped_manifest()),
        live=None,
        learn=None,
        fallback=None,
    )
    assert (
        no_learning.propose(no_learning.prepare(candidate_goal), observation_with({})).kind
        == "failure"
    )


def test_generated_program_failure_requires_explicit_settled_error_branch() -> None:
    program = candidate_program()
    program["steps"][0]["recover_on_error"] = "SEARCH_TIMEOUT"
    program["steps"].append(
        {
            "kind": "branch",
            "step_id": "recover_search",
            "condition": {
                "op": "eq",
                "left": {"kind": "step_output", "step_id": "gather", "path": "error_code"},
                "right": {"kind": "literal", "value": "SEARCH_TIMEOUT"},
            },
            "then_steps": [{**candidate_program()["steps"][0], "step_id": "alternate"}],
            "else_steps": [],
        }
    )
    learner, candidate_goal = generated_learner(program)
    mission = MissionStrategy(builtin=None, live=None, learn=learner, fallback=None)
    state = mission.prepare(candidate_goal)
    before = observation_with({})
    failed = mission.propose(state, before)
    assert mission.recover_failed_step(state, failed, before, before) is None
    feedback = {"outcome": "error", "error_code": "SEARCH_TIMEOUT", "receipt_hash": "charged-error"}
    state.update(settled_error_code="SEARCH_TIMEOUT", settled_feedback=feedback)
    recovered = mission.recover_failed_step(state, failed, before, before)
    assert recovered is not None
    assert mission.propose(recovered, before).kind == "execute"
    assert recovered["strategy_state"]["learning_receipts"] == ("charged-error",)
    state["settled_error_code"] = "OUTCOME_UNKNOWN"
    assert mission.recover_failed_step(state, failed, before, before) is None


def test_generated_program_does_not_skip_unhandled_failure_to_next_action() -> None:
    program = candidate_program()
    program["steps"].append({**program["steps"][0], "step_id": "next_action"})
    learner, candidate_goal = generated_learner(program)
    mission = MissionStrategy(builtin=None, live=None, learn=learner, fallback=None)
    state = mission.prepare(candidate_goal)
    before = observation_with({})
    first = mission.propose(state, before)
    state.update(
        settled_error_code="SEARCH_TIMEOUT",
        settled_feedback={
            "outcome": "error",
            "error_code": "SEARCH_TIMEOUT",
            "receipt_hash": "error",
        },
    )
    assert mission.recover_failed_step(state, first, before, before) is None


def test_recovery_declaration_without_receipt_branch_is_rejected_before_execution() -> None:
    program = candidate_program()
    program["steps"][0]["recover_on_error"] = "SEARCH_TIMEOUT"
    learner, candidate_goal = generated_learner(program)
    decision = learner.propose(learner.prepare(candidate_goal), observation_with({}))
    assert decision.code == "INVALID_SKILL_CANDIDATE"


def test_route_without_missing_skill_uses_existing_workflow_without_static_learning() -> None:
    learner = LearnStrategy(
        resolve_frontier=lambda _: pytest.fail("route must not execute legacy templates"),
        propose_node=lambda _: {},
        max_frontier_nodes=1,
        max_attempts=2,
    )
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow())
    strategy = MissionStrategy(
        builtin=None, live=None, learn=learner, fallback=FallbackStrategy(registry=registry)
    )
    routed_goal = goal().model_copy(
        update={"constraints": {"learning_mode": "model_generated_only"}}
    )
    state = strategy.prepare(routed_goal)
    assert strategy.propose(state, observation_with({})).kind == "execute"
    assert state["selected_strategy"] == "fallback"


def test_route_with_explicit_small_skill_preserves_candidate_execution() -> None:
    learner, candidate_goal = generated_learner(candidate_program())
    candidate_goal = candidate_goal.model_copy(
        update={
            "constraints": {**candidate_goal.constraints, "learning_mode": "model_generated_only"}
        }
    )
    strategy = MissionStrategy(builtin=None, live=None, learn=learner, fallback=None)
    state = strategy.prepare(candidate_goal)
    assert strategy.propose(state, observation_with({})).kind == "execute"
    assert state["selected_strategy"] == "learn"


ROOT = Path(__file__).resolve().parents[4]
MESSAGES = json.loads(
    (ROOT / "contracts/gamebot/v2/fixtures/golden.json").read_text(encoding="utf-8")
)["messages"]


def goal(target: str = "iron_ingot"):
    return TypeAdapter(GoalSpec).validate_python(
        {
            "intent": "acquire",
            "target": target,
            "quantity": 1,
            "success_predicates": [{"kind": "inventory_at_least", "item": target, "quantity": 1}],
        }
    )


def budget() -> ExecutionBudget:
    return ExecutionBudget(
        queue_timeout_ms=1_000,
        execution_timeout_ms=10_000,
        max_actions=16,
        max_strategy_attempts=4,
        max_travel_distance=256,
        max_blocks_changed=64,
        max_damage_taken=4,
    )


def observation_with(inventory: dict[str, int]) -> Observation:
    return Observation.model_validate(MESSAGES["Observation"]).model_copy(
        update={"inventory": inventory}
    )


def test_adaptive_wood_binds_native_families_without_changing_costs() -> None:
    registry = WorkflowRegistry()
    workflow = iron_survival_workflow()
    registry.register(workflow)
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal())
    first = strategy.propose(state, observation_with({}))
    assert first.parameters == {"block_type": "any_log", "count": 8}
    assert first.maximum_cost == workflow.steps[0].maximum_cost
    assert state["workflow"].adaptive_wood is False
    assert state["workflow"].collection_targets[0].item == "any_log"
    after = observation_with({"minecraft:spruce_log": 8})
    assert strategy.accept_partial_result(state, observation_with({}), after) is not None
    craft = strategy.propose(state, after)
    assert craft.parameters == {"recipe": "any_planks", "count": 32}
    assert state["workflow"].adaptive_wood is False
    assert (
        next(s for s in state["workflow"].steps if s.capability == "smelt").parameters["fuel"]
        == "any_planks"
    )
    assert tuple(s.maximum_cost for s in state["workflow"].steps) == tuple(
        s.maximum_cost for s in workflow.steps
    )


def test_family_wood_partial_stock_collects_only_total_gap() -> None:
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow())
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal())
    strategy.propose(state, observation_with({}))
    decision = strategy.propose(state, observation_with({"spruce_log": 3}))
    assert decision.parameters == {"block_type": "any_log", "count": 5}
    assert state["workflow"].adaptive_wood is False
    assert state["workflow"].collection_targets[0].item == "any_log"
    enough = observation_with({"spruce_log": 3, "birch_log": 8})
    assert strategy.propose(state, enough).parameters == {"recipe": "any_planks", "count": 32}
    assert state["workflow"].adaptive_wood is False


def test_any_log_threshold_combines_species_without_namespace_double_counting() -> None:
    observation = observation_with({"oak_log": 4, "minecraft:oak_log": 4, "birch_log": 4})
    assert FallbackStrategy._inventory_count(observation, "any_log") == 8
    assert FallbackStrategy._inventory_count(observation, "minecraft:oak_log") == 4


def test_explicit_nonadaptive_workflow_keeps_exact_oak_request() -> None:
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow().model_copy(update={"adaptive_wood": False}))
    strategy = FallbackStrategy(registry=registry)
    decision = strategy.propose(strategy.prepare(goal()), observation_with({"spruce_log": 8}))
    assert decision.parameters == {"block_type": "oak_log", "count": 8}


def test_smelt_provisions_missing_plank_fuel_before_the_smelt_step() -> None:
    registry = WorkflowRegistry()
    registry.register(
        next(w for w in nether_preparation_workflows() if w.target == "nether_iron_kit")
    )
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal("nether_iron_kit"))
    # Resumed iron mission: wood steps checkpoint-skipped via the bootstrap,
    # all 44 raw iron and the furnace in stock, but only 21 planks — one
    # plank smelts 1.5 items, so 44 smelts need 30 fuel units (9 missing).
    resumed = observation_with(
        {"stone_pickaxe": 1, "furnace": 1, "raw_iron": 44, "birch_planks": 21}
    )
    collect = strategy.propose(state, resumed)
    assert collect.kind == "execute" and collect.capability == "collect"
    assert collect.parameters == {"block_type": "any_log", "count": 3}
    assert collect.maximum_cost.max_blocks_changed == 8
    # Provisioning settles without advancing the plan past the smelt step.
    state = strategy.accept_result(state, {})
    assert state["step_index"] == next(
        i for i, s in enumerate(state["workflow"].steps) if s.capability == "smelt"
    )
    with_logs = observation_with(
        {"stone_pickaxe": 1, "furnace": 1, "raw_iron": 44, "birch_planks": 21, "spruce_log": 3}
    )
    craft = strategy.propose(state, with_logs)
    assert craft.kind == "execute" and craft.capability == "craft"
    assert craft.parameters == {"recipe": "any_planks", "count": 9}
    state = strategy.accept_result(state, {})
    fueled = observation_with(
        {"stone_pickaxe": 1, "furnace": 1, "raw_iron": 44, "birch_planks": 30}
    )
    smelt = strategy.propose(state, fueled)
    assert smelt.kind == "execute" and smelt.capability == "smelt"
    assert smelt.parameters == {"item": "raw_iron", "fuel": "any_planks", "count": 44}
    # Sufficient fuel proposes the smelt immediately with no synthesized step.
    direct = strategy.propose(
        strategy.prepare(goal("nether_iron_kit")),
        observation_with({"stone_pickaxe": 1, "furnace": 1, "raw_iron": 44, "birch_planks": 34}),
    )
    assert direct.kind == "execute" and direct.capability == "smelt"


def test_smelt_switches_to_underground_coal_fuel_when_logs_are_out_of_reach() -> None:
    registry = WorkflowRegistry()
    registry.register(
        next(w for w in nether_preparation_workflows() if w.target == "nether_iron_kit")
    )
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal("nether_iron_kit"))

    def underground(extra: dict[str, int]) -> Observation:
        return Observation.model_validate(
            {
                **MESSAGES["Observation"],
                "position": {"x": 10, "y": 28, "z": 106},
                "inventory": {
                    "stone_pickaxe": 1,
                    "furnace": 1,
                    "raw_iron": 44,
                    "birch_planks": 21,
                    **extra,
                },
            }
        )

    # Resumed iron mission, bot still in the mining band at y=28: planks are
    # short and trees are unreachable, so the strategy provisions coal —
    # 44 smelts need ceil(44/8) = 6 coal units.
    collect = strategy.propose(state, underground({}))
    assert collect.kind == "execute" and collect.capability == "collect"
    assert collect.parameters == {"block_type": "coal_ore", "count": 6}
    # The coal batch digs through rock like the workflow's own iron-ore
    # batches: it reserves the same tunneling and fall envelope.
    assert collect.maximum_cost.max_blocks_changed == 192
    assert collect.maximum_cost.max_damage_taken == 6.0
    # Provisioning settles without advancing the plan past the smelt step.
    state = strategy.accept_result(state, {})
    assert state["step_index"] == next(
        i for i, s in enumerate(state["workflow"].steps) if s.capability == "smelt"
    )
    smelt = strategy.propose(state, underground({"coal": 6}))
    assert smelt.kind == "execute" and smelt.capability == "smelt"
    assert smelt.parameters == {"item": "raw_iron", "fuel": "coal", "count": 44}
    # The coal smelt is the smelt itself: it settles and advances normally.
    state = strategy.accept_result(state, {})
    assert state["step_index"] == len(state["workflow"].steps)
    # Coal already in stock proposes the coal smelt directly.
    direct = strategy.propose(strategy.prepare(goal("nether_iron_kit")), underground({"coal": 8}))
    assert direct.kind == "execute" and direct.capability == "smelt"
    assert direct.parameters["fuel"] == "coal"
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    strategy = AtomicStrategy(
        action=AtomicAction(capability="collect", parameters={"count": 1}),
        manifest=manifest,
    )
    state = strategy.prepare(None)

    first = strategy.propose(state, Observation.model_validate(MESSAGES["Observation"]))
    state = strategy.accept_result(state, {"outcome": "success"})
    second = strategy.propose(state, Observation.model_validate(MESSAGES["Observation"]))

    assert first.kind == "execute" and first.capability == "collect"
    assert second.kind == "complete"


def test_fallback_registry_resolves_exact_goal_and_never_discards_it() -> None:
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow())
    registry.register(diamond_survival_workflow())
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal())

    first = strategy.propose(state, Observation.model_validate(MESSAGES["Observation"]))
    diamond = strategy.prepare(goal("diamond"))
    unsupported = strategy.prepare(goal("emerald"))

    assert first.kind == "execute"
    assert state["goal_hash"] == goal().canonical_hash
    assert state["learning_evidence_eligible"] is False
    assert diamond["workflow"].workflow_id == "survival:diamond"
    assert diamond["workflow"].steps[-1].capability == "collect"
    assert diamond["workflow"].steps[-1].parameters == {
        "block_type": "diamond_ore",
        "count": 1,
    }
    assert unsupported["failure_code"] == "UNSUPPORTED_FALLBACK_GOAL"


def test_diamond_fallback_resumes_from_fresh_underground_inventory_checkpoint() -> None:
    registry = WorkflowRegistry()
    registry.register(diamond_survival_workflow())
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal("diamond"))
    observation = Observation.model_validate(
        {
            **MESSAGES["Observation"],
            "position": {"x": 3, "y": 59, "z": 65},
            "inventory": {
                "oak_log": 6,
                "oak_planks": 46,
                "stick": 4,
                "crafting_table": 1,
                "wooden_pickaxe": 2,
                "cobblestone": 17,
            },
        }
    )

    decision = strategy.propose(state, observation)

    assert decision.kind == "execute"
    assert decision.capability == "craft"
    assert decision.parameters == {"recipe": "stone_pickaxe", "count": 1}
    assert state["step_index"] == 6


def test_diamond_fallback_resumes_descent_at_the_first_unreached_layer() -> None:
    registry = WorkflowRegistry()
    registry.register(diamond_survival_workflow())
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal("diamond"))
    observation = Observation.model_validate(
        {
            **MESSAGES["Observation"],
            "position": {"x": 3, "y": -16, "z": 65},
            "inventory": {"iron_pickaxe": 1},
        }
    )

    decision = strategy.propose(state, observation)

    assert decision.kind == "execute"
    assert decision.capability == "mine_shaft"
    assert decision.parameters == {"target_y": -24, "minimum_cobblestone": 0}


def test_diamond_workflow_uses_deterministic_carried_planks_instead_of_optional_coal() -> None:
    workflow = diamond_survival_workflow()

    assert not any(
        step.capability == "collect" and step.parameters.get("block_type") == "coal_ore"
        for step in workflow.steps
    )
    smelt = next(step for step in workflow.steps if step.capability == "smelt")
    assert smelt.parameters == {"item": "raw_iron", "fuel": "oak_planks", "count": 3}


def test_fallback_propose_collects_only_the_remaining_declared_gap() -> None:
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow().model_copy(update={"adaptive_wood": False}))
    strategy = FallbackStrategy(registry=registry)

    full = strategy.propose(strategy.prepare(goal()), observation_with({"oak_log": 0}))
    state = strategy.prepare(goal())
    resumed = strategy.propose(state, observation_with({"oak_log": 4}))

    assert full.kind == "execute"
    assert full.parameters == {"block_type": "oak_log", "count": 8}
    assert resumed.kind == "execute"
    assert resumed.parameters == {"block_type": "oak_log", "count": 4}
    assert resumed.maximum_cost == full.maximum_cost
    assert state["step_index"] == 0


def test_fallback_propose_skips_collect_when_declared_target_is_already_satisfied() -> None:
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow())
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal())

    decision = strategy.propose(state, observation_with({"oak_log": 9}))

    assert decision.kind == "execute"
    assert decision.capability == "craft"
    assert decision.parameters == {"recipe": "any_planks", "count": 32}
    assert state["step_index"] == 1


def test_fallback_propose_resolves_namespaced_inventory_keys_for_declared_targets() -> None:
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow())
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal())

    decision = strategy.propose(state, observation_with({"minecraft:oak_log": 6}))

    assert decision.kind == "execute"
    assert decision.parameters == {"block_type": "any_log", "count": 2}


def test_survival_workflows_declare_absolute_collection_targets() -> None:
    iron = iron_survival_workflow()
    diamond = diamond_survival_workflow()
    workflows = {workflow.target: workflow for workflow in nether_preparation_workflows()}
    dripstone, ignition, lava_supply = (
        workflows[target] for target in ("pointed_dripstone", "flint_and_steel", "lava_bucket")
    )

    assert iron.collection_targets[0] == InventoryThreshold(item="oak_log", quantity=8)
    assert iron.collection_targets[5] == InventoryThreshold(item="cobblestone", quantity=16)
    assert iron.steps[7].parameters == {"block_type": "iron_ore", "count": 3}
    assert iron.collection_targets[7] == InventoryThreshold(item="raw_iron", quantity=3)
    assert all(
        target is None
        for index, target in enumerate(iron.collection_targets)
        if index not in {0, 5, 7}
    )
    assert len(diamond.collection_targets) == len(diamond.steps)
    assert diamond.collection_targets[-1] == InventoryThreshold(item="diamond", quantity=1)
    assert len(dripstone.collection_targets) == len(dripstone.steps)
    assert dripstone.collection_targets == (
        InventoryThreshold(item="pointed_dripstone", quantity=1),
    )
    assert ignition.collection_targets == (
        InventoryThreshold(item="oak_log", quantity=2),
        None,
        InventoryThreshold(item="raw_iron", quantity=1),
        None,
        None,
        None,
    )
    assert lava_supply.collection_targets == (None,) * 4 + tuple(
        InventoryThreshold(item="lava_bucket", quantity=count) for count in range(1, 11)
    )
    assert lava_supply.steps[0].capability == "scoop_lava_bucket"
    assert all(step.capability == "harvest_lava_bucket" for step in lava_supply.steps[4:])
    assert len(lava_supply.checkpoints) == len(lava_supply.steps)


def test_fallback_accept_partial_result_requires_declared_target_progress() -> None:
    registry = WorkflowRegistry()
    registry.register(iron_survival_workflow())
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(goal())
    before = observation_with({"oak_log": 0})
    after = observation_with({"oak_log": 4})

    recovered = strategy.accept_partial_result(state, before, after)
    no_progress = strategy.accept_partial_result(state, after, after)
    other_item = strategy.accept_partial_result(
        state, after, observation_with({"oak_log": 4, "cobblestone": 3})
    )
    craft_state = {**state, "step_index": 1}
    craft_step = strategy.accept_partial_result(craft_state, before, after)
    unsupported = strategy.accept_partial_result(strategy.prepare(goal("emerald")), before, after)
    namespaced = strategy.accept_partial_result(
        strategy.prepare(goal()),
        observation_with({"minecraft:oak_log": 1}),
        observation_with({"minecraft:oak_log": 3}),
    )

    assert recovered is not None
    assert recovered["step_index"] == 0
    assert no_progress is None
    assert other_item is None
    assert craft_step is None
    assert unsupported is None
    assert namespaced is not None


def ignition_objective():
    from animetta.tools.minecraft.survival.mainline import build_nether_portal_mission

    mission = build_nether_portal_mission(mission_id="r103-replay", home=(0, 64, 0))
    return mission, next(obj for obj in mission.objectives if obj.objective_id == "ignition")


def test_r103_flint_partial_gravel_resumes_with_only_the_actual_remaining_budget() -> None:
    from animetta.tools.minecraft.voyager.budget import BudgetAccount

    registry = WorkflowRegistry()
    for workflow in nether_preparation_workflows():
        registry.register(workflow)
    mission, objective = ignition_objective()
    limit = mission.budget.model_copy(update=objective.budget.model_dump())
    strategy = MissionStrategy(live=None, learn=None, fallback=FallbackStrategy(registry=registry))
    state = strategy.prepare(objective.goal)
    state["budget_remaining"] = limit
    before = observation_with({"birch_planks": 12, "iron_ingot": 1, "cobblestone": 53})
    after = observation_with({"birch_planks": 12, "iron_ingot": 1, "cobblestone": 90, "gravel": 1})
    first = strategy.propose(state, before)
    assert first.capability == "acquire_flint"
    assert first.maximum_cost.max_blocks_changed == 48
    account = BudgetAccount(limit=limit).charge(
        BudgetUsage(max_actions=1, max_blocks_changed=48, max_travel_distance=29.128003332423816)
    )
    recovered = strategy.accept_partial_result(
        {**state, "settled_capability": "acquire_flint", "budget_remaining": account.remaining},
        before,
        after,
    )
    assert recovered is not None and recovered["strategy_state"]["step_index"] == 4
    recovered["budget_remaining"] = account.remaining
    resumed = strategy.propose(recovered, after)
    assert resumed.capability == "acquire_flint"
    assert resumed.maximum_cost.max_blocks_changed == 16
    assert resumed.maximum_cost.max_travel_distance == 64
    assert account.limit == limit and account.used.max_blocks_changed == 48
    account = account.charge(BudgetUsage(max_actions=1, max_blocks_changed=2))
    recovered = strategy.accept_result(recovered, {"outcome": "success"})
    recovered["budget_remaining"] = account.remaining
    obtained = observation_with({"birch_planks": 12, "iron_ingot": 1, "flint": 1})
    assert strategy.propose(recovered, obtained).parameters["recipe"] == "flint_and_steel"
    assert account.used.max_blocks_changed == 50 and account.limit.max_blocks_changed == 64


@pytest.mark.parametrize("namespace", ["", "minecraft:"])
def test_flint_partial_progress_rejects_same_inventory_or_unrelated_drops(namespace: str) -> None:
    registry = WorkflowRegistry()
    workflow = next(w for w in nether_preparation_workflows() if w.target == "flint_and_steel")
    registry.register(workflow)
    strategy = FallbackStrategy(registry=registry)
    state = strategy.prepare(ignition_objective()[1].goal)
    state["step_index"] = 4
    state["settled_capability"] = "acquire_flint"
    before = observation_with({f"{namespace}gravel": 1})
    assert strategy.accept_partial_result(state, before, before) is None
    assert (
        strategy.accept_partial_result(
            state, before, observation_with({f"{namespace}gravel": 1, "cobblestone": 99})
        )
        is None
    )
    assert (
        strategy.accept_partial_result(state, before, observation_with({f"{namespace}gravel": 2}))
        is not None
    )


def test_flint_continuation_stops_before_dispatch_when_work_or_followup_cannot_fit() -> None:
    from animetta.tools.minecraft.voyager.strategies.base import StrategyFailure

    registry = WorkflowRegistry()
    workflow = next(w for w in nether_preparation_workflows() if w.target == "flint_and_steel")
    registry.register(workflow)
    strategy = FallbackStrategy(registry=registry)
    for change in ({"max_blocks_changed": 0}, {"max_actions": 1}):
        state = strategy.prepare(ignition_objective()[1].goal)
        state["step_index"] = 4
        state["budget_remaining"] = budget().model_copy(update=change)
        decision = strategy.propose(state, observation_with({"iron_ingot": 1, "gravel": 1}))
        assert isinstance(decision, StrategyFailure) and decision.code == "BUDGET_EXHAUSTED"


def test_mission_accept_partial_result_only_delegates_to_selected_fallback() -> None:
    from animetta.tools.minecraft.voyager.strategies.base import ExecuteStep

    execute = ExecuteStep(
        capability="collect",
        parameters={"count": 1},
        maximum_cost=BudgetUsage(max_actions=1),
    )

    class StubStrategy:
        def __init__(self, decision) -> None:
            self.decision = decision

        def prepare(self, selected_goal):
            return {"goal": selected_goal}

        def propose(self, state, current_observation):
            del state, current_observation
            return self.decision

        def accept_result(self, state, result):
            return {**state, "result": result}

    class RecoverableFallback(StubStrategy):
        def __init__(self, recovers: bool) -> None:
            super().__init__(execute)
            self.recovers = recovers
            self.partial_calls = 0

        def accept_partial_result(self, state, before, after):
            del before, after
            self.partial_calls += 1
            return {**state, "recovered": True} if self.recovers else None

    observation = Observation.model_validate(MESSAGES["Observation"])
    fallback = RecoverableFallback(recovers=True)
    mission = MissionStrategy(live=StubStrategy(execute), learn=None, fallback=fallback)
    live_state = mission.prepare(goal())
    mission.propose(live_state, observation)

    assert live_state["selected_strategy"] == "live"
    assert mission.accept_partial_result(live_state, observation, observation) is None
    assert fallback.partial_calls == 0

    fallback_first = MissionStrategy(live=None, learn=None, fallback=fallback)
    state = fallback_first.prepare(goal())
    fallback_first.propose(state, observation)

    recovered = fallback_first.accept_partial_result(
        state, observation, observation_with({"oak_log": 2})
    )

    assert state["selected_strategy"] == "fallback"
    assert recovered is not None
    assert recovered["executed_steps"] == 1
    assert recovered["selected_strategy"] == "fallback"
    assert recovered["strategy_state"]["recovered"] is True
    assert state["executed_steps"] == 0
    assert fallback.partial_calls == 1

    declining = MissionStrategy(live=None, learn=None, fallback=RecoverableFallback(recovers=False))
    declined_state = declining.prepare(goal())
    declining.propose(declined_state, observation)

    assert (
        declining.accept_partial_result(
            declined_state, observation, observation_with({"oak_log": 2})
        )
        is None
    )
    assert declined_state["executed_steps"] == 0


def test_live_requires_exact_environment_trust_and_never_falls_back() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    program = SkillProgram.model_validate(
        {
            "name": "collect_one",
            "steps": [
                {
                    "kind": "action",
                    "step_id": "collect",
                    "capability": "collect",
                    "parameters": {"count": {"kind": "literal", "value": 1}},
                }
            ],
            "postconditions": [
                {
                    "op": "gte",
                    "left": {"kind": "observation", "path": "inventory.oak_log"},
                    "right": {"kind": "literal", "value": 1},
                }
            ],
        }
    )
    compiled = compile_skill_program(
        program,
        capabilities={
            "collect": {
                "parameters_schema": manifest.capability("collect").parameters_schema,
                "maximum_cost": BudgetUsage(max_actions=1),
            }
        },
        budget=budget(),
    )
    revision = compiled.to_revision(
        SkillDefinition(definition_id="collect", name="collect", description=""),
        source_command_id="learn-1",
    )
    environment = stable_environment_fingerprint(manifest.profile)
    trusted = SkillEnvironmentTrust.trusted(revision.revision_hash, environment)
    live = LiveStrategy(
        revisions={revision.revision_hash: revision},
        applicabilities={revision.revision_hash: applicability_for_goal(revision, goal("oak_log"))},
        trusts=[trusted],
        manifest=manifest,
    )
    decision = live.propose(
        live.prepare(goal("oak_log")), Observation.model_validate(MESSAGES["Observation"])
    )
    no_trust = LiveStrategy(
        revisions={revision.revision_hash: revision},
        applicabilities={revision.revision_hash: applicability_for_goal(revision, goal("oak_log"))},
        trusts=[],
        manifest=manifest,
    )
    failure = no_trust.propose(
        no_trust.prepare(goal("oak_log")), Observation.model_validate(MESSAGES["Observation"])
    )

    assert decision.kind == "execute"
    assert failure.kind == "failure" and failure.code == "NO_ELIGIBLE_SKILL"


def test_live_resolves_namespaced_inventory_postcondition_against_runtime_key() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    program = SkillProgram.model_validate(
        {
            "name": "collect_raw_copper",
            "steps": [
                {
                    "kind": "action",
                    "step_id": "collect",
                    "capability": "collect",
                    "parameters": {"count": {"kind": "literal", "value": 1}},
                }
            ],
            "postconditions": [
                {
                    "op": "gte",
                    "left": {
                        "kind": "observation",
                        "path": "inventory.minecraft:raw_copper",
                    },
                    "right": {"kind": "literal", "value": 5},
                }
            ],
        }
    )
    revision = compile_skill_program(
        program,
        capabilities={
            "collect": {
                "parameters_schema": manifest.capability("collect").parameters_schema,
                "maximum_cost": BudgetUsage(max_actions=1),
            }
        },
        budget=budget(),
    ).to_revision(
        SkillDefinition(definition_id="copper", name="copper", description=""),
        source_command_id="learn-copper",
    )
    environment = stable_environment_fingerprint(manifest.profile)
    copper_goal = goal("minecraft:raw_copper").model_copy(update={"quantity": 5})
    strategy = LiveStrategy(
        revisions={revision.revision_hash: revision},
        applicabilities={revision.revision_hash: applicability_for_goal(revision, copper_goal)},
        trusts=[SkillEnvironmentTrust.trusted(revision.revision_hash, environment)],
        manifest=manifest,
    )
    state = strategy.prepare(copper_goal)
    first = strategy.propose(state, Observation.model_validate(MESSAGES["Observation"]))
    state = strategy.accept_result(state, {"outcome": "success"})
    runtime_observation = Observation.model_validate(MESSAGES["Observation"]).model_copy(
        update={"inventory": {"raw_copper": 7}}
    )

    complete = strategy.propose(state, runtime_observation)

    assert first.kind == "execute"
    assert complete.kind == "complete"


def test_mission_strategy_selects_learning_only_after_live_has_no_eligible_skill() -> None:
    observation = Observation.model_validate(MESSAGES["Observation"])

    class StubStrategy:
        def __init__(self, decisions):
            self.decisions = list(decisions)

        def prepare(self, selected_goal):
            return {"goal": selected_goal}

        def propose(self, state, current_observation):
            del state, current_observation
            return self.decisions.pop(0)

        def accept_result(self, state, result):
            return {**state, "result": result}

    from animetta.tools.minecraft.voyager.strategies.base import Complete, StrategyFailure

    strategy = MissionStrategy(
        live=StubStrategy([StrategyFailure(code="NO_ELIGIBLE_SKILL", message="missing")]),
        learn=StubStrategy([Complete(output={"revision_hash": "a" * 64})]),
        fallback=None,
    )
    state = strategy.prepare(goal("oak_log"))

    result = strategy.propose(state, observation)

    assert result.kind == "complete"
    assert result.output["selected_strategy"] == "learn"
    assert state["selection_transitions"] == ("live", "learn")


def test_mission_strategy_executes_typed_combat_with_builtin_capability_first() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    observation_payload = Observation.model_validate(MESSAGES["Observation"]).model_dump(
        mode="json"
    )
    observation_payload["visible_entities"] = [
        {
            "entity_id": "entity-zombie-7",
            "entity_type": "minecraft:zombie",
            "position": {"x": 4, "y": 64, "z": 4},
            "health": 20,
        }
    ]
    observation = Observation.model_validate(observation_payload)
    combat = TypeAdapter(GoalSpec).validate_python(
        {
            "intent": "combat",
            "target": "minecraft:zombie",
            "success_predicates": [
                {
                    "kind": "entity_defeated",
                    "entity": "minecraft:zombie",
                    "quantity": 1,
                }
            ],
        }
    )
    strategy = MissionStrategy(
        builtin=BuiltinMissionStrategy(manifest=manifest),
        live=None,
        learn=None,
        fallback=None,
    )
    state = strategy.prepare(combat)

    decision = strategy.propose(state, observation)

    assert decision.kind == "execute"
    assert decision.capability == "attack"
    assert decision.parameters == {"target_entity_id": "entity-zombie-7"}
    assert state["selection_transitions"] == ("builtin",)


def test_builtin_combat_navigates_to_approved_zone_before_attacking() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    goto = manifest.capability("collect").model_copy(
        update={
            "name": "goto",
            "parameters_schema": {
                "type": "object",
                "required": ["x", "y", "z"],
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number"},
                },
                "additionalProperties": False,
            },
        }
    )
    manifest = manifest.model_copy(update={"capabilities": (*manifest.capabilities, goto)})
    observation = Observation.model_validate(MESSAGES["Observation"]).model_copy(
        update={"visible_entities": ()}
    )
    combat = TypeAdapter(GoalSpec).validate_python(
        {
            "intent": "combat",
            "target": "minecraft:skeleton",
            "success_predicates": [
                {
                    "kind": "entity_defeated",
                    "entity": "minecraft:skeleton",
                    "quantity": 1,
                }
            ],
        }
    )
    strategy = BuiltinMissionStrategy(
        manifest=manifest,
        entity_origins={"minecraft:skeleton": (0, 65, 16)},
    )
    state = strategy.prepare(combat)

    travel = strategy.propose(state, observation)
    state = strategy.accept_result(state, {"outcome": "success"})
    visible_payload = observation.model_dump(mode="json")
    visible_payload["visible_entities"] = [
        {
            "entity_id": "entity-skeleton-1",
            "entity_type": "minecraft:skeleton",
            "position": {"x": 0, "y": 65, "z": 16},
            "health": 20,
        }
    ]
    visible = Observation.model_validate(visible_payload)
    attack = strategy.propose(state, visible)
    state = strategy.accept_result(state, {"outcome": "defeated"})

    assert travel.kind == "execute"
    assert travel.capability == "goto"
    assert travel.parameters == {"x": 0, "y": 65, "z": 13}
    assert attack.kind == "execute"
    assert attack.capability == "attack"
    assert strategy.propose(state, visible).kind == "complete"


def test_builtin_starter_shelter_compiles_at_approved_origin() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    shelter = __import__(
        "animetta.tools.minecraft.blueprint", fromlist=["starter_shelter_blueprint"]
    ).starter_shelter_blueprint()
    build = TypeAdapter(GoalSpec).validate_python(
        {
            "intent": "build",
            "target": "starter shelter",
            "success_predicates": [
                {
                    "kind": "structure_matches_blueprint",
                    "blueprint_id": shelter.blueprint_id,
                    "blueprint_hash": shelter.canonical_hash,
                }
            ],
        }
    )
    strategy = BuiltinMissionStrategy(
        manifest=manifest,
        blueprint_origins={shelter.blueprint_id: (4, 65, 4)},
    )
    state = strategy.prepare(build)

    first = strategy.propose(state, Observation.model_validate(MESSAGES["Observation"]))

    assert first.kind == "execute"
    assert first.capability == "place"
    assert first.parameters["x"] == 4
    assert first.parameters["y"] == 65
    assert first.parameters["z"] == 4
    assert state["compiled_blueprint"].origin == (4, 65, 4)


def test_builtin_starter_shelter_requires_every_compiled_step_before_complete() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    shelter = __import__(
        "animetta.tools.minecraft.blueprint", fromlist=["starter_shelter_blueprint"]
    ).starter_shelter_blueprint()
    build = TypeAdapter(GoalSpec).validate_python(
        {
            "intent": "build",
            "target": shelter.blueprint_id,
            "success_predicates": [
                {
                    "kind": "structure_matches_blueprint",
                    "blueprint_id": shelter.blueprint_id,
                    "blueprint_hash": shelter.canonical_hash,
                }
            ],
        }
    )
    strategy = BuiltinMissionStrategy(
        manifest=manifest,
        blueprint_origins={shelter.blueprint_id: (4, 65, 4)},
    )
    state = strategy.prepare(build)
    observation = Observation.model_validate(MESSAGES["Observation"])
    first = strategy.propose(state, observation)
    compiled = state["compiled_blueprint"]

    assert len(compiled.steps) == 83
    assert first.kind == "execute"
    for index in range(len(compiled.steps)):
        decision = strategy.propose(state, observation)
        assert decision.kind == "execute", index
        state = strategy.accept_result(state, {"outcome": "success"})

    complete = strategy.propose(state, observation)
    assert complete.kind == "complete"
    assert complete.output["compiled_blueprints"] == (compiled,)


def test_builtin_travel_uses_typed_location_predicate_without_caller_steps() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    goto = manifest.capability("collect").model_copy(
        update={
            "name": "goto",
            "parameters_schema": {
                "type": "object",
                "required": ["x", "y", "z"],
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number"},
                },
                "additionalProperties": False,
            },
        }
    )
    manifest = manifest.model_copy(update={"capabilities": (*manifest.capabilities, goto)})
    travel = TypeAdapter(GoalSpec).validate_python(
        {
            "intent": "travel",
            "target": "unvisited frontier",
            "success_predicates": [
                {
                    "kind": "location_reached",
                    "x": 20,
                    "y": 63,
                    "z": 20,
                    "tolerance": 3,
                }
            ],
        }
    )
    strategy = BuiltinMissionStrategy(manifest=manifest)

    decision = strategy.propose(
        strategy.prepare(travel), Observation.model_validate(MESSAGES["Observation"])
    )

    assert decision.kind == "execute"
    assert decision.capability == "goto"
    assert decision.parameters == {"x": 20.0, "y": 63.0, "z": 20.0}


def test_live_interprets_branch_and_rechecks_bounded_repeat_against_fresh_observation() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    program = SkillProgram.model_validate(
        {
            "name": "conditional_collection",
            "preconditions": [
                {
                    "op": "gte",
                    "left": {"kind": "observation", "path": "health"},
                    "right": {"kind": "literal", "value": 10},
                }
            ],
            "steps": [
                {
                    "kind": "branch",
                    "step_id": "health_branch",
                    "condition": {
                        "op": "gte",
                        "left": {"kind": "observation", "path": "health"},
                        "right": {"kind": "literal", "value": 10},
                    },
                    "then_steps": [
                        {
                            "kind": "action",
                            "step_id": "healthy_collect",
                            "capability": "collect",
                            "parameters": {"count": {"kind": "literal", "value": 1}},
                        }
                    ],
                    "else_steps": [
                        {
                            "kind": "fail",
                            "step_id": "unsafe",
                            "code": "HEALTH_TOO_LOW",
                            "message": "health gate failed",
                        }
                    ],
                },
                {
                    "kind": "repeat",
                    "step_id": "collect_until_two",
                    "max_iterations": 3,
                    "condition": {
                        "op": "lt",
                        "left": {"kind": "observation", "path": "inventory.oak_log"},
                        "right": {"kind": "literal", "value": 2},
                    },
                    "steps": [
                        {
                            "kind": "action",
                            "step_id": "repeat_collect",
                            "capability": "collect",
                            "parameters": {"count": {"kind": "literal", "value": 1}},
                        }
                    ],
                },
            ],
            "postconditions": [
                {
                    "op": "gte",
                    "left": {"kind": "observation", "path": "inventory.oak_log"},
                    "right": {"kind": "literal", "value": 2},
                }
            ],
        }
    )
    compiled = compile_skill_program(
        program,
        capabilities={
            "collect": {
                "parameters_schema": manifest.capability("collect").parameters_schema,
                "maximum_cost": BudgetUsage(max_actions=1),
            }
        },
        budget=budget(),
    )
    revision = compiled.to_revision(
        SkillDefinition(definition_id="conditional", name="conditional", description=""),
        source_command_id="learn-branch",
    )
    environment = stable_environment_fingerprint(manifest.profile)
    strategy = LiveStrategy(
        revisions={revision.revision_hash: revision},
        applicabilities={revision.revision_hash: applicability_for_goal(revision, goal("oak_log"))},
        trusts=[SkillEnvironmentTrust.trusted(revision.revision_hash, environment)],
        manifest=manifest,
    )
    base = Observation.model_validate(MESSAGES["Observation"])
    first_observation = base.model_copy(update={"health": 20, "inventory": {"oak_log": 0}})
    state = strategy.prepare(goal("oak_log"))

    first = strategy.propose(state, first_observation)
    state = strategy.accept_result(state, {"outcome": "success"})
    repeated = strategy.propose(
        state, first_observation.model_copy(update={"inventory": {"oak_log": 1}})
    )
    state = strategy.accept_result(state, {"outcome": "success"})
    complete = strategy.propose(
        state, first_observation.model_copy(update={"inventory": {"oak_log": 2}})
    )

    assert first.kind == "execute" and first.parameters == {"count": 1}
    assert repeated.kind == "execute" and repeated.parameters == {"count": 1}
    assert complete.kind == "complete"

    rejected = strategy.propose(
        strategy.prepare(goal("oak_log")),
        first_observation.model_copy(update={"health": 5}),
    )
    assert rejected.kind == "failure" and rejected.code == "SKILL_PRECONDITION_FAILED"


def test_learn_strategy_bounds_frontier_attempts_and_separates_evidence_chains() -> None:
    strategy = LearnStrategy(
        resolve_frontier=lambda _goal: ("wood_collection", "crafting_table", "iron_ingot"),
        propose_node=lambda node: {
            "capability": "collect",
            "parameters": {"count": 1},
            "maximum_cost": BudgetUsage(max_actions=1),
            "node": node,
        },
        max_frontier_nodes=2,
        max_attempts=2,
    )
    state = strategy.prepare(goal())
    first = strategy.propose(state, Observation.model_validate(MESSAGES["Observation"]))
    state = strategy.accept_result(state, {"outcome": "success", "receipt_hash": "a" * 64})
    validation = strategy.propose(state, Observation.model_validate(MESSAGES["Observation"]))

    assert state["frontier"] == ("wood_collection", "crafting_table")
    assert first.kind == "execute"
    assert validation.kind == "execute"
    assert state["learning_receipts"] == ("a" * 64,)
    assert state["validation_receipts"] == ()
    assert state["phase"] == "validation"


def test_learn_compiles_candidate_ir_before_independent_validation() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    descriptor = manifest.capability("collect").maximum_cost
    strategy = LearnStrategy(
        resolve_frontier=lambda _goal: ("wood_collection",),
        propose_node=lambda node: {
            "capability": "collect",
            "parameters": {"count": 1},
            "maximum_cost": BudgetUsage(
                max_actions=descriptor.max_actions,
                max_strategy_attempts=descriptor.max_strategy_attempts,
                max_damage_taken=descriptor.max_damage_taken,
            ),
            "node": node,
        },
        max_frontier_nodes=1,
        max_attempts=2,
        manifest=manifest,
        compilation_budget=budget(),
        source_command_id="command-1",
    )
    observation = Observation.model_validate(MESSAGES["Observation"])
    state = strategy.prepare(goal())
    state = strategy.accept_result(
        state,
        {
            "outcome": "success",
            "receipt_hash": "a" * 64,
            "command_id": "command-1",
            "correlation_id": "learning-correlation",
            "start_state_hash": "1" * 64,
            "resource_instance_ref": "block:overworld:10:64:10",
        },
    )
    revision = state["candidate_revisions"][0]
    state = strategy.accept_result(
        state,
        {
            "outcome": "success",
            "receipt_hash": "b" * 64,
            "command_id": "command-1",
            "correlation_id": "validation-correlation",
            "start_state_hash": "2" * 64,
            "resource_instance_ref": "block:overworld:24:63:18",
        },
    )
    complete = strategy.propose(state, observation)

    assert revision.source_command_id == "command-1"
    assert revision.program.steps[0].kind == "action"
    assert revision.program.steps[0].maximum_cost == BudgetUsage(
        max_actions=descriptor.max_actions,
        max_strategy_attempts=descriptor.max_strategy_attempts,
        max_damage_taken=descriptor.max_damage_taken,
    )
    assert revision.static_cost == BudgetUsage(
        max_actions=descriptor.max_actions,
        max_strategy_attempts=descriptor.max_strategy_attempts,
        max_damage_taken=descriptor.max_damage_taken,
    )
    assert revision.program.postconditions[0].left.path == "inventory.iron_ingot"
    assert complete.kind == "complete"
    assert complete.output["trust_outcomes"] == ("environment_trusted",)
    assert complete.output["learning_evidence"] == ("a" * 64,)
    assert complete.output["validation_evidence"] == ("b" * 64,)


def runtime_shaped_manifest() -> RuntimeManifest:
    """Mirror the real R100 manifest: atomic admission only, caller-granted work."""

    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    return manifest.model_copy(
        update={
            "capabilities": tuple(
                capability.model_copy(
                    update={
                        "maximum_cost": BudgetVector(
                            max_actions=1,
                            max_strategy_attempts=0,
                            max_travel_distance=0.0,
                            max_blocks_changed=0,
                            max_damage_taken=0.0,
                        )
                    }
                )
                if capability.name == "collect"
                else capability
                for capability in manifest.capabilities
            )
        }
    )


def test_learned_quota_flows_from_proposal_through_compile_into_live_reuse() -> None:
    manifest = runtime_shaped_manifest()
    granted = BudgetUsage(max_actions=1, max_travel_distance=64.0, max_blocks_changed=8)
    learn = LearnStrategy(
        resolve_frontier=lambda _goal: ("wood_collection",),
        propose_node=lambda node: {
            "capability": "collect",
            "parameters": {"count": 1},
            "maximum_cost": granted,
            "node": node,
        },
        max_frontier_nodes=1,
        max_attempts=2,
        manifest=manifest,
        compilation_budget=budget(),
        source_command_id="command-granted",
    )
    observation = Observation.model_validate(MESSAGES["Observation"])
    state = learn.prepare(goal("oak_log"))

    learned = learn.propose(state, observation)
    assert learned.kind == "execute"
    assert learned.maximum_cost == granted

    state = learn.accept_result(state, {"outcome": "success", "receipt_hash": "a" * 64})
    revision = state["candidate_revisions"][0]

    assert revision.program.steps[0].maximum_cost == granted
    assert revision.static_cost == granted
    assert revision.revision_hash == revision.program.canonical_hash

    environment = stable_environment_fingerprint(manifest.profile)
    live = LiveStrategy(
        revisions={revision.revision_hash: revision},
        applicabilities={revision.revision_hash: applicability_for_goal(revision, goal("oak_log"))},
        trusts=[SkillEnvironmentTrust.trusted(revision.revision_hash, environment)],
        manifest=manifest,
    )

    reused = live.propose(live.prepare(goal("oak_log")), observation)

    assert reused.kind == "execute"
    assert reused.capability == "collect"
    assert reused.maximum_cost == granted


def test_live_step_without_explicit_maximum_cost_keeps_manifest_descriptor_cost() -> None:
    manifest = RuntimeManifest.model_validate(MESSAGES["RuntimeManifest"])
    program = SkillProgram.model_validate(
        {
            "name": "descriptor_collect",
            "steps": [
                {
                    "kind": "action",
                    "step_id": "collect",
                    "capability": "collect",
                    "parameters": {"count": {"kind": "literal", "value": 1}},
                }
            ],
            "postconditions": [
                {
                    "op": "gte",
                    "left": {"kind": "observation", "path": "inventory.oak_log"},
                    "right": {"kind": "literal", "value": 1},
                }
            ],
        }
    )
    revision = compile_skill_program(
        program,
        capabilities={
            "collect": {
                "parameters_schema": manifest.capability("collect").parameters_schema,
                "maximum_cost": BudgetUsage(max_actions=1),
            }
        },
        budget=budget(),
    ).to_revision(
        SkillDefinition(definition_id="descriptor", name="descriptor", description=""),
        source_command_id="learn-descriptor",
    )
    environment = stable_environment_fingerprint(manifest.profile)
    live = LiveStrategy(
        revisions={revision.revision_hash: revision},
        applicabilities={revision.revision_hash: applicability_for_goal(revision, goal("oak_log"))},
        trusts=[SkillEnvironmentTrust.trusted(revision.revision_hash, environment)],
        manifest=manifest,
    )

    decision = live.propose(
        live.prepare(goal("oak_log")), Observation.model_validate(MESSAGES["Observation"])
    )

    descriptor = manifest.capability("collect").maximum_cost
    assert decision.kind == "execute"
    assert decision.maximum_cost == BudgetUsage(
        max_actions=descriptor.max_actions,
        max_strategy_attempts=descriptor.max_strategy_attempts,
        max_travel_distance=descriptor.max_travel_distance,
        max_blocks_changed=descriptor.max_blocks_changed,
        max_damage_taken=descriptor.max_damage_taken,
        resource_consumption=descriptor.resource_consumption,
    )


def test_compiled_program_observes_zero_inventory_aliases_and_fresh_loop_state() -> None:
    manifest = runtime_shaped_manifest()
    program = SkillProgram.model_validate(
        {
            "name": "bounded_logs",
            "parameters": [
                {"name": "amount", "value_type": "integer", "required": False, "default": 1}
            ],
            "steps": [
                {
                    "kind": "repeat",
                    "step_id": "gather",
                    "max_iterations": 3,
                    "condition": {
                        "op": "lt",
                        "left": {"kind": "observation", "path": "inventory.minecraft:oak_log"},
                        "right": {"kind": "literal", "value": 3},
                    },
                    "steps": [
                        {
                            "kind": "action",
                            "step_id": "collect",
                            "capability": "collect",
                            "parameters": {"count": {"kind": "goal_input", "name": "amount"}},
                            "maximum_cost": {
                                "max_actions": 1,
                                "max_travel_distance": 8,
                                "max_blocks_changed": 2,
                            },
                        }
                    ],
                }
            ],
            "postconditions": [
                {
                    "op": "gte",
                    "left": {"kind": "observation", "path": "inventory.oak_log"},
                    "right": {"kind": "literal", "value": 3},
                }
            ],
        }
    )
    descriptor = manifest.capability("collect")
    compiled = compile_skill_program(
        program,
        capabilities={
            "collect": {
                "parameters_schema": descriptor.parameters_schema,
                "maximum_cost": BudgetUsage(max_actions=1),
            }
        },
        budget=budget(),
    )
    revision = compiled.to_revision(
        SkillDefinition(definition_id="logs", name="logs", description="logs"),
        source_command_id="test-program",
    )
    strategy = SkillProgramStrategy(manifest=manifest, revision=revision)
    state = strategy.prepare(goal("oak_log"))
    empty = Observation.model_validate({**MESSAGES["Observation"], "inventory": {}})
    decision = strategy.propose(state, empty)
    assert decision.kind == "execute"
    assert decision.parameters == {"count": 1}
    state = strategy.accept_result(state, {"outcome": "success"})
    aliased = empty.model_copy(update={"inventory": {"oak_log": 1, "minecraft:oak_log": 2}})
    assert strategy.propose(state, aliased).kind == "execute", (
        "aliases are maximum counts, never summed"
    )
    state = strategy.accept_result(state, {"outcome": "success"})
    complete = empty.model_copy(update={"inventory": {"minecraft:oak_log": 3}})
    assert strategy.propose(state, complete).kind == "complete"
    live = LiveStrategy(
        revisions={revision.revision_hash: revision},
        applicabilities={revision.revision_hash: applicability_for_goal(revision, goal("oak_log"))},
        trusts=[],
        manifest=manifest,
    )
    assert live.propose(live.prepare(goal("oak_log")), empty).code == "NO_ELIGIBLE_SKILL"
