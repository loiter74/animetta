import assert from 'node:assert/strict';
import test from 'node:test';
import Vec3 from 'vec3';
import minecraftData from 'minecraft-data';
import prismarineBlock from 'prismarine-block';
import {
  collectionDigSafety,
  collectionExcavationGoal,
  createCollectionBlockMatcher,
  resolveDripstoneHarvest,
} from '../src/collection.js';

function dripstoneFixture({ anchorY = 65, column = 3, roof = 'stone', floor = null } = {}) {
  const registry = minecraftData('1.21.1');
  const Block = prismarineBlock(registry);
  const bot = {
    game: { minY: -64, height: 384 }, entities: {},
    entity: { position: new Vec3(3.5, 61, 0.5) },
    blockAt(position) {
      const p = position.floored();
      let name;
      if (p.x === 0 && p.z === 0) {
        if (p.y >= anchorY + 1 && p.y <= anchorY + 1 + 8) name = roof;
        else if (p.y >= anchorY - column + 1 && p.y <= anchorY) name = 'pointed_dripstone';
        else name = floor === null ? 'air' : floor;
      } else name = 'air';
      if (name === null) return null;
      const block = Block.fromStateId(registry.blocksByName[name].defaultState, 0);
      block.position = p;
      return block;
    },
  };
  return { bot, registry, target: bot.blockAt(new Vec3(0, anchorY - column + 1, 0)) };
}

test('a hanging dripstone column passes dig safety beside a drip water source', () => {
  const { bot, target } = dripstoneFixture({ roof: 'water' });
  const safety = collectionDigSafety(bot, target);
  assert.equal(safety.safe, true,
    'breaking dripstone cannot undermine the drip source above its anchor');
});

test('a dry stalactite passes dig safety and lava still fails closed', () => {
  const dry = dripstoneFixture({ roof: 'stone' });
  assert.equal(collectionDigSafety(dry.bot, dry.target).safe, true);
  const lava = dripstoneFixture({ roof: 'lava' });
  const safety = collectionDigSafety(lava.bot, lava.bot.blockAt(new Vec3(0, 65, 0)));
  assert.equal(safety.safe, false);
  assert.equal(safety.reason_code, 'FLUID_BREACH');
  assert.equal(safety.block, 'lava');
});

test('unloaded neighbors still reject dripstone digs', () => {
  const { bot, target } = dripstoneFixture();
  bot.blockAt = () => null;
  const safety = collectionDigSafety(bot, target);
  assert.equal(safety.safe, false);
  assert.equal(safety.reason_code, 'FLUID_BREACH');
});

test('stalactite columns retarget to the ceiling anchor for a one-dig collapse', () => {
  const { bot, target } = dripstoneFixture({ anchorY: 65, column: 3 });
  const harvest = resolveDripstoneHarvest(bot, target);
  assert.equal(harvest.mode, 'stalactite_anchor');
  assert.deepEqual(harvest.target.position, new Vec3(0, 65, 0),
    'the anchor touches the roof; digging it drops the whole column');
});

test('standing spikes harvest at their solidly supported base', () => {
  const registry = minecraftData('1.21.1');
  const Block = prismarineBlock(registry);
  const bot = {
    game: { minY: -64, height: 384 }, entities: {},
    entity: { position: new Vec3(3.5, 64, 0.5) },
    blockAt(position) {
      const p = position.floored();
      const name = p.x === 0 && p.z === 0
        ? (p.y < 64 ? 'stone' : p.y <= 66 ? 'pointed_dripstone' : 'air') : 'air';
      const block = Block.fromStateId(registry.blocksByName[name].defaultState, 0);
      block.position = p;
      return block;
    },
  };
  const tip = bot.blockAt(new Vec3(0, 66, 0));
  const harvest = resolveDripstoneHarvest(bot, tip);
  assert.equal(harvest.mode, 'stalagmite');
  assert.deepEqual(harvest.target.position, new Vec3(0, 64, 0),
    'the base sits on solid footing and is dug in place');
});

test('the matcher accepts water-capped dripstone before choosing another target', () => {
  const { bot, registry, target } = dripstoneFixture({ roof: 'water' });
  const matching = createCollectionBlockMatcher(
    new Set([registry.blocksByName.pointed_dripstone.id]),
    new Set(), block => collectionDigSafety(bot, block).safe);
  assert.equal(matching(target), true);
});

test('dripstone navigation skips the coordinate goal that would stand inside the spike', () => {
  const { bot, target } = dripstoneFixture();
  assert.equal(collectionExcavationGoal(target), null,
    'GoalGetToBlock would route into the ceiling cell or the spike cell itself');
  assert.equal(collectionExcavationGoal({ name: 'stone', position: new Vec3(0, 60, 0) })?.constructor.name,
    'GoalGetToBlock');
  assert.equal(resolveDripstoneHarvest(bot, { name: 'stone', position: new Vec3(0, 60, 0) }), null,
    'non-dripstone targets keep the shared collection flow');
});
