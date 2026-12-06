import { withTimeout } from './actionDeadline.js';
export { blockMutation as collectionResourceMutation, withActionEvidence as withCollectionEvidence } from './runtime/actionEvidence.js';
import { operationWait } from './runtime/operationScope.js';
import { getResourceDefinition, isUndergroundCategory } from './resources/registry.js';
import Vec3 from 'vec3';
import pathfinderPkg from 'mineflayer-pathfinder';
import { findHostileThreat } from './survivalThreats.js';
import { isFullCubeReference } from './placement.js';

const SOFT_LOCATOR_FAILURES = new Set(['RESOURCE_NOT_FOUND', 'SEARCH_TIMEOUT']);
const MOVEMENT_CONTROLS = ['forward', 'back', 'left', 'right', 'jump', 'sprint', 'sneak'];
const POSITION_EPSILON = 0.02;
const COLLECTION_REACH = 4.5;
const FLUID_HAZARDS = new Set(['water', 'flowing_water', 'lava', 'flowing_lava']);
const LAVA_BLOCK_NAMES = new Set(['lava', 'flowing_lava']);
const FALLING_BLOCK_NAMES = new Set(['sand', 'red_sand', 'gravel']);
const NEIGHBOR_OFFSETS = Object.freeze([
  [1, 0, 0],
  [-1, 0, 0],
  [0, 0, 1],
  [0, 0, -1],
  [0, 1, 0],
  [0, -1, 0],
]);

export function isLavaBlock(block) {
  return LAVA_BLOCK_NAMES.has(block?.name);
}

export function isWaterBlock(block) {
  return block?.name === 'water' || block?.name === 'flowing_water';
}

function isAnchoredLeafSupport(block) {
  if (!block?.name?.endsWith('_leaves') || block.boundingBox !== 'block') return false;
  const properties = block.getProperties?.() || {};
  return properties.persistent === true || properties.persistent === 'true'
    || (Number(properties.distance) >= 1 && Number(properties.distance) <= 6);
}

function canLowerSolidFooting(bot, block) {
  const support = bot.blockAt(offsetPosition(block.position, 0, -1, 0));
  // The SDK waits for onGround before executing a dig. Keep this planning
  // proof geometric so a transient falling tick cannot erase a valid route.
  if (block.name?.endsWith('_leaves')
    || !isFullCubeReference(block) || !isFullCubeReference(support)
    || support.name?.endsWith('_leaves') || FALLING_BLOCK_NAMES.has(support.name)
    || support.name?.endsWith('_concrete_powder')
    || ['magma_block', 'suspicious_sand', 'suspicious_gravel'].includes(support.name)) return false;
  return collectionDigSafety(bot, block).safe;
}

export function configureDryNavigation(movements, bot, { allowSurfaceSwimming = false, retreatPolicy = null } = {}) {
  // The SDK compares the supporting floor, one cell below the actual landing.
  movements.maxDropDown = 2;
  movements.allowParkour = false;
  movements.allowSprinting = false;
  const origin = bot.entity?.position ? flooredPosition(bot.entity.position) : null;
  const canopyHeight = origin && isAnchoredLeafSupport(bot.blockAt(offsetPosition(origin, 0, -1, 0)))
    ? origin.y : null;
  if (canopyHeight !== null) {
    // Keep leaf footing intact. A solid footing may be lowered only onto one
    // already known full stable block; never infer an open shaft is safe.
    movements.allow1by1towers = false;
    movements.exclusionAreasBreak.push(block => {
      const feet = flooredPosition(bot.entity.position);
      return block.position.x === feet.x && block.position.z === feet.z
        && block.position.y === feet.y - 1 && !canLowerSolidFooting(bot, block) ? Infinity : 0;
    });
    const getMoveDown = movements.getMoveDown.bind(movements);
    movements.getMoveDown = (node, neighbors) => {
      if (bot.blockAt(new Vec3(node.x, node.y - 1, node.z))?.name?.endsWith('_leaves')) return;
      getMoveDown(node, neighbors);
    };
  }
  const stepCost = node => {
    const position = node.position ?? node;
    const feet = new Vec3(position.x, position.y, position.z);
    const body = bot.blockAt(feet);
    const head = bot.blockAt(feet.offset(0, 1, 0));
    const support = bot.blockAt(feet.offset(0, -1, 0));
    if (findHostileThreat(bot, feet.offset(0.5, 0, 0.5))
      && !retreatPolicy?.permitsMove(bot.entity.position, feet.offset(0.5, 0, 0.5))) return Infinity;
    if (support?.name?.endsWith('_leaves') && (canopyHeight === null
      || !isAnchoredLeafSupport(support))) return Infinity;
    if (isLavaBlock(body) || isLavaBlock(head) || isWaterBlock(head)) return Infinity;
    if (!allowSurfaceSwimming && isWaterBlock(body)
      && bot.blockAt(feet.offset(0, -1, 0))?.boundingBox !== 'block') return Infinity;
    return 0;
  };
  movements.exclusionAreasStep.push(stepCost);
  if (retreatPolicy) {
    movements.canDig = false;
    movements.allow1by1towers = false;
  }
  // Native downward moves do not apply exclusionStep to their landing block.
  const getLandingBlock = movements.getLandingBlock.bind(movements);
  movements.getLandingBlock = (node, direction) => {
    const landing = getLandingBlock(node, direction);
    if (!landing || node.y - landing.position.y > 1
      || movements.exclusionStep(landing) >= 100) return null;
    return landing;
  };
  // Diagonal descent checks safeOrBreak at the upper cell, not the actual
  // landing. Apply every standing policy after all native move generators.
  const getNeighbors = movements.getNeighbors.bind(movements);
  movements.getNeighbors = node => getNeighbors(node).filter(move => {
    // canDig and allow1by1towers do not disable the SDK's bridge placement.
    // Every retreat edge must obey the runtime's no-world-mutation contract.
    if (retreatPolicy && (move.toBreak?.length || move.toPlace?.length)) return false;
    const feet = new Vec3(Math.floor(move.x), move.y, Math.floor(move.z));
    const landing = bot.blockAt(feet);
    if (!landing || node.y - move.y > 1 || movements.exclusionStep(landing) >= 100) return false;
    if (canopyHeight !== null && move.y > canopyHeight
      && bot.blockAt(feet.offset(0, -1, 0))?.name?.endsWith('_leaves')) return false;
    return !retreatPolicy || retreatPolicy.permitsMove(
      new Vec3(Math.floor(node.x) + 0.5, node.y, Math.floor(node.z) + 0.5), feet.offset(0.5, 0, 0.5),
    );
  });
  return movements;
}

