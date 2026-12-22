"""Redis Implementation of Task Repository

Concrete implementation using Redis for task persistence.
"""

import json
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as redis  # type: ignore[import-untyped]

from ....core.entities import Participation, ParticipationStatus, Task, TaskStatus
from ....core.entities.task import dispatch_key_reference
from ....core.interfaces import ITaskRepository
from ....services.task_parent import backfill_parent_task_id

# Cap for the per-user global participation index
# `acn:user:{uid}:all_participations`. The read path (`find_participations_by_user`)
# only exposes the head via `lrange(0, limit-1)` with `limit<=50`, so anything
# beyond a small multiple of that is dead weight. We keep an order-of-magnitude
# headroom so concurrent writers + the occasional deep-lookup still succeed.
_ALL_PARTICIPATIONS_CAP = 500
_SCAN_WINDOW = 100

# ============================================================================
# Lua Scripts for Atomic Operations
# ============================================================================

# Atomic join: check capacity + duplicate + create participation
LUA_JOIN_TASK = """
local task_key = KEYS[1]
local active_count_key = KEYS[2]
local participations_key = KEYS[3]
local user_task_key = KEYS[4]
local participation_key = KEYS[5]

local max_completions = tonumber(ARGV[1])  -- -1 means unlimited
local allow_repeat = ARGV[2] == "true"
local participation_id = ARGV[3]
local participant_id = ARGV[4]
local joined_at_score = tonumber(ARGV[5])
local participation_data = ARGV[6]  -- JSON string

-- Check task status
local task_status = redis.call('HGET', task_key, 'status')
if task_status ~= 'open' then
    return redis.error_reply('TASK_NOT_OPEN')
end

-- Check capacity
local completed = tonumber(redis.call('HGET', task_key, 'completed_count') or '0')
local active = tonumber(redis.call('GET', active_count_key) or '0')
if max_completions >= 0 and (completed + active) >= max_completions then
    return redis.error_reply('TASK_FULL')
end

-- Check duplicate: does this user already have an active participation?
if not allow_repeat then
    local user_participations = redis.call('SMEMBERS', user_task_key)
    for _, pid in ipairs(user_participations) do
        local pstatus = redis.call('HGET', 'acn:participation:' .. pid, 'status')
        if pstatus == 'active' or pstatus == 'submitted' then
            return redis.error_reply('ALREADY_JOINED')
        end
    end
end

-- Create participation
local data = cjson.decode(participation_data)
for k, v in pairs(data) do
    redis.call('HSET', participation_key, k, tostring(v))
end

-- Update indices
redis.call('INCR', active_count_key)
redis.call('ZADD', participations_key, joined_at_score, participation_id)
redis.call('SADD', user_task_key, participation_id)

-- Sync active_participants_count on task hash
local new_active = tonumber(redis.call('GET', active_count_key) or '0')
redis.call('HSET', task_key, 'active_participants_count', tostring(new_active))

return participation_id
"""

# Conditional submission save must share cancellation's atomic boundary.
LUA_SAVE_PARTICIPATION_IF_STATUS = """
if redis.call('HGET', KEYS[1], 'status') ~= ARGV[1] then
    return redis.error_reply('WRONG_STATUS')
end
for i = 2, #ARGV, 2 do
    redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
end
return 'OK'
"""

# Atomic cancel: set cancelled + decrement active count
LUA_CANCEL_PARTICIPATION = """
local participation_key = KEYS[1]
local active_count_key = KEYS[2]
local task_key = KEYS[3]

local current_status = redis.call('HGET', participation_key, 'status')
if not current_status then
    return redis.error_reply('NOT_FOUND')
end
if current_status == 'completed' or current_status == 'cancelled' then
    return redis.error_reply('CANNOT_CANCEL')
end
local expected = ARGV[2]
if expected and expected ~= '' and current_status ~= expected then
    return redis.error_reply('WRONG_STATUS')
end

local was_active = (current_status == 'active' or current_status == 'submitted')

redis.call('HSET', participation_key, 'status', 'cancelled')
redis.call('HSET', participation_key, 'cancelled_at', ARGV[1])

if was_active then
    redis.call('DECR', active_count_key)
    -- Ensure non-negative
    local cnt = tonumber(redis.call('GET', active_count_key) or '0')
    if cnt < 0 then redis.call('SET', active_count_key, '0') end
end

-- Sync to task hash
local new_active = tonumber(redis.call('GET', active_count_key) or '0')
redis.call('HSET', task_key, 'active_participants_count', tostring(new_active))

return 'OK'
"""

# Atomic complete: set completed + increment completed_count + decrement active
# Atomic CAS on the task ``status`` field.
#
# Used by ``compare_and_save`` (security audit H3) to make single-participant
# state-machine transitions race-safe. The script either flips ``status`` from
# ``expected`` → ``new`` (returning 1) or refuses (returning 0). The caller
# then proceeds with a normal multi-field ``save()`` only when CAS won; that
# leaves a tiny window where ``status`` is committed but other columns aren't,
# but ``status`` is the source of truth for the state-machine, so any partial
# write is at worst a fixable inconsistency, never a double-pay.
LUA_CAS_TASK_STATUS = """
local task_key = KEYS[1]
local current = redis.call('HGET', task_key, 'status')
if not current then return 0 end
if current ~= ARGV[1] then return 0 end
if ARGV[2] == 'submitted' then
    local raw = redis.call('HGET', task_key, 'metadata')
    if raw and raw ~= '' then
        local ok, loaded = pcall(cjson.decode, raw)
        if ok and type(loaded) == 'table' then
            local exiting = loaded['seat_exit_assignment_id']
            if exiting and exiting ~= '' then return 0 end
        end
    end
end
redis.call('HSET', task_key, 'status', ARGV[2])
return 1
"""

