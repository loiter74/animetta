"""Typed deterministic workflows adapted from the survival runner phases."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from animetta.tools.minecraft.voyager.budget import BudgetUsage
from animetta.tools.minecraft.voyager.strategies.base import ExecuteStep


class InventoryThreshold(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    item: str = Field(pattern=r"^[a-z0-9_:.-]+$")
    quantity: int = Field(gt=0)


class WorkflowCheckpointClause(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    inventory_all: tuple[InventoryThreshold, ...] = ()
    maximum_y: int | None = None

    @model_validator(mode="after")
    def require_evidence(self) -> WorkflowCheckpointClause:
        if not self.inventory_all and self.maximum_y is None:
            raise ValueError("workflow checkpoint clause requires observable evidence")
        return self


class WorkflowCheckpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    any_of: tuple[WorkflowCheckpointClause, ...] = Field(min_length=1)


class WorkflowDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    workflow_id: str
    intent: str
    target: str
    steps: tuple[ExecuteStep, ...]
    checkpoints: tuple[WorkflowCheckpoint | None, ...] = ()
    collection_targets: tuple[InventoryThreshold | None, ...] = ()
    # Opted-in targets share unspent command blocks with access/preparation work.
    shared_collection_budget_items: tuple[str, ...] = ()
    adaptive_wood: bool = False

    @model_validator(mode="after")
    def align_checkpoints(self) -> WorkflowDefinition:
        if self.checkpoints and len(self.checkpoints) != len(self.steps):
            raise ValueError("workflow checkpoints must align with steps")
        return self

    @model_validator(mode="after")
    def align_collection_targets(self) -> WorkflowDefinition:
        if self.collection_targets and len(self.collection_targets) != len(self.steps):
            raise ValueError("workflow collection targets must align with steps")
        declared = {target.item for target in self.collection_targets if target is not None}
        if set(self.shared_collection_budget_items) - declared:
            raise ValueError("shared collection budget requires a declared collection target")
        return self


def _step(
    capability: str,
    parameters: dict,
    *,
    travel: float = 0,
    blocks: int = 0,
    damage: float | None = None,
):
    # Steps that move or change blocks may absorb one enforcement-boundary
    # damage event (a fall, a scratch) without a contract violation; the
    # command-level damage budget still bounds the total across steps.
    resolved_damage = (1.0 if (travel > 0 or blocks > 0) else 0.0) if damage is None else damage
    return ExecuteStep(
        capability=capability,
        parameters=parameters,
        maximum_cost=BudgetUsage(
            max_actions=1,
            max_travel_distance=travel,
            max_blocks_changed=blocks,
            max_damage_taken=resolved_damage,
        ),
    )


def _inventory_checkpoint(*alternatives: dict[str, int]) -> WorkflowCheckpoint:
    return WorkflowCheckpoint(
        any_of=tuple(
            WorkflowCheckpointClause(
                inventory_all=tuple(
                    InventoryThreshold(item=item, quantity=quantity)
                    for item, quantity in requirement.items()
                )
            )
            for requirement in alternatives
        )
    )


def _depth_checkpoint(maximum_y: int, diamond_quantity: int = 1) -> WorkflowCheckpoint:
    return WorkflowCheckpoint(
        any_of=(
            WorkflowCheckpointClause(maximum_y=maximum_y),
            WorkflowCheckpointClause(
                inventory_all=(InventoryThreshold(item="diamond", quantity=diamond_quantity),)
            ),
        )
    )


_BOOTSTRAP_COMPLETE = _inventory_checkpoint(
    {"wooden_pickaxe": 1, "oak_planks": 7, "stick": 2},
    {"stone_pickaxe": 1},
    {"iron_pickaxe": 1},
    {"diamond": 1},
)


def _iron_progression_steps(
    iron_quantity: int = 3, *, ore_batch_size: int | None = None
) -> tuple[ExecuteStep, ...]:
    return (
        _step("collect", {"block_type": "oak_log", "count": 8}, travel=192, blocks=16),
        _step("craft", {"recipe": "oak_planks", "count": 32}),
        _step("craft", {"recipe": "crafting_table", "count": 1}),
        _step("craft", {"recipe": "stick", "count": 4}),
        _step("craft", {"recipe": "wooden_pickaxe", "count": 1}, travel=8, blocks=8),
        # Collection includes the bounded shaft preparation before gathering stone.
        _step("collect", {"block_type": "stone", "count": 16}, travel=96, blocks=96, damage=6.0),
        _step("craft", {"recipe": "stone_pickaxe", "count": 1}, travel=8, blocks=8),
        _step(
            "collect",
            {
                "block_type": "iron_ore",
                "count": iron_quantity if ore_batch_size is None else ore_batch_size,
            },
            travel=192,
            blocks=192,
            # Underground ore batches carry real fall risk: a shaft misstep
            # costs several hearts in one action, so the per-step envelope has
            # to admit one deep fall instead of stopping the mission at the
            # first scratch. The objective budget still bounds the total.
            damage=6.0,
        ),
        # Set up the stationary workstation at the ore site, after travelling.
        _step("craft", {"recipe": "furnace", "count": 1}, travel=8, blocks=8),
        _step(
            "smelt",
            {"item": "raw_iron", "fuel": "oak_planks", "count": iron_quantity},
            travel=8,
            blocks=8,
        ),
    )


def _iron_progression_collection_targets(
    iron_quantity: int = 3,
) -> tuple[InventoryThreshold | None, ...]:
    return (
        InventoryThreshold(item="oak_log", quantity=8),
        None,
        None,
        None,
        None,
        InventoryThreshold(item="cobblestone", quantity=16),
        None,
        InventoryThreshold(item="raw_iron", quantity=iron_quantity),
        None,
        None,
    )


def _iron_progression_checkpoints() -> tuple[WorkflowCheckpoint, ...]:
    return (
        *(_BOOTSTRAP_COMPLETE,) * 5,
        _inventory_checkpoint(
            {"cobblestone": 11},
            {"stone_pickaxe": 1},
            {"iron_pickaxe": 1},
            {"diamond": 1},
        ),
        _inventory_checkpoint({"stone_pickaxe": 1}, {"iron_pickaxe": 1}, {"diamond": 1}),
        _inventory_checkpoint({"raw_iron": 3}, {"iron_ingot": 3}, {"iron_pickaxe": 1}),
        _inventory_checkpoint({"furnace": 1}, {"iron_ingot": 3}, {"iron_pickaxe": 1}),
        _inventory_checkpoint({"iron_ingot": 3}, {"iron_pickaxe": 1}),
    )


def _bounded_diamond_descent() -> tuple[ExecuteStep, ...]:
    return tuple(
        _step(
            "mine_shaft",
            {"target_y": target_y, "minimum_cobblestone": 0},
            travel=24,
            blocks=24,
        )
        for target_y in range(56, -49, -8)
    ) + (
        _step(
            "mine_shaft",
            {"target_y": -54, "minimum_cobblestone": 0},
            travel=24,
            blocks=18,
        ),
    )


def _bounded_diamond_descent_checkpoints(
    diamond_quantity: int = 1,
) -> tuple[WorkflowCheckpoint, ...]:
    return tuple(
        _depth_checkpoint(target_y, diamond_quantity) for target_y in range(56, -49, -8)
    ) + (_depth_checkpoint(-54, diamond_quantity),)


def iron_survival_workflow() -> WorkflowDefinition:
    """The existing wood-to-iron sequence expressed as bounded typed steps."""

    return WorkflowDefinition(
        workflow_id="survival:iron",
        adaptive_wood=True,
        intent="acquire",
        target="iron_ingot",
        steps=_iron_progression_steps(),
        collection_targets=_iron_progression_collection_targets(),
        checkpoints=_iron_progression_checkpoints(),
    )


def diamond_survival_workflow(diamond_quantity: int = 1) -> WorkflowDefinition:
    """Bounded typed actions through the requested diamond stock."""

    descent = _bounded_diamond_descent()
    return WorkflowDefinition(
        workflow_id="survival:diamond",
        shared_collection_budget_items=("diamond",),
        adaptive_wood=True,
        intent="acquire",
        target="diamond",
        steps=(
            *_iron_progression_steps(),
            _step("craft", {"recipe": "stick", "count": 4}),
            _step("craft", {"recipe": "iron_pickaxe", "count": 1}),
            *descent,
            _step(
                "collect",
                {"block_type": "diamond_ore", "count": diamond_quantity},
                travel=256 if diamond_quantity > 1 else 128,
                blocks=diamond_quantity,
            ),
        ),
        collection_targets=(
            *_iron_progression_collection_targets(),
            None,
            None,
            *((None,) * len(descent)),
            InventoryThreshold(item="diamond", quantity=diamond_quantity),
        ),
        checkpoints=(
            *_iron_progression_checkpoints(),
            _inventory_checkpoint({"stick": 2}, {"iron_pickaxe": 1}, {"diamond": 1}),
            _inventory_checkpoint({"iron_pickaxe": 1}, {"diamond": 1}),
            *_bounded_diamond_descent_checkpoints(diamond_quantity),
            _inventory_checkpoint({"diamond": diamond_quantity}),
        ),
    )


def nether_preparation_workflows() -> tuple[WorkflowDefinition, ...]:
    """Extend the survival chain with the pure-casting portal stages."""
    lava_bucket_supply = 10
    lava_scoops = 4
    ignition = _inventory_checkpoint({"flint_and_steel": 1})
    return (
        WorkflowDefinition(
            workflow_id="survival:nether-iron-kit",
            adaptive_wood=True,
            intent="acquire",
            target="nether_iron_kit",
            steps=_iron_progression_steps(44, ore_batch_size=1),
            collection_targets=_iron_progression_collection_targets(44),
            checkpoints=(
                *_iron_progression_checkpoints()[:7],
                _inventory_checkpoint({"raw_iron": 44}, {"iron_ingot": 44}),
                _inventory_checkpoint({"furnace": 1}, {"iron_ingot": 44}),
                _inventory_checkpoint({"iron_ingot": 44}),
            ),
        ),
        WorkflowDefinition(
            workflow_id="survival:iron-pickaxe",
            intent="craft",
            target="iron_pickaxe",
            steps=(
                _step("craft", {"recipe": "stick", "count": 4}),
                # The pickaxe needs a 3x3 grid: when no crafting table is
                # within reach (the bot often stands far from the iron-kit
                # workstation after coal mining), the runtime places one
                # from inventory — which needs a small placement budget.
                _step(
                    "craft", {"recipe": "iron_pickaxe", "count": 1}, travel=8, blocks=8, damage=0.0
                ),
            ),
            checkpoints=(
                _inventory_checkpoint({"stick": 2}, {"iron_pickaxe": 1}),
                _inventory_checkpoint({"iron_pickaxe": 1}),
            ),
        ),
        WorkflowDefinition(
            workflow_id="survival:water-bucket",
            intent="acquire",
            target="water_bucket",
            steps=(
                _step("craft", {"recipe": "bucket", "count": 1}, travel=8, blocks=8),
                _step("fill_water_bucket", {}, travel=120, blocks=1),
            ),
            checkpoints=(
                _inventory_checkpoint({"bucket": 1}, {"water_bucket": 1}),
                _inventory_checkpoint({"water_bucket": 1}),
            ),
        ),
        WorkflowDefinition(
            workflow_id="survival:cauldron",
            intent="craft",
            target="cauldron",
            # A 3x3 recipe: the runtime may need to place a crafting table
            # from inventory near the bot, so the step carries a placement
            # budget (the objective stays a zero-damage pure craft).
            steps=(
                _step("craft", {"recipe": "cauldron", "count": 1}, travel=8, blocks=8, damage=0.0),
            ),
            checkpoints=(_inventory_checkpoint({"cauldron": 1}),),
        ),
        WorkflowDefinition(
            workflow_id="survival:dripstone",
            intent="acquire",
            target="pointed_dripstone",
            steps=(
                _step(
                    # Dripstone caves sit near y=40 and the nearest cluster
                    # measured ~70 blocks away: the step must cover the
                    # whole shaft plus the approach tunnel.
                    "collect",
                    {"block_type": "pointed_dripstone", "count": 1},
                    travel=320,
                    blocks=320,
                ),
            ),
            collection_targets=(InventoryThreshold(item="pointed_dripstone", quantity=1),),
            checkpoints=(_inventory_checkpoint({"pointed_dripstone": 1}),),
        ),
        WorkflowDefinition(
            workflow_id="survival:portal-mold",
            intent="acquire",
            target="dirt",
            steps=(_step("collect", {"block_type": "dirt", "count": 32}, travel=192, blocks=40),),
            collection_targets=(InventoryThreshold(item="dirt", quantity=32),),
            checkpoints=(_inventory_checkpoint({"dirt": 32}),),
        ),
        WorkflowDefinition(
            workflow_id="survival:deepslate",
            intent="acquire",
            target="cobbled_deepslate",
            steps=(
                _step(
                    "collect",
                    {"block_type": "cobbled_deepslate", "count": 4},
                    travel=256,
                    # Deepslate only generates below y=0: a full descent
                    # shaft from the surface plus the four target blocks.
                    blocks=96,
                ),
            ),
            collection_targets=(InventoryThreshold(item="cobbled_deepslate", quantity=4),),
            checkpoints=(_inventory_checkpoint({"cobbled_deepslate": 4}),),
        ),
        WorkflowDefinition(
            workflow_id="survival:bucket-stock",
            intent="craft",
            target="bucket",
            # Same 3x3 crafting-table provisioning as the other table
            # recipes; a pure craft objective stays zero-damage. Batching
            # into 3/3/4 lets the persistent inventory accumulate across
            # missions: attrition (deaths lost ingots in r17/r25) can leave
            # fewer than the 30 ingots a full 10-bucket craft needs, and a
            # single count=10 call then dies on CRAFT_OUTPUT_UNCONFIRMED
            # with nothing banked. Each batch crafts as many buckets as the
            # remaining ingots allow, and the matching checkpoint skips
            # batches already satisfied.
            steps=(
                _step("craft", {"recipe": "bucket", "count": 3}, travel=8, blocks=8, damage=0.0),
                _step("craft", {"recipe": "bucket", "count": 3}, travel=8, blocks=8, damage=0.0),
                _step("craft", {"recipe": "bucket", "count": 4}, travel=8, blocks=8, damage=0.0),
            ),
            checkpoints=(
                _inventory_checkpoint({"bucket": 3}),
                _inventory_checkpoint({"bucket": 6}),
                _inventory_checkpoint({"bucket": 10}),
            ),
        ),
        WorkflowDefinition(
            workflow_id="survival:lava-bucket-supply",
            intent="acquire",
            target="lava_bucket",
            steps=(
                # Hybrid acquisition: the four scoops are an exploration phase
                # that always runs (each scout no-ops gracefully when no
                # natural lava is reachable) and tops up however many buckets
                # it can. The drip-farm harvests below carry the checkpoint
                # ladder, so settled buckets skip the matching harvest steps
                # on mission retries instead of replaying earlier scoops.
                *tuple(
                    _step("scoop_lava_bucket", {}, travel=192, blocks=1) for _ in range(lava_scoops)
                ),
            )
            + tuple(_step("harvest_lava_bucket", {}, travel=64, blocks=1) for _ in range(10)),
            collection_targets=(None,) * lava_scoops
            + tuple(
                InventoryThreshold(item="lava_bucket", quantity=count)
                for count in range(1, lava_bucket_supply + 1)
            ),
            checkpoints=(None,) * lava_scoops
            + tuple(
                _inventory_checkpoint({"lava_bucket": count})
                for count in range(1, lava_bucket_supply + 1)
            ),
        ),
        WorkflowDefinition(
            workflow_id="survival:ignition",
            shared_collection_budget_items=("oak_log", "raw_iron"),
            adaptive_wood=True,
            intent="craft",
            target="flint_and_steel",
            steps=(
                _step("collect", {"block_type": "oak_log", "count": 2}, travel=64, blocks=2),
                _step("craft", {"recipe": "oak_planks", "count": 8}),
                _step("collect", {"block_type": "iron_ore", "count": 1}, travel=64, blocks=1),
                _step(
                    "smelt",
                    {"item": "raw_iron", "fuel": "oak_planks", "count": 1},
                    travel=8,
                    blocks=8,
                ),
                _step("acquire_flint", {"max_attempts": 16}, travel=64, blocks=48),
                _step("craft", {"recipe": "flint_and_steel", "count": 1}),
            ),
            collection_targets=(
                InventoryThreshold(item="oak_log", quantity=2),
                None,
                InventoryThreshold(item="raw_iron", quantity=1),
                None,
                None,
                None,
            ),
            checkpoints=tuple(
                WorkflowCheckpoint(any_of=(*checkpoint.any_of, *ignition.any_of))
                for checkpoint in (
                    _inventory_checkpoint({"oak_planks": 3}, {"iron_ingot": 1}),
                    _inventory_checkpoint({"oak_planks": 3}, {"iron_ingot": 1}),
                    _inventory_checkpoint({"raw_iron": 1}, {"iron_ingot": 1}),
                    _inventory_checkpoint({"iron_ingot": 1}),
                    _inventory_checkpoint({"flint": 1}),
                    ignition,
                )
            ),
        ),
    )