export function restrictNavigationHeight(movements, minimumY) {
  movements.exclusionAreasStep.push(node => (node.position ?? node).y < minimumY ? Infinity : 0);
}

export function isAirLikeForStanding(block) {
  return Boolean(block) && (block.name === 'air' || (
    block.boundingBox === 'empty'
    && !FLUID_HAZARDS.has(block.name)
  ));
}

function offsetPosition(position, dx, dy, dz) {
  if (typeof position?.offset === 'function') return position.offset(dx, dy, dz);
  return {
    x: Number(position.x) + dx,
    y: Number(position.y) + dy,
    z: Number(position.z) + dz,
  };
}

function flooredPosition(position) {
  if (typeof position?.floored === 'function') return position.floored();
  return {
    x: Math.floor(Number(position.x)),
    y: Math.floor(Number(position.y)),
    z: Math.floor(Number(position.z)),
  };
}

function positionDistance(left, right) {
  if (!left || !right) return Number.POSITIVE_INFINITY;
  if (typeof left.distanceTo === 'function') return left.distanceTo(right);
  return Math.hypot(
    Number(left.x) - Number(right.x),
    Number(left.y) - Number(right.y),
    Number(left.z) - Number(right.z),
  );
}

// Standing requires solid support and clear headroom; grounded shallow water
// is permitted, while lava and unknown cells are rejected.
export function isSafeStandingPosition(bot, feetPosition) {
  if (typeof bot?.blockAt !== 'function' || !feetPosition) return false;
  const support = bot.blockAt(offsetPosition(feetPosition, 0, -1, 0));
  if (!support || support.boundingBox !== 'block') return false;
  return (isAirLikeForStanding(bot.blockAt(feetPosition)) || isWaterBlock(bot.blockAt(feetPosition)))
    && isAirLikeForStanding(bot.blockAt(offsetPosition(feetPosition, 0, 1, 0)));
}

export function nearestSafeStandingPosition(
  bot,
  {
    origin,
    maxRadius = 4,
    upRange = 2,
    downRange = 4,
    nearestTo = null,
    minimumY = Number.NEGATIVE_INFINITY,
  } = {},
) {
  if (typeof bot?.blockAt !== 'function' || !origin) return null;
  const reference = nearestTo ?? bot.entity?.position ?? origin;
  const base = flooredPosition(origin);
  const candidates = [];
  for (let dx = -maxRadius; dx <= maxRadius; dx++) {
    for (let dz = -maxRadius; dz <= maxRadius; dz++) {
      for (let dy = upRange; dy >= -downRange; dy--) {
        const feetPosition = offsetPosition(base, dx, dy, dz);
        if (feetPosition.y < minimumY) continue;
        if (!isSafeStandingPosition(bot, feetPosition)) continue;
        candidates.push({
          position: feetPosition,
          distance: positionDistance(reference, feetPosition),
        });
      }
    }
  }
  candidates.sort((left, right) => left.distance - right.distance);
  return candidates[0]?.position ?? null;
}

// Settlement accepts grounded shallow water only with solid support and an
// air-like head cell; lava or a submerged head remains a hazard.
export function isCollectionSettleHazard(bot) {
  const entity = bot?.entity;
  const position = entity?.position;
  if (!position || typeof bot.blockAt !== 'function') return false;
  const feetPosition = typeof position.floored === 'function' ? position.floored() : position;
  const feet = bot.blockAt(feetPosition);
  const head = bot.blockAt(offsetPosition(feetPosition, 0, 1, 0));
  if (isLavaBlock(feet) || isLavaBlock(head)) return true;
  if (isWaterBlock(head)) return true;
  if (!isWaterBlock(feet)) return false;
  if (entity.onGround === false) return true;
  const support = bot.blockAt(offsetPosition(feetPosition, 0, -1, 0));
  return !support || support.boundingBox !== 'block';
}

export function isCollectionFluidHazard(bot) {
  const position = bot.entity?.position;
  if (!position || typeof bot.blockAt !== 'function') return false;
  const feetPosition = typeof position.floored === 'function' ? position.floored() : position;
  const feet = bot.blockAt(feetPosition);
  let head = null;
  if (typeof feetPosition.offset === 'function') {
    head = bot.blockAt(feetPosition.offset(0, 1, 0));
  }
  return FLUID_HAZARDS.has(feet?.name) || FLUID_HAZARDS.has(head?.name);
}