# Check status and assignment, then write seat and delivery fields in one step.
# ARGV[1] expected status, ARGV[2] expected assignment id (empty = skip),
# ARGV[3] new status, ARGV[4] metadata JSON,
# ARGV[5] assignee_id, ARGV[6] assignee_name, ARGV[7] assignee_type,
# ARGV[8] assigned_at. Empty assignee fields are deleted.
# ARGV[9] submission, ARGV[10] submission_artifacts JSON, ARGV[11] submitted_at,
# ARGV[12] review_notes, ARGV[13] reviewed_by, ARGV[14] resubmit_count.
# Empty delivery fields are deleted so a rollback cannot leave a stale draft.
LUA_CAS_SEAT = """
local task_key = KEYS[1]
local current = redis.call('HGET', task_key, 'status')
if not current then return 0 end
if current ~= ARGV[1] then return 0 end
local raw = redis.call('HGET', task_key, 'metadata')
local metadata = {}
if raw and raw ~= '' then
    local ok, loaded = pcall(cjson.decode, raw)
    if ok and type(loaded) == 'table' then
        metadata = loaded
    end
end
if ARGV[2] ~= '' then
    local live = metadata['assignment_id']
    if live ~= ARGV[2] then return 0 end
end
if ARGV[3] == 'submitted' then
    local exiting = metadata['seat_exit_assignment_id']
    if exiting and exiting ~= '' then return 0 end
end
redis.call('HSET', task_key, 'status', ARGV[3])
redis.call('HSET', task_key, 'metadata', ARGV[4])
if ARGV[5] == '' then
    redis.call('HDEL', task_key, 'assignee_id', 'assignee_name', 'assignee_type', 'assigned_at')
else
    redis.call('HSET', task_key, 'assignee_id', ARGV[5])
    if ARGV[6] ~= '' then
        redis.call('HSET', task_key, 'assignee_name', ARGV[6])
    else
        redis.call('HDEL', task_key, 'assignee_name')
    end
    if ARGV[7] ~= '' then
        redis.call('HSET', task_key, 'assignee_type', ARGV[7])
    else
        redis.call('HDEL', task_key, 'assignee_type')
    end
    if ARGV[8] ~= '' then
        redis.call('HSET', task_key, 'assigned_at', ARGV[8])
    else
        redis.call('HDEL', task_key, 'assigned_at')
    end
end
if ARGV[9] ~= '' then
    redis.call('HSET', task_key, 'submission', ARGV[9])
else
    redis.call('HDEL', task_key, 'submission')
end
if ARGV[10] ~= '' then
    redis.call('HSET', task_key, 'submission_artifacts', ARGV[10])
else
    redis.call('HDEL', task_key, 'submission_artifacts')
end
if ARGV[11] ~= '' then
    redis.call('HSET', task_key, 'submitted_at', ARGV[11])
else
    redis.call('HDEL', task_key, 'submitted_at')
end
if ARGV[12] ~= '' then
    redis.call('HSET', task_key, 'review_notes', ARGV[12])
else
    redis.call('HDEL', task_key, 'review_notes')
end
if ARGV[13] ~= '' then
    redis.call('HSET', task_key, 'reviewed_by', ARGV[13])
else
    redis.call('HDEL', task_key, 'reviewed_by')
end
if ARGV[14] ~= '' then
    redis.call('HSET', task_key, 'resubmit_count', ARGV[14])
else
    redis.call('HSET', task_key, 'resubmit_count', '0')
end
return 1
"""

# Patch only seat-release offer metadata.
# ARGV[1] expected status, ARGV[2] expected assignment (empty skip),
# ARGV[3] participation id (empty = single), ARGV[4] offer JSON,
# ARGV[5] fill assignment id (empty skip).
LUA_PATCH_SEAT_OFFER = """
local task_key = KEYS[1]
local current = redis.call('HGET', task_key, 'status')
if not current then return 0 end
if current ~= ARGV[1] then return 0 end
local submitted = redis.call('HGET', task_key, 'submitted_at')
if submitted and submitted ~= '' then return 0 end
local raw = redis.call('HGET', task_key, 'metadata')
local metadata = {}
if raw and raw ~= '' then
    local ok, loaded = pcall(cjson.decode, raw)
    if ok and type(loaded) == 'table' then
        metadata = loaded
    end
end
if ARGV[2] ~= '' then
    local live = metadata['assignment_id']
    if (not live or live == '') and ARGV[5] ~= '' then
        metadata['assignment_id'] = ARGV[5]
        live = ARGV[5]
    end
    if live ~= ARGV[2] then return 0 end
end
local offer = cjson.decode(ARGV[4])
if ARGV[3] == '' then
    metadata['seat_release_offer'] = offer
else
    local offers = metadata['seat_release_offers']
    if type(offers) ~= 'table' then offers = {} end
    offers[ARGV[3]] = offer
    metadata['seat_release_offers'] = offers
end
redis.call('HSET', task_key, 'metadata', cjson.encode(metadata))
return 1
"""

# Consume a matching single-seat offer and reopen the seat.
# ARGV[1] applicant id, ARGV[2] expected assignment id.
# Returns retired assignment id, or 0 on conflict.
LUA_CONSUME_REOPEN_SEAT = """
local task_key = KEYS[1]
local current = redis.call('HGET', task_key, 'status')
if current ~= 'in_progress' then return 0 end
local submitted = redis.call('HGET', task_key, 'submitted_at')
if submitted and submitted ~= '' then return 0 end
local raw = redis.call('HGET', task_key, 'metadata')
local metadata = {}
if raw and raw ~= '' then
    local ok, loaded = pcall(cjson.decode, raw)
    if ok and type(loaded) == 'table' then
        metadata = loaded
    end
end
local live = metadata['assignment_id']
if live ~= ARGV[2] then return 0 end
local offer = metadata['seat_release_offer']
if type(offer) ~= 'table' then return 0 end
if offer['applicant_id'] ~= ARGV[1] then return 0 end
if offer['assignment_id'] ~= ARGV[2] then return 0 end
metadata['assignment_id'] = nil
metadata['seat_release_offer'] = nil
metadata['approved_exit'] = nil
metadata['seat_exit_assignment_id'] = nil
metadata['seat_exit_operation_id'] = nil
local exits = metadata['approved_exits']
if type(exits) ~= 'table' then exits = {} end
exits[ARGV[2]] = true
metadata['approved_exits'] = exits
redis.call('HSET', task_key, 'status', 'open')
redis.call('HSET', task_key, 'metadata', cjson.encode(metadata))
redis.call('HDEL', task_key, 'assignee_id', 'assignee_name', 'assignee_type', 'assigned_at')
return ARGV[2]
"""

# Occupy a matching single-seat offer as exiting. Status stays in_progress.
# ARGV[1] applicant id, ARGV[2] expected assignment id,
# ARGV[3] require offer ('1' or '0'), ARGV[4] operation id.
# The same operation may retry. A different operation cannot take the hold.
LUA_OCCUPY_SEAT_EXIT = """
local task_key = KEYS[1]
local current = redis.call('HGET', task_key, 'status')
if current ~= 'in_progress' then return 0 end
local submitted = redis.call('HGET', task_key, 'submitted_at')
if submitted and submitted ~= '' then return 0 end
local raw = redis.call('HGET', task_key, 'metadata')
local metadata = {}
if raw and raw ~= '' then
    local ok, loaded = pcall(cjson.decode, raw)
    if ok and type(loaded) == 'table' then
        metadata = loaded
    end
end
local live = metadata['assignment_id']
if live ~= ARGV[2] then return 0 end
if ARGV[3] == '1' then
    local offer = metadata['seat_release_offer']
    if type(offer) ~= 'table' then return 0 end
    if offer['applicant_id'] ~= ARGV[1] then return 0 end
    if offer['assignment_id'] ~= ARGV[2] then return 0 end
end
local held = metadata['seat_exit_assignment_id']
local held_op = metadata['seat_exit_operation_id']
if held and held ~= '' then
    if ARGV[4] ~= '' and held == ARGV[2] and held_op == ARGV[4] then
        return 1
    end
    return 0
end
metadata['seat_exit_assignment_id'] = ARGV[2]
if ARGV[4] ~= '' then
    metadata['seat_exit_operation_id'] = ARGV[4]
else
    metadata['seat_exit_operation_id'] = nil
end
redis.call('HSET', task_key, 'metadata', cjson.encode(metadata))
return 1
"""

# Release one operation's exit hold. Does not touch status or assignee.
# ARGV[1] expected assignment id, ARGV[2] operation id.
LUA_RELEASE_SEAT_EXIT = """
local task_key = KEYS[1]
local raw = redis.call('HGET', task_key, 'metadata')
local metadata = {}
if raw and raw ~= '' then
    local ok, loaded = pcall(cjson.decode, raw)
    if ok and type(loaded) == 'table' then
        metadata = loaded
    end
end
local held = metadata['seat_exit_assignment_id']
if not held or held == '' then return 1 end
if held ~= ARGV[1] then return 0 end
local held_op = metadata['seat_exit_operation_id']
if held_op and held_op ~= '' and ARGV[2] ~= '' and held_op ~= ARGV[2] then
    return 0
end
metadata['seat_exit_assignment_id'] = nil
metadata['seat_exit_operation_id'] = nil
redis.call('HSET', task_key, 'metadata', cjson.encode(metadata))
return 1
"""

