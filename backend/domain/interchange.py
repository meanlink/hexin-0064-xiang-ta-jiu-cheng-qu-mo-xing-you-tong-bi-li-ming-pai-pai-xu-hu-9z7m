from psycopg.errors import UniqueViolation

from core.errors import DomainError
from domain import collection, pair_features, pair_ranker, searches

# 拓片判定为清晰正向的门槛（与回库规则保持一致）。
CLEAR_LEGIBILITY = 0.8


def _locked_loans(conn, key_a, key_b):
    """按固定顺序锁两笔借用，避免并发互换/回库时死锁。"""
    first, second = sorted((key_a, key_b))
    rows = {
        row["id"]: row
        for row in conn.execute(
            "SELECT * FROM plate_loans WHERE id = ANY(%s) ORDER BY id FOR UPDATE", ([first, second],)
        ).fetchall()
    }
    if len(rows) != 2:
        raise DomainError(404, "Plate loan not found")
    return rows[key_a], rows[key_b]


def _clear_front_proof(conn, loan, expected_notch):
    """取该借用最新一张清晰正向、且刻槽与对方馆藏刻槽一致的交叉拓片。"""
    proof = conn.execute(
        "SELECT * FROM rubbing_proofs WHERE loan_id=%s AND accepted=false "
        "AND legibility>=%s AND mirrored=false AND notch_read=%s ORDER BY id DESC LIMIT 1",
        (loan["id"], CLEAR_LEGIBILITY, expected_notch),
    ).fetchone()
    if proof is None:
        raise DomainError(
            409,
            "A clear front rubbing matching the other group's archive notch is required",
        )
    return proof


def _box(conn, loan):
    request = searches.find(conn, loan["search_id"])
    return collection.model(conn, request["model_code"])


