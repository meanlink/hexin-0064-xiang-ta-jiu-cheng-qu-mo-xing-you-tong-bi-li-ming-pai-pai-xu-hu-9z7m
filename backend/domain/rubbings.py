from core.errors import DomainError
from domain import checkout, collection, searches

CLEAR_LEGIBILITY = 0.8


def archive(conn, key, body, actor):
    loan = checkout.find(conn, key, lock=True)
    if loan["state"] != "out" or loan["borrower"] == actor:
        raise DomainError(409, "Only an independent archivist can receive a circulating plate")
    # 清晰正向且刻槽与"当前所借牌"的馆藏刻槽一致才算通过。
    # 换借后当前牌为实拿牌，因此自然按实拿牌刻槽验收回库。
    # 反向拓片或交叉刻槽（拿串牌的证据）留档但 accepted=false，借用仍保持 out。
    plaque = collection.plate(conn, loan["plate_code"])
    okay = (
        body.notch_read == plaque["archive_notch"]
        and body.legibility >= CLEAR_LEGIBILITY
        and not body.mirrored
    )
    proof = conn.execute(
        "INSERT INTO rubbing_proofs(loan_id,inspector,notch_read,legibility,mirrored,accepted) "
        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
        (key, actor, body.notch_read, body.legibility, body.mirrored, okay),
    ).fetchone()
    if okay:
        # 照常收还：合格拓片通过即回库并关闭对应搜索单（沿用既有流程）。
        searches.find(conn, loan["search_id"], lock=True)
        conn.execute("UPDATE plate_loans SET state='returned' WHERE id=%s", (key,))
        conn.execute("UPDATE model_plate_searches SET state='closed' WHERE id=%s", (loan["search_id"],))
    return proof