export function stopCollectionMovement(bot) {
  try { bot.pathfinder?.stop?.(); } catch {}
  for (const control of MOVEMENT_CONTROLS) {
    try { bot.setControlState?.(control, false); } catch {}
  }
}

function positionsMatch(left, right) {
  if (!left || !right) return false;
  return ['x', 'y', 'z'].every((axis) => (
    Number.isFinite(left[axis])
    && Number.isFinite(right[axis])
    && Math.abs(left[axis] - right[axis]) <= POSITION_EPSILON
  ));
}

function movementIsSettled(bot, entity) {
  if (!entity || entity.onGround === false || isCollectionSettleHazard(bot)) return false;
  const velocity = entity.velocity || {};
  const x = Number(velocity.x);
  const y = Number(velocity.y);
  const z = Number(velocity.z);
  return (
    (!Number.isFinite(x) || Math.abs(x) <= 0.02)
    && (!Number.isFinite(y) || (y >= -0.09 && y <= 0.01))
    && (!Number.isFinite(z) || Math.abs(z) <= 0.02)
  );
}

export async function waitForCollectionMovementToSettle(bot, {
  timeoutMs = 10_000,
  pollMs = 100,
  stableSamples = 3,
  nowMs = () => Date.now(),
  waitMs = operationWait,
} = {}) {
  stopCollectionMovement(bot);
  const deadline = nowMs() + timeoutMs;
  let previousPosition = null;
  let stableStreak = 0;

  while (true) {
    const entity = bot.entity;
    const position = entity?.position;
    if (movementIsSettled(bot, entity)) {
      stableStreak = positionsMatch(previousPosition, position) ? stableStreak + 1 : 1;
    } else {
      stableStreak = 0;
    }
    previousPosition = position
      ? { x: Number(position.x), y: Number(position.y), z: Number(position.z) }
      : null;
    if (stableStreak >= stableSamples) return true;
    if (nowMs() >= deadline) return false;
    await waitMs(pollMs);
  }
}

export function collectionBlockKey(block) {
  const { x, y, z } = block.position;
  return `${x},${y},${z}`;
}

function* collectionViewHits(bot, block, eye) {
  const center = block.position.offset(0.5, 0.5, 0.5);
  for (const axis of ['y', 'x', 'z']) {
    const delta = eye[axis] - center[axis];
    if (Math.abs(delta) <= 0.5) continue;
    const face = center.clone();
    face[axis] += Math.sign(delta) * 0.5;
    const direction = face.minus(eye);
    const distance = direction.norm();
    if (distance > COLLECTION_REACH) continue;
    const hit = bot.world.raycast(eye, direction.scaled(1 / distance), COLLECTION_REACH);
    if (hit) yield hit;
  }
}

export function collectionApproachGoal(bot, block) {
  const entityHeight = bot.entity?.eyeHeight || 1.62;
  const goal = new pathfinderPkg.goals.GoalLookAtBlock(block.position, bot.world, {
    reach: COLLECTION_REACH, entityHeight,
  });
  // SDK 2.4.5 selects faces using the cell corner but casts from its center,
  // omitting the east/south face beside a covered block. Use the same eye
  // origin for face selection and the ordinary survival-distance raycast.
  goal.isEnd = node => {
    const eye = node.offset(0.5, entityHeight, 0.5);
    for (const hit of collectionViewHits(bot, block, eye)) {
      if (hit.position.equals(block.position)) return true;
    }
    return false;
  };
  return goal;
}

export function isSurfaceWood(name) {
  return Boolean(name?.endsWith('_log') || name?.endsWith('_wood'));
}

function isDryCollectionLeaf(block) {
  const wet = block?.getProperties?.()?.waterlogged;
  return Boolean(block?.name?.endsWith('_leaves')) && (wet === false || wet === 'false');
}

function leafChangeUsage(context, reservedBlocks) {
  const limit = context.budget?.max_blocks_changed;
  const used = context.readBlockChanges?.();
  return Number.isSafeInteger(limit) && Number.isSafeInteger(used) && used >= 0
    && Number.isSafeInteger(reservedBlocks) && reservedBlocks >= 0 && limit - used > reservedBlocks
    ? used : null;
}

function visibleCollectionLeaf(bot, hits, preferred = null) {
  const footing = bot.entity.position.floored().offset(0, -1, 0);
  const safe = block => isDryCollectionLeaf(block) && !block.position.equals(footing)
    && collectionDigSafety(bot, block).safe;
  if (preferred && hits.some(hit => hit.position.equals(preferred.position)) && safe(preferred)) return preferred;
  return hits.map(hit => bot.blockAt(hit.position)).find(safe);
}

async function digVisibleCollectionLeaf(bot, leaf, context, reservedBlocks, timeoutMs) {
  const used = leafChangeUsage(context, reservedBlocks);
  if (bot.entity.onGround !== true || used === null || !leaf) return false;
  context.signal?.throwIfAborted();
  context.operation_scope?.checkpoint();
  await digCollectionBlock(bot, leaf, timeoutMs);
  context.signal?.throwIfAborted();
  context.operation_scope?.checkpoint();
  const after = bot.blockAt(leaf.position);
  return Boolean(after) && after.type !== leaf.type && context.readBlockChanges() > used;
}

