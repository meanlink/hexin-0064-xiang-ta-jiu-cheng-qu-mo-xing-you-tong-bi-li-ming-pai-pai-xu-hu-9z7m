-- 互换借用：两个展组布展时拿串了铭牌，由独立馆员凭两张清晰正向拓片核实后整对交换。
-- 原借用行在单事务内原地互换 plate_code/checkout_notch（保持 out），随后按实拿牌刻槽照常回库。
CREATE TABLE interchange_loans (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    loan_a bigint NOT NULL REFERENCES plate_loans(id),
    loan_b bigint NOT NULL REFERENCES plate_loans(id),
    -- 核实"各拿对方原领牌"的两张清晰正向（交叉刻槽）拓片
    proof_a bigint NOT NULL REFERENCES rubbing_proofs(id),
    proof_b bigint NOT NULL REFERENCES rubbing_proofs(id),
    -- 交换前各自原领牌与换后实拿牌快照
    original_a text NOT NULL,
    original_b text NOT NULL,
    current_a text NOT NULL,
    current_b text NOT NULL,
    -- 同一次逻辑回归拟合下给出的四个判分
    score_held_a double precision,
    score_original_a double precision,
    score_held_b double precision,
    score_original_b double precision,
    state text NOT NULL DEFAULT 'rejected' CHECK(state IN ('rejected','accepted')),
    reason text,
    decided_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK(loan_a <> loan_b),
    CHECK(original_a <> original_b),
    CHECK((state='accepted') = (reason IS NULL))
);
-- 任一原借用已换即不得再换：accepted 行上的每笔借用全局唯一，从库层杜绝重复换借。
CREATE UNIQUE INDEX interchange_accepted_loan_a ON interchange_loans(loan_a) WHERE state='accepted';
CREATE UNIQUE INDEX interchange_accepted_loan_b ON interchange_loans(loan_b) WHERE state='accepted';
