"""Async orchestration for a claimed recognition job; transport is injected."""

import asyncio
import copy
import unicodedata
import uuid
from weakref import WeakKeyDictionary

_SEMAPHORES = WeakKeyDictionary()


def _has_visible_data(observation):
    if not isinstance(observation, dict):
        return False
    if observation.get("winner") in ("blue", "red") or observation.get("duration_seconds") is not None:
        return True
    players = observation.get("players")
    return isinstance(players, list) and any(isinstance(p, dict) and any(p.get(k) is not None for k in ("name", "champion", "kills", "deaths", "assists", "cs", "gold")) for p in players)


def _disagrees(observations, resolver=None):
    values, slots, sides, positions, seen_names = {}, {}, {}, {}, {}
    rosters = {"blue": [], "red": []}
    for data in observations.values():
        if not isinstance(data, dict):
            continue
        for field in ("winner", "duration_seconds"):
            if data.get(field) is not None:
                values.setdefault((field,), set()).add(data[field])
        model_slots, model_users = set(), set()
        model_rosters = {"blue": set(), "red": set()}
        for player in data.get("players", []):
            if not isinstance(player, dict):
                continue
            side, position = player.get("side"), player.get("position")
            name, champion = player.get("name"), player.get("champion")
            if not any(player.get(k) is not None for k in ("name", "champion", "kills", "deaths", "assists", "cs", "gold")):
                continue
            if isinstance(name, str) and name:
                normalized = unicodedata.normalize("NFKC", name).strip().casefold()
                seen_names.setdefault(normalized, set()).add(side)
            resolved = resolver(player) if resolver else None
            uid = resolved.get("user_id") if isinstance(resolved, dict) else None
            if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0 or side not in ("blue", "red"):
                return True
            if uid in model_users:
                return True
            model_users.add(uid)
            model_rosters[side].add(uid)
            sides.setdefault(uid, set()).add(side)
            if position:
                slot = (side, "position", position)
                if slot in model_slots:
                    return True
                model_slots.add(slot)
                slots.setdefault(slot, set()).add(uid)
                positions.setdefault(uid, set()).add(position)
            if isinstance(champion, str) and champion:
                slot = (side, "champion", unicodedata.normalize("NFKC", champion).strip().casefold())
                if slot in model_slots:
                    return True
                model_slots.add(slot)
                slots.setdefault(slot, set()).add(uid)
            key = ("user", uid)
            for field in ("champion", "kills", "deaths", "assists", "cs", "gold"):
                value = player.get(field)
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    values.setdefault((*key, field), set()).add(value.casefold() if isinstance(value, str) else value)
        for side, roster in model_rosters.items():
            if roster:
                rosters[side].append(frozenset(roster))
    if any(len(set(roster)) > 1 for roster in rosters.values()):
        return True
    return any(len(items) > 1 for group in (values, slots, sides, positions, seen_names) for items in group.values())