export async function clearWoodView(bot, block, context, remainingLogs) {
  if (!isSurfaceWood(block.name) || typeof bot.world?.raycast !== 'function') return false;
  while (true) {
    context.signal?.throwIfAborted();
    context.operation_scope?.checkpoint();
    const eye = bot.entity.position.offset(0, bot.entity.eyeHeight || 1.62, 0);
    const hits = [...collectionViewHits(bot, block, eye)];
    if (hits.some(hit => hit.position.equals(block.position))) return true;
    if (!Number.isSafeInteger(remainingLogs) || remainingLogs < 1
      || !await digVisibleCollectionLeaf(bot, visibleCollectionLeaf(bot, hits), context, remainingLogs)) return false;
  }
}

export function configureCollectionNavigation(movements, blockNames) {
  // Reaching a visible wood face must not excavate the surrounding canopy or
  // incidentally cut other logs whose falling drops cannot yet be collected.
  if (blockNames.length && blockNames.every(isSurfaceWood)) {
    movements.canDig = false;
  }
  return movements;
}

export function configurePickupNavigation(movements, bot) {
  configureDryNavigation(movements, bot);
  movements.canDig = true;
  movements.allow1by1towers = false;
  movements.exclusionAreasBreak.push(block => {
    if (!block.name?.endsWith('_leaves')) return Infinity;
    const feet = flooredPosition(bot.entity.position);
    return block.position.x === feet.x && block.position.z === feet.z
      && block.position.y === feet.y - 1 ? Infinity : 0;
  });
  return movements;
}

export function collectionExcavationGoal(block) {
  // Surface wood is harvested from visible reach, without climbing to touch it.
  if (isSurfaceWood(block.name)) return null;
  const { x, y, z } = block.position;
  // A dripstone spike is collision-empty, so its own cell is a valid stand
  // target: the dig-through route excavates the surrounding stone en route.
  return new pathfinderPkg.goals.GoalGetToBlock(x, y, z);
}

// Dripstone harvest geometry. A standing spike or stalagmite is dug in place;
// a hanging column is retargeted to its ceiling anchor, because breaking the
// anchor drops the whole column while mining a free tip leaves the rest
// suspended out of reach. Anchors are capped by the known world height.
export function resolveDripstoneHarvest(bot, block) {
  if (block?.name !== 'pointed_dripstone' || typeof bot?.blockAt !== 'function') return null;
  const ceiling = (bot.game?.minY ?? -64) + (bot.game?.height ?? 384);
  if (bot.blockAt(offsetPosition(block.position, 0, 1, 0))?.name === 'pointed_dripstone') {
    let anchor = block;
    for (let i = 1; i < 16 && anchor.position.y + 1 < ceiling; i++) {
      const above = bot.blockAt(offsetPosition(anchor.position, 0, 1, 0));
      if (above?.name !== 'pointed_dripstone') break;
      anchor = above;
    }
    return { target: anchor, mode: 'stalactite_anchor' };
  }
  let base = block;
  for (let i = 1; i < 16; i++) {
    const below = bot.blockAt(offsetPosition(base.position, 0, -1, 0));
    if (below?.name !== 'pointed_dripstone') break;
    base = below;
  }
  return { target: base, mode: 'stalagmite' };
}


export function createCollectionBlockMatcher(blockId, excludedKeys = new Set(), eligible = () => true) {
  const blockIds = blockId instanceof Set
    ? blockId
    : new Set(Array.isArray(blockId) ? blockId : [blockId]);
  return (block) => (
    blockIds.has(block?.type) &&
    (!block.position || (!excludedKeys.has(collectionBlockKey(block)) && eligible(block)))
  );
}

export function findCollectionTarget(bot, blockId, maxDistance, excludedKeys = new Set(), eligible = () => true) {
  const options = {
    matching: createCollectionBlockMatcher(blockId, excludedKeys, eligible),
    maxDistance,
  };
  const target = bot.findBlock(options);
  if (!target?.name?.endsWith('_ore') || !target.position || !bot.entity?.position) return target;
  const origin = flooredPosition(bot.entity.position);
  const squaredDistance = position => ['x', 'y', 'z'].reduce((sum, axis) => (
    sum + (position[axis] - origin[axis]) ** 2
  ), 0);
  const distance = squaredDistance(target.position);
  if (!Number.isSafeInteger(distance) || distance <= 1 || distance > maxDistance ** 2) return target;
  // Native count=1 stops after a section layer, which need not contain the
  // closest ore. Integer cell distances let one strictly smaller search check
  // nearer sections without widening the radius or changing the result count.
  const closer = bot.findBlock({ ...options, maxDistance: Math.sqrt(distance - 1) });
  return closer?.position && squaredDistance(closer.position) < distance ? closer : target;
}

export function isCollectionBlockStillPresent(bot, block) {
  const current = bot.blockAt(block.position);
  return current?.type === block.type;
}

export function hasCollectionApproachProgress(bot, block, previousDistance, error) {
  if (isSurfaceWood(block.name) || error?.code !== 'ACTION_DEADLINE_EXPIRED') return false;
  return previousDistance - bot.entity.position.distanceTo(block.position) > POSITION_EPSILON
    && isCollectionBlockStillPresent(bot, block);
}