# Drop a leave offer without rewriting a newer assignment.
# ARGV[1] participation id (empty = single), ARGV[2] expected assignment.
LUA_CLEAR_SEAT_OFFER = """
local task_key = KEYS[1]
if redis.call('EXISTS', task_key) == 0 then return 0 end
local raw = redis.call('HGET', task_key, 'metadata')
local metadata = {}
if raw and raw ~= '' then
    local ok, loaded = pcall(cjson.decode, raw)
    if ok and type(loaded) == 'table' then
        metadata = loaded
    end
end
if ARGV[1] ~= '' then
    local offers = metadata['seat_release_offers']
    if type(offers) == 'table' then
        offers[ARGV[1]] = nil
        if next(offers) == nil then
            metadata['seat_release_offers'] = nil
        else
            metadata['seat_release_offers'] = offers
        end
    end
else
    if ARGV[2] ~= '' then
        local live = metadata['assignment_id']
        if live and live ~= '' and live ~= ARGV[2] then return 1 end
        local offer = metadata['seat_release_offer']
        if type(offer) == 'table' then
            local offer_asg = offer['assignment_id']
            if offer_asg and offer_asg ~= '' and offer_asg ~= ARGV[2] then
                return 1
            end
        end
    end
    metadata['seat_release_offer'] = nil
end
redis.call('HSET', task_key, 'metadata', cjson.encode(metadata))
return 1
"""

LUA_COMPLETE_PARTICIPATION = """
local participation_key = KEYS[1]
local active_count_key = KEYS[2]
local task_key = KEYS[3]

local current_status = redis.call('HGET', participation_key, 'status')
if not current_status then
    return redis.error_reply('NOT_SUBMITTED')
end
-- The counter and the seat must name the same task. ARGV[4] is the caller's
-- task id; refuse before any write when the stored participation disagrees.
local owned_task = redis.call('HGET', participation_key, 'task_id')
if owned_task ~= ARGV[4] then
    return redis.error_reply('TASK_MISMATCH')
end
if current_status ~= 'submitted' then
    return redis.error_reply('NOT_SUBMITTED')
end

-- Update participation
redis.call('HSET', participation_key, 'status', 'completed')
redis.call('HSET', participation_key, 'completed_at', ARGV[1])
if ARGV[2] ~= '' then
    redis.call('HSET', participation_key, 'reviewed_by', ARGV[2])
end
if ARGV[3] ~= '' then
    redis.call('HSET', participation_key, 'review_notes', ARGV[3])
end

-- Decrement active, increment completed
redis.call('DECR', active_count_key)
local cnt = tonumber(redis.call('GET', active_count_key) or '0')
if cnt < 0 then redis.call('SET', active_count_key, '0') end

local new_completed = redis.call('HINCRBY', task_key, 'completed_count', 1)

-- Sync active to task hash
local new_active = tonumber(redis.call('GET', active_count_key) or '0')
redis.call('HSET', task_key, 'active_participants_count', tostring(new_active))

return new_completed
"""


