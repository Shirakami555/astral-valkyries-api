"""Smoke tests: python test_main.py (uses a temporary database)."""
import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db")

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

main.init_db()
client = TestClient(main.app)


TOKENS = {}


def post(path, payload):
    headers = {}
    player_id = payload.get("player_id")
    if player_id in TOKENS:
        headers["Authorization"] = f"Bearer {TOKENS[player_id]}"
    response = client.post(path, json=payload, headers=headers)
    assert response.status_code == 200, (path, response.text)
    return response.json()


def login(name):
    response = client.post("/auth/device-login",
                           json={"device_id": f"device-{name}", "name": name})
    assert response.status_code == 200, response.text
    data = response.json()
    TOKENS[data["playerId"]] = data["token"]
    profile = client.get(f"/player/{data['playerId']}",
                         headers={"Authorization": f"Bearer {data['token']}"}).json()
    return {"playerId": data["playerId"],
            "starterInstanceIds": [c["instanceId"] for c in profile["characters"]]}


def main_test():
    assert client.get("/health").json()["characters"] == 66

    alice = login("Alice")
    bob = login("Bob")
    alice_id, bob_id = alice["playerId"], bob["playerId"]

    afk = post("/afk/claim", {"player_id": alice_id})
    assert afk["claimedHours"] > 0.9 and afk["rewards"]["gold"] > 0, afk

    level = post("/character/level-up", {
        "player_id": alice_id,
        "instance_id": alice["starterInstanceIds"][0],
        "levels": 5,
    })
    assert level["character"]["level"] == 6, level

    # Force pity to 49, next pull must be SSR, then ascend with a duplicate.
    with main.db() as conn:
        conn.execute(
            "INSERT INTO gacha_pity VALUES (?, 'standard', 49)", (alice_id,))
        conn.execute(
            "UPDATE players SET star_gem = 100000 WHERE id = ?", (alice_id,))
    pull = post("/gacha/pull", {
        "player_id": alice_id, "banner": "standard", "count": 1})
    assert pull["results"][0]["rarity"] == "SSR", pull
    assert pull["pity"]["pullsSinceSsr"] == 0

    ten = post("/gacha/pull", {
        "player_id": alice_id, "banner": "elemental",
        "element": "fire", "count": 10})
    assert len(ten["results"]) == 10
    assert all(r["element"] == "fire" for r in ten["results"]), ten
    assert any(r["rarity"] in ("SR", "SSR") for r in ten["results"])

    # Ascend: grant a duplicate of the first starter, then consume it.
    with main.db() as conn:
        main.grant_character(conn, alice_id, "AV001")
        main.grant_character(conn, alice_id, "AV001")
    ascended = post("/character/ascend", {
        "player_id": alice_id,
        "instance_id": alice["starterInstanceIds"][0],
    })
    assert ascended["character"]["stars"] == 6, ascended
    assert ascended["newLevelCap"] == 100

    post("/pvp/set-defense", {
        "player_id": bob_id, "instance_ids": bob["starterInstanceIds"]})
    matches = client.get("/pvp/matchmaking", params={"player_id": alice_id}, headers={"Authorization": f"Bearer {TOKENS[alice_id]}"}).json()
    assert matches["opponents"][0]["id"] == bob_id, matches

    battle = post("/pvp/battle", {
        "player_id": alice_id, "opponent_id": bob_id,
        "instance_ids": alice["starterInstanceIds"]})
    assert "victory" in battle and battle["ratingDelta"] != 0, battle

    # Server-authoritative stage fight returns a battle_log.
    fight = post("/battle/stage/fight", {
        "player_id": alice_id, "stage_id": "story-1-1",
        "instance_ids": alice["starterInstanceIds"]})
    assert fight["battle_log"] and "victory" in fight, fight
    assert battle["battle_log"], battle

    # Unauthenticated requests are rejected.
    assert client.get(f"/player/{alice_id}").status_code == 401

    board = client.get("/pvp/leaderboard", headers={"Authorization": f"Bearer {TOKENS[alice_id]}"}).json()["leaderboard"]
    assert len(board) == 2
    print("All backend smoke tests passed.")


if __name__ == "__main__":
    main_test()