export function isRecoverableCollectionDigError(error) {
  return (
    error?.code === 'COLLECT_FAILED' ||
    String(error?.message || '').includes('Digging aborted')
  );
}

export function shouldRetryStructuredResourceSearch(resourceName, error) {
  if (!SOFT_LOCATOR_FAILURES.has(error?.code)) return false;
  try {
    return isUndergroundCategory(getResourceDefinition(resourceName).category);
  } catch {
    return false;
  }
}

export function getUndergroundCollectionPreparation(resourceName, count, observedTargetY = null) {
  try {
    const definition = getResourceDefinition(resourceName);
    const targetY = Number.isFinite(observedTargetY)
      ? Math.floor(observedTargetY) + 2 : definition.targetY ?? null;
    if (!isUndergroundCategory(definition.category) || !Number.isFinite(targetY)) {
      return null;
    }
    return {
      targetY,
      minimumCobblestone: definition.drops.includes('cobblestone')
        ? Math.max(0, Number(count) || 0)
        : 0,
    };
  } catch {
    return null;
  }
}

export function shouldPrepareUndergroundCollection(
  resourceName,
  count,
  currentY,
  hasNearbyTarget,
  observedTargetY = null,
) {
  if (hasNearbyTarget) return null;
  const preparation = getUndergroundCollectionPreparation(resourceName, count, observedTargetY);
  if (!preparation || Math.floor(currentY) <= preparation.targetY) return null;
  return preparation;
}

export function collectionDigTimeoutMs(bot, block) {
  const duration = bot.digTime?.(block);
  return Number.isFinite(duration)
    ? Math.min(120_000, Math.max(10_000, Math.ceil(duration * 1.5 + 2_000)))
    : 10_000;
}

export function blockHasWaterNeighbor(bot, position) {
  if (typeof bot?.blockAt !== 'function' || !position) return false;
  return NEIGHBOR_OFFSETS.some(([dx, dy, dz]) => (
    isWaterBlock(bot.blockAt(offsetPosition(position, dx, dy, dz)))
  ));
}

// Obsidian digs are refused when the target is the bot's own support block, or
// when adjacent/underlying lava has no verified water contact that would cool
// the exposed flow. Holding a bucket alone never authorizes the dig.
export function obsidianDigSafety(bot, block) {
  const target = block?.position;
  if (!target) return { safe: false, reason_code: 'TARGET_NOT_OBSERVED' };
  const entityPosition = bot?.entity?.position;
  if (entityPosition) {
    const feet = {
      x: Math.floor(Number(entityPosition.x)),
      y: Math.floor(Number(entityPosition.y)),
      z: Math.floor(Number(entityPosition.z)),
    };
    if (feet.x === target.x && feet.z === target.z && target.y === feet.y - 1) {
      return { safe: false, reason_code: 'SUPPORT_BLOCK_UNDER_FEET' };
    }
  }
  if (typeof bot?.blockAt !== 'function') return { safe: false, reason_code: 'REGION_NOT_LOADED' };
  const hazards = [];
  const targetCooledByWater = blockHasWaterNeighbor(bot, target);
  for (const [dx, dy, dz] of NEIGHBOR_OFFSETS) {
    const neighborPosition = offsetPosition(target, dx, dy, dz);
    const neighbor = bot.blockAt(neighborPosition);
    if (!neighbor) return { safe: false, reason_code: 'REGION_NOT_LOADED' };
    if (!isLavaBlock(neighbor)) continue;
    if (targetCooledByWater || blockHasWaterNeighbor(bot, neighborPosition)) continue;
    hazards.push({
      position: {
        x: neighborPosition.x,
        y: neighborPosition.y,
        z: neighborPosition.z,
      },
      relation: dy === -1 ? 'below' : dy === 1 ? 'above' : 'adjacent',
    });
  }
  if (hazards.length > 0) {
    return { safe: false, reason_code: 'UNPROTECTED_LAVA', hazards };
  }
  return { safe: true };
}

export function assertObsidianDigSafety(bot, block) {
  const safety = obsidianDigSafety(bot, block);
  if (safety.safe) return safety;
  const error = new Error(`拒绝不安全的黑曜石采掘：${safety.reason_code}`);
  error.code = 'UNSAFE_AREA';
  error.reason_code = safety.reason_code;
  error.details = { hazards: safety.hazards || [] };
  throw error;
}

export function isPreparedObsidianTarget(bot, block, minimumY = Number.NEGATIVE_INFINITY) {
  const above = block?.position && bot.blockAt(block.position.offset(0, 1, 0));
  return Boolean(block?.position) && block.position.y + 1 >= minimumY
    && (isAirLikeForStanding(above) || isWaterBlock(above))
    && obsidianDigSafety(bot, block).safe;
}

export function isNaturallySafeObsidianTarget(bot, block) {
  return block?.name === 'obsidian' && isPreparedObsidianTarget(bot, block)
    && NEIGHBOR_OFFSETS.every(([dx, dy, dz]) => (
      !isLavaBlock(bot.blockAt(offsetPosition(block.position, dx, dy, dz)))
    ));
}