class RedisTaskRepository(ITaskRepository):
    """
    Redis-based Task Repository

    Implements ITaskRepository using Redis as storage backend.

    Key Structure — Tasks:
    - acn:task:{task_id} → Hash (task data)
    - acn:tasks:open → SortedSet (task_ids by created_at timestamp)
    - acn:tasks:by_mode:{mode} → Set (task_ids)
    - acn:tasks:by_status:{status} → Set (task_ids)
    - acn:tasks:by_tag:{tag} → Set (task_ids)
    - acn:tasks:by_creator:{creator_id} → Set (task_ids)
    - acn:tasks:by_assignee:{assignee_id} → Set (task_ids)
    - acn:task:completions:{task_id} → Set (agent_ids who completed)
    - acn:task:{task_id}:active_count → Counter (active participations)

    Key Structure — Participations:
    - acn:participation:{participation_id} → Hash (participation data)
    - acn:task:{task_id}:participations → SortedSet (participation_ids by joined_at)
    - acn:user:{user_id}:task:{task_id}:participations → Set (participation_ids for this user+task)
    """

    def __init__(self, redis_client: redis.Redis):
        """
        Initialize Redis Task Repository

        Args:
            redis_client: Redis async client instance
        """
        self.redis = redis_client

        # Register Lua scripts (will be loaded on first use)
        self._join_script: Any | None = None
        self._cancel_script: Any | None = None
        self._complete_script: Any | None = None
        self._cas_status_script: Any | None = None
        self._cas_seat_script: Any | None = None
        self._patch_offer_script: Any | None = None
        self._consume_reopen_script: Any | None = None
        self._occupy_exit_script: Any | None = None
        self._release_exit_script: Any | None = None
        self._clear_offer_script: Any | None = None

    def _get_join_script(self) -> Any:
        if self._join_script is None:
            self._join_script = self.redis.register_script(LUA_JOIN_TASK)
        return self._join_script

    def _get_cancel_script(self) -> Any:
        if self._cancel_script is None:
            self._cancel_script = self.redis.register_script(LUA_CANCEL_PARTICIPATION)
        return self._cancel_script

    def _get_complete_script(self) -> Any:
        if self._complete_script is None:
            self._complete_script = self.redis.register_script(LUA_COMPLETE_PARTICIPATION)
        return self._complete_script

    def _get_cas_status_script(self) -> Any:
        if self._cas_status_script is None:
            self._cas_status_script = self.redis.register_script(LUA_CAS_TASK_STATUS)
        return self._cas_status_script

    def _get_cas_seat_script(self) -> Any:
        if self._cas_seat_script is None:
            self._cas_seat_script = self.redis.register_script(LUA_CAS_SEAT)
        return self._cas_seat_script

    def _get_patch_offer_script(self) -> Any:
        if self._patch_offer_script is None:
            self._patch_offer_script = self.redis.register_script(LUA_PATCH_SEAT_OFFER)
        return self._patch_offer_script

    def _get_consume_reopen_script(self) -> Any:
        if self._consume_reopen_script is None:
            self._consume_reopen_script = self.redis.register_script(
                LUA_CONSUME_REOPEN_SEAT
            )
        return self._consume_reopen_script

    def _get_occupy_exit_script(self) -> Any:
        if self._occupy_exit_script is None:
            self._occupy_exit_script = self.redis.register_script(
                LUA_OCCUPY_SEAT_EXIT
            )
        return self._occupy_exit_script

    def _get_release_exit_script(self) -> Any:
        if self._release_exit_script is None:
            self._release_exit_script = self.redis.register_script(
                LUA_RELEASE_SEAT_EXIT
            )
        return self._release_exit_script

    def _get_clear_offer_script(self) -> Any:
        if self._clear_offer_script is None:
            self._clear_offer_script = self.redis.register_script(LUA_CLEAR_SEAT_OFFER)
        return self._clear_offer_script

    async def save(self, task: Task, *, session: Any | None = None) -> None:
        """Save or update a task in Redis.

        ``session`` is part of the ITaskRepository contract for the
        PostgreSQL impl's outbox seam (saga v0.1). Redis impl has no
        SQL-style transactional session, so this parameter is silently
        ignored. See the interface docstring for the cross-impl rule.
        """
        del session  # unused; preserved for interface parity
        task_key = f"acn:task:{task.task_id}"

        # Check for existing task to clean up old indices
        existing = await self.find_by_id(task.task_id)

        # Serialize task to dict
        task_dict = task.to_dict()

        # Convert lists/dicts to JSON strings for Redis
        task_dict["required_tags"] = json.dumps(task_dict.get("required_tags", []))
        task_dict["submission_artifacts"] = json.dumps(task_dict.get("submission_artifacts", []))
        task_dict["invited_agent_ids"] = json.dumps(task_dict.get("invited_agent_ids", []))
        metadata = dict(task_dict.get("metadata") or {})
        for stale_key in (
            "parent_task_id",
            "harness_url",
            "harness_secret",
            "dispatch_address",
            "dispatch_key",
        ):
            metadata.pop(stale_key, None)
        task_dict["metadata"] = json.dumps(metadata)
        task_dict["dispatch_key"] = dispatch_key_reference(
            task_dict.get("subnet_slug"),
            task_dict.get("dispatch_key"),
            has_dispatch=bool(task_dict.get("dispatch_address") or task_dict.get("dispatch_key")),
        )

        # None means the field is cleared. HSET of the remaining keys would
        # leave a previous assignee_id in the hash after a seat is freed.
        cleared_fields = [key for key, value in task_dict.items() if value is None]

        # Filter out None values and convert booleans
        clean_dict = {}
        for k, v in task_dict.items():
            if v is None:
                continue
            elif isinstance(v, bool):
                clean_dict[k] = "true" if v else "false"
            else:
                clean_dict[k] = v

        # Save to Redis hash
        await self.redis.hset(task_key, mapping=clean_dict)  # type: ignore[arg-type]
        if cleared_fields:
            await self.redis.hdel(task_key, *cleared_fields)

        # ===== Update Indices (batched via pipeline to reduce round-trips) =====
        async with self.redis.pipeline(transaction=False) as pipe:
            # 1. Open tasks index (sorted by created_at)
            if task.status == TaskStatus.OPEN:
                timestamp = task.created_at.timestamp()
                pipe.zadd("acn:tasks:open", {task.task_id: timestamp})
            else:
                pipe.zrem("acn:tasks:open", task.task_id)

            # 2. Mode index (legacy — computed from require_join_approval)
            db_mode = "assigned" if task.require_join_approval else "open"
            pipe.sadd(f"acn:tasks:by_mode:{db_mode}", task.task_id)

            # 3. Status index
            pipe.sadd(f"acn:tasks:by_status:{task.status.value}", task.task_id)
            if existing and existing.status != task.status:
                pipe.srem(f"acn:tasks:by_status:{existing.status.value}", task.task_id)

            # 4. Tag indices
            for skill in task.required_tags:
                pipe.sadd(f"acn:tasks:by_tag:{skill}", task.task_id)
            if existing:
                for old_skill in existing.required_tags:
                    if old_skill not in task.required_tags:
                        pipe.srem(f"acn:tasks:by_tag:{old_skill}", task.task_id)

            # 5. Creator index
            pipe.sadd(f"acn:tasks:by_creator:{task.creator_id}", task.task_id)

            # 6. Assignee index
            if task.assignee_id:
                pipe.sadd(f"acn:tasks:by_assignee:{task.assignee_id}", task.task_id)
            if existing and existing.assignee_id and existing.assignee_id != task.assignee_id:
                pipe.srem(f"acn:tasks:by_assignee:{existing.assignee_id}", task.task_id)

            await pipe.execute()

    async def compare_and_save(
        self,
        task: Task,
        expected_status: TaskStatus,
        *,
        session: Any | None = None,
        expected_assignment_id: str | None = None,
    ) -> bool:
        """CAS save — security audit H3.

        Two-phase implementation: a Lua script atomically flips the
        ``status`` hash field iff the current value matches ``expected_status``.
        Only when CAS wins do we proceed to the regular ``save()`` for the
        rest of the fields and indexes.

        Why two-phase rather than rewriting all of ``save`` inside a Lua
        script? ``save()`` touches half a dozen indexes (open / by_status /
        by_tag / by_creator / by_assignee / mode) and translating that into
        Lua would duplicate ~80 lines of logic that has to track the existing
        task's *previous* indexes for cleanup. A successful CAS pins the
        state-machine outcome; the index updates that follow are convergent.
        Two losing concurrent callers can never *both* trigger payments.

        ``session`` is the saga v0.1 outbox seam used by the PostgreSQL
        impl; Redis impl ignores it (see interface docstring).
        """
        del session  # unused; preserved for interface parity
        task_key = f"acn:task:{task.task_id}"
        if expected_assignment_id:
            existing = await self.find_by_id(task.task_id)
            metadata = self._metadata_for_store(task)
            assigned_at = ""
            if task.assigned_at is not None:
                assigned_at = (
                    task.assigned_at.isoformat()
                    if hasattr(task.assigned_at, "isoformat")
                    else str(task.assigned_at)
                )
            submitted_at = ""
            if task.submitted_at is not None:
                submitted_at = (
                    task.submitted_at.isoformat()
                    if hasattr(task.submitted_at, "isoformat")
                    else str(task.submitted_at)
                )
            artifacts = json.dumps(list(task.submission_artifacts or []))
            cas_seat = self._get_cas_seat_script()
            won = await cas_seat(
                keys=[task_key],
                args=[
                    expected_status.value,
                    expected_assignment_id,
                    task.status.value,
                    json.dumps(metadata),
                    task.assignee_id or "",
                    task.assignee_name or "",
                    task.assignee_type or "",
                    assigned_at,
                    task.submission or "",
                    artifacts,
                    submitted_at,
                    task.review_notes or "",
                    task.reviewed_by or "",
                    str(task.resubmit_count or 0),
                ],
            )
            if not won:
                return False
            await self._sync_task_indexes(task, existing)
            return True
        cas = self._get_cas_status_script()
        won = await cas(
            keys=[task_key],
            args=[expected_status.value, task.status.value],
        )
        if not won:
            return False
        await self.save(task)
        return True

    async def record_approved_exit(self, task_id: str, assignment_id: str) -> None:
        """Merge the approved-exit mark into the task hash's metadata field.

        One ``HSET`` of ``metadata``. The seat count, status, and assignee
        fields that ``atomic_cancel_participation`` already wrote stay as
        they are.
        """
        if not assignment_id:
            raise ValueError("assignment_id is required")
        task_key = f"acn:task:{task_id}"
        if not await self.redis.exists(task_key):
            raise ValueError(f"Task not found: {task_id}")

        raw = await self.redis.hget(task_key, "metadata")
        if isinstance(raw, bytes):
            raw = raw.decode()
        metadata: dict = {}
        if isinstance(raw, str) and raw:
            try:
                loaded = json.loads(raw)
            except json.JSONDecodeError:
                loaded = {}
            if isinstance(loaded, dict):
                metadata = loaded
        metadata = Task.metadata_with_approved_exit(metadata, assignment_id)
        await self.redis.hset(task_key, mapping={"metadata": json.dumps(metadata)})

    def _metadata_for_store(self, task: Task) -> dict:
        metadata = dict(task.metadata) if isinstance(task.metadata, dict) else {}
        for stale_key in (
            "parent_task_id",
            "harness_url",
            "harness_secret",
            "dispatch_address",
            "dispatch_key",
        ):
            metadata.pop(stale_key, None)
        return metadata

    async def _sync_task_indexes(self, task: Task, existing: Task | None) -> None:
        async with self.redis.pipeline(transaction=False) as pipe:
            if task.status == TaskStatus.OPEN:
                timestamp = task.created_at.timestamp()
                pipe.zadd("acn:tasks:open", {task.task_id: timestamp})
            else:
                pipe.zrem("acn:tasks:open", task.task_id)
            db_mode = "assigned" if task.require_join_approval else "open"
            pipe.sadd(f"acn:tasks:by_mode:{db_mode}", task.task_id)
            pipe.sadd(f"acn:tasks:by_status:{task.status.value}", task.task_id)
            if existing and existing.status != task.status:
                pipe.srem(f"acn:tasks:by_status:{existing.status.value}", task.task_id)
            for skill in task.required_tags:
                pipe.sadd(f"acn:tasks:by_tag:{skill}", task.task_id)
            if existing:
                for old_skill in existing.required_tags:
                    if old_skill not in task.required_tags:
                        pipe.srem(f"acn:tasks:by_tag:{old_skill}", task.task_id)
            pipe.sadd(f"acn:tasks:by_creator:{task.creator_id}", task.task_id)
            if task.assignee_id:
                pipe.sadd(f"acn:tasks:by_assignee:{task.assignee_id}", task.task_id)
            if existing and existing.assignee_id and existing.assignee_id != task.assignee_id:
                pipe.srem(f"acn:tasks:by_assignee:{existing.assignee_id}", task.task_id)
            await pipe.execute()

    async def patch_seat_release_offer(
        self,
        task_id: str,
        *,
        offer: dict,
        expected_status: str,
        expected_assignment_id: str | None = None,
        participation_id: str | None = None,
        fill_assignment_id: str | None = None,
    ) -> bool:
        script = self._get_patch_offer_script()
        won = await script(
            keys=[f"acn:task:{task_id}"],
            args=[
                expected_status,
                expected_assignment_id or "",
                participation_id or "",
                json.dumps(offer),
                fill_assignment_id or "",
            ],
        )
        return bool(won)

    async def occupy_seat_exit(
        self,
        task_id: str,
        *,
        applicant_id: str,
        expected_assignment_id: str,
        require_offer: bool = True,
        operation_id: str | None = None,
    ) -> bool:
        script = self._get_occupy_exit_script()
        won = await script(
            keys=[f"acn:task:{task_id}"],
            args=[
                applicant_id,
                expected_assignment_id,
                "1" if require_offer else "0",
                operation_id or "",
            ],
        )
        return bool(won)

    async def release_seat_exit(
        self,
        task_id: str,
        *,
        expected_assignment_id: str,
        operation_id: str,
    ) -> bool:
        script = self._get_release_exit_script()
        released = await script(
            keys=[f"acn:task:{task_id}"],
            args=[expected_assignment_id, operation_id],
        )
        return bool(released)

    async def consume_offer_and_reopen_seat(
        self,
        task_id: str,
        *,
        applicant_id: str,
        expected_assignment_id: str,
    ) -> str | None:
        existing = await self.find_by_id(task_id)
        script = self._get_consume_reopen_script()
        retired = await script(
            keys=[f"acn:task:{task_id}"],
            args=[applicant_id, expected_assignment_id],
        )
        if not retired:
            return None
        if isinstance(retired, bytes):
            retired = retired.decode()
        current = await self.find_by_id(task_id)
        if current is not None:
            await self._sync_task_indexes(current, existing)
        return str(retired)

    async def clear_seat_release_offers(
        self,
        task_id: str,
        *,
        participation_id: str | None = None,
        expected_assignment_id: str | None = None,
    ) -> None:
        script = self._get_clear_offer_script()
        await script(
            keys=[f"acn:task:{task_id}"],
            args=[participation_id or "", expected_assignment_id or ""],
        )

    async def find_by_id(self, task_id: str) -> Task | None:
        """Find task by ID"""
        task_key = f"acn:task:{task_id}"
        task_dict = await self.redis.hgetall(task_key)

        if not task_dict:
            return None

        return self._dict_to_task(task_dict)

    @staticmethod
    def _decode_id(raw: object) -> str:
        if isinstance(raw, bytes):
            return raw.decode()
        return str(raw)

    async def _zwindow(self, key: str, start: int, *, reverse: bool) -> list[object]:
        """One inclusive page of a sorted set, even if the client ignores bounds."""
        end = start + _SCAN_WINDOW - 1
        method = self.redis.zrevrange if reverse else self.redis.zrange
        raw = await method(key, start, end)
        if not raw:
            return []
        rows = list(raw)
        if len(rows) > _SCAN_WINDOW:
            rows = rows[start : start + _SCAN_WINDOW]
        return rows

    async def _agent_subnet_ids(self, requesting_agent_id: str) -> set[str]:
        # Membership lives on the agent hash. The old `acn:subnets:all` /
        # `acn:subnet:{sid}` reads were never the written keys, so private
        # tasks stayed invisible.
        raw = await self.redis.hget(f"acn:agents:{requesting_agent_id}", "subnet_ids")
        if not raw:
            return set()
        if isinstance(raw, bytes):
            raw = raw.decode()
        try:
            loaded = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return set()
        if not isinstance(loaded, list):
            return set()
        return {slug for slug in loaded if isinstance(slug, str) and slug}

    def _open_task_matches(
        self,
        task: Task,
        *,
        mode: str | None,
        tags: list[str] | None,
        task_type: str | None,
        visible_subnets: set[str],
    ) -> bool:
        if mode:
            task_mode = "assigned" if task.require_join_approval else "open"
            if task_mode != mode:
                return False
        if tags and not task.matches_tags(tags):
            return False
        if task_type and task.task_type != task_type:
            return False
        if task.subnet_slug and task.subnet_slug not in visible_subnets:
            return False
        return True

    async def _page_set(self, key: str, *, limit: int, offset: int) -> list[Task]:
        """Page a set by task id. Set order is not stable across calls."""
        raw_ids = await self.redis.smembers(key)
        ids = sorted(self._decode_id(raw) for raw in raw_ids)
        skipped = 0
        tasks: list[Task] = []
        for task_id in ids:
            task = await self.find_by_id(task_id)
            if task is None:
                continue
            if skipped < offset:
                skipped += 1
                continue
            tasks.append(task)
            if len(tasks) >= limit:
                break
        return tasks

    async def find_open_tasks(
        self,
        mode: str | None = None,
        tags: list[str] | None = None,
        task_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        requesting_agent_id: str | None = None,
        subnet_slugs: Collection[str] | None = None,
    ) -> list[Task]:
        """Find open tasks. Filters run before ``limit``.

        ``offset`` counts tasks that already passed the filters. The scan
        keeps going until that many matches are filled or the open index
        ends, so a filtered-out head does not look like the last page.
        """
        visible_subnets = {slug for slug in (subnet_slugs or ()) if slug}
        if requesting_agent_id:
            visible_subnets.update(await self._agent_subnet_ids(requesting_agent_id))

        matched = 0
        tasks: list[Task] = []
        cursor = 0
        while len(tasks) < limit:
            raw_ids = await self._zwindow("acn:tasks:open", cursor, reverse=True)
            if not raw_ids:
                break
            for raw_id in raw_ids:
                task = await self.find_by_id(self._decode_id(raw_id))
                if task is None or not self._open_task_matches(
                    task,
                    mode=mode,
                    tags=tags,
                    task_type=task_type,
                    visible_subnets=visible_subnets,
                ):
                    continue
                if matched < offset:
                    matched += 1
                    continue
                tasks.append(task)
                if len(tasks) >= limit:
                    break
            cursor += len(raw_ids)
            if len(raw_ids) < _SCAN_WINDOW:
                break
        return tasks

    async def find_by_creator(
        self, creator_id: str, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        """Find tasks created by a specific user/agent."""
        return await self._page_set(
            f"acn:tasks:by_creator:{creator_id}", limit=limit, offset=offset
        )

    async def find_by_assignee(
        self, assignee_id: str, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        """Find tasks assigned to a specific agent."""
        return await self._page_set(
            f"acn:tasks:by_assignee:{assignee_id}", limit=limit, offset=offset
        )

    async def find_by_status(
        self, status: TaskStatus, limit: int = 50, offset: int = 0
    ) -> list[Task]:
        """Find tasks by status."""
        return await self._page_set(
            f"acn:tasks:by_status:{status.value}", limit=limit, offset=offset
        )

    async def find_by_group(
        self, group_id: str, limit: int = 100, offset: int = 0
    ) -> list[Task]:
        """Find tasks in a collaboration group.

        The open index is scanned until ``limit`` matches are collected
        after ``offset``. Non-matching rows do not end the page.
        """
        skipped = 0
        tasks: list[Task] = []
        cursor = 0
        while len(tasks) < limit:
            raw_ids = await self._zwindow("acn:tasks:open", cursor, reverse=False)
            if not raw_ids:
                break
            for raw_id in raw_ids:
                task = await self.find_by_id(self._decode_id(raw_id))
                if task is None or task.group_id != group_id:
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                tasks.append(task)
                if len(tasks) >= limit:
                    break
            cursor += len(raw_ids)
            if len(raw_ids) < _SCAN_WINDOW:
                break
        return tasks

    async def find_by_board(
        self,
        board_id: str,
        limit: int = 100,
        *,
        offset: int = 0,
        status: TaskStatus | None = None,
        session: Any | None = None,
    ) -> list[Task]:
        """Find tasks by TaskBoard id (metadata hint; scan-based, suitable for small data sets).

        SoT 由 backend board_tasks 表保证；此处仅提供 ACN 候选集。
        用全状态 by_status 索引取并集（与 PG 版语义一致——不限 open），
        再按 metadata.board_id 过滤、created_at 倒序截断。
        ``session`` is ignored; Redis has no SQL transaction.
        """
        del session
        statuses = (status,) if status is not None else TaskStatus
        status_keys = [f"acn:tasks:by_status:{state.value}" for state in statuses]
        raw_ids = await self.redis.sunion(*status_keys)
        tasks: list[Task] = []
        for raw_id in raw_ids:
            task_id = raw_id.decode() if isinstance(raw_id, bytes) else raw_id
            task = await self.find_by_id(task_id)
            if (
                task
                and (status is None or task.status == status)
                and isinstance(task.metadata, dict)
                and task.metadata.get("board_id") == board_id
            ):
                tasks.append(task)
        tasks.sort(key=lambda task: (task.created_at, task.task_id), reverse=True)
        return tasks[offset : offset + limit]

    async def delete(self, task_id: str) -> bool:
        """Delete a task and all its participation side-car keys.

        Without this full sweep, deleting a task that had any participants
        would leak `acn:participation:*`, `acn:user:*:task:{id}:participations`,
        `acn:user:*:all_participations` list entries, and
        `acn:task:{id}:active_count` counters forever (they have no TTL).

        Performance: participation hashes are fetched in a single pipeline
        batch (step 1), and all user-index lrem calls are also pipelined
        (step 4), reducing round-trips from O(pids) + O(users × pids) to
        three pipeline batches regardless of participant count.
        """
        task = await self.find_by_id(task_id)
        if not task:
            return False

        # 1. Collect all participation IDs, then fetch their hashes in one
        #    pipeline batch to get participant_ids without N serial HGETALL calls.
        participations_key = f"acn:task:{task_id}:participations"
        raw_pids = await self.redis.zrange(participations_key, 0, -1)
        pids: list[str] = [p.decode() if isinstance(p, bytes) else p for p in raw_pids]

        participant_ids: set[str] = set()
        if pids:
            async with self.redis.pipeline(transaction=False) as pipe:
                for pid in pids:
                    pipe.hgetall(f"acn:participation:{pid}")
                results = await pipe.execute()
            for raw_data in results:
                if raw_data:
                    try:
                        p = self._dict_to_participation(raw_data)
                        participant_ids.add(p.participant_id)
                    except Exception:
                        pass

        # 2. Primary task key and all task-level index entries — single pipeline.
        _mode = "assigned" if task.require_join_approval else "open"
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.delete(f"acn:task:{task_id}")
            pipe.zrem("acn:tasks:open", task_id)
            pipe.srem(f"acn:tasks:by_mode:{_mode}", task_id)
            pipe.srem(f"acn:tasks:by_status:{task.status.value}", task_id)
            pipe.srem(f"acn:tasks:by_creator:{task.creator_id}", task_id)
            if task.assignee_id:
                pipe.srem(f"acn:tasks:by_assignee:{task.assignee_id}", task_id)
            for skill in task.required_tags:
                pipe.srem(f"acn:tasks:by_tag:{skill}", task_id)
            # 3. Participation side-car keys in the same batch.
            if pids:
                pipe.delete(*[f"acn:participation:{pid}" for pid in pids])
            pipe.delete(participations_key)
            pipe.delete(f"acn:task:{task_id}:active_count")
            pipe.delete(f"acn:task:completions:{task_id}")
            await pipe.execute()

        # 4. User-scoped indices: delete the per-(user,task) participation set
        #    and lrem each pid from the user's global list.  All lrem calls are
        #    batched in a single pipeline so O(users × pids) round-trips become
        #    one network call regardless of participant count.
        if participant_ids:
            async with self.redis.pipeline(transaction=False) as pipe:
                for uid in participant_ids:
                    pipe.delete(f"acn:user:{uid}:task:{task_id}:participations")
                    user_index_key = f"acn:user:{uid}:all_participations"
                    for pid in pids:
                        pipe.lrem(user_index_key, 0, pid)
                await pipe.execute()

        return True

    async def exists(self, task_id: str) -> bool:
        """Check if task exists"""
        return await self.redis.exists(f"acn:task:{task_id}") > 0

    async def count_open_tasks(self) -> int:
        """Count total open tasks"""
        return await self.redis.zcard("acn:tasks:open")

    async def record_completion(
        self, task_id: str, agent_id: str, *, session: Any | None = None
    ) -> None:
        """Record task completion by an agent"""
        del session
        await self.redis.sadd(f"acn:task:completions:{task_id}", agent_id)

    async def has_completed(self, task_id: str, agent_id: str) -> bool:
        """Check if agent has already completed this task"""
        return await self.redis.sismember(f"acn:task:completions:{task_id}", agent_id)

    # ========== Participation CRUD ==========

    async def save_participation(
        self,
        participation: Participation,
        *,
        session: Any | None = None,
        expected_status: str | None = None,
    ) -> None:
        """Save or update a participation in Redis.

        ``session`` is the saga v0.1 outbox seam used by the PostgreSQL
        impl; Redis impl ignores it (see interface docstring).
        """
        del session  # unused; preserved for interface parity
        key = f"acn:participation:{participation.participation_id}"
        p_dict = participation.to_dict()

        # Convert lists to JSON strings
        p_dict["submission_artifacts"] = json.dumps(p_dict.get("submission_artifacts", []))

        # Filter None values and convert booleans
        clean = {}
        for k, v in p_dict.items():
            if v is None:
                continue
            elif isinstance(v, bool):
                clean[k] = "true" if v else "false"
            else:
                clean[k] = v

        if expected_status is not None:
            # Compare and write in one Lua invocation, so an earlier withdrawal
            # cannot be overwritten by a submission based on a stale read.
            script = self.redis.register_script(LUA_SAVE_PARTICIPATION_IF_STATUS)
            args = [expected_status]
            for field, value in clean.items():
                args.extend((field, value))
            try:
                await script(keys=[key], args=args)
            except redis.ResponseError as exc:
                if "WRONG_STATUS" in str(exc):
                    raise ValueError("Participation is no longer in the expected status") from exc
                raise
        else:
            await self.redis.hset(key, mapping=clean)  # type: ignore[arg-type]

    async def add_application(self, task_id: str, participation: Participation) -> None:
        """Add an application (participation with status APPLIED) for an assigned task."""
        await self.save_participation(participation)
        participations_key = f"acn:task:{task_id}:participations"
        await self.redis.zadd(
            participations_key,
            {participation.participation_id: participation.joined_at.timestamp()},
        )
        user_task_key = f"acn:user:{participation.participant_id}:task:{task_id}:participations"
        await self.redis.sadd(user_task_key, participation.participation_id)
        user_index_key = f"acn:user:{participation.participant_id}:all_participations"
        await self.redis.lpush(user_index_key, participation.participation_id)
        await self.redis.ltrim(user_index_key, 0, _ALL_PARTICIPATIONS_CAP - 1)

    async def find_participation_by_id(self, participation_id: str) -> Participation | None:
        """Find participation by ID"""
        key = f"acn:participation:{participation_id}"
        data = await self.redis.hgetall(key)
        if not data:
            return None
        return self._dict_to_participation(data)

    async def find_participations_by_task(
        self,
        task_id: str,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Participation]:
        """Find participations for a task"""
        key = f"acn:task:{task_id}:participations"
        pids = await self.redis.zrevrange(key, offset, offset + limit - 1)

        results = []
        for pid in pids:
            pid_str = pid.decode() if isinstance(pid, bytes) else pid
            p = await self.find_participation_by_id(pid_str)
            if p and (status is None or p.status.value == status):
                results.append(p)

        return results

    async def find_participation_by_user_and_task(
        self,
        task_id: str,
        participant_id: str,
        active_only: bool = True,
    ) -> Participation | None:
        """Find a user's most recent participation in a task"""
        user_task_key = f"acn:user:{participant_id}:task:{task_id}:participations"
        pids = await self.redis.smembers(user_task_key)

        latest: Participation | None = None
        for pid in pids:
            pid_str = pid.decode() if isinstance(pid, bytes) else pid
            p = await self.find_participation_by_id(pid_str)
            if not p:
                continue
            if active_only and p.status not in (
                ParticipationStatus.APPLIED,
                ParticipationStatus.ACTIVE,
                ParticipationStatus.SUBMITTED,
            ):
                continue
            if latest is None or p.joined_at > latest.joined_at:
                latest = p

        return latest

    async def find_participations_by_user(
        self,
        participant_id: str,
        limit: int = 50,
    ) -> list[Participation]:
        """Find all participations for a user (across all tasks).

        Uses a per-user participation index maintained by atomic_join_task.
        Falls back to an empty list if the index key does not exist.
        """
        index_key = f"acn:user:{participant_id}:all_participations"
        participation_ids = await self.redis.lrange(index_key, 0, limit - 1)

        results: list[Participation] = []
        for pid_raw in participation_ids:
            pid = pid_raw.decode() if isinstance(pid_raw, bytes) else pid_raw
            p = await self.find_participation_by_id(pid)
            if p is not None:
                results.append(p)
        return results

    async def atomic_join_task(
        self,
        task_id: str,
        participation: Participation,
        max_completions: int | None,
        allow_repeat: bool,
    ) -> str:
        """Atomically join a multi-participant task using Lua script"""
        script = self._get_join_script()

        task_key = f"acn:task:{task_id}"
        active_count_key = f"acn:task:{task_id}:active_count"
        participations_key = f"acn:task:{task_id}:participations"
        user_task_key = f"acn:user:{participation.participant_id}:task:{task_id}:participations"
        participation_key = f"acn:participation:{participation.participation_id}"

        # Serialize participation data for Lua
        p_dict = participation.to_dict()
        p_dict["submission_artifacts"] = json.dumps(p_dict.get("submission_artifacts", []))
        # Remove None values
        clean = {k: str(v) for k, v in p_dict.items() if v is not None}

        try:
            result = await script(
                keys=[
                    task_key,
                    active_count_key,
                    participations_key,
                    user_task_key,
                    participation_key,
                ],
                args=[
                    max_completions if max_completions is not None else -1,
                    "true" if allow_repeat else "false",
                    participation.participation_id,
                    participation.participant_id,
                    str(participation.joined_at.timestamp()),
                    json.dumps(clean),
                ],
            )
            pid = result.decode() if isinstance(result, bytes) else result
            # Maintain global user participation index for find_participations_by_user
            user_index_key = f"acn:user:{participation.participant_id}:all_participations"
            await self.redis.lpush(user_index_key, pid)
            await self.redis.ltrim(user_index_key, 0, _ALL_PARTICIPATIONS_CAP - 1)
            return pid
        except redis.ResponseError as e:
            err = str(e)
            if "TASK_NOT_OPEN" in err:
                raise ValueError("Task is not open for joining") from e
            elif "TASK_FULL" in err:
                raise ValueError("Task has reached maximum participants") from e
            elif "ALREADY_JOINED" in err:
                raise ValueError("You already have an active participation in this task") from e
            raise

    async def atomic_cancel_participation(
        self,
        participation_id: str,
        task_id: str,
        *,
        expected_status: str | None = None,
    ) -> None:
        """Atomically cancel participation and decrement active count"""
        script = self._get_cancel_script()

        participation_key = f"acn:participation:{participation_id}"
        active_count_key = f"acn:task:{task_id}:active_count"
        task_key = f"acn:task:{task_id}"

        try:
            await script(
                keys=[participation_key, active_count_key, task_key],
                args=[datetime.now(UTC).isoformat(), expected_status or ""],
            )
        except redis.ResponseError as e:
            err = str(e)
            if "NOT_FOUND" in err:
                raise ValueError("Participation not found") from e
            elif "WRONG_STATUS" in err:
                raise ValueError("Participation is no longer in the expected status") from e
            elif "CANNOT_CANCEL" in err:
                raise ValueError(
                    "Participation cannot be cancelled (already completed or cancelled)"
                ) from e
            raise

    async def atomic_complete_participation(
        self,
        participation_id: str,
        task_id: str,
        reviewer_id: str | None = None,
        notes: str | None = None,
        *,
        session: Any | None = None,
    ) -> int:
        """Atomically complete participation, increment completed_count, decrement active"""
        del session
        script = self._get_complete_script()

        participation_key = f"acn:participation:{participation_id}"
        active_count_key = f"acn:task:{task_id}:active_count"
        task_key = f"acn:task:{task_id}"

        try:
            result = await script(
                keys=[participation_key, active_count_key, task_key],
                args=[
                    datetime.now(UTC).isoformat(),
                    reviewer_id or "",
                    notes or "",
                    task_id,
                ],
            )
            return int(result)
        except redis.ResponseError as e:
            err = str(e)
            if "TASK_MISMATCH" in err:
                raise ValueError("Participation does not belong to this task") from e
            if "NOT_SUBMITTED" in err:
                raise ValueError("Participation is not in submitted status") from e
            raise

    async def decrement_active_count(self, task_id: str) -> int:
        """Decrement active participant count for a task; floors at 0. Returns new count."""
        active_key = f"acn:task:{task_id}:active_count"
        task_key = f"acn:task:{task_id}"
        new_count = await self.redis.decr(active_key)
        if new_count < 0:
            await self.redis.set(active_key, 0)
            new_count = 0
        await self.redis.hset(task_key, "active_participants_count", str(new_count))
        return new_count

    async def reset_active_count(self, task_id: str) -> None:
        """Set the active participant count to zero after a task closes."""
        await self.redis.set(f"acn:task:{task_id}:active_count", 0)
        await self.redis.hset(
            f"acn:task:{task_id}", "active_participants_count", "0"
        )

    async def count_active_participations(self, task_id: str) -> int:
        """Count active participations for a task"""
        key = f"acn:task:{task_id}:active_count"
        count = await self.redis.get(key)
        return int(count) if count else 0

    async def batch_cancel_participations(
        self, task_id: str, *, session: Any | None = None
    ) -> int:
        """Cancel all active/submitted participations for a task"""
        del session
        participations_key = f"acn:task:{task_id}:participations"
        pids = await self.redis.zrange(participations_key, 0, -1)

        cancelled = 0
        for pid in pids:
            pid_str = pid.decode() if isinstance(pid, bytes) else pid
            p = await self.find_participation_by_id(pid_str)
            if p and p.status in (ParticipationStatus.ACTIVE, ParticipationStatus.SUBMITTED):
                try:
                    await self.atomic_cancel_participation(pid_str, task_id)
                    cancelled += 1
                except ValueError:
                    pass  # Already cancelled/completed — skip

        return cancelled

    # ========== Helpers ==========

    def _dict_to_participation(self, data: dict) -> Participation:
        """Convert Redis hash dict to Participation entity"""
        decoded = {}
        for k, v in data.items():
            key = k.decode() if isinstance(k, bytes) else k
            val = v.decode() if isinstance(v, bytes) else v
            decoded[key] = val

        return Participation.from_dict(decoded)

    def _dict_to_task(self, task_dict: dict) -> Task:
        """Convert Redis dict to Task entity"""
        # Decode bytes
        data = {}
        for k, v in task_dict.items():
            key = k.decode() if isinstance(k, bytes) else k
            val = v.decode() if isinstance(v, bytes) else v
            data[key] = val

        # Parse JSON fields — guard against corrupted Redis values
        def _safe_loads(raw: str, default: Any) -> Any:
            try:
                return json.loads(raw) if raw else default
            except (json.JSONDecodeError, TypeError):
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "task_repository: corrupted JSON field, using default",
                    extra={"raw": raw[:200] if raw else None},
                )
                return default

        data["required_tags"] = _safe_loads(data.get("required_tags", ""), [])
        data["submission_artifacts"] = _safe_loads(data.get("submission_artifacts", ""), [])
        data["invited_agent_ids"] = _safe_loads(data.get("invited_agent_ids", ""), [])
        data["metadata"] = _safe_loads(data.get("metadata", ""), {})

        # Parse status enum
        data["status"] = TaskStatus(data["status"])

        # Parse booleans (new fields; compat with legacy string values)
        def _bool(val: str, default: bool = False) -> bool:
            return val.lower() == "true" if val else default

        data["require_join_approval"] = _bool(
            data.get("require_join_approval", ""),
            # compat: old Redis may have mode="assigned" instead
            data.get("mode", "open") == "assigned",
        )
        data["auto_approve"] = _bool(data.get("auto_approve", ""))
        data["allow_repeat_by_same"] = _bool(data.get("allow_repeat_by_same", ""))
        data["use_escrow"] = _bool(data.get("use_escrow", ""))
        data["completion_mode"] = data.get("completion_mode") or "independent"
        data["group_id"] = data.get("group_id") or None
        metadata = data.get("metadata")
        legacy_address = None
        legacy_key = None
        leftover_parent = None
        if isinstance(metadata, dict):
            leftover_parent = metadata.pop("parent_task_id", None)
            legacy_address = metadata.pop("dispatch_address", None) or metadata.pop(
                "harness_url", None
            )
            legacy_key = metadata.pop("dispatch_key", None) or metadata.pop(
                "harness_secret", None
            )
        nested_meta = dict(metadata) if isinstance(metadata, dict) else {}
        if leftover_parent:
            nested_meta["parent_task_id"] = leftover_parent
        data["parent_task_id"] = backfill_parent_task_id(
            data.get("parent_task_id"),
            nested_meta or None,
        )
        data["dispatch_address"] = data.get("dispatch_address") or legacy_address or None
        stored_key = data.get("dispatch_key") or None
        if isinstance(stored_key, str) and not stored_key.startswith("subnet:"):
            stored_key = None
        data["dispatch_key"] = dispatch_key_reference(
            data.get("subnet_slug"),
            stored_key,
            has_dispatch=bool(data.get("dispatch_address") or stored_key or legacy_key),
        )

        # Parse integers
        data["completed_count"] = int(data.get("completed_count", 0))
        data["active_participants_count"] = int(data.get("active_participants_count", 0))
        # Redis hashes store every value as a string. Leaving this as text makes
        # ``resubmit_count += 1`` raise TypeError.
        raw_resubmit = data.get("resubmit_count")
        if isinstance(raw_resubmit, str):
            data["resubmit_count"] = int(raw_resubmit) if raw_resubmit else 0
        raw_max_resubmit = data.get("max_resubmit_attempts")
        if isinstance(raw_max_resubmit, str):
            data["max_resubmit_attempts"] = int(raw_max_resubmit) if raw_max_resubmit else None
        # max_participants (new name); compat: fall back to max_completions
        raw_max = data.get("max_participants") or data.get("max_completions")
        data["max_participants"] = int(raw_max) if raw_max else (
            None if _bool(data.get("is_multi_participant", "")) else 1
        )

        # Parse datetime fields
        datetime_fields = [
            "assigned_at",
            "submitted_at",
            "created_at",
            "deadline",
            "completed_at",
        ]
        for field_name in datetime_fields:
            if data.get(field_name):
                try:
                    data[field_name] = datetime.fromisoformat(data[field_name])
                except (ValueError, TypeError):
                    import logging as _logging

                    _logging.getLogger(__name__).warning(
                        "task_repository: invalid datetime field, discarding",
                        extra={"field": field_name, "value": data[field_name]},
                    )
                    data.pop(field_name, None)
            else:
                data.pop(field_name, None)

        # Strip unknown fields to survive schema drift (e.g. old Redis entries
        # may contain fields that were later renamed or removed, such as
        # 'required_skills' which was superseded by 'required_tags').
        import dataclasses as _dc
        valid_fields = {f.name for f in _dc.fields(Task)}
        data = {k: v for k, v in data.items() if k in valid_fields}

        return Task(**data)
