import Vec3 from 'vec3';
import { projectVisibleDiscovery } from '../gamebotEvidenceV2.js';
import { navigateTo } from '../navigation.js';
import { createRetreatPolicy } from '../survivalRetreat.js';
import { findHostileThreat } from '../survivalThreats.js';
import { OperationScopeError } from './operationScope.js';

export const MOVEMENT_STOPPING_RESERVE = 2;

// This is a cooperative pause inside one collection, never another command.
export function createCollectionSafety({
  bot, scope, signal = scope.signal, budget, motionUsage,
  discover = () => projectVisibleDiscovery(bot), navigate = navigateTo,
}) {
  let enabled = false;
  let disposed = false;
  let pause = null;
  let recovery = null;
  let recoveryCount = 0;
  const available = destination => {
    const center = new Vec3(destination.x + .5, destination.y, destination.z + .5);
    const distance = center.distanceTo(bot.entity.position);
    return distance + MOVEMENT_STOPPING_RESERVE < budget.max_travel_distance - motionUsage.travel;
  };
  const unsafe = details => new OperationScopeError(
    'UNSAFE_AREA', '采集避险出口已失效或剩余预算不足，已停止当前动作。', details,
  );
  // Last-resort melee defense for sealed spaces: the tunnel has no retreat
  // candidate, so either the hostile falls or the collection does. Bounded by
  // swing count, a health floor and the abort signal; never recurses into the
  // checkpoint hook (this recovery already owns the pause). The engage gate
  // spans the whole warning radius — anything that trips the alert is fair
  // game to close on, otherwise threats linger in the 12–24 m dead zone where
  // neither retreat nor defense applies.
  const engageThreat = async threat => {
    const entity = bot.entities?.[threat?.entity_id];
    if (!entity || typeof bot.attack !== 'function') return false;
    const engageRange = threat?.warning_radius ?? 24;
    if ((threat.distance ?? Infinity) > engageRange) return false;
    const healthFloor = Math.max(6, bot.health * 0.4);
    for (let swing = 0; swing < 12; swing++) {
      signal?.throwIfAborted();
      if (bot.health <= healthFloor) return false;
      const current = findHostileThreat(bot);
      if (!current) return true;
      const target = bot.entities[current.entity_id] ?? entity;
      if ((current.distance ?? Infinity) > 3) {
        try {
          await navigate(bot, {
            x: target.position.x, y: target.position.y, z: target.position.z,
          }, { operation_scope: scope, signal });
        } catch {
          return false;
        }
      }
      signal?.throwIfAborted();
      if (bot.health <= healthFloor) return false;
      try {
        await bot.lookAt(target.position.offset(0, 1, 0), true);
        bot.attack(target);
      } catch {
        return false;
      }
      await new Promise(resolve => setTimeout(resolve, 1200));
    }
    return !findHostileThreat(bot);
  };
  return {
    enable() { if (!disposed) enabled = true; },
    get pending() { return pause !== null; },
    get retreatPolicy() { return pause?.retreating ? pause.policy : null; },
    get recoveryCount() { return recoveryCount; },
    requestPause(threat) {
      if (!threat || !enabled || disposed || signal?.aborted) return false;
      if (pause) return !pause.failure && !pause.retreating;
      pause = { retreating: false };
      // Interrupt synchronously, before another native mutation can be admitted.
      try {
        pause.settlement = Promise.resolve(scope.interrupt({ includeContainers: false })).catch(() => false);
      } catch { pause.settlement = Promise.resolve(false); }
      return true;
    },
    checkpoint() {
      signal?.throwIfAborted();
      if (pause?.failure) return Promise.reject(pause.failure);
      // The retreat navigation enters this hook itself; never recurse.
      if (!pause || pause.retreating) return Promise.resolve(false);
      if (recovery) return recovery;
      recovery = (async () => {
        const current = pause;
        const settled = await current.settlement;
        signal?.throwIfAborted();
        if (!settled) {
          const error = new OperationScopeError(
            'ACTION_SETTLEMENT_TIMEOUT', '采集暂停后原动作未停稳，已禁止继续避险。',
            { world_may_have_changed: true },
          );
          Object.defineProperty(error, 'operationSettlement', {
            value: scope.waitForEventualQuiescence({ includeContainers: false }),
          });
          throw error;
        }
        scope.checkpoint();
        if (disposed) throw unsafe({ reason: 'disposed' });
        // Braking can already put the player behind cover or outside warning
        // range. Decide from this settled scene before requiring an escape.
        if (!findHostileThreat(bot)) {
          pause = null;
          recoveryCount++;
          scope.reportPhase('recovering', { reason_code: 'HOSTILE_CLEARED', count: recoveryCount });
          return true;
        }
        const origin = bot.entity.position;
        const ordered = [...(discover().survival_retreat?.candidates || [])].sort((a, b) => (
          origin.distanceTo(new Vec3(a.x + .5, a.y, a.z + .5))
          - origin.distanceTo(new Vec3(b.x + .5, b.y, b.z + .5))
        ));
        for (const destination of ordered) {
          const policy = available(destination) && createRetreatPolicy(bot, destination);
          if (policy) { current.destination = destination; current.policy = policy; break; }
        }
        if (!current.policy) {
          const threat = findHostileThreat(bot);
          if (await engageThreat(threat)) {
            pause = null;
            recoveryCount++;
            scope.reportPhase('recovering', { reason_code: 'HOSTILE_ENGAGED', count: recoveryCount, threat });
            return true;
          }
          throw unsafe({
            reason: 'no_retreat_candidate',
            retreat_candidates: ordered.length,
            travel_remaining: budget.max_travel_distance - motionUsage.travel,
            threat,
          });
        }
        current.retreating = true;
        await navigate(bot, current.destination, { operation_scope: scope, signal, retreat_policy: current.policy });
        signal?.throwIfAborted();
        scope.checkpoint();
        const lingering = findHostileThreat(bot);
        if (lingering) {
          throw unsafe({
            reason: 'retreat_did_not_clear_threat',
            destination: current.destination,
            threat: lingering,
          });
        }
        pause = null;
        recoveryCount++;
        scope.reportPhase('recovering', {
          reason_code: 'HOSTILE_RETREAT', count: recoveryCount, destination: current.destination,
        });
        return true;
      })().catch(error => {
        if (pause) pause.failure = error;
        throw error;
      }).finally(() => { recovery = null; });
      return recovery;
    },
    dispose() { disposed = true; enabled = false; },
  };
}
