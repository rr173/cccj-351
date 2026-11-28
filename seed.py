"""种子数据：分数基本性质推导题单。

题单结构（每个空都是有限卡片集合 + 若干可替代模板）：

    num（分子）   -> base 起点，允许 1
    den（分母）   -> base 起点，允许 2
    k（乘的数）   -> base 起点，允许 2 或 3（对应两条方法）
    eq_num / eq_den -> 由 num/den 与 k 推出
    conclusion（结论 1/2 = ?）
        t_conclude_a 要求 eq_num=2 且 eq_den=4（k=2 方法）
        t_conclude_b 要求 eq_num=3 且 eq_den=6（k=3 方法）
    check_a / check_b 为非必填空，分别验证两条方法的中间等式，
    用于演示“纠正后若另一套模板仍被已确认空支持则保留确认”。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".pylibs"))

from fraction_lab.db import get_conn, init_db  # noqa: E402
from fraction_lab import storage  # noqa: E402

WORKSHEET = {
    "title": "分数基本性质：1/2 = ?（拼装推导）",
    "blanks": [
        {
            "id": "num",
            "label": "分子",
            "cards": ["1", "2", "3", "4", "6"],
            "required": True,
            "templates": [
                {"id": "t_num_base", "allowed_value": "1", "requires": []},
            ],
        },
        {
            "id": "den",
            "label": "分母",
            "cards": ["1", "2", "3", "4", "6"],
            "required": True,
            "templates": [
                {"id": "t_den_base", "allowed_value": "2", "requires": []},
            ],
        },
        {
            "id": "k",
            "label": "分子分母同乘的数",
            "cards": ["2", "3", "4"],
            "required": True,
            "templates": [
                {"id": "t_k_base_2", "allowed_value": "2", "requires": []},
                {"id": "t_k_base_3", "allowed_value": "3", "requires": []},
            ],
        },
        {
            "id": "eq_num",
            "label": "新分子",
            "cards": ["1", "2", "3", "4", "6"],
            "required": True,
            "templates": [
                {
                    "id": "t_eqnum_2",
                    "allowed_value": "2",
                    "requires": [
                        {"blank_id": "num", "allowed_values": ["1"]},
                        {"blank_id": "k", "allowed_values": ["2"]},
                    ],
                },
                {
                    "id": "t_eqnum_3",
                    "allowed_value": "3",
                    "requires": [
                        {"blank_id": "num", "allowed_values": ["1"]},
                        {"blank_id": "k", "allowed_values": ["3"]},
                    ],
                },
            ],
        },
        {
            "id": "eq_den",
            "label": "新分母",
            "cards": ["1", "2", "3", "4", "6"],
            "required": True,
            "templates": [
                {
                    "id": "t_eqden_4",
                    "allowed_value": "4",
                    "requires": [
                        {"blank_id": "den", "allowed_values": ["2"]},
                        {"blank_id": "k", "allowed_values": ["2"]},
                    ],
                },
                {
                    "id": "t_eqden_6",
                    "allowed_value": "6",
                    "requires": [
                        {"blank_id": "den", "allowed_values": ["2"]},
                        {"blank_id": "k", "allowed_values": ["3"]},
                    ],
                },
            ],
        },
        {
            "id": "conclusion",
            "label": "结论：1/2 等于",
            "cards": ["2/4", "3/6", "4/8"],
            "required": True,
            "templates": [
                {
                    "id": "t_conclude_a",
                    "allowed_value": "2/4",
                    "requires": [
                        {"blank_id": "eq_num", "allowed_values": ["2"]},
                        {"blank_id": "eq_den", "allowed_values": ["4"]},
                    ],
                },
                {
                    "id": "t_conclude_b",
                    "allowed_value": "3/6",
                    "requires": [
                        {"blank_id": "eq_num", "allowed_values": ["3"]},
                        {"blank_id": "eq_den", "allowed_values": ["6"]},
                    ],
                },
            ],
        },
        {
            "id": "check_a",
            "label": "验算（方法甲：中间等式）",
            "cards": ["1x2=2", "2x2=4", "1x3=3", "2x3=6"],
            "required": False,
            "templates": [
                {
                    "id": "t_check_a_num",
                    "allowed_value": "1x2=2",
                    "requires": [
                        {"blank_id": "num", "allowed_values": ["1"]},
                        {"blank_id": "k", "allowed_values": ["2"]},
                    ],
                },
                {
                    "id": "t_check_a_den",
                    "allowed_value": "2x2=4",
                    "requires": [
                        {"blank_id": "den", "allowed_values": ["2"]},
                        {"blank_id": "k", "allowed_values": ["2"]},
                    ],
                },
            ],
        },
        {
            "id": "check_b",
            "label": "验算（方法乙：中间等式）",
            "cards": ["1x2=2", "2x2=4", "1x3=3", "2x3=6"],
            "required": False,
            "templates": [
                {
                    "id": "t_check_b_num",
                    "allowed_value": "1x3=3",
                    "requires": [
                        {"blank_id": "num", "allowed_values": ["1"]},
                        {"blank_id": "k", "allowed_values": ["3"]},
                    ],
                },
                {
                    "id": "t_check_b_den",
                    "allowed_value": "2x3=6",
                    "requires": [
                        {"blank_id": "den", "allowed_values": ["2"]},
                        {"blank_id": "k", "allowed_values": ["3"]},
                    ],
                },
            ],
        },
    ],
}


def main() -> str:
    conn = get_conn()
    init_db(conn)
    try:
        created = storage.create_worksheet(conn, WORKSHEET)
        print(created["id"])
        return created["id"]
    finally:
        conn.close()


if __name__ == "__main__":
    main()