def decide(conn, body, actor):
    if body.loan_a == body.loan_b:
        raise DomainError(409, "Two distinct loans are required for an interchange")
    loan_a, loan_b = _locked_loans(conn, body.loan_a, body.loan_b)

    # 独立馆员：登记人不能是任一展组的借阅人。
    if actor in (loan_a["borrower"], loan_b["borrower"]):
        raise DomainError(403, "Only an independent archivist may settle an interchange")

    # 回库与换借同时提交时，先入账者改变状态，后到者即停换。
    if loan_a["state"] != "out" or loan_b["state"] != "out":
        raise DomainError(409, "Interchange stopped: an original loan is already returned or interchanged")
    if loan_a["plate_code"] == loan_b["plate_code"]:
        raise DomainError(409, "The two loans already carry the same plate")

    # 已换过的借用不再参与第二次互换。
    swapped = conn.execute(
        "SELECT 1 FROM interchange_loans WHERE state='accepted' AND (%s IN (loan_a,loan_b) OR %s IN (loan_a,loan_b)) LIMIT 1",
        (loan_a["id"], loan_b["id"]),
    ).fetchone()
    if swapped is not None:
        raise DomainError(409, "One of the loans has already been interchanged")

    plate_a = collection.plate(conn, loan_a["plate_code"])
    plate_b = collection.plate(conn, loan_b["plate_code"])
    box_a = _box(conn, loan_a)
    box_b = _box(conn, loan_b)

    # 两张清晰正向交叉拓片：A 组实物刻槽应等于 B 组原领牌的馆藏刻槽，反之亦然。
    proof_a = _clear_front_proof(conn, loan_a, plate_b["archive_notch"])
    proof_b = _clear_front_proof(conn, loan_b, plate_a["archive_notch"])

    # 同一次拟合：一套历史比较训练出同一个模型，给四个组合统一打分。
    history = conn.execute("SELECT * FROM plate_comparisons ORDER BY code LIMIT 240").fetchall()
    if len(history) < 16:
        raise DomainError(409, "Insufficient known archive comparisons")
    model = pair_ranker.fit(history)

    def judge(box, held_plate, original_plate):
        # 两块牌都必须合底座：硬约束（实际孔距、孔形）先过，再谈得分。
        issue_held = pair_features.constraint(box, held_plate)
        issue_original = pair_features.constraint(box, original_plate)
        if issue_held is not None or issue_original is not None:
            raise DomainError(
                409,
                f"Plate does not fit the base: {issue_held or issue_original}",
            )
        held_score = pair_ranker.score(model, pair_features.placement(box, held_plate))
        original_score = pair_ranker.score(model, pair_features.placement(box, original_plate))
        return held_score, original_score

    # A 展组实拿 B 的原牌（plate_b），B 展组实拿 A 的原牌（plate_a）。
    score_held_a, score_original_a = judge(box_a, plate_b, plate_a)
    score_held_b, score_original_b = judge(box_b, plate_a, plate_b)

    accepted = score_held_a > score_original_a and score_held_b > score_original_b
    reason = None
    if not accepted:
        reason = "Held plate score must strictly exceed the original plate score for both groups"

    try:
        record = conn.execute(
            "INSERT INTO interchange_loans(loan_a,loan_b,proof_a,proof_b,original_a,original_b,"
            "current_a,current_b,score_held_a,score_original_a,score_held_b,score_original_b,"
            "state,reason,decided_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
            (
                loan_a["id"], loan_b["id"], proof_a["id"], proof_b["id"],
                plate_a["code"], plate_b["code"], plate_b["code"], plate_a["code"],
                score_held_a, score_original_a, score_held_b, score_original_b,
                "accepted" if accepted else "rejected", reason, actor,
            ),
        ).fetchone()

        if accepted:
            # 单事务整对交换。single_plate_out 是即时校验的部分唯一索引，无法延迟，
            # 故先在同一事务内用合法状态临时让出 out 槽位，互换 plate_code/checkout_notch
            # 后再置回 out；全程持有两行行锁，其他事务看不到中间态。
            conn.execute("UPDATE plate_loans SET state='returned' WHERE id IN (%s,%s)", (loan_a["id"], loan_b["id"]))
            conn.execute(
                "UPDATE plate_loans SET "
                "plate_code = CASE id WHEN %s THEN %s WHEN %s THEN %s END, "
                "checkout_notch = CASE id WHEN %s THEN %s WHEN %s THEN %s END, "
                "state='out' WHERE id IN (%s,%s)",
                (
                    loan_a["id"], plate_b["code"], loan_b["id"], plate_a["code"],
                    loan_a["id"], plate_b["archive_notch"], loan_b["id"], plate_a["archive_notch"],
                    loan_a["id"], loan_b["id"],
                ),
            )
            # 候选外键随交换同步，保证 (search_id, plate_code) 引用始终有效。
            conn.execute(
                "INSERT INTO plate_candidates(search_id,plate_code,score,rejection) "
                "VALUES (%s,%s,%s,NULL),(%s,%s,%s,NULL) ON CONFLICT (search_id,plate_code) DO NOTHING",
                (
                    loan_a["search_id"], plate_b["code"], score_held_a,
                    loan_b["search_id"], plate_a["code"], score_held_b,
                ),
            )
    except UniqueViolation:
        # 并发下另一笔互换已先入账：任一借用已换即停换。
        raise DomainError(409, "Interchange stopped: an original loan has already been interchanged") from None
    return record


def get(conn, key):
    record = conn.execute("SELECT * FROM interchange_loans WHERE id=%s", (key,)).fetchone()
    if record is None:
        raise DomainError(404, "Interchange record not found")
    loans = {
        row["id"]: row
        for row in conn.execute(
            "SELECT * FROM plate_loans WHERE id IN (%s,%s)", (record["loan_a"], record["loan_b"])
        ).fetchall()
    }
    return {
        "interchange": record,
        "loans": {"loan_a": loans.get(record["loan_a"]), "loan_b": loans.get(record["loan_b"])},
    }


def list_recent(conn, limit):
    return {
        "interchanges": conn.execute(
            "SELECT * FROM interchange_loans ORDER BY id DESC LIMIT %s", (limit,)
        ).fetchall()
    }