export function obsidianWorkMinimumY(bot, targets) {
  const currentY = Math.floor(bot.entity.position.y);
  const levels = [];
  for (const position of targets) {
    // The bot mines obsidian standing at its top level (feet = obsidian.y + 1),
    // either directly above it or on an adjacent rim/wall. Accept any safe
    // standing cell at that level so a contained lake-bed obsidian (water above,
    // cobblestone rim beside) is reachable instead of defaulting to currentY.
    const level = position.y + 1;
    if (level < currentY - 1 || level > currentY) continue;
    const stands = [position.offset(0, 1, 0),
      ...[[1, 0], [-1, 0], [0, 1], [0, -1]].map(([dx, dz]) => position.offset(dx, 1, dz))];
    if (stands.some(cell => isSafeStandingPosition(bot, cell))) levels.push(level);
  }
  return levels.length ? Math.max(...levels) : currentY;
}

export function collectionDigSafety(bot, block, { standingPosition } = {}) {
  const origin = standingPosition && ['x', 'y', 'z'].every(axis => Number.isFinite(standingPosition[axis]))
    ? standingPosition : block?.position;
  const threat = origin && findHostileThreat(bot, origin);
  if (threat) return { safe: false, reason_code: 'HOSTILE_THREAT', threat };
  if (block?.name === 'obsidian') return obsidianDigSafety(bot, block);
  if (!block?.position || typeof bot.blockAt !== 'function') {
    return { safe: false, reason_code: 'REGION_NOT_LOADED' };
  }
  const position = bot.entity?.position;
  if (position && Math.floor(position.x) === block.position.x
    && Math.floor(position.z) === block.position.z
    && Math.floor(position.y) - 1 === block.position.y
    && bot.blockAt(offsetPosition(block.position, 0, -1, 0))?.boundingBox !== 'block') {
    return { safe: false, reason_code: 'UNSUPPORTED_DROP' };
  }
  for (const [dx, dy, dz] of NEIGHBOR_OFFSETS) {
    let neighborPosition = offsetPosition(block.position, dx, dy, dz);
    let neighbor = bot.blockAt(neighborPosition);
    if (dy === 1) {
      const ceiling = (bot.game?.minY ?? -64) + (bot.game?.height ?? 384);
      while (FALLING_BLOCK_NAMES.has(neighbor?.name)) {
        neighborPosition = offsetPosition(neighborPosition, 0, 1, 0);
        neighbor = neighborPosition.y < ceiling ? bot.blockAt(neighborPosition) : null;
      }
    }
    if (!neighbor) {
      // A dripstone spike exposes only its own cell when broken, so an
      // unloaded border neighbor cannot make that dig a fluid breach.
      if (block.name === 'pointed_dripstone') continue;
      return { safe: false, reason_code: 'FLUID_BREACH', block: 'unknown' };
    }
    if (isLavaBlock(neighbor)) {
      return { safe: false, reason_code: 'FLUID_BREACH', block: neighbor.name };
    }
    // Breaking a dripstone spike cannot undermine a fluid's own support: the
    // drop flies free and the water or drip source stays in place. Without
    // this tolerance every cave stalactite under a drip source is rejected.
    if (isWaterBlock(neighbor) && block.name !== 'pointed_dripstone') {
      return { safe: false, reason_code: 'FLUID_BREACH', block: neighbor.name };
    }
  }
  return { safe: true };
}

export function assertSafeDigTarget(bot, block) {
  const safety = collectionDigSafety(bot, block);
  if (!safety.safe) throw Object.assign(new Error('目标挖开后可能暴露水层、岩浆或失去安全支撑。'), {
    code: 'UNSAFE_AREA', reason_code: safety.reason_code, details: safety,
  });
}

export async function digCollectionBlock(bot, block, timeoutMs) {
  let digTarget = block;
  if (block.name === 'obsidian') {
    const minimumTool = getResourceDefinition('obsidian').requiredTool;
    const items = bot.inventory?.items?.() || [];
    const item = ['netherite_pickaxe', minimumTool]
      .map((name) => items.find((candidate) => candidate.name === name))
      .find(Boolean);
    if (!item) {
      throw Object.assign(new Error('采集黑曜石需要钻石镐或更好的镐。'), {
        code: 'TOOL_REQUIRED',
      });
    }
    assertObsidianDigSafety(bot, block);
    if (bot.heldItem?.name !== item.name) await bot.equip(item, 'hand');
    // Some 1.21 registries use a harvest restriction tag as obsidian's material,
    // losing the pickaxe speed table. Correct only this dig instance.
    if (block.material?.startsWith('incorrect_for_')
      && bot.registry?.materials?.['mineable/pickaxe']?.[item.type]) {
      digTarget = Object.assign(Object.create(Object.getPrototypeOf(block)), block, {
        material: 'mineable/pickaxe',
      });
    }
  } else assertSafeDigTarget(bot, block);
  const digTimeoutMs = timeoutMs ?? collectionDigTimeoutMs(bot, digTarget);
  const digContext = {
    expected_duration_ms: bot.digTime?.(digTarget) ?? null,
    timeout_ms: digTimeoutMs,
    held_item: bot.heldItem?.name ?? null,
    on_ground: bot.entity?.onGround ?? null,
    eye_block: bot._getBlockAtEyeLevel?.()?.name ?? null,
    effects: Object.values(bot.entity?.effects ?? {}).map(({ id, amplifier, duration }) => ({
      id, amplifier, duration,
    })),
    ...(digTarget !== block ? { original_material: block.material, effective_material: digTarget.material } : {}),
  };
  if (process.env.COLLECT_DEBUG) console.error(`[collect-debug] dig context=${JSON.stringify(digContext)}`);
  try {
    return await withTimeout(
      () => bot.dig(digTarget),
      digTimeoutMs,
      `collect dig ${block.name}@${block.position.x},${block.position.y},${block.position.z}`,
      () => bot.stopDigging?.(),
    );
  } catch (error) {
    error.details = {
      ...error.details,
      dig_context: {
        ...digContext,
        target_after: bot.blockAt?.(block.position)?.name ?? null,
      },
    };
    if (String(error?.message || '').includes('timed out')) {
      error.code = 'COLLECT_FAILED';
      error.operation = 'dig';
    }
    throw error;
  }
}

