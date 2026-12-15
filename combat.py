"""Server-authoritative 6v6 combat simulation.

The server builds both teams from database/master data, simulates the
whole battle, and returns a battle_log the Unity client only plays back
as animation. Client-reported stats are never trusted.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field

AURA = {
    2: (0.08, 0.05, 0.00, 0, 0.00, 0),
    3: (0.10, 0.08, 0.05, 0, 0.00, 0),
    4: (0.13, 0.11, 0.08, 5, 0.00, 0),
    5: (0.16, 0.14, 0.11, 8, 0.05, 0),
    6: (0.20, 0.18, 0.15, 12, 0.08, 20),
}
ADVANTAGE = {("fire", "wind"), ("wind", "water"), ("water", "fire")}
DISADVANTAGE = {("wind", "fire"), ("water", "wind"), ("fire", "water")}


@dataclass
class Status:
    type: str
    turns: int
    multiplier: float = 0.0
    percent: float = 0.0
    amount: float = 0.0
    source_atk: float = 0.0


@dataclass
class Unit:
    unit_id: str
    name: str
    side: str               # "player" | "enemy"
    slot: int               # 1-2 front, 3-6 back
    element: str
    role: str
    max_hp: float
    atk: float
    defense: float
    spd: float
    crit_rate: float = 0.05
    crit_dmg: float = 0.50
    character_id: str = ""
    hp: float = 0.0
    shield: float = 0.0
    energy: float = 0.0
    gauge: float = 0.0
    statuses: list[Status] = field(default_factory=list)

    def __post_init__(self):
        if self.hp == 0.0:
            self.hp = self.max_hp

    @property
    def alive(self) -> bool:
        return self.hp > 0

    @property
    def front(self) -> bool:
        return self.slot <= 2

    def has(self, status_type: str) -> bool:
        return any(s.type == status_type for s in self.statuses)

    @property
    def effective_atk(self) -> float:
        modifier = 1.0
        for s in self.statuses:
            if s.type == "attack_up":
                modifier += s.percent
            elif s.type == "attack_down":
                modifier -= s.percent
        return self.atk * max(0.1, modifier)

    @property
    def effective_def(self) -> float:
        modifier = 1.0
        for s in self.statuses:
            if s.type == "defense_down":
                modifier -= s.percent
        return self.defense * max(0.0, modifier)

    @property
    def effective_spd(self) -> float:
        value = self.spd
        for s in self.statuses:
            if s.type == "speed_down":
                value -= s.amount
        return max(1.0, value)

    def add_status(self, status: Status) -> None:
        for existing in self.statuses:
            if existing.type == status.type:
                existing.turns = max(existing.turns, status.turns)
                existing.multiplier = max(existing.multiplier, status.multiplier)
                existing.percent = status.percent
                existing.amount = status.amount
                existing.source_atk = status.source_atk
                return
        self.statuses.append(status)

    def take_damage(self, amount: float) -> None:
        remaining = amount
        if self.shield > 0:
            absorbed = min(self.shield, remaining)
            self.shield -= absorbed
            remaining -= absorbed
        self.hp = max(0.0, self.hp - remaining)
        self.energy = min(100.0, self.energy + 10)

    def tick_statuses(self) -> float:
        dot = 0.0
        for status in self.statuses:
            if status.type in ("burn", "poison"):
                dot += status.source_atk * status.multiplier
            status.turns -= 1
        self.statuses = [s for s in self.statuses if s.turns > 0]
        if dot > 0 and self.alive:
            self.hp = max(0.0, self.hp - dot)
        return dot

    def snapshot(self) -> dict:
        return {
            "unitId": self.unit_id,
            "characterId": self.character_id,
            "name": self.name,
            "side": self.side,
            "slot": self.slot,
            "element": self.element,
            "role": self.role,
            "maxHp": round(self.max_hp),
            "hp": round(self.hp),
            "energy": round(self.energy),
        }


def apply_aura(units: list[Unit]) -> None:
    counts = Counter(u.element for u in units)
    hp_pct = atk_pct = def_pct = crit_bonus = 0.0
    spd_flat = start_energy = 0.0
    for count in counts.values():
        if count in AURA:
            hp, atk, dfn, spd, crit, energy = AURA[count]
            hp_pct += hp
            atk_pct += atk
            def_pct += dfn
            spd_flat += spd
            crit_bonus += crit
            start_energy += energy
    hp_pct, atk_pct, def_pct = min(hp_pct, 0.25), min(atk_pct, 0.22), min(def_pct, 0.18)
    for unit in units:
        unit.max_hp *= 1 + hp_pct
        unit.hp = unit.max_hp
        unit.atk *= 1 + atk_pct
        unit.defense *= 1 + def_pct
        unit.spd += spd_flat
        unit.crit_rate = min(1.0, unit.crit_rate + crit_bonus)
        unit.energy = min(100.0, unit.energy + start_energy)


def element_multiplier(attacker: str, defender: str) -> tuple[float, float]:
    if {attacker, defender} == {"light", "dark"}:
        return 1.30, 0.10
    if (attacker, defender) in ADVANTAGE:
        return 1.30, 0.10
    if (attacker, defender) in DISADVANTAGE:
        return 0.75, -0.05
    return 1.0, 0.0


class ServerBattle:
    """Simulates a full battle and records a playback log."""

    def __init__(self, player_team: list[Unit], enemy_team: list[Unit],
                 skills_by_character: dict, rng: random.Random | None = None):
        apply_aura(player_team)
        apply_aura(enemy_team)
        self.teams = {"player": player_team, "enemy": enemy_team}
        self.skills = skills_by_character
        self.rng = rng or random.Random()
        self.log: list[dict] = []
        self.turn = 0

    def run(self, max_turns: int = 300) -> dict:
        result = "draw"
        while self.turn < max_turns:
            actor = self.next_actor()
            if actor is None:
                break
            self.turn += 1
            self.execute_turn(actor)
            player_alive = any(u.alive for u in self.teams["player"])
            enemy_alive = any(u.alive for u in self.teams["enemy"])
            if player_alive and not enemy_alive:
                result = "victory"
                break
            if enemy_alive and not player_alive:
                result = "defeat"
                break
            if not player_alive and not enemy_alive:
                result = "draw"
                break
        return {
            "result": result,
            "victory": result == "victory",
            "turns": self.turn,
            "playerTeam": [u.snapshot() for u in self.teams["player"]],
            "enemyTeam": [u.snapshot() for u in self.teams["enemy"]],
            "battle_log": self.log,
        }

    def next_actor(self) -> Unit | None:
        units = [u for team in self.teams.values() for u in team if u.alive]
        if not units:
            return None
        for _ in range(10000):
            ready = None
            for unit in units:
                unit.gauge += unit.effective_spd
                if unit.gauge >= 1000 and (ready is None or unit.gauge > ready.gauge):
                    ready = unit
            if ready is not None:
                ready.gauge -= 1000
                return ready
        return None

    def execute_turn(self, actor: Unit) -> None:
        dot = actor.tick_statuses()
        if dot > 0:
            self.log.append({
                "turn": self.turn, "type": "status_damage",
                "actor": actor.unit_id, "damage": round(dot),
                "targetHpAfter": round(actor.hp),
                "statuses": [s.type for s in actor.statuses],
            })
        if not actor.alive or actor.has("freeze"):
            return
        if actor.energy >= 100 and not actor.has("silence"):
            if self.use_skill(actor, ultimate=True):
                return
        self.use_skill(actor, ultimate=False)
        actor.energy = min(100.0, actor.energy + 20)
        if actor.alive and actor.energy >= 100 and not actor.has("silence"):
            self.use_skill(actor, ultimate=True)

    def skill_for(self, actor: Unit, ultimate: bool) -> dict:
        if actor.character_id:
            skill = self.skills.get(actor.character_id, {}).get(
                "ultimate" if ultimate else "normal")
            if skill:
                return skill
        if ultimate:
            return {"id": "enemy_ultimate", "name": "ท่าไม้ตายศัตรู",
                    "target": "all_enemies",
                    "effects": [{"type": "damage", "multiplier": 1.8}]}
        return {"id": "basic", "name": "โจมตีปกติ", "target": "front_row",
                "effects": [{"type": "damage", "multiplier": 1.0}]}

    def use_skill(self, actor: Unit, ultimate: bool) -> bool:
        if ultimate:
            if actor.energy < 100:
                return False
            actor.energy = 0.0
        skill = self.skill_for(actor, ultimate)
        targets = self.select_targets(actor, skill.get("target", "front_row"))
        entry = {
            "turn": self.turn,
            "type": "ultimate" if ultimate else "attack",
            "actor": actor.unit_id,
            "actorName": actor.name,
            "side": actor.side,
            "skillId": skill.get("id"),
            "skillName": skill.get("name"),
            "targets": [],
        }
        bonus_effects = [e for e in skill.get("effects", [])
                         if e.get("type") == "bonus_vs_status"]
        for effect in skill.get("effects", []):
            if effect.get("type") == "bonus_vs_status":
                continue
            self.apply_effect(actor, targets, effect, bonus_effects, entry)
        self.log.append(entry)
        return True

    def select_targets(self, actor: Unit, target: str) -> list[Unit]:
        allies = [u for u in self.teams[actor.side] if u.alive]
        enemy_side = "enemy" if actor.side == "player" else "player"
        enemies = [u for u in self.teams[enemy_side] if u.alive]
        if target == "all_enemies":
            return enemies
        if target == "back_row":
            back = [u for u in enemies if not u.front]
            return back or enemies
        if target == "lowest_hp_enemy":
            return [min(enemies, key=lambda u: u.hp / u.max_hp)] if enemies else []
        if target == "random_enemy":
            return [self.rng.choice(enemies)] if enemies else []
        if target == "all_allies":
            return allies
        if target == "lowest_hp_ally":
            return [min(allies, key=lambda u: u.hp / u.max_hp)] if allies else []
        if target == "self":
            return [actor]
        taunting = [u for u in enemies if u.has("taunt")]
        if taunting:
            return taunting
        front = [u for u in enemies if u.front]
        return front or enemies

    def calculate_damage(self, attacker: Unit, defender: Unit,
                         multiplier: float) -> tuple[float, bool, bool]:
        element_mult, crit_bonus = element_multiplier(
            attacker.element, defender.element)
        defense_factor = 1000 / (1000 + defender.effective_def)
        random_factor = self.rng.uniform(0.95, 1.05)
        crit_rate = max(0.0, min(0.95, attacker.crit_rate + crit_bonus))
        is_crit = self.rng.random() < crit_rate
        crit_mult = 1 + attacker.crit_dmg if is_crit else 1.0
        damage = (attacker.effective_atk * multiplier * defense_factor
                  * element_mult * random_factor * crit_mult)
        return max(1.0, damage), is_crit, element_mult > 1.0

    def apply_effect(self, actor: Unit, targets: list[Unit], effect: dict,
                     bonus_effects: list[dict], entry: dict) -> None:
        effect_type = effect.get("type")
        if effect_type == "damage":
            for target in targets:
                for _ in range(max(1, effect.get("hits", 1))):
                    if not target.alive:
                        break
                    multiplier = effect.get("multiplier", 1.0)
                    for bonus in bonus_effects:
                        if target.has(bonus.get("status", "")):
                            multiplier *= 1 + bonus.get("percent", 0)
                    damage, is_crit, advantage = self.calculate_damage(
                        actor, target, multiplier)
                    target.take_damage(damage)
                    if not target.alive:
                        actor.energy = min(100.0, actor.energy + 15)
                    entry["targets"].append({
                        "target": target.unit_id,
                        "damage": round(damage),
                        "isCrit": is_crit,
                        "elementAdvantage": advantage,
                        "targetHpAfter": round(target.hp),
                        "targetEnergyAfter": round(target.energy),
                        "died": not target.alive,
                        "statuses": [s.type for s in target.statuses],
                    })
        elif effect_type == "heal":
            for target in targets:
                amount = actor.effective_atk * effect.get("multiplier", 0)
                target.hp = min(target.max_hp, target.hp + amount)
                entry["targets"].append({
                    "target": target.unit_id, "heal": round(amount),
                    "targetHpAfter": round(target.hp),
                })
        elif effect_type == "shield":
            for target in targets:
                amount = actor.effective_atk * effect.get("multiplier", 0)
                target.shield = min(target.max_hp, target.shield + amount)
                entry["targets"].append({
                    "target": target.unit_id, "shield": round(amount),
                })
        elif effect_type == "energy":
            for target in targets:
                target.energy = min(100.0, target.energy + effect.get("amount", 0))
        elif effect_type == "cleanse":
            debuffs = {"burn", "poison", "freeze", "silence",
                       "attack_down", "defense_down", "speed_down"}
            for target in targets:
                removed = 0
                kept = []
                for status in target.statuses:
                    if status.type in debuffs and removed < effect.get("count", 1):
                        removed += 1
                    else:
                        kept.append(status)
                target.statuses = kept
        elif effect_type == "taunt":
            actor.add_status(Status("taunt", effect.get("duration", 1)))
        elif effect_type in ("burn", "poison", "freeze", "silence", "attack_down",
                             "defense_down", "speed_down", "attack_up"):
            for target in targets:
                if not target.alive:
                    continue
                if self.rng.random() > effect.get("chance", 1.0):
                    continue
                target.add_status(Status(
                    type=effect_type,
                    turns=effect.get("duration", 1),
                    multiplier=effect.get("multiplier", 0.0),
                    percent=effect.get("percent", 0.0),
                    amount=effect.get("amount", 0.0),
                    source_atk=actor.effective_atk,
                ))
                entry["targets"].append({
                    "target": target.unit_id,
                    "appliedStatus": effect_type,
                    "statuses": [s.type for s in target.statuses],
                })