class NanProcessor:
    def __init__(self, store, client, consensus, error_type, fallback_model="deepseek-v4-flash", identity_matcher=None, sanitizer=None):
        self.store, self.client, self.consensus, self.error_type = store, client, consensus, error_type
        self.fallback_model = fallback_model
        self.identity_matcher = identity_matcher
        self.sanitizer = sanitizer

    async def propose_result(self, guild_id, job_id, actor_id, matches):
        """Propose, never confirm, an agreed result through the match engine."""
        data = await asyncio.to_thread(self.store.result_for_participant, guild_id, job_id, actor_id)
        winner = data["result"].get("winner")
        if winner not in ("blue", "red"):
            raise ValueError("No agreed winner")
        side = data["blue_side"] if winner == "blue" else ("a" if data["blue_side"] == "b" else "b")
        return await asyncio.to_thread(matches.report, guild_id, data["game_id"], actor_id, side, request_key=f"nan:{job_id}", expected_revision=data["revision"])

    async def rematch(self, guild_id, job_id, actor_id):
        data = await asyncio.to_thread(self.store.result_for_participant, guild_id, job_id, actor_id)
        if not self.identity_matcher:
            return data
        lineup = await asyncio.to_thread(self.store.identity_context, guild_id, data["game_id"])
        rejections = await asyncio.to_thread(self.store.rejected_names, guild_id, job_id)
        if data.get("models"):
            updated = self.consensus(data["observations"], models=data["models"], resolver=lambda player: self.identity_matcher(player, lineup))
            if "fallback_winner" in data["result"]:
                updated["fallback_winner"] = data["result"]["fallback_winner"]
            for key in ("fallback_suggestion", "primary_suggestions", "requires_manual_review"):
                if key in data["result"]:
                    updated[key] = data["result"][key]
        else:
            updated = copy.deepcopy(data["result"])
        for player in updated.get("players", []):
            if "identity" not in player:
                player["identity"] = self.identity_matcher(player, lineup)
            name, candidate = player.get("name"), player["identity"].get("candidate")
            if isinstance(name, str) and candidate and (candidate, unicodedata.normalize("NFKC", name).strip().casefold()) in rejections:
                player["identity"] = {"user_id": None, "reason": "rejected", "candidate": None}
        if updated != data["result"]:
            if not await asyncio.to_thread(self.store.replace_result, guild_id, job_id, actor_id, data["result"], updated):
                raise ValueError("Recognition changed; retry")
            data["result"] = updated
        return data

    async def process(self, job_id, now=None):
        job = await asyncio.to_thread(self.store.claim, job_id, now)
        if not job:
            return False
        models, image = job["models"], job["image"]
        loop = asyncio.get_running_loop()
        semaphore = _SEMAPHORES.setdefault(loop, asyncio.Semaphore(3))

        async def run(model):
            async with semaphore:
                lease = uuid.uuid4().hex
                if not await asyncio.to_thread(self.store.acquire_lease, job_id, lease):
                    return None, True, "busy"
                try:
                    if not await asyncio.to_thread(self.store.still_authorized, job_id, models, now, model == self.fallback_model):
                        return None, False, "policy"
                    if not await asyncio.to_thread(self.store.begin_call, job_id, lease, model, now):
                        return None, False, "policy"
                    result = await self.client.analyze(model, image, authorized=True)
                    await asyncio.to_thread(self.store.record_call_usage, lease, result.get("_usage") if isinstance(result, dict) else None)
                    if self.sanitizer:
                        result = self.sanitizer(result)
                    return result, False, None
                except self.error_type as error:
                    return None, bool(error.retryable), getattr(error, "code", "unknown")
                except (ValueError, TypeError):
                    return None, False, "invalid"
                finally:
                    await asyncio.to_thread(self.store.release_lease, lease)

        try:
            try:
                await self.client.verify_models(models)
            except self.error_type as error:
                await asyncio.to_thread(self.store.fail, job_id, bool(error.retryable), now, getattr(error, "code", "model-catalog"))
                return False
            tasks = [asyncio.create_task(run(model)) for model in models]
            try:
                responses = await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                waiting = asyncio.gather(*tasks, return_exceptions=True)
                while True:
                    try:
                        await asyncio.shield(waiting)
                        break
                    except asyncio.CancelledError:
                        if waiting.cancelled():
                            break
                raise
            observations = {model: response for model, (response, _, _) in zip(models, responses) if response is not None}
            lineup = await asyncio.to_thread(self.store.identity_context, job["guild_id"], job["game_id"]) if self.identity_matcher else None
            resolver = (lambda player: self.identity_matcher(player, lineup)) if lineup is not None else None
            result = self.consensus(observations, models=models, resolver=resolver)
            if self.identity_matcher:
                for player in result["players"]:
                    if "identity" not in player:
                        player["identity"] = self.identity_matcher(player, lineup)
            systemic_error = any(code in (400, 401, 402, 403, "credentials", "policy", "invalid") or (code == 429 and not retryable) for _, retryable, code in responses)
            useful_primary = any(_has_visible_data(response) for response in observations.values())
            if not useful_primary and any(code == "busy" for _, _, code in responses):
                await asyncio.to_thread(self.store.fail, job_id, True, now, "busy")
                return False
            if not useful_primary and any(code is not None for _, _, code in responses) and not systemic_error and job["fallback_enabled"]:
                try:
                    await self.client.verify_models([self.fallback_model])
                except self.error_type:
                    pass
                else:
                    if await asyncio.to_thread(self.store.reserve_fallback, job_id, now):
                        fallback, _, _ = await run(self.fallback_model)
                        if fallback is not None:
                            # A single fallback is a suggestion, not consensus.
                            observations[self.fallback_model] = fallback
                            result["fallback_winner"] = fallback.get("winner") if fallback.get("winner") in ("blue", "red") else None
                            result["fallback_suggestion"] = fallback
                            result["requires_manual_review"] = True
            if useful_primary and (_disagrees(observations, resolver) or result.get("winner") is None):
                result["primary_suggestions"] = observations.copy()
                result["requires_manual_review"] = True
            if not observations:
                retryable = any(retryable for _, retryable, _ in responses) and not systemic_error
                code = next((code for _, _, code in responses if code is not None), "no-observations")
                await asyncio.to_thread(self.store.fail, job_id, retryable, now, code)
                return False
            if not (result.get("winner") or result.get("fallback_suggestion") and _has_visible_data(result["fallback_suggestion"]) or useful_primary or result.get("players") or result.get("duration_seconds")):
                retryable = any(retryable for _, retryable, _ in responses) and not systemic_error
                await asyncio.to_thread(self.store.fail, job_id, retryable, now, "no-useful-data")
                return False
            return await asyncio.to_thread(self.store.save_result, job_id, observations, result)
        except asyncio.CancelledError:
            # Child requests keep their leases until their HTTP threads finish.
            finish = asyncio.create_task(asyncio.to_thread(self.store.fail, job_id, True, now, "cancelled"))
            while True:
                try:
                    await asyncio.shield(finish)
                    break
                except asyncio.CancelledError:
                    if finish.cancelled():
                        break
            raise
        except Exception:
            await asyncio.to_thread(self.store.fail, job_id, False, now)
            return False