function pickupItemNames(itemName) {
  return itemName ? new Set((Array.isArray(itemName) ? itemName : [itemName])
    .map(name => name.replace(/^minecraft:/, ''))) : null;
}

export function pickupInventoryCount(bot, itemName) {
  const acceptedNames = pickupItemNames(itemName);
  return (bot.inventory?.items?.() || [])
    .filter(item => acceptedNames?.has(item.name.replace(/^minecraft:/, '')))
    .reduce((total, item) => total + item.count, 0);
}

export function findPickupItemEntities(bot, radius = 20, itemName = null) {
  const items = [];
  const acceptedNames = pickupItemNames(itemName);
  const selfPosition = bot?.entity?.position;
  for (const entity of Object.values(bot?.entities ?? {})) {
    if (!entity || entity.name !== 'item' || !entity.position || !selfPosition) continue;
    if (acceptedNames) {
      try {
        if (!acceptedNames.has(entity.getDroppedItem?.()?.name)) continue;
      } catch { continue; }
    }
    const distance = positionDistance(selfPosition, entity.position);
    if (distance <= radius) items.push({ entity, distance });
  }
  return items.sort((left, right) => left.distance - right.distance);
}

export function pickupStandingPosition(
  bot,
  itemPosition,
  { maxRadius = 2, upRange = 1, downRange = 1, minimumY = Number.NEGATIVE_INFINITY } = {},
) {
  const base = flooredPosition(itemPosition);
  if (base.y >= minimumY && isSafeStandingPosition(bot, base)) return base;
  return nearestSafeStandingPosition(bot, {
    origin: base,
    maxRadius,
    upRange,
    downRange,
    // Pathfinder stands at cell centers; compare those, rather than block corners.
    nearestTo: offsetPosition(itemPosition, -0.5, 0, -0.5),
    minimumY,
  });
}

function pickupSupportLeaf(bot, entity, itemName, minimumY, context) {
  if (typeof itemName !== 'string' || !isSurfaceWood(itemName) || bot.entity.onGround !== true
    || leafChangeUsage(context, context.remainingHarvestBlocks) === null) return null;
  const feet = bot.entity.position.floored();
  const item = entity.position.floored();
  if (feet.y < minimumY || item.y <= feet.y + 1) return null;
  const landing = bot.blockAt(new Vec3(item.x, feet.y - 1, item.z));
  if (landing?.boundingBox !== 'block' || landing.name.endsWith('_leaves')) return null;
  // A known clearable column and stable floor keep the falling item above the
  // current working height; never lower it into unknown terrain or fluid.
  for (let y = feet.y; y < item.y; y++) {
    const block = bot.blockAt(new Vec3(item.x, y, item.z));
    if (!isAirLikeForStanding(block) && !isDryCollectionLeaf(block)) return null;
  }
  const support = bot.blockAt(item.offset(0, -1, 0));
  if (!isDryCollectionLeaf(support)) return null;
  const eye = bot.entity.position.offset(0, bot.entity.eyeHeight || 1.62, 0);
  return visibleCollectionLeaf(bot, [...collectionViewHits(bot, support, eye)], support);
}

// Drops are only approached through pathfinder goals that end on a spot with
// solid support and headroom. A failed path is never replaced by blind manual
// forward motion, and movement states are always restored in `finally`.
export async function safePickupDroppedItems(bot, {
  timeoutMs = 8_000,
  fallbackPos = null,
  maxNavigations = 8,
  maxAttemptsPerEntity = 2,
  scanRadius = 20,
  itemName = null,
  minimumInventoryCount = null,
  nowMs = () => Date.now(),
  waitMs = operationWait,
  GoalNear = null,
  movements = null,
  minimumY = Number.NEGATIVE_INFINITY,
  context = {},
} = {}) {
  const outcome = {
    navigations: 0,
    navigations_succeeded: 0,
    path_failures: 0,
    unsafe_targets_skipped: 0,
  };
  if (typeof GoalNear !== 'function' || typeof bot?.pathfinder?.goto !== 'function') {
    // Without pathfinding there is no safe way to approach drops.
    stopCollectionMovement(bot);
    return outcome;
  }
  context.signal?.throwIfAborted();
  context.operation_scope?.checkpoint();
  const deadline = nowMs() + Math.max(0, timeoutMs);
  const attemptsByEntity = new Map();
  const acceptedNames = pickupItemNames(itemName);
  const hasEnoughItems = () => minimumInventoryCount !== null && acceptedNames !== null
    && pickupInventoryCount(bot, itemName) >= minimumInventoryCount;
  let navigating = false;
  const stopOnCompletion = () => {
    if (!navigating || !hasEnoughItems()) return;
    // stop() only requests a stop at the next path step. Clear this pickup
    // goal now so the SDK settles goto without walking past the collected item.
    try { bot.pathfinder.setGoal?.(null); } catch {}
    stopCollectionMovement(bot);
  };
  let triedFallbackPosition = false;
  let previousMovements;
  if (movements && typeof bot.pathfinder.setMovements === 'function') {
    if (Number.isFinite(minimumY)) restrictNavigationHeight(movements, minimumY);
    previousMovements = bot.pathfinder.movements ?? null;
    bot.pathfinder.setMovements(movements);
  }
  const markAttempt = (entity) => {
    const attempts = (attemptsByEntity.get(entity) || 0) + 1;
    attemptsByEntity.set(entity, attempts);
    return attempts;
  };
  const exhausted = (entity) => (attemptsByEntity.get(entity) || 0) >= maxAttemptsPerEntity;
  const settlePickup = async (entity, lowerLeaves = false) => {
    for (let sample = 0; sample < 40 && nowMs() < deadline && entity
      && Object.values(bot.entities ?? {}).includes(entity) && !hasEnoughItems(); sample++) {
      context.signal?.throwIfAborted();
      context.operation_scope?.checkpoint();
      if (lowerLeaves) {
        const leaf = pickupSupportLeaf(bot, entity, itemName, minimumY, context);
        if (leaf && !await digVisibleCollectionLeaf(bot, leaf, context, context.remainingHarvestBlocks,
          Math.min(collectionDigTimeoutMs(bot, leaf), Math.max(1, deadline - nowMs())))) return;
      }
      await waitMs(Math.min(100, Math.max(0, deadline - nowMs())));
    }
  };
  if (minimumInventoryCount !== null && acceptedNames !== null) {
    bot.on?.('move', stopOnCompletion);
    bot.inventory?.on?.('updateSlot', stopOnCompletion);
  }
  try {
    while (nowMs() < deadline && outcome.navigations < maxNavigations && !hasEnoughItems()) {
      context.operation_scope?.checkpoint();
      const [nearest] = findPickupItemEntities(bot, scanRadius, itemName)
        .filter(({ entity }) => !exhausted(entity));
      let goalPosition = null;
      let trackedEntity = null;
      if (nearest) {
        trackedEntity = nearest.entity;
        if (pickupSupportLeaf(bot, trackedEntity, itemName, minimumY, context)) {
          stopCollectionMovement(bot);
          markAttempt(trackedEntity);
          await settlePickup(trackedEntity, true);
          if (!hasEnoughItems()) await waitMs(200);
          continue;
        }
        goalPosition = pickupStandingPosition(bot, trackedEntity.position, { minimumY });
        if (!goalPosition) {
          // The drop has no safe standing spot nearby; skip it permanently.
          attemptsByEntity.set(trackedEntity, maxAttemptsPerEntity);
          outcome.unsafe_targets_skipped += 1;
          continue;
        }
      } else if (fallbackPos && !triedFallbackPosition) {
        triedFallbackPosition = true;
        goalPosition = nearestSafeStandingPosition(bot, {
          origin: flooredPosition(fallbackPos),
          maxRadius: 2,
          upRange: 1,
          downRange: 2,
          nearestTo: fallbackPos,
          minimumY,
        });
        if (!goalPosition) outcome.unsafe_targets_skipped += 1;
      }
      if (!goalPosition) {
        if (!nearest && (triedFallbackPosition || !fallbackPos)) break;
        await waitMs(250);
        continue;
      }
      outcome.navigations += 1;
      navigating = true;
      try {
        await withTimeout(
          async () => {
            if (!hasEnoughItems()) {
              await bot.pathfinder.goto(new GoalNear(goalPosition.x, goalPosition.y, goalPosition.z, 0));
            }
          },
          Math.max(1, deadline - nowMs()),
          'safe drop pickup',
          () => bot.pathfinder.stop?.(),
        );
        outcome.navigations_succeeded += 1;
        // Waterborne drops can take time to rise into pickup range. Reaching
        // a safe edge alone does not prove that the item has been collected.
        await settlePickup(trackedEntity);
      } catch (error) {
        context.signal?.throwIfAborted();
        context.operation_scope?.checkpoint();
        if (!hasEnoughItems()) outcome.path_failures += 1;
        // A failed path is never replaced by blind manual movement.
      } finally {
        navigating = false;
        try { bot.pathfinder.stop?.(); } catch {}
        if (trackedEntity) markAttempt(trackedEntity);
      }
      if (hasEnoughItems()) break;
      await waitMs(200);
    }
  } finally {
    bot.removeListener?.('move', stopOnCompletion);
    bot.inventory?.removeListener?.('updateSlot', stopOnCompletion);
    if (movements && typeof bot.pathfinder.setMovements === 'function') {
      try { bot.pathfinder.setMovements(previousMovements); } catch {}
    }
    stopCollectionMovement(bot);
  }
  return outcome;
}

export function incompleteCollectionError(blockType, dropItem, collected, requested, diagnostics = {}) {
  if (collected === 0) {
    const error = new Error(`No reachable ${blockType} found within the bounded search`);
    error.code = 'RESOURCE_NOT_FOUND';
    error.collected = 0;
    error.requested = requested;
    error.resource = blockType;
    error.details = diagnostics;
    return error;
  }
  const error = new Error(
    `Collected ${collected}/${requested} ${blockType}; drops were not fully picked up`,
  );
  error.code = 'PARTIAL_COLLECT';
  error.collected = collected;
  error.requested = requested;
  error.reason = `inventory gained ${collected} ${dropItem}`;
  error.details = diagnostics;
  return error;
}
